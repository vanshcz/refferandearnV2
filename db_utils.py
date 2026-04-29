"""SQLite safety helpers for Railway/Telegram bot.

Keeps all existing features but makes DB access safer:
- creates /data automatically
- enables WAL mode + busy timeout
- checks integrity before import/startup
- backs up malformed DB instead of crashing forever
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
from datetime import datetime
from typing import Optional, Tuple


def ensure_parent_dir(file_path: str) -> None:
    parent = os.path.dirname(os.path.abspath(file_path or ""))
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)


def backup_path_for(db_path: str, prefix: str = "backup") -> str:
    backup_dir = os.path.join(os.path.dirname(os.path.abspath(db_path)) or ".", "db_backups")
    os.makedirs(backup_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return os.path.join(backup_dir, f"{prefix}_{stamp}.db")


def copy_backup(db_path: str, prefix: str = "backup") -> Optional[str]:
    if not db_path or not os.path.exists(db_path):
        return None
    dst = backup_path_for(db_path, prefix)
    shutil.copy2(db_path, dst)
    # SQLite WAL/SHM files may contain recent transactions; keep them too if present.
    for suffix in ("-wal", "-shm"):
        src_sidecar = db_path + suffix
        if os.path.exists(src_sidecar):
            try:
                shutil.copy2(src_sidecar, dst + suffix)
            except Exception:
                pass
    return dst


def connect_db(db_path: str, *, row_factory: bool = True, timeout: int = 60) -> sqlite3.Connection:
    ensure_parent_dir(db_path)
    conn = sqlite3.connect(db_path, check_same_thread=False, timeout=timeout, isolation_level=None)
    if row_factory:
        conn.row_factory = sqlite3.Row
    # PRAGMA statements are best-effort; some can fail if DB is read-only/malformed.
    for pragma in (
        "PRAGMA busy_timeout=60000",
        "PRAGMA journal_mode=WAL",
        "PRAGMA synchronous=NORMAL",
        "PRAGMA temp_store=MEMORY",
        "PRAGMA foreign_keys=ON",
    ):
        try:
            conn.execute(pragma)
        except Exception:
            pass
    return conn


def integrity_check(db_path: str) -> Tuple[bool, str]:
    if not os.path.exists(db_path):
        return True, "missing"
    try:
        conn = sqlite3.connect(db_path, timeout=30)
        cur = conn.cursor()
        cur.execute("PRAGMA integrity_check")
        result = cur.fetchone()
        conn.close()
        msg = (result[0] if result else "unknown")
        return msg == "ok", str(msg)
    except Exception as exc:
        return False, str(exc)


def recover_with_sqlite_cli(src_path: str, dst_path: str) -> bool:
    """Try sqlite3 .recover when the sqlite3 command is available."""
    sqlite_bin = shutil.which("sqlite3")
    if not sqlite_bin:
        return False
    try:
        sql = subprocess.check_output(
            [sqlite_bin, src_path, ".recover"],
            stderr=subprocess.STDOUT,
            timeout=120,
        )
        if not sql.strip():
            return False
        if os.path.exists(dst_path):
            os.remove(dst_path)
        conn = sqlite3.connect(dst_path)
        conn.executescript(sql.decode("utf-8", errors="ignore"))
        conn.commit()
        conn.close()
        ok, _ = integrity_check(dst_path)
        return ok
    except Exception:
        return False


def quarantine_malformed_db(db_path: str) -> Optional[str]:
    """Move/copy bad DB out of the live path so the bot can recreate schema."""
    if not os.path.exists(db_path):
        return None
    backup = copy_backup(db_path, "malformed")
    # Remove live DB and sidecars after backup. init_db will recreate empty schema.
    for suffix in ("", "-wal", "-shm"):
        path = db_path + suffix
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass
    return backup


def ensure_db_is_usable(db_path: str) -> Tuple[bool, str]:
    """Return (ok, message). If malformed, backs it up and tries recovery/recreate."""
    ok, msg = integrity_check(db_path)
    if ok:
        return True, msg
    backup = copy_backup(db_path, "malformed_before_repair")
    recovered_path = db_path + ".recovered"
    if recover_with_sqlite_cli(db_path, recovered_path):
        try:
            for suffix in ("", "-wal", "-shm"):
                p = db_path + suffix
                if os.path.exists(p):
                    os.remove(p)
            shutil.move(recovered_path, db_path)
            return True, f"recovered from malformed DB; backup: {backup}"
        except Exception as exc:
            return False, f"recovery move failed: {exc}; backup: {backup}; original error: {msg}"
    quarantine = quarantine_malformed_db(db_path)
    return True, f"malformed DB quarantined and empty schema will be recreated; backup: {quarantine or backup}; error: {msg}"
