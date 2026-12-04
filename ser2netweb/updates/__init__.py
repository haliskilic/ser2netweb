"""Updates: knowing when a new release of ser2netweb is out (and, later, installing it).

  version.py    release versions: parsing, order, patch / minor / major
  manifest.py   update-manifest.json: what release.yml attaches to every release (each
                installable file's name, size and SHA-256, equal to SHA256SUMS), building
                it (`python -m ser2netweb.updates.manifest build`) and reading it back
  net.py        HTTP(S) requests with the standard library: User-Agent "ser2netweb" and
                nothing else about this node, timeouts, size limits, no HTTPS -> HTTP
                redirect
  github.py     GitHub's releases API: the latest release (never a pre-release), its files,
                the artifact attestations of a file's SHA-256
  check.py      one check: the sources of updates.sources asked in turn (GitHub, a folder
                that holds a release, a web server with the same files, a cluster node),
                and what the release found is for this node
  howto.py      how this kind of installation is updated (layout.kind(), Docker)
  service.py    the checker AppState runs: when to check, what was found, the state file
                update-state.json in the data folder, notifications, the cluster summary
  mirror.py     ser2netweb --make-update-mirror DIR: a folder filled from GitHub, checked

Integrity without a key of ser2netweb's own: files come over HTTPS from GitHub, their
SHA-256 must be the one in the release's SHA256SUMS and manifest, and GitHub's artifact
attestations must say release.yml built them for that tag. A folder or URL is trusted as an
admin configured it, and compared with GitHub's manifest of the same release whenever GitHub
can be reached (updates.require_github_match).

Standard library only, and importable without the dependencies (release.yml runs
manifest.py with the runner's Python).
"""
from __future__ import annotations

# where releases are published (GitHub: owner/repository)
REPO = "haliskilic/ser2netweb"
MANIFEST = "update-manifest.json"
SUMS = "SHA256SUMS"
# the only thing a request says about the program that makes it: no version, no ids
USER_AGENT = "ser2netweb"
