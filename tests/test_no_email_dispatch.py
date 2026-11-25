"""
Email dispatch was retired. tools_and_tests/test_email.py kept sending a real
"[R-Sangmoo Quant Briefing]" mail every time the test suite ran (pytest collected
its test_send and it reloaded the Gmail app password from .env), so no code in
the repo may open an SMTP connection again.
"""
import os
import unittest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv"}
# Built from parts so this file does not match itself.
NEEDLES = ("smtp" + "lib", "SMTP" + "_SSL", "send" + "mail(")


class TestNoEmailDispatch(unittest.TestCase):
    def test_legacy_email_script_is_gone(self):
        self.assertFalse(os.path.exists(os.path.join(PROJECT_ROOT, "tools_and_tests", "test_email.py")))

    def test_no_python_file_opens_smtp(self):
        offenders = []
        for root, dirs, files in os.walk(PROJECT_ROOT):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(root, name)
                try:
                    with open(path, encoding="utf-8", errors="ignore") as fh:
                        src = fh.read()
                except OSError:
                    continue
                if any(n in src for n in NEEDLES):
                    offenders.append(os.path.relpath(path, PROJECT_ROOT))
        self.assertEqual(offenders, [], f"email dispatch code found: {offenders}")


if __name__ == "__main__":
    unittest.main()
