#!/bin/sh
# Install (or upgrade) the standalone Linux binary of a release as a systemd service.
# Download ser2netweb-linux-x64 (or -arm64), ser2netweb-standalone.service, this script and
# SHA256SUMS from the release into one folder, then:
#   sudo sh ser2netweb-install.sh                     # 127.0.0.1:8080 until you say otherwise
#   sudo sh ser2netweb-install.sh --listen 0.0.0.0:8080
# It checks the files against SHA256SUMS (when it is there) and that the binary runs here,
# then installs (the same names as the manual steps in docs/user-guide/service.md):
#   /usr/local/bin/ser2netweb                   the binary
#   /etc/systemd/system/ser2netweb.service      ser2netweb-standalone.service
#   /etc/systemd/system/ser2netweb-update.path, ser2netweb-update.service
#                                               the updater (below; this script carries them)
#   /var/lib/ser2netweb                         the data directory (0700, user ser2netweb)
# and the system user ser2netweb (its own group; the unit adds dialout for the serial
# ports), enables the service, (re)starts it and waits until it answers. Run again with a
# newer release to upgrade: the data directory and the user stay as they are. It refuses to
# hide another ser2netweb.service (a package's, or a source install in /opt/ser2netweb)
# unless --replace-unit is given.
#
# The updater: ser2netweb runs unprivileged and can't replace its own binary. When an admin
# chooses "Install" for a new release in Settings -> Updates, ser2netweb asks for it;
# ser2netweb-update.path sees that and starts ser2netweb-update.service, which as root
# checks the release itself (GitHub's checksums and attestations), installs the binary,
# restarts the service, and goes back to the binary before (kept as
# /usr/local/bin/ser2netweb.previous) when the new version doesn't come up
# (docs/user-guide/updates.md). With --no-self-update, updates go through this script only.
#
# Up to 2.9.x the binary was called ser2net, and ser2net-install.sh installed it as
# ser2net.service (/usr/local/bin/ser2net, /var/lib/ser2net, the user ser2net). This script
# moves such an install over: it stops and disables that service, moves /var/lib/ser2net to
# /var/lib/ser2netweb for the user ser2netweb, keeps its --listen address and moves your
# drop-ins of it along, and once the new service answers it removes the old unit and the
# old binary. A ser2net.service that its content doesn't show to be that script's (the
# classic ser2net daemon's package, a source install, your own) is left alone, and so is
# the user ser2net unless --remove-old-user is given.
#
# Options:
#   --binary FILE     the binary (default: ser2netweb-linux-<x64|arm64> next to this script)
#   --unit FILE       the unit (default: ser2netweb-standalone.service next to this script)
#   --listen IP:PORT  the web UI's address (a drop-in setting SER2NETWEB_BIND_IP /
#                     SER2NETWEB_PORT; use TLS on a network address, docs/user-guide/security.md)
#   --no-start        install and enable, but don't start
#   --no-self-update  don't install the updater (and remove one installed before)
#   --update-source DIR|URL
#                     a folder (/mnt/updates/ser2netweb) or a web server (https://...) the
#                     updater accepts releases from besides GitHub; may be given more than
#                     once. Written to /etc/ser2netweb/update-trust.json, root's own file,
#                     which you can edit (docs/user-guide/updates.md)
#   --replace-unit    install over another ser2netweb.service (stop and disable it first)
#   --remove-old-user also remove 2.9.x's user ser2net, unless something may still use it
#                     (the classic ser2net daemon is installed, or a process runs as it)
#   --uninstall       stop, disable and remove the service, the updater and the binary, the
#                     CAN buses' root helper (ser2netweb-helper.service) that runs it,
#                     and a 2.9.x install of ser2net-install.sh not moved over yet (the
#                     data directories and the users stay)
#   --root DIR        put the files under DIR only (a staged tree: no user is created and
#                     systemd is left alone; the commands to finish are printed)
set -eu

NAME=ser2netweb
BIN_DEST=/usr/local/bin/$NAME
UNIT_DEST=/etc/systemd/system/$NAME.service
DROPIN_DIR=/etc/systemd/system/$NAME.service.d
DATA=/var/lib/$NAME
CACHE=/var/cache/$NAME
USER_NAME=$NAME
# the updater (ser2netweb/updates/install/linux.py): its two units, what it accepts
UPDATE=$NAME-update
UPDATE_PATH_DEST=/etc/systemd/system/$UPDATE.path
UPDATE_SERVICE_DEST=/etc/systemd/system/$UPDATE.service
UPDATE_DROPIN_DIR=/etc/systemd/system/$UPDATE.service.d
UPDATE_CACHE=/var/cache/$UPDATE
TRUST=/etc/$NAME/update-trust.json
# what ser2net-install.sh of 2.9.x installed
OLD=ser2net
OLD_BIN=/usr/local/bin/$OLD
OLD_UNIT=/etc/systemd/system/$OLD.service
OLD_DROPIN_DIR=/etc/systemd/system/$OLD.service.d
OLD_DATA=/var/lib/$OLD
OLD_CACHE=/var/cache/$OLD
OLD_USER=$OLD
# where a package (the classic ser2net daemon's, for ser2net.service) puts its unit
VENDOR_DIRS="/run/systemd/system /usr/local/lib/systemd/system /usr/lib/systemd/system /lib/systemd/system"
HERE=$(cd "$(dirname "$0")" && pwd)

recover=""  # once 2.9.x's service is stopped: how to go back to it if the rest fails
say() { echo "$NAME-install: $*"; }
die() {
    echo "$NAME-install: ERROR: $*" >&2
    if [ -n "$recover" ]; then echo "$NAME-install: $recover" >&2; fi
    exit 1
}
usage() { sed -n '2,/^set -eu$/p' "$0" | sed -e '$d' -e 's/^# \{0,1\}//'; exit "${1:-0}"; }

# --update-source: one more source for the trust file (JSON, so nothing that would need
# escaping there)
sources="" sources_said=""
add_update_source() {
    case $1 in
        *'"'*|*'\'*) die "--update-source $1: a folder or an address without quotes and backslashes" ;;
    esac
    if [ "$(printf '%s' "$1" | LC_ALL=C tr -d '\000-\037\177' | wc -c)" != "$(printf '%s' "$1" | wc -c)" ]; then
        die "--update-source: a folder or an address without control characters"
    fi
    case $1 in
        http://?*|https://?*)
            host=${1#*://}
            host=${host%%/*}
            case $1 in *[[:space:]]*) die "--update-source $1: an address has no spaces" ;; esac
            case $host in *@*) die "--update-source: an address without a user name or password" ;; esac
            sources="$sources,
    {\"kind\": \"url\", \"url\": \"$1\"}" ;;
        /*)
            sources="$sources,
    {\"kind\": \"folder\", \"path\": \"$1\"}" ;;
        *) die "--update-source $1: give an absolute folder (/mnt/updates/$NAME) or an http(s):// address" ;;
    esac
    sources_said="$sources_said, $1"
}

binary="" unit="" listen="" start=1 replace=0 uninstall=0 root="" remove_old_user=0 self_update=1
while [ $# -gt 0 ]; do
    case $1 in
        --binary) [ $# -ge 2 ] || die "--binary needs a file"; binary=$2; shift ;;
        --unit) [ $# -ge 2 ] || die "--unit needs a file"; unit=$2; shift ;;
        --listen) [ $# -ge 2 ] || die "--listen needs IP:PORT"; listen=$2; shift ;;
        --no-start) start=0 ;;
        --no-self-update) self_update=0 ;;
        --update-source) [ $# -ge 2 ] || die "--update-source needs a folder or an http(s):// address"; add_update_source "$2"; shift ;;
        --replace-unit) replace=1 ;;
        --remove-old-user) remove_old_user=1 ;;
        --uninstall) uninstall=1 ;;
        --root) [ $# -ge 2 ] || die "--root needs a folder"; root=${2%/}; shift ;;
        -h|--help) usage 0 ;;
        *) echo "$NAME-install: unknown option: $1" >&2; usage 2 >&2 ;;
    esac
    shift
done

# (snap/hooks/configure has the same two functions)
valid_ipv4() (  # ADDRESS: four numbers 0-255 (a subshell: IFS and set stay inside)
    case $1 in *[!0-9.]*|*.) exit 1 ;; esac
    IFS=.
    # shellcheck disable=SC2086
    set -- $1
    [ $# = 4 ] || exit 1
    for n; do
        case $n in ''|0?*|????*) exit 1 ;; esac
        [ "$n" -le 255 ] || exit 1
    done
)
valid_ip() (  # ADDRESS: an IPv4 or IPv6 address, as ser2netweb takes it (no zone, no name)
    a=$1
    case $a in
        ''|*[!0-9A-Fa-f.:]*) exit 1 ;;
        *:*:*) ;;
        *) valid_ipv4 "$a"; exit ;;
    esac
    case $a in *:::*|*::*::*|:[!:]*|*[!:]:) exit 1 ;; esac
    case $a in *.*) valid_ipv4 "${a##*:}" || exit 1; a=${a%:*}:0:0 ;; esac  # (::ffff:1.2.3.4)
    short=0 groups=0
    case $a in *::*) short=1 ;; esac
    IFS=:
    # shellcheck disable=SC2086
    set -- $a
    for g; do
        case $g in '') continue ;; *.*|?????*) exit 1 ;; esac
        groups=$((groups + 1))
    done
    if [ "$short" = 1 ]; then [ "$groups" -le 7 ]; else [ "$groups" = 8 ]; fi
)
valid_address() {  # $ip and $port make a listen address
    case $port in ''|*[!0-9]*) return 1 ;; esac
    [ "$port" -ge 1 ] && [ "$port" -le 65535 ] || return 1
    valid_ip "$ip"
}
ip="" port=""
if [ -n "$listen" ]; then
    port=${listen##*:}
    ip=${listen%:*}
    ip=${ip#[}
    ip=${ip%]}
    case $port in ''|*[!0-9]*) die "--listen $listen: give IP:PORT (e.g. 0.0.0.0:8080)" ;; esac
    [ "$port" -ge 1 ] && [ "$port" -le 65535 ] || die "--listen $listen: the port must be 1-65535"
    valid_address || die "--listen $listen: give a whole IP address (e.g. 0.0.0.0, 192.168.1.10, [::])"
fi
listen_given=0
[ -z "$listen" ] || listen_given=1
if [ "$self_update" = 0 ] && [ -n "$sources" ]; then
    die "--update-source is for the updater, which --no-self-update leaves out"
fi

if [ -n "$root" ]; then
    [ -d "$root" ] || die "--root $root is not a folder"
    root=$(cd "$root" && pwd)
    live=0
else
    [ "$(id -u)" = 0 ] || die "run it as root (sudo sh $0 ...)"
    [ -d /run/systemd/system ] || die "this system doesn't run systemd; start the binary another way (docs/user-guide/install.md)"
    live=1
fi

# /tmp mounted noexec (hardened hosts): a binary unpacks itself on every start and can't
# load its libraries from there, so the service unpacks into its cache directory instead,
# and this script runs a binary with a scratch folder in /var/cache
noexec_tmp=0
if [ "$live" = 1 ] && awk '$2 == "/tmp" { split($4, o, ","); for (i in o) if (o[i] == "noexec") f = 1 } END { exit !f }' /proc/self/mounts; then
    noexec_tmp=1
fi
scratch=""
cleanup() {
    if [ -n "$scratch" ]; then rm -rf "$scratch"; fi
    rm -f "$root$BIN_DEST.new"
}
trap cleanup EXIT
if [ "$noexec_tmp" = 1 ]; then
    scratch=$(mktemp -d "/var/cache/$NAME-install.XXXXXX")
fi
version_of() {  # FILE: what it says to --version (it fails when it doesn't run)
    if command -v timeout >/dev/null 2>&1; then
        TMPDIR=${scratch:-${TMPDIR:-/tmp}} timeout 60 "$1" --version 2>&1
    else
        TMPDIR=${scratch:-${TMPDIR:-/tmp}} "$1" --version 2>&1
    fi
}

# --- what is installed now ----------------------------------------------------------
ours() {  # the installed ser2netweb.service is this script's (the binary's unit)
    [ -f "$root$UNIT_DEST" ] && grep -q "^ExecStart=$BIN_DEST " "$root$UNIT_DEST"
}
# ser2net.service in /etc/systemd/system is 2.9.x's ser2net-install.sh's only when its content
# says so: that release's binary unit, which runs /usr/local/bin/ser2net on /var/lib/ser2net
# as the user ser2net. The classic ser2net daemon's unit has the same name (and a hand-made
# copy of it may sit there): its name alone says nothing.
old_unit_ours() {
    [ -f "$root$OLD_UNIT" ] \
        && grep -qxF "ExecStart=$OLD_BIN --data-dir $OLD_DATA" "$root$OLD_UNIT" \
        && grep -qxF "User=$OLD_USER" "$root$OLD_UNIT" \
        && grep -qxF "Description=ser2net — serial-to-network bridge with web config UI" "$root$OLD_UNIT"
}
old_binary_ours() {  # /usr/local/bin/ser2net is 2.x's binary: it says "ser2net 2.<x>.<y>"
    [ -f "$root$OLD_BIN" ] && [ -x "$root$OLD_BIN" ] || return 1
    said=$(version_of "$root$OLD_BIN") || return 1
    case $said in "$OLD 2."[0-9]*) return 0 ;; esac  # (the classic daemon: "ser2net version …")
    return 1
}
old_dropin_ours() {  # FILE: a drop-in ser2net-install.sh wrote (its first line says so)
    head -n 1 "$1" 2>/dev/null | grep -q "^# written by $OLD-install\.sh"
}
other_ser2net() {  # another ser2net (the classic daemon, a source install) is there: prints where
    for d in $VENDOR_DIRS; do
        if [ -e "$root$d/$OLD.service" ]; then echo "$d/$OLD.service"; return 0; fi
    done
    if [ -e "$root$OLD_UNIT" ] && ! old_unit_ours; then echo "$OLD_UNIT"; return 0; fi
    for b in /usr/sbin/$OLD /usr/local/sbin/$OLD; do
        if [ -e "$root$b" ]; then echo "$b"; return 0; fi
    done
    return 1
}
HELPER=$NAME-helper
HELPER_DEST=/etc/systemd/system/$HELPER.service
HELPER_ALLOW=/etc/$NAME/helper.json
HELPER_DROPIN_DIR=/etc/systemd/system/$HELPER.service.d
noexec_dropin_ours() {  # FILE: a drop-in this script wrote (its first line says so)
    head -n 1 "$1" 2>/dev/null | grep -q "^# written by $NAME-install\.sh"
}
helper_ours() {  # the CAN buses' root helper, set up by hand (docs/CAN.md), runs this binary
    [ -f "$root$HELPER_DEST" ] && grep -q "^ExecStart=$BIN_DEST " "$root$HELPER_DEST"
}
old_user_removed=0
drop_old_user() {  # --remove-old-user: 2.9.x's account, when nothing else may use it
    if [ "$live" = 0 ]; then
        say "on the target system, once nothing runs as it any more: userdel $OLD_USER"
        return 0
    fi
    if ! getent passwd "$OLD_USER" >/dev/null; then
        say "there is no user $OLD_USER to remove"
        return 0
    fi
    home=$(getent passwd "$OLD_USER" | cut -d: -f6)
    why=""
    if [ "$home" != "$OLD_DATA" ]; then
        why="its home is $home, not the $OLD_DATA that $OLD-install.sh gave it"
    elif where=$(other_ser2net); then
        why="another ser2net is installed ($where: the classic daemon's, a source install's), which may use that account"
    elif command -v pgrep >/dev/null 2>&1 && pgrep -u "$OLD_USER" >/dev/null 2>&1; then
        why="processes still run as it"
    fi
    if [ -n "$why" ]; then
        say "kept the user $OLD_USER: $why"
        return 0
    fi
    userdel "$OLD_USER"
    if getent group "$OLD_USER" >/dev/null && [ -z "$(getent group "$OLD_USER" | cut -d: -f4)" ]; then
        groupdel "$OLD_USER" || true
    fi
    old_user_removed=1
    say "removed the user $OLD_USER"
}

# --- the updater's units ------------------------------------------------------------
# packaging/systemd/ser2netweb-update.path and packaging/systemd/ser2netweb-update.service as this release has
# them, carried here so that a release's four files stay all there is to download
# (tests/packaging/test_install_script.py keeps the copies the same)
update_path_unit() {
    cat <<'UNIT'
[Unit]
# Starts the updater of the standalone Linux binary (ser2netweb-update.service) when
# ser2netweb asks for an update: an admin chose "Install" in Settings -> Updates, and
# ser2netweb, which runs unprivileged and can't replace its own program, wrote
# updates/request.json into its data folder. ser2netweb-install.sh installs and enables
# both units (--no-self-update leaves them out). By hand, next to
# ser2netweb-standalone.service (docs/user-guide/updates.md):
#   sudo cp ser2netweb-update.path ser2netweb-update.service /etc/systemd/system/
#   sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb-update.path
# It also starts it while root's note of an update it began is there (beside the binary):
# that updater was killed, or the machine went down, before the update ended; the next
# run, at once (or at boot), finishes it: the new version's check, else the binary before.
# To switch self-update off (Settings -> Updates then says so, and how to update by hand):
#   sudo systemctl disable --now ser2netweb-update.path
Description=ser2netweb update — waits for an update request
Documentation=https://github.com/haliskilic/ser2netweb

[Path]
PathExists=/var/lib/ser2netweb/updates/request.json
PathExists=/usr/local/bin/.ser2netweb.update
Unit=ser2netweb-update.service

[Install]
WantedBy=paths.target
UNIT
}
update_service_unit() {
    cat <<'UNIT'
[Unit]
# The updater of the standalone Linux binary in /usr/local/bin/ser2netweb, which
# ser2netweb-install.sh installs with ser2netweb-update.path. ser2netweb runs unprivileged
# and can't replace its own program, which is root's. When an admin chooses "Install" in
# Settings -> Updates it writes updates/request.json into its data folder, the path unit
# sees that, and this unit runs once: as root, the INSTALLED binary (never the staged
# file) with --apply-update. It believes nothing in the data folder, which is the service
# account's: it asks GitHub itself for the release's manifest, checksums and attestations
# (or a folder / web server that root's /etc/ser2netweb/update-trust.json lists), installs
# only a release newer than the binary, copies the staged file while it checks its
# SHA-256, keeps the binary before as /usr/local/bin/ser2netweb.previous, restarts
# ser2netweb (and the helper unit when it runs), and puts the binary before back when the
# new version does not report within two minutes that it runs as before
# (ser2netweb/updates/install/linux.py; docs/user-guide/updates.md).
#   journalctl -u ser2netweb-update      what it did and why, step by step
# A proxy for its requests to GitHub: sudo systemctl edit ser2netweb-update, and add
#   [Service]
#   Environment=HTTPS_PROXY=http://proxy.example:3128
Description=ser2netweb update — installs a verified release of the binary (root)
Documentation=https://github.com/haliskilic/ser2netweb
After=network-online.target
Wants=network-online.target
# a request comes once per update: a dozen starts a minute is a loop, which stops here
StartLimitIntervalSec=60
StartLimitBurst=12

[Service]
Type=oneshot
# The installed binary. Should it end with an error while root's note of an update it began
# is still there (after the swap the binary is the new release, which may not run here at
# all), the binary before, ser2netweb.previous, finishes that update: it waits for the new
# version's report and puts itself back without one; it takes no request. Not on exit code
# 75: another update holds the lock (its note is its own, and it is at work).
ExecStart=/bin/sh -c '/usr/local/bin/ser2netweb --apply-update --data-dir /var/lib/ser2netweb && exit 0; rc=$$?; if [ "$$rc" != 75 ] && [ -e /usr/local/bin/.ser2netweb.update ] && [ -f /usr/local/bin/ser2netweb.previous ]; then echo "update: /usr/local/bin/ser2netweb ended with exit code $$rc, and an update it began did not end: /usr/local/bin/ser2netweb.previous finishes it"; exec /usr/local/bin/ser2netweb.previous --apply-update --data-dir /var/lib/ser2netweb; fi; exit $$rc'
# the checks, the restart, two minutes for the new version's report, a rollback (twice,
# with the binary before); an update that finds another in progress waits up to five
# minutes for it
TimeoutStartSec=20min
# a root process loads its code from the binary only, never from a folder a variable names
UnsetEnvironment=SER2NETWEB_LIB_OVERRIDE SER2NET_LIB_OVERRIDE

# --- Hardening (a root service: only what replacing the binary needs) ---
# root (no User=): the binary's folder is root's. Of root's capabilities only
#   CAP_DAC_OVERRIDE  read the request and the staged file in the data folder, which is
#                     the account ser2netweb's (0700), and write outcome.json there
#   CAP_CHOWN         hand outcome.json to that account, so that ser2netweb can read it
#   CAP_FOWNER        take the request away also from a folder its owner made sticky
CapabilityBoundingSet=CAP_DAC_OVERRIDE CAP_CHOWN CAP_FOWNER
NoNewPrivileges=true
# everything read-only but the binary's folder and the data folder. The data folder as a
# whole, not its updates/ subfolder: that name is the service account's to replace with a
# link, which systemd would follow, making whatever it points at writable here
ProtectSystem=strict
ReadWritePaths=/usr/local/bin /var/lib/ser2netweb
ProtectHome=true
# (the binary unpacks itself into its own /tmp)
PrivateTmp=true
PrivateDevices=true
ProtectProc=invisible
ProcSubset=pid
ProtectControlGroups=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectKernelLogs=true
ProtectClock=true
ProtectHostname=true
RestrictNamespaces=true
RestrictRealtime=true
RestrictSUIDSGID=true
LockPersonality=true
MemoryDenyWriteExecute=true
# AF_INET / AF_INET6: HTTPS to GitHub (or the web server root trusts) and DNS; AF_UNIX:
# systemctl's connection to systemd, the resolver's socket
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
SystemCallArchitectures=native
# as ser2netweb's other units, and the chown calls back (outcome.json, above)
SystemCallFilter=@system-service
SystemCallFilter=~@privileged @resources
SystemCallFilter=@chown
SystemCallErrorNumber=EPERM
UMask=0077
UNIT
}
install_update_units() {
    update_path_unit > "$root$UPDATE_PATH_DEST.new"
    update_service_unit > "$root$UPDATE_SERVICE_DEST.new"
    chmod 0644 "$root$UPDATE_PATH_DEST.new" "$root$UPDATE_SERVICE_DEST.new"
    mv -f "$root$UPDATE_PATH_DEST.new" "$root$UPDATE_PATH_DEST"
    mv -f "$root$UPDATE_SERVICE_DEST.new" "$root$UPDATE_SERVICE_DEST"
    say "installed $UPDATE_PATH_DEST and $UPDATE_SERVICE_DEST (the updater)"
    if [ "$noexec_tmp" = 1 ]; then
        mkdir -p "$root$UPDATE_DROPIN_DIR"
        printf '%s\n' "# written by $NAME-install.sh: /tmp is mounted noexec here, and the binary" \
            "# unpacks itself on every start (into its cache directory instead)" \
            "[Service]" "CacheDirectory=$UPDATE" "CacheDirectoryMode=0700" \
            "Environment=TMPDIR=$UPDATE_CACHE" > "$root$UPDATE_DROPIN_DIR/tmpdir.conf"
        chmod 0644 "$root$UPDATE_DROPIN_DIR/tmpdir.conf"
    fi
}
remove_update_units() {  # succeeds when there was something of the updater's to remove
    [ -e "$root$UPDATE_PATH_DEST" ] || [ -e "$root$UPDATE_SERVICE_DEST" ] || return 1
    if [ "$live" = 1 ]; then systemctl disable --now "$UPDATE.path" 9>&- 2>/dev/null || true; fi
    rm -f "$root$UPDATE_PATH_DEST" "$root$UPDATE_SERVICE_DEST" "$root$UPDATE_DROPIN_DIR/tmpdir.conf"
    rmdir "$root$UPDATE_DROPIN_DIR" 2>/dev/null || true
    return 0
}
write_trust() {  # --update-source: what root's updater accepts besides GitHub
    [ -n "$sources" ] || return 0
    [ -d "$root$(dirname "$TRUST")" ] || install -d -m 0755 "$root$(dirname "$TRUST")"
    printf '%s\n' '{' '  "format": 1,' '  "sources": [' "    {\"kind\": \"github\"}$sources" \
        '  ],' '  "require_github_match": true' '}' > "$root$TRUST.new"
    chmod 0644 "$root$TRUST.new"
    if [ -f "$root$TRUST" ] && ! cmp -s "$root$TRUST.new" "$root$TRUST"; then
        keep=$root$TRUST.$(date +%Y%m%d%H%M%S)
        cp -p "$root$TRUST" "$keep"
        say "$TRUST is written anew: the one before is kept as ${keep#"$root"}"
    fi
    mv -f "$root$TRUST.new" "$root$TRUST"
    say "the updater accepts releases from GitHub$sources_said ($TRUST; a folder or web server is compared with GitHub's release unless you set require_github_match to false there)"
}

# One change of the binary at a time: the updater's lock (the file root's updater takes with
# flock), held from here until this script ends. A note of an update the updater began and
# did not end goes: the binary this script installs (or removes) takes the place of that
# update, which a next run of the updater would otherwise finish on this binary. The lock's
# descriptor (9) is not handed on to systemctl and runuser (9>&-): none of them may hold it.
updater_lock() {
    lock_dir=$root$(dirname "$BIN_DEST")
    [ -d "$lock_dir" ] || return 0
    if command -v flock >/dev/null 2>&1; then
        exec 9>>"$lock_dir/.$NAME.lock" || die "$lock_dir/.$NAME.lock can't be opened"
        chmod 0600 "$lock_dir/.$NAME.lock" 2>/dev/null || true
        flock -w 300 9 || die "root's updater is changing $BIN_DEST (it holds $(dirname "$BIN_DEST")/.$NAME.lock): run this again once it has ended (journalctl -u $UPDATE)"
    else
        say "note: flock is not installed, so an update root's updater may be installing right now is not waited for"
    fi
    if [ -e "$lock_dir/.$NAME.update" ] || [ -L "$lock_dir/.$NAME.update" ]; then
        rm -f "$lock_dir/.$NAME.update"
        say "removed the note of an update root's updater did not end ($(dirname "$BIN_DEST")/.$NAME.update): $1"
    fi
    rm -f "$lock_dir/.$NAME.update".*.tmp
}

if [ "$uninstall" = 1 ]; then
    if [ -e "$root$UNIT_DEST" ] && ! ours; then
        die "$UNIT_DEST is not the binary's unit (it doesn't run $BIN_DEST): not removing it"
    fi
    updater_lock "the binary goes with it"
    old_install=0 old_bin=0
    if old_unit_ours; then
        old_install=1
        if old_binary_ours; then old_bin=1; fi
    fi
    if [ "$live" = 1 ] && [ -e "$UNIT_DEST" ]; then
        systemctl disable --now "$NAME.service" 9>&- || true
    fi
    rm -f "$root$UNIT_DEST" "$root$DROPIN_DIR/listen.conf" "$root$BIN_DEST"
    # (one the ser2netweb package wrote stays: its service needs it)
    for f in "$root$DROPIN_DIR/tmpdir.conf" "$root$HELPER_DROPIN_DIR/tmpdir.conf"; do
        if noexec_dropin_ours "$f"; then rm -f "$f"; fi
    done
    rmdir "$root$HELPER_DROPIN_DIR" 2>/dev/null || true
    rmdir "$root$DROPIN_DIR" 2>/dev/null || true
    # the updater, and what it keeps next to the binary (the binary before, its lock, the
    # note of an update it began)
    if remove_update_units; then say "removed the updater ($UPDATE_PATH_DEST, $UPDATE_SERVICE_DEST)"; fi
    # the root helper, which starts the binary removed here (your drop-ins stay)
    if helper_ours; then
        if [ "$live" = 1 ]; then systemctl disable --now "$HELPER.service" 9>&- || true; fi
        rm -f "$root$HELPER_DEST"
        say "removed the CAN buses' root helper too ($HELPER_DEST)"
        if [ -e "$root$HELPER_ALLOW" ]; then
            say "kept $HELPER_ALLOW (the interfaces it may set up; to remove it: sudo rm $HELPER_ALLOW)"
        fi
    fi
    bin_dir=$root$(dirname "$BIN_DEST")
    rm -f "$root$BIN_DEST.previous" "$bin_dir/.$NAME.new" "$bin_dir/.$NAME.previous.old" "$bin_dir/.$NAME.lock" "$bin_dir/.$NAME.update" "$bin_dir/.$NAME.update".*.tmp
    removed="$BIN_DEST and $UNIT_DEST"
    kept="$DATA and the user $USER_NAME"
    if [ "$old_install" = 1 ]; then  # 2.9.x's, never moved over: it goes as well
        if [ "$live" = 1 ]; then systemctl disable --now "$OLD.service" 9>&- || true; fi
        for f in "$root$OLD_DROPIN_DIR/listen.conf" "$root$OLD_DROPIN_DIR/tmpdir.conf"; do
            if [ -f "$f" ] && old_dropin_ours "$f"; then rm -f "$f"; fi
        done
        rmdir "$root$OLD_DROPIN_DIR" 2>/dev/null || true
        rm -f "$root$OLD_UNIT"
        removed="$removed, 2.9.x's $OLD_UNIT"
        if [ "$old_bin" = 1 ]; then
            rm -f "$root$OLD_BIN"
            removed="$removed and $OLD_BIN"
        elif [ -e "$root$OLD_BIN" ]; then
            say "note: kept $OLD_BIN: it doesn't say it is 2.9.x's binary (--version)"
        fi
        kept="$kept, and $OLD_DATA"
    fi
    [ "$live" = 0 ] || systemctl daemon-reload 9>&-
    if [ "$remove_old_user" = 1 ]; then drop_old_user; fi
    if [ "$old_install" = 1 ] && [ "$old_user_removed" = 0 ]; then kept="$kept and the user $OLD_USER"; fi
    say "removed $removed; kept $kept"
    say "(to remove them too: sudo userdel $USER_NAME && sudo rm -rf $DATA)"
    if [ -e "$root$TRUST" ]; then
        say "kept $TRUST as well (what the updater accepts; to remove it: sudo rm $TRUST)"
    fi
    exit 0
fi

if [ -e "$root$UNIT_DEST" ] && ! ours; then
    if grep -q "/opt/$NAME/$NAME.py" "$root$UNIT_DEST" 2>/dev/null; then
        what="a source install of $NAME (/opt/$NAME), whose data is in /opt/$NAME/data"
    else
        what="another program"
    fi
    [ "$replace" = 1 ] || die "$UNIT_DEST is $what. This would replace it; stop it first (systemctl disable --now $NAME), copy its data to $DATA if you want to keep it, then run this again with --replace-unit"
    say "replacing $UNIT_DEST ($what; a copy is kept as $UNIT_DEST.replaced)"
fi
# (the classic C ser2net daemon's package installs ser2net.service, which no longer clashes)
for d in $VENDOR_DIRS; do
    f=$d/$NAME.service
    [ -e "$root$f" ] || continue
    [ "$replace" = 1 ] || die "$f exists: most likely the $NAME package (.deb / .rpm), which installs the same service. This one would hide it; use the package's (systemctl enable --now $NAME), or stop and disable it first (systemctl disable --now $NAME), then run this again with --replace-unit"
    say "$f is hidden by $UNIT_DEST from now on"
done

# --- the files to install -----------------------------------------------------------
if [ -z "$binary" ]; then
    case $(uname -m) in
        x86_64|amd64) arch=x64 ;;
        aarch64|arm64) arch=arm64 ;;
        *) die "there is no standalone binary for $(uname -m); run $NAME from source (docs/user-guide/install.md) or use the Docker image" ;;
    esac
    binary=$HERE/ser2netweb-linux-$arch
fi
if [ -z "$unit" ]; then
    unit=$HERE/$NAME-standalone.service
fi
[ -f "$binary" ] || die "no binary at $binary (download it from the release next to this script, or name it with --binary)"
[ -f "$unit" ] || die "no unit at $unit (download $NAME-standalone.service from the release next to this script, or name it with --unit)"
grep -q "^ExecStart=$BIN_DEST " "$unit" || die "$unit is not the standalone binary's unit (no ExecStart=$BIN_DEST)"

verify() {  # verify FILE: against the SHA256SUMS next to it, when there is one
    sums=$(dirname "$1")/SHA256SUMS
    name=$(basename "$1")
    if [ ! -f "$sums" ]; then
        say "note: no SHA256SUMS next to $name: not verified"
        return 0
    fi
    want=$(awk -v n="$name" '$2 == n || $2 == "*" n { print $1; exit }' "$sums")
    if [ -z "$want" ]; then
        say "note: $name is not listed in $sums: not verified"
        return 0
    fi
    got=$(sha256sum "$1" | cut -d' ' -f1)
    [ "$got" = "$want" ] || die "$1 doesn't match $sums (sha256 $got, listed $want): download it again"
    say "$name: sha256 matches SHA256SUMS"
}
verify "$binary"
verify "$unit"

# the new binary goes next to its place first (a download isn't executable yet), and must
# run here before anything else is changed
owner=""
[ "$(id -u)" != 0 ] || owner="-o root -g root"
mkdir -p "$root$(dirname "$BIN_DEST")" "$root$(dirname "$UNIT_DEST")"
# shellcheck disable=SC2086  # (owner: two options or none)
install -m 0755 $owner "$binary" "$root$BIN_DEST.new"
version=$(version_of "$root$BIN_DEST.new") || die "$binary doesn't run here: $version"
case $version in
    "$NAME "*) say "binary: $version" ;;
    *) die "$binary is not $NAME (--version said: $version)" ;;
esac

# --- 2.9.x's install, to move over (nothing is changed yet) -----------------------------
empty() { [ -z "$(ls -A "$1" 2>/dev/null)" ]; }
migrate=0 old_bin=0 old_cache=0
if old_unit_ours; then
    migrate=1
    if [ -e "$root$OLD_DATA" ] && ! empty "$root$OLD_DATA"; then
        if [ -e "$root$DATA" ] && ! empty "$root$DATA"; then
            die "both $OLD_DATA (the data of 2.9.x's $OLD.service) and $DATA hold files: keep the one this install is to use (move or remove the other), then run this again"
        fi
        if [ "$live" = 1 ] && command -v mountpoint >/dev/null 2>&1 && mountpoint -q "$OLD_DATA"; then
            die "$OLD_DATA is a mount point, which can't be moved to $DATA: mount it at $DATA instead (and change /etc/fstab), then run this again"
        fi
    fi
    if old_binary_ours; then old_bin=1; fi
    old_listen=$root$OLD_DROPIN_DIR/listen.conf
    if [ "$listen_given" = 0 ] && [ -f "$old_listen" ] && old_dropin_ours "$old_listen"; then
        # its address, from the drop-in --listen wrote: Environment=SER2NET_BIND_IP=… SER2NET_PORT=…
        line=$(sed -n '/^Environment=SER2NET_BIND_IP=/{p;q;}' "$old_listen")
        ip=${line#Environment=SER2NET_BIND_IP=}
        ip=${ip%% *}
        port=${line##* SER2NET_PORT=}
        if [ -n "$line" ] && valid_address; then
            case $ip in *:*) listen="[$ip]:$port" ;; *) listen="$ip:$port" ;; esac
        fi
    fi
    if [ -f "$root$OLD_DROPIN_DIR/tmpdir.conf" ] && old_dropin_ours "$root$OLD_DROPIN_DIR/tmpdir.conf"; then
        old_cache=1
    fi
    say "found 2.9.x's install ($OLD_UNIT, $OLD_DATA): moving it over to $NAME"
elif [ -f "$root$OLD_UNIT" ]; then
    if grep -q "/opt/$OLD/$OLD\.py" "$root$OLD_UNIT" 2>/dev/null; then
        say "note: $OLD_UNIT runs a source install in /opt/$OLD (2.9.x or older), which is left as it is; if this binary takes its place, stop it first (systemctl disable --now $OLD): both take 127.0.0.1:8080 unless told otherwise (docs/user-guide/service.md: Upgrading from 2.9.x)"
    else
        say "note: $OLD_UNIT is not the one $OLD-install.sh of 2.9.x installed (the classic ser2net daemon's?): left as it is"
    fi
elif [ -f "$root$OLD_DATA/config.json" ] && grep -q '"admin_ui"' "$root$OLD_DATA/config.json" 2>/dev/null; then
    say "note: $OLD_DATA looks like the data of a 2.x install whose service is gone; this install uses $DATA (to use that data: docs/user-guide/service.md, Upgrading from 2.9.x)"
fi

# --- the system user ----------------------------------------------------------------
if [ "$live" = 1 ]; then
    getent group dialout >/dev/null || die "this system has no 'dialout' group, which the unit gives the service for the serial ports (SupplementaryGroups=dialout); create it, or give the serial devices' group with a drop-in (systemctl edit $NAME)"
    if getent passwd "$USER_NAME" >/dev/null; then
        say "user $USER_NAME exists"
    else
        nologin=$(command -v nologin || echo /usr/sbin/nologin)
        useradd --system --user-group --home-dir "$DATA" -M -s "$nologin" "$USER_NAME"
        say "created the system user $USER_NAME"
    fi
fi

# --- the files ----------------------------------------------------------------------
updater_lock "the binary installed now takes its place"
mv -f "$root$BIN_DEST.new" "$root$BIN_DEST"  # (a running copy keeps its old file)
say "installed $BIN_DEST"

if [ -e "$root$UNIT_DEST" ] && ! ours; then
    cp -p "$root$UNIT_DEST" "$root$UNIT_DEST.replaced"
elif [ -e "$root$UNIT_DEST" ] && ! cmp -s "$unit" "$root$UNIT_DEST"; then
    keep=$root$UNIT_DEST.$(date +%Y%m%d%H%M%S)
    cp -p "$root$UNIT_DEST" "$keep"
    say "the installed unit differs from this release's: the old one is kept as ${keep#"$root"} (put your changes in a drop-in: systemctl edit $NAME)"
fi
# shellcheck disable=SC2086
install -m 0644 $owner "$unit" "$root$UNIT_DEST"
say "installed $UNIT_DEST"

if [ -n "$listen" ] || [ "$noexec_tmp" = 1 ]; then
    mkdir -p "$root$DROPIN_DIR"
fi
if [ -n "$listen" ]; then
    printf '%s\n' "# written by $NAME-install.sh --listen (change it with: systemctl edit $NAME)" \
        "[Service]" "Environment=SER2NETWEB_BIND_IP=$ip SER2NETWEB_PORT=$port" > "$root$DROPIN_DIR/listen.conf"
    chmod 0644 "$root$DROPIN_DIR/listen.conf"
    if [ "$listen_given" = 1 ]; then
        say "the web UI listens on $listen ($DROPIN_DIR/listen.conf)"
    else
        say "the web UI listens on $listen, as 2.9.x's service did ($DROPIN_DIR/listen.conf)"
    fi
fi
if [ "$noexec_tmp" = 1 ]; then
    printf '%s\n' "# written by $NAME-install.sh: /tmp is mounted noexec here, and the binary" \
        "# unpacks itself on every start (into its cache directory instead)" \
        "[Service]" "CacheDirectory=$NAME" "CacheDirectoryMode=0700" \
        "Environment=TMPDIR=$CACHE" > "$root$DROPIN_DIR/tmpdir.conf"
    chmod 0644 "$root$DROPIN_DIR/tmpdir.conf"
    say "/tmp is mounted noexec: the service unpacks into $CACHE ($DROPIN_DIR/tmpdir.conf)"
    # the root helper runs the same binary (not where a drop-in sets TMPDIR already)
    if helper_ours && ! grep -qs '^Environment=.*TMPDIR=' "$root$HELPER_DROPIN_DIR"/*.conf; then
        mkdir -p "$root$HELPER_DROPIN_DIR"
        printf '%s\n' "# written by $NAME-install.sh: /tmp is mounted noexec here, and the binary" \
            "# unpacks itself on every start (into its cache directory instead)" \
            "[Service]" "CacheDirectory=$HELPER" "CacheDirectoryMode=0700" \
            "Environment=TMPDIR=/var/cache/$HELPER" > "$root$HELPER_DROPIN_DIR/tmpdir.conf"
        chmod 0644 "$root$HELPER_DROPIN_DIR/tmpdir.conf"
    fi
fi

# --- the updater ----------------------------------------------------------------------
if [ "$self_update" = 1 ]; then
    install_update_units
    write_trust
elif remove_update_units; then
    say "--no-self-update: removed the updater ($UPDATE_PATH_DEST, $UPDATE_SERVICE_DEST); update with this script"
else
    say "--no-self-update: no updater; update with this script (docs/user-guide/updates.md)"
fi

# --- moving 2.9.x's install over: its service, data and drop-ins --------------------
moved=0
if [ "$migrate" = 1 ]; then
    if [ "$live" = 1 ]; then
        systemctl disable --now "$OLD.service" 9>&- || true
        recover="2.9.x's $OLD.service is still installed, stopped. To go back to it: sudo systemctl disable --now $NAME; sudo systemctl enable --now $OLD"
        say "stopped and disabled 2.9.x's $OLD.service"
    fi
    if [ -e "$root$OLD_DATA" ]; then
        if [ -d "$root$DATA" ] && empty "$root$DATA"; then rmdir "$root$DATA"; fi
        if [ -e "$root$DATA" ]; then
            rmdir "$root$OLD_DATA" 2>/dev/null || true  # (an empty one; $DATA holds the data)
        else
            mv "$root$OLD_DATA" "$root$DATA"
            chmod 0700 "$root$DATA"
            if [ "$live" = 1 ]; then chown -R "$USER_NAME:$USER_NAME" "$DATA"; fi
            moved=1
            if [ "$live" = 1 ]; then
                recover="${recover%"; sudo systemctl enable --now $OLD"}; sudo mv $DATA $OLD_DATA; sudo chown -R $OLD_USER:$OLD_USER $OLD_DATA; sudo systemctl enable --now $OLD"
                say "moved $OLD_DATA to $DATA (the user $USER_NAME's now)"
            else
                say "moved $OLD_DATA to $DATA"
            fi
        fi
    fi
    if [ -d "$root$OLD_DROPIN_DIR" ]; then
        for f in "$root$OLD_DROPIN_DIR"/*; do
            [ -e "$f" ] || [ -L "$f" ] || continue
            n=$(basename "$f")
            if old_dropin_ours "$f"; then
                # listen.conf: its address is in the new one (or --listen replaced it);
                # tmpdir.conf: written anew above where /tmp is noexec
                if [ "$n" = tmpdir.conf ] || { [ "$n" = listen.conf ] && [ -n "$listen" ]; }; then
                    rm -f "$f"
                    continue
                fi
            fi
            mkdir -p "$root$DROPIN_DIR"
            dest=$DROPIN_DIR/$n
            [ ! -e "$root$dest" ] || dest=$dest.from-$OLD  # (not read by systemd: merge it by hand)
            mv "$f" "$root$dest"
            say "moved the drop-in $OLD_DROPIN_DIR/$n to $dest: check it for 2.9.x's names ($OLD, $OLD_DATA)"
        done
        rmdir "$root$OLD_DROPIN_DIR" 2>/dev/null || true
    fi
fi

if [ "$moved" = 1 ]; then
    :
elif [ -d "$root$DATA" ]; then
    say "data directory $DATA exists: kept as it is"
elif [ "$live" = 1 ]; then
    install -d -m 0700 -o "$USER_NAME" -g "$USER_NAME" "$DATA"
    say "created $DATA"
else
    mkdir -p "$root$DATA"
    chmod 0700 "$root$DATA"
fi

finish_migration() {  # the new service is in place: 2.9.x's unit and binary go
    [ "$migrate" = 1 ] || return 0
    rm -f "$root$OLD_UNIT"
    gone=$OLD_UNIT
    if [ "$old_bin" = 1 ]; then
        rm -f "$root$OLD_BIN"
        gone="$gone and $OLD_BIN"
    elif [ -e "$root$OLD_BIN" ]; then
        say "note: kept $OLD_BIN: it doesn't say it is 2.9.x's binary (--version)"
    fi
    if [ "$old_cache" = 1 ] && [ -d "$root$OLD_CACHE" ]; then
        # what the binary unpacked there (PyInstaller's _MEI* folders), then the folder
        find "$root$OLD_CACHE" -mindepth 1 -maxdepth 1 -name '_MEI*' -exec rm -rf {} + || true
        rmdir "$root$OLD_CACHE" 2>/dev/null || true
    fi
    [ "$live" = 0 ] || systemctl daemon-reload 9>&-
    recover=""
    say "removed 2.9.x's $gone"
    for d in $VENDOR_DIRS; do
        if [ -e "$root$d/$OLD.service" ]; then
            say "note: $d/$OLD.service (the classic ser2net daemon's) is no longer hidden; it stays disabled"
        fi
    done
    if [ "$remove_old_user" = 1 ]; then
        drop_old_user
    elif [ "$live" = 1 ] && getent passwd "$OLD_USER" >/dev/null; then
        say "the user $OLD_USER stays; once nothing uses it: sudo userdel $OLD_USER (or run this again with --remove-old-user, which checks that first)"
    fi
}

old_user_only() {  # --remove-old-user without a 2.9.x install to move over (any more)
    if [ "$migrate" = 0 ] && [ "$remove_old_user" = 1 ]; then drop_old_user; fi
}

if [ "$live" = 0 ]; then
    finish_migration
    old_user_only
    say "staged in $root. On the target system, finish with:"
    if [ "$migrate" = 1 ]; then
        echo "  systemctl disable --now $OLD    # first: 2.9.x's service"
    fi
    echo "  useradd --system --user-group --home-dir $DATA -M -s /usr/sbin/nologin $USER_NAME"
    if [ "$moved" = 1 ]; then
        echo "  chown -R $USER_NAME:$USER_NAME $DATA"
    else
        echo "  chown $USER_NAME:$USER_NAME $DATA"
    fi
    if [ "$self_update" = 1 ]; then
        echo "  systemctl daemon-reload && systemctl enable --now $NAME $UPDATE.path"
    else
        echo "  systemctl daemon-reload && systemctl enable --now $NAME"
    fi
    if helper_ours; then
        echo "  systemctl try-restart $HELPER    # the root helper runs this binary too"
    fi
    exit 0
fi

# --- systemd ------------------------------------------------------------------------
systemctl daemon-reload 9>&-
systemctl enable "$NAME.service" 9>&-
if [ "$self_update" = 1 ]; then systemctl enable "$UPDATE.path" 9>&-; fi
if [ "$start" = 0 ]; then
    finish_migration
    old_user_only
    if [ "$self_update" = 1 ]; then
        say "enabled; (re)start it with: sudo systemctl restart $NAME $UPDATE.path"
    else
        say "enabled; (re)start it with: sudo systemctl restart $NAME"
    fi
    if helper_ours; then
        say "the root helper runs this binary too: sudo systemctl try-restart $HELPER"
    fi
    exit 0
fi
# the root helper, when it runs: first, so that ser2netweb finds its own version of it
if helper_ours && systemctl is-active --quiet "$HELPER.service" 9>&-; then
    if systemctl restart "$HELPER.service" 9>&-; then
        say "restarted $HELPER.service, which runs this binary too"
    else
        say "note: $HELPER.service could not be restarted (journalctl -u $HELPER)"
    fi
fi
systemctl restart "$NAME.service" 9>&-
say "started; waiting for it to answer ..."
tmp=/tmp
[ "$noexec_tmp" = 0 ] || tmp=$CACHE
answer=""
for _ in $(seq 1 60); do
    if systemctl is-failed --quiet "$NAME.service" 9>&-; then
        journalctl -u "$NAME.service" -n 30 --no-pager || true
        die "the service failed to start (above: journalctl -u $NAME)"
    fi
    if answer=$(runuser -u "$USER_NAME" -- env TMPDIR="$tmp" "$BIN_DEST" --data-dir "$DATA" --healthcheck 9>&- 2>&1); then
        break
    fi
    answer=""
    sleep 1
done
if [ -z "$answer" ]; then
    journalctl -u "$NAME.service" -n 30 --no-pager || true
    die "the service runs but doesn't answer (journalctl -u $NAME)"
fi
say "running: $answer"
if [ "$self_update" = 1 ]; then
    # (restart: a path unit that ran already takes the new file's settings)
    systemctl restart "$UPDATE.path" 9>&-
    say "updates: an admin installs a new release in Settings -> Updates ($UPDATE.service does it as root; to switch that off: sudo systemctl disable --now $UPDATE.path)"
fi
finish_migration
old_user_only
say "set the first password in the browser, or: sudo -u $USER_NAME $BIN_DEST --data-dir $DATA --set-password admin"
[ -n "$listen" ] || say "another address (the network, with TLS there): sudo sh $0 --listen 0.0.0.0:8080 (docs/user-guide/service.md)"
say "logs: journalctl -u $NAME, and $DATA/all.log"
