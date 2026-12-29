"""Host-configured signed access-token verification (not an OIDC login client)."""
import base64
import json
import re
import tempfile
from pathlib import Path
import time
from urllib.parse import urlsplit
from harness_sdk.signed import _openssl,_public_der,_read
from harness_service.config import _pairs

MAX_TOKEN=8192

def _decode(segment):
    if not re.fullmatch(r"[A-Za-z0-9_-]+",segment):
        raise ValueError("invalid token encoding")
    raw=base64.urlsafe_b64decode(segment+"="*(-len(segment)%4))
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode()!=segment:
        raise ValueError("noncanonical token encoding")
    return raw

def _object(segment):
    def reject(_):
        raise ValueError("invalid token value")
    result=json.loads(_decode(segment),object_pairs_hook=_pairs,parse_constant=reject)
    if not isinstance(result,dict):
        raise ValueError("invalid token object")
    return result

def subject(value):
    if not isinstance(value,str) or not 1<=len(value)<=255 or not value.isprintable():
        raise ValueError("invalid external subject")
    return value

class AccessTokenVerifier:
    """Pinned Ed25519 keys, one issuer/audience, explicit access-token type.
    No discovery, network fetch, token exchange, group-to-role mapping, or ID tokens.
    """
    def __init__(self,issuer,audience,keys):
        if (not isinstance(issuer,str) or not 1<=len(issuer)<=512 or
            not isinstance(audience,str) or not 1<=len(audience)<=256 or
            not isinstance(keys,dict) or not 1<=len(keys)<=16):
            raise ValueError("invalid identity provider")
        url=urlsplit(issuer)
        if url.scheme!="https" or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError("HTTPS identity issuer required")
        self.issuer=issuer;self.audience=audience;self._keys={}
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"key"
            for kid,path in keys.items():
                if not isinstance(kid,str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}",kid):
                    raise ValueError("invalid key identifier")
                p.write_bytes(_read(path,16384))
                self._keys[kid]=_public_der(p)

    def verify(self,token):
        try:
            if not isinstance(token,str) or not 1<=len(token)<=MAX_TOKEN:
                raise ValueError("invalid token")
            h,p,s=token.split(".")
            header=_object(h)
            if set(header)!={"typ","alg","kid"} or header["typ"]!="at+jwt" or header["alg"]!="EdDSA":
                raise ValueError("unsupported token header")
            key=self._keys[header["kid"]]
            signature=_decode(s)
            if len(signature)!=64:
                raise ValueError("invalid signature")
            with tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)
                (root/"key").write_bytes(key)
                (root/"signature").write_bytes(signature)
                (root/"message").write_bytes((h+"."+p).encode("ascii"))
                _openssl(["pkeyutl","-verify","-rawin","-pubin","-keyform","DER","-inkey",str(root/"key"),
                          "-in",str(root/"message"),"-sigfile",str(root/"signature")])
            claims=_object(p)
            now=time.time()
            iat,exp=claims["iat"],claims["exp"]
            nbf=claims.get("nbf",iat)
            if (claims["iss"]!=self.issuer or claims["aud"]!=self.audience or
                any(type(x) is not int for x in (iat,exp,nbf)) or not iat<=now<exp or not nbf<=now or
                not 0<exp-iat<=900):
                raise ValueError("claims unavailable")
            return self.issuer,subject(claims["sub"]),exp
        except (ValueError,KeyError,TypeError,OSError,UnicodeError,RecursionError):
            raise PermissionError("identity unavailable") from None
