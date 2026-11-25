import os
import tempfile
import pytest

_GUARD_DIR = tempfile.TemporaryDirectory(prefix="pytest_global_guard_")
_GUARD_DB = os.path.join(_GUARD_DIR.name, "quant_trades_guard.db")


@pytest.fixture(autouse=True)
def guard_production_database(monkeypatch):
    """
    Global safeguard: Ensure that NO test running under pytest can EVER
    default to the live quant_trades.db database.
    If AL_SANGMOO_DB_PATH is missing, empty, or points to the root quant_trades.db,
    divert it to a secure temporary database.
    """
    current_db = os.environ.get("AL_SANGMOO_DB_PATH", "").strip()
    root_db = os.path.abspath("quant_trades.db").replace("\\", "/").lower()
    curr_abs = os.path.abspath(current_db).replace("\\", "/").lower() if current_db else ""
    if not current_db or curr_abs == root_db:
        monkeypatch.setenv("AL_SANGMOO_DB_PATH", _GUARD_DB)
        os.environ["AL_SANGMOO_DB_PATH"] = _GUARD_DB
    yield
