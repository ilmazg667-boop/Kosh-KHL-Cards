import os
from dotenv import load_dotenv
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./kosh.db")
# Railway provides postgres:// or postgresql://; the app uses SQLAlchemy async.
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql+asyncpg://" + DATABASE_URL[len("postgres://"):]
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = "postgresql+asyncpg://" + DATABASE_URL[len("postgresql://"):]
REDIS_URL = os.getenv("REDIS_URL", "").strip()
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "1205576607").split(",") if x.strip().isdigit()} | {8745667675, 1603657074, 5068548765}

BATTLEPASS_PREMIUM_PRICE = 1875


def env_flag(name: str, default: bool = False) -> bool:
    """Read a boolean environment flag without treating 'false' as true."""
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() not in {"0", "false", "no", "off", ""}


# The free single-container profile runs the worker inside the polling process.
RUN_MATCH_WORKER = env_flag("RUN_MATCH_WORKER", default=True)
