"""Bounded, local JSON HTTP interface. No public provisioning/worker endpoints.

For production put behind authenticated TLS ingress and enforce network/resource
isolation; this standard-library HTTP server is a single-host reference.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
from threading import BoundedSemaphore
from urllib.parse import urlsplit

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

    def __init__(self, address, handler, queue):
        self.queue=queue
        self._slots=BoundedSemaphore(32)
        super().__init__(address,handler)

    def get_request(self):
        sock,address=super().get_request()
        sock.settimeout(5)
        return sock,address

    def process_request(self,request,client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b'HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json\r\nContent-Length: 16\r\nConnection: close\r\n\r\n{"error":"busy"}')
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
        body=json.dumps(payload,ensure_ascii=True,allow_nan=False,separators=(",",":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type","application/json; charset=utf-8")
        self.send_header("Content-Length",str(len(body)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Connection","close")
        if status==401:
            self.send_header("WWW-Authenticate","Bearer")
        self.end_headers()
        self.wfile.write(body)

    def _token(self):
        values=self.headers.get_all("Authorization") or []
        if len(values)!=1 or not re.fullmatch(r"Bearer [A-Za-z0-9_-]{1,256}",values[0]):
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
            if path=="/healthz":
                with queue.plane._store._tx() as db:
                    db.execute("SELECT 1").fetchone()
                return 200,{"status":"ok"}
        token=self._token()
        if path=="/v1/tasks":
            if method=="GET":
                return 200,queue.list(token)
            keys=self.headers.get_all("Idempotency-Key") or []
            if len(keys)!=1:
                raise ValueError("idempotency key required")
            return 202,queue.submit(token,keys[0],self._body())
        if path=="/v1/metrics" and method=="GET":
            return 200,queue.metrics(token)
        match=re.fullmatch(r"/v1/tasks/("+TASK_ID+r")(/.*)?",path)
        if not match:
            raise _HttpError(404,"not_found")
        task,suffix=match.group(1),match.group(2) or ""
        if method=="GET":
            if not suffix: return 200,queue.get(token,task)
            if suffix=="/pending": return 200,queue.pending(token,task)
            if suffix=="/execution": return 200,queue.execution(token,task)
            result=re.fullmatch(r"/result/("+CALL_ID+r")",suffix)
            if result: return 200,queue.result(token,task,result.group(1))
        elif method=="POST":
            if suffix=="/review":
                spec=self._body()
                if set(spec)!={"call_id","binding","approve"}:
                    raise ValueError("invalid review fields")
                return 202,queue.review(token,task,spec["call_id"],spec["binding"],spec["approve"])
            if suffix in ("/cancel","/retry"):
                if self._body():
                    raise ValueError("empty object required")
                return 202,(queue.cancel if suffix=="/cancel" else queue.retry)(token,task)
        raise _HttpError(404,"not_found")

    def _handle(self,method):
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

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


def make_server(queue, host="127.0.0.1", port=8080):
    return _Server((host,port),_Handler,queue)
