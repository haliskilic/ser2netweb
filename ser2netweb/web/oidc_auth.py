"""Optional OpenID Connect (OIDC) single sign-on — authorization-code flow.

Endpoints are discovered from the issuer's /.well-known/openid-configuration. The
returned id_token is validated — signature via the issuer's JWKS, plus iss / aud /
exp / nonce, its times with CLOCK_SKEW_S of tolerance — using authlib.jose (do NOT
hand-roll JWT validation). A claim (groups_claim) maps to a ser2netweb role, reusing the
LDAP group→role logic (whole group names only: ldap_auth.group_matches).

The code request carries PKCE (S256; the verifier travels in the signed state cookie).
Every address the discovery document names, and every redirect on the way, must be
https:// — http:// only to this machine's loopback address (a provider on the same host),
where nothing crosses a network — so the client secret, the code and the signing keys
never travel in clear text (InsecureEndpoint).

authlib is an OPTIONAL dependency (lazy import): absent or failing to import => OIDC
login is disabled with a log line saying which (ser2netweb.optional), and local accounts keep
working. HTTP uses stdlib urllib; the fetch/post calls are
injectable so the full flow can be tested without a real provider.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import re
import secrets
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import IO, TYPE_CHECKING, Any

from .. import optional, user_agent
from ..config import external_name
from .ldap_auth import role_for_groups  # shared group/claim -> role mapping

if TYPE_CHECKING:
    from http.client import HTTPMessage

    from starlette.requests import HTTPConnection

    from ..config import OidcSettings, User

# issuer -> (its discovery document, time.monotonic() when it was fetched)
_DISCOVERY_CACHE: dict[str, tuple[dict, float]] = {}
_DISCOVERY_TTL = 3600.0
# How far this host's clock may be off the identity provider's when an ID token's times
# (iat, nbf, exp) are checked: two minutes, as authlib's own OIDC client allows. Without
# it, a host a second behind a provider that stamps iat with the current second (such as
# Keycloak) has its sign-ins refused as "issued in the future".
CLOCK_SKEW_S = 120
_ISSUER_WARNED: set[tuple[str, str]] = set()   # (configured, discovered): logged once


class InsecureEndpoint(ValueError):
    """An address from the provider is neither https:// nor loopback http://; the text
    says which, for the log."""


class TokenEndpointError(Exception):
    """The token endpoint refused the code (an HTTP error answer); the text is for the log."""


def _loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


CALLBACK_PATH = "/auth/oidc/callback"


def redirect_uri(settings: OidcSettings, request: HTTPConnection, public_url: str = "") -> str:
    """The redirect URI a sign-in sends to the identity provider, which must have it
    registered: oidc.redirect_uri when set; else, with a public URL (Settings -> Reverse
    proxy), that URL and CALLBACK_PATH; else made from the request as it has been since
    v2.3 - X-Forwarded-Proto or the request's scheme, X-Forwarded-Host or Host, and
    CALLBACK_PATH. Forwarded and X-Forwarded-Port are not read: a working install with a
    blank redirect_uri has this value registered, and reading them would change it. Of a
    list that proxies in a row made (a, b), the first value counts: the one the browser
    used (the whole list made no usable address). Settings shows the value for its own
    request (redirect_uri_is_plain_http)."""
    configured = settings.redirect_uri.strip()
    if configured:
        return configured
    if public_url:
        return public_url + CALLBACK_PATH
    scheme = _first(request.headers.get("x-forwarded-proto")) or request.url.scheme
    host = (_first(request.headers.get("x-forwarded-host")) or request.headers.get("host")
            or request.url.netloc)
    return f"{scheme}://{host}{CALLBACK_PATH}"


def _first(value: str | None) -> str:
    return (value or "").split(",", 1)[0].strip()


def redirect_uri_is_plain_http(uri: str) -> bool:
    """`uri` is an http:// address of another host than this machine's loopback: most
    identity providers (Entra ID, Google, Okta) refuse to register such a redirect URI."""
    try:
        parts = urllib.parse.urlsplit(uri)
        host = parts.hostname or ""
    except ValueError:
        return False
    return parts.scheme.lower() == "http" and not _loopback(host)


def secure_url(url: object, what: str) -> str:
    """`url` if it is https://, or http:// to a loopback address (127.0.0.0/8, ::1,
    localhost: nothing leaves this machine — a provider on the same host). Raises
    InsecureEndpoint for anything else, such as the http:// addresses a Keycloak behind a
    TLS-terminating proxy advertises when its proxy settings are missing."""
    text = url if isinstance(url, str) else ""
    try:
        parts = urllib.parse.urlsplit(text)
        host = parts.hostname
    except ValueError:   # such as an unclosed [IPv6 address
        host = None
    if host and (parts.scheme == "https" or (parts.scheme == "http" and _loopback(host))):
        return text
    raise InsecureEndpoint(
        f"the identity provider's {what} {url!r} is not an https:// address, so OIDC sign-in "
        "is refused (the client secret, the code or the signing keys would go in clear "
        "text). Have the provider announce https:// addresses (behind a TLS proxy: its "
        "proxy / frontend URL settings)")


class _SecureRedirects(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to an address secure_url() allows."""

    def redirect_request(self, req: urllib.request.Request, fp: IO[bytes], code: int, msg: str,
                         headers: HTTPMessage, newurl: str) -> urllib.request.Request | None:
        secure_url(newurl, "redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener() -> urllib.request.OpenerDirector:
    """A new one for each request: urllib's HTTPS handler loads the CA certificates when
    it is made (Python 3.12+), and the standalone Linux binary points OpenSSL at the
    system's CA bundle (ser2netweb/standalone.py: SSL_CERT_FILE) only after this module is
    imported. One made at import would trust no provider there."""
    return urllib.request.build_opener(_SecureRedirects)


def _get_json(url: str, timeout: float = 8) -> Any:
    req = urllib.request.Request(  # noqa: S310 - https (secure_url)
        url, headers={"Accept": "application/json", "User-Agent": user_agent()})
    with _opener().open(req, timeout=timeout) as r:
        return json.loads(r.read())


def _post_form(url: str, data: dict, timeout: float = 8) -> Any:
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, method="POST",  # noqa: S310 - https (secure_url)
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "Accept": "application/json",
                                          "User-Agent": user_agent()})
    try:
        with _opener().open(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:   # an OAuth error answer: say what it was
        raise TokenEndpointError(f"the token endpoint refused the code: HTTP {e.code} "
                                 f"{_error_text(e.read(4096))}") from None


def _error_text(body: bytes) -> str:
    """An OAuth error answer (RFC 6749 5.2) for a log line: error (error_description)."""
    try:
        doc = json.loads(body)
    except ValueError:
        doc = None
    if isinstance(doc, dict) and doc.get("error"):
        text = repr(str(doc["error"])[:64])
        if doc.get("error_description"):
            text += f" ({str(doc['error_description'])[:200]!r})"
        return text
    return repr(body[:200].decode("utf-8", "replace"))


def discover(issuer: str, fetch: Callable[[str], Any] = _get_json) -> dict:
    issuer = issuer.rstrip("/")
    cached = _DISCOVERY_CACHE.get(issuer)
    if cached and (time.monotonic() - cached[1] < _DISCOVERY_TTL):
        return cached[0]
    doc = fetch(secure_url(issuer + "/.well-known/openid-configuration", "discovery document"))
    if not isinstance(doc, dict):
        raise ValueError("the discovery document is not a JSON object")
    try:   # one that can't be used is asked for again: corrected at the provider, it works
        for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            secure_url(doc.get(name), name)
    except InsecureEndpoint:
        return doc   # (refused, with its reason, where the address is used)
    _DISCOVERY_CACHE[issuer] = (doc, time.monotonic())
    return doc


def new_code_verifier() -> str:
    """A PKCE code_verifier (RFC 7636: 43-128 unreserved characters; this is 64)."""
    return secrets.token_urlsafe(48)


def code_challenge(verifier: str) -> str:
    """The S256 code_challenge of a code_verifier."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def build_authorize_url(settings: OidcSettings, redirect_uri: str, state: str, nonce: str,
                        fetch: Callable[[str], Any] = _get_json, code_verifier: str = "") -> str:
    doc = discover(settings.issuer, fetch=fetch)
    params = {
        "response_type": "code",
        "client_id": settings.client_id,
        "redirect_uri": redirect_uri,
        "scope": settings.scopes or "openid email profile",
        "state": state,
        "nonce": nonce,
    }
    if (is_google(settings.issuer) and len(settings.allowed_domains) == 1
            and (domain := domain_name(settings.allowed_domains[0]))):
        params["hd"] = domain   # (Google offers its accounts first; admission() decides)
    if code_verifier:
        params.update(code_challenge=code_challenge(code_verifier), code_challenge_method="S256")
    endpoint = secure_url(doc.get("authorization_endpoint"), "authorization endpoint")
    return endpoint + ("&" if "?" in endpoint else "?") + urllib.parse.urlencode(params)


def _expected_issuer(settings: OidcSettings, doc: dict, log: Callable[[str], None]) -> str:
    """The iss the ID token must carry: the discovery document's issuer. One that is not
    the configured issuer URL is logged once (reaching a provider through another URL than
    its public one is common, so it is no reason to refuse)."""
    configured = settings.issuer.rstrip("/")
    issuer = str(doc.get("issuer") or configured)
    if issuer.rstrip("/") != configured and (configured, issuer) not in _ISSUER_WARNED:
        _ISSUER_WARNED.add((configured, issuer))
        log(f"WARNING: OIDC: the discovery document of {configured!r} names the issuer "
            f"{issuer!r}; ID tokens must come from {issuer!r}. If that is not the same "
            f"provider under another address, correct the issuer URL in Settings → Single "
            f"sign-on (OIDC)")
    return issuer


def complete(settings: OidcSettings, redirect_uri: str, code: str, nonce: str,
             logger: Callable[[str], None] | None = None,
             fetch: Callable[[str], Any] = _get_json,
             post: Callable[[str, dict], Any] = _post_form,
             code_verifier: str = "") -> dict | None:
    """Exchange the auth code for tokens and validate the id_token. Returns the
    verified claims, or None on any failure (never raises). code_verifier: the PKCE
    verifier of this sign-in (none for a state cookie from before PKCE was sent)."""
    log = logger or (lambda _m: None)
    try:
        from authlib.jose import JsonWebKey, jwt
        from authlib.jose.errors import ExpiredTokenError, InvalidTokenError
    except Exception as e:  # not only ImportError (e.g. an authlib without authlib.jose)
        log(f"OIDC sign-in disabled: {optional.problem(e, 'authlib')}")
        return None
    try:
        doc = discover(settings.issuer, fetch=fetch)
        request = {
            "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
            "client_id": settings.client_id, "client_secret": settings.client_secret,
        }
        if code_verifier:
            request["code_verifier"] = code_verifier
        token = post(secure_url(doc.get("token_endpoint"), "token endpoint"), request)
        id_token = token.get("id_token")
        if not id_token:
            log("OIDC: token response had no id_token")
            return None
        jwks = JsonWebKey.import_key_set(fetch(secure_url(doc.get("jwks_uri"), "jwks_uri")))
        claims = jwt.decode(id_token, jwks, claims_options={   # checks the signature
            "iss": {"essential": True, "value": _expected_issuer(settings, doc, log)},
            "aud": {"essential": True, "value": settings.client_id},
            "exp": {"essential": True},        # OIDC Core: an ID token always expires
        })
        try:
            claims.validate(leeway=CLOCK_SKEW_S)   # exp / iat / nbf
        except (ExpiredTokenError, InvalidTokenError) as e:
            log(f"OIDC: the ID token was refused ({e}): {_clock_hint(claims)}")
            return None
        if nonce and claims.get("nonce") != nonce:
            log("OIDC: nonce mismatch (possible replay)")
            return None
        return dict(claims)
    except (InsecureEndpoint, TokenEndpointError) as e:
        log(f"OIDC sign-in failed: {e}")
        return None
    except Exception as e:  # discovery/token/JWKS/JWT failure -> denied
        log(f"OIDC authentication failed: {type(e).__name__}: {e}")
        return None


def _clock_hint(claims: Mapping[str, Any]) -> str:
    """How far this host's clock seems off the provider's, for a token refused for its
    times. The provider issued it (iat, under a signature already checked) a moment ago
    by its own clock, so now - iat is about the difference between the two clocks."""
    iat = claims.get("iat")
    if isinstance(iat, bool) or not isinstance(iat, (int, float)):
        return "check that this server's clock is right (time synchronisation, NTP)"
    offset = round(time.time() - iat)
    where = f"{-offset} s behind" if offset < 0 else f"{offset} s ahead of"
    return (f"this server's clock is about {where} the identity provider's ({CLOCK_SKEW_S} s "
            f"are allowed): check the time synchronisation (NTP) of this server and of the "
            f"provider")


GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")


def is_google(issuer: object) -> bool:
    return isinstance(issuer, str) and issuer.strip().rstrip("/").lower() in GOOGLE_ISSUERS


_DOMAIN = re.compile(r"(?=.{1,253}\Z)(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\.)*"
                     r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")


# letters the IDNA codec here (2003) and the domain registries (2008) read differently: "ß" is
# "ss" for one and a letter of its own for the others, the joiners vanish for one
_IDNA_DIFFERS = frozenset("ß\u03c2\u200c\u200d")


def domain_name(text: object) -> str:
    """A domain in the spelling it is compared in (lower case, letters outside ASCII
    IDNA-encoded, without "@" before it or a dot after it), or "" when `text` is none, or one
    whose encoding could be another domain's (_IDNA_DIFFERS, or one that doesn't decode to what
    was given): that has to be written as registered (xn--...)."""
    if not isinstance(text, str):
        return ""
    name = unicodedata.normalize("NFC", text.strip().removeprefix("@").removesuffix(".").lower())
    if not name.isascii():
        try:
            encoded = name.encode("idna")
            if _IDNA_DIFFERS & set(name) or encoded.decode("idna") != name:
                return ""
            name = encoded.decode("ascii")
        except UnicodeError:
            return ""
    return name if _DOMAIN.fullmatch(name) else ""


def split_claim(entry: str) -> tuple[str, str]:
    """A required claim, "name=value" (the value may hold "="): (name, value); ("", "") when it
    is none."""
    name, eq, value = entry.partition("=")
    name, value = name.strip(), value.strip()
    return (name, value) if eq and name and value else ("", "")


def _claim_values(value: object) -> list[str]:
    """A claim's value(s) as text: a list's entries, true / false and whole numbers as JSON
    writes them; anything else (an object, null) has none."""
    out = []
    for v in value if isinstance(value, (list, tuple)) else [value]:
        if isinstance(v, bool):
            out.append("true" if v else "false")
        elif isinstance(v, (str, int)):
            out.append(str(v))
    return out


def admission(claims: Mapping[str, Any], settings: OidcSettings) -> str:
    """"" when the settings let this account sign in, whatever its groups; else why not (in
    English, for the log). Every required claim must be in the ID token, spelled as set. The
    account's domain must be one of the allowed ones, a sub-domain is another one: for Google
    the hd claim's (its Workspace organization: a private Google account can have an e-mail
    address of any domain), else the e-mail address's, which the provider must have marked as
    verified. A claim that is missing, or a setting that can't be read, admits nobody."""
    for entry in settings.required_claims:
        name, value = split_claim(entry)
        if not name:
            return f"the required claim {entry[:100]!r} is not name=value"
        if name not in claims:
            return f"the ID token has no claim {name!r} (required: {value[:100]!r})"
        if value not in _claim_values(claims[name]):
            return f"the claim {name!r} is not {value[:100]!r}, as required"
    if not settings.allowed_domains:
        return ""
    allowed = {domain_name(d) for d in settings.allowed_domains} - {""}
    if is_google(claims.get("iss")) or is_google(settings.issuer):
        if not claims.get("hd"):
            return ("the ID token has no hd claim: a Google account outside any Google "
                    "Workspace organization")
        domain, what = domain_name(claims["hd"]), "the hd claim's domain"
    else:
        email, verified = claims.get("email"), claims.get("email_verified")
        if not isinstance(email, str) or "@" not in email:
            return ("the ID token has no e-mail address to check against the allowed domains "
                    "(scope email; a required claim can be used instead)")
        if verified is not True and str(verified).strip().lower() != "true":
            return ("the provider does not say that the e-mail address is verified "
                    "(email_verified), so its domain doesn't count; with Entra ID use the "
                    "required claim tid=<tenant ID> instead of allowed domains")
        domain, what = domain_name(email.rpartition("@")[2]), "the e-mail address's domain"
    if domain and domain in allowed:
        return ""
    return f"{what} {domain[:100]!r} is not one of the allowed domains"


def open_to_google(settings: OidcSettings) -> bool:
    """Any Google account may get in: Google as the provider, a default role (Google sends no
    groups) and neither a domain nor a claim asked for (unless the app's consent screen at
    Google is internal, which can't be seen from here)."""
    return bool(settings.enabled and is_google(settings.issuer) and settings.default_role
                and not settings.allowed_domains and not settings.required_claims)


def _says_false(value: object) -> bool:
    return value is False or (isinstance(value, str) and value.strip().lower() == "false")


def _username(claims: dict, settings: OidcSettings) -> tuple[str, str]:
    """(the user's name, "") or ("", why the ID token gives none)."""
    for key in (settings.username_claim, "preferred_username", "email", "sub"):
        value = claims.get(key)
        if value:
            if key == "email" and _says_false(claims.get("email_verified")):
                # no fall-back to sub either: that would be another account
                return "", (f"the ID token names the user by the e-mail address {str(value)!r}, "
                            f"which the provider has not verified (email_verified: false)")
            return external_name(value), ""
    return "", "the ID token names no user"


def username_from_claims(claims: dict, settings: OidcSettings) -> str:
    """The user's name: the username_claim, else preferred_username, email or sub,
    spelled as LDAP/OIDC account names are kept (config.external_name). An e-mail address
    the provider says it has not verified (email_verified: false; a missing claim is
    fine — Entra ID rarely sends it) names nobody: ""."""
    return _username(claims, settings)[0]


def no_username_reason(claims: dict, settings: OidcSettings) -> str:
    """Why username_from_claims() gave "", for the log."""
    return _username(claims, settings)[1] or "the ID token names no user"


def identity(claims: Mapping[str, Any], settings: OidcSettings) -> tuple[str, str]:
    """Who the ID token is about, beyond a name that may change hands: ("<issuer> <client id>",
    `sub`), as User.oidc_from and oidc_sub keep it. `sub` "": it names nobody."""
    sub = claims.get("sub")
    return (f"{claims.get('iss') or settings.issuer} {settings.client_id}"[:1000],
            sub if isinstance(sub, str) and len(sub) <= 255 else "")


def noted_here(user: User, settings: OidcSettings) -> bool:
    """Whether User.oidc_from is the provider and client set now: by the issuer's address, or
    the name its discovery document gives itself. While that was not read (after a restart),
    by the address that was set when the account was noted (User.oidc_url)."""
    issuer, _space, client = user.oidc_from.rpartition(" ")
    configured = settings.issuer.strip().rstrip("/")
    cached = _DISCOVERY_CACHE.get(configured)
    if cached:
        here = issuer.rstrip("/") in (configured, str(cached[0].get("issuer") or "").rstrip("/"))
    else:
        here = configured in (issuer.rstrip("/"), user.oidc_url)
    return here and client == settings.client_id


def short_sub(sub: str) -> str:
    """A `sub` for the log: enough of it to compare with the provider's."""
    return repr(sub if len(sub) <= 16 else f"{sub[:8]}…{sub[-4:]}") if sub else "none"


def groups_from_claims(claims: dict, settings: OidcSettings) -> list[str]:
    """The values of the groups claim (a list, or one value)."""
    groups = claims.get(settings.groups_claim) or []
    if not isinstance(groups, (list, tuple)):
        groups = [groups]
    return [str(g) for g in groups]


def role_from_claims(claims: dict, settings: OidcSettings) -> str | None:
    return role_for_groups(groups_from_claims(claims, settings), settings)
