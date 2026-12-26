"""The published image is scanned weekly and rebuilt when its base image has moved.

* the Dockerfile's base is a codename tag (python:3.12-slim-<codename>), so a rebuild only
  picks up Debian point releases and 3.12.x patches; release.yml builds FROM that tag
  resolved to a digest and records it in the image's labels;
* .github/workflows/image-refresh.yml (Mondays + by hand) scans :latest with a pinned,
  sha256-checked Grype and uploads fixed HIGH/CRITICAL findings to code scanning, in a job
  that can't push; when the recorded base digest differs from the current one it rebuilds
  the latest release from its tag for the platforms :latest has (2.9.0 added linux/arm/v7,
  which an older tag can't build), pushes it by digest, smoke-tests that digest on each of
  them (arm/v7 under QEMU), and only then attests it and moves X.Y and latest (never X.Y.Z)
  to it, as ghcr.io/<owner>/ser2netweb only (ghcr.io/<owner>/ser2net, the name up to
  2.9.x, no longer exists), and then copies it
  with those tags to Docker Hub (tests/packaging/test_release_pipeline.py: docker-hub.yml);
* a release published while a refresh runs keeps X.Y and latest on both registries, and a
  :latest that isn't the latest release is rebuilt by the next check (the workflows' own
  scripts, run against a stand-in registry).

Run: python3 tests/packaging/test_image_refresh.py   (stdlib only)
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._workflows import ROOT, jobs, needs, permissions, read, steps, transitive_needs


def test_dockerfile_base():
    with open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8") as fh:
        docker = fh.read()
    m = re.search(r"(?m)^ARG BASE_IMAGE=python:3\.12-slim-([a-z]+)$", docker)
    assert m, "the base must be a codename tag (python:3.12-slim-<codename>)"
    froms = re.findall(r"(?m)^FROM (.*)$", docker)
    assert froms == ["${BASE_IMAGE}"], froms
    print(f"Dockerfile: FROM python:3.12-slim-{m.group(1)} (overridable by digest)  OK")


def test_dockerfile_arm_v7():
    """linux/arm/v7 builds the two packages PyPI has no wheel of from their hash-locked
    sources (with setuptools from requirements/build.txt); every other platform installs
    the locked wheels only, as before."""
    with open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8") as fh:
        docker = fh.read()
    run = docker.split("COPY requirements/lock.txt requirements/build.txt ./requirements/\nRUN ", 1)[1]
    run = run.split("\n\n", 1)[0]
    arm, other = run.split('if [ "$TARGETARCH" = arm ]; then', 1)[1].split("else", 1)
    assert "--require-hashes --only-binary=:all: \\\n            --no-binary=cffi,psutil " \
           "--no-build-isolation -r requirements/lock.txt" in arm, arm
    assert "-r /tmp/setuptools.txt" in arm and "pip uninstall -y setuptools" in arm, arm
    assert "apt-get purge -y --auto-remove gcc" in arm, "the compiler leaves the layer"
    assert "pip install --no-cache-dir --require-hashes --only-binary=:all: -r " \
           "requirements/lock.txt; \\\n    fi" in other, other
    assert "ARG TARGETARCH\n" in docker
    # what its sed takes from requirements/build.txt: the setuptools pin with its hashes
    with open(os.path.join(ROOT, "requirements/build.txt"), encoding="utf-8") as fh:
        build = fh.read()
    assert "sed -n '/^setuptools==/,/[^\\\\]$/p' requirements/build.txt" in arm, arm
    block = re.search(r"(?m)^setuptools==\S+ \\\n(?:.*\\\n)*.*[^\\]$", build)
    assert block and block.group(0).count("--hash=sha256:") >= 1, "no hashed setuptools pin"
    with open(os.path.join(ROOT, ".dockerignore"), encoding="utf-8") as fh:
        assert "\n!requirements/build.txt\n" in fh.read()
    with open(os.path.join(ROOT, "requirements/lock.txt"), encoding="utf-8") as fh:
        lock = fh.read()
    for name in ("cffi", "psutil"):
        assert re.search(rf"(?m)^{name}==", lock), name
    print("Dockerfile: arm/v7 builds cffi and psutil from the locked sources, the rest "
          "installs the locked wheels  OK")


def test_release_records_the_base():
    build = jobs(read("release.yml"))["image-build"]
    base = next(s for s in steps(build) if s.startswith("      - id: base"))
    assert "sed -n 's/^ARG BASE_IMAGE=//p' Dockerfile" in base, base
    assert "imagetools inspect \"$base\" --format '{{json .Manifest}}'" in base, base
    assert "build-args: BASE_IMAGE=${{ steps.base.outputs.image }}@${{ steps.base.outputs.digest }}" in build
    assert "org.opencontainers.image.base.digest=${{ steps.base.outputs.digest }}" in build
    assert "org.opencontainers.image.base.name=${{ steps.base.outputs.name }}" in build
    print("release.yml builds FROM the base digest and records it in the image labels  OK")


def test_refresh_workflow():
    text = read("image-refresh.yml")
    on = text.split("\npermissions:", 1)[0]
    assert "\n  schedule:\n" in on and "\n  workflow_dispatch:\n" in on
    assert "push:" not in on and "pull_request" not in on, on
    block = text.split("\nconcurrency:\n", 1)[1].split("\n\n", 1)[0]
    assert "cancel-in-progress: false" in block, block
    wf = jobs(text)

    scan = wf["scan"]
    assert permissions(scan) == {"contents": "read", "packages": "read",
                                 "security-events": "write"}, permissions(scan)
    assert re.search(r'(?m)^      GRYPE_VERSION: "\d+\.\d+\.\d+"$', scan), "Grype pinned"
    assert re.search(r"(?m)^      GRYPE_SHA256: [0-9a-f]{64}$", scan), "Grype's sha256 pinned"
    assert 'echo "${GRYPE_SHA256}  grype.tar.gz" | sha256sum -c -' in scan
    assert "--only-fixed" in scan and "select(.level == \"error\")" in scan, "fixed HIGH/CRITICAL"
    assert "github/codeql-action/upload-sarif@" in scan
    assert needs(scan) == ["check"] and "IMAGE: ${{ needs.check.outputs.image }}" in scan, \
        "the latest release's image, under its own name"

    check = wf["check"]
    assert "write" not in permissions(check).values(), permissions(check)
    assert 'org.opencontainers.image.base.digest' in check
    assert ('if [ "$built" != "$now" ] || [ "$is" != "$version" ] || [ "$FORCE" = true ]; '
            'then rebuild=true; fi') in check
    assert 'echo "image-tags=${version%.*} latest"' in check, "X.Y and latest, never X.Y.Z"
    assert "platforms: ${{ steps.base.outputs.platforms }}" in check
    assert 'docker buildx imagetools inspect "$image:latest" --format \'{{json .Manifest}}\'' \
        in check and 'select(.os != "unknown")' in check, "the published platforms"

    build = wf["build"]
    assert "if: needs.check.outputs.rebuild == 'true'" in build
    assert permissions(build) == {"contents": "read", "packages": "write"}, permissions(build)
    assert "ref: ${{ needs.check.outputs.tag }}" in build, "rebuilt from the release tag"
    assert "push-by-digest=true" in build and "\n          tags: ${{" not in build
    assert "type=image,name=${{ needs.check.outputs.image }},push-by-digest=true" in build
    assert 'docker buildx imagetools create --dry-run "$IMAGE@$DIGEST"' in build
    assert "old-image" not in text and "names=" not in text, "one name, ser2netweb"
    assert "build-args: BASE_IMAGE=${{ needs.check.outputs.base }}@${{ needs.check.outputs.base-digest }}" in build
    assert "platforms: ${{ needs.check.outputs.platforms }}" in build, "what :latest has"

    test = wf["test"]
    assert "write" not in permissions(test).values()
    assert "{ arch: amd64, runner: ubuntu-latest, platform: linux/amd64 }" in test
    assert "{ arch: arm64, runner: ubuntu-24.04-arm, platform: linux/arm64 }" in test
    assert "{ arch: arm/v7, runner: ubuntu-latest, platform: linux/arm/v7, qemu: true }" in test
    assert '        run: tests/docker_smoke.sh "$REF"\n' in test
    assert "ref: ${{ needs.check.outputs.tag }}" in test
    # a leg runs exactly when the rebuild has its platform
    assert ("BUILT: ${{ contains(format(',{0},', needs.check.outputs.platforms), "
            "format(',{0},', matrix.platform)) }}") in test
    for step in steps(test):
        assert "if: env.BUILT == 'true'" in step, step

    tag = wf["tag"]
    assert {"build", "test"} <= transitive_needs(wf, "tag"), needs(tag)
    assert tag.count("actions/attest-build-provenance@") == 1, "the one name attested"
    assert "subject-name: ${{ needs.check.outputs.image }}" in tag
    assert 'docker buildx imagetools create "${refs[@]}" "$IMAGE@$DIGEST"' in tag
    assert '[ "$got" = "$DIGEST" ]' in tag, "the tags must point at the tested digest"
    for job, block in wf.items():
        if job != "build" and "packages" in permissions(block):
            assert job == "tag" or permissions(block)["packages"] == "read", job
    print("image-refresh.yml: scan (report only), rebuild from the tag when the base moved, "
          "test on each published platform, then move X.Y / latest  OK")


# docker buildx imagetools and gh, as the scripts below call them: the state is a JSON file
_DOCKER = r"""
import json, os, sys
with open(os.environ["STATE"], encoding="utf-8") as fh:
    d = json.load(fh)
a = sys.argv[1:]
if a[:2] != ["buildx", "imagetools"]:
    sys.exit("unexpected: docker " + " ".join(a))
a = a[2:]
if a[0] == "inspect":
    ref, fmt = a[1], a[a.index("--format") + 1] if "--format" in a else ""
    if ref.startswith("python:"):
        print(json.dumps({"digest": d["base"]}))
        sys.exit()
    if ref not in d["tags"]:
        sys.exit("no such tag: " + ref)
    digest = d["tags"][ref]
    version, base = d["images"][digest]
    if fmt == "{{json .Image}}":
        print(json.dumps({"linux/amd64": {"config": {"Labels": {
            "org.opencontainers.image.base.digest": base,
            "org.opencontainers.image.version": version}}}}))
    elif fmt == "{{json .Manifest}}":
        print(json.dumps({"digest": digest, "manifests": [
            {"platform": {"os": "linux", "architecture": "amd64"}}]}))
    else:
        print("Name:   " + ref + "\nDigest: " + digest)
elif a[0] == "create":
    for i, x in enumerate(a):
        if x == "--tag":
            d["tags"][a[i + 1]] = a[-1].split("@", 1)[1]
    with open(os.environ["STATE"], "w", encoding="utf-8") as fh:
        json.dump(d, fh)
"""
_GH = r"""
import json, os, sys
with open(os.environ["STATE"], encoding="utf-8") as fh:
    d = json.load(fh)
if sys.argv[1:3] == ["release", "view"]:
    print(d["release"])
elif sys.argv[1] == "api":
    print("ARG BASE_IMAGE=python:3.12-slim-trixie\nFROM ${BASE_IMAGE}")
else:
    sys.exit("unexpected: gh " + " ".join(sys.argv[1:]))
"""


def test_release_during_a_refresh():
    """The scripts of image-refresh.yml, release.yml and docker-hub.yml in the order they run
    when a release is published between a refresh's check and its tags."""
    bash = shutil.which("bash")
    if not bash or not shutil.which("jq") or os.name == "nt":
        print("SKIP (part): the workflows' scripts need bash and jq")
        return
    refresh, release = jobs(read("image-refresh.yml")), jobs(read("release.yml"))
    hub = jobs(read("docker-hub.yml"))["mirror"]
    ghcr, docker_hub = "ghcr.io/o/ser2netweb", "docker.io/o/ser2netweb"
    old, rebuilt, new = ("sha256:" + c * 64 for c in "123")

    with tempfile.TemporaryDirectory() as tmp:
        for name, body in (("docker", _DOCKER), ("gh", _GH)):
            path = os.path.join(tmp, name)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(f"#!{sys.executable}\n{body}")
            os.chmod(path, 0o755)
        state, output = os.path.join(tmp, "state.json"), os.path.join(tmp, "output")

        def load():
            with open(state, encoding="utf-8") as fh:
                return json.load(fh)

        def save(d):
            with open(state, "w", encoding="utf-8") as fh:
                json.dump(d, fh)

        def run(block, marker, **env):
            """A step's script as GitHub runs it -> its outputs."""
            step = next(s for s in steps(block) if marker in s)
            script = textwrap.dedent(step.split("        run: |\n", 1)[1])
            with open(output, "w", encoding="utf-8"):
                pass
            p = subprocess.run(
                [bash, "--noprofile", "--norc", "-e", "-c", script], capture_output=True,
                text=True, timeout=60,
                env=dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"], STATE=state,
                         GITHUB_OUTPUT=output, GITHUB_STEP_SUMMARY=os.path.join(tmp, "summary"),
                         GITHUB_REPOSITORY="o/ser2netweb", GITHUB_REPOSITORY_OWNER="o",
                         GH_TOKEN="x", **env))
            assert p.returncode == 0, (marker, p.returncode, p.stdout, p.stderr)
            with open(output, encoding="utf-8") as fh:
                return dict(line.split("=", 1) for line in fh.read().splitlines())

        def check():
            return run(refresh["check"], "id: base", FORCE="false")

        def tag_refresh(tag, tags):
            """Job tag -> whether it moved the tags (a step with an `if:` runs by it)."""
            job = refresh["tag"]
            current = "true"
            if "id: latest" in job:
                current = run(job, "id: latest", TAG=tag)["current"]
            if current == "true":
                run(job, "- name: Tag it", IMAGE=ghcr, DIGEST=rebuilt, TAGS=tags)
            return current == "true"

        def copy(digest, tags):
            what = run(hub, "id: what", DIGEST=digest, TAGS=tags, RELEASE="", HUB_NAMESPACE="")
            run(hub, "- name: Copy it", SOURCE=what["source"], TARGET=what["target"],
                DIGEST=what["digest"], TAGS=what["tags"])

        def shown(tag):
            tags = load()["tags"]
            return tags[f"{ghcr}:{tag}"], tags[f"{docker_hub}:{tag}"]

        start = {"base": "sha256:b", "release": "v3.12.0",
                 "images": {old: ["3.12.0", "sha256:a"], rebuilt: ["3.12.0", "sha256:b"],
                            new: ["3.13.0", "sha256:b"]},
                 "tags": {f"{r}:{t}": old for r in (ghcr, docker_hub)
                          for t in ("3.12.0", "3.12", "latest")}}
        released = dict(IMAGE=ghcr, DIGEST=new, TAGS="3.13.0 3.13 latest")

        # nothing else going on: X.Y and latest move, X.Y.Z stays
        save(start)
        out = check()
        assert (out["rebuild"], out["tag"], out["image-tags"]) == ("true", "v3.12.0",
                                                                   "3.12 latest"), out
        assert tag_refresh(out["tag"], out["image-tags"])
        copy(rebuilt, out["image-tags"])
        assert [shown(t) for t in ("3.12.0", "3.12", "latest")] == \
            [(old, old), (rebuilt, rebuilt), (rebuilt, rebuilt)], load()["tags"]
        assert check()["rebuild"] == "false", "nothing left to do"

        # a release between the check and the tags
        save(start)
        out = check()
        save(dict(load(), release="v3.13.0"))
        run(release["image"], "- name: Tag it", **released)
        copy(new, released["TAGS"])
        moved = tag_refresh(out["tag"], out["image-tags"])
        assert shown("latest") == (new, new), "latest went back to the release before"
        assert not moved, "nothing to copy to Docker Hub"

        # a release between the refresh's tags and its copy to Docker Hub
        save(start)
        assert tag_refresh(out["tag"], out["image-tags"])
        save(dict(load(), release="v3.13.0"))
        run(release["image"], "- name: Tag it", **released)
        copy(new, released["TAGS"])
        copy(rebuilt, out["image-tags"])
        assert shown("latest") == (new, new), "Docker Hub's latest went back"
        assert shown("3.12") == (rebuilt, rebuilt), "3.12 is still the refresh's"

        # a :latest that is not the latest release, on the current base: rebuilt
        save(dict(start, release="v3.13.0",
                  tags=dict(start["tags"], **{f"{ghcr}:latest": rebuilt})))
        out = check()
        assert (out["rebuild"], out["tag"]) == ("true", "v3.13.0"), out

    # every step after the question, and the copy, wait for its answer; both jobs that move
    # GHCR's tags share one group
    tag = refresh["tag"]
    assert "current: ${{ steps.latest.outputs.current }}" in tag
    for step in steps(tag)[1:]:
        assert "\n        if: steps.latest.outputs.current == 'true'\n" in step, step
    for job in (tag, release["image"]):
        assert ("\n    concurrency:\n      group: ghcr-image-tags\n"
                "      cancel-in-progress: false\n") in job, job
    print("a release published during a refresh keeps X.Y and latest on GHCR and Docker Hub; "
          "a :latest of another version is rebuilt  OK")


if __name__ == "__main__":
    test_dockerfile_base()
    test_dockerfile_arm_v7()
    test_release_records_the_base()
    test_refresh_workflow()
    test_release_during_a_refresh()
    print("\nPASS: image refresh")
