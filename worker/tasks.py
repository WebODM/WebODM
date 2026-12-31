import os
import shutil
import subprocess
import tempfile
import traceback
import json
import requests

import time
from threading import Event, Thread
from celery.utils.log import get_task_logger
from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Count
from django.db.models import Q
from app.models import Profile

from app.models import Project
from app.models import Task
from nodeodm import status_codes
from nodeodm.models import ProcessingNode
from webodm import settings
import worker
from .celery import app
from app.raster_utils import export_raster as export_raster_sync, extension_for_export_format
from app.pointcloud_utils import export_pointcloud as export_pointcloud_sync
from app import splats
from django.utils import timezone
from datetime import timedelta
import redis
from uuid import uuid4

logger = get_task_logger("app.logger")
redis_client = redis.Redis.from_url(
    settings.CELERY_BROKER_URL,
    socket_timeout=10,
    socket_connect_timeout=10,
)

# Redis lock lifetime (seconds). The lock is renewed every 5s while a worker
# is processing the task; a dead worker's lock expires on its own.
TASK_LOCK_TIMEOUT = 60

# Compare-and-update operations must be atomic, otherwise a worker whose lock
# expired could extend or delete the lock of the worker that took over.
_RENEW_LOCK_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('pexpire', KEYS[1], ARGV[2])
end
return 0
"""
_RELEASE_LOCK_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""
_REPLACE_LEGACY_LOCK_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    redis.call('set', KEYS[1], ARGV[2], 'PX', ARGV[3])
    return 1
end
return 0
"""


def _renew_task_lock(lock_id, lock_token):
    """Atomically extend our own lock. Returns False if we no longer own it."""
    return bool(redis_client.eval(_RENEW_LOCK_SCRIPT, 1, lock_id, lock_token, TASK_LOCK_TIMEOUT * 1000))


def _release_task_lock(lock_id, lock_token):
    """Atomically release the lock, only if we still own it."""
    try:
        redis_client.eval(_RELEASE_LOCK_SCRIPT, 1, lock_id, lock_token)
    except redis.exceptions.RedisError:
        # Ignore errors, the lock will expire at some point
        pass


def _acquire_task_lock(lock_id, lock_token):
    """Acquire lock_id for lock_token. Returns True if this worker owns the lock."""
    if redis_client.set(lock_id, lock_token, nx=True, ex=TASK_LOCK_TIMEOUT):
        return True

    # Lock is held by someone else. Older workers store a unix timestamp with
    # no TTL; only take those over once their timestamp is stale.
    try:
        ttl = redis_client.ttl(lock_id)
    except redis.exceptions.RedisError:
        return False
    if ttl != -1:
        return False

    legacy_value = redis_client.get(lock_id)
    if legacy_value is None:
        # Released between our SET and GET: retry once atomically.
        return bool(redis_client.set(lock_id, lock_token, nx=True, ex=TASK_LOCK_TIMEOUT))
    try:
        legacy_timestamp = float(legacy_value.decode() if isinstance(legacy_value, bytes) else legacy_value)
    except (TypeError, ValueError):
        return False
    if time.time() - legacy_timestamp <= 30:
        return False

    logger.warning("Task {} has an expired lock! This could mean that WebODM is running out of memory. Check your server configuration.".format(lock_id[len('task_lock_'):]))
    # Take over only if the stale value has not been replaced in the meantime.
    return bool(redis_client.eval(_REPLACE_LEGACY_LOCK_SCRIPT, 1, lock_id, legacy_value,
                                  lock_token, TASK_LOCK_TIMEOUT * 1000))

# What class to use for async results, since during testing we need to mock it
TestSafeAsyncResult = worker.celery.MockAsyncResult if settings.TESTING else app.AsyncResult

@app.task(ignore_result=True)
def update_nodes_info():
    if settings.NODE_OPTIMISTIC_MODE:
        return
    
    processing_nodes = ProcessingNode.objects.all()
    for processing_node in processing_nodes:
        processing_node.update_node_info()

@app.task(ignore_result=True)
def cleanup_projects():
    # Delete all projects that are marked for deletion
    # and that have no tasks left
    deletion_projects = Project.objects.filter(deleting=True).annotate(
        tasks_count=Count('task')
    ).filter(tasks_count=0)
    for p in deletion_projects:
        p.delete()     

    # Delete projects that have no tasks and are owned by users with
    # no disk quota
    if settings.CLEANUP_EMPTY_PROJECTS is not None:
        empty_projects = Project.objects.filter(
            owner__profile__quota=0,
            created_at__lte=timezone.now() - timedelta(hours=settings.CLEANUP_EMPTY_PROJECTS)
        ).annotate(
            tasks_count=Count('task')
        ).filter(tasks_count=0)
        for p in empty_projects:
            p.delete()


@app.task(ignore_result=True)
def cleanup_tasks():
    # Delete tasks that are older than 
    if settings.CLEANUP_PARTIAL_TASKS is None:
        return
    
    tasks_to_delete = Task.objects.filter(partial=True, created_at__lte=timezone.now() - timedelta(hours=settings.CLEANUP_PARTIAL_TASKS))
    for t in tasks_to_delete:
        logger.info("Cleaning up partial task {}".format(t))
        t.delete()

@app.task(ignore_result=True)
def cleanup_tmp_directory():
    # Delete files and folder in the tmp directory that are
    # older than 24 hours
    tmpdir = settings.MEDIA_TMP
    time_limit = 60 * 60 * 24

    for f in os.listdir(tmpdir):
        now = time.time()
        filepath = os.path.join(tmpdir, f)
        modified = os.stat(filepath).st_mtime
        if modified < now - time_limit:
            if os.path.isfile(filepath):
                os.remove(filepath)
            else:
                shutil.rmtree(filepath, ignore_errors=True)

            logger.info('Cleaned up: %s (%s)' % (filepath, modified))


@app.task(ignore_result=True)
def cleanup_cache_directory():
    # Delete files and folder in the task_assets folder after 30 days
    task_assets_cache = os.path.join(settings.MEDIA_CACHE, "task_assets")
    time_limit = 60 * 60 * 24 * 30

    if os.path.isdir(task_assets_cache):
        for f in os.listdir(task_assets_cache):
            now = time.time()
            filepath = os.path.join(task_assets_cache, f)
            modified = os.stat(filepath).st_mtime
            if modified < now - time_limit:
                if os.path.isfile(filepath):
                    os.remove(filepath)
                else:
                    shutil.rmtree(filepath, ignore_errors=True)

                logger.info('Cleaned up: %s (%s)' % (filepath, modified))

# Based on https://stackoverflow.com/questions/22498038/improve-current-implementation-of-a-setinterval-python/22498708#22498708
def setInterval(interval, func, *args):
    stopped = Event()
    def loop():
        while not stopped.wait(interval):
            try:
                func(*args)
            except Exception as e:
                # A transient failure (e.g. redis hiccup) must not kill the
                # monitor thread, otherwise the lock stops being renewed.
                logger.warning("Periodic callback failed: {}".format(e))
    t = Thread(target=loop)
    t.daemon = True
    t.start()

    def stop():
        stopped.set()
        # Wait for the monitor thread to exit, so it cannot run another
        # renewal (or anything else) after the caller has released the lock.
        t.join(timeout=max(5, interval + 5))
    return stop

@app.task(ignore_result=True, time_limit=settings.WORKERS_MAX_TIME_LIMIT)
def process_task(taskId):
    lock_id = 'task_lock_{}'.format(taskId)
    cancel_monitor = None
    acquired = False
    lock_token = uuid4().hex

    try:
        # Atomic acquire with TTL: a dead worker's lock expires on its own.
        if not _acquire_task_lock(lock_id, lock_token):
            return
        acquired = True

        # Set lock. If the lock is lost (expired / taken over by another
        # worker), never re-acquire it: this worker must stop touching the
        # lock and let the new owner run the task.
        lock_lost = [False]
        def update_lock():
            if lock_lost[0]:
                return
            # Renew atomically, only if we still own the lock.
            if not _renew_task_lock(lock_id, lock_token):
                lock_lost[0] = True
                logger.warning("Task {} lost its lock, not renewing it anymore".format(taskId))
        cancel_monitor = setInterval(5, update_lock)

        try:
            task = Task.objects.get(pk=taskId)
        except ObjectDoesNotExist:
            logger.info("Task {} has already been deleted.".format(taskId))
            return

        try:
            task.process()
        except Exception as e:
            logger.error(
                "Uncaught error while processing task {}. This is potentially bad. Please report it to http://github.com/WebODM/WebODM/issues: {} {}".format(
                    taskId, e, traceback.format_exc()))
            if settings.TESTING: raise e
    finally:
        if cancel_monitor is not None:
            cancel_monitor()

        if acquired:
            # Atomic compare-and-delete: never release another worker's lock.
            _release_task_lock(lock_id, lock_token)


def get_pending_tasks():
    # All tasks that have a processing node assigned
    # Or that need one assigned (via auto)
    # or tasks that need a status update
    # or tasks that have a pending action
    # no partial tasks allowed
    return Task.objects.filter(Q(processing_node__isnull=True, auto_processing_node=True, partial=False) |
                                Q(Q(status=None) | Q(status__in=[status_codes.QUEUED, status_codes.RUNNING]),
                                  processing_node__isnull=False, partial=False) |
                                Q(pending_action__isnull=False, partial=False))

@app.task(ignore_result=True)
def process_pending_tasks():
    task_ids = get_pending_tasks().values_list('id', flat=True)
    for task_id in task_ids:
        process_task.delay(task_id)


@app.task(bind=True, time_limit=settings.WORKERS_MAX_TIME_LIMIT)
def export_raster(self, input, **opts):
    try:
        logger.info("Exporting raster {} with options: {}".format(input, json.dumps(opts)))
        tmpfile = tempfile.mktemp('_raster.{}'.format(extension_for_export_format(opts.get('format', 'gtiff'))), dir=settings.MEDIA_TMP)
        def progress_callback(status, perc):
            self.update_state(state="PROGRESS", meta={"status": status, "progress": perc})
        
        export_raster_sync(input, tmpfile, progress_callback=progress_callback, **opts)
        result = {'file': tmpfile}

        if settings.TESTING:
            TestSafeAsyncResult.set(self.request.id, result)

        return result
    except Exception as e:
        # logger.error(traceback.format_exc())
        logger.error(str(e))
        return {'error': str(e)}

@app.task(bind=True, time_limit=settings.WORKERS_MAX_TIME_LIMIT)
def export_pointcloud(self, input, **opts):
    try:
        logger.info("Exporting point cloud {} with options: {}".format(input, json.dumps(opts)))
        tmpfile = tempfile.mktemp('_pointcloud.{}'.format(opts.get('format', 'laz')), dir=settings.MEDIA_TMP)
        export_pointcloud_sync(input, tmpfile, **opts)
        result = {'file': tmpfile}

        if settings.TESTING:
            TestSafeAsyncResult.set(self.request.id, result)

        return result
    except Exception as e:
        logger.error(str(e))
        return {'error': str(e)}

@app.task(bind=True, time_limit=settings.WORKERS_MAX_TIME_LIMIT)
def export_splats(self, task_id, image_size=0):
    try:
        logger.info("Exporting splats data for {} (image size: {})".format(task_id, image_size))
        task = Task.objects.get(pk=task_id)

        # The download endpoint derives this same directory from the celery task id
        tmpdir = os.path.join(settings.MEDIA_TMP, "splats_export_{}".format(self.request.id))
        os.makedirs(tmpdir, exist_ok=True)

        def progress_callback(status, perc):
            self.update_state(state="PROGRESS", meta={"status": status, "progress": perc})

        splats.prepare_export(task, tmpdir, image_size=image_size,
                              progress_callback=progress_callback)
        result = {'output': "ok"}

        if settings.TESTING:
            TestSafeAsyncResult.set(self.request.id, result)

        return result
    except Exception as e:
        logger.error(str(e))

        result = {'error': str(e)}
        if settings.TESTING:
            TestSafeAsyncResult.set(self.request.id, result)
        return result

@app.task(bind=True, time_limit=settings.WORKERS_MAX_TIME_LIMIT)
def process_splats(self, task_id, splats_file):
    if not os.path.isfile(splats_file):
        raise Exception("Splats file not found")
        
    tmp_out = tempfile.mktemp('_model.rad', dir=settings.MEDIA_TMP)
    try:
        logger.info("Processing splats {} for task {}".format(splats_file, task_id))
        task = Task.objects.get(pk=task_id)

        if shutil.which("splat-tools") is None:
            raise Exception("splat-tools is not available")

        p = subprocess.run(["splat-tools", '--quality', '-o', tmp_out, splats_file],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if p.returncode != 0 or not os.path.isfile(tmp_out):
            raise Exception("splat-tools failed (exit code %s)" % p.returncode)

        task_splats = task.get_asset_file_or_stream('splats.rad')

        os.makedirs(os.path.dirname(task_splats), exist_ok=True)
        shutil.move(tmp_out, task_splats)

        task.refresh_from_db()
        task.update_available_assets_field()
        task.update_size()
        task.save()

        result = {'output': "ok"}

        if settings.TESTING:
            TestSafeAsyncResult.set(self.request.id, result)

        return result
    except Exception as e:
        logger.error(str(e))
        if os.path.isfile(tmp_out):
            os.unlink(tmp_out)

        result = {'error': str(e)}
        if settings.TESTING:
            TestSafeAsyncResult.set(self.request.id, result)
        return result
    finally:
        if os.path.isfile(splats_file):
            os.unlink(splats_file)

@app.task(bind=True, time_limit=settings.WORKERS_MAX_TIME_LIMIT)
def build_nxt(self, task_id):
    lock_id = 'nxt_lock_{}'.format(task_id)

    def update_lock():
        redis_client.expire(lock_id, 60)
    cancel_monitor = setInterval(10, update_lock)

    try:
        logger.info("Building NXT model for task {}".format(task_id))
        task = Task.objects.get(pk=task_id)

        input_glb = task.get_check_file_asset_path('textured_model.glb')
        if input_glb is None:
            raise Exception("GLB asset does not exist")
        if shutil.which("cnxt") is None:
            raise Exception("cnxt is not available")

        output = task.get_nxt_path()
        if not os.path.isfile(output):
            os.makedirs(os.path.dirname(output), exist_ok=True)
            tmp_out = output + ".tmp"

            # This should never happen, but just in case..
            if os.path.isfile(tmp_out):
                raise Exception(f"Could not build NXT model for task {task_id} (tmp file exists)")

            try:
                p = subprocess.Popen(["cnxt", "--progress", "-j", str(int(settings.WORKERS_MAX_THREADS)), "-o", tmp_out, input_glb],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                last_update = 0

                # Parse progress percentage from stdout
                for line in p.stdout:
                    line = line.strip()
                    if not line.endswith("%"):
                        continue
                    try:
                        progress = int(line[:-1])
                    except ValueError:
                        continue
                    now = time.time()
                    if now - last_update >= 2:
                        last_update = now
                        self.update_state(state="PROGRESS", meta={"status": "build", "progress": progress})
                
                err = p.stderr.read().strip()
                p.wait()

                if p.returncode != 0 or not os.path.isfile(tmp_out):
                    raise Exception(f"Could not build NXT model for task {task_id} (exit code {p.returncode})")

                os.replace(tmp_out, output)
            finally:
                if os.path.isfile(tmp_out):
                    os.unlink(tmp_out)

        result = {'output': "ok"}
        if settings.TESTING:
            TestSafeAsyncResult.set(self.request.id, result)
        return result
    except Exception as e:
        logger.error(str(e))

        result = {'error': str(e)}
        if settings.TESTING:
            TestSafeAsyncResult.set(self.request.id, result)
        return result
    finally:
        cancel_monitor()
        try:
            redis_client.delete(lock_id)
        except redis.exceptions.RedisError:
            pass

@app.task(ignore_result=True)
def check_quotas():
    profiles = Profile.objects.filter(quota__gt=-1)
    for p in profiles:
        if p.has_exceeded_quota():
            deadline = p.get_quota_deadline()
            if deadline is None:
                deadline = p.set_quota_deadline(settings.QUOTA_EXCEEDED_GRACE_PERIOD)

                # Notify hook if needed
                if settings.QUOTA_EXCEEDED_NOTIFY_URL is not None:
                    for i in range(1, 11):
                        try:
                            r = requests.post(
                                settings.QUOTA_EXCEEDED_NOTIFY_URL,
                                json={
                                    'username': p.user.username,
                                    'quota_used': p.used_quota(),
                                    'quota_total': p.quota,
                                    'deadline': deadline
                                },
                                timeout=10
                            )
                            r.raise_for_status()
                            break
                        except:
                            logger.warning(f"Failed to notify quota exceeded (attempt {i}): {str(e)}")
                            time.sleep(i * 2)

            now = time.time()
            if now > deadline:
                # deadline passed, delete tasks until quota is met
                logger.info("Quota deadline expired for %s, deleting tasks" % str(p.user.username))
                task_count = Task.objects.filter(project__owner=p.user).count()
                c = 0

                while p.has_exceeded_quota():
                    try:
                        last_task = Task.objects.filter(project__owner=p.user).order_by("-created_at").first()
                        if last_task is None:
                            break
                        logger.info("Deleting %s" % last_task)
                        last_task.delete()
                    except Exception as e:
                        logger.warn("Cannot delete %s for %s: %s" % (str(last_task), str(p.user.username), str(e)))
                    
                    c += 1
                    if c >= task_count:
                        break
        else:
            p.clear_quota_deadline()
