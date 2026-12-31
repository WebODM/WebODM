import os
import threading
import time
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from django.contrib.auth.models import User
from django.db import connection
from django.test import SimpleTestCase
from django.utils import timezone

from datetime import timedelta
from rest_framework import status
from rest_framework.test import APIClient

from app import pending_actions
from app.models import Project, Task
from app.models.task import UPLOAD_CLAIM_TIMEOUT
from app.tests.classes import BootTransactionTestCase
from app.tests.utils import clear_test_media_root
from nodeodm import status_codes
from pyodx.exceptions import NodeResponseError, NodeServerError
from nodeodm.models import ProcessingNode
from worker import tasks as worker_tasks


def _task_info(status_value=status_codes.QUEUED):
    return SimpleNamespace(processing_time=0,
                           status=SimpleNamespace(value=status_value),
                           output=[], progress=0, last_error="")


class TestRedisTaskLock(SimpleTestCase):
    """The task lock must never be extended or released by a worker that lost it."""

    def setUp(self):
        super().setUp()
        self.redis = worker_tasks.redis_client
        self.keys = []

    def tearDown(self):
        for key in self.keys:
            self.redis.delete(key)
        super().tearDown()

    def _lock_id(self):
        key = "test_task_lock_{}".format(uuid4().hex)
        self.keys.append(key)
        return key

    def test_expired_lock_cannot_be_released_or_renewed_by_old_owner(self):
        lock_id = self._lock_id()
        token_a, token_b = uuid4().hex, uuid4().hex

        self.assertTrue(worker_tasks._acquire_task_lock(lock_id, token_a))
        # Simulate the lock TTL expiring and another worker taking over.
        self.redis.delete(lock_id)
        self.assertTrue(worker_tasks._acquire_task_lock(lock_id, token_b))

        # A no longer owns the lock: it cannot extend or delete B's lock.
        self.assertFalse(worker_tasks._renew_task_lock(lock_id, token_a))
        worker_tasks._release_task_lock(lock_id, token_a)
        self.assertEqual(self.redis.get(lock_id), token_b.encode())

        # The rightful owner can still renew and release it.
        self.assertTrue(worker_tasks._renew_task_lock(lock_id, token_b))
        worker_tasks._release_task_lock(lock_id, token_b)
        self.assertIsNone(self.redis.get(lock_id))

    def test_lock_cannot_be_acquired_twice(self):
        lock_id = self._lock_id()
        self.assertTrue(worker_tasks._acquire_task_lock(lock_id, uuid4().hex))
        self.assertFalse(worker_tasks._acquire_task_lock(lock_id, uuid4().hex))

    def test_legacy_no_ttl_lock_is_taken_over_only_when_stale(self):
        lock_id = self._lock_id()
        token = uuid4().hex
        # Old worker format: unix timestamp, no TTL. Fresh -> owned, do not steal.
        self.redis.set(lock_id, "%.3f" % time.time())
        self.assertFalse(worker_tasks._acquire_task_lock(lock_id, token))

        # Stale -> atomic compare-and-set converts it into a token lock with TTL.
        self.redis.set(lock_id, "%.3f" % (time.time() - 120))
        self.assertTrue(worker_tasks._acquire_task_lock(lock_id, token))
        self.assertEqual(self.redis.get(lock_id), token.encode())
        self.assertGreater(self.redis.ttl(lock_id), 0)

    def test_monitor_thread_stops_before_returning(self):
        calls = []

        def slow_callback():
            time.sleep(0.3)
            calls.append(1)

        stop = worker_tasks.setInterval(0.05, slow_callback)
        time.sleep(0.1)
        stop()
        count = len(calls)
        time.sleep(0.2)
        self.assertEqual(len(calls), count)


class TestUploadClaim(BootTransactionTestCase):
    def setUp(self):
        super().setUp()
        self.project = Project.objects.get(name="User Test Project")

    def tearDown(self):
        clear_test_media_root()
        super().tearDown()

    def _make_task(self):
        pnode = ProcessingNode.objects.create(hostname="localhost", port=11223)
        task = Task.objects.create(project=self.project, name="lock-test",
                                   auto_processing_node=False, processing_node=pnode)
        os.makedirs(task.task_path(), exist_ok=True)
        with open(task.task_path("img1.jpg"), "wb") as fh:
            fh.write(b"x")
        return task, pnode

    def test_concurrent_upload_workers_only_one_uploads(self):
        task, pnode = self._make_task()
        started = threading.Event()
        release = threading.Event()
        uploads = []

        def fake_upload(images, name=None, options=[], progress_callback=None, task_uuid=None):
            uploads.append(task_uuid)
            progress_callback(10)
            started.set()
            release.wait(10)
            return task_uuid

        errors = []
        with mock.patch.object(ProcessingNode, "process_new_task", side_effect=fake_upload), \
             mock.patch.object(ProcessingNode, "get_task_info", side_effect=lambda *a, **k: _task_info()):
            def worker_a_body():
                try:
                    Task.objects.get(pk=task.id).process()
                except Exception as e:
                    errors.append(e)
                finally:
                    connection.close()
            worker_a = threading.Thread(target=worker_a_body)
            worker_a.start()
            self.assertTrue(started.wait(10))

            # Worker B (e.g. after redis lock expiry) sees the claim and skips.
            Task.objects.get(pk=task.id).process()

            release.set()
            worker_a.join(10)
            self.assertFalse(worker_a.is_alive())
            self.assertEqual(errors, [])

        self.assertEqual(len(uploads), 1)
        task.refresh_from_db()
        self.assertEqual(task.uuid, uploads[0])
        self.assertEqual(task.upload_progress, 1.0)
        self.assertIsNone(task.upload_claim_token)
        self.assertIsNone(task.upload_claimed_at)

    def test_stale_worker_cannot_overwrite_new_claim_or_uuid(self):
        task, pnode = self._make_task()
        started_a, release_a = threading.Event(), threading.Event()
        started_b, release_b = threading.Event(), threading.Event()
        upload_uuids = {}

        def fake_upload(images, name=None, options=[], progress_callback=None, task_uuid=None):
            who = threading.current_thread().name
            upload_uuids[who] = task_uuid
            if who == "worker-a":
                started_a.set()
                release_a.wait(10)
                # A is still running after its claim expired: try to renew.
                progress_callback(50)
            else:
                progress_callback(5)
                started_b.set()
                release_b.wait(10)
            return task_uuid

        def fake_info(uuid, *a, **k):
            # A's upload never reached the node; B's own task is queued.
            if uuid == upload_uuids.get("worker-a"):
                raise NodeResponseError("%s not found" % uuid)
            return _task_info()

        errors = []
        with mock.patch.object(ProcessingNode, "process_new_task", side_effect=fake_upload), \
             mock.patch.object(ProcessingNode, "get_task_info", side_effect=fake_info), \
             mock.patch.object(ProcessingNode, "remove_task") as remove_task:

            # Worker A claims the upload and blocks inside the upload.
            def thread_a_body():
                try:
                    Task.objects.get(pk=task.id).process()
                except Exception as e:
                    errors.append(e)
                finally:
                    connection.close()
            th_a = threading.Thread(target=thread_a_body, name="worker-a")
            th_a.start()
            self.assertTrue(started_a.wait(10))

            # A's claim is considered stale (e.g. its redis lock expired during
            # a long upload); worker B takes over the claim.
            Task.objects.filter(pk=task.id).update(
                upload_claimed_at=timezone.now() - timedelta(seconds=UPLOAD_CLAIM_TIMEOUT + 60))

            def thread_b_body():
                try:
                    Task.objects.get(pk=task.id).process()
                except Exception as e:
                    errors.append(e)
                finally:
                    connection.close()
            th_b = threading.Thread(target=thread_b_body, name="worker-b")
            th_b.start()
            self.assertTrue(started_b.wait(10))

            task.refresh_from_db()
            claim_b = task.upload_claim_token
            claimed_at_b = task.upload_claimed_at
            self.assertNotEqual(claim_b, None)
            self.assertEqual(task.upload_progress, 0.05)

            # Let A finish: its callback, uuid write and cleanup must all be ignored.
            release_a.set()
            th_a.join(10)
            self.assertFalse(th_a.is_alive())
            task.refresh_from_db()
            self.assertEqual(task.upload_claim_token, claim_b)
            self.assertEqual(task.upload_claimed_at, claimed_at_b)
            self.assertEqual(task.upload_progress, 0.05)
            self.assertEqual(task.uuid, '')
            remove_task.assert_called_once_with(upload_uuids["worker-a"])

            # B completes normally and becomes the owner of the node task.
            release_b.set()
            th_b.join(10)
            self.assertFalse(th_b.is_alive())
            self.assertEqual(errors, [])
            task.refresh_from_db()
            self.assertEqual(task.uuid, upload_uuids["worker-b"])
            self.assertIsNone(task.upload_claim_token)
            self.assertIsNone(task.upload_claimed_at)

    def test_stale_claim_from_dead_worker_is_reclaimed(self):
        task, pnode = self._make_task()
        Task.objects.filter(pk=task.id).update(
            upload_claimed_at=timezone.now() - timedelta(seconds=UPLOAD_CLAIM_TIMEOUT + 60),
            upload_claim_token="dead-worker")
        uploads = []

        def fake_upload(images, name=None, options=[], progress_callback=None, task_uuid=None):
            uploads.append(task_uuid)
            return task_uuid

        with mock.patch.object(ProcessingNode, "process_new_task", side_effect=fake_upload), \
             mock.patch.object(ProcessingNode, "get_task_info", side_effect=lambda *a, **k: _task_info()):
            Task.objects.get(pk=task.id).process()

        self.assertEqual(len(uploads), 1)
        task.refresh_from_db()
        self.assertEqual(task.uuid, uploads[0])
        self.assertIsNone(task.upload_claim_token)
        self.assertIsNone(task.upload_claimed_at)

    def _run_process(self, task_id, errors):
        try:
            Task.objects.get(pk=task_id).process()
        except Exception as e:
            errors.append(e)
        finally:
            connection.close()

    def test_upload_failure_marks_task_failed_atomically(self):
        task, pnode = self._make_task()
        with mock.patch.object(ProcessingNode, "process_new_task",
                               side_effect=NodeServerError("node exploded")), \
             mock.patch.object(ProcessingNode, "remove_task"):
            Task.objects.get(pk=task.id).process()
        task.refresh_from_db()
        self.assertEqual(task.status, status_codes.FAILED)
        self.assertEqual(task.last_error, "node exploded")
        self.assertIsNone(task.upload_claim_token)
        self.assertIsNone(task.upload_claimed_at)
        self.assertIsNone(task.upload_node_uuid)

    def test_failed_upload_cannot_overwrite_new_claim_or_state(self):
        task, pnode = self._make_task()
        started_a, release_a = threading.Event(), threading.Event()
        started_b, release_b = threading.Event(), threading.Event()
        upload_uuids = {}

        def fake_upload(images, name=None, options=[], progress_callback=None, task_uuid=None):
            who = threading.current_thread().name
            upload_uuids[who] = task_uuid
            if who == "worker-a":
                started_a.set()
                release_a.wait(10)
                # A fails after its claim expired and B took over.
                raise NodeServerError("stale upload failure")
            progress_callback(10)
            started_b.set()
            release_b.wait(10)
            return task_uuid

        def fake_info(uuid, *a, **k):
            if uuid == upload_uuids.get("worker-a"):
                raise NodeResponseError("%s not found" % uuid)
            return _task_info()

        errors = []
        with mock.patch.object(ProcessingNode, "process_new_task", side_effect=fake_upload), \
             mock.patch.object(ProcessingNode, "get_task_info", side_effect=fake_info), \
             mock.patch.object(ProcessingNode, "remove_task") as remove_task:
            th_a = threading.Thread(target=self._run_process, args=(task.id, errors), name="worker-a")
            th_a.start()
            self.assertTrue(started_a.wait(10))

            Task.objects.filter(pk=task.id).update(
                upload_claimed_at=timezone.now() - timedelta(seconds=UPLOAD_CLAIM_TIMEOUT + 60))
            th_b = threading.Thread(target=self._run_process, args=(task.id, errors), name="worker-b")
            th_b.start()
            self.assertTrue(started_b.wait(10))

            task.refresh_from_db()
            claim_b = task.upload_claim_token
            claimed_at_b = task.upload_claimed_at
            self.assertIsNotNone(claim_b)

            # A's failure must not fail/release/overwrite B's claim or state.
            release_a.set()
            th_a.join(10)
            self.assertFalse(th_a.is_alive())
            task.refresh_from_db()
            self.assertEqual(task.upload_claim_token, claim_b)
            self.assertEqual(task.upload_claimed_at, claimed_at_b)
            self.assertIsNone(task.status)
            self.assertFalse(task.last_error)
            self.assertEqual(task.uuid, '')
            remove_task.assert_called_once_with(upload_uuids["worker-a"])

            # B finishes normally.
            release_b.set()
            th_b.join(10)
            self.assertFalse(th_b.is_alive())
            self.assertEqual(errors, [])
            task.refresh_from_db()
            self.assertEqual(task.uuid, upload_uuids["worker-b"])
            self.assertEqual(task.status, status_codes.QUEUED)
            self.assertIsNone(task.upload_claim_token)
            self.assertIsNone(task.upload_claimed_at)
            self.assertIsNone(task.upload_node_uuid)

    def test_crashed_worker_remote_task_is_adopted(self):
        task, pnode = self._make_task()
        orphan_uuid = str(uuid4())
        # A worker claimed (persisting node uuid), created the remote task and
        # was killed before it could store the uuid on the Task row.
        Task.objects.filter(pk=task.id).update(
            upload_claimed_at=timezone.now() - timedelta(seconds=UPLOAD_CLAIM_TIMEOUT + 60),
            upload_claim_token="dead-worker",
            upload_node_uuid=orphan_uuid)

        with mock.patch.object(ProcessingNode, "process_new_task") as upload, \
             mock.patch.object(ProcessingNode, "get_task_info",
                               return_value=_task_info(status_codes.RUNNING)) as get_info, \
             mock.patch.object(ProcessingNode, "remove_task") as remove_task:
            Task.objects.get(pk=task.id).process()
            upload.assert_not_called()
            remove_task.assert_not_called()
            self.assertTrue(any(call.args and call.args[0] == orphan_uuid
                                for call in get_info.call_args_list))

        task.refresh_from_db()
        self.assertEqual(task.uuid, orphan_uuid)
        self.assertEqual(task.status, status_codes.RUNNING)
        self.assertIsNone(task.upload_claim_token)
        self.assertIsNone(task.upload_claimed_at)
        self.assertIsNone(task.upload_node_uuid)

    def test_adopted_task_survives_late_worker_completion_or_failure(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                task, pnode = self._make_task()
                started, release = threading.Event(), threading.Event()
                uploads, errors = [], []

                def fake_upload(images, name=None, options=[], progress_callback=None, task_uuid=None):
                    uploads.append(task_uuid)
                    started.set()
                    if not release.wait(10):
                        raise RuntimeError("Timed out waiting for takeover")
                    if fail:
                        raise NodeServerError("Late upload failure")
                    return task_uuid

                with mock.patch.object(ProcessingNode, "process_new_task", side_effect=fake_upload), \
                     mock.patch.object(ProcessingNode, "get_task_info",
                                       return_value=_task_info(status_codes.RUNNING)), \
                     mock.patch.object(ProcessingNode, "remove_task") as remove_task:
                    worker = threading.Thread(target=self._run_process, args=(task.id, errors))
                    worker.start()
                    try:
                        self.assertTrue(started.wait(10))
                        Task.objects.filter(pk=task.id).update(
                            upload_claimed_at=timezone.now() - timedelta(seconds=UPLOAD_CLAIM_TIMEOUT + 60))

                        # B adopts the already-created remote task while A is still alive.
                        Task.objects.get(pk=task.id).process()
                        task.refresh_from_db()
                        self.assertEqual(task.uuid, uploads[0])
                        self.assertEqual(task.status, status_codes.RUNNING)
                    finally:
                        release.set()
                        worker.join(10)

                    self.assertFalse(worker.is_alive())
                    self.assertEqual(errors, [])
                    remove_task.assert_not_called()

                task.refresh_from_db()
                self.assertEqual(len(uploads), 1)
                self.assertEqual(task.uuid, uploads[0])
                self.assertEqual(task.status, status_codes.RUNNING)
                self.assertIsNone(task.upload_claim_token)

    def test_failed_remote_is_not_removed_if_stale_claim_was_renewed(self):
        task, pnode = self._make_task()
        node_uuid = str(uuid4())
        Task.objects.filter(pk=task.id).update(
            upload_claimed_at=timezone.now() - timedelta(seconds=UPLOAD_CLAIM_TIMEOUT + 60),
            upload_claim_token="worker-a", upload_node_uuid=node_uuid)

        def remote_info(uuid, *args, **kwargs):
            # The original worker renews while the takeover is checking the node.
            Task.objects.filter(pk=task.id).update(upload_claimed_at=timezone.now())
            return _task_info(status_codes.FAILED)

        with mock.patch.object(ProcessingNode, "get_task_info", side_effect=remote_info), \
             mock.patch.object(ProcessingNode, "process_new_task") as upload, \
             mock.patch.object(ProcessingNode, "remove_task") as remove_task:
            Task.objects.get(pk=task.id).process()
            upload.assert_not_called()
            remove_task.assert_not_called()

        task.refresh_from_db()
        self.assertEqual(task.upload_claim_token, "worker-a")
        self.assertEqual(task.upload_node_uuid, node_uuid)
        self.assertEqual(task.uuid, '')

    def test_cleanup_invalidates_stale_adoption(self):
        task, pnode = self._make_task()
        node_uuid = str(uuid4())
        Task.objects.filter(pk=task.id).update(
            upload_claimed_at=timezone.now() - timedelta(seconds=UPLOAD_CLAIM_TIMEOUT + 60),
            upload_claim_token="worker-a", upload_node_uuid=node_uuid)
        inspected, release = threading.Event(), threading.Event()
        errors = []

        def remote_info(uuid, *args, **kwargs):
            inspected.set()
            if not release.wait(10):
                raise RuntimeError("Timed out waiting for cleanup")
            return _task_info(status_codes.RUNNING)

        with mock.patch.object(ProcessingNode, "get_task_info", side_effect=remote_info), \
             mock.patch.object(ProcessingNode, "process_new_task") as upload, \
             mock.patch.object(ProcessingNode, "remove_task") as remove_task:
            worker = threading.Thread(target=self._run_process, args=(task.id, errors))
            worker.start()
            try:
                self.assertTrue(inspected.wait(10))
                # A begins failure cleanup after B read the old claim, but
                # before B's adoption CAS. It must invalidate B's snapshot.
                Task.objects.get(pk=task.id)._discard_upload_task("worker-a", node_uuid)
            finally:
                release.set()
                worker.join(10)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            remove_task.assert_called_once_with(node_uuid)
            upload.assert_not_called()

        task.refresh_from_db()
        self.assertEqual(task.uuid, '')
        self.assertIsNone(task.upload_node_uuid)

    def test_pending_action_retires_crashed_workers_remote_task(self):
        for action in (pending_actions.CANCEL, pending_actions.REMOVE, pending_actions.RESTART):
            with self.subTest(action=action):
                task, pnode = self._make_task()
                node_uuid = str(uuid4())
                Task.objects.filter(pk=task.id).update(
                    upload_claimed_at=timezone.now() - timedelta(seconds=UPLOAD_CLAIM_TIMEOUT + 60),
                    upload_claim_token="dead-worker", upload_node_uuid=node_uuid,
                    pending_action=action)

                with mock.patch.object(ProcessingNode, "process_new_task") as upload, \
                     mock.patch.object(ProcessingNode, "remove_task") as remove_task:
                    Task.objects.get(pk=task.id).process()
                    upload.assert_not_called()
                    remove_task.assert_called_once_with(node_uuid)

                if action == pending_actions.REMOVE:
                    self.assertFalse(Task.objects.filter(pk=task.id).exists())
                else:
                    task.refresh_from_db()
                    self.assertIsNone(task.pending_action)
                    self.assertIsNone(task.upload_claim_token)
                    self.assertIsNone(task.upload_claimed_at)
                    self.assertIsNone(task.upload_node_uuid)
                    self.assertEqual(task.uuid, '')
                    self.assertEqual(task.status, status_codes.CANCELED if action == pending_actions.CANCEL else None)

    def test_crashed_worker_without_remote_task_is_reuploaded(self):
        task, pnode = self._make_task()
        orphan_uuid = str(uuid4())
        Task.objects.filter(pk=task.id).update(
            upload_claimed_at=timezone.now() - timedelta(seconds=UPLOAD_CLAIM_TIMEOUT + 60),
            upload_claim_token="dead-worker",
            upload_node_uuid=orphan_uuid)
        uploads = []

        def fake_upload(images, name=None, options=[], progress_callback=None, task_uuid=None):
            uploads.append(task_uuid)
            return task_uuid

        def fake_info(uuid, *a, **k):
            if uuid == orphan_uuid:
                raise NodeResponseError("%s not found" % uuid)
            return _task_info()

        with mock.patch.object(ProcessingNode, "process_new_task", side_effect=fake_upload), \
             mock.patch.object(ProcessingNode, "get_task_info", side_effect=fake_info):
            Task.objects.get(pk=task.id).process()

        self.assertEqual(len(uploads), 1)
        self.assertNotEqual(uploads[0], orphan_uuid)
        task.refresh_from_db()
        self.assertEqual(task.uuid, uploads[0])
        self.assertEqual(task.status, status_codes.QUEUED)
        self.assertIsNone(task.upload_claim_token)
        self.assertIsNone(task.upload_node_uuid)

    def test_crashed_worker_failed_remote_task_is_removed_and_reuploaded(self):
        task, pnode = self._make_task()
        orphan_uuid = str(uuid4())
        Task.objects.filter(pk=task.id).update(
            upload_claimed_at=timezone.now() - timedelta(seconds=UPLOAD_CLAIM_TIMEOUT + 60),
            upload_claim_token="dead-worker",
            upload_node_uuid=orphan_uuid)
        uploads = []

        def fake_upload(images, name=None, options=[], progress_callback=None, task_uuid=None):
            uploads.append(task_uuid)
            return task_uuid

        def fake_info(uuid, *a, **k):
            if uuid == orphan_uuid:
                return _task_info(status_codes.FAILED)
            return _task_info()

        with mock.patch.object(ProcessingNode, "process_new_task", side_effect=fake_upload), \
             mock.patch.object(ProcessingNode, "get_task_info", side_effect=fake_info), \
             mock.patch.object(ProcessingNode, "remove_task") as remove_task:
            Task.objects.get(pk=task.id).process()
            remove_task.assert_called_once_with(orphan_uuid)

        self.assertEqual(len(uploads), 1)
        self.assertNotEqual(uploads[0], orphan_uuid)
        task.refresh_from_db()
        self.assertEqual(task.uuid, uploads[0])
        self.assertIsNone(task.upload_claim_token)

    def test_regular_save_and_duplicate_do_not_clobber_claim_fields(self):
        task, pnode = self._make_task()
        stale = Task.objects.get(pk=task.id)
        now = timezone.now()
        Task.objects.filter(pk=task.id).update(
            upload_claimed_at=now, upload_claim_token="owner", upload_node_uuid="node-uuid")

        stale.name = "renamed"
        stale.save()
        task.refresh_from_db()
        self.assertEqual(task.name, "renamed")
        self.assertEqual(task.upload_claim_token, "owner")
        self.assertEqual(task.upload_node_uuid, "node-uuid")
        self.assertEqual(task.upload_claimed_at, now)

        dup = task.duplicate()
        self.assertIsNotNone(dup)
        dup.refresh_from_db()
        self.assertIsNone(dup.upload_claimed_at)
        self.assertIsNone(dup.upload_claim_token)
        self.assertIsNone(dup.upload_node_uuid)
        task.refresh_from_db()
        self.assertEqual(task.upload_claim_token, "owner")

    def test_regular_save_respects_deferred_and_explicit_update_fields(self):
        task, pnode = self._make_task()
        deferred = Task.objects.defer("upload_progress").get(pk=task.id)
        Task.objects.filter(pk=task.id).update(upload_progress=0.75)
        deferred.name = "new name"
        deferred.save()
        task.refresh_from_db()
        self.assertEqual(task.name, "new name")
        self.assertEqual(task.upload_progress, 0.75)

        stale = Task.objects.get(pk=task.id)
        Task.objects.filter(pk=task.id).update(upload_progress=0.9)
        stale.name = "explicit"
        stale.save(update_fields=["name"])
        task.refresh_from_db()
        self.assertEqual(task.name, "explicit")
        self.assertEqual(task.upload_progress, 0.9)

    def test_cancel_during_upload_removes_node_task(self):
        task, pnode = self._make_task()
        seen = {}

        def fake_upload(images, name=None, options=[], progress_callback=None, task_uuid=None):
            seen["uuid"] = task_uuid
            # User cancels the task while the images are being uploaded.
            Task.objects.filter(pk=task.id).update(pending_action=pending_actions.CANCEL)
            progress_callback(10)
            return task_uuid

        with mock.patch.object(ProcessingNode, "process_new_task", side_effect=fake_upload) as upload, \
             mock.patch.object(ProcessingNode, "remove_task") as remove_task:
            t = Task.objects.get(pk=task.id)
            t.process()

            self.assertEqual(upload.call_count, 1)
            self.assertIsNotNone(seen.get("uuid"))
            remove_task.assert_called_once_with(seen["uuid"])

            t.refresh_from_db()
            self.assertEqual(t.uuid, '')
            self.assertIsNone(t.upload_claim_token)
            self.assertIsNone(t.upload_claimed_at)
            self.assertEqual(t.pending_action, pending_actions.CANCEL)

            # The next tick processes the cancellation; nothing is left on the node.
            t.process()
            t.refresh_from_db()
            self.assertEqual(t.status, status_codes.CANCELED)
            self.assertIsNone(t.pending_action)

    def test_api_cannot_read_or_modify_claim_fields(self):
        task, pnode = self._make_task()
        now = timezone.now()
        Task.objects.filter(pk=task.id).update(upload_claimed_at=now, upload_claim_token="secret",
                                               upload_node_uuid="secret-node-uuid")

        client = APIClient()
        client.force_authenticate(user=User.objects.get(username="testuser"))
        url = "/api/projects/{}/tasks/{}/".format(self.project.id, task.id)

        res = client.get(url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        data = res.json()
        self.assertNotIn("upload_claimed_at", data)
        self.assertNotIn("upload_claim_token", data)
        self.assertNotIn("upload_node_uuid", data)

        res = client.patch(url, {"name": "renamed through API",
                                 "upload_claim_token": "hacked", "upload_claimed_at": None,
                                 "upload_node_uuid": "hacked"}, format="json")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        task.refresh_from_db()
        self.assertEqual(task.name, "renamed through API")
        self.assertEqual(task.upload_claim_token, "secret")
        self.assertEqual(task.upload_node_uuid, "secret-node-uuid")
        self.assertIsNotNone(task.upload_claimed_at)
