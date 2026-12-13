import importlib.util
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# make scripts/fetch_orderbooks.py importable as scripts_import.fetch_orderbooks
_spec = importlib.util.spec_from_file_location("fetch_orderbooks", ROOT / "scripts/fetch_orderbooks.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
sys.modules["scripts_import"] = types.SimpleNamespace(fetch_orderbooks=_mod)
