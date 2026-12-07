"""Console setup shared by the server and the command-line scripts."""
import sys


def ensure_utf8_stdout() -> None:
    """Windows consoles default to cp949: switch stdout to UTF-8 so Korean log lines print."""
    if sys.platform.startswith("win"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
