"""Bounded, local JSON HTTP interface. No public provisioning/worker endpoints.

For production put behind authenticated TLS ingress and enforce network/resource
isolation; this standard-library HTTP server is a single-host reference.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import time
from uuid import uuid4
from threading import BoundedSemaphore
from urllib.parse import urlsplit

from harness_core.control import CONTROL_STORAGE_VERSION
from harness_core.storage import StorageUnavailable

MAX_BODY = 1024 * 1024
TASK_ID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
CALL_ID = r"[A-Za-z0-9_.:-]{1,256}"


class _HttpError(Exception):
    def __init__(self,status,code):
        self.status,self.code=status,code


def _unique(pairs):
    result={}
    for key,value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key]=value
    return result


def _invalid_constant(_):
    raise ValueError("nonfinite JSON")


class _Server(ThreadingHTTPServer):
    daemon_threads=True
    request_queue_size=32

    def __init__(self, address, handler, queue, *, events=None,max_connections=32):
        if type(max_connections) is not int or not 1<=max_connections<=128:
            raise ValueError("HTTP concurrency must be 1..128")
        self.queue=queue
        self.events=events
        self._slots=BoundedSemaphore(max_connections)
        super().__init__(address,handler)

    def get_request(self):
        sock,address=super().get_request()
        sock.settimeout(5)
        return sock,address

    def process_request(self,request,client_address):
        if not self._slots.acquire(blocking=False):
            try:
                rid=str(uuid4())
                request.sendall(('HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json\r\n'
                                 'Content-Length: 16\r\nConnection: close\r\nCache-Control: no-store\r\n'
                                 'X-Request-ID: '+rid+'\r\n\r\n{"error":"busy"}').encode("ascii"))
                if self.events is not None:
                    self.events.http(method="other",route="busy",status=503,duration_ms=0,request_id=rid)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request,client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self,request,client_address):
        try:
            super().process_request_thread(request,client_address)
        finally:
            self._slots.release()

    def handle_error(self,request,client_address):
        # No raw request/traceback at the transport boundary.
        pass


class _Handler(BaseHTTPRequestHandler):
    server_version="HarnessService"
    sys_version=""
    protocol_version="HTTP/1.0"

    def log_message(self,format,*args):
        # Application-level authenticated audit is the source of truth; no raw URLs.
        pass

    def send_error(self,code,message=None,explain=None):
        self._send(code,{"error":"http_error"})

    def _send(self,status,payload):
        self.close_connection=True
        is_page=isinstance(payload,tuple)
        is_metrics=isinstance(payload,bytes)
        if is_page:
            body,csp=payload
        elif is_metrics:
            body=payload
        else:
            body=json.dumps(payload,ensure_ascii=True,allow_nan=False,separators=(",",":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type","text/html; charset=utf-8" if is_page else "text/plain; version=0.0.4; charset=utf-8" if is_metrics else "application/json; charset=utf-8")
        if is_page:
            self.send_header("Content-Security-Policy",csp)
            self.send_header("Referrer-Policy","no-referrer")
        self.send_header("Content-Length",str(len(body)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Connection","close")
        self.send_header("X-Request-ID",getattr(self,"_request_id",None) or str(uuid4()))
        if status==401:
            self.send_header("WWW-Authenticate","Bearer")
        self.end_headers()
        self.wfile.write(body)

    def _token(self):
        values=self.headers.get_all("Authorization") or []
        if len(values)!=1 or len(values[0])>8199 or not re.fullmatch(r"Bearer (?:[A-Za-z0-9_-]{1,256}|[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)",values[0]):
            raise _HttpError(401,"authentication_required")
        return values[0][7:]

    def _body(self):
        if self.headers.get_all("Transfer-Encoding"):
            raise _HttpError(400,"invalid_framing")
        lengths=self.headers.get_all("Content-Length") or []
        if len(lengths)!=1 or not re.fullmatch(r"[0-9]{1,9}",lengths[0]):
            raise _HttpError(400,"invalid_content_length")
        size=int(lengths[0])
        if size>MAX_BODY:
            raise _HttpError(413,"body_too_large")
        if self.headers.get_content_type()!="application/json":
            raise _HttpError(415,"json_required")
        raw=self.rfile.read(size)
        if len(raw)!=size:
            raise _HttpError(400,"incomplete_body")
        data=json.loads(raw.decode("utf-8"),object_pairs_hook=_unique,parse_constant=_invalid_constant)
        if not isinstance(data,dict):
            raise ValueError("JSON object required")
        return data

    def _route(self,method):
        parsed=urlsplit(self.path)
        if parsed.scheme or parsed.netloc or parsed.fragment or parsed.query:
            raise _HttpError(400,"invalid_path")
        path=parsed.path
        queue=self.server.queue
        if method=="GET":
            if self.headers.get_all("Transfer-Encoding") or any(x!="0" for x in self.headers.get_all("Content-Length") or []):
                raise _HttpError(400,"unexpected_body")
            if path=="/admin":
                from harness_service.admin_ui import page
                self._route_name="admin_console"
                return 200,page()
            if path=="/livez":
                self._route_name="livez"
                return 200,{"status":"alive"}
            if path in ("/healthz","/readyz"):
                self._route_name=path[1:]
                with queue.plane._store._tx() as db:
                    version=db.execute("SELECT version FROM control_mode").fetchone()
                    if version is None or version["version"]!=CONTROL_STORAGE_VERSION:
                        raise _HttpError(503,"storage_unavailable")
                    db.execute("SELECT 1 FROM service_jobs LIMIT 1").fetchone()
                return 200,{"status":"ok"}
        token=self._token()
        if method=="GET" and path=="/v1/admin/overview":
            self._route_name="admin_overview"
            return 200,queue.session(token).admin_overview()
        if method=="GET":
            audit=re.fullmatch(r"/v1/admin/audit/([0-9]{1,19})",path)
            if audit:
                self._route_name="admin_audit"
                return 200,queue.session(token).audit_page(after=int(audit.group(1)))
        if path=="/v1/actions" or path.startswith("/v1/actions/"):
            actions=getattr(queue,"actions",None)
            if actions is None:
                raise _HttpError(404,"not_found")
            self._route_name="actions"
            if path=="/v1/actions":
                if method=="GET":
                    return 200,actions.list(token)
                keys=self.headers.get_all("Idempotency-Key") or []
                spec=self._body()
                if len(keys)!=1 or set(spec)!={"action_key","arguments"}:
                    raise ValueError("invalid action submit")
                return 202,actions.submit(token,keys[0],spec["action_key"],spec["arguments"])
            action=re.fullmatch(r"/v1/actions/("+TASK_ID+r")(/review|/compensate|/cancel)?",path)
            if action:
                aid,suffix=action.group(1),action.group(2)
                if method=="GET" and not suffix:
                    return 200,actions.get(token,aid)
                if method=="POST" and suffix=="/review":
                    spec=self._body()
                    if set(spec)!={"binding","approve"}:
                        raise ValueError("invalid action review")
                    return 202,actions.review(token,aid,spec["binding"],spec["approve"])
                if method=="POST" and suffix=="/cancel":
                    if self._body():
                        raise ValueError("empty object required")
                    return 202,actions.cancel(token,aid)
                if method=="POST" and suffix=="/compensate":
                    spec=self._body()
                    keys=self.headers.get_all("Idempotency-Key") or []
                    if len(keys)!=1 or set(spec)!={"action_key"}:
                        raise ValueError("invalid compensation request")
                    return 202,actions.compensate(token,keys[0],aid,spec["action_key"])
            raise _HttpError(404,"not_found")
        if path=="/v1/tasks":
            self._route_name="tasks"
            if method=="GET":
                return 200,queue.list(token)
            keys=self.headers.get_all("Idempotency-Key") or []
            if len(keys)!=1:
                raise ValueError("idempotency key required")
            return 202,queue.submit(token,keys[0],self._body())
        if path=="/v1/metrics/prometheus" and method=="GET":
            from harness_service.observability import prometheus_text
            self._route_name="prometheus"
            return 200,prometheus_text(queue.operations(token))
        if path=="/v1/metrics" and method=="GET":
            self._route_name="metrics"
            return 200,queue.metrics(token)
        if path=="/v1/operations" and method=="GET":
            self._route_name="operations"
            return 200,queue.operations(token)
        match=re.fullmatch(r"/v1/tasks/("+TASK_ID+r")(/.*)?",path)
        if not match:
            raise _HttpError(404,"not_found")
        task,suffix=match.group(1),match.group(2) or ""
        if method=="GET":
            if not suffix:
                self._route_name="task"
                return 200,queue.get(token,task)
            if suffix=="/pending":
                self._route_name="pending"
                return 200,queue.pending(token,task)
            if suffix=="/execution":
                self._route_name="execution"
                return 200,queue.execution(token,task)
            result=re.fullmatch(r"/result/("+CALL_ID+r")",suffix)
            if result:
                self._route_name="result"
                return 200,queue.result(token,task,result.group(1))
        elif method=="POST":
            if suffix=="/review":
                self._route_name="review"
                spec=self._body()
                if set(spec)!={"call_id","binding","approve"}:
                    raise ValueError("invalid review fields")
                return 202,queue.review(token,task,spec["call_id"],spec["binding"],spec["approve"])
            if suffix in ("/cancel","/retry"):
                self._route_name=suffix[1:]
                if self._body():
                    raise ValueError("empty object required")
                return 202,(queue.cancel if suffix=="/cancel" else queue.retry)(token,task)
        raise _HttpError(404,"not_found")

    def _handle(self,method):
        started=time.monotonic()
        self._request_id=str(uuid4())
        self._route_name="unmatched"
        try:
            status,payload=self._route(method)
        except _HttpError as e:
            status,payload=e.status,{"error":e.code}
        except PermissionError:
            status,payload=403,{"error":"forbidden"}
        except (ValueError,TypeError,UnicodeError,RecursionError):
            status,payload=400,{"error":"invalid_request"}
        except KeyError:
            status,payload=404,{"error":"not_found"}
        except StorageUnavailable:
            status,payload=503,{"error":"storage_unavailable"}
        except RuntimeError:
            status,payload=409,{"error":"state_conflict"}
        except TimeoutError:
            status,payload=408,{"error":"request_timeout"}
        except Exception:
            status,payload=500,{"error":"internal_error"}
        try:
            self._send(status,payload)
        except (OSError,ValueError):
            self.close_connection=True
        finally:
            if self.server.events is not None:
                self.server.events.http(method=method,route=self._route_name,status=status,
                    duration_ms=int((time.monotonic()-started)*1000),request_id=self._request_id)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


def make_server(queue, host="127.0.0.1", port=8080, *, events=None,max_connections=32):
    return _Server((host,port),_Handler,queue,events=events,max_connections=max_connections)
