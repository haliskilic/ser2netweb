"""AWS Signature Version 4 (the Authorization header), as S3 and the S3-compatible stores
(MinIO, Ceph, Wasabi, Backblaze B2, Cloudflare R2, ...) take it: standard library only.

    headers = sign("PUT", "/bucket/key", {}, {"host": "s3.example.com"}, payload_sha256,
                   access_key, secret_key, "eu-central-1", "s3", amz_date)

Checked against AWS's published examples (tests/history/test_history_archive.py). For S3 the path
is encoded once (uri_encode with "/" kept) and the payload's SHA-256 goes into the
x-amz-content-sha256 header too.
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import urllib.parse
from typing import Optional

ALGORITHM = "AWS4-HMAC-SHA256"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
UNSIGNED = "UNSIGNED-PAYLOAD"


def uri_encode(text: str, keep_slash: bool = True) -> str:
    """RFC 3986 encoding as SigV4 wants it: everything but A-Z a-z 0-9 - . _ ~ (and "/" in
    a path) as %XX of its UTF-8 bytes."""
    return urllib.parse.quote(text, safe="/-_.~" if keep_slash else "-_.~")


def amz_date(when: Optional[datetime.datetime] = None) -> str:
    """"20261213T095800Z" (now in UTC by default)."""
    t = when or datetime.datetime.now(datetime.timezone.utc)
    return t.astimezone(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def signing_key(secret_key: str, date: str, region: str, service: str) -> bytes:
    """kSigning of the day (date: "20261213")."""
    def mac(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    return mac(mac(mac(mac(("AWS4" + secret_key).encode("utf-8"), date), region), service),
               "aws4_request")


def canonical_query(query: dict[str, str]) -> str:
    return "&".join(f"{uri_encode(k, False)}={uri_encode(v, False)}"
                    for k, v in sorted(query.items()))


def canonical_request(method: str, path: str, query: dict[str, str],
                      headers: dict[str, str], payload_hash: str) -> tuple[str, str]:
    """(the canonical request, the signed headers). `path` is encoded already (as it goes
    on the request line); header names are compared in lower case, values trimmed."""
    canon = {k.strip().lower(): " ".join(str(v).split()) for k, v in headers.items()}
    names = sorted(canon)
    signed = ";".join(names)
    text = "\n".join([method.upper(), path or "/", canonical_query(query),
                      "".join(f"{n}:{canon[n]}\n" for n in names), signed, payload_hash])
    return text, signed


def string_to_sign(stamp: str, scope: str, request: str) -> str:
    return "\n".join([ALGORITHM, stamp, scope,
                      hashlib.sha256(request.encode("utf-8")).hexdigest()])


def authorization(method: str, path: str, query: dict[str, str], headers: dict[str, str],
                  payload_hash: str, access_key: str, secret_key: str, region: str,
                  service: str, stamp: str) -> str:
    """The Authorization header's value of a request whose `headers` (the ones to sign:
    host and x-amz-date at least) are final. stamp: x-amz-date's value."""
    date = stamp[:8]
    scope = f"{date}/{region}/{service}/aws4_request"
    request, signed = canonical_request(method, path, query, headers, payload_hash)
    signature = hmac.new(signing_key(secret_key, date, region, service),
                         string_to_sign(stamp, scope, request).encode("utf-8"),
                         hashlib.sha256).hexdigest()
    return (f"{ALGORITHM} Credential={access_key}/{scope}, SignedHeaders={signed}, "
            f"Signature={signature}")


def sign(method: str, path: str, query: dict[str, str], headers: dict[str, str],
         payload_hash: str, access_key: str, secret_key: str, region: str,
         service: str = "s3", stamp: Optional[str] = None) -> dict[str, str]:
    """`headers` with x-amz-date, x-amz-content-sha256 (S3) and Authorization added."""
    out = dict(headers)
    out["x-amz-date"] = stamp or amz_date()
    if service == "s3":
        out["x-amz-content-sha256"] = payload_hash
    out["Authorization"] = authorization(method, path, query, out, payload_hash, access_key,
                                         secret_key, region, service, out["x-amz-date"])
    return out


__all__ = ["ALGORITHM", "EMPTY_SHA256", "UNSIGNED", "uri_encode", "amz_date", "signing_key",
           "canonical_request", "string_to_sign", "authorization", "sign"]
