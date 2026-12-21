---
title: "License: AGPL-3.0 or commercial; tests"
description: "ser2netweb is dual-licensed, AGPL-3.0 or a commercial license: third-party licences, the Source code link of a modified version, and the test suite."
---

**🌐 [Türkçe](../tr/kilavuz/license.md) · [English](license.md)**

# License

ser2netweb's licences, and how its tests are run.

ser2netweb is **dual-licensed**:

- **Open source — [GNU AGPL-3.0](../../LICENSE):** free to use, study, modify and share. If you distribute it, or run a modified version as a network service, you must make your complete source code available under the AGPL-3.0.
- **Commercial license:** for closed-source products, devices or SaaS without the AGPL-3.0 obligations — see [COMMERCIAL_LICENSE.md](../../COMMERCIAL_LICENSE.md) or email **mail@haliskilic.com.tr**.

Bundled third-party components keep their own licenses — see [`THIRD-PARTY-NOTICES.md`](../../THIRD-PARTY-NOTICES.md);
the full texts inside an executable: `ser2netweb --licenses`. The LGPL-licensed ldap3 stays
in the executable as plain source files; `SER2NETWEB_LIB_OVERRIDE=<dir>` loads another
version of it. Reporting a vulnerability: [SECURITY.md](../../SECURITY.md).

Every page of the web UI ends with the licence and a **Source code** link (signed in: also
the version and **Licences**, a page with the licence texts this copy carries — LICENSE,
NOTICE, the commercial licence and the third-party notices, or in an executable its
`THIRD-PARTY-LICENSES.txt`). A modified version that others use over a network has to offer
them its source (AGPL-3.0 section 13): point the link at it with `SER2NETWEB_SOURCE_URL`
(`https://git.example.com/our-ser2netweb`; a value that is not an http(s) address is not used,
with a start-up warning).

Contributions are welcome! On your first pull request you'll be asked to sign a one-time [Contributor License Agreement](https://gist.github.com/haliskilic/7a7fdcd355f54d1db6943959d7b76823); you keep the copyright to your work.

Copyright © 2026 Halis KILIÇ.

## Testing

Unified test runner — the portable suite (no hardware, no socat) runs on every OS:
```bash
python3 tests/run_all.py            # portable suite (Windows + Linux)
python3 tests/run_all.py --socat    # + socat-based data-path tests (Linux)
python3 tests/run_all.py -v         # also show the output of passing tests
python3 tests/run_all.py -j 4       # 4 files at a time (-j auto: one per CPU); the files that
                                    # need the machine to themselves run alone at the end
```
The socat tests use virtual serial ports (Linux); no hardware needed, and single files run
directly (`python3 tests/web/test_rest_api.py`). The browser layout test, the half-open TCP test,
the standalone-executable test, what CI runs and the development setup:
[CONTRIBUTING.md](../../CONTRIBUTING.md).

---

**Related:** [Install & run](install.md) · [CONTRIBUTING](../../CONTRIBUTING.md)
