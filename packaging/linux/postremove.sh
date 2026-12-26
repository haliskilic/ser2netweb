#!/bin/sh
# The ser2netweb package once it is removed (.deb postrm, .rpm %postun): systemd forgets
# the units, and the drop-ins the postinstall wrote where /tmp is noexec go. The data directory /var/lib/ser2netweb and the account ser2netweb stay (also
# on a purge): delete them by hand if you want them gone.
set -e

case "${1:-}" in
    remove | purge | 0) ;;
    *) exit 0 ;;
esac
for service in ser2netweb ser2netweb-helper; do
    dir=/etc/systemd/system/$service.service.d
    if head -n 1 "$dir/tmpdir.conf" 2>/dev/null | grep -q '^# written by the ser2netweb package'; then
        rm -f "$dir/tmpdir.conf"
        rmdir "$dir" 2>/dev/null || true
        rm -rf "/var/cache/$service"  # (what the executable unpacked there)
    fi
done
if [ -d /run/systemd/system ]; then
    systemctl daemon-reload || true
fi
exit 0
