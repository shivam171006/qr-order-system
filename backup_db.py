"""Hot-safe SQLite backup script (works even while uvicorn is running in WAL mode).

Usage:
    python backup_db.py
Schedule daily via Windows Task Scheduler or Linux cron.
"""

import os
import sqlite3
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).parent
DB_PATH = Path(os.getenv("DB_PATH", BASE / "orders.db"))
BACKUP_DIR = Path(os.getenv("BACKUP_DIR", BASE / "backups"))
KEEP_LATEST = int(os.getenv("BACKUP_KEEP", "14"))


def backup() -> Path:
    if not DB_PATH.exists():
        raise FileNotFoundError(f"Database nahi mili: {DB_PATH}")
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = BACKUP_DIR / f"orders-{stamp}.db"
    src_con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    dst_con = sqlite3.connect(dest)
    try:
        src_con.backup(dst_con)
    finally:
        dst_con.close()
        src_con.close()

    old = sorted(BACKUP_DIR.glob("orders-*.db"))
    while len(old) > KEEP_LATEST:
        old.pop(0).unlink(missing_ok=True)
    return dest


if __name__ == "__main__":
    out = backup()
    print(f"Backup saved: {out}")
