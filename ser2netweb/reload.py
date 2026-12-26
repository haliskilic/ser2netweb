"""Reading config.json again while ser2netweb runs: SIGHUP (POSIX: `systemctl reload ser2netweb`,
`kill -HUP`, `docker kill -s HUP`), `ser2netweb --reload` (any platform, the Windows service
too) and Settings -> Configuration backups -> Reload.

The file is read as at start-up (the typed reader and its load notes) and checked as an edit
is: a part that changed must validate, a part the running configuration accepted while
broken may stay as it is, and a mapping that changed or is new must also pass the edit
rules. When the file can't be read or doesn't validate, nothing changes: the running
configuration stays and the reason is logged. Otherwise it is applied the way an edit is,
in place (the objects the cluster, the notifier and the requests hold stay the ones in use)
and part by part (``apply_changes``): a mapping whose settings didn't change keeps running
with its clients (one that should run but doesn't is started); one that changed is stopped
and started with its new settings, one that is gone is removed, a new one started; the
cluster is restarted only when its settings changed. The CAN buses are brought in line the
same way (CanManager.apply: a bus whose adapter, bus or record settings changed starts afresh,
another change is applied to it live). The file's mappings and CAN buses are their new
defaults (ser2netweb/live.py, rebase): one with a live change keeps it (a live change against
the new default then), and the reload is refused when a live change kept would clash with
them. A reload doesn't write config.json; the file it applied is kept in backups/ (unless
it is the newest backup already), as a version of the change history (ser2netweb/changes.py).
The admin UI's certificate files, and
those of the TLS listeners of unchanged mappings, are read again for new connections
(ser2netweb/tlsreload.py). The admin UI's address can't move while it listens: a changed one is
reported, and used from the next start.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Callable, Iterable
from typing import Any, NamedTuple, Optional

from . import changes, i18n, live, sdnotify, tlsreload
from .config import AppConfig, ConfigError, fill_missing_ids, migrate_boards, mqtt_clashes
from .engine.access import server_ssl
from .i18n import _, ngettext


@dataclasses.dataclass
class Before:
    """What apply_changes compares the configuration with: the parts as they were."""
    mappings: dict[str, dict]   # id -> live.content(): a timed capture's end is no setting
    parts: dict[str, Any]       # the other top-level parts of config.json, as saved
    # id -> CanBusConfig.to_dict()
    can_buses: dict[str, dict] = dataclasses.field(default_factory=dict)


def _parts(config: AppConfig) -> dict[str, Any]:
    d = config.to_dict()
    for key in ("mappings", "can_buses", "written_by"):
        d.pop(key, None)
    return d


def capture(config: AppConfig) -> Before:
    return Before(mappings={m.id: live.content(m) for m in config.mappings},
                  parts=_parts(config),
                  can_buses={b.id: b.to_dict() for b in config.can_buses})


@dataclasses.dataclass
class Applied:
    """What apply_changes did, for the log line."""
    added: list[str] = dataclasses.field(default_factory=list)      # mapping names
    changed: list[str] = dataclasses.field(default_factory=list)
    removed: list[str] = dataclasses.field(default_factory=list)
    started: list[str] = dataclasses.field(default_factory=list)    # unchanged, now running
    # (live.MAPPING | live.CAN_BUS, id, "name: why") of each that should run and doesn't,
    # also one that failed before
    failures: list[tuple[str, str, str]] = dataclasses.field(default_factory=list)
    sections: list[str] = dataclasses.field(default_factory=list)   # other parts that changed
    tls_renewed: int = 0   # listeners of unchanged mappings that read their certificate again
    can_added: list[str] = dataclasses.field(default_factory=list)    # CAN bus names
    can_changed: list[str] = dataclasses.field(default_factory=list)
    can_removed: list[str] = dataclasses.field(default_factory=list)

    @property
    def failed(self) -> list[str]:
        """"name: why" of each of `failures`."""
        return self.failed_of([(kind, item_id) for kind, item_id, _why in self.failures])

    def failed_of(self, items: Iterable[tuple[str, str]]) -> list[str]:
        """The failures of these (kind, id) only: what a change of them answers with."""
        wanted = set(items)
        return [f"CAN bus {why}" if kind == live.CAN_BUS else why
                for kind, item_id, why in self.failures if (kind, item_id) in wanted]

    def summary(self) -> str:
        """What was done, in the language in use (i18n: the log's is English)."""
        parts = [text.format(", ".join(names)) for text, names in (
            (_("mappings added: {0}"), self.added),
            (_("mappings changed (restarted): {0}"), self.changed),
            (_("mappings removed: {0}"), self.removed),
            (_("mappings started again: {0}"), self.started),
            (_("CAN buses added: {0}"), self.can_added),
            (_("CAN buses changed: {0}"), self.can_changed),
            (_("CAN buses removed: {0}"), self.can_removed),
            (_("settings changed: {0}"), [
                _("{0} (everyone was signed out)").format(k) if k == "secret_key" else k
                for k in self.sections]))
            if names]
        if not parts:
            parts.append(_("no mapping or setting changed"))
        if self.tls_renewed:
            parts.append(ngettext(
                "TLS certificate loaded again by {0} mapping listener",
                "TLS certificate loaded again by {0} mapping listeners",
                self.tls_renewed).format(self.tls_renewed))
        return "; ".join(parts)


class Said(NamedTuple):
    """What a reload has to say: for the log and the audit log (English), and for who asked
    (the page's language)."""
    log: str
    page: str


def _said(lang: str, make: Callable[[], str]) -> Said:
    """`make()`'s text in English and in `lang` (made twice when that is another language:
    a refusal is worded where it is found)."""
    with i18n.english():
        log = make()
    if lang == i18n.DEFAULT:
        return Said(log, log)
    token = i18n.set_language(lang)
    try:
        return Said(log, make())
    finally:
        i18n.reset(token)


def keep_env_address(admin) -> None:
    """SER2NETWEB_BIND_IP / SER2NETWEB_PORT win over config.json (and a backup), as at
    start-up."""
    from .runtime import _env_bind_override  # (runtime imports this module's users)
    _env_bind_override(admin)


def _listener_tls(net):
    """A mapping listener's TLS context as its runner makes it (access.server_ssl: engine/
    tls.py, the key decrypted with tls_key_password, the client CA): raises
    tls.TlsFileError when its files can't be used."""
    return server_ssl(net)


async def apply_changes(state, before: Before, renew_tls: bool = False) -> Applied:
    """Bring the running state in line with state.config after it was changed in place
    from `before` (a reload, a backup restore): each mapping in its own turn (Supervisor),
    the cluster when its settings changed. renew_tls: also read the certificate files of
    the TLS listeners of the mappings that didn't change again (a reload)."""
    cfg, sup, done = state.config, state.supervisor, Applied()
    now = {m.id: m for m in cfg.mappings}
    removed = [mid for mid in before.mappings if mid not in now]
    changed = {mid for mid, m in now.items()
               if mid in before.mappings and before.mappings[mid] != live.content(m)}
    done.removed = [str(before.mappings[mid].get("name") or mid) for mid in removed]
    await state.forget_mappings(removed)
    # first stop every changed mapping, so that a listening port or serial device one of
    # them gave up is free for the one that has it now
    for mid in changed:
        await sup.remove_mapping(mid)
    for m in list(cfg.mappings):
        was = sup.get_runner(m.id)
        ok, why, did = await sup.ensure_running(m)
        if m.id not in before.mappings:
            done.added.append(m.name)
        elif m.id in changed:
            done.changed.append(m.name)
        elif ok and did and m.enabled and was is not None:
            done.started.append(m.name)
        if not ok and m.enabled:
            done.failures.append((live.MAPPING, m.id, f"{m.name}: {why}"))
        if renew_tls and m.id not in changed and m.id in before.mappings and m.kind == "net" \
                and m.network.tls and not did:
            net = m.network
            why = await sup.renew_tls(m.id, lambda net=net: _listener_tls(net))
            done.tls_renewed += why == ""
            if why:
                state.log(f"[{m.name}] WARNING: the TLS certificate files can't be loaded "
                          f"again ({why}): new connections keep the certificate in use")
    await sup.apply_pools(cfg.pools)  # (only the pools that changed stop or start)
    buses = {b.id: b for b in cfg.can_buses}
    done.can_removed = [str(d.get("name") or bid) for bid, d in before.can_buses.items()
                        if bid not in buses]
    done.can_added = [b.label() for bid, b in buses.items() if bid not in before.can_buses]
    done.can_changed = [b.label() for bid, b in buses.items()
                        if bid in before.can_buses and before.can_buses[bid] != b.to_dict()]
    can = await state.can.apply(cfg.can_buses)
    for why in dict.fromkeys(can.failed):   # ("label: why")
        # (names need not be unique: of the buses called so, those that should run and don't)
        named = [bid for bid, b in buses.items() if why.startswith(f"{b.label()}: ")]
        down = [bid for bid in named if buses[bid].enabled and state.can.hub(bid) is None]
        for bid in (down if len(named) > 1 and down else named[:1]) or [""]:
            done.failures.append((live.CAN_BUS, bid, why))
    now_parts = _parts(cfg)
    # (a part written only when it is not empty or not its default, which a change can take
    # out of the file: api_tokens, pools, updates ...)
    changed_parts = [k for k in now_parts if now_parts[k] != before.parts.get(k)] + [
        k for k in before.parts if k not in now_parts]
    done.sections = changed_parts
    if "cluster" in changed_parts or "instance_id" in changed_parts:
        await state.cluster.stop()
        await state.cluster.start()
    if "secret_key" in changed_parts:
        state.revoked_sessions.clear()  # signed with the old key: dead anyway
    if "updates" in changed_parts and getattr(state, "updates", None) is not None:
        state.updates.settings_changed()
    if "syslog" in changed_parts and getattr(state, "syslog", None) is not None:
        state.syslog.reconfigure()
    for source in ("ldap", "oidc"):
        if source in changed_parts:  # (their Settings notes are about the old settings)
            for key in [k for k in state.group_warnings if k[0] == source]:
                del state.group_warnings[key]
            if source == "ldap":
                state.ldap_tls_problem = None
    return done


def no_admin_text(lost: str) -> str:
    """Why a config.json or a backup is refused that leaves no admin (AppConfig.lost_admins)."""
    if lost == "refused":
        return _("no admin could sign in afterwards: the only admin accounts left were refused "
                 "at their last LDAP/OIDC sign-in, or signed out in the SSO settings, and have "
                 "not signed in since")
    return _("no admin could sign in afterwards (LDAP/OIDC accounts "
             "need their sign-in method on)")


def _refusals(cur: AppConfig, new: AppConfig,
              base: Any = None) -> tuple[list[str], dict[str, Any]]:
    """Why `new` (read from config.json) can't replace the running `cur`, and what is still
    accepted while broken after it (AppConfig.validate_for_save). A mapping or CAN bus is
    held to the edit rules when it differs from its version in `base` (the defaults it
    replaces, live.SavedLayer; else `cur`): a live change does not make an untouched file's
    part look changed."""
    base = cur if base is None else base
    problems: list[str] = []
    new.tolerated = dict(cur.tolerated)
    still: dict[str, Any] = {}
    try:
        still = new.validate_for_save()
    except Exception as e:  # (a ConfigError; anything else is no valid configuration either)
        problems.append(str(e))
    ids = [m.id for m in new.mappings]
    for mid in sorted({mid for mid in ids if ids.count(mid) > 1}):
        problems.append(_("the mapping id {0} is used more than once").format(mid))
    if cur.users and not new.users:
        problems.append(_("it has no user accounts: the first-run setup page would be open to "
                          "anyone who can reach the UI (restart ser2netweb to begin afresh)"))
    elif lost := new.lost_admins(cur.admins_now()):
        problems.append(no_admin_text(lost))
    for m in new.mappings:
        old = base.get_mapping(m.id)
        if old is None or live.content(old) != live.content(m):
            # what an edit of the mapping is held to as well: its own rules, its TLS files
            # and MQTT TLS files (they must load), and nothing that clashes with ser2netweb's
            # own ports, a serial port another mapping uses, the admin UI's TLS key or what
            # another enabled mapping uses on its MQTT broker (ops.edit_conflict)
            try:
                m.validate_input()
                m.check_tls_files()
                m.check_mqtt_tls_files()
            except Exception as e:
                problems.append(_("mapping '{0}'").format(m.name) + f": {e}")
                continue
            if clash := (new.own_port_conflict(m) or new.serial_conflict(m)
                         or new.admin_key_reuse(m)
                         or next((c.text() for c in mqtt_clashes(m, new.mappings)
                                  if c.refused), "")):
                problems.append(clash)
    for b in new.can_buses:
        old_bus = base.get_can_bus(b.id)
        if old_bus is None or old_bus.to_dict() != b.to_dict():
            # what an edit of the bus is held to as well (its own rules, its ports, the
            # number of buses)
            try:
                b.validate_input()
            except Exception as e:
                problems.append(_("CAN bus '{0}'").format(b.label()) + f": {e}")
                continue
            if clash := new.can_bus_problem(b):
                problems.append(clash)
    return problems, still


def _copy_into(cur: AppConfig, new: AppConfig) -> None:
    """Make `cur` hold `new` in place, but for the mappings and CAN buses (the new defaults:
    live.rebase)."""
    for f in dataclasses.fields(AppConfig):
        if f.name in ("load_notes", "ids_created", "tolerated", "mappings", "can_buses"):
            continue
        setattr(cur, f.name, getattr(new, f.name))


async def reload_config(state, source: str, actor_ip: str = "local",
                        user: str = "") -> tuple[bool, str]:
    """Read config.json again and apply it (see the module docstring). `source` names who
    asked (SIGHUP, command line, Settings), for the log and the audit record, which are in
    English. Returns (applied, what was done or why nothing was, in the language of who
    asked)."""
    sdnotify.reloading()
    lang = i18n.current()
    try:
        with i18n.english():   # (what it logs on the way, and what it starts)
            ok, said = await _reload(state, _author(source, user), user or source, lang)
    except Exception as e:  # a bug: say so, and keep serving
        why = f"{type(e).__name__}: {e}"
        ok, said = False, _said(lang, lambda: _("reload failed: {0}").format(why))
        state.log(f"ERROR: config.json reload ({source}) failed: {e!r}")
    finally:
        statuses = state.supervisor.all_status().values()
        running = sum(1 for st in statuses if st.get("state") == "running")
        sdnotify.ready(f"{running} of {len(state.config.mappings)} mapping(s) running"
                       + state.can.running_text())
    if ok:
        state.log(f"config.json reloaded ({source}): {said.log}")
    else:
        state.log(f"WARNING: config.json not reloaded ({source}): {said.log} — the running "
                  "configuration is kept")
    state.audit(actor_ip, "config_reload" if ok else "config_reload_refused",
                f"{source}: {said.log}", user=user)
    return ok, said.page


def _author(source: str, user: str) -> dict[str, Any]:
    """Who reloads (the version's author, changes.py): the page's account (Settings), the
    command line, a SIGHUP."""
    if source == "SIGHUP":
        return {"user": "", "via": changes.VIA_SIGNAL, "ip": "", "what": "SIGHUP"}
    if source == "command line":
        return {"user": user, "via": changes.VIA_CLI, "ip": "", "what": "--reload"}
    return changes.current_author()


def _read(raw: dict[str, Any], data_dir: str) -> AppConfig:
    """config.json's JSON object as a configuration."""
    # (a mapping or CAN bus without an id gets the one derived from itself, as every
    # reading of it does: the change history reads the version kept below alike)
    fill_missing_ids(raw)
    new = AppConfig.from_dict(raw)
    # (a config.json of a release before 3.8.0: the mappings' bootloader settings)
    migrate_boards(new, raw.get("written_by"), data_dir)
    return new


async def _reload(state, author: dict[str, Any], user: str = "",
                  lang: str = i18n.DEFAULT) -> tuple[bool, Said]:
    """reload_config's work: `author` the new version's (change history), `user` who acts
    on the mappings' lines (the traffic history's line events), `lang` the language of who
    asked."""
    path = state.store.path

    def refused(make: Callable[[], str]) -> tuple[bool, Said]:
        return False, _said(lang, make)
    cur = state.config
    events = live.RebaseEvents(state)   # (the mappings' lines: live-change, via reload)
    async with state.config_lock:
        try:
            text, seen = await asyncio.to_thread(state.store.read_current)
            raw = json.loads(text)
            if not isinstance(raw, dict):
                raise ValueError("not a JSON object")
            new = _read(raw, state.data_dir)
            keep_env_address(new.admin_ui)
        except FileNotFoundError:
            return refused(lambda: _("{0} is missing").format(path))
        except OSError as e:
            unread = str(e.strerror or e)
            return refused(lambda: _("{0} can't be read: {1}").format(path, unread))
        except (ValueError, TypeError, AttributeError, ConfigError, OverflowError,
                RecursionError) as e:   # (a number too large, nested too deeply)
            wrong = str(e)

            def invalid() -> str:
                why = wrong
                if i18n.current() != i18n.DEFAULT:   # (its reader's refusal, in this one)
                    try:
                        _read(json.loads(text), state.data_dir)
                    except ConfigError as again:
                        why = str(again)
                    except Exception:   # (no JSON at all: as it is)
                        pass
                return _("{0} is not a valid configuration: {1}").format(path, why)
            return refused(invalid)
        # what the file doesn't have is kept: a hand-written config.json without them must
        # not sign everyone out or give this node a new cluster id
        if not raw.get("secret_key"):
            new.secret_key = cur.secret_key
        if not raw.get("instance_id"):
            new.instance_id = cur.instance_id
        # TLS files of a data directory that moved are taken from this one's tls folder, as
        # at start-up (runtime.prepare_config)
        new.load_notes += new.find_moved_tls_files(state.data_dir)
        # (it loads TLS files: not on the event loop)
        problems, still = await asyncio.to_thread(_refusals, cur, new, state.saved)
        if problems:
            return False, await asyncio.to_thread(
                _said, lang, lambda: "; ".join(_refusals(cur, new, state.saved)[0]))
        # the live changes kept (live.rebase) must fit the new defaults; what they still
        # have that start-up accepted while broken stays accepted (AppState.still_accepted)
        live_still = still
        if state.live_changes():
            live_maps, live_buses = live.rebased(state, new.mappings, new.can_buses)
            trial = dataclasses.replace(new, mappings=live_maps, can_buses=live_buses)
            trial.tolerated = dict(cur.tolerated)
            problem, live_still = live.rebase_check(state, trial)
            if problem:
                return refused(lambda: live.rebase_problem(state, trial))
        # the admin UI's TLS: its files are read again (a renewed certificate); settings
        # that changed must be usable, as Settings -> Admin TLS requires
        def tls_of(admin):
            return admin.tls_cert, admin.tls_key, admin.tls_key_password
        tls_changed = tls_of(cur.admin_ui) != tls_of(new.admin_ui)
        prepared: Optional[tlsreload.Prepared] = None
        if tls_changed or new.admin_ui.tls_enabled:
            prepared = await state.prepare_admin_tls(new.admin_ui)
            if prepared.error and tls_changed:
                said = _said(lang, lambda: _("admin UI TLS: {0}"))
                error = prepared.error
                if lang != i18n.DEFAULT:   # (its files read once more, for the page's words)
                    token = i18n.set_language(lang)
                    try:
                        error = (await state.prepare_admin_tls(new.admin_ui)).error or error
                    finally:
                        i18n.reset(token)
                return False, Said(said.log.format(prepared.error), said.page.format(error))
        for note in new.load_notes:  # what reading it changed, as at start-up
            state.log(note)
        before, tokens, lines = capture(cur), list(cur.assistant_tokens), state.line_keys()
        _copy_into(cur, new)
        dropped = live.rebase(state, new.mappings, new.can_buses, check=False,  # (checked)
                              events=events, actor=user, via="reload")
        cur.tolerated = {**still, **live_still}
        state.forget_gone_lines(lines, [])
        state.tell_desk(tokens)
        state.store.note_read(seen)  # in use now: a save no longer replaces an outside edit
        state.store.replaced_edit = None
        # the defaults it set are a version of the configuration: kept in backups/ as a
        # save keeps what it writes, so the change history (changes.py) has it, at this time
        try:
            await asyncio.to_thread(state.store.backup_current, author, text)
        except Exception as e:   # (the file is in use now: what runs is brought in line anyway)
            state.log(f"WARNING: the reloaded config.json could not be kept in backups/: {e!r}")
        if cur.bootenv_migrated:   # (a file of a release before 3.8.0: saved at once, as
            try:                   # the start does; the save audits it — or the next one)
                await state.write_config(validate=False)
            except Exception as e:   # (likewise)
                state.log(f"WARNING: the mappings' bootloader settings moved from the "
                          f"profiles could not be saved ({e}): they are saved with the next "
                          "change")
    await events.write()
    done = await apply_changes(state, before, renew_tls=True)
    await live.delete_dropped(state, dropped)  # (deleted live, and now in neither layer)
    notes: list[Said] = []

    def note_text(make: Callable[[], str]) -> None:
        notes.append(_said(lang, make))
    guard = state.admin_guard
    if guard is not None:
        guard.use_limits(cur.admin_ui)
    if prepared is not None:
        if prepared.usable or tls_changed:
            if not state.use_admin_tls(prepared):  # (no admin UI listener here: noted)
                later = prepared.later
                note_text(lambda: _("the admin UI TLS settings are used from the next start "
                                    "({0})").format(later))
        else:  # the same settings, files that no longer load: the certificate in use stays
            why = prepared.error or prepared.later
            note_text(lambda: _("admin UI TLS certificate not loaded again ({0}); new "
                                "connections keep the one in use").format(why))
    elif tls_changed:  # TLS switched off
        state.use_admin_tls(tlsreload.Prepared())
    ip, port, _tls = state.admin_serving()
    if (cur.admin_ui.bind_ip, cur.admin_ui.port) != (ip, port):
        address = f"{cur.admin_ui.bind_ip}:{cur.admin_ui.port}"
        note_text(lambda: _("the admin UI address {0} takes effect at the next start (it "
                            "listens on {1} until then)").format(address, f"{ip}:{port}"))
    if done.failures:
        note_text(lambda: _("not running: {0}").format("; ".join(done.failed)))
    summary = _said(lang, done.summary)
    return True, Said("; ".join([summary.log, *(n.log for n in notes)]),
                      "; ".join([summary.page, *(n.page for n in notes)]))
