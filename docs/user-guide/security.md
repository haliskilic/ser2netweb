---
title: "Security: passwords, TLS, roles, network"
description: "The web UI binds to 127.0.0.1 and needs a password by default: TLS, allowed clients, roles, two-factor sign-in, sessions, secrets, before opening it up."
---

**🌐 [Türkçe](../tr/kilavuz/security.md) · [English](security.md)**

# Security

The UI is **password-protected by default** and binds to **127.0.0.1** by default.
Exposing it to the network requires an explicit IP choice at startup and warns when
bound without TLS. For LAN deployments, use TLS (`admin_ui.tls_*`) and per-mapping
`allowed_client_ips`. Raw TCP is plaintext — be careful on untrusted networks. A bare
`0.0.0.0`/`::` in an allow/priority list means "any client", IPv4 and IPv6 alike;
`0.0.0.0/0` is every IPv4 client and `::/0` every IPv6 one. An IPv4-mapped entry
(`::ffff:192.168.1.0/120`) matches the IPv4 addresses it maps. An entry that is no IP address
or network (a host name, a range, a comma-joined list — only a hand-edited `config.json` can
have one, every edit refuses it) is left out, which the start-up log, the mapping's start and
its edit form say; an allow-list with no usable entry at all refuses every client (before
2.9.0 it admitted everyone). A mapping's serial port is a
device path or COM name only; pyserial URL handlers (`socket://`, `rfc2217://`, `spy://`,
`loop://`, ...) are not accepted as a port.

**Per-mapping TLS:** a TLS listener (TCP server, Modbus gateway) presents its certificate and
key; with a **Client CA certificate file** (`network.tls_client_ca`) it takes only clients
whose certificate chains to a certificate in that file (mutual TLS, as stunnel `verify` or
Modbus/TCP Security clients expect) and logs each client's certificate subject; the
allow-list is still checked first. A connect-out link logs the SHA-256 fingerprint of the
server's certificate at every connect and checks it with a **CA certificate file**
(`network.tls_ca`: the certificate must chain to it and name the remote host) and/or a
**server certificate fingerprint** (`network.tls_fingerprint`; list the new one too before
a certificate change); its certificate and key are optional and presented to a server that
asks for a client certificate. **Without a CA file or a fingerprint, connect-out TLS only
encrypts:** anyone on the network path can pose as the server. A CA file is PEM (one or more
certificates) or DER, and any certificate in it is trusted, a self-signed server's own one
too. An encrypted key needs its password (**TLS key password**, `network.tls_key_password`;
`admin_ui.tls_key_password` for the admin UI, *Key password* under Settings → Admin TLS):
ser2netweb never
asks for one on the console, and without it the mapping, or the start for the admin UI's
key, fails with an error that says so. The form and the REST API load a mapping's files when
it is saved and refuse a key that is the admin UI's own; the form never shows the stored
key password, and the REST API masks it for a viewer token.
**Uploading the files in the browser** (admins): instead of copying files onto the host,
*Upload a certificate and key from this computer…* under Settings → Admin TLS takes the
admin UI's pair, sets it and serves it to new connections at once; in a mapping's form
(its **TLS** section), *Upload TLS files from this computer…* takes a certificate with its key and / or the CA
file of the field it stands next to, and puts their paths into the form's fields (they
apply when the form is applied). PEM files of at most 256 KB each (a CA file may be DER).
Before anything is kept they are loaded as ser2netweb will load them: a key that is not the
certificate's, an encrypted key without its password or a CA file without a certificate
is refused, and so is the admin UI's key for a mapping (or a mapping's for the admin UI),
also as a copy written another way or with another certificate (the public keys are
compared). They are kept in the data folder's `tls/` as `uploaded-<hash>-cert.pem` /
`-key.pem` / `-ca.pem`, each named by its own hash (an upload never replaces a key in use),
readable only by the account ser2netweb runs as, and every upload is in the
audit log (`admin_tls_upload`, `tls_upload`). Files uploaded earlier stay there until you
delete them (a configuration backup may still name them); the path fields work as before
for files that are already on the host. Where certificates can't be managed, a VPN
(WireGuard) or an stunnel in front of an untrusted network is the alternative.

**HSTS:** with admin TLS, pages and REST API answers carry `Strict-Transport-Security` with
a `max-age` of one year. A browser that trusts the certificate and reaches the UI by host
name (not by IP address, and not after clicking through a certificate warning) then uses
only https:// for that name, on every port, for that long after each visit: other plain-HTTP
or self-signed web UIs on the same name stop opening in it, and so does this one once its
TLS is switched off. **Settings → Admin TLS → HSTS max-age** (`admin_ui.hsts_max_age`, 0 to
63072000 seconds) changes it at once; 0 sends `max-age=0`, which makes browsers forget it.
Before switching TLS off, set 0 and let the users open the UI once.

**The admin UI's certificate:** Settings → *Admin TLS (HTTPS)* shows the configured certificate's
name, its other names and when it is valid (UTC), flagged when it has ended, isn't valid
yet or ends within 30 days; the start-up log has the same line (a WARNING then), for a
self-signed certificate and a CA-issued one alike. *Generate a self-signed certificate*
makes one valid for 825 days in all, from a day before now, so clients whose clock is a
little behind accept it at once (a source install without the `cryptography` package
uses the `openssl` command, whose certificate starts now). Its dates come from the
server's clock: made while that clock is wrong, the certificate looks expired or not yet
valid to clients whose clock is right, so the page warns when the clock reads earlier than
it can (see [*Time synchronisation*](service.md#time-synchronisation)).

**Connection limits:** on a TLS mapping, a host not in `allowed_client_ips` is closed before
the TLS handshake; a handshake must be over within 15 s, and at most 32 run at once from one
address (128 in all). More connections wait up to 15 s for one of those to end (at most 64
from one address, 256 in all), so a client's burst of reconnects is served rather than
refused. Capacity, `kick_old_user` and the "Busy" line still come after the handshake. The admin UI closes a connection that sends no complete request head within
`admin_ui.request_timeout_s` (10 s) of connecting or of its last response, whose request
body then stops coming (the body gets that time plus a second per KiB that arrives), or
whose client takes nothing of a response for that long (a console WebSocket is not
timed), and takes at most `admin_ui.max_connections` (256) connections
at once, `admin_ui.max_connections_per_ip` (64) from one address; its TLS handshake has the
same limits as a mapping's. An IPv6 client counts by its /64 network for these
per-address limits (a host can use any address of its /64). These keys are in
`config.json` only (0 = no limit); behind a reverse proxy every user has the proxy's
address, so raise the per-address limit if needed. When the process gets close to its open-file limit, new connections (to any
mapping or the UI) are refused with a log line, so serial ports, logs and the
configuration keep the files they need.

**UDP mappings:** `allowed_client_ips` is checked for every datagram, but what it checks is
the datagram's source address, which a sender on the network can forge, so for UDP it is no
authentication. Without a reply address, any allowed sender (or one forging an allowed
address) takes the device's output over with a single datagram, even on a read-only
mapping; the log notes each change of sender (at most once a minute). Set a **reply
address** to keep the output on the right host. On untrusted networks use a TCP mapping with
TLS, or a firewall.

**MQTT commands (Modbus edge mode):** writable points take values from any client the
broker lets publish to `<topic>/<point>/set` or, for Sparkplug B, to
`spBv1.0/<group>/NCMD/<node>` and `spBv1.0/<group>/DCMD/<node>/<device>`. ser2netweb does not
authenticate these clients itself, and `allowed_client_ips` covers only the Modbus/TCP port,
so the broker's access rules (ACLs) are the authorization: let only the clients that must
switch outputs publish to the command topics, and connect to the broker with TLS and a
username/password. **Read-only** refuses every write. The dashboard marks a mapping that
takes MQTT writes with **CMD**, and with **CMD ⚠** (plus a warning in its log at start)
when its broker connection has no TLS or no username. The same holds for a serial mapping
that writes `<topic>/tx` to the device (**CMD** too). A Mosquitto `acl_file` for the base
topic `plant/line3`, for example:
```
user ser2netweb
topic readwrite plant/line3/#
user scada
topic write plant/line3/+/set
topic read plant/line3/#
user historian
topic read plant/line3/#
```

**Open access (optional):** for trusted networks only, an admin can untick "Require
login" under **Settings → Web UI access** and give visitors a role (`viewer` read-only /
`operator` / `admin`). Signing in still works (you get your own role), RBAC and CSRF
apply unchanged, and the **REST API always needs its token**. Open access is honoured
only when the UI is reached by **IP address, `localhost` or this machine's own name** —
requests via any other host name (e.g. a malicious page doing DNS rebinding) are sent to
the login page. Behind a reverse proxy, the proxy must pass the original name in
`X-Forwarded-Host` (otherwise keep login on). **Other LAN-cluster nodes** are only shown
and managed after signing in, and open consoles are closed when access is revoked or the
role changes. While it is on, the UI shows a warning and startup logs it.

**Sign-in notice (optional):** **Settings → Web UI access → Sign-in notice** sets a text the
sign-in and first-run setup pages show before anyone signs in — a privacy notice, or the
system-use notification that IEC 62443 (SR 1.12) and NIST SP 800-53 (AC-8) ask for — plus an
optional http(s) link to the full text. It is plain text (line breaks kept, at most 2000
characters, never HTML; `admin_ui.login_notice`, `admin_ui.login_notice_url`); with open
access, visitors who don't sign in find it under *Notice* in the top bar. Changes are
audited (`login_notice_set`). None is set by default.

**AI assistants (MCP):** `/mcp` is off by default (*Settings → AI assistants*, `admin_ui.mcp`;
`mcp_set` in the audit log). It takes only REST API tokens, never a session, and refuses pages of
other sites (`Origin`, `Sec-Fetch-Site`) and host names that aren't this machine's or the public
URL's (DNS rebinding). With an ordinary token its tools only read, with the token's role. What a device
sent is marked as data and cleaned of escape sequences and invisible characters, which lowers the risk
of prompt injection but doesn't end it: [AI assistants](ai-assistants.md#before-you-use-it).

**Assistant tokens** (3.14.0; *Settings → Assistant tokens*) are the only tokens with which an
assistant or a test rig may act on a line without an operator's role. What limits them, over MCP and
the REST API alike:

- They reach the lines they name, and there the rights they were given: read, send, reset, run,
  restart. Everything else is refused, and a foreign line is answered like one that doesn't exist.
- Every right to do something needs the right to read. It can ask first: a person sees the exact bytes,
  or a saved sequence's steps and values (a personal one's too), and says yes or no. An assistant
  token can't approve anything, not its own requests either.
- With open access for operators, anybody who reaches the web UI can say that yes, from the assistant's
  own computer too. Require a login before you make a token that asks.
- The right to run saved sequences is as narrow as their parameters. One that takes any text lets an
  assistant type anything (`1; setenv bootcmd …`): give it choices, a kind or a pattern
  ([Console](console.md)). The values are shown to whoever is asked and are kept in the audit log, so
  passwords don't belong there.
- They end by themselves, after 30 days unless their maker says otherwise. One that belongs to an account
  stops when the account is deleted, suspended or no longer an operator; an LDAP or SSO account's rests
  after 30 days without a sign-in (`assistant_token_idle_days`; `0`: never).
- One made over the REST API is revoked with the token it was made with: an account's access token, a
  named token or the main one.
- A person who types or acts on a line takes it from them and ends every permission given there. A job
  that somebody else started runs to its end, and no approval changes that.
  Operators keep them off a line, or pause all of them with one click; both outlast a restart. Any change
  of a token ends what it is doing.
- Admins see, pause and revoke everybody's and can switch the whole kind off
  (`"assistant_tokens_enabled": false`). Only the tokens' SHA-256 is kept (`assistant_tokens` in
  `config.json`). A backup brings them back only with the accounts, and its preview lists them; one that
  is paused now stays paused. A release before 3.14.0 ignores them and drops them when it writes the file.
- The audit log has every change of a token (`assistant_token_create`, `_edit`, `_pause`, `_resume`,
  `_revoke`), every action and every approval; past 60 records a minute, the rest of one token's are
  summed up in one (`assistant_actions`).

A mapping's TCP port is not limited by them: whoever reaches it can use it, so give it **Allowed client
IPs**. More in [what stays a matter of trust](ai-lab.md#what-stays-a-matter-of-trust).

The ordinary access tokens of LDAP and SSO accounts can rest the same way: *Settings → Access tokens*,
`personal_token_idle_days`, off (`0`) by default.

**Requests from other sites:** a change (any POST, PUT, PATCH or DELETE of the web UI) is
refused with 403 when the browser says a page of another site sent it: `Sec-Fetch-Site`
other than `same-origin` (or `none`: typed into the address bar), or an `Origin` that isn't
the address the UI was reached by —
another port of the same host and a sibling subdomain count as other sites. This comes on
top of the CSRF token, which is new after every sign-in and sign-out and lasts as long as
the session. Behind a reverse proxy, the proxy must pass the address the browser uses as
`Host` or `X-Forwarded-Host`, port included, or that address must be the public URL
(Settings → Reverse proxy); all.log names the refused `Origin` and the address the UI saw.
Scripts that send no `Origin` header, the REST API and cluster peers are not affected.

**Behind a reverse proxy:** the console and hex-view WebSockets are checked the same way: a
browser's handshake is accepted when it says it comes from this UI's own page
(`Sec-Fetch-Site: same-origin`, sent over HTTPS) or when its `Origin` is the address in
`Host`, `X-Forwarded-Host` or `Forwarded: host=`, port included, or the public URL. So a
proxy must pass the browser's address on — nginx `proxy_set_header Host $http_host;`,
Apache `ProxyPreserveHost On`, IIS ARR `preserveHostHeader` (Caddy and Traefik do it by
default) — and pass WebSocket upgrades through; over plain HTTP (but to `localhost`)
browsers send no `Sec-Fetch-Site`, so there the address is all that counts. all.log names a refused
`Origin` once a minute, with the addresses the UI saw. **Settings → Reverse proxy** has
the rest: the **public URL** (the address users open; its origin counts as the UI's own,
a blank SSO redirect URI is made from it, notifications link to it, and a path in it —
`https://gw.example.com/ser2netweb` — serves the UI under that path too, with cookies of its
own there, while `/` keeps working directly), the **trusted proxies** (only from them are
`X-Forwarded-For` and `X-Forwarded-Proto` believed — none by default; up to 2.8.1 every
connection from `127.0.0.1` / `::1` was believed) and HSTS through the proxy (off by
default). The cookies are Secure whenever the browser used HTTPS, also through a TLS proxy
that sends `X-Forwarded-Proto: https`. `SER2NETWEB_PUBLIC_URL` / `SER2NETWEB_TRUSTED_PROXIES` set
them for one run instead; `FORWARDED_ALLOW_IPS` still works. Examples for nginx, Apache,
Caddy, Traefik and IIS, and what all.log says when something is missing:
[docs/REVERSE-PROXY.md](../REVERSE-PROXY.md).

**Passwords** of local accounts are stored as scrypt hashes (N=2^14, r=8, p=5, OWASP's
minimum; the hash names its cost, so the cost can be raised later). A hash made by 2.8.1 or
older keeps working and is renewed with today's cost at that account's next sign-in (its
sessions stay; `config.json` is saved and kept in `backups/`, as every save). Passwords are
compared as Unicode NFKC: a letter with its accent as one character or two (text pasted
from macOS or a PDF), a no-break space and a space, full-width forms are the same password.
A directory (LDAP) gets the password exactly as typed. **Going back to 2.8.1 or older:**
those versions can't read the hashes 2.9 makes, so an account that signed in, or got a
password, under 2.9 can't sign in there: give it a new password with `ser2netweb --set-password NAME` (2.8.1), or, on
2.8.0 and older, which have no such command, put back a `config.json` from `backups/` made
before the upgrade.

**Sessions:** a page opened without a session goes to the sign-in page and, after the
sign-in, back to that page (`/login?next=<page>`); `/metrics` does that for a browser and
answers `401` to a scraper. Logging out ends that session on the server (a copy of the
cookie stops working too). Under **Settings → Users** an admin can sign a user out everywhere or set a
local user's new password (which signs them out as well); everyone can *Sign out my other
sessions*. **Settings → Web UI access → Sign out everyone** makes a new session key and
ends every session at once (the admin who clicks it is signed in again in that browser) —
use it when a copy of
`config.json` or a backup may have leaked (downloaded backups leave the key out). While
LDAP or OIDC is switched off, its accounts' sessions don't count. Browsers keep cookies per
host name, not per port, so on a port other than 8080 the UI's cookies carry a tag of the
port (`ser2net_session_1a2b3c4d`), and over HTTPS the `__Host-` prefix: instances reached
under one host name on different ports (side by side, containers, SSH tunnels to
`localhost`, the fleet view's *Open* link to a peer on the same address) keep their own
sign-ins, and an `http://` address still works after an `https://` one of the same name.
Sign-ins from before 2.9 carry over.

**Failed sign-ins** are limited to 8 per address in 5 minutes (an IPv6 address counts by
its /64; behind a reverse proxy, each client's own address once the proxy is a trusted
proxy, else the proxy's, shared by all) and to 10 per user
name in 15 minutes, from any address and letter case aside; past either limit that address
or that name gets HTTP 429 until its oldest failures are older than that — nothing is locked
for good, and with LDAP the directory is asked no more often, which keeps such attempts
below its own lock-out. A wrong current password in *Change your password* or *Two-factor
sign-in* counts under the account's name too, and is logged and recorded in the audit log
(`password_change_failed`, `totp_failed`). SSO sign-ins that come back from the identity
provider and fail are counted per address too, apart from password sign-ins and with the same
limit; one that works is not held up by it.
Password checks run two at a time, directory and SSO sign-ins four each; while many wait already, a
sign-in gets HTTP 429 (*Too many sign-ins at the same time*) without being tried. A name
without a local account takes as long to refuse as a wrong password. all.log has a line for
each failed sign-in, and the audit log records them; a user name that is no account's is
recorded as `(unknown user)`, never as typed (it may be a password typed into the wrong
field). Past 20
failed sign-ins in 10 minutes the audit log only counts them and sums them up in one record
at the end of those 10 minutes, so a flood of attempts can't push the other records out.
Opening a mapping's console or hex view is recorded once per account (with open access: per
address), mapping and kind in 5 minutes, and at most 50 such records in 10 minutes, summed up
the same way (all.log keeps a line for every one). At most 4 consoles and hex views (together)
are open per account (with open access: per address) and mapping, 16 per mapping and 64 in
all; one that takes nothing for 30 s while its traffic is being dropped is closed. The
console's WebSocket says why it closed (the page shows it): `1013` too many open, `4001` the
mapping stopped or restarted (the page connects again), `4002` signed out or the access
changed, `4003` took nothing for 30 s, `4004` the mapping was deleted, `1008` refused at
the start (no session, or a page of another site). Closing a console that wrote to the
device is recorded too (`console_close`, with the number of bytes, never what was typed). A
failed SSO sign-in (the identity provider refused it, its answer didn't check out, or the
groups give no role) is recorded as `oidc_login_failed` with a short reason and notified like
a failed local or LDAP sign-in, within the same limit. A REST API request refused for its token
(none, a wrong or an expired one) is recorded as `api_auth_failed` once per address a minute
(the next record says how many there were), at most 20 in 10 minutes. A request refused before
it reaches the page (no session, a failed CSRF check, a WebSocket without a session) gets an
all.log line once per address and answer a minute, the next one saying how many more there
were; a WebSocket from another site one line a minute in all. These records and the
console limits count an address as it is; the connection, handshake and sign-in limits
count an IPv6 /64 as one address. Line breaks and other control characters in names (a mapping name,
a user name from the directory) are written as spaces in all.log, stdout, the mapping logs,
the audit log and notification titles, so they can't start a line of their own.
Names over 256 characters aren't tried. Request bodies are limited too: the sign-in,
two-factor, setup and sign-out forms to 64 KB, a configuration import (form or REST API) to
16 MB, a CAN database or a CAN log to take frames from to 16 MB, a file to send from the console
(XMODEM / YMODEM) to 64 MB, a CAN log to replay to 256 MB, a cluster node's request to 1 MB
and most others (forms, the REST API) to 2 MB, a few with short bodies to less; a larger one
gets HTTP 413. A reverse proxy with a body limit of its own has to let these through.

**LDAP / OIDC groups → roles:** a group setting (admin / operator / viewer group) names one
group and matches only its whole name, never a part of it. For LDAP that is the group's
name (its CN, e.g. `ser2netweb-admins`), the start of its DN (`cn=ser2netweb-admins,ou=groups`)
or its full DN; for OIDC the value as the provider sends it, or its last part
(`ser2netweb-admins` matches Keycloak's `/team/ser2netweb-admins` and `CORP\ser2netweb-admins`).
Letter case doesn't matter, Turkish İ/I/ı/i included (`Bilgi İşlem` = `BİLGİ İŞLEM`). A
setting that is only part of a group's name (`admins` for `ser2netweb-admins`, or just an OU of
its DN) gives no role: all.log names the setting and the group in a WARNING at that user's
sign-in, and Settings shows it until you save that section. If your only admins came from
such a group, sign in with a local admin created by `ser2netweb --set-password NAME` (see
below) and correct the setting. When a directory user's groups give no role any more,
their next sign-in also ends the sessions they still had. With SSO, *Allowed domains* and
*Required claims* can limit who may sign in at all, before the groups and the default role count
([Who may sign in](../SSO.md#who-may-sign-in)). AD direct bind with
`{username}@corp.local` or `CORP\{username}` finds the account by userPrincipalName /
sAMAccountName under the user search base (blank: its whole domain) to read its groups;
*Also count nested groups* (AD only) adds the groups a user is in through other groups.

**LDAP / OIDC accounts:** someone who signs in through the directory (LDAP) or the identity
provider (OIDC) for the first time gets an account here without a password; its role is
worked out from their groups at every sign-in — also when that takes the last admin role
away (all.log then warns; `ser2netweb --set-password NAME` makes a local admin). Local accounts
come first: an LDAP/OIDC sign-in under the name of a local account (letter case aside) is
refused and written to all.log and the audit log (`ldap_login_denied` /
`oidc_login_denied`); it never takes over the local account, turns it into an SSO account or
demotes it. To move someone from a local account to SSO, delete the local account first
(another admin must remain). The same holds between LDAP and OIDC: a sign-in under the name
of an account of the other method is refused (the two may be different people); delete that
account to move the person. Like directories, ser2netweb ignores letter case in LDAP names
(Turkish İ/ı too): `hkilic`, `Hkilic` and `HKILIC` are one account; the accounts earlier
versions made for each spelling merge at that person's next sign-in (the other spellings'
sessions end), and *Sign out* and *Delete* cover all of them. OIDC names are compared
exactly. A new local account's name can't differ from an existing one only in letter case.
An LDAP/OIDC name can be any printable text (`CORP\jdoe`, `jdoe@corp.local`, names with `/`
or `#`; such accounts can be signed out and deleted in the Users panel too); a sign-in under
a name with control or invisible characters, longer than 255 characters or in parentheses is
refused (all.log says why).

**Unused LDAP / OIDC accounts:** **Settings → Users** shows each account's last sign-in
(from the audit log and the sign-ins since; not written to config.json). Removing unused
LDAP/OIDC accounts is **off by default**: an account that stops signing in stays until you
delete it. To turn it on, set *Remove LDAP / OIDC accounts not signed in for (days)* in the
same place (`external_users_expire_days`: 30–3650 days; 0 = off): LDAP/OIDC accounts not
signed in for that long are then removed at once, at start-up and every hour, each written
to all.log and the audit log (`user_expired`). Admins, local accounts and the last remaining
accounts are never removed, and an account without any sign-in in the audit log only when
the log goes back that far for its kind of sign-in. Deleting (or removing) an LDAP/OIDC
account ends its sessions at once, but access is up to the directory: while a mapped group
or the default role still applies, the person's next sign-in makes a new account.

**OIDC (SSO):** the code request carries PKCE (S256). Every address the provider's discovery
document gives (authorization, token, JWKS) and every redirect on the way must be https://
(http:// only to this machine's loopback address): if a Keycloak behind a TLS-terminating
proxy announces http:// addresses, SSO sign-in is refused and all.log says why (fix
Keycloak's proxy / frontend URL settings), because the client secret, the code and the
signing keys would travel in clear text. When the provider sends the user back with an error
instead of a code (e.g. the user is not assigned to the application: `access_denied`), the
error and its description go to all.log and the user sees a message for that error code;
the token endpoint's error answers are logged too. An e-mail address the provider calls
unverified (`email_verified: false`) is never used as the user name. If the discovery
document names another issuer than the configured one, all.log warns once. The id_token's
times (iat / nbf / exp) are accepted with up to 2 minutes of clock difference: keep the
clocks of this server and of the provider synchronised (NTP); when a token is refused for its
times, all.log says how many seconds this server's clock is behind or ahead of the
provider's.

**SSO redirect URI:** **Settings → Single sign-on (OIDC)** shows the redirect URI to register
at the provider: the *Redirect URI* you set or, while it is blank, the one made from the
page's request, or from the public URL when one is set (Settings → Reverse proxy:
`<public URL>/auth/oidc/callback`); from the request: `X-Forwarded-Proto` or the request's
scheme, `X-Forwarded-Host` or `Host` (of a list, the first), then `/auth/oidc/callback`;
`Forwarded` and `X-Forwarded-Port` are not read, so the address
working installs registered stays the same. When it is http:// for a host other than
loopback, or differs from the browser's address (a reverse proxy in between changed the
address), the page warns and shows the value for the browser's address: enter that as
*Redirect URI*. Every SSO sign-in start writes the redirect URI it sends to all.log.

**LDAP over TLS (LDAPS / StartTLS):** the directory server's certificate is checked. It
must come from a CA the system trusts (Linux / Docker: its CA bundle; Windows: its
certificate store, where a domain member usually has the AD CA already) and name the host
in the server URI: use the name the certificate was issued for (`ldaps://dc01.corp.local`;
an IP address only if the certificate lists it). For your own CA (Active Directory
Certificate Services) or a self-signed certificate, set **Settings → LDAP / Active
Directory → CA certificate file** to that CA's certificate, PEM or DER as Windows exports
it, by its full path (Docker: put it in the `/data` volume and enter `/data/corp-ca.pem`;
unlike the TLS files of a mapping, a relative path is not looked up in the data folder);
then only the certificates in that file are trusted. A refused certificate
is logged in all.log with the reason and what to set, and Settings shows it; nothing is
sent over that connection. *Don't check the server certificate* turns the check off, which
is insecure — anyone on the network between ser2netweb and the directory could read the
passwords and sign in as anyone; Settings and the start-up log warn while it is off, and
while passwords go unencrypted (`ldap://` without StartTLS). Over TLS ser2netweb doesn't
follow a referral to another server (that server's certificate would go unchecked): point
the URI at a server that holds the users and their groups. **After upgrading from 2.8.0
or older**, LDAP sign-in stops if the certificate isn't trusted: set the CA certificate file
(local accounts keep working; without a local admin, create one with
`ser2netweb --set-password NAME`).

**Two-factor sign-in (TOTP):** off unless an account turns it on. A local account sets it
up under **Settings → Two-factor sign-in**: it adds the key shown there to an authenticator
app (Google or Microsoft Authenticator, Aegis, FreeOTP, KeePassXC, … — typed in, or the
`otpauth://` link pasted or turned into a QR code with any QR maker; ser2netweb adds no
dependency for it) and confirms with a code and its password. From then on, signing in takes
the password and the app's 6-digit code (turning it on ends the account's other sessions).
A code is accepted for its 30-second step and one step either side (a clock a little off),
and only once; wrong codes count against the address together with wrong passwords, and five
for one account in 5 minutes block it for a while. The codes follow the clock: keep the
server's time right (NTP). Turning it off takes the password and a code. **Lost authenticator:** an
admin turns it off for that account under **Settings → Users** (*Turn off 2FA*, which signs
it out); for the only admin, `ser2netweb --set-password NAME` on the server sets a new password
and turns it off (see below). LDAP and OIDC accounts get a second factor from the directory
or the identity provider: MFA is available today through OIDC with an IdP that enforces it
(Keycloak, Entra ID, Google, …) or an authenticating reverse proxy in front of the UI. The
REST API tokens, the cluster key and open access are not affected. The secret is kept in
`config.json` (`users[].totp_secret`, only while it is on); 2.8 and older drop it, and the
account then signs in with its password alone.

**Lost password, locked out, no browser (account recovery):**
`ser2netweb --set-password NAME` sets a new password for the local account `NAME` (asked
twice on the terminal; piped, the first line of stdin), turns its two-factor sign-in off
(for a lost authenticator) and signs that account out everywhere. A name that doesn't exist yet is created as an **admin** — the way back in
when the only admin is an LDAP/OIDC account and the directory is unreachable.
`ser2netweb --sign-out-all` ends every web UI session. Both work with ser2netweb stopped or
running: a running instance applies the change at once, no restart needed. Nothing else
in the configuration changes, the previous `config.json` stays in `backups/`, the audit
log records it, and nothing secret is printed or logged. Use the same `--data-dir` as the
service and run it as the account ser2netweb runs as (as root, it switches to the data
directory's owner by itself):

| Install | Command |
|---|---|
| source / Linux binary (systemd) | `sudo -u ser2netweb python3 /opt/ser2netweb/ser2netweb.py --data-dir /opt/ser2netweb/data --set-password admin` (binary with `ser2netweb-standalone.service`: `sudo -u ser2netweb /usr/local/bin/ser2netweb --data-dir /var/lib/ser2netweb --set-password admin`; started by hand: `./ser2netweb-linux-x64 --set-password admin`; a 2.9.x install not moved over yet: the same with `ser2net`) |
| Windows (elevated prompt, also while the service runs) | `ser2netweb-windows-x64.exe --data-dir C:\ProgramData\ser2netweb --set-password admin` (the service's data directory: `sc qc ser2netweb` shows it) |
| an instance of `ser2netweb@.service` | `sudo -u ser2netweb python3 /opt/ser2netweb/ser2netweb.py --no-bootstrap --data-dir /var/lib/ser2netweb/<name> --set-password admin` |
| Docker | `docker exec -it ser2netweb python /app/ser2netweb.py --no-bootstrap --data-dir /data --set-password admin` (the container's name; 2.9.x's compose file named it `ser2net`) |

**First admin without the browser:** run `ser2netweb --set-password admin` before the first
start (a source install under systemd: after the service's first start, which makes its
`data/`; it creates `config.json`; the UI then listens on `127.0.0.1:8080` unless
`--reconfigure` or `SER2NETWEB_BIND_IP` says otherwise), or — Docker — point
`SER2NETWEB_ADMIN_PASSWORD_FILE` at a file (a Docker secret) holding the password, with
`SER2NETWEB_ADMIN_USER` for the name (default `admin`). The variable is used only while there
is no account at all; later starts ignore it.

---

**Next:** [LAN cluster](cluster.md) · **Related:** [LDAP / AD and OIDC sign-in](../SSO.md) · [Reverse proxy](../REVERSE-PROXY.md) · [Personal data](../PRIVACY.md)
