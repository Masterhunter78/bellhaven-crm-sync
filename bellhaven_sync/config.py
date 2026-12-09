"""Settings. The CRM token comes from the BELLHAVEN_TOKEN environment variable
(or a local .env file that is git-ignored), never from the code."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

def _load_dotenv():
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())

_load_dotenv()
SITE = os.environ.get("BELLHAVEN_SITE", "https://analyst-assessment-production.up.railway.app")
API = SITE + "/api/v1"
TOKEN = os.environ.get("BELLHAVEN_TOKEN", "")
DB_PATH = Path(os.environ.get("BELLHAVEN_DB", ROOT / "data" / "sync.db"))
PARENT_NAME = "Bellhaven Senior Living (Parent Account)"
