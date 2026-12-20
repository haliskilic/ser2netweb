"""CI's merge gate covers every job, and the required check names stay.

The ci-ok job in .github/workflows/ci.yml is the one check branch protection needs: it
passes only when every job it needs passed. A job added to ci.yml but not to ci-ok's
needs would not gate a merge, so this test fails until it is listed there (min-deps, the
oldest dependencies pyproject.toml allows, is left out on purpose; it must be
continue-on-error). latest-deps.yml, the newest release of
every dependency once a week, gates nothing either: a workflow of its own, scheduled or
started by hand only, which no other workflow runs. Nor does scheduled.yml: each of its
jobs runs on one of the workflow's cron lines (named in its if) and by hand; its weekly flake
hunt (the whole suite three times in a row, tests/flake_hunt.py) is set up exactly as
ci.yml's test job (the same env and the same steps up to the suite, word for word, and
the same run_all arguments), so what it finds is what a pull request would meet.
Until branch protection requires ci-ok instead, it also asks for the 14 check names it
requires today: a renamed or removed one would block every pull request. And every push
to main gets a run of its own (no shared concurrency group that drops waiting runs).
A draft pull request runs the reduced suite (ruff, mypy, the workflow lint, the test job
with Python 3.13 on Linux and Windows): every other job has the draft condition in its if,
the gate lets exactly those be skipped and only for a draft, where it is not named ci-ok
(a draft run never reports the required check), and ready_for_review starts the full run.

Run: python3 tests/packaging/test_ci_gate.py   (stdlib only)
"""
import json
import re

import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._workflows import DRAFT, matrix_values
from tests._workflows import env as _env
from tests._workflows import jobs as _jobs
from tests._workflows import key as _key
from tests._workflows import names as _names
from tests._workflows import read as _read
from tests._workflows import steps as _steps
from tests._workflows import uses as _uses

# may fail (the floors of pyproject.toml): not a merge condition
NOT_GATING = {"min-deps"}
# what a draft pull request runs (ci-ok aside)
REDUCED = {"lint", "typecheck", "workflows", "test"}


def test_ci_ok_needs_every_job():
    jobs = _jobs(_read("ci.yml"))
    assert "ci-ok" in jobs, "ci.yml has no ci-ok job"
    gate = jobs["ci-ok"]
    m = re.search(r"(?m)^    needs: \[([^\]]*)\]", gate)
    assert m, "ci-ok must list its needs as [a, b, ...]"
    needs = {n.strip() for n in m.group(1).split(",") if n.strip()}
    want = set(jobs) - {"ci-ok"} - NOT_GATING
    assert needs == want, (f"ci-ok's needs must be every job of ci.yml: missing "
                           f"{sorted(want - needs)}, unknown {sorted(needs - want)}")
    assert re.search(r"(?m)^    if: always\(\)$", gate), "ci-ok must run when a job failed"
    assert "all(.[]; .result == \"success\")" in gate, "ci-ok must fail on any other result"
    for job in NOT_GATING:
        assert re.search(r"(?m)^    continue-on-error: true$", jobs[job]), job
    print(f"ci-ok needs every CI job ({len(needs)}), fails on any other result  OK")


def test_required_check_names_kept():
    ci = _read("ci.yml")
    jobs = _jobs(ci)
    for job, name in (("lint", "ruff"), ("typecheck", "mypy"),
                      ("vendor", "offline wheels match requirements.txt"),
                      ("ui", "ui layout (Chromium)")):
        assert f"\n    name: {name}\n" in "\n" + jobs[job], (job, name)
    test = jobs["test"]
    assert "\n    name: test ${{ matrix.os }} py${{ matrix.python-version }}\n" in "\n" + test
    assert matrix_values(test, "os")[1] == ["ubuntu-latest", "windows-latest"]
    versions = matrix_values(test, "python-version")[1]   # (a ready pull request's)
    for v in ("3.10", "3.11", "3.12", "3.13"):
        assert v in versions, v
    # "standalone / build linux (glibc 2.28 baseline)" and "standalone / build windows"
    assert "uses: ./.github/workflows/standalone.yml" in jobs["standalone"]
    standalone = _read("standalone.yml")
    assert "'build linux (glibc 2.28 baseline)'" in standalone
    assert "\n    name: build windows\n" in standalone
    print("the 14 check names main requires today still exist  OK")


def test_every_main_push_gets_a_run():
    # GitHub keeps one waiting run per concurrency group and cancels the one before it, so
    # a group shared by all main pushes (ci-refs/heads/main) skipped commits of a quick
    # series of merges. Only a pull request's runs share a group (and cancel each other).
    ci = _read("ci.yml")
    block = ci.split("\nconcurrency:\n", 1)[1].split("\n\n", 1)[0]
    group = re.search(r"(?m)^  group: (.*)$", block).group(1)
    assert group == "ci-${{ github.event.pull_request.number || github.run_id }}", group
    assert re.search(r"(?m)^  cancel-in-progress: \$\{\{ github.event_name == "
                     r"'pull_request' \}\}$", block), block
    print("pull requests share a concurrency group; every other run has its own  OK")


def test_draft_runs_the_reduced_suite():
    ci = _read("ci.yml")
    on = ci.split("\non:\n", 1)[1].split("\n\n", 1)[0]
    types = re.search(r"(?m)^  pull_request:\n    types: \[([^\]]*)\]$", on)
    assert types, on
    assert [t.strip() for t in types.group(1).split(",")] == \
        ["opened", "synchronize", "reopened", "ready_for_review"], types.group(1)
    jobs = _jobs(ci)
    skip = f"${{{{ !{DRAFT}"
    for job, block in jobs.items():
        cond = _key(block, "if") or ""
        if job in REDUCED or job == "ci-ok":
            assert DRAFT not in cond, f"{job} is part of a draft's reduced suite: {cond}"
        else:
            assert cond.startswith(skip) and cond.endswith(" }}"), \
                f"{job} must be skipped for a draft pull request: if: {cond}"
            rest = cond[len(skip):-len(" }}")]
            assert rest == "" or rest.startswith(" && "), cond   # (only and-ed with more)
    # the test job: Python 3.13 on Linux and Windows for a draft, and no include then
    test = jobs["test"]
    os_draft, os_full = matrix_values(test, "os")
    assert os_draft == os_full == ["ubuntu-latest", "windows-latest"]
    py_draft, py_full = matrix_values(test, "python-version")
    assert py_draft == ["3.13"] and "3.13" in py_full and len(py_full) > 1, (py_draft, py_full)
    inc_draft, inc_full = matrix_values(test, "include")
    assert inc_draft == [] and inc_full and all(i["python-version"] in py_full for i in inc_full)
    # ci-ok: a draft needs the reduced suite passed and lets the rest (only) be skipped; any
    # other run needs every job passed
    gate = jobs["ci-ok"]
    assert _key(gate, "name") == \
        f"\"${{{{ {DRAFT} && 'ci-ok (draft: reduced suite)' || 'ci-ok' }}}}\"", \
        "a draft run must not report the required check ci-ok"
    assert f"DRAFT: ${{{{ {DRAFT} && 'true' || 'false' }}}}" in gate
    m = re.search(r"--argjson reduced '(\[[^']*\])'", gate)
    assert m and set(json.loads(m.group(1))) == REDUCED, gate
    draft_check, _, full_check = gate.partition("\n          else\n")
    assert 'if [ "$DRAFT" = true ]; then' in draft_check
    assert '.value.result == "skipped" and (.key | IN($reduced[]) | not)' in draft_check
    assert "all(.[]; .result == \"success\")" in full_check and "skipped" not in full_check
    print("a draft pull request: ruff, mypy, workflow lint and Python 3.13 on Linux / Windows; "
          "every other job skipped, which its gate (not named ci-ok) allows for a draft only; "
          "ready_for_review runs all  OK")


def test_latest_deps_never_gates():
    text = _read("latest-deps.yml")
    on = text.split("\non:\n", 1)[1].split("\n\n", 1)[0]
    triggers = re.findall(r"(?m)^  ([a-z_]+):", on)
    assert triggers == ["schedule", "workflow_dispatch"], triggers  # no push / pull_request
    jobs = _jobs(text)
    assert list(jobs) == ["latest-deps"], list(jobs)
    job = jobs["latest-deps"]
    assert re.search(r"(?m)^    continue-on-error: true$", job), "latest-deps may fail"
    assert "latest-deps" not in _jobs(_read("ci.yml")), "a job of its own workflow only"
    for name in _names():
        assert "workflows/latest-deps.yml" not in _read(name), f"{name} runs latest-deps.yml"
    # the newest releases, by name (no requirements file, no version), then the whole suite
    assert "pip install --upgrade --upgrade-strategy eager" in job and "requirements" \
        not in job.replace("latest-requirements.txt", ""), job
    assert "python -m pip check" in job and "python tests/run_all.py --socat" in job, job
    print("latest-deps.yml: scheduled and manual only, continue-on-error, run by no other "
          "workflow; the newest releases, pip check, the whole suite  OK")


def _without_comments(step: str) -> str:
    return "".join(ln for ln in step.splitlines(keepends=True)
                   if not ln.lstrip().startswith("#"))


def _run_steps(block: str, script: str) -> dict[str, str]:
    """runner.os -> the `run:` of a job's step (if: runner.os == '...') that runs ``script``."""
    out = {}
    for step in _steps(block):
        run = re.search(r"(?m)^        run: (.*)$", step)
        if run and script in run.group(1):
            os_name = re.search(r"(?m)^        if: runner\.os == '(\w+)'$", step)
            assert os_name, f"a step of its own per runner.os: {step}"
            out[os_name.group(1)] = run.group(1)
    return out


def test_scheduled_jobs():
    text = _read("scheduled.yml")
    on = text.split("\non:\n", 1)[1].split("\n\n", 1)[0]
    triggers = re.findall(r"(?m)^  ([a-z_]+):", on)
    assert triggers == ["schedule", "workflow_dispatch"], triggers
    crons = re.findall(r'(?m)^    - cron: "([^"]+)"', on)
    assert crons and len(set(crons)) == len(crons), crons
    jobs = _jobs(text)
    used: dict[str, list[str]] = {}
    for job, block in jobs.items():
        # its own cron line (a cron misspelt in an if never runs the job) and by hand
        m = re.fullmatch(r"github\.event\.schedule == '([^']+)' \|\| "
                         r"github\.event_name == 'workflow_dispatch'", _key(block, "if") or "")
        assert m and m.group(1) in crons, f"scheduled.yml {job}: if: {_key(block, 'if')}"
        used.setdefault(m.group(1), []).append(job)
    assert sorted(used) == sorted(crons), f"a cron line no job runs on: {used}"
    for name in _names():   # a workflow of its own, never a check of another one
        assert "workflows/scheduled.yml" not in _read(name), name

    hunt, test = jobs["flake-hunt"], _jobs(_read("ci.yml"))["test"]
    cron = re.search(r"schedule == '([^']+)'", _key(hunt, "if")).group(1)
    assert used[cron] == ["flake-hunt"], f"the flake hunt gets a cron line of its own: {used}"
    assert re.search(r"(?m)^      fail-fast: false$", hunt), "every leg runs to its end"
    assert matrix_values(hunt, "os")[1] == matrix_values(test, "os")[1] == \
        ["ubuntu-latest", "windows-latest"]
    versions = matrix_values(hunt, "python-version")[1]
    assert versions == ["3.10", "3.14"], versions
    assert set(versions) <= set(matrix_values(test, "python-version")[1]), versions
    # set up as the test job: the same env, the same steps up to the suite (word for word,
    # comments aside: pinned actions, dependencies, socat, vcan, pydivert)
    assert _env(hunt) == _env(test) and _env(test), (_env(hunt), _env(test))
    hunt_steps = [_without_comments(s) for s in _steps(hunt)]
    test_steps = [_without_comments(s) for s in _steps(test)]
    start = next(i for i, s in enumerate(hunt_steps) if "tests/flake_hunt.py" in s)
    suite = next(i for i, s in enumerate(test_steps) if "tests/run_all.py" in s)
    assert start == suite > 0 and hunt_steps[:start] == test_steps[:suite], \
        "flake-hunt's steps before the suite must be ci.yml's test job's, word for word"
    # the suite as the test job runs it, on each OS, three rounds
    runs, suites = _run_steps(hunt, "tests/flake_hunt.py"), _run_steps(test, "tests/run_all.py")
    assert sorted(runs) == sorted(suites) == ["Linux", "Windows"], (runs, suites)
    for os_name, run in suites.items():
        assert runs[os_name] == run.replace(
            "tests/run_all.py", "tests/flake_hunt.py --rounds 3 --logs flake-logs"), \
            (runs[os_name], run)
    upload = [s for s in hunt_steps if "uses: actions/upload-artifact@" in s]
    assert len(upload) == 1 and "\n        if: failure()\n" in upload[0], upload
    assert "\n          path: flake-logs\n" in upload[0], upload[0]
    name = re.search(r"(?m)^          name: (.*)$", upload[0]).group(1)
    assert "${{ matrix.os }}" in name and "${{ matrix.python-version }}" in name, name
    assert [ref for _line, ref, _rest in _uses(hunt)][:2] == \
        [ref for _line, ref, _rest in _uses(test)][:2], "the same checkout and setup-python"
    print(f"scheduled.yml: each of its {len(jobs)} jobs on one of its cron lines and by hand; "
          "the flake hunt set up as ci.yml's test job (env, steps, run_all arguments), three "
          "rounds, the failing rounds' logs attached  OK")


if __name__ == "__main__":
    test_ci_ok_needs_every_job()
    test_required_check_names_kept()
    test_every_main_push_gets_a_run()
    test_draft_runs_the_reduced_suite()
    test_latest_deps_never_gates()
    test_scheduled_jobs()
    print("\nPASS: CI merge gate")
