#!/bin/sh
# The ser2netweb package, once its files are in place (.deb postinst, .rpm %post), on an
# install and on an upgrade: the account and the data directory of its service, then
# systemd reads the units again. The services are neither enabled nor started here
# (sudo systemctl enable --now ser2netweb, and ser2netweb-helper for the CAN buses); an
# upgrade restarts each one that was running.
set -e

if command -v systemd-sysusers >/dev/null 2>&1; then
    systemd-sysusers /usr/lib/sysusers.d/ser2netweb.conf
elif ! getent passwd ser2netweb >/dev/null; then
    # (no systemd-sysusers: a container, a chroot, an old systemd) as sysusers.conf says
    getent group ser2netweb >/dev/null || groupadd --system ser2netweb
    useradd --system --gid ser2netweb --home-dir /var/lib/ser2netweb --no-create-home \
        --shell /usr/sbin/nologin --comment "ser2netweb serial-to-network bridge" ser2netweb
fi
if command -v systemd-tmpfiles >/dev/null 2>&1; then
    systemd-tmpfiles --create /usr/lib/tmpfiles.d/ser2netweb.conf
else
    # as tmpfiles.conf says
    mkdir -p /var/lib/ser2netweb
    chown ser2netweb:ser2netweb /var/lib/ser2netweb
    chmod 0700 /var/lib/ser2netweb
fi

# /tmp mounted noexec (hardened hosts): the executable unpacks itself on every start and
# can't load its libraries from there, so a drop-in has each service unpack into its cache
# directory instead (as ser2netweb-install.sh does). Not where a drop-in sets TMPDIR already,
# but in place of that script's own, which goes with its --uninstall.
unpack_elsewhere() {  # unpack_elsewhere SERVICE
    dir=/etc/systemd/system/$1.service.d
    if grep -qs '^Environment=.*TMPDIR=' "$dir"/*.conf \
        && ! head -n 1 "$dir/tmpdir.conf" 2>/dev/null | grep -q "written by ser2netweb-install"; then
        return 0
    fi
    mkdir -p "$dir" || return 1
    printf '%s\n' "# written by the ser2netweb package: /tmp is mounted noexec here, and the executable" \
        "# unpacks itself on every start (into its cache directory instead)" \
        "[Service]" "CacheDirectory=$1" "CacheDirectoryMode=0700" \
        "Environment=TMPDIR=/var/cache/$1" > "$dir/tmpdir.conf" || return 1
    chmod 0644 "$dir/tmpdir.conf"
    echo "ser2netweb: /tmp is mounted noexec: $1.service unpacks into /var/cache/$1 ($dir/tmpdir.conf)"
}

# a running systemd only (not in a container or chroot)
if [ -d /run/systemd/system ]; then
    if awk '$2 == "/tmp" { split($4, o, ","); for (i in o) if (o[i] == "noexec") f = 1 } END { exit !f }' /proc/self/mounts 2>/dev/null; then
        for service in ser2netweb ser2netweb-helper; do
            unpack_elsewhere "$service" || echo "ser2netweb: could not write $service.service's drop-in" >&2
        done
    fi
    systemctl daemon-reload || true
    upgrade=
    case "${1:-}" in
        configure) [ -z "${2:-}" ] || upgrade=1 ;;  # .deb: configure <the version it replaces>
        "" | *[!0-9]*) ;;
        *) [ "$1" -lt 2 ] || upgrade=1 ;;           # .rpm: how many are installed afterwards
    esac
    if [ -n "$upgrade" ]; then
        systemctl try-restart ser2netweb.service ser2netweb-helper.service || true
    fi
fi
exit 0
