"""What the auto mode may install by itself (ser2netweb/updates/policy.py).

  * self_verified(): only what this node verified itself: from GitHub the manifest's
    attestation (and, staged, the file's too); from a folder, a web server or a cluster
    node GitHub's manifest compared by this node ("match"). Never: an unverified release,
    one an admin approved by hand, a peer's release that rests on the relay's vouch, a
    folder's release not compared with GitHub (require_github_match off);
  * approval_reasons(): minor / major, and relay / unverified / unchecked for what this
    node did not verify itself; none for a verified patch release.

Run: python3 tests/test_update_policy.py
"""
import _server  # noqa: F401  (the repo root on sys.path)

from ser2netweb.updates import policy

OK = {"attestation": "ok", "sums": "ok"}
STAGED = {"attestation": "ok", "file_attestation": "ok", "sums": "ok"}


def test_self_verified():
    yes = [
        ("github", "available", OK, "", False),
        ("github", "available", STAGED, "", True),
        ("folder", "available", {"github": "match"}, "", False),
        ("url", "available", {"github": "match"}, "", True),
        # a peer's release this node compared with GitHub: the vouch played no part
        ("peer", "available", {"github": "match", "relay": "vouched"}, "", False),
        ("peer", "available", {"github": "match", "relay": "none"}, "", True),
    ]
    for args in yes:
        assert policy.self_verified(*args) == (True, ""), args
    no = [
        (("github", "available", OK, "", True), "file"),            # staged: the file's too
        (("github", "available", {"attestation": "unknown"}, "", False), "attestation"),
        (("github", "unverified", {"attestation": "missing"}, "", False), "unverified"),
        (("github", "available", STAGED, "admin", True), "approved by admin"),
        (("github", "rejected", STAGED, "", True), "rejected"),
        (("github", "", STAGED, "", True), "not checked"),
        # the 2026-12-05 decision: a relay's vouch alone never installs by itself
        (("peer", "available", {"github": "unreachable", "relay": "vouched"}, "", True),
         "relays it"),
        (("peer", "available", {"github": "skipped", "relay": "none"}, "", True),
         "require_github_match"),
        (("peer", "unverified", {"github": "unreachable", "relay": "none"}, "", True),
         "unverified"),
        (("folder", "available", {"github": "skipped"}, "", True), "require_github_match"),
        (("url", "unverified", {"github": "unreachable"}, "", True), "unverified"),
        (("url", "available", {}, "", True), "not checked"),
        (("folder", "available", {"github": "match"}, "admin", True), "approved by"),
        (("ftp", "available", {"github": "match"}, "", True), "unknown source"),
        (("github", "available", None, "", False), "attestation"),
    ]
    for args, words in no:
        ok, why = policy.self_verified(*args)
        assert not ok and words in why, (args, why)
    print("self_verified: GitHub's attestations, or GitHub's manifest compared by this node; "
          "never a vouch alone, an approval, an unverified or unchecked release  OK")


def test_approval_reasons():
    cases = [
        (("3.3.0", "3.3.1", "github", "available", OK), []),
        (("3.3.0", "3.3.1", "github", "available", {"attestation": "unknown"}), []),
        (("3.3.0-rc.1", "3.3.0", "github", "available", OK), []),
        (("3.3.0", "3.4.0", "github", "available", OK), ["minor"]),
        (("3.3.0", "4.0.0", "github", "available", OK), ["major"]),
        (("3.3.0", "3.3.1", "github", "unverified", {"attestation": "missing"}),
         ["unverified"]),
        (("3.3.0", "3.4.0", "github", "unverified", {"attestation": "other"}),
         ["minor", "unverified"]),
        (("3.3.0", "3.3.1", "folder", "available", {"github": "match"}), []),
        (("3.3.0", "3.3.1", "folder", "available", {"github": "skipped"}), ["unchecked"]),
        (("3.3.0", "3.3.1", "url", "unverified", {"github": "unreachable"}), ["unverified"]),
        (("3.3.0", "3.3.1", "url", "available", {}), ["unverified"]),
        (("3.3.0", "3.3.1", "peer", "available", {"github": "match", "relay": "vouched"}), []),
        (("3.3.0", "3.3.1", "peer", "available", {"github": "unreachable",
                                                  "relay": "vouched"}), ["relay"]),
        (("3.3.0", "4.0.0", "peer", "available", {"github": "unreachable",
                                                  "relay": "vouched"}), ["major", "relay"]),
        (("3.3.0", "3.3.1", "peer", "available", {"github": "skipped", "relay": "none"}),
         ["unchecked"]),
        (("3.3.0", "3.3.1", "peer", "unverified", {"github": "unreachable", "relay": "none"}),
         ["unverified"]),
        # no update at all (older, the same, a pre-release): never without an admin
        (("3.3.1", "3.3.0", "github", "available", OK), ["unverified"]),
        (("3.3.0", "3.3.0", "github", "available", OK), ["unverified"]),
        (("3.3.0", "3.3.1-rc.1", "github", "available", OK), ["unverified"]),
    ]
    for args, want in cases:
        got = policy.approval_reasons(*args)
        assert got == want, (args, got, want)
        assert all(r in policy.REASONS for r in got), got
    print("approval_reasons: minor / major, relay / unverified / unchecked; none for a "
          "patch this node verified (or whose download still asks GitHub)  OK")


def test_constants():
    assert policy.AUTO_STATES[0] == "off" and "approval-needed" in policy.AUTO_STATES
    assert len(set(policy.AUTO_STATES)) == len(policy.AUTO_STATES)
    d = policy.Decision("waiting-window", at=10.0)
    assert (d.why, d.reasons) == ("", ()) and policy.Window(1.0, 2.0).end == 2.0
    print("the auto states, Decision and Window  OK")


def main():
    test_self_verified()
    test_approval_reasons()
    test_constants()
    print("\nPASS: what the auto mode may install by itself")


if __name__ == "__main__":
    main()
