"""Optional host-selected, non-streaming HTTP JSON-action provider.

A short-lived stdlib helper process owns each network request. The parent
enforces a wall-clock deadline and can terminate local transport on cancellation.
The remote service may still execute or bill a request after disconnect.
"""
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit

from harness_core.contracts import encode
from harness_core.execution import ModelCallFailure, ModelReply, RunPolicy


def _pairs(pairs):
    result={}
    for k,v in pairs:
        if k in result:
            raise ValueError("duplicate JSON field")
        result[k]=v
    return result


def _invalid_constant(_):
    raise ValueError("nonfinite JSON field")


def _json(raw):
    return json.loads(raw,object_pairs_hook=_pairs,parse_constant=_invalid_constant)


def _timeout(value):
    if type(value) not in (int,float) or not math.isfinite(value) or not .05<=value<=600:
        raise ValueError("model transport timeout out of bounds")
    return float(value)


def _usage(value):
    if value is None or type(value) is int and 0<=value<=10**9:
        return value
    raise ValueError("invalid provider usage")


class HTTPJsonProvider:
    """Fixed route, endpoint and model; no endpoint chosen by Agent input.

    Wire format is a deliberately limited chat-completion-style JSON contract:
    non-streaming text, one choice, no native tool calls, optional token usage.
    """
    def __init__(self, *, route, endpoint, model, api_key_file=None,
                 connect_timeout=5, read_timeout=30, total_timeout=60,
                 max_response_bytes=1048576, allow_insecure_loopback=False):
        RunPolicy(route=route,adapter="structured")
        if (type(endpoint) is not str or not 1<=len(endpoint)<=2048
                or any(not 33<=ord(c)<=126 for c in endpoint)
                or "#" in endpoint or "?" in endpoint or "\\" in endpoint):
            raise ValueError("invalid host model endpoint")
        try:
            url=urlsplit(endpoint)
            port=url.port
        except ValueError:
            raise ValueError("invalid host model endpoint") from None
        if (not url.hostname or url.username is not None or url.password is not None
                or url.scheme not in {"https","http"} or not url.path.startswith("/")
                or port==0 or type(allow_insecure_loopback) is not bool
                or (url.scheme=="http" and not (allow_insecure_loopback and url.hostname in ("127.0.0.1","::1")))):
            raise ValueError("HTTPS model endpoint required (explicit loopback HTTP for tests only)")
        if not isinstance(model,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}",model):
            raise ValueError("invalid host model identifier")
        if type(max_response_bytes) is not int or not 1024<=max_response_bytes<=1048576:
            raise ValueError("model transport response limit out of bounds")
        if api_key_file is not None:
            if not isinstance(api_key_file,(str,Path)) or not 1<=len(str(api_key_file))<=4096 or "\x00" in str(api_key_file):
                raise ValueError("invalid host credential file")
            api_key_file=str(api_key_file)
        self.route=route
        self.model=model
        self._config={"scheme":url.scheme,"host":url.hostname,"port":port,"path":url.path,
                      "api_key_file":api_key_file,"connect_timeout":_timeout(connect_timeout),
                      "read_timeout":_timeout(read_timeout),"max_response_bytes":max_response_bytes}
        self.total_timeout=_timeout(total_timeout)

    def generate(self,request,*,max_output_tokens):
        return self.generate_cancellable(request,max_output_tokens=max_output_tokens,cancel=None)

    def generate_cancellable(self,request,*,max_output_tokens,cancel):
        if type(max_output_tokens) is not int or not 1<=max_output_tokens<=100000:
            raise ValueError("invalid model output budget")
        trusted={k:request[k] for k in ("instruction","plugin_instructions","skill")}
        data={k:v for k,v in request.items() if k not in trusted}
        body=encode({"model":self.model,"stream":False,"max_tokens":max_output_tokens,
                     "messages":[{"role":"system","content":encode(trusted,1000000)},
                                 {"role":"user","content":encode(data,1000000)}]},3000000)
        raw=encode({**self._config,"body":body},4000000).encode("utf-8")
        deadline=time.monotonic()+self.total_timeout
        def check():
            if cancel is not None and cancel.is_set():
                raise ModelCallFailure("cancelled")
            if time.monotonic()>=deadline:
                raise ModelCallFailure("deadline")
        check()
        # Isolated mode and a direct script path work without installed SDKs or
        # editable imports. No secret/prompt in process args, inherited env, logs.
        env={k:os.environ[k] for k in ("SYSTEMROOT","WINDIR","SSL_CERT_FILE","SSL_CERT_DIR",
                                     "LANG","LC_ALL") if k in os.environ}
        try:
            process=subprocess.Popen([sys.executable,"-I",str(Path(__file__).with_name("_http_transport.py"))],
                stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=env)
        except OSError:
            raise ModelCallFailure("connection_failed") from None
        try:
            pending=raw
            while True:
                check()
                remaining=max(.001,deadline-time.monotonic())
                try:
                    output,_=process.communicate(input=pending,timeout=min(.05,remaining) if cancel is not None else remaining)
                    break
                except subprocess.TimeoutExpired:
                    # communicate may be continued with no additional input;
                    # it must never restart the upstream request.
                    pending=None
            check()
            if process.returncode!=0:
                raise ModelCallFailure("connection_failed")
        finally:
            if process.poll() is None:
                process.kill()
                # No descendant processes are spawned by the helper. The
                # kernel may still delay process termination in abnormal cases.
                try:
                    process.communicate(timeout=1)
                except (OSError,subprocess.TimeoutExpired):
                    for stream in (process.stdin,process.stdout):
                        if stream is not None:
                            stream.close()
        if output.startswith(b"ERR\n"):
            reason=output[4:].decode("ascii",errors="replace")
            if reason not in ModelCallFailure.REASONS:
                reason="connection_failed"
            raise ModelCallFailure(reason)
        if not output.startswith(b"OK\n") or len(output)-3>self._config["max_response_bytes"]:
            raise ModelCallFailure("invalid_response")
        reply=self._reply(output[3:])
        check()
        return reply

    @staticmethod
    def _reply(raw):
        input_tokens=output_tokens=output_bytes=None
        try:
            doc=_json(raw)
            if not isinstance(doc,dict):
                raise ValueError
            usage=doc.get("usage")
            if usage is not None:
                if not isinstance(usage,dict):
                    raise ValueError
                input_tokens=_usage(usage.get("prompt_tokens"))
                output_tokens=_usage(usage.get("completion_tokens"))
            choices=doc["choices"]
            if not isinstance(choices,list) or len(choices)!=1 or not isinstance(choices[0],dict):
                raise ValueError
            choice=choices[0]
            msg=choice["message"]
            if not isinstance(msg,dict) or msg.get("tool_calls") or msg.get("function_call") or choice.get("finish_reason")!="stop":
                raise ValueError
            content=msg["content"]
            if not isinstance(content,str):
                raise ValueError
            output_bytes=len(content.encode("utf-8"))
            action=_json(content)
            encode(action,1000000)
            return ModelReply(action,input_tokens,output_tokens)
        except (ValueError,TypeError,KeyError,UnicodeError,RecursionError,OverflowError):
            raise ModelCallFailure("invalid_response",input_tokens=input_tokens,output_tokens=output_tokens,
                                   output_bytes=output_bytes) from None
