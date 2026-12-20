"""The whole suite several times in a row, to find the tests that fail only now and then.

    python tests/flake_hunt.py [--rounds N] [--logs DIR] [run_all.py's arguments]
    python tests/flake_hunt.py --rounds 3 --logs flake-logs --socat -j 4 -v

runs tests/run_all.py with the other arguments N times (default 3), one round after the
other, every round whatever the ones before it did. A round's output is shown as it comes
and written to DIR/round-<n>.log (default flake-logs); a round that passed has its log
removed again, so the folder keeps the failing rounds' logs only (CI uploads it). At the
end it prints which test files failed in which round (run_all's "FAILED:" line; a round
that ended without its summary, killed or crashed, is named as such) and adds the same as
Markdown to the GitHub job summary ($GITHUB_STEP_SUMMARY) where that is set. Exit code 1
when any round failed.

.github/workflows/scheduled.yml runs it every week (job flake-hunt: Linux and Windows,
the oldest and the newest Python), report-only: no merge or release waits for it.
"""
import contextlib
import os
import platform
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
RUN_ALL = os.path.join(HERE, "run_all.py")
_FAILED = re.compile(r"^FAILED: (.*)$")
_COUNTS = re.compile(r"^(\d+) passed, (\d+) failed$")


class Round:
    """One run of the suite: its number, exit code, the files that failed (run_all's
    FAILED: line), the files it ran (None: no summary line), seconds, and its log."""

    def __init__(self, number: int, code: int, failed: list[str], files: int | None,
                 seconds: float, log: str) -> None:
        self.number, self.code, self.failed = number, code, failed
        self.files, self.seconds, self.log = files, seconds, log

    @property
    def ok(self) -> bool:
        return self.code == 0

    def result(self) -> str:
        took = f"{self.seconds / 60:.0f} min" if self.seconds >= 90 else f"{self.seconds:.0f} s"
        if self.ok:
            return f"passed ({self.files} files, {took})" if self.files else f"passed ({took})"
        if self.files is None:
            return f"ended without its summary (exit {self.code}, {took}): see its log"
        return f"{len(self.failed)} of {self.files} files failed ({took})"


def run_round(number: int, cmd: list[str], logs: str) -> Round:
    """Run ``cmd`` once, its output to stdout and to <logs>/round-<number>.log as it comes."""
    log = os.path.join(logs, f"round-{number}.log")
    env = dict(os.environ, PYTHONIOENCODING="utf-8")   # (Windows: not the console's cp1252)
    failed: list[str] = []
    files = None
    t0 = time.monotonic()
    with open(log, "w", encoding="utf-8") as fh, \
            subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, env=env, encoding="utf-8",
                             errors="replace") as proc:
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            fh.write(line)
            text = line.rstrip("\r\n")
            if m := _FAILED.match(text):
                failed = [name.strip() for name in m.group(1).split(",") if name.strip()]
            elif m := _COUNTS.match(text):
                files = int(m.group(1)) + int(m.group(2))
    return Round(number, proc.returncode, failed, files, time.monotonic() - t0, log)


def report(rounds: list[Round], what: str) -> str:
    """Markdown: a line per round, then each file that failed with the rounds it failed in."""
    lines = [f"### Flake hunt: {len(rounds)} rounds of `{what}`", "",
             f"{platform.system()}, Python {platform.python_version()}", "",
             "| round | result | failed test files |", "|---|---|---|"]
    for r in rounds:
        names = ", ".join(f"`{name}`" for name in r.failed)
        lines.append(f"| {r.number} | {r.result()} | {names} |")
    by_file: dict[str, list[int]] = {}
    for r in rounds:
        for name in r.failed:
            by_file.setdefault(name, []).append(r.number)
    if by_file:
        lines += ["", "| test file | failed in round |", "|---|---|"]
        lines += [f"| `{name}` | {', '.join(map(str, numbers))} |"
                  for name, numbers in sorted(by_file.items(), key=lambda kv: (-len(kv[1]), kv[0]))]
    bad = [r for r in rounds if not r.ok]
    lines += ["", f"{len(bad)} of {len(rounds)} rounds failed" if bad
              else f"all {len(rounds)} rounds passed"]
    return "\n".join(lines) + "\n"


def hunt(count: int, run_args: list[str], logs: str, cmd: list[str] | None = None) -> int:
    """``count`` rounds of ``cmd`` (default: this Python's run_all.py) with ``run_args``;
    the exit code (1: some round failed)."""
    cmd = (cmd or [sys.executable, "-u", RUN_ALL]) + run_args
    os.makedirs(logs, exist_ok=True)
    rounds = []
    for number in range(1, count + 1):
        print(f"\n===== flake hunt: round {number} of {count} =====\n", flush=True)
        r = run_round(number, cmd, logs)
        if r.ok:
            os.remove(r.log)
        rounds.append(r)
    text = report(rounds, " ".join(["tests/run_all.py", *run_args]))
    print("\n" + text, flush=True)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(text)
    return 0 if all(r.ok for r in rounds) else 1


def options(argv: list[str]) -> tuple[int, str, list[str]]:
    """(rounds, logs folder, the arguments for run_all.py) from the command line: --rounds N
    and --logs DIR (or --rounds=N, --logs=DIR) are this script's, the rest go on. -h /
    --help: this text (run_all.py has no help option: it would run the suite)."""
    if "-h" in argv or "--help" in argv:
        print(__doc__)
        raise SystemExit(0)
    own = {"--rounds": "3", "--logs": "flake-logs"}
    rest = []
    args = iter(argv)
    for arg in args:
        name, eq, value = arg.partition("=")
        if name in own:
            value = value if eq else next(args, "")
            if not value:
                raise SystemExit(f"flake_hunt.py: {name} needs a value")
            own[name] = value
        else:
            rest.append(arg)
    rounds = own["--rounds"]
    if not rounds.isdigit() or int(rounds) < 1:
        raise SystemExit(f"flake_hunt.py: --rounds takes a number (1 or more), not {rounds!r}")
    return int(rounds), own["--logs"], rest


def main(argv: list[str]) -> int:
    with contextlib.suppress(AttributeError, ValueError):  # (a narrow console: never die)
        sys.stdout.reconfigure(errors="replace")
    rounds, logs, run_args = options(argv)
    return hunt(rounds, run_args, logs)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
