"""Trusted worker loop, agnostic of business and Agent SDK."""
import time

from harness_service.queue import QueueRepository


class AdapterCatalog:
    """Host-defined route/adapter factories. No user-controlled imports."""
    def __init__(self):
        self._factories = {}

    def register(self, route, adapter, factory):
        key=(route,adapter)
        if key in self._factories or not callable(factory):
            raise ValueError("invalid/duplicate adapter factory")
        self._factories[key]=factory

    def build(self, session, policy, task_id):
        factory=self._factories.get((policy.route,policy.adapter))
        if factory is None:
            raise ValueError("configured adapter route unavailable")
        agent=factory(session,policy,task_id)
        if any(not callable(getattr(agent,name,None)) for name in ("start","retry","pending","decide")):
            raise ValueError("invalid agent adapter")
        return agent


class Worker:
    def __init__(self, queue: QueueRepository, token, catalog: AdapterCatalog):
        self.queue=queue
        self._token=token
        self.catalog=catalog

    def run_once(self):
        job=self.queue.claim(self._token)
        if job is None:
            return False
        runtime=self.queue.session(self._token)
        try:
            adapter=self.catalog.build(runtime,job.policy,job.task_id)
            if job.action=="start":
                task=adapter.start(job.task_id)
            elif job.action=="retry":
                task=adapter.retry(job.task_id)
            elif job.action=="resume":
                req,approved=self.queue.reviewed(self._token,job)
                task=adapter.decide(job.task_id,req,approve=approved)
            elif job.action=="inspect":
                task=runtime.get_task(job.task_id)
            else:
                raise ValueError("unsupported queue action")
            pending=adapter.pending(job.task_id) if task.status=="waiting_approval" else None
            self.queue.settle(self._token,job,pending=pending)
        except Exception:
            # Don't surface model/provider exception strings or raw credentials.
            # Running/inaccessible jobs keep their claim for explicit recovery.
            try:
                self.queue.settle(self._token,job,error=True)
            except (PermissionError,RuntimeError,ValueError):
                pass
        return True

    def serve(self, *, poll_seconds=0.5, stop=None):
        if not 0.05<=poll_seconds<=60:
            raise ValueError("poll interval out of bounds")
        while stop is None or not stop():
            if not self.run_once():
                time.sleep(poll_seconds)
