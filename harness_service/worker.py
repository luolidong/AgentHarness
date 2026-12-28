"""Trusted worker loop, agnostic of business and Agent SDK."""
import time
from threading import Event, Thread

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
        runtime=self.queue.session(self._token,job)
        stop_heartbeat=Event()
        lost_lease=Event()
        heartbeat=None
        if job.fence is not None:
            def maintain():
                while not stop_heartbeat.wait(job.lease_seconds/3):
                    try:
                        self.queue.heartbeat(self._token,job)
                    except Exception:
                        # Never resurrect an expired claim. Fail closed and
                        # leave the database lease for authorized recovery.
                        lost_lease.set()
                        return
            heartbeat=Thread(target=maintain,name="harness-lease-heartbeat",daemon=True)
            heartbeat.start()
        try:
            adapter=self.catalog.build(runtime,job.policy,job.task_id)
            if job.fence is not None:
                from harness_core.adapters.structured import StructuredAgent
                if job.policy.adapter=="deep-agents-relational":
                    from harness_core.adapters.deep_agents import RelationalDeepHarnessAgent
                    expected=RelationalDeepHarnessAgent
                else:
                    expected=StructuredAgent
                if type(adapter) is not expected:
                    raise ValueError("leased execution requires the verified fenced adapter")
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
            if not lost_lease.is_set():
                pending=adapter.pending(job.task_id) if task.status=="waiting_approval" else None
                self.queue.settle(self._token,job,pending=pending)
        except Exception:
            # Don't surface model/provider exception strings or raw credentials.
            # Running jobs retain their claim until fenced expiry or Host recovery.
            if not lost_lease.is_set():
                try:
                    self.queue.settle(self._token,job,error=True)
                except (PermissionError,RuntimeError,ValueError):
                    pass
        finally:
            stop_heartbeat.set()
            if heartbeat is not None:
                # A late heartbeat cannot renew a released/expired claim.
                heartbeat.join(timeout=1)
        return True

    def serve(self, *, poll_seconds=0.5, stop=None):
        if not 0.05<=poll_seconds<=60:
            raise ValueError("poll interval out of bounds")
        while stop is None or not stop():
            if not self.run_once():
                time.sleep(poll_seconds)
