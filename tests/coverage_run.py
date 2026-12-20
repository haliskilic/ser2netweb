"""Run the whole test suite under coverage.py — including the ser2netweb servers the
tests start as subprocesses — and combine the data.

    pip install coverage
    python tests/coverage_run.py [-v] [-j N]   # then: coverage report / coverage html
    python tests/coverage_run.py --totals [--summary] [--fail-under N]

Every Python process the suite starts imports a temporary ``sitecustomize`` that
calls ``coverage.process_startup()`` (COVERAGE_PROCESS_START points at pyproject.toml),
so code that only runs inside a spawned server is measured as well. The server's helper
processes (the console's regex worker, the content rules' worker, the CAN database
parser: ser2netweb/workerproc.py) start isolated (python -I, a bare environment without
PYTHONPATH or COVERAGE_*), so for the run a .pth file in this Python's site-packages
(read under -I too) starts coverage in them: only while the run's hook folder exists, and
only in a process with the run's temp folder (TMPDIR / TEMP / TMP, which the helpers
keep), so that other programs of this Python running at the same time stay unmeasured;
it is removed at the end (Ctrl+C too). Where site-packages can't be written, the run goes
on without it (a note says so; the helpers' modules then show less). The CAN database
parser lowers its file size limit to 0 (RLIMIT_FSIZE: it writes no file), so coverage
could not save that process's data at its end: in the helpers of the run (python -I) a
file size limit below FSIZE_FLOOR is set to that floor instead (HELPER_LIMITS), so the
parser process is measured too; its limits' own tests (tests/can/test_can_dbc_edge.py)
record the calls in their own process and see the 0. Linux: also runs
the socat data-path tests when socat is installed. The arguments go on to
tests/run_all.py (-j N: N test files at a time; every process writes a data file of its
own, [tool.coverage.run] parallel, which the combine at the end merges; the empty ones of
processes that could not write theirs are left out first: drop_empty_data).

--totals (after a run): the line coverage (statements run of all statements) and the
branch coverage (branches taken of all branches) of the combined data, from
`coverage json`; --summary also adds them to the GitHub job summary
($GITHUB_STEP_SUMMARY); --fail-under N fails (exit 1) when the line coverage is below N
percent. (coverage's own --fail-under would count the branches in, once
[tool.coverage.run] branch is on.)
"""
import contextlib
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def totals(json_report: dict) -> tuple[float, float, str]:
    """(line %, branch %, the text that says both) of a `coverage json` report. Without
    branch data (or no branch at all) the branch % is 100.0 and the text says so."""
    t = json_report["totals"]
    line = 100.0 * t["covered_lines"] / t["num_statements"] if t["num_statements"] else 100.0
    text = (f"line coverage: {line:.2f}% ({t['covered_lines']} of {t['num_statements']} "
            "statements)")
    branches = t.get("num_branches") or 0
    branch = 100.0 * t.get("covered_branches", 0) / branches if branches else 100.0
    text += ("\nbranch coverage: " + (f"{branch:.2f}% ({t['covered_branches']} of {branches} "
                                      "branches)" if branches else "not measured"))
    return line, branch, text


def report_totals(argv) -> int:
    """--totals [--summary] [--fail-under N] (module docstring)."""
    floor = None
    if "--fail-under" in argv:
        floor = float(argv[argv.index("--fail-under") + 1])
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "coverage.json")
        subprocess.run([sys.executable, "-m", "coverage", "json", "-q", "-o", out],
                       cwd=ROOT, check=True)
        with open(out, encoding="utf-8") as fh:
            line, _branch, text = totals(json.load(fh))
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if "--summary" in argv and summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("".join(f"- {ln}\n" for ln in text.splitlines()) + "\n")
    if floor is not None and line < floor:
        print(f"FAIL: line coverage {line:.2f}% is below {floor:g}%")
        return 1
    return 0


_TEMP_VARS = ("TMPDIR", "TEMP", "TMP")


# the lowest file size limit a helper process of the run gets (module docstring): room for
# coverage's data file
FSIZE_FLOOR = 256 << 20
HELPER_LIMITS = "s2n_helper_limits.py"
# (HELPER_LIMITS, in the hook folder: run by the .pth line in an isolated process)
_LIMITS_CODE = f"""\
# tests/coverage_run.py: a file size limit lowered in this helper process (python -I) of a
# coverage run is never set below {FSIZE_FLOOR} bytes, so coverage can save its data at the end
try:
    import resource
except ImportError:   # (Windows: no limits to lower)
    resource = None
if resource is not None:
    def _floor(limits):
        return tuple(v if v == resource.RLIM_INFINITY or v >= {FSIZE_FLOOR} else {FSIZE_FLOOR}
                     for v in limits)

    def _wrap(real, at):
        def call(*args):
            if len(args) > at + 1 and args[at] == resource.RLIMIT_FSIZE:
                args = (*args[:at + 1], _floor(args[at + 1]), *args[at + 2:])
            return real(*args)
        return call

    resource.setrlimit = _wrap(resource.setrlimit, 0)
    if hasattr(resource, "prlimit"):
        resource.prlimit = _wrap(resource.prlimit, 1)
"""


def helper_hook(hook: str, env: dict) -> str:
    """The .pth line that starts coverage in the helpers (module docstring): while the
    folder `hook` exists, in a process whose TMPDIR / TEMP / TMP are `env`'s; in an
    isolated one (a helper) it also runs `hook`/HELPER_LIMITS."""
    temp = tuple(env.get(k) for k in _TEMP_VARS)
    return ("import os, sys; _s2n = " + repr((hook, temp, env["COVERAGE_PROCESS_START"],
                                               env["SER2NETWEB_COV_DATA"]))
            + "; os.path.isdir(_s2n[0]) and tuple(os.environ.get(k) for k in "
            + repr(_TEMP_VARS) + ") == _s2n[1] and (os.environ.setdefault("
            "'COVERAGE_PROCESS_START', _s2n[2]), os.environ.setdefault('SER2NETWEB_COV_DATA', "
            "_s2n[3]), __import__('coverage').process_startup(), sys.flags.isolated and "
            "exec(compile(open(os.path.join(_s2n[0], " + repr(HELPER_LIMITS) + "), "
            "encoding='utf-8').read(), " + repr(HELPER_LIMITS) + ", 'exec'), {}))\n")


def main(argv) -> int:
    if "--totals" in argv:
        return report_totals(argv)
    env = dict(os.environ)
    env["COVERAGE_PROCESS_START"] = os.path.join(ROOT, "pyproject.toml")
    env["SER2NETWEB_COV_DATA"] = os.path.join(ROOT, ".coverage")
    pth = os.path.join(sysconfig.get_path("purelib"), f"s2n_coverage_run_{os.getpid()}.pth")
    with tempfile.TemporaryDirectory() as hook:
        with open(os.path.join(hook, "sitecustomize.py"), "w", encoding="utf-8") as fh:
            fh.write("import coverage\ncoverage.process_startup()\n")
        with open(os.path.join(hook, HELPER_LIMITS), "w", encoding="utf-8") as fh:
            fh.write(_LIMITS_CODE)
        env["PYTHONPATH"] = os.pathsep.join(p for p in (hook, env.get("PYTHONPATH")) if p)
        try:
            try:
                with open(pth, "x", encoding="utf-8") as fh:
                    fh.write(helper_hook(hook, env))
            except OSError as e:
                pth = ""
                print(f"note: no coverage in the server's helper processes (python -I): "
                      f"{e.strerror or e} for a .pth file in {os.path.dirname(e.filename or '')}")
            subprocess.run([sys.executable, "-m", "coverage", "erase"], cwd=ROOT, env=env,
                           check=True)
            args = [sys.executable, os.path.join(HERE, "run_all.py"), *argv]
            if shutil.which("socat") and "--socat" not in args:
                args.append("--socat")
            result = subprocess.run(args, cwd=ROOT, env=env)
        finally:
            if pth:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(pth)
    drop_empty_data(env["SER2NETWEB_COV_DATA"])
    subprocess.run([sys.executable, "-m", "coverage", "combine", "-q"], cwd=ROOT, env=env, check=True)
    return result.returncode


def drop_empty_data(data_file: str) -> int:
    """Remove the empty data files of processes that could not write theirs (a helper
    that lowers its file size limit to 0, where HELPER_LIMITS does not reach it: without
    the .pth hook): they hold nothing, and `coverage combine` fails on them. How many
    there were (a note says so)."""
    folder, prefix = os.path.split(data_file)
    empty = [name for name in os.listdir(folder) if name.startswith(prefix + ".")
             and os.path.getsize(os.path.join(folder, name)) == 0]
    for name in empty:
        os.remove(os.path.join(folder, name))
    if empty:
        print(f"note: {len(empty)} process(es) could not write their coverage data (a file "
              "size limit: the CAN database parser without the .pth hook): left out")
    return len(empty)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
