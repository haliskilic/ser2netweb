# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

DISTUTILS_USE_PEP517=setuptools
PYTHON_COMPAT=( python3_{12..15} )

inherit distutils-r1 optfeature systemd

DESCRIPTION="Serial-to-network bridge with a web UI"
HOMEPAGE="https://github.com/haliskilic/ser2netweb"
SRC_URI="https://github.com/haliskilic/${PN}/archive/refs/tags/v${PV}.tar.gz -> ${P}.gh.tar.gz"

# the web UI's static files carry htmx (0BSD) and xterm.js (MIT); two modules hold code
# copied from pyserial-asyncio-fast and Starlette (BSD)
LICENSE="AGPL-3 BSD 0BSD MIT"
SLOT="0"
KEYWORDS="~amd64"
IUSE="test"
RESTRICT="!test? ( test )"

# pyserial-asyncio-fast is not in ::gentoo or GURU: ser2netweb runs on its built-in
# copy of that library's serial transport (ser2netweb/engine/serial_transport.py)
RDEPEND="
	acct-group/ser2netweb
	acct-user/ser2netweb
	dev-python/h11[${PYTHON_USEDEP}]
	dev-python/jinja2[${PYTHON_USEDEP}]
	dev-python/markupsafe[${PYTHON_USEDEP}]
	dev-python/psutil[${PYTHON_USEDEP}]
	dev-python/pyserial[${PYTHON_USEDEP}]
	dev-python/python-multipart[${PYTHON_USEDEP}]
	dev-python/starlette[${PYTHON_USEDEP}]
	dev-python/uvicorn[${PYTHON_USEDEP}]
	dev-python/websockets[${PYTHON_USEDEP}]
"
BDEPEND="
	test? (
		${RDEPEND}
	)
"

python_prepare_all() {
	# ser2netweb/distro.json (pyproject.toml takes it into the wheel): the distribution
	# ser2netweb names in --about, its service's data directory (the default without
	# --data-dir) and how an optional package is installed, for the hint about a missing one
	printf '%s\n' '{"distribution": "Gentoo", "data_dir": "/var/lib/ser2netweb", "optional": {"paho-mqtt": "emerge --ask dev-python/paho-mqtt", "ldap3": "emerge --ask dev-python/ldap3", "authlib": "emerge --ask dev-python/authlib", "cryptography": "emerge --ask dev-python/cryptography", "asyncssh": "emerge --ask dev-python/asyncssh dev-python/bcrypt"}}' \
		> ser2netweb/distro.json || die
	distutils-r1_python_prepare_all
}

python_test() {
	# The whole suite (tests/run_all.py) also compares the pinned versions of the release
	# files; these run on the installed dependencies: the configuration, sign-in and the
	# REST API (they start ser2netweb on 127.0.0.1)
	local -x SER2NETWEB_SKIP_PIN_CHECKS=1
	local t
	for t in config/test_config_validation web/test_web_auth web/test_rest_api; do
		"${EPYTHON}" "tests/${t}.py" || die "tests/${t}.py failed with ${EPYTHON}"
	done
}

python_install_all() {
	distutils-r1_python_install_all
	newinitd "${FILESDIR}/${PN}.initd" "${PN}"
	newconfd "${FILESDIR}/${PN}.confd" "${PN}"
	systemd_dounit "${FILESDIR}/${PN}.service"
	dodoc NOTICE THIRD-PARTY-NOTICES.md
	# the documentation, laid out as in docs/ so that the pages' links work: GUIDE.md and the
	# topic guides, user-guide/, use-cases/, maintainers/, and tr/ (REHBER.md and the topic
	# guides in Turkish, kilavuz/, use-cases/, maintainers/)
	dodoc docs/GUIDE.md docs/CAN.md docs/DOCKER.md docs/LINUX-SERIAL.md \
		docs/MIGRATING-FROM-SER2NET.md docs/MODBUS-MQTT.md docs/MONITORING.md docs/PACKAGES.md \
		docs/PRIVACY.md docs/REVERSE-PROXY.md docs/SSO.md docs/VIRTUAL-COM.md docs/WINDOWS.md
	dodoc -r docs/user-guide docs/use-cases docs/maintainers docs/tr
}

pkg_postinst() {
	optfeature "MQTT publishing and Sparkplug B" dev-python/paho-mqtt
	optfeature "LDAP / Active Directory sign-in" dev-python/ldap3
	optfeature "OpenID Connect sign-in" dev-python/authlib
	optfeature "self-signed TLS certificates" dev-python/cryptography
	optfeature "SFTP traffic-history archive destinations" dev-python/asyncssh
	optfeature "passphrase-protected OpenSSH keys for SFTP" dev-python/bcrypt
	elog "The web UI listens on 127.0.0.1:8080 at first (OpenRC: ${EROOT}/etc/conf.d/${PN};"
	elog "systemd: systemctl edit ${PN}.service, Environment=SER2NETWEB_BIND_IP=...)."
	elog "Set the first admin password in the browser, or as the service user:"
	elog "  sudo -u ${PN} ${PN} --data-dir /var/lib/${PN} --set-password admin"
}
