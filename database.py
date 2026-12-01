import sqlite3
from datetime import datetime, timedelta, timezone

DB_PATH = "bot_data.db"
FREE_DAILY_LIMIT = 3


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                joined_at TEXT NOT NULL,
                premium_until TEXT,
                daily_count INTEGER DEFAULT 0,
                last_reset_date TEXT NOT NULL,
                total_processed INTEGER DEFAULT 0
            )
        """)


def _today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def register_user(user_id: int, username: str | None = None):
    """Call this in your /start handler and before checking usage."""
    now = datetime.now(timezone.utc).isoformat()
    today = _today_str()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO users (user_id, username, joined_at, last_reset_date)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET username = excluded.username
            """,
            (user_id, username, now, today),
        )


def is_premium(user_id: int) -> tuple[bool, datetime | None]:
    """Returns (is_active, expiry_datetime)."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT premium_until FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()

    if not row or not row["premium_until"]:
        return False, None

    expiry = datetime.fromisoformat(row["premium_until"])
    now = datetime.now(timezone.utc)
    if expiry > now:
        return True, expiry
    return False, None


def add_premium(user_id: int, days: int) -> datetime:
    """Grants or extends premium access by `days`."""
    register_user(user_id)
    active, current_expiry = is_premium(user_id)
    base_time = current_expiry if (active and current_expiry) else datetime.now(timezone.utc)
    new_expiry = base_time + timedelta(days=days)

    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET premium_until = ? WHERE user_id = ?",
            (new_expiry.isoformat(), user_id),
        )
    return new_expiry


def remove_premium(user_id: int):
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET premium_until = NULL WHERE user_id = ?",
            (user_id,),
        )


def can_process_file(user_id: int) -> tuple[bool, int, bool]:
    """
    Checks if a user can watermark a file right now.
    Returns: (allowed, remaining_today, is_user_premium)
    """
    register_user(user_id)
    prem, _ = is_premium(user_id)
    if prem:
        return True, -1, True  # -1 indicates unlimited

    today = _today_str()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT daily_count, last_reset_date FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()

        count = row["daily_count"]
        if row["last_reset_date"] != today:
            count = 0
            conn.execute(
                "UPDATE users SET daily_count = 0, last_reset_date = ? WHERE user_id = ?",
                (today, user_id),
            )

    remaining = max(0, FREE_DAILY_LIMIT - count)
    return remaining > 0, remaining, False


def record_usage(user_id: int):
    """Call this AFTER successfully watermarking and sending the file."""
    today = _today_str()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE users
            SET daily_count = CASE WHEN last_reset_date = ? THEN daily_count + 1 ELSE 1 END,
                last_reset_date = ?,
                total_processed = total_processed + 1
            WHERE user_id = ?
            """,
            (today, today, user_id),
        )


def get_stats() -> dict:
    now_iso = datetime.now(timezone.utc).isoformat()
    today = _today_str()
    with get_conn() as conn:
        total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        active_today = conn.execute(
            "SELECT COUNT(*) FROM users WHERE last_reset_date = ? AND daily_count > 0",
            (today,),
        ).fetchone()[0]
        premium_users = conn.execute(
            "SELECT COUNT(*) FROM users WHERE premium_until > ?", (now_iso,)
        ).fetchone()[0]
        total_files = conn.execute(
            "SELECT COALESCE(SUM(total_processed), 0) FROM users"
        ).fetchone()[0]

    return {
        "total_users": total_users,
        "active_today": active_today,
        "premium_users": premium_users,
        "total_files": total_files,
    }


def get_user_info(user_id: int) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return dict(row) if row else None
