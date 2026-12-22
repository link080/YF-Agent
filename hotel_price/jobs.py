"""有界线程池：接收查询后立即返回，结果由页面轮询获取。"""
import copy
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from loguru import logger

from .service import QUERY_WORKERS, query


class QueryJobs:
    def __init__(self, handler=query, workers=QUERY_WORKERS, capacity=50, history=200, ttl=3600):
        self.handler = handler
        self.workers = workers
        self.capacity = capacity
        self.history = history
        self.ttl = ttl
        self._jobs = {}
        self._lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="hotel-query")

    def _prune(self):
        now = time.time()
        finished = [key for key, job in self._jobs.items() if job["status"] in ("completed", "failed")]
        for key in finished:
            if now - self._jobs[key]["finished_at"] > self.ttl or len(self._jobs) >= self.history:
                del self._jobs[key]

    def submit(self, payload):
        # 每份输入独立复制，后续编辑和其他任务不能改写当前查询。
        payload = copy.deepcopy(payload)
        with self._lock:
            self._prune()
            active = sum(job["status"] in ("queued", "running") for job in self._jobs.values())
            if active >= self.capacity:
                raise OverflowError(f"待处理查询已达 {self.capacity} 条，请等待部分查询完成后再提交。")
            job_id = uuid.uuid4().hex
            self._jobs[job_id] = {
                "id": job_id, "status": "queued", "created_at": time.time(),
                "started_at": None, "finished_at": None,
            }
            try:
                self._executor.submit(self._run, job_id, payload)
            except Exception:
                del self._jobs[job_id]
                raise
            return dict(self._jobs[job_id])

    def _run(self, job_id, payload):
        with self._lock:
            self._jobs[job_id].update(status="running", started_at=time.time())
        try:
            response = self.handler(payload)
            result = {"status": "completed", "response": response}
        except ValueError as exc:
            result = {"status": "failed", "error": str(exc)}
        except Exception:
            logger.exception("后台酒店查价任务失败")
            result = {"status": "failed", "error": "查询暂时失败，请重试；详细原因已记录在服务日志中。"}
        with self._lock:
            self._jobs[job_id].update(**result, finished_at=time.time())

    def snapshots(self, ids):
        with self._lock:
            self._prune()
            waiting = [key for key, job in self._jobs.items() if job["status"] == "queued"]
            positions = {key: index + 1 for index, key in enumerate(waiting)}
            return [copy.deepcopy({**self._jobs[key], "queue_position": positions.get(key, 0)})
                    if key in self._jobs else {"id": key, "status": "expired"} for key in ids]

    def shutdown(self):
        self._executor.shutdown(wait=True)
