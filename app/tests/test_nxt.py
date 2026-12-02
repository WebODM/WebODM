import os
import shutil
import urllib.request

from django.contrib.auth.models import User
from rest_framework import status
from rest_framework.test import APIClient

from app.models import Project, Task
from worker import tasks as worker_tasks
from .classes import BootTestCase


class TestNxt(BootTestCase):
    def test_nxt(self):
        user = User.objects.get(username="testuser")
        project = Project.objects.create(owner=user, name="test project")
        task = Task.objects.create(project=project)

        # Retrieve some sample data
        dataset_url = "https://github.com/pierotofy/dataset_banana/releases/download/v1.0.0/"
        for asset, filename in (('georeferenced_model.laz', 'Banana-georeferenced_model.laz'),
                                ('textured_model.glb', 'Banana-textured_model.glb')):
            path = task.assets_path(Task.ASSETS_MAP[asset])
            os.makedirs(os.path.dirname(path), exist_ok=True)
            urllib.request.urlretrieve(dataset_url + filename, path)

        task.update_available_assets_field(commit=True)
        task.refresh_from_db()
        self.assertIn('textured_model.glb', task.available_assets)

        client = APIClient()
        client.login(username="testuser", password="test1234")

        try:
            # No NXT exists
            res = client.head("/api/projects/{}/tasks/{}/textured_model/nxt/".format(project.id, task.id))
            self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

            # Can build
            res = client.post("/api/projects/{}/tasks/{}/textured_model/nxt/build".format(project.id, task.id))
            self.assertEqual(res.status_code, status.HTTP_200_OK)
            celery_task_id = res.data.get('celery_task_id')
            self.assertIsNotNone(celery_task_id)

            # Built successfully, can check status
            res = client.get("/api/workers/check/{}".format(celery_task_id))
            self.assertTrue(res.data.get('ready'))
            self.assertIsNone(res.data.get('error'))

            # Redis lock has been removed
            self.assertIsNone(worker_tasks.redis_client.get('nxt_lock_{}'.format(task.id)))

            # Asset should exist
            res = client.head("/api/projects/{}/tasks/{}/textured_model/nxt/".format(project.id, task.id))
            self.assertEqual(res.status_code, status.HTTP_200_OK)
            self.assertGreater(int(res['Content-Length']), 0)

            # Can make range requests
            res = client.get("/api/projects/{}/tasks/{}/textured_model/nxt/".format(project.id, task.id), HTTP_RANGE="bytes=0-3")
            self.assertEqual(res.status_code, status.HTTP_206_PARTIAL_CONTENT)
            self.assertEqual(b''.join(res.streaming_content), b' txN')

            # Building a second time returns "built"
            res = client.post("/api/projects/{}/tasks/{}/textured_model/nxt/build".format(project.id, task.id))
            self.assertEqual(res.status_code, status.HTTP_200_OK)
            self.assertIsNone(res.data.get('celery_task_id'))
            self.assertTrue(res.data.get('built'))

            other_client = APIClient()
            other_client.login(username="testuser2", password="test1234")

            # Other users cannot access / build NXTs
            for c in (APIClient(), other_client):
                self.assertEqual(c.head("/api/projects/{}/tasks/{}/textured_model/nxt/".format(project.id, task.id)).status_code, status.HTTP_404_NOT_FOUND)
                self.assertEqual(c.get("/api/projects/{}/tasks/{}/textured_model/nxt/".format(project.id, task.id)).status_code, status.HTTP_404_NOT_FOUND)
                self.assertEqual(c.post("/api/projects/{}/tasks/{}/textured_model/nxt/build".format(project.id, task.id)).status_code, status.HTTP_404_NOT_FOUND)

            task.public = True
            task.save()

            # Unless we share

            anon_client = APIClient()
            self.assertEqual(anon_client.head("/api/projects/{}/tasks/{}/textured_model/nxt/".format(project.id, task.id)).status_code, status.HTTP_200_OK)
            self.assertEqual(anon_client.get("/api/projects/{}/tasks/{}/textured_model/nxt/".format(project.id, task.id)).status_code, status.HTTP_200_OK)
            self.assertEqual(anon_client.post("/api/projects/{}/tasks/{}/textured_model/nxt/build".format(project.id, task.id)).status_code, status.HTTP_200_OK)

            task.public = False
            task.save()

            # Try building with a corrupt file
            os.unlink(task.get_nxt_path())

            with open(task.assets_path(Task.ASSETS_MAP['textured_model.glb']), 'wb') as f:
                f.write(b"glTF corrupted")

            res = client.post("/api/projects/{}/tasks/{}/textured_model/nxt/build".format(project.id, task.id))
            self.assertEqual(res.status_code, status.HTTP_200_OK)
            celery_task_id = res.data.get('celery_task_id')
            self.assertIsNotNone(celery_task_id)

            # Should return an error
            res = client.get("/api/workers/check/{}".format(celery_task_id))
            self.assertTrue(res.data.get('ready'))
            self.assertIsNotNone(res.data.get('error'))

            # There shoul be no model available
            res = client.head("/api/projects/{}/tasks/{}/textured_model/nxt/".format(project.id, task.id))
            self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)
            self.assertFalse(os.path.isfile(task.get_nxt_path() + ".tmp"))
        finally:
            shutil.rmtree(task.get_task_assets_cache(), ignore_errors=True)
