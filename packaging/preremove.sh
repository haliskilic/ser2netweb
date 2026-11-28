#!/bin/sh
# The ser2netweb package before its files go (.deb prerm, .rpm %preun): a removal stops
# and disables the services, ser2netweb and its helper (an upgrade leaves them to the new
# package's postinstall).
set -e

case "${1:-}" in
    remove | 0) ;;  # .deb: remove; .rpm: no copy is left afterwards
    *) exit 0 ;;
esac
command -v systemctl >/dev/null 2>&1 || exit 0
if [ -d /run/systemd/system ]; then
    systemctl --no-reload disable --now ser2netweb.service ser2netweb-helper.service || true
else
    systemctl --no-reload disable ser2netweb.service ser2netweb-helper.service >/dev/null 2>&1 || true
fi
exit 0
