"""python -m ser2netweb.helper: the privileged helper (ser2netweb-helper.service; the
standalone executable and a pip install run it as `ser2netweb helper`)."""
import sys

if not sys.platform.startswith("linux"):
    raise SystemExit("the ser2netweb helper is a Linux service")

from ser2netweb.helper.daemon import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
