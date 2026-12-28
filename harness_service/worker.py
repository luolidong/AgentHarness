"""Trusted worker loop, agnostic of business and Agent SDK."""
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_EXCEPTION
from threading import Event, Thread

from harness_core.storage import StorageUnavailable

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
    def __init__(self, queue: QueueRepository, token, catalog: AdapterCatalog, *, events=None):
        self.queue=queue
        self._token=token
        self.catalog=catalog
        self.events=events

    def _event(self,event,**data):
        if self.events is not None:
            self.events.worker(event,**data)

    def run_once(self):
        job=self.queue.claim(self._token)
        if job is None:
            return False
        started=time.monotonic()
        self._event("worker_claimed",job=job)
        runtime=self.queue.session(self._token,job)
        stop_heartbeat=Event()
        lost_lease=Event()
        heartbeat=None
        settle_attempted=False
        settled=False
        def settle(*,pending=None,error=False):
            nonlocal settle_attempted,settled
            settle_attempted=True
            result=self.queue.settle(self._token,job,pending=pending,error=error)
            settled=True
            self._event("worker_settled",job=job,state=result.get("queue") if isinstance(result,dict) else None,
                        duration_ms=int((time.monotonic()-started)*1000))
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
            # The verified structured adapter can pass the job-local signal
            # through to a cancellable provider. Existing SDK adapters keep
            # their own transport semantics; normal shutdown still drains.
            if job.policy.adapter=="structured":
                from harness_core.adapters.structured import StructuredAgent
                if type(adapter) is StructuredAgent:
                    adapter.bind_cancellation(lost_lease)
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
                settle(pending=pending)
        except StorageUnavailable:
            # No second settlement or direct model retry on a possibly unknown
            # commit. The durable claim/ledger remains the recovery authority.
            self._event("worker_failed",job=job,duration_ms=int((time.monotonic()-started)*1000))
            raise
        except Exception:
            # Don't surface exception strings, provider data or credentials.
            self._event("worker_failed",job=job,duration_ms=int((time.monotonic()-started)*1000))
            if not lost_lease.is_set() and not settle_attempted:
                try:
                    settle(error=True)
                except (PermissionError,RuntimeError,ValueError):
                    pass
        finally:
            stop_heartbeat.set()
            if heartbeat is not None:
                heartbeat.join(timeout=1)
            if lost_lease.is_set() and not settled:
                self._event("worker_lease_lost",job=job,duration_ms=int((time.monotonic()-started)*1000))
        return True

    def serve(self, *, poll_seconds=0.5, stop=None, concurrency=1):
        """Bounded process-local lanes; stop claiming and drain on shutdown.

        Storage failures back off polling, NOT replay the same transaction.
        Non-storage errors from the queue fail the supervisor closed.
        """
        if isinstance(poll_seconds,bool) or not isinstance(poll_seconds,(int,float)) or not 0.05<=poll_seconds<=60:
            raise ValueError("poll interval out of bounds")
        if type(concurrency) is not int or not 1<=concurrency<=16:
            raise ValueError("worker concurrency must be 1..16")
        stopping=Event()
        def stopped():
            return stopping.is_set() or (stop is not None and stop())
        def delay(seconds):
            deadline=time.monotonic()+seconds
            while not stopped():
                remaining=deadline-time.monotonic()
                if remaining<=0:
                    return
                stopping.wait(min(.1,remaining))
        def lane():
            backoff=max(.25,poll_seconds)
            while not stopped():
                try:
                    processed=self.run_once()
                except StorageUnavailable:
                    self._event("worker_storage_backoff",delay_ms=int(backoff*1000))
                    delay(backoff)
                    backoff=min(60,backoff*2)
                    continue
                backoff=max(.25,poll_seconds)
                if not processed:
                    delay(poll_seconds)
        if concurrency==1:
            lane()
            return
        with ThreadPoolExecutor(max_workers=concurrency,thread_name_prefix="harness-worker") as pool:
            futures=[pool.submit(lane) for _ in range(concurrency)]
            try:
                # If one lane loses authorization or encounters an unexpected
                # failure, stop all new claims and drain active lanes.
                wait(futures,return_when=FIRST_EXCEPTION)
                for future in futures:
                    if future.done():
                        future.result()
            finally:
                stopping.set()
