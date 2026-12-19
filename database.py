import os
from pathlib import Path
from datetime import datetime, timezone
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# The pool of database connections, and the threads Motor runs them on. Motor's default is five threads per CPU of
# the HOST (a container on a 32-core machine starts 160 threads, each with its own memory arena) and the driver's is
# 100 connections; one API process on a small instance never has use for more than a few dozen database calls at
# once, so both are sized together. Motor reads MOTOR_MAX_WORKERS when it is imported, hence before the import.
MAX_POOL = int(os.environ.get('MONGO_MAX_POOL_SIZE', '32'))
os.environ.setdefault('MOTOR_MAX_WORKERS', str(MAX_POOL))

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

# Fail fast when the database is unreachable: the driver's default is to wait 30s
# per request, which leaves the site and admin hanging rather than retrying.
# Idle connections close after MONGO_MAX_IDLE_MS, so a quiet API gives their memory back.
client = AsyncIOMotorClient(
    os.environ['MONGO_URL'],
    serverSelectionTimeoutMS=int(os.environ.get('MONGO_SERVER_SELECTION_TIMEOUT_MS', '8000')),
    connectTimeoutMS=int(os.environ.get('MONGO_CONNECT_TIMEOUT_MS', '8000')),
    maxPoolSize=MAX_POOL,
    maxIdleTimeMS=int(os.environ.get('MONGO_MAX_IDLE_MS', '120000')),
)
db = client[os.environ['DB_NAME']]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
