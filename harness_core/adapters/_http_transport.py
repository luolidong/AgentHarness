"""Private stdlib transport helper. Run in an isolated, killable child process.

Only the parent supplies endpoint/config through stdin; only bounded response
bytes or a fixed error code go to stdout. No provider retries or redirects.
"""
import http.client
import json
import socket
import ssl
import sys


class TransportFailure(Exception):
    pass


def _secret(path):
    if path is None:
        return None
    try:
        with open(path,"rb") as file:
            key=file.read(4097).strip()
        if not 1<=len(key)<=4096 or any(not 33<=b<=126 for b in key):
            raise ValueError
        return key.decode("ascii")
    except (OSError,ValueError):
        raise TransportFailure("credential_unavailable") from None


def _invoke(config):
    connection=None
    try:
        key=_secret(config["api_key_file"])
        try:
            if config["scheme"]=="https":
                connection=http.client.HTTPSConnection(config["host"],config["port"],
                    timeout=config["connect_timeout"],context=ssl.create_default_context())
            else:
                connection=http.client.HTTPConnection(config["host"],config["port"],timeout=config["connect_timeout"])
            # Explicit connect covers DNS/TCP/TLS; DNS may exceed socket
            # timeout, but the supervising parent can kill this child.
            connection.connect()
        except (TimeoutError,socket.timeout):
            raise TransportFailure("connect_timeout") from None
        except (OSError,http.client.HTTPException,ValueError):
            raise TransportFailure("connection_failed") from None
        try:
            connection.sock.settimeout(config["read_timeout"])
            headers={"Content-Type":"application/json","Accept":"application/json","Accept-Encoding":"identity",
                     "Connection":"close"}
            if key is not None:
                headers["Authorization"]="Bearer "+key
            connection.request("POST",config["path"],body=config["body"].encode("utf-8"),headers=headers)
            with connection.getresponse() as response:
                if response.status!=200:
                    # Never consume/log arbitrary upstream error or Location.
                    raise TransportFailure("http_status")
                if response.getheader("Content-Encoding","identity").lower()!="identity":
                    raise TransportFailure("invalid_response")
                limit=config["max_response_bytes"]
                length=response.getheader("Content-Length")
                if length is not None:
                    try:
                        n=int(length)
                    except ValueError:
                        raise TransportFailure("invalid_response") from None
                    if n<0:
                        raise TransportFailure("invalid_response")
                    if n>limit:
                        raise TransportFailure("response_too_large")
                result=response.read(limit+1)
                if len(result)>limit:
                    raise TransportFailure("response_too_large")
                if length is not None and len(result)!=n:
                    raise TransportFailure("invalid_response")
                return result
        except (TimeoutError,socket.timeout):
            raise TransportFailure("read_timeout") from None
        except (OSError,http.client.HTTPException,ValueError):
            raise TransportFailure("connection_failed") from None
    finally:
        if connection is not None:
            connection.close()


def main():
    # Parent is trusted; bound IPC independently to prevent unexpected growth.
    try:
        raw=sys.stdin.buffer.read(4000001)
        if len(raw)>4000000:
            raise TransportFailure("invalid_response")
        config=json.loads(raw)
        result=_invoke(config)
        sys.stdout.buffer.write(b"OK\n"+result)
    except TransportFailure as exc:
        sys.stdout.buffer.write(b"ERR\n"+str(exc).encode("ascii"))
    except Exception:
        sys.stdout.buffer.write(b"ERR\nconnection_failed")


if __name__=="__main__":
    main()
