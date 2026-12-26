"""Alert mail through Microsoft 365 without a mailbox password (notify.send_email with
NotificationSettings.email_method "microsoft365").

An app registered in the organization's Microsoft Entra ID gets an access token for itself
(OAuth 2.0 client credentials: tenant, client id, client secret) and signs in to
smtp.office365.com with it (SMTP AUTH, SASL XOAUTH2) as the mailbox the mail comes from.
Microsoft's descriptions of both steps:

  * https://learn.microsoft.com/entra/identity-platform/v2-oauth2-client-creds-grant-flow
  * https://learn.microsoft.com/exchange/client-developer/legacy-protocols/how-to-authenticate-an-imap-pop-smtp-application-by-using-oauth

The client secret goes to TOKEN_URL's host only (no redirect is followed), the token to
SMTP_HOST only, both over TLS with the certificate checked: neither address is a setting. One
token is kept, in memory, until RENEW_S before it ends; one the mail server refuses is
forgotten, so what an admin corrects meanwhile (a permission) counts at once. Everything here
blocks: it runs in the notifications' worker threads. Standard library only.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import smtplib
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parseaddr
from typing import Any

from . import user_agent
from .i18n import _
from .logtext import one_line

# (the worldwide cloud; Microsoft doesn't document app-only SMTP for the national ones)
TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"  # noqa: S105
SCOPE = "https://outlook.office365.com/.default"
SMTP_HOST = "smtp.office365.com"
SMTP_PORT = 587   # (STARTTLS)

TIMEOUT_S = 10.0
RENEW_S = 300.0          # a token is renewed this long before it ends
ANSWER_MAX = 64 * 1024   # the most of an answer that is read
FAILED_S = 5.0           # a refused or failed request answers the mails that follow so long
TOKEN_MAX = 16 * 1024    # (Microsoft's are about 2 KB)

_TENANT = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
# names of no single organization: they have no app-only tokens
_NO_TENANTS = ("common", "organizations", "consumers")
_CLIENT_ID = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")


def tenant_ok(tenant: str) -> bool:
    """Whether `tenant` is a directory (tenant) id or a domain name."""
    return bool(_TENANT.fullmatch(tenant)) and tenant.lower() not in _NO_TENANTS


def client_id_ok(client_id: str) -> bool:
    return bool(_CLIENT_ID.fullmatch(client_id))


def mailbox(email_from: str) -> str:
    """The mailbox the mail is sent as: the address in the From setting, or ""."""
    address = parseaddr(email_from.strip())[1]
    return address if re.fullmatch(r"[^\s@\x00-\x1f\x7f]+@[^\s@\x00-\x1f\x7f]+", address) else ""


class TokenError(OSError):
    """No access token: Microsoft's sign-in service refused the request or answered something
    else. `codes`: its AADSTS error numbers. The text never holds the client secret."""

    def __init__(self, text: str, status: int = 0, codes: tuple[int, ...] = ()):
        super().__init__(text)
        self.status, self.codes = status, codes

    def shown(self) -> str:
        """What to do about it, in the page's language."""
        codes = self.codes
        if 7000222 in codes:
            return _("the client secret has expired: create a new one in the app registration "
                     "and enter it here")
        if 7000215 in codes:
            return _("the client secret is wrong (enter the secret’s value, not its ID)")
        if 700016 in codes:
            return _("the organization has no app with this client ID")
        if 90002 in codes:
            return _("there is no organization with this tenant ID")
        if 7000112 in codes:
            return _("the app is disabled in the organization")
        return _("no access token: {0}").format(str(self))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None   # (urllib raises the 3xx as an HTTPError)


def _refused(status: int, body: bytes, secret: str) -> TokenError:
    try:
        d = json.loads(body)
    except ValueError:
        d = None
    if not isinstance(d, dict):
        return TokenError(f"the token request was answered with HTTP {status}", status)
    found = d.get("error_codes")
    codes = tuple(c for c in (found if isinstance(found, list) else [])[:10]
                  if isinstance(c, int) and not isinstance(c, bool))
    # (the description's first line: the others are trace ids and the time)
    lines = str(d.get("error_description") or "").splitlines()
    text = f"HTTP {status} {d.get('error') or ''}: {lines[0] if lines else ''}"
    # (as it is, and as the request carried it: percent-encoded, either letter case)
    for form in (secret, urllib.parse.quote_plus(secret), urllib.parse.quote(secret, safe="")):
        if form:
            text = re.sub(re.escape(form), "…", text, flags=re.IGNORECASE)
    return TokenError(one_line(text)[:400].rstrip(": "), status, codes)


def request_token(tenant: str, client_id: str, secret: str) -> tuple[str, float]:
    """Ask for a new access token: (the token, seconds it is valid)."""
    if not tenant_ok(tenant):
        raise TokenError("the tenant ID is not valid")
    try:
        secret.encode("utf-8")
    except UnicodeEncodeError:
        raise TokenError("the client secret has characters that can't be sent") from None
    url = TOKEN_URL.format(tenant=urllib.parse.quote(tenant, safe=""))
    body = urllib.parse.urlencode({"client_id": client_id, "scope": SCOPE,
                                   "client_secret": secret,
                                   "grant_type": "client_credentials"}).encode("ascii")
    req = urllib.request.Request(  # noqa: S310 (TOKEN_URL)
        url, data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json", "User-Agent": user_agent()})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=TIMEOUT_S) as r:
            status, answer = r.status, r.read(ANSWER_MAX + 1)
    except urllib.error.HTTPError as e:
        with e:
            answer = e.read(ANSWER_MAX)
        raise _refused(e.code, answer, secret) from None
    try:
        d: Any = json.loads(answer) if len(answer) <= ANSWER_MAX else None
    except ValueError:
        d = None
    token = d.get("access_token") if isinstance(d, dict) else None
    if not isinstance(token, str) or not re.fullmatch(r"[\x21-\x7e]{1,%d}" % TOKEN_MAX, token):
        raise TokenError(f"the answer to the token request (HTTP {status}) has no access token",
                         status)
    try:
        valid = float(d.get("expires_in") or 0)
    except (TypeError, ValueError):
        valid = 0.0
    return token, min(max(valid, 0.0), 86400.0) if valid == valid else 0.0


_lock = threading.Lock()   # (two alerts at once: one asks, the other takes its token)
_kept: tuple[bytes, str, float] | None = None   # (whose, the token, renew at: monotonic)
_failed: tuple[bytes, Exception, float] | None = None   # (whose, why, until: monotonic)


def _whose(tenant: str, client_id: str, secret: str) -> bytes:
    return hashlib.sha256("\0".join((TOKEN_URL, tenant, client_id, secret)).encode(
        "utf-8", "surrogatepass")).digest()


def access_token(tenant: str, client_id: str, secret: str) -> tuple[str, bool]:
    """(an access token, whether it is one kept from an earlier mail). A request that fails also
    answers the mails that waited for it and those of the next FAILED_S: each on its own would
    wait for the whole timeout, one after the other."""
    global _kept, _failed
    whose = _whose(tenant, client_id, secret)
    with _lock:
        if _kept and _kept[0] == whose and time.monotonic() < _kept[2]:
            return _kept[1], True
        if _failed and _failed[0] == whose and time.monotonic() < _failed[2]:
            raise _failed[1].with_traceback(None)
        _kept = _failed = None
        asked = time.monotonic()
        try:
            token, valid = request_token(tenant, client_id, secret)
        except Exception as e:
            _failed = (whose, e, time.monotonic() + FAILED_S)
            raise
        if valid > RENEW_S:
            _kept = (whose, token, asked + valid - RENEW_S)
        return token, False


def forget(token: str) -> None:
    """Don't use `token` again (the mail server refused it)."""
    global _kept
    with _lock:
        if _kept and _kept[1] == token:
            _kept = None


def sign_in(smtp: smtplib.SMTP, user: str, token: str) -> None:
    """SMTP AUTH with XOAUTH2 as the mailbox `user`. The token goes on a line of its own, as
    in Microsoft's example: it can be too long for one with the command (RFC 4954)."""
    smtp.ehlo_or_helo_if_needed()
    if "XOAUTH2" not in smtp.esmtp_features.get("auth", "").upper().split():
        raise smtplib.SMTPNotSupportedError("SMTP AUTH XOAUTH2 not supported by server.")
    code, resp = smtp.docmd("AUTH", "XOAUTH2")
    if code == 334:
        code, resp = smtp.docmd(base64.b64encode(
            f"user={user}\x01auth=Bearer {token}\x01\x01".encode()).decode("ascii"))
        if code == 334:   # (the reason as a challenge: an empty answer ends the exchange)
            code, resp = smtp.docmd("")
    if code != 235:
        raise smtplib.SMTPAuthenticationError(code, resp)


def refused_text(e: smtplib.SMTPAuthenticationError) -> str:
    """What to do about a refused sign-in, in the page's language."""
    reason = e.smtp_error
    if isinstance(reason, bytes):
        reason = reason.decode("utf-8", "replace")
    if "SmtpClientAuthentication" in reason:
        return _("SMTP sign-in (Authenticated SMTP) is switched off for the mailbox or the "
                 "organization (SMTP {0})").format(e.smtp_code)
    return _("the mail server did not let the app send as this mailbox (SMTP {0}): check the "
             "app’s SMTP.SendAsApp permission with admin consent, its service principal in "
             "Exchange, its access to the mailbox, and that Authenticated SMTP is on for "
             "it").format(e.smtp_code)
