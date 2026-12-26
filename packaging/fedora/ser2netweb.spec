# ser2netweb for Fedora and EPEL, kept in packaging/fedora/ of
# https://github.com/haliskilic/ser2netweb (CI builds it in Fedora and AlmaLinux containers:
# .github/workflows/distro-packages.yml; tools/release/bump_recipes.py moves it to a release).

# the browser libraries in ser2netweb/web/static/ (vendor/npm/package.json); their npm
# releases are the sources below, for the SRPM (the static files are those releases' own)
%global htmx_version 2.0.11
%global xterm_version 6.0.0
%global xterm_fit_version 0.11.0

Name:           ser2netweb
Version:        3.14.0
Release:        1%{?dist}
Summary:        Serial-to-network bridge with a web UI

# ser2netweb: AGPL-3.0-only; copied code of pyserial-asyncio-fast and Starlette:
# BSD-3-Clause; xterm.js and its fit addon: MIT; htmx: 0BSD
License:        AGPL-3.0-only AND BSD-3-Clause AND MIT AND 0BSD
URL:            https://github.com/haliskilic/ser2netweb
Source0:        %{url}/archive/v%{version}/%{name}-%{version}.tar.gz
Source1:        ser2netweb.service
Source2:        ser2netweb.sysusers
Source3:        ser2netweb.tmpfiles
Source4:        https://registry.npmjs.org/htmx.org/-/htmx.org-%{htmx_version}.tgz
Source5:        https://registry.npmjs.org/@xterm/xterm/-/xterm-%{xterm_version}.tgz
Source6:        https://registry.npmjs.org/@xterm/addon-fit/-/addon-fit-%{xterm_fit_version}.tgz

BuildArch:      noarch
# RHEL 10 (EPEL 10) has setuptools 69, which doesn't know PEP 639's licence fields (%%prep)
%if 0%{?rhel} && 0%{?rhel} <= 10
%bcond_without old_setuptools
%else
%bcond_with old_setuptools
%endif
BuildRequires:  python3-devel
BuildRequires:  systemd-rpm-macros
%{?sysusers_requires_compat}

# the optional features (each says in the UI what is missing without its package)
Recommends:     python3dist(paho-mqtt) >= 1.6.1
Recommends:     python3dist(ldap3) >= 2.9.1
Recommends:     python3dist(authlib) >= 1.4.0
Recommends:     python3dist(cryptography) >= 43.0.0
Recommends:     python3dist(asyncssh) >= 2.20.0
Recommends:     python3dist(bcrypt) >= 4.2.0
Recommends:     python3dist(smbprotocol) >= 1.9.0

Provides:       bundled(js-htmx) = %{htmx_version}
Provides:       bundled(js-xterm) = %{xterm_version}
Provides:       bundled(js-xterm-addon-fit) = %{xterm_fit_version}
# ser2netweb/engine/serial_transport.py, used as pyserial-asyncio-fast isn't packaged
Provides:       bundled(python3dist(pyserial-asyncio-fast)) = 0.16

%description
ser2netweb shares local serial ports over the network as raw TCP, telnet,
RFC 2217 or UDP, is a Modbus RTU/TCP gateway and publishes serial data and
Modbus points to MQTT and Sparkplug B. Everything is set up in a web UI with
accounts, roles, two-factor sign-in, an audit log, a REST API and a cluster
view of several machines; a web console shows a port's traffic live.

The package installs a hardened service unit, which runs it as the system
account ser2netweb with its data in /var/lib/ser2netweb; it is not enabled by
default. ser2netweb is an independent project, not related to the ser2net
daemon (package ser2net), whose configuration files it can import.

%prep
%autosetup -p1
# not packaged in Fedora: ser2netweb runs on its built-in copy of that library's
# serial transport (ser2netweb/engine/serial_transport.py)
sed -i '/"pyserial-asyncio-fast>=/d' pyproject.toml
%if %{with old_setuptools}
# RHEL 10's python3-setuptools is 69, older than PEP 639's licence fields in
# pyproject.toml (setuptools 77): the build takes them out (the licence is the License
# tag above) and %%install puts the licence texts where setuptools 77 would
sed -i -e 's|"setuptools>=77"|"setuptools"|' \
    -e 's|^license = "\(.*\)"$|license = {text = "\1"}|' \
    -e '/^license-files = /,/]$/d' pyproject.toml
%endif
# ser2netweb/distro.json (pyproject.toml takes it into the wheel): the distribution
# ser2netweb names in --about, its service's data directory (the default without
# --data-dir) and how an optional package is installed, for the hint about a missing one
cat >ser2netweb/distro.json <<'EOF'
{"distribution": "%{?fedora:Fedora}%{?rhel:EPEL}", "data_dir": "%{_sharedstatedir}/ser2netweb", "optional": {"paho-mqtt": "sudo dnf install python3-paho-mqtt", "ldap3": "sudo dnf install python3-ldap3", "authlib": "sudo dnf install python3-authlib", "cryptography": "sudo dnf install python3-cryptography", "asyncssh": "sudo dnf install python3-asyncssh python3-bcrypt", "smbprotocol": "sudo dnf install python3-smbprotocol"}}
EOF

%generate_buildrequires
%pyproject_buildrequires

%build
%pyproject_wheel

%install
%pyproject_install
%if %{with old_setuptools}
# the .dist-info's licenses/ folder, where the web UI's /licenses page reads them
licenses=%{buildroot}%{python3_sitelib}/ser2netweb-%{version}.dist-info/licenses
install -Dpm 0644 -t $licenses LICENSE NOTICE COMMERCIAL_LICENSE.md THIRD-PARTY-NOTICES.md
install -Dpm 0644 -t $licenses/packaging/assets/licenses/npm packaging/assets/licenses/npm/*.txt
%endif
%pyproject_save_files -l ser2netweb
install -Dpm 0644 %{SOURCE1} %{buildroot}%{_unitdir}/ser2netweb.service
install -Dpm 0644 %{SOURCE2} %{buildroot}%{_sysusersdir}/ser2netweb.conf
install -Dpm 0644 %{SOURCE3} %{buildroot}%{_tmpfilesdir}/ser2netweb.conf
install -dm 0700 %{buildroot}%{_sharedstatedir}/ser2netweb

%check
%pyproject_check_import
# the tests that start no server and open no network socket (each a script)
for t in \
    cluster/test_cluster_peer_save.py \
    cluster/test_mixed_version_edit.py \
    config/test_config_types.py \
    config/test_config_validation.py \
    config/test_env_bind.py \
    config/test_kept_names.py \
    config/test_ser2net_import.py \
    modbus/test_modbus_frame.py \
    modbus/test_modbus_write.py \
    mqtt/test_serial_mqtt.py \
    mqtt/test_sparkplug.py \
    mqtt/test_sparkplug_node.py \
    ops/test_clock_check.py \
    ops/test_console_log.py \
    ops/test_explain.py \
    ops/test_log_maintenance.py \
    ops/test_log_read.py \
    ops/test_log_rotation.py \
    ops/test_retention.py \
    ops/test_time_stamps.py \
    packaging/test_dependency_internals.py \
    serial/test_access_policy.py \
    serial/test_protocol_commands.py \
    serial/test_rfc2217_readonly.py \
    serial/test_rfc2217_settings.py \
    serial/test_serial_compat.py \
    serial/test_traffic_counters.py \
    web/test_live_table.py \
    web/test_login_throttle.py \
    web/test_mapping_form_roundtrip.py \
    web/test_password_hashing.py \
    web/test_public_url.py \
    web/test_secure_cookies.py \
    web/test_starlette_compat.py \
    web/test_text_fold.py \
    web/test_trusted_proxies.py \
    web/test_ui_contrast.py \
    web/test_ui_markup.py \
    ; do
    PYTHONDONTWRITEBYTECODE=1 %{python3} tests/$t
done

%pre
%{?sysusers_create_compat:%sysusers_create_compat %{SOURCE2}}

%post
%systemd_post ser2netweb.service

%preun
%systemd_preun ser2netweb.service

%postun
%systemd_postun_with_restart ser2netweb.service

%files -f %{pyproject_files}
%if %{with old_setuptools}
%license %{python3_sitelib}/ser2netweb-%{version}.dist-info/licenses/
%endif
%doc README.md README.tr.md CHANGELOG.md SECURITY.md
%doc docs/GUIDE.md docs/user-guide docs/use-cases docs/maintainers docs/tr
%doc docs/CAN.md docs/DOCKER.md docs/LINUX-SERIAL.md docs/MIGRATING-FROM-SER2NET.md
%doc docs/MODBUS-MQTT.md docs/MONITORING.md docs/PACKAGES.md docs/PRIVACY.md
%doc docs/REVERSE-PROXY.md docs/SSO.md docs/VIRTUAL-COM.md docs/WINDOWS.md
%{_bindir}/ser2netweb
%{_unitdir}/ser2netweb.service
%{_sysusersdir}/ser2netweb.conf
%{_tmpfilesdir}/ser2netweb.conf
%attr(0700,ser2netweb,ser2netweb) %dir %{_sharedstatedir}/ser2netweb

%changelog
* Sat Dec 26 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.14.0-1
- Update to 3.14.0

* Sat Dec 26 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.13.0-1
- Update to 3.13.0

* Wed Dec 23 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.12.0-1
- Update to 3.12.0

* Tue Dec 22 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.11.0-1
- Update to 3.11.0

* Tue Dec 22 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.10.0-1
- Update to 3.10.0

* Mon Dec 21 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.9.0-1
- Update to 3.9.0

* Sun Dec 20 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.8.0-1
- Update to 3.8.0

* Sat Dec 19 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.7.2-1
- Update to 3.7.2

* Wed Dec 16 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.7.1-1
- Update to 3.7.1

* Wed Dec 16 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.7.0-1
- Update to 3.7.0

* Tue Dec 15 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.6.1-1
- Update to 3.6.1

* Fri Dec 11 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.5.0-1
- Update to 3.5.0

* Fri Dec 11 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.4.1-1
- Update to 3.4.1

* Fri Dec 11 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.4.0-1
- Update to 3.4.0

* Sun Dec 06 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.3.1-1
- Update to 3.3.1

* Sat Dec 05 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.3.0-1
- Update to 3.3.0

* Fri Dec 04 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.2.0-1
- Update to 3.2.0

* Sat Nov 14 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.1.1-1
- Update to 3.1.1

* Sat Nov 14 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.1.0-1
- Update to 3.1.0

* Fri Nov 13 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.0.1-1
- Update to 3.0.1

* Fri Nov 13 2026 Halis KILIÇ <mail@haliskilic.com.tr> - 3.0.0-1
- Initial package
