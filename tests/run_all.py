"""Unified test runner.

Runs the portable test suite (no serial hardware, no socat) on any platform —
Windows and Linux alike. Pass --socat to also run the socat/PTY-based data-path
tests (Linux only; requires the `socat` binary on PATH).

    python3 tests/run_all.py            # portable suite (cross-platform)
    python3 tests/run_all.py --socat    # + socat data-path tests (Linux)
    python3 tests/run_all.py -v         # also show the output of passing tests
    python3 tests/run_all.py -j 4       # 4 test files at a time (-j auto: one per CPU)

Exit code is non-zero if any selected test fails, so CI can gate on it. A test file passes
when it exits with status 0 and its last line starts with PASS (it reached its end) or SKIP
(nothing of it, or nothing more of it, runs here): one that something under test ended
half-way with sys.exit(0) fails. A passing test that skipped a part (a line starting with
SKIP: an optional package, a tool or an opt-in environment variable is missing) has those
lines repeated under its PASS line, and the summary lists it. So does the summary with a
passing test whose stderr shows an error nothing of it checks (_UNNOTICED: a background
task or a thread that died, a logged traceback); -v shows the end of its stderr too.

-j N (N > 1; default DEFAULT_JOBS) runs N files at a time, each in a process of its own as
always, the longest first (DURATIONS), and prints each file's PASS / FAIL block whole when
the file ends; then the SERIAL files run one by one with nothing next to them. -j 1 runs
every file one after the other in the order of the lists.

On POSIX a file that ends with something it started still running has that killed and named
in its block, and SIGTERM / SIGHUP stop the run as Ctrl+C does: nothing is left behind.
"""
import contextlib
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import NamedTuple

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
# seconds a test file may run: the longest take about 2.5 min (one at a time, coverage), so
# this traps hangs; TIMEOUTS: files that need longer
TEST_TIMEOUT = 240
TIMEOUTS = {
    "can/test_can_client_package.py": 420,   # all of the client's own tests in one file
    "web/test_ui_layout.py": 600,   # where Playwright is installed: ~4.5 min (CI: its own job)
    "web/test_ui_scripts.py": 600,   # the same: ~4 min on a busy machine
    "web/test_ui_assistants.py": 600,   # the same: ~2 min
}
_SKIP_LINE = re.compile(r"^\s*SKIP\b")
# on the stderr of a passing test: an error its checks did not notice (or one it provokes)
_UNNOTICED = re.compile(r"Traceback \(most recent call last\)|Exception in thread|"
                        r"exception was never retrieved|was never awaited")
_LAST_LINE = re.compile(r"\s*(PASS|SKIP)\b")   # of a test file that ran to its end

# Confirmed cross-platform (stdlib + ./lib; no socat, no real serial device).
PORTABLE = [
    "config/test_config_validation.py",
    "ops/test_dir_permissions.py",
    "config/test_env_bind.py",
    "config/test_boot_config.py",
    "serial/test_udp_acl.py",
    "serial/test_rfc2217_readonly.py",
    "serial/test_stop_with_clients.py",
    "serial/test_dead_peer.py",
    "serial/test_conn_timers.py",
    "config/test_upgrade_from_2_6.py",
    "serial/test_start_failure_cleanup.py",
    "ops/test_log_read.py",
    "ops/test_log_rotation.py",
    "ops/test_log_maintenance.py",
    "web/test_web_auth.py",
    "web/test_web_helpers.py",        # web helpers with odd input: sessions, certificates, OIDC/LDAP, parsers
    "web/test_sign_in_edges.py",      # sign-in's rarer turns: slow SSO providers, unread LDAP groups, odd headers
    "web/test_certificate_edges.py",  # certificates that can't be decoded in full, failed Generate, PEM blocks
    "web/test_open_access.py",
    "web/test_form_validation.py",
    "web/test_form_uploads.py",    # form posts refuse file parts (400, not 500)
    "web/test_starlette_compat.py",  # body limits: Starlette's, or the stand-ins for one before 1.6
    "web/test_body_limit_copy.py",   # ... the copy's rarer cases, each also against Starlette's own
    "packaging/test_dependency_internals.py",  # the undocumented parts of dependencies ser2netweb builds on
    "web/test_rest_api.py",
    "web/test_rest_edges.py",         # REST mapping calls: non-object bodies, masked secrets, 413, failed saves
    "web/test_rest_bodies.py",        # ... half a surrogate pair, deep nesting, body limits: every REST call
    "web/test_rest_off_loop.py",      # openapi.json, GET /mappings, /live-changes made off the event loop
    "web/test_api_token_role.py",
    "web/test_rest_patch.py",     # PATCH /api/v1/mappings/{id} (JSON merge patch)
    "web/test_rest_import.py",    # POST /api/v1/import (dry run), /api/v1/metrics
    "web/test_api_tokens.py",     # named REST API tokens (role, expiry, audit name)
    "web/test_assistant_tokens.py",  # API tokens limited to lines and rights
    "web/test_device_calls.py",   # ... acting on a line: the desk first, runs, jobs
    "web/test_assistants.py",     # the Assistants page, its REST calls; people win on the pages
    "web/test_became.py",         # what the page says became of an allowed action: a part of it, cut off, doesn't run
    "web/test_people_first.py",   # what a person does on every page and route ends an assistant's turn first
    "web/test_assistant_token_admin.py",  # ... made, changed, paused and revoked: UI and REST
    "ops/test_desk.py",           # the gate of assistant tokens: refusals, approvals, reservations, jobs
    "web/test_mcp.py",            # POST /mcp: both protocol forms, who gets in, tools, marked output
    "web/test_mcp_act.py",        # ... the tools that act, for assistant tokens: boards, CAN, Modbus, approvals
    "web/test_mcp_act2.py",       # ... their calls that end early: cancelled, hung up, cut in the middle
    "modbus/test_modbus_frame.py",
    "modbus/test_modbus_gateway.py",
    "modbus/test_modbus_runner_edges.py",  # listener, observe-only console, monitors, wake_serial, retrace
    "web/test_rbac.py",
    "web/test_route_access.py",   # every route and WebSocket against the access matrix
    "serial/test_console_feed.py",   # console / hex-view feeds: bounds, batches, close, limits
    "serial/test_console_replay.py",  # the device's last output when a console opens (console_replay_kb)
    "serial/test_console_sequences.py",  # the console's sequences: model, step engine, writer hold
    "serial/test_console_model_fuzz.py",  # ... the model under seeded fuzz: round trip, junk, every refusal
    "serial/test_console_engine_edges.py",  # ... the step engine's bounds, link errors, last looks, stops
    "serial/test_console_xmodem.py",  # XMODEM / YMODEM sending against a receiver written in Python
    "serial/test_console_xmodem_frames.py",  # ... every frame under seeded fuzz; the failures
    "serial/test_console_regex.py",  # the console's regexes in a killable worker process, time limits
    "serial/test_console_regex_worker.py",  # ... the worker's side in-process, start failures, workerproc
    "serial/test_console_rest.py",   # console commands, jobs, bulk, transfers: REST and the panel
    "serial/test_console_rest_edges.py",  # ... refusals, failed writes, uploads; console WebSocket input
    "serial/test_console_jobs.py",   # ... jobs on runners: status, repeats, programs, transfers, bulks
    "serial/test_console_port_store.py",  # ... a job's port, the writer hold, hooks, jobs on disk
    "bootenv/test_bootenv_unit.py",   # bootloader environment: parser, escaping, plan, profiles
    "bootenv/test_bootenv_sim.py",    # bootloader environment vs a U-Boot simulator; POSIX PTYs
    "bootenv/test_bootenv_sim2.py",   # ... the second and third reviews' groups (two files: time)
    "bootenv/test_bootenv_sim3.py",   # ... the final check's findings and the preview's defaults
    "bootenv/test_bootenv_resetq.py",  # ... webhook resets: one/two steps, the queue per PDU (#221)
    "bootenv/test_bootenv_resetq2.py",  # ... the re-review's cases (pinning, ownership, outlets)
    "bootenv/test_bootenv_rest.py",   # bootloader environment: REST, permissions, scope, pages
    "bootenv/test_bootenv_routes.py",  # ... REST refusals, roles, power-on requests, silent jobs
    "bootenv/test_bootenv_requests.py",  # ... requests that are not quite right, names, addresses
    "bootenv/test_bootenv_validation.py",  # ... every profile check named; seeded fuzz
    "bootenv/test_bootenv_power.py",  # ... power-on records: retries, admins, stops (no server)
    "bootenv/test_bootenv_stores.py",  # ... snapshots and power-on.json on disk, queue details
    "bootenv/test_bootenv_console.py",  # ... the console driver on the simulator (no port)
    "bootenv/test_bootenv_console2.py",  # ... the review of 3.13: shells, logins, late PDUs
    "bootenv/test_bootenv_review.py",  # ... the same review's whole jobs and bulks; POSIX PTYs
    "bootenv/test_bootenv_service.py",  # ... the service's bookkeeping; jobs' work on the simulator
    "bootenv/test_bootenv_board.py",  # ... a mapping's board settings (3.8.0): model, migration, REST
    "bootenv/test_bootenv_ui.py",     # ... the form's Bootloader part, the rows, the console (3.8.0)
    "can/test_can_sim.py",        # the simulated CAN bus: arbitration, acks, error states, timing
    "can/test_can_sim_edges.py",  # simulated CAN bus, rarer rules: one-shot lost arbitration, ESI, wait_idle
    "can/test_can_hub.py",        # CAN hub: fan-out, filters, loss accounting, ring, statistics
    "can/test_can_hub_faults.py",  # CAN hub when things fail: adapter calls, the reader, sinks, limits
    "can/test_can_hub_settings.py",  # CAN hub: settings compared, no berr mode, identifier table, send records
    "can/test_can_stream_codec.py",  # the native CAN stream's codec: round trips, refusals, seeded fuzz
    "can/test_can_scheduler.py",  # CAN transmission: priority, window, stuck, periodic, locks
    "can/test_can_scheduler_host.py",  # CAN transmit scheduler alone: frame checks, echoes, expiry, adapter faults
    "can/test_can_tx_path.py",    # CAN transmit path: a send() that hangs, lost echoes, bus-off races, listen only
    "can/test_can_socketcan.py",  # Linux CAN backend; the vcan part needs vcan0/vcan1 (see ci.yml)
    "can/test_can_socketcan_faults.py",  # SocketCAN faults: rtnetlink, reader/writer, helper, sysfs; vcan part
    "can/test_can_frame_backend.py",  # CAN frame helpers, identifiers as text (seeded), backend choice, error states
    "mqtt/test_mqtt_pub.py",
    "mqtt/test_mqtt_recovery.py",  # MQTT/Sparkplug sessions that break; broker parts need paho
    "mqtt/test_mqtt_link.py",      # MQTT connection log, status, /metrics; broker parts need paho
    "mqtt/test_mqtt_handlers.py",  # handlers that raise, wildcards, late callbacks after close, paho 1.x codes
    "mqtt/test_ha_discovery.py",     # Home Assistant's MQTT discovery: messages, templates, leftovers
    "mqtt/test_mqtt5.py",          # MQTT 5: clean start, expiries, reason codes; broker parts need paho
    "mqtt/test_mqtt_tls.py",       # MQTT TLS options; needs cryptography, broker parts paho
    "mqtt/test_mqtt_identity.py",  # MQTT topics, client IDs, Sparkplug nodes apart; Copy
    "modbus/test_modbus_points.py",  # point types, the points JSON and its error path
    "modbus/test_modbus_point_reads.py",  # word order, 64-bit, strings, bits, block reads, unit map
    "modbus/test_modbus_poll.py",
    "modbus/test_modbus_unit_health.py",
    "modbus/test_modbus_urgent.py",      # urgent requests ahead of the others on the line
    "modbus/test_modbus_rtu_clients.py", # masters that speak RTU over TCP
    "modbus/test_modbus_cache.py",       # reads answered from memory
    "modbus/test_modbus_stats.py",       # requests per unit: status, /metrics, the Modbus tab
    "modbus/test_modbus_holdoff.py",     # the pause for a unit that does not answer
    "web/test_ldap.py",
    "web/test_oidc.py",
    "web/test_directory_login.py",  # LDAP/OIDC sign-in end to end; skips without ldap3 / authlib
    "web/test_external_accounts.py",  # LDAP/OIDC accounts in the Users panel (no directory needed)
    "web/test_ldap_tls.py",       # LDAPS / StartTLS certificate checks; TLS parts need ldap3
    "packaging/test_optional_packages.py",
    "cluster/test_cluster.py",
    "ops/test_netinfo.py",        # interface lists also where /proc/net is hidden (systemd unit)
    "ops/test_net_helpers.py",    # keepalive / bind-IP / low-port / open-file helpers on every OS's path
    "ops/test_bind_hint.py",      # a refused low port says why (CAP_NET_BIND_SERVICE), UI + log
    "web/test_ui_markup.py",
    "web/test_ui_layout.py",      # browser layout check; skips without Playwright (CI 'ui' job runs it)
    "web/test_ui_controls.py",    # 3.10.0 controls in a browser (menu, summary, form sections); skips without Playwright
    "web/test_ui_pages.py",       # the pages' scripts with late, failed and missing answers; skips without Playwright
    "web/test_ui_assistants.py",  # the Assistants page in a browser: no answer by mistake, nothing moves; skips without Playwright
    "web/test_ui_scripts.py",     # the console's, bootloader's and CAN bus's scripts in a browser, the app in process; skips without Playwright
    "web/test_ui_controls_markup.py",  # ... their markup: summary counts, row menu, form defaults, notification areas
    "web/test_ui_feedback.py",    # what the dashboard's htmx requests answer (notices, 286, next=)
    "web/test_ui_contrast.py",    # status colours readable in both themes (WCAG AA)
    "web/test_live_table.py",     # polled tables: 204 / counters only / whole table, off the loop
    "web/test_confirmations.py",  # disruptive actions ask first (only those)
    "web/test_settings_prg.py",   # Settings forms: redirect after a change, a refused one refilled
    "web/test_settings_backups_tls.py",  # Settings: admin TLS, imports, backups when they change nothing
    "web/test_settings_edits.py",  # forms saved during a reload, the export, the restore preview, off-loop pages
    "web/test_settings_refusals.py",     # Settings forms whose save fails, limits and races under the lock
    "web/test_tls_selfsigned.py",
    "packaging/test_standalone.py",     # binary part needs a build; CI 'standalone' workflow runs it
    "packaging/test_standalone_unpacked.py",  # one-file build's unpacked dir: lock, refresh (no build)
    "packaging/test_vendor_wheels.py",
    "packaging/test_lib_refresh.py",    # ./lib follows the pins after an upgrade (real pip, vendor/wheels)
    "config/test_old_names.py",      # ser2net.py and the SER2NET_* variables of 2.9.x keep working
    "config/test_kept_names.py",     # wire, metric, cookie and default names that stay ser2net
    "packaging/test_bootstrap_offline.py",  # offline first run without psutil's wheel, pip/Python checks
    "packaging/test_build_lock.py",     # requirements-lock/-build.txt (hashes) match the pins
    "packaging/test_vendor_assets.py",  # htmx / xterm.js recorded (vendor/npm), cached by content hash
    "packaging/test_third_party.py",    # SBOM / --licenses: SPDX ids, native libs + CPEs, npm packages
    "serial/test_trace.py",
    "serial/test_trace_files.py",
    "serial/test_trace_api.py",      # trace files in the REST API, timed captures
    "ops/test_cert_expiry.py",    # the cert_expiring notification
    "ops/test_capture_certs_edges.py",  # capture end / notice record that can't be written, odd notice files
    "ops/test_clock_step.py",     # the clock-step watch
    "web/test_tls_upload.py",     # TLS files uploaded in the browser
    "web/test_session_timeout.py",
    "web/test_session_revocation.py",
    "web/test_account_recovery.py",
    "web/test_account_commands.py",   # account commands in-process: hand-over files, refusals, --reload
    "web/test_totp.py",           # two-factor sign-in (TOTP) for local accounts
    "web/test_first_run_setup.py",
    "config/test_backups_import.py",
    "ops/test_audit_log.py",
    "web/test_sign_in_limits.py",  # request body limits, failed sign-in records, log caps
    "web/test_login_throttle.py",  # sign-in attempt limits (address, name), password work
    "web/test_login_races.py",     # sign-in / sign-out / setup / two-factor races and failed saves
    "web/test_password_hashing.py",  # hash format and cost, older hashes, renewal at sign-in
    "ops/test_healthcheck.py",
    "config/test_upgrade_from_2_7.py",
    "config/test_upgrade_from_2_8.py",  # a 2.8.0 config.json (tests/make_config_fixture.py) and data/
    "config/test_upgrade_from_3_2.py",  # a 3.2.0 config.json with CAN buses and access tokens
    "config/test_upgrade_from_3_3.py",  # a 3.3.1 config.json with the updates section
    "config/test_upgrade_from_3_4.py",  # a 3.4.0 config.json; 3.5.0's rings and fleet sections
    "config/test_upgrade_from_3_5.py",  # a v3.5.0 config.json: update ring, scoped tokens, a remote node; 3.6.0 scopes
    "config/test_upgrade_from_3_7.py",  # a v3.7.2 config.json: board settings moved to the mappings, and back
    "config/test_upgrade_from_3_11.py",  # a v3.11.0 config.json: tx.burst_ms (3.12.0) added, and back
    "config/test_import_bootloader.py",  # export / import carry each mapping's bootloader; 3.7.2 / 3.8.0 importers take it
    "packaging/test_windows_service.py",  # real service part: Windows + SER2NETWEB_SERVICE_TESTS=1 (CI)
    "packaging/test_systemd_units.py",    # systemd/*.service (also ser2netweb@.service): paths, sandbox, verify
    "packaging/test_docker_entrypoint.py",  # the image's entrypoint with stand-ins: account, group, caps
    "packaging/test_install_script.py",   # packaging/systemd/ser2netweb-install.sh, staged under a scratch root
    "packaging/test_install_layout.py",   # default data folder per installation (source, binary, package, pip)
    "packaging/test_layout_edges.py",     # licence folders, snap data dirs, RELOADING=1 without a clock reading
    "packaging/test_windows_channels.py",  # winget / Scoop / Chocolatey packages and their workflows
    "packaging/test_packages.py",         # .deb / .rpm: packaging/, the unit, the scripts (CI installs them)
    "packaging/test_package_repo.py",     # APT / DNF repositories on Pages: releases, files, docs, workflow
    "packaging/test_site.py",             # the website: landing page, docs site config, merge, link check
    "packaging/test_distro_recipes.py",   # packaging/{debian,fedora,opensuse,arch,alpine}: versions, deps, units
    "packaging/test_distro_recipes_2.py",  # nixpkgs / Void / Gentoo / FreeBSD / MacPorts recipes agree
    "packaging/test_conda_recipe.py",     # packaging/conda-forge: pyproject.toml's deps, licences, workflow
    "packaging/test_pyproject.py",        # the PyPI package: ranges hold the pins, package data, build tools
    "packaging/test_homebrew_formula.py",  # the Homebrew formula's generator (PyPI stand-ins, no network)
    "packaging/test_aur_package.py",      # the AUR package ser2netweb-bin: generator, PKGBUILD, aur.yml
    "packaging/test_snap_package.py",     # the snap: snapcraft.yaml, its service and hook, snap.yml
    "ops/test_single_instance.py",
    "ops/test_cli_main.py",           # the command line in-process: options, --licenses, --update failures, services
    "ops/test_helper_service.py",     # the privileged helper's service: programs, socket, limits, CLI (Linux)
    "ops/test_helper_usb_edges.py",   # the helper's USB/IP lending vs a stand-in kernel that resists (Linux)
    "ops/test_notifications.py",
    "ops/test_notify_delivery.py",    # unusable webhook URLs, Basic auth, refused recipients, mail headers
    "ops/test_notify_budget.py",      # both channels at once, room for device events, the last state sent
    "ops/test_notify_edges.py",       # non-ASCII URLs, failure texts, STARTTLS order, worker/history/disk edges
    "ops/test_mail_oauth.py",         # Microsoft 365 without a password, against stand-in servers
    "ops/test_syslog.py",
    "ops/test_syslog_edges.py",      # syslog: severities, bad names, idle-socket checks, stop paths
    "ops/test_monitoring_templates.py",
    "serial/test_ports_usb_identity.py",
    "serial/test_port_watcher.py",
    "serial/test_port_picker.py",
    "web/test_dashboard.py",
    "modbus/test_modbus_mqtt_write.py",
    "modbus/test_modbus_mqtt_broker.py",  # edge mode with real paho and a test broker; needs paho
    "serial/test_local_echo.py",          # serial.advanced.local_echo: the echo of an RS-485 adapter
    "modbus/test_modbus_late_replies.py",  # late replies, echoes, stops, masters that are gone
    "modbus/test_modbus_edge_state.py",   # what edge mode tells the broker, the log, the page
    "modbus/test_modbus_pulse_safe.py",   # a coil's pulse_ms, safe_value / safe_after_s
    "modbus/test_modbus_write.py",
    "modbus/test_modbus_parse_fuzz.py",  # MQTT write payloads / JSON requests / register data: seeded fuzz
    "mqtt/test_sparkplug.py",
    "mqtt/test_sparkplug_node.py",
    "mqtt/test_sparkplug_units.py",   # units without a device, offline twice, values held until DBIRTH
    "config/test_ser2net_import.py",
    "config/test_import_safety.py",
    "config/test_ser2net_import_yaml.py",  # ser2net.yaml's YAML subset: round trips of random documents, errors
    "config/test_ser2net_import_cases.py",  # classic ser2net import: rarer settings, seeded fuzz of damaged files
    "config/test_importer_plans.py",       # import plans: CAN buses in files, classic merges, apply modes, preview
    "web/test_i18n.py",
    "config/test_mapping_ids.py",
    "serial/test_serial_url_ports.py",
    "serial/test_serial_port_names.py",
    "cluster/test_cluster_peer_save.py",
    "serial/test_access_policy.py",
    "serial/test_traffic_counters.py",
    "serial/test_protocol_parsers.py",
    "serial/test_protocol_commands.py",   # telnet / RFC 2217 BREAK, answers and command order
    "serial/test_console_lines.py",       # DTR / RTS by hand, line actions, the line step
    "serial/test_exchange.py",            # REST: bytes to the device and its answer in one call
    "serial/test_console_break.py",       # the web console's BREAK; POSIX PTYs, skips on Windows
    "serial/test_device_unavailable.py",  # disconnect_without_device (stand-in port, loopback)
    "mqtt/test_serial_mqtt.py",         # MQTT line ends, <topic>/tx writes, the poll string
    "serial/test_packing.py",             # pack_gap_ms / pack_delimiter / pack_max_bytes (raw TCP, UDP)
    "serial/test_writer_clients.py",      # writer_client_ips: one writer, read-only listeners
    "serial/test_bridge_paths.py",        # the bridge's rare paths: traces, slow/failing clients, holds, MQTT tx, UDP
    "serial/test_client_session_end.py",  # a client leaves, is kicked or closes while the port is busy
    "serial/test_port_closing.py",        # a stop during a close, ports that fail at once, hints (PTY parts POSIX only)
    "serial/test_open_on_connect.py",     # the serial port only while a client is connected
    "serial/test_connect_failover.py",    # connect-out: remote_targets, failover_return_s
    "serial/test_port_pools.py",          # port pools (rotators): config, engine, REST, Settings
    "web/test_sharing_ui.py",          # the dashboard tags and form blocks of the five above
    "serial/test_rfc2217_settings.py",
    "serial/test_serial_fd_ceiling.py",  # POSIX PTYs (os.openpty); skips on Windows
    "serial/test_serial_compat.py",      # PTY parts POSIX only; the transport parts run on Windows too
    "serial/test_serial_transport_unit.py",  # built-in transport copy, PosixSerial on PTYs, WindowsSerial stand-ins
    "serial/test_blocked_output.py",   # a device that takes no data stalls nothing (POSIX PTYs)
    "ops/test_fd_limits.py",
    "serial/test_tls_admission.py",
    "web/test_admin_limits.py",
    "web/test_httpguard_unit.py",     # admin UI sockets, TLS context, 100-continue, drains, shutdown (in-process)
    "ops/test_event_loop.py",       # real-server part (600 idle sockets, proactor): Windows CI
    "cluster/test_cluster_peer_calls.py",
    "cluster/test_cluster_edges.py",  # cluster edges: streams, downloads, raw-key lessons, bounds, discovery start
    "cluster/test_cluster_settings.py",
    "packaging/test_changelog.py",
    "ops/test_shutdown.py",         # SIGTERM-during-start part: POSIX
    "ops/test_runtime_edges.py",    # start/stop edges: env port, cut-off stop, service main, ready hooks
    "serial/test_listener_retry.py",
    "web/test_admin_ui_first.py",
    "serial/test_connect_out_link.py",
    "serial/test_serial_diagnostics.py",  # PTY parts POSIX / Linux only; the rest runs on Windows too
    "serial/test_portdiag_unit.py",       # port diagnostics: holders, UUCP locks, unknown users, unreadable sources
    "serial/test_serial_retries.py",      # PTY parts POSIX only; the rest runs on Windows too
    "serial/test_ipv6.py",                # IPv6 parts skip where the machine has no IPv6 loopback
    "serial/test_tls_mapping.py",         # a mapping's TLS files; needs cryptography (SKIP without)
    "serial/test_tls_paths.py",           # TLS paths in a moved data directory; most need cryptography
    "web/test_browser_hardening.py",  # CSP and the other protections the browser is told to apply
    "web/test_request_end.py",        # a session or token that ends before the body, suspended tokens, imports
    "mqtt/test_mqtt_password_form.py",  # the mapping form never holds the stored MQTT password
    "web/test_reverse_proxy.py",   # WebSockets, the SSO redirect URI, the UI through a proxy
    "web/test_hsts.py",            # Strict-Transport-Security max-age (admin_ui.hsts_max_age)
    "web/test_trusted_proxies.py",  # X-Forwarded-For / -Proto from trusted proxies only
    "web/test_secure_cookies.py",  # Secure cookies and HSTS behind a TLS reverse proxy
    "web/test_public_url.py",      # admin_ui.public_url and the path the UI is served under
    "web/test_cookie_names.py",    # cookie names per port, path and scheme; 2.8 names moved
    "cluster/test_node_name.py",       # Settings -> Admin interface -> Name of this instance
    "serial/test_console_port_picker.py",  # the console picker tries the admin UI port it offers
    "serial/test_console_picker_edges.py",  # ... wrong answers, ports, the reconfigure hint per install
    "ops/test_console_answers.py",         # ... asks again after a wrong selection, IP or port
    "web/test_save_start_result.py",  # a mapping save says when the mapping didn't start
    "ops/test_activity_log.py",    # SER2NETWEB_LOG_STDOUT, admin_ui.request_log
    "web/test_login_notice.py",    # Settings -> Web UI access -> Sign-in notice
    "config/test_backup_erasure.py",  # deleting backups, a deleted account out of every backup
    "config/test_config_load_notes.py",  # what loading config.json says, and must not show
    "config/test_config_store_edges.py",  # config.json store: odd backups/authors.json, unreadable files
    "packaging/test_privacy_doc.py",     # docs/PRIVACY.md (+ tr/): numbers and settings match the code
    "packaging/test_docs.py",            # the READMEs name every CLI option and link every guide; links resolve
    "packaging/test_guide_redirects.py",  # the one-page guide's old anchors (3.9.0) land on the topic pages
    "web/test_licenses_page.py",   # footer: licence + source link (SER2NETWEB_SOURCE_URL); /licenses
    "can/test_can_client_package.py",  # clients/ser2netweb-can: its tests, packaging, stream.py copy
    "ops/test_clock_ages.py",     # ages and client order by the monotonic clock (no wall clock)
    "ops/test_time_stamps.py",    # log/audit times with their UTC offset; old lines still read
    "ops/test_clock_check.py",    # a clock that reads earlier than it can: start-up log, Settings
    "ops/test_clock_fallbacks.py",   # odd backup names, no CLOCK_BOOTTIME, no boot id
    "web/test_text_fold.py",      # Turkish / Unicode search and sort (app.js part with node)
    "ops/test_explain.py",        # OS / network errors explained in the page's language
    "config/test_config_types.py",
    "config/test_config_nulls_and_races.py",   # null switches, copied ids, an edit during a save
    "config/test_config_rules.py",    # validate / validate_input rules and messages; seeded fuzz of the readers
    "config/test_ignored_settings.py",
    "config/test_allow_list_unusable.py",
    "config/test_downgrade.py",
    "serial/test_supervisor_turns.py",
    "serial/test_engine_edges.py",    # supervisor retries, serial link, port list/watcher, pool, hold, RFC 2217, TLS
    "serial/test_port_files.py",      # ports from sysfs, TLS paths that are no file, a pool's odd error
    "config/test_config_edits.py",
    "serial/test_start_idempotent.py",
    "web/test_mapping_form_roundtrip.py",  # every setting survives an unchanged form save
    "web/test_mapping_form_edits.py",  # what an edit may not change unsaid: USB binding, bind IP, hidden settings
    "cluster/test_mixed_version_edit.py",   # fleet-view edits with 2.7.1 / 2.8.0 / 2.8.1 nodes
    "config/test_edit_conflicts.py",
    "ops/test_storage.py",         # disk space and retention (no real disk filled)
    "ops/test_disk_space_lock.py",  # disk-space floors and the data-dir lock at their edges
    "ops/test_retention.py",       # all.log / audit.log / backups / mapping logs by age
    "ops/test_metrics.py",         # /metrics: HELP/TYPE, states, 401 for scrapers, quiet scrapes
    "ops/test_console_log.py",     # the console copy of the log is written off the event loop
    "ops/test_library_logs.py",    # library records cut / limited; console records that can't be written
    "ops/test_error_logs.py",      # library warnings, 500s, reset at the banner, all.log rotation blocked
    "ops/test_liveness.py",        # event loop watchdog, hang.log, sd_notify, readiness hooks
    "ops/test_ops_edges.py",       # watchdog off / bad value / held-up beat, healthcheck answer, q= not a number
    "ops/test_health_events.py",   # no-data alarm, offline cluster nodes, start-up summary
    "web/test_tls_live.py",        # admin UI TLS applied to new connections, served-state cookies
    "config/test_config_reload.py",   # SIGHUP / --reload / Settings: config.json applied part by part
    "config/test_state_reload_edges.py",  # AppState housekeeping and reloads where something fails (in-process)
    "config/test_config_edges_live.py",   # reloads, restores and saves next to a capture, a save, another language
    "config/test_live_settings.py",   # live and default settings of mappings and CAN buses (live.py)
    "config/test_live_rest_ui.py",    # ... in the REST API, the web UI and the fleet view
    "config/test_change_history.py",  # change history: versions, differences, restore of one item
    "config/test_change_history_edges.py",  # ... the summaries' pass, refusals, odd versions
    "config/test_change_history_bootloader.py",  # ... a mapping's bootloader: its fields, roles, restore
    "config/test_change_history_keep.py",  # ... a version kept: never pruned, at most 10
    "can/test_can_config.py",      # CAN buses in config.json: defaults, notes, edit rules, port clashes
    "can/test_can_config_rules.py",  # CAN bus settings: record, signals, alerts and MQTT rules; warnings; lists
    "can/test_can_manager.py",     # CAN buses in the lifecycle: apply, reload, restore, import, files
    "can/test_can_manager_errors.py",  # CAN manager when parts fail: hub, extras, services, lending, history, logs
    "can/test_can_api.py",         # CAN REST API and its web UI twin: roles, personal tokens, calls
    "can/test_can_routes_edges.py",  # CAN REST/UI calls at their edges, in process: bodies, clashes, saves, send
    "can/test_can_routes_bounds.py",  # CAN calls' limits and places, secrets in arguments, restart answers, off the loop
    "can/test_can_send_batch.py",  # CAN REST send's batch: GET/DELETE .../send/{batch}, ?wait=, no thread per wait
    "can/test_can_ws.py",          # CAN stream: auth both ways, SEND, CONTROL, replay, loss, limits
    "can/test_can_stream_edges.py",  # CAN stream in process: bad messages, controls, rechecks, failing connection
    "can/test_can_pages.py",       # CAN pages: tabs by role, fragments, form fields, ring download, lending
    "can/test_can_tools.py",       # CAN tools via REST and pages: diagnosis, health, bit timing, jobs
    "can/test_can_tools_edges.py",  # CAN tools' calls at their edges: result CSV, bit timing, jobs, databases
    "can/test_can_signals_api.py",  # CAN databases, signals, rest-bus, alerts, MQTT secrets via REST
    "packaging/test_ci_gate.py",          # ci.yml: ci-ok needs every job; required names kept
    "packaging/test_harness.py",          # run_all itself: every test listed, timeouts kill what tests start
    "packaging/test_release_pipeline.py",  # release.yml gates, SHA-pinned actions
    "packaging/test_release_guard.py",    # release tag = version, CHANGELOG section, image tags; release files
    "packaging/test_dependency_snapshot.py",  # the Python 3.10 pins go to the dependency graph
    "packaging/test_pin_workflows.py",    # a pin bump fails one job; Dependabot branches get wheels
    "packaging/test_image_refresh.py",    # weekly image scan; rebuild on a moved base image
    "can/test_can_pythoncan.py",    # CAN through python-can: virtual bus, Kvaser on a CANlib stand-in
    "can/test_can_pythoncan_units.py",  # python-can backend's pure parts: bit timing, errors, CANlib frames (seeded)
    "can/test_can_pythoncan_vendors.py",  # python-can's PCAN, SLCAN, Vector and gs_usb classes on stand-in drivers
    "can/test_can_pythoncan_generic.py",  # python-can backend on scripted interfaces: open, rx/tx failures, flush, restart
    "can/test_can_pythoncan_kvaser_faults.py",  # Kvaser via python-can when CANlib fails: status handles, held settings
    "can/test_can_extras.py",       # what runs beside a bus's hub: started/updated/stopped by its settings, failures
    "can/test_can_helper.py",       # the privileged helper (CAN links) and its client (Linux)
    "can/test_can_helperclient_faults.py",  # the helper's client vs misbehaving helpers: refusal, long answer, reset
    "can/test_can_formats.py",      # CAN log files: candump, ASC, CSV, TRC, pcapng/pcap, BLF; python-can parts
    "can/test_can_formats_edge.py",  # CAN log files: every reader's edges, pcapng / BLF blocks, seeded fuzz
    "can/test_can_decode.py",       # ISO-TP, UDS, J1939, CANopen decoders
    "can/test_can_dbc.py",          # CAN databases: parser process, limits, decode/encode vs cantools
    "can/test_can_dbc_edge.py",     # CAN databases: parser process protocol, DBC / KCD edges, seeded fuzz
    "can/test_can_decode_edge.py",  # ISO-TP, UDS, J1939, CANopen: edges, seeded round trips and fuzz
    "can/test_can_helper_usb.py",   # the helper's USB/IP ops on a stand-in sysfs and kernel (Linux)
    "can/test_can_usbip.py",        # the USB/IP handshake: the bytes, a registry stand-in, sockets
    "can/test_can_lend.py",         # lending a bus's adapter: leases, the hub, REST, usbip client
    "can/test_can_lend_edges.py",   # lending at its edges: pure checks, a listener that can't bind, a failing helper
    "can/test_can_lend_routes.py",  # lending via REST and the bus page: bodies, 413, command host, giving back
    "can/test_can_services.py",     # CAN network services: socketcand, SLCAN, cannelloni, pcap (sockets)
    "can/test_can_services_socketcand.py",  # socketcand edges: input, syntax errors, BCM limits, ISO-TP, beacon
    "can/test_can_services_slcan.py",       # SLCAN edges: seeded line round trips, acceptance filter, overrun
    "can/test_can_services_cannelloni.py",  # cannelloni edges: seeded codec, UDP peers live, TCP handshake
    "can/test_can_services_base.py",        # what the services share: client endings, bind retries; pcap drops
    "can/test_can_bittiming.py",    # CAN bit-timing calculator (Linux's, vendor registers), bit-rate scan
    "can/test_can_bittiming_fuzz.py",  # CAN bit timing on seeded random input: rows, register round trips, bounds
    "can/test_can_drivertest.py",   # CAN driver test tools against scripted DUTs with planted faults
    "can/test_can_drivertest_params.py",  # CAN driver test tools: every parameter bound, frame files, compare()
    "can/test_can_drivertest_scripted.py",  # CAN driver test tools against DUTs scripted frame by frame
    "can/test_can_jobs.py",         # CAN jobs on a stand-in hub: parameters, inbox, life, settings lock, registry
    "can/test_can_diag.py",         # CAN diagnosis rules (plain data and the sim) and the health report
    "can/test_can_diag_rules.py",   # CAN diagnosis rules that hold back, rarer evidence; health probes that fail
    "can/test_can_signals.py",      # CAN signals: databases per bus, live decoding, encode/send, E2E
    "can/test_can_signals_edge.py",  # CAN signals: store errors, J1939 index, E2E warnings, listeners, bounds
    "can/test_can_restbus.py",      # CAN rest-bus simulation: cycle times, values, policy, one job
    "can/test_can_alerts.py",       # CAN alerts: rules, hysteresis, rate limits, notifications
    "can/test_can_mqtt.py",         # CAN on MQTT / Sparkplug B; broker parts need paho
    "can/test_can_mqtt_edges.py",   # CAN on MQTT at its edges: stand-in publisher; Sparkplug DCMDs, primary host
    "can/test_can_record.py",       # CAN recordings: ring export, captures/triggers, rotation, retention, loss
    "can/test_can_record_edge.py",  # CAN recordings: trace files, specs, ring, captures, failures, the manager
    "can/test_can_record_triggers.py",  # CAN captures: serial text, roles, slow regex, the clock, what they keep
    "can/test_can_record_files.py",  # CAN recording files: one name twice, a failing disk, the clock set back
    "can/test_can_replay.py",       # CAN log replay: timing, speed, loops, step, pause, filters, policy
    "can/test_can_replay_edge.py",  # CAN log replay: settings, unreadable files, no ack, the bus gone, uploads
    "can/test_can_timeline.py",     # serial + CAN timeline: merge, taps, cross triggers, export
    "can/test_can_timeline_edge.py",  # serial + CAN timeline: refusals, bus restarts, states, loss, export
    "can/test_can_record_api.py",   # CAN recordings via REST and pages: ring, captures, files, replay, timelines
    "can/test_can_record_api_edge.py",  # CAN recordings via REST and the UI (in process): refusals, busy, disk, uploads
    "updates/test_update_config.py",    # updates in config.json: defaults, notes, validation, source lines
    "updates/test_update_manifest.py",  # update-manifest.json: versions, build / verify (release.yml), reading it
    "updates/test_update_manifest_fuzz.py",  # ... refusals, main(), seeded fuzzing of manifest / SHA256SUMS / versions
    "updates/test_update_check.py",     # the update check against a GitHub stand-in, folders, URLs; the checker
    "updates/test_update_net.py",       # update requests vs misbehaving servers; GitHub's answers; the mirror
    "updates/test_update_ui.py",        # updates in the REST API, Settings, the dashboard, the cluster
    "updates/test_update_cli.py",       # --check-update, --make-update-mirror (a GitHub stand-in)
    "updates/test_update_files.py",     # the files an update's processes hand to each other; --apply-update
    "updates/test_update_stage.py",     # staging a release: download, verify, staged.json; the update lock
    "updates/test_update_edges.py",     # staging / check / policy / guards edges; refusal texts; Settings forms
    "updates/test_update_install.py",   # installing one: the flow, the check of itself, REST, pages, --update
    "updates/test_update_pip.py",       # a pip environment: what it is, how pip starts, the kept copy's refusals
    "updates/test_update_faults.py",    # the checker when something fails: loop, state file, installers, races, restarts
    "updates/test_update_relay.py",     # the cluster relay: a node serves a release it verified to its peers
    "updates/test_update_relay_edges.py",  # ... a damaged or changed folder, disk space, peers' lookup and download
    "updates/test_update_windows.py",   # a Windows service / exe installs an update; the built-exe parts: CI
    "updates/test_update_windows_edges.py",  # ... its edges: msvcrt lock, --version, --apply-update faults, hand-overs
    "updates/test_update_linux.py",     # root's updater of the Linux binary: refusals, install, rollback
    "updates/test_update_linux_edges.py",  # ... its edges: trust, sources, lock, faults, finishing, signals
    "updates/test_update_policy.py",    # what the auto mode installs by itself, what waits for an approval
    "updates/test_update_checker.py",   # ... from one check to the next: failed checks, changed settings, clocks, languages
    "updates/test_update_auto.py",      # the mode auto: the window, approvals, a rollout's request, REST
    "updates/test_update_auto_edges.py",  # ... at the install, rings with a failing cluster, approvals, peers' requests
    "updates/test_update_follow.py",    # an update another process handed over is followed at once
    "updates/test_update_rollout.py",   # a fleet rollout: the canary, batches, stop, failure, resume
    "updates/test_update_rollout_edges.py",  # ... twice, cluster off, busy / failed own install, stop, rollout.json
    "cluster/test_cluster_rollout_routes.py",  # the rollout's peer, browser and REST routes
    "updates/test_update_rings.py",     # update rings: the main ring waits for the early ring's nodes
    "updates/test_fleet_tokens.py",     # tokens with scopes (several on one), edits, the enrolment
    "updates/test_fleet.py",            # the Fleet updates page: remote nodes, TLS pins, actions, scan
    "updates/test_fleet_actions.py",    # ... its logic vs stand-in nodes: looks, actions, add, enrolment, scan
    "updates/test_fleetnet.py",         # ... its requests: odd answers, deadlines, streams, the scan's probe
    "updates/test_fleet_routes.py",     # ... its routes and REST API: refusals, statuses, roles, enrolment limits
    "history/test_history_store.py",    # traffic history engine: records, segments, chain, limit, crash
    "history/test_history_store_edges.py",   # ... write failures, odd files, the pool's make_room, stop
    "history/test_history_segment_fuzz.py",  # ... seeded damage of segments: detected, skipped, never a crash
    "history/test_history_manager.py",  # traffic history per line: lifecycle, settings, the engine
    "history/test_history_manager_edges.py",  # ... the manager, the CPU budget and the CLI at their edges
    "history/test_history_robust.py",   # traffic history: damage, crashes, untrusted input, sessions
    "can/test_can_history.py",      # CAN traffic history: sessions, frames, gaps, events, replay (vcan part)
    "can/test_can_history_feed_edge.py",  # CAN history feed: ring fills, gaps, refusals, late sessions, grace
    "can/test_can_history_replay_edge.py",  # CAN history replay: times, stops, refusals, loop cache, preview
    "can/test_can_history_api.py",  # CAN traffic history through the server: events by user, replay REST
    "can/test_can_history_load.py",  # CAN load with the history on vcan0: none missing, latency, disk
    "history/test_history_capture.py",  # what serial/network lines record: sessions, data, events
    "history/test_history_capture_edges.py",  # ... capture points and Modbus decoding at their edges
    "history/test_history_modbus.py",   # the Modbus gateway's requests and replies by requester
    "history/test_history_marks.py",    # marks: set, listed, as from= / to= (REST, replay, command line)
    "history/test_history_events.py",   # line events with the acting user, the lines' wiring
    "history/test_history_replay.py",   # a line's history replayed as a virtual device (#205)
    "history/test_history_replay_edges.py",   # ... a replay's refusals, ports, timing, stops
    "history/test_history_modbus_decode.py",  # traffic history: Modbus RTU / TCP decoded, pairs
    "history/test_history_export.py",   # traffic history downloads: golden files, pcapng, raw, CLI
    "history/test_history_reader_edges.py",   # ... reader and downloads: damage, paging, empty ranges
    "history/test_history_web.py",      # traffic history: REST, History tab, roles, scope, settings
    "history/test_history_web_edges.py",      # ... query values, busy, a client gone, a live line, replay form
    "history/test_history_download_abort.py",  # a download that fails on the way breaks off (ASGI)
    "history/test_history_bounds.py",   # traffic history: what bounds reads and downloads (#211 review)
    "history/test_history_budget.py",   # traffic history: one CPU budget for its heavy work (#226)
    "history/test_history_archive.py",  # traffic history archive: template, crypto, SigV4, watermarks
    "history/test_history_archive_edges.py",  # ... archive runs, crypto and templates at their edges
    "history/test_history_archive_rounds.py",  # ... its rounds and watcher at awkward moments
    "history/test_history_archive_protocols.py",  # archive over SFTP, FTPS, WebDAV, S3, SMB (mocked)
    "history/test_history_archive_protocols_edges.py",  # ... each kind's failures, quirky servers (SMB mocked)
    "history/test_history_archive_servers.py",  # ... servers with habits of their own
    "history/test_history_archive_web.py",  # archive destinations: admins only, secrets, forms, REST
    "history/test_history_archive_routes.py",  # ... unknown destinations, refused bodies, test limit, flash
    "history/test_content_alerts.py",   # content rules: matching, limits, notifications, REST, form
    "history/test_content_worker.py",   # ... the regex process, both sides in-process, stand-in processes
    "history/test_content_watch.py",    # ... matching and watcher edges: warnings, backlog, strikes
    "history/test_history_nodes.py",    # traffic history of the cluster and fleet nodes, overview, search
    "history/test_history_nodes_edges.py",    # ... other nodes' answers that go wrong (stand-ins)
]

# Data-path tests that need socat-backed PTYs (Linux). Best-effort: skipped if the
# socat binary is missing.
SOCAT = [
    "serial/test_bridge_raw.py",
    "serial/test_rfc2217.py",
    "serial/test_telnet.py",
    "serial/test_options_engine.py",
    "serial/test_access_priority.py",
    "serial/test_fullduplex.py",
    "history/test_history_perf.py",     # 24 full-duplex bridges, history off vs on (PTYs)
    "serial/test_v2_transports.py",
    "serial/test_tls_bridge.py",
    "serial/test_v2_console.py",
    "web/test_v2_web.py",
    "web/test_web_e2e.py",
    "serial/test_serial_reconnect.py",
    "serial/test_no_data_alarm.py",
    "history/test_content_alerts_e2e.py",  # content rules on a running mapping's traffic
]


# With -j N these run alone, one by one, after the others: they use something the whole
# machine shares (vcan0 / vcan1: frames another test puts there arrive too; /dev/pts numbers,
# given again at once), or what they assert is a time or a rate that other tests busy on the
# same CPUs would change. (A test whose device goes away while a mapping still tries it names
# its PTYs itself: tests/_socat.py links=, a symlink it removes with the PTY.)
SERIAL = [
    "can/test_can_socketcan.py",       # vcan0 / vcan1: the frames on them, exactly
    "can/test_can_history.py",         # vcan0: what another program sends, recorded and replayed
    "can/test_can_history_load.py",    # vcan0 at a high rate: none missing, latency
    "can/test_can_client_package.py",  # the client's vcan bridge tests: frames on vcan0 both ways
    "history/test_history_perf.py",    # 24 bridges' throughput, history off vs on
    "history/test_content_alerts.py",  # regex searches timed by CPU; the worker's no-answer limit
    "history/test_content_alerts_e2e.py",  # ... the same on a running mapping; event loop lag
    "web/test_ui_layout.py",           # (with Playwright) a CAN burst's frames in the page in time
    # a PTY unplugged while its port is tried again (fast) by its raw /dev/pts/N path: Linux
    # gives that number to the next PTY made, which would be another file's
    "serial/test_serial_diagnostics.py",  # hang-up vs unplug, by the device's number
    "serial/test_serial_fd_ceiling.py",   # a mapping's port at fd >= 1024 unplugged
]

# Seconds a file took in CI (Linux, the coverage job, one file at a time): with -j N the
# longest start first, so that none starts near the end and then runs on alone. A file not
# listed counts as short (they keep the lists' order). Rough values are enough; correct
# one that changed much.
DURATIONS = {
    "web/test_mcp_act.py": 115, "web/test_mcp_act2.py": 65,
    "bootenv/test_bootenv_resetq.py": 144, "bootenv/test_bootenv_sim.py": 134,
    "bootenv/test_bootenv_sim2.py": 133, "bootenv/test_bootenv_resetq2.py": 79,
    "bootenv/test_bootenv_review.py": 75, "bootenv/test_bootenv_console2.py": 30,
    "bootenv/test_bootenv_sim3.py": 73, "history/test_history_bounds.py": 69,
    "history/test_history_replay.py": 67, "web/test_admin_limits.py": 66,
    "history/test_history_nodes.py": 46, "modbus/test_modbus_pulse_safe.py": 44,
    "history/test_history_archive.py": 43, "can/test_can_record.py": 42,
    "config/test_backups_import.py": 42, "updates/test_update_install.py": 39,
    "bootenv/test_bootenv_rest.py": 38, "packaging/test_harness.py": 36,
    "modbus/test_modbus_mqtt_broker.py": 36, "web/test_account_recovery.py": 34,
    "web/test_ui_markup.py": 34, "config/test_config_reload.py": 32,
    "web/test_ui_controls.py": 100, "web/test_ui_pages.py": 90,
    "web/test_ui_scripts.py": 200, "web/test_ui_assistants.py": 110,
    "web/test_external_accounts.py": 31, "serial/test_serial_compat.py": 29,
    "can/test_can_pythoncan.py": 29, "updates/test_fleet_tokens.py": 27,
    "web/test_session_revocation.py": 27, "config/test_change_history.py": 26,
    "web/test_route_access.py": 26, "serial/test_dead_peer.py": 25,
    "web/test_settings_prg.py": 25, "history/test_history_budget.py": 25,
    "web/test_api_tokens.py": 24, "serial/test_trace_files.py": 23,
    "web/test_ui_feedback.py": 23, "modbus/test_modbus_gateway.py": 23,
    "modbus/test_modbus_unit_health.py": 22, "updates/test_update_linux.py": 21,
    "web/test_login_throttle.py": 21, "cluster/test_cluster.py": 21,
    "can/test_can_drivertest.py": 20, "config/test_change_history_keep.py": 20,
    "web/test_directory_login.py": 19, "serial/test_client_session_end.py": 40,
    "can/test_can_lend.py": 19, "can/test_can_scheduler.py": 18,
    "modbus/test_modbus_point_reads.py": 18, "web/test_first_run_setup.py": 17,
    "serial/test_listener_retry.py": 17, "can/test_can_hub.py": 16,
    "web/test_admin_ui_first.py": 16, "serial/test_tls_mapping.py": 16,
    "can/test_can_api.py": 15, "config/test_import_bootloader.py": 26,
    "can/test_can_send_batch.py": 20, "web/test_settings_edits.py": 20,
    "web/test_mapping_form_edits.py": 18,
}

# -j when none is given: one file at a time, as before. Many tests here assert times (time
# limits, timers, a simulated board's countdown, event loop lags), with margins made for
# one test on the machine; side by side on a busy laptop or a shared build machine they get
# less of it. Whoever runs the suite on a machine of known size asks for more (CI: -j 4 on
# its 4-vCPU runners).
DEFAULT_JOBS = "1"

_RUNNING: set = set()           # the tests running now: Ctrl+C kills them all
_RUNNING_LOCK = threading.Lock()
_STOP = threading.Event()       # Ctrl+C: start no more tests


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill a test and everything it started (servers, socat), which a kill of the test
    alone would leave running, holding their ports, devices and its output pipes."""
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)  # its own process group (start_new_session)
    else:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    with contextlib.suppress(OSError):
        proc.kill()


def _left_running(pgid: int, wait: float = 2.0) -> list[str]:
    """What a test file that has ended left running in its process group, now killed: a
    server it did not stop would hold its ports and a CPU for the rest of the run. "PID
    command" of each (POSIX; none after ``wait`` seconds, for what is just ending)."""
    if os.name != "posix":
        return []
    end = time.monotonic() + wait
    while True:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):  # (macOS: EPERM for zombies only)
            return []
        if time.monotonic() > end:
            break
        time.sleep(0.05)
    found = [f"(process group {pgid})"]
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        listing = subprocess.run(["ps", "-A", "-o", "pgid=,pid=,stat=,args="], timeout=10,
                                 stdin=subprocess.DEVNULL, capture_output=True, check=True,
                                 encoding="utf-8", errors="replace").stdout
        rows = [ln.split(None, 3) for ln in listing.splitlines()]
        found = [f"{row[1]} {row[3][:150]}" for row in rows   # (Z: ended, not waited for)
                 if len(row) == 4 and row[0] == str(pgid) and not row[2].startswith("Z")]
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)
    return found


def run_test(path: str, timeout: float = TEST_TIMEOUT,
             left: list | None = None) -> tuple[int | None, str, str]:
    """Run one test file: (exit code, stdout, stderr); exit code None when it ran past
    ``timeout`` seconds and was killed, with everything it started (then the output is
    what it wrote until then). What a file that ended by itself left running is killed
    too, and added to ``left`` (_left_running)."""
    # Children write UTF-8 regardless of the console code page (Windows: cp1252),
    # and undecodable bytes never crash the runner.
    # -u (unbuffered, the test alone): one killed at its time limit has written what it
    # printed until then.
    py_path = os.pathsep.join(p for p in (os.environ.get("PYTHONPATH"), ROOT) if p)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONPATH=py_path)
    proc = subprocess.Popen([sys.executable, "-u", path], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                            encoding="utf-8", errors="replace",
                            start_new_session=os.name == "posix")
    try:
        with _RUNNING_LOCK:
            _RUNNING.add(proc)
            stopped = _STOP.is_set()
        if stopped:  # (Ctrl+C came while it started: _stop_all did not see it)
            _kill_tree(proc)
        out, err = proc.communicate(timeout=timeout)
        found = _left_running(proc.pid)
        if left is not None:
            left += found
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:  # what it wrote until then (the pipes close once the whole tree is gone)
            out, err = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:  # something it started left the process group
            out, err = "", "(no output: a process the test started still holds its pipes)"
        return None, out or "", err or ""
    except BaseException:  # Ctrl+C: the test runs in a session of its own, take it along
        _kill_tree(proc)
        raise
    finally:
        with _RUNNING_LOCK:
            _RUNNING.discard(proc)


def _stop_all() -> None:
    """Ctrl+C: start no more tests, kill the running ones with what they started."""
    _STOP.set()
    with _RUNNING_LOCK:
        running = list(_RUNNING)
    for proc in running:
        _kill_tree(proc)


class Result(NamedTuple):
    """What came of one listed file."""
    ok: bool
    out: str                  # its block for stdout
    err: str = ""             # ... and for stderr
    skipped: bool = False     # a pass that skipped a part
    unnoticed: bool = False   # a pass with an error on its stderr (_UNNOTICED)


def _result(name: str, verbose: bool = False) -> Result:
    """Run one listed file."""
    path = os.path.join(HERE, *name.split("/"))
    if not os.path.exists(path):  # listed above but gone: a test that never runs
        return Result(False, f"FAIL  {name}  (missing: remove it from tests/run_all.py or "
                             "restore it)\n")
    t0 = time.time()
    # Per-test wall-clock cap: a wedged test must fail loudly (with its partial
    # output) rather than hang the whole CI job until the 6-hour runner limit.
    limit = TIMEOUTS.get(name, TEST_TIMEOUT)
    left: list[str] = []
    code, stdout, stderr = run_test(path, limit, left)
    dt = time.time() - t0
    if code is None:
        return Result(False, f"FAIL  {name}  ({dt:.1f}s, TIMED OUT after {limit}s)\n"
                      + _ended(stdout[-2000:]), _ended(stderr[-2000:]))
    ended = bool(_LAST_LINE.match((stdout.rstrip().splitlines() or [""])[-1]))
    ok = code == 0 and ended
    why = "" if ok or code else ", status 0, but its last line is no PASS or SKIP line: ended early?"
    head = f"{'PASS' if ok else 'FAIL'}  {name}  ({dt:.1f}s{why})\n" + _indented(
        [f"(left running, killed: {what})" for what in left])
    if not ok:
        return Result(False, head + _ended(stdout[-2000:]), _ended(stderr[-2000:]))
    tail = stdout[-4000:] if verbose else ""
    skips = [ln.strip() for ln in stdout.splitlines() if _SKIP_LINE.match(ln)]
    shown = tail.splitlines() + [ln for ln in skips if ln not in tail]
    error = _UNNOTICED.search(stderr)
    return Result(True, head + _indented(shown),
                  _indented(_stderr_shown(stderr, error).splitlines()) if verbose else "",
                  bool(skips), bool(error))


def _indented(lines: list[str]) -> str:
    return "".join(f"      {ln}\n" for ln in lines)


def _stderr_shown(text: str, error: re.Match | None, size: int = 2000) -> str:
    """The end of a passing test's stderr, and its first unnoticed error if that is further
    up."""
    cut = len(text) - size
    if cut <= 0:
        return text
    if error is None or error.start() >= cut:
        return text[cut:]
    first = text[error.start():error.start() + size]
    return first + "\n...\n" + text[max(cut, error.start() + size):]


def _ended(text: str) -> str:
    """`text` ending with a line break (the next file's block starts on a line of its own)."""
    return text if not text or text.endswith("\n") else text + "\n"


def _show(out: str, err: str) -> None:
    """One file's block, whole: its stdout part, then its stderr part, each flushed."""
    sys.stdout.write(out)
    sys.stdout.flush()
    if err:
        sys.stderr.write(err)
        sys.stderr.flush()


def _note(name: str, res: Result, skipped: list | None, unnoticed: list | None) -> None:
    """A pass the summary names: with a part skipped, with an error on its stderr."""
    if res.skipped and skipped is not None:
        skipped.append(name)
    if res.unnoticed and unnoticed is not None:
        unnoticed.append(name)


def run_one(name: str, verbose: bool = False, skipped: list | None = None,
            unnoticed: list | None = None) -> bool:
    res = _result(name, verbose)
    _show(res.out, res.err)
    _note(name, res, skipped, unnoticed)
    return res.ok


def run_many(names: list[str], jobs: int, verbose: bool = False,
             skipped: list | None = None, unnoticed: list | None = None) -> list[str]:
    """Run `names` `jobs` at a time, in this order, each one's block printed whole once it
    ended (by this thread, the one Ctrl+C interrupts); the names that failed."""
    todo: queue.SimpleQueue = queue.SimpleQueue()
    for name in names:
        todo.put(name)
    done: queue.SimpleQueue = queue.SimpleQueue()

    def worker() -> None:
        while not _STOP.is_set():
            try:
                name = todo.get_nowait()
            except queue.Empty:
                return
            try:
                done.put((name, _result(name, verbose)))
            except BaseException as e:  # (never a file without its result)
                done.put((name, Result(False, f"FAIL  {name}  (run_all: {e!r})\n")))

    for _ in range(min(jobs, len(names))):
        threading.Thread(target=worker, daemon=True).start()
    failed = []
    for _ in names:
        while True:
            try:  # (with a timeout: Windows delivers Ctrl+C only between waits)
                name, res = done.get(timeout=0.5)
                break
            except queue.Empty:
                continue
        _show(res.out, res.err)
        if not res.ok:
            failed.append(name)
        _note(name, res, skipped, unnoticed)
    return failed


def schedule(selected: list[str]) -> tuple[list[str], list[str]]:
    """-j N: (the files to run N at a time, the longest first by DURATIONS and else in the
    lists' order; the SERIAL ones, to run alone after them, in the lists' order)."""
    rest = sorted((name for name in selected if name not in SERIAL),
                  key=lambda name: -DURATIONS.get(name, 0))   # (a stable sort)
    return rest, [name for name in selected if name in SERIAL]


def jobs_from(argv) -> int:
    """-j N, -jN, --jobs N, --jobs=N (else DEFAULT_JOBS); auto: one per CPU it may use."""
    value = DEFAULT_JOBS
    for i, arg in enumerate(argv):
        if arg in ("-j", "--jobs"):
            value = argv[i + 1] if i + 1 < len(argv) else ""
        elif arg.startswith("--jobs="):
            value = arg.split("=", 1)[1]
        elif arg.startswith("-j"):
            value = arg[2:]
    if value == "auto":
        count = getattr(os, "process_cpu_count", os.cpu_count)()
        return max(1, count or 1)
    if not value.isdigit() or int(value) < 1:
        raise SystemExit(f"run_all.py: -j takes a number of test files to run at a time "
                         f"(1 or more) or auto, not {value!r}")
    return int(value)


def _stop_on_signals() -> None:
    """SIGTERM (`timeout`, kill) and SIGHUP (the terminal closed) end the run as Ctrl+C
    does, with the running tests and what they started: those are in sessions of their own
    and would go on. A signal ignored from outside (nohup) stays ignored; a handler that is
    there already is replaced: under coverage (sigterm = true) that is coverage's own, which
    saves its data and ends this process alone (the data is saved at the exit too)."""
    def stop(signum, _frame) -> None:
        for sig in caught:   # (one is enough: don't interrupt the clean-up)
            signal.signal(sig, signal.SIG_IGN)
        raise KeyboardInterrupt(signal.Signals(signum).name)

    caught = [sig for sig in (signal.SIGTERM, signal.SIGHUP)
              if signal.getsignal(sig) != signal.SIG_IGN]
    for sig in caught:
        signal.signal(sig, stop)


def main(argv) -> int:
    if os.name == "posix":
        _stop_on_signals()
    with contextlib.suppress(AttributeError, ValueError):  # don't die on a narrow console
        sys.stdout.reconfigure(errors="replace")
    want_socat = "--socat" in argv
    verbose = "-v" in argv or "--verbose" in argv
    jobs = jobs_from(argv)
    selected = list(PORTABLE)
    if want_socat:
        if shutil.which("socat"):
            selected += SOCAT
        else:
            print("note: --socat given but socat binary not found; skipping socat tests")

    skipped: list[str] = []
    unnoticed: list[str] = []
    if jobs == 1:
        print(f"running {len(selected)} test file(s)\n")
        failed = [name for name in selected
                  if not run_one(name, verbose, skipped, unnoticed)]
    else:
        rest, alone = schedule(selected)
        print(f"running {len(selected)} test file(s), {jobs} at a time"
              + (f", then {len(alone)} alone (SERIAL)" if alone else "") + "\n", flush=True)
        t0 = time.monotonic()
        # the ports _server.free_port() hands out, so that two files running at once never
        # get the same one
        ports = tempfile.mkdtemp(prefix="s2n_run_all_ports_")
        os.environ["SER2NETWEB_TEST_PORTS"] = ports
        try:
            failed = (run_many(rest, jobs, verbose, skipped, unnoticed)
                      + run_many(alone, 1, verbose, skipped, unnoticed))
        except BaseException:
            _stop_all()
            raise
        finally:
            del os.environ["SER2NETWEB_TEST_PORTS"]
            shutil.rmtree(ports, ignore_errors=True)
        order = {name: i for i, name in enumerate(selected)}
        failed.sort(key=lambda name: order[name])
        skipped.sort(key=lambda name: order[name])
        unnoticed.sort(key=lambda name: order[name])
        print(f"\n(wall time {time.monotonic() - t0:.0f}s)", end="")
    print(f"\n{'-' * 40}\n{len(selected) - len(failed)} passed, {len(failed)} failed")
    if skipped:
        print(f"{len(skipped)} passed with skipped parts (SKIP lines above): " + ", ".join(skipped))
    if unnoticed:
        print(f"{len(unnoticed)} passed with an error on stderr (-v shows it): "
              + ", ".join(unnoticed))
    if failed:
        print("FAILED: " + ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
