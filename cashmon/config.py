"""Environment-based configuration. Loads a .env file if python-dotenv is available."""
import os
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = os.environ.get("CASHMON_DB_PATH", str(BASE_DIR / "cashmon.db"))
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
OWNER_CHAT_ID = os.environ.get("OWNER_CHAT_ID")

# Enables the conversational assistant (cashmon/bot/assistant.py) for any
# message that isn't a fixed format -- optional. Without it, the bot still
# works, just only with the fixed formats.
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
NLU_MODEL = os.environ.get("NLU_MODEL", "claude-haiku-4-5")

# Folder where the monthly report job writes riepilogo.csv and previsione.csv.
# When present, the bot's balance forecast uses the same plan as the report.
REPORT_DIR = os.environ.get("CASHMON_REPORT_DIR", str(BASE_DIR / "data" / "report"))
