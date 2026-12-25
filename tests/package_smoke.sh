#!/bin/sh
# Smoke test of the .deb / .rpm packages (CI jobs "package on ..." in standalone.yml) that
# tools/build/build_packages.py wrote into packages/, run from the repository's root:
#   tests/package_smoke.sh IMAGE ARCH [systemd]
#       In a clean IMAGE container of the runner's ARCH (x64 / arm64; debian:12 and
#       ubuntu:24.04 get the .deb, fedora:latest and almalinux:9 the .rpm), installed with
#       apt / dnf as the README says. With "systemd", systemd is installed first, so the
#       package's scripts use systemd-sysusers / systemd-tmpfiles; without, their useradd /
#       mkdir way. Then: --version; the unit, the sysusers.d / tmpfiles.d entries and the
#       licences in place; the system account ser2netweb (home /var/lib/ser2netweb, no
#       shell) and /var/lib/ser2netweb (0700, the account's); the service not enabled, nor
#       the helper's (ser2netweb-helper.service: /usr/bin/ser2netweb helper, as root); no
#       package named but its own (Provides / Conflicts / Replaces / Breaks / Obsoletes);
#       --about says it is the package's, --help that its default data directory is
#       /var/lib/ser2netweb, and --set-password without --data-dir, run as the account
#       (su), writes config.json there. Removed: the executable, the unit and the folder
#       of the documentation are gone (the .rpm owns its folders, #293), the data and the
#       account stay; installed again over them.
#   tests/package_smoke.sh --host
#       The .deb on the runner itself (systemd as PID 1, passwordless sudo: a throwaway
#       machine only): neither enabled nor started; systemctl enable --now answers on
#       /healthz, running as ser2netweb; --healthcheck as the account without --data-dir;
#       the helper, started in its sandbox, has its socket (0660 root:ser2netweb) and
#       answers the account's ping; installed again (an upgrade): restarted; removed: both
#       stopped and disabled, the data and the account kept. Then installed with /tmp mounted
#       noexec: both services run (they unpack into /var/cache), a removal takes the drop-ins.
set -eu

fail() {
    echo "FAIL: $*"
    exit 1
}

# the version as the packages have it inside: 3.0.0-rc.1 -> 3.0.0~rc.1
inner_version() { echo "$1" | sed 's/-/~/'; }

inside() {  # inside PACKAGE VERSION [systemd]: in the container, as root
    pkg=$1 version=$2 with=${3:-}
    case "$pkg" in
        *.deb)
            export DEBIAN_FRONTEND=noninteractive
            apt-get update -qq
            if [ "$with" = systemd ]; then
                apt-get install -y -qq --no-install-recommends systemd >/dev/null
            fi
            install_it() { apt-get install -y -qq "$pkg" >/dev/null; }
            remove_it() { apt-get remove -y -qq ser2netweb >/dev/null; }
            ;;
        *.rpm)
            if [ "$with" = systemd ]; then dnf install -y -q systemd >/dev/null; fi
            install_it() { dnf install -y -q "$pkg" >/dev/null; }
            remove_it() { dnf remove -y -q ser2netweb >/dev/null; }
            ;;
        *) fail "not a package: $pkg" ;;
    esac
    echo "systemd-sysusers: $(command -v systemd-sysusers || echo none)," \
        "systemd-tmpfiles: $(command -v systemd-tmpfiles || echo none)"
    install_it

    got=$(ser2netweb --version)
    [ "$got" = "ser2netweb $version" ] || fail "--version says $got"
    unit=/usr/lib/systemd/system/ser2netweb.service
    grep -qx 'ExecStart=/usr/bin/ser2netweb --data-dir /var/lib/ser2netweb' "$unit" ||
        fail "$unit doesn't run /usr/bin/ser2netweb --data-dir /var/lib/ser2netweb"
    grep -qx 'User=ser2netweb' "$unit" || fail "$unit doesn't run as ser2netweb"
    helper_unit=/usr/lib/systemd/system/ser2netweb-helper.service
    grep -qx 'ExecStart=/usr/bin/ser2netweb helper' "$helper_unit" ||
        fail "$helper_unit doesn't run /usr/bin/ser2netweb helper"
    grep -qx 'CapabilityBoundingSet=CAP_NET_ADMIN' "$helper_unit" ||
        fail "$helper_unit: more than CAP_NET_ADMIN"
    for f in /usr/lib/sysusers.d/ser2netweb.conf /usr/lib/tmpfiles.d/ser2netweb.conf; do
        [ -f "$f" ] || fail "missing: $f"
    done
    # The licence texts and the guides: in the package, and on disk unless the image keeps dpkg from
    # installing /usr/share/doc (Ubuntu's minimal images: path-exclude in
    # /etc/dpkg/dpkg.cfg.d, which keeps the copyright files only)
    case "$pkg" in
        *.deb)
            listed=$(dpkg-deb -c "$pkg" | awk '{print $NF}' | sed 's|^\.||')
            if grep -qsxF 'path-exclude=/usr/share/doc/*' /etc/dpkg/dpkg.cfg.d/*; then
                docs_installed=
            else
                docs_installed=1
            fi
            [ -f /usr/share/doc/ser2netweb/copyright ] || fail "missing: the copyright file"
            ;;
        *.rpm)
            listed=$(rpm -qlp "$pkg")
            docs_installed=1  # (not %doc files, which tsflags=nodocs would leave out)
            ;;
    esac
    for f in /usr/share/doc/ser2netweb/LICENSE /usr/share/doc/ser2netweb/NOTICE \
        /usr/share/doc/ser2netweb/COMMERCIAL_LICENSE.md \
        /usr/share/doc/ser2netweb/THIRD-PARTY-NOTICES.md \
        /usr/share/doc/ser2netweb/THIRD-PARTY-LICENSES.txt \
        /usr/share/doc/ser2netweb/GUIDE.md /usr/share/doc/ser2netweb/tr/REHBER.md \
        /usr/share/doc/ser2netweb/user-guide/index.md \
        /usr/share/doc/ser2netweb/tr/kilavuz/index.md \
        /usr/share/doc/ser2netweb/use-cases/index.md \
        /usr/share/doc/ser2netweb/tr/use-cases/index.md \
        /usr/share/doc/ser2netweb/CAN.md /usr/share/doc/ser2netweb/tr/CAN.md \
        /usr/share/doc/ser2netweb/maintainers/PACKAGING.md \
        /usr/share/doc/ser2netweb/tr/maintainers/PACKAGING.md; do
        echo "$listed" | grep -qxF "$f" || fail "the package has no $f"
        if [ -n "$docs_installed" ]; then
            [ -f "$f" ] || fail "missing: $f"
        fi
    done
    [ -n "$docs_installed" ] || echo "(this image excludes /usr/share/doc: the licence texts" \
        "and the guides are in the package, only the copyright file is installed)"
    entry=$(getent passwd ser2netweb) || fail "no account ser2netweb"
    uid=$(echo "$entry" | cut -d: -f3)
    home=$(echo "$entry" | cut -d: -f6)
    shell=$(echo "$entry" | cut -d: -f7)
    [ "$home" = /var/lib/ser2netweb ] || fail "the account's home is $home"
    case "$shell" in */nologin | */false) ;; *) fail "the account's shell is $shell" ;; esac
    [ "$uid" -lt 1000 ] || fail "ser2netweb is not a system account (uid $uid)"
    mode=$(stat -c '%a %U %G' /var/lib/ser2netweb)
    [ "$mode" = "700 ser2netweb ser2netweb" ] || fail "/var/lib/ser2netweb is $mode"
    [ ! -e /etc/systemd/system/multi-user.target.wants/ser2netweb.service ] ||
        fail "the install enabled the service"
    [ ! -e /etc/systemd/system/multi-user.target.wants/ser2netweb-helper.service ] ||
        fail "the install enabled the helper"
    want=$(inner_version "$version")
    case "$pkg" in
        *.deb)
            [ "$(dpkg-query -W -f='${Version}' ser2netweb)" = "$want" ] || fail "version"
            others=$(dpkg-query -W -f='${Provides}${Conflicts}${Replaces}${Breaks}' ser2netweb)
            ;;
        *.rpm)
            [ "$(rpm -q --qf '%{VERSION}-%{RELEASE}' ser2netweb)" = "$want-1" ] || fail "version"
            others=$( (rpm -q --conflicts ser2netweb
                rpm -q --obsoletes ser2netweb
                rpm -q --provides ser2netweb | grep -v '^ser2netweb\b') | grep -v '^(none)$' || true)
            ;;
    esac
    [ -z "$others" ] || fail "the package names another: $others"
    ser2netweb --about | grep -qxF "Build: standalone executable, Linux package (.deb / .rpm / AUR)" ||
        fail "--about: $(ser2netweb --about | grep Build:)"
    COLUMNS=500 ser2netweb --help | grep -qF "here: /var/lib/ser2netweb." ||
        fail "--help names another default data directory"
    if ! command -v su >/dev/null; then  # (util-linux; a minimal image may lack it)
        if command -v dnf >/dev/null; then dnf install -y -q util-linux >/dev/null; fi
    fi
    printf '%s\n' package-smoke-pass-1 |
        su -s /bin/sh -c 'ser2netweb --set-password admin' ser2netweb
    owner=$(stat -c %U /var/lib/ser2netweb/config.json)
    [ "$owner" = ser2netweb ] || fail "config.json belongs to $owner"

    remove_it
    [ ! -e /usr/bin/ser2netweb ] && [ ! -e "$unit" ] && [ ! -e "$helper_unit" ] ||
        fail "the removal left files"
    # (rpm removes only the folders a package owns: the .rpm lists those of its documentation)
    [ ! -e /usr/share/doc/ser2netweb ] ||
        fail "the removal left /usr/share/doc/ser2netweb: $(find /usr/share/doc/ser2netweb | head -5)"
    getent passwd ser2netweb >/dev/null || fail "the removal deleted the account"
    [ -f /var/lib/ser2netweb/config.json ] || fail "the removal deleted the data"
    install_it
    [ "$(getent passwd ser2netweb | cut -d: -f3)" = "$uid" ] || fail "a new account"
    mode=$(stat -c '%a %U %G' /var/lib/ser2netweb)
    [ "$mode" = "700 ser2netweb ser2netweb" ] || fail "installed again: /var/lib/ser2netweb is $mode"
    [ "$(stat -c %U /var/lib/ser2netweb/config.json)" = ser2netweb ] || fail "installed again"
    echo "PASS: $(basename "$pkg") (${with:-no systemd})"
}

host() {  # host PACKAGE VERSION: on the runner (systemd as PID 1)
    pkg=$1 version=$2
    show() { systemctl show -p "$1" --value ser2netweb; }
    diagnose() {
        sudo systemctl status ser2netweb --no-pager || true
        sudo journalctl -u ser2netweb --no-pager -o cat -n 60 || true
    }
    healthy() {
        for _ in $(seq 1 90); do
            curl -fsS http://127.0.0.1:8080/healthz 2>/dev/null | grep -q ok && return 0
            sleep 1
        done
        diagnose
        fail "no /healthz after 90 s"
    }
    sudo apt-get install -y -qq "./$pkg" >/dev/null
    [ "$(ser2netweb --version)" = "ser2netweb $version" ] || fail "--version"
    [ "$(systemctl is-enabled ser2netweb || true)" = disabled ] || fail "the install enabled it"
    [ "$(show ActiveState)" = inactive ] || fail "the install started it"
    sudo systemctl enable --now ser2netweb
    healthy
    pid=$(show MainPID)
    [ "$(stat -c %U "/proc/$pid")" = ser2netweb ] || fail "runs as $(stat -c %U "/proc/$pid")"
    sudo -u ser2netweb ser2netweb --healthcheck || fail "--healthcheck without --data-dir"
    # the helper (CAN buses): installed, off; started, its sandbox lets it run and listen
    helper() { systemctl show -p "$1" --value ser2netweb-helper; }
    [ "$(systemctl is-enabled ser2netweb-helper || true)" = disabled ] ||
        fail "the install enabled the helper"
    sudo systemctl start ser2netweb-helper
    for _ in $(seq 1 60); do
        sudo test -S /run/ser2netweb/helper.sock && break
        sleep 1
    done
    sock=$(sudo stat -c '%a %U %G' /run/ser2netweb/helper.sock 2>&1 || true)
    if [ "$sock" != "660 root ser2netweb" ]; then
        sudo journalctl -u ser2netweb-helper --no-pager -o cat -n 40 || true
        fail "the helper's socket: $sock"
    fi
    reply=$(sudo -u ser2netweb python3 -c 'import socket
s = socket.socket(socket.AF_UNIX)
s.connect("/run/ser2netweb/helper.sock")
s.sendall(b"{\"op\": \"ping\"}\n")
print(s.recv(4096).decode().strip())')
    echo "$reply" | grep -qF '"ok":true' || fail "the helper's ping: $reply"
    sudo apt-get install -y -qq --reinstall "./$pkg" >/dev/null
    healthy
    [ "$(show MainPID)" != "$pid" ] || fail "an upgrade didn't restart it"
    [ "$(show ActiveState)" = active ] || { diagnose; fail "not active after the upgrade"; }
    [ "$(helper ActiveState)" = active ] || fail "the upgrade stopped the helper"
    sudo apt-get remove -y -qq ser2netweb >/dev/null
    [ "$(show ActiveState)" = inactive ] || fail "the removal left it $(show ActiveState)"
    # (the removal stops it; if it is still going, say how, with its journal)
    for _ in $(seq 1 15); do
        [ "$(helper ActiveState)" = inactive ] && break
        sleep 1
    done
    if [ "$(helper ActiveState)" != inactive ]; then
        sudo systemctl status ser2netweb-helper --no-pager -l || true
        sudo journalctl -u ser2netweb-helper --no-pager -o short-precise -n 40 || true
        fail "the removal left the helper $(helper ActiveState) ($(helper SubState), result $(helper Result))"
    fi
    [ ! -e /etc/systemd/system/multi-user.target.wants/ser2netweb.service ] ||
        fail "the removal left it enabled"
    sudo test -f /var/lib/ser2netweb/config.json || fail "the removal deleted the data"
    getent passwd ser2netweb >/dev/null || fail "the removal deleted the account"

    # a hardened host's /tmp (the executable can't load what it unpacks there)
    sudo mount --bind /tmp /tmp
    sudo mount -o remount,bind,noexec /tmp
    trap 'sudo umount /tmp || true' EXIT
    sudo apt-get install -y -qq "./$pkg" >/dev/null
    for u in ser2netweb ser2netweb-helper; do
        grep -qx "Environment=TMPDIR=/var/cache/$u" "/etc/systemd/system/$u.service.d/tmpdir.conf" ||
            fail "no tmpdir drop-in for $u with a noexec /tmp"
    done
    sudo systemctl enable --now ser2netweb
    healthy
    [ "$(show NRestarts)" = 0 ] || { diagnose; fail "restarted with a noexec /tmp"; }
    sudo systemctl start ser2netweb-helper
    for _ in $(seq 1 60); do
        sudo test -S /run/ser2netweb/helper.sock && break
        sleep 1
    done
    sudo test -S /run/ser2netweb/helper.sock || {
        sudo journalctl -u ser2netweb-helper --no-pager -o cat -n 40 || true
        fail "the helper doesn't run with a noexec /tmp"
    }
    sudo apt-get remove -y -qq ser2netweb >/dev/null
    [ ! -e /etc/systemd/system/ser2netweb.service.d ] &&
        [ ! -e /etc/systemd/system/ser2netweb-helper.service.d ] ||
        fail "the removal left the tmpdir drop-ins"
    sudo umount /tmp
    trap - EXIT
    echo "PASS: $(basename "$pkg") on systemd: enable --now, upgrade, removal, noexec /tmp"
}

case "${1:-}" in
    --inside)
        shift
        inside "$@"
        ;;
    --host)
        version=$(python3 tools/build/build_packages.py version)
        host "packages/$(python3 tools/build/build_packages.py names --arch x64 --format deb)" "$version"
        ;;
    "" | -*)
        echo "usage: $0 IMAGE ARCH [systemd] | --host" >&2
        exit 2
        ;;
    *)
        image=$1 arch=$2 with=${3:-}
        case "$image" in debian* | ubuntu*) fmt=deb ;; *) fmt=rpm ;; esac
        version=$(python3 tools/build/build_packages.py version)
        name=$(python3 tools/build/build_packages.py names --arch "$arch" --format "$fmt")
        [ -f "packages/$name" ] || fail "no packages/$name"
        docker run --rm -v "$PWD:/src:ro" "$image" \
            sh /src/tests/package_smoke.sh --inside "/src/packages/$name" "$version" "$with"
        ;;
esac
