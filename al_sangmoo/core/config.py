"""
Application Configuration & Environment Loader.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent.parent
# The live ledger; tests must never touch it (DB_FILE may point elsewhere via the env).
PRODUCTION_DB_FILE = BASE_DIR / "quant_trades.db"
DB_FILE = Path(os.environ.get("AL_SANGMOO_DB_PATH", str(PRODUCTION_DB_FILE)))
OUTPUT_JSON = BASE_DIR / "dashboard_data.json"
CHARTS_DIR = BASE_DIR / "data" / "charts"
STREAM_CACHE = BASE_DIR / "wepoll_latest_stream.json"
ENV_FILE = BASE_DIR / ".env"

def load_env():
    """Loads key-value pairs from .env into os.environ if present."""
    if ENV_FILE.exists():
        try:
            with open(ENV_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip()
                        if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
                            clean_v = v[1:-1]
                        else:
                            clean_v = v.split("#")[0].strip()
                        if k not in os.environ:
                            os.environ[k] = clean_v
        except Exception:
            pass

load_env()
