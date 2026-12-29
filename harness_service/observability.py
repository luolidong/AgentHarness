"""Optional Host-only JSON event stream. Never log payloads or exception text."""
import json
from threading import Lock
import time
from uuid import UUID

_WORKER_EVENTS={"worker_claimed","worker_settled","worker_failed","worker_lease_lost",
                "worker_storage_backoff"}
_QUEUE_STATES={"ready","claimed","parked","blocked","done"}
_HTTP_ROUTES={"livez","readyz","healthz","tasks","metrics","operations","task",
              "pending","execution","result","review","cancel","retry","unmatched","busy","admin_console","admin_overview","admin_audit","prometheus","actions"}


def _identifier(value):
    try:
        return str(UUID(value))
    except (ValueError,TypeError,AttributeError):
        return None


class JsonEvents:
    """A thread-safe stream for trusted operator collection, not a public log API.

    Only fixed event names, bounded enums, generated IDs and numeric fields are
    accepted. No provider/HTTP exception text, headers, arbitrary paths, prompt,
    task goal, user identity, tenant label, tool arguments or results.
    """
    def __init__(self,stream):
        self._stream=stream
        self._lock=Lock()

    def _emit(self,record):
        data={"ts_ms":time.time_ns()//1_000_000,**record}
        try:
            with self._lock:
                self._stream.write(json.dumps(data,separators=(",",":"),allow_nan=False)+"\n")
                self._stream.flush()
        except (OSError,ValueError):
            # Optional telemetry must not change control-plane transitions.
            pass

    def worker(self,event,*,job=None,state=None,duration_ms=None,delay_ms=None):
        if event not in _WORKER_EVENTS:
            raise ValueError("unsupported worker event")
        data={"event":event}
        if job is not None:
            data.update(task_id=_identifier(job.task_id),claim_id=_identifier(job.claim_id))
            if job.fence is not None:
                data["generation"]=job.fence.generation
        if state in _QUEUE_STATES:
            data["queue_state"]=state
        for key,value in (("duration_ms",duration_ms),("delay_ms",delay_ms)):
            if type(value) is int and value>=0:
                data[key]=value
        self._emit(data)

    def http(self,*,method,route,status,duration_ms,request_id):
        self._emit({"event":"http_request","method":method if method in {"GET","POST"} else "other",
                    "route":route if route in _HTTP_ROUTES else "unmatched",
                    "status":status,"duration_ms":duration_ms,"request_id":_identifier(request_id)})

def prometheus_text(report):
    """Fixed-label Prometheus text export of one already-authorized snapshot.

    All samples are gauges (restores may reduce durable counts). No tenant,
    task, identity, route, provider, or arbitrary database values as labels.
    """
    lines=[]
    def family(name,values):
        lines.append("# TYPE "+name+" gauge")
        for labels,value in values:
            if type(value) is not int or value<0:
                raise ValueError("invalid metric value")
            lines.append(name+labels+" "+str(value))
    for name,key,labels in (
        ("harness_queue_jobs","queue",("ready","claimed","parked","blocked","done")),
        ("harness_tasks","tasks",("created","running","waiting_approval","failed","succeeded","cancelled","other")),
        ("harness_model_attempts","model_attempts",("reserved","succeeded","failed","overrun","other"))):
        family(name,[('{state="'+state+'"}',report[key][state]) for state in labels])
    from harness_core.actions import ACTION_STATES
    family("harness_actions",[('{state="'+state+'"}',report["actions"][state]) for state in (*ACTION_STATES,"other")])
    for key in ("enrolled","active_claims","expired_claims","unleased_claims","missing_fence_claims","recoveries"):
        family("harness_leases_"+key,[("",report["leases"][key])])
    for key in ("attempts","reported_attempts","unreported_attempts","reported_input_tokens","reported_output_tokens",
                "reserved_input_tokens","reserved_output_tokens","reserved_cost_micros","reported_cost_micros"):
        family("harness_model_usage_"+key,[("",report["model_usage"][key])])
    for key in ("count","sum","min","max"):
        value=report["model_latency_ms"][key]
        if value is not None:
            family("harness_model_latency_ms_"+key,[("",value)])
    return ("\n".join(lines)+"\n").encode("ascii")
