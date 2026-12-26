"""Usage tracking, rate limiting, circuit breaker, and image cache for Gemini Vision.

Stores usage rows in the existing SQLite database (`./db/users.db`).
"""

import datetime
import html
import os
import sqlite3
from dataclasses import dataclass

from utils.requestAPI import TTLCache

DEFAULT_DB_PATH = "./db/users.db"

# Default pricing estimate (USD per 1M tokens) for Gemini Flash-Lite tier
INPUT_COST_PER_1M = float(os.getenv("GEMINI_INPUT_COST_PER_1M", "0.10"))
OUTPUT_COST_PER_1M = float(os.getenv("GEMINI_OUTPUT_COST_PER_1M", "0.40"))

# Statuses that represent an actual Gemini API call (count toward quota/cost)
BILLABLE_STATUSES = ("ok", "no_plate", "error")


def _env_int(name: str, default: int) -> int:
    try:
        val = int(os.getenv(name, str(default)))
        return val if val > 0 else default
    except (TypeError, ValueError):
        return default


@dataclass
class QuotaDecision:
    allowed: bool
    reason: str | None = None  # "global_daily" | "user_minute" | "user_daily"
    daily_used: int = 0
    daily_limit: int = 0


class VisionUsageManager:
    """Manages SQLite logging, per-user & global rate limits, and file_unique_id caching."""

    def __init__(
        self,
        db_path: str = DEFAULT_DB_PATH,
        user_per_minute: int | None = None,
        user_per_day: int | None = None,
        max_daily_images: int | None = None,
        cache_ttl: float = 24 * 3600,
        cache_maxsize: int = 2000,
    ):
        self.db_path = db_path
        self.user_per_minute = user_per_minute if user_per_minute is not None else _env_int("VISION_USER_PER_MINUTE", 3)
        self.user_per_day = user_per_day if user_per_day is not None else _env_int("VISION_USER_PER_DAY", 15)
        self.max_daily_images = max_daily_images if max_daily_images is not None else _env_int("MAX_DAILY_IMAGES", 300)

        # Cache: Telegram file_unique_id -> list[str] of plates
        self.image_cache = TTLCache(ttl=cache_ttl, maxsize=cache_maxsize)
        # Cooldown cache so rate-limited spammers don't flood LOGS_CHANNEL_ID
        self._rl_notify_cache = TTLCache(ttl=60, maxsize=2000)
        # Media group dedup cache so a 10-photo album only scans the first photo
        self._media_group_cache = TTLCache(ttl=120, maxsize=2000)

        # In-flight counters prevent concurrent requests from bypassing quotas
        self._inflight_total: int = 0
        self._inflight_by_user: dict[int, int] = {}

        # Track daily alert dates ("YYYY-MM-DD") so each alert fires at most once per day
        self._alerted_80_day: str | None = None
        self._alerted_100_day: str | None = None

        self.init_db()

    def _connect(self) -> sqlite3.Connection:
        db_dir = os.path.dirname(self.db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS vision_usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    input_tokens INTEGER DEFAULT 0,
                    output_tokens INTEGER DEFAULT 0,
                    latency_ms INTEGER DEFAULT 0,
                    plates_found INTEGER DEFAULT 0,
                    status TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_vision_usage_created ON vision_usage (created_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_vision_usage_user_created ON vision_usage (user_id, created_at)"
            )
            conn.commit()

    # ------------------------------------------------------------------
    # Image cache (by Telegram file_unique_id)
    # ------------------------------------------------------------------
    def get_cached_result(self, file_unique_id: str | None) -> dict | None:
        if not file_unique_id:
            return None
        val = self.image_cache.get(file_unique_id)
        if val is None:
            return None
        if isinstance(val, list):
            return {"plates": val, "special_plates": []}
        return val

    def cache_result(self, file_unique_id: str | None, plates: list[str], special_plates: list[dict] | None = None) -> None:
        if file_unique_id:
            self.image_cache.set(
                file_unique_id,
                {"plates": list(plates), "special_plates": list(special_plates or [])},
            )

    def get_cached_plates(self, file_unique_id: str | None):
        res = self.get_cached_result(file_unique_id)
        return res["plates"] if res is not None else None

    def cache_plates(self, file_unique_id: str | None, plates: list[str]) -> None:
        self.cache_result(file_unique_id, plates, [])

    def should_notify_rate_limit(self, user_id: int) -> bool:
        """Return True at most once per cooldown window per user to prevent log/reply flooding."""
        uid = int(user_id)
        if uid in self._rl_notify_cache:
            return False
        self._rl_notify_cache.set(uid, True)
        return True

    def is_duplicate_media_group(self, media_group_id: str | None) -> bool:
        """Return True if this Telegram album (media_group_id) was already seen recently."""
        if not media_group_id:
            return False
        if media_group_id in self._media_group_cache:
            return True
        self._media_group_cache.set(media_group_id, True)
        return False

    def reserve_quota(
        self,
        user_id: int,
        is_admin: bool = False,
        now: datetime.datetime | None = None,
    ) -> QuotaDecision:
        """Atomically check quota (including in-flight requests) and reserve a slot if allowed."""
        decision = self.check_quota(user_id, is_admin=is_admin, now=now)
        if decision.allowed:
            uid = int(user_id)
            self._inflight_total += 1
            self._inflight_by_user[uid] = self._inflight_by_user.get(uid, 0) + 1
        return decision

    def release_quota(self, user_id: int) -> None:
        """Release a previously reserved in-flight slot."""
        uid = int(user_id)
        if self._inflight_total > 0:
            self._inflight_total -= 1
        cur = self._inflight_by_user.get(uid, 0)
        if cur <= 1:
            self._inflight_by_user.pop(uid, None)
        else:
            self._inflight_by_user[uid] = cur - 1

    # ------------------------------------------------------------------
    # Logging & Quotas
    # ------------------------------------------------------------------
    def record(
        self,
        user_id: int,
        status: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        latency_ms: int = 0,
        plates_found: int = 0,
        now: datetime.datetime | None = None,
    ) -> None:
        ts = (now or datetime.datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO vision_usage
                    (user_id, created_at, input_tokens, output_tokens, latency_ms, plates_found, status)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (int(user_id), ts, int(input_tokens), int(output_tokens), int(latency_ms), int(plates_found), status),
            )
            conn.commit()

    def check_quota(
        self,
        user_id: int,
        is_admin: bool = False,
        now: datetime.datetime | None = None,
    ) -> QuotaDecision:
        """Check global daily cap and per-user rate limits."""
        dt = now or datetime.datetime.now()
        day_start = dt.strftime("%Y-%m-%d 00:00:00")
        minute_ago = (dt - datetime.timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
        placeholders = ",".join("?" for _ in BILLABLE_STATUSES)

        with self._connect() as conn:
            daily_total = conn.execute(
                f"SELECT COUNT(*) FROM vision_usage WHERE created_at >= ? AND status IN ({placeholders})",
                (day_start, *BILLABLE_STATUSES),
            ).fetchone()[0] + self._inflight_total

            if daily_total >= self.max_daily_images:
                return QuotaDecision(
                    allowed=False,
                    reason="global_daily",
                    daily_used=daily_total,
                    daily_limit=self.max_daily_images,
                )

            if not is_admin:
                inflight_user = self._inflight_by_user.get(int(user_id), 0)
                user_min = conn.execute(
                    f"SELECT COUNT(*) FROM vision_usage WHERE user_id = ? AND created_at >= ? AND status IN ({placeholders})",
                    (int(user_id), minute_ago, *BILLABLE_STATUSES),
                ).fetchone()[0] + inflight_user
                if user_min >= self.user_per_minute:
                    return QuotaDecision(
                        allowed=False,
                        reason="user_minute",
                        daily_used=daily_total,
                        daily_limit=self.max_daily_images,
                    )

                user_day = conn.execute(
                    f"SELECT COUNT(*) FROM vision_usage WHERE user_id = ? AND created_at >= ? AND status IN ({placeholders})",
                    (int(user_id), day_start, *BILLABLE_STATUSES),
                ).fetchone()[0] + inflight_user
                if user_day >= self.user_per_day:
                    return QuotaDecision(
                        allowed=False,
                        reason="user_daily",
                        daily_used=daily_total,
                        daily_limit=self.max_daily_images,
                    )

        return QuotaDecision(
            allowed=True,
            daily_used=daily_total,
            daily_limit=self.max_daily_images,
        )

    def check_daily_alert(self, now: datetime.datetime | None = None) -> tuple[str | None, int, int]:
        """Return ('limit' | 'warn_80' | None, daily_used, daily_limit).

        Each threshold fires at most once per calendar day.
        """
        dt = now or datetime.datetime.now()
        day_str = dt.strftime("%Y-%m-%d")
        day_start = f"{day_str} 00:00:00"
        placeholders = ",".join("?" for _ in BILLABLE_STATUSES)

        with self._connect() as conn:
            daily_used = conn.execute(
                f"SELECT COUNT(*) FROM vision_usage WHERE created_at >= ? AND status IN ({placeholders})",
                (day_start, *BILLABLE_STATUSES),
            ).fetchone()[0]

        if daily_used >= self.max_daily_images and self._alerted_100_day != day_str:
            self._alerted_100_day = day_str
            return "limit", daily_used, self.max_daily_images

        warn_threshold = int(self.max_daily_images * 0.8)
        if warn_threshold > 0 and daily_used >= warn_threshold and self._alerted_80_day != day_str:
            self._alerted_80_day = day_str
            return "warn_80", daily_used, self.max_daily_images

        return None, daily_used, self.max_daily_images

    # ------------------------------------------------------------------
    # Admin /stats aggregation
    # ------------------------------------------------------------------
    @staticmethod
    def estimate_cost_usd(input_tokens: int, output_tokens: int) -> float:
        return (input_tokens / 1_000_000) * INPUT_COST_PER_1M + (output_tokens / 1_000_000) * OUTPUT_COST_PER_1M

    def _period_stats(self, conn: sqlite3.Connection, since: str) -> dict:
        placeholders = ",".join("?" for _ in BILLABLE_STATUSES)
        row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok_count,
                SUM(CASE WHEN status = 'no_plate' THEN 1 ELSE 0 END) AS no_plate_count,
                SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS error_count,
                COALESCE(SUM(input_tokens), 0) AS input_tokens,
                COALESCE(SUM(output_tokens), 0) AS output_tokens,
                AVG(CASE WHEN latency_ms > 0 THEN latency_ms END) AS avg_latency_ms
            FROM vision_usage
            WHERE created_at >= ? AND status IN ({placeholders})
            """,
            (since, *BILLABLE_STATUSES),
        ).fetchone()

        rl_count = conn.execute(
            "SELECT COUNT(*) FROM vision_usage WHERE created_at >= ? AND status = 'rate_limited'",
            (since,),
        ).fetchone()[0]

        total = row["total"] or 0
        ok_count = row["ok_count"] or 0
        in_tok = row["input_tokens"] or 0
        out_tok = row["output_tokens"] or 0
        return {
            "total": total,
            "ok": ok_count,
            "no_plate": row["no_plate_count"] or 0,
            "error": row["error_count"] or 0,
            "rate_limited": rl_count,
            "success_rate": (ok_count / total * 100.0) if total > 0 else 0.0,
            "avg_latency_ms": round(row["avg_latency_ms"]) if row["avg_latency_ms"] is not None else 0,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cost_usd": self.estimate_cost_usd(in_tok, out_tok),
        }

    def get_stats(self, now: datetime.datetime | None = None) -> dict:
        dt = now or datetime.datetime.now()
        today_start = dt.strftime("%Y-%m-%d 00:00:00")
        week_start = (dt - datetime.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        month_start = (dt - datetime.timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
        placeholders = ",".join("?" for _ in BILLABLE_STATUSES)

        with self._connect() as conn:
            has_users_table = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'"
                ).fetchone()
            )
            if has_users_table:
                top_rows = conn.execute(
                    f"""
                    SELECT v.user_id, u.username, COUNT(*) AS cnt
                    FROM vision_usage v
                    LEFT JOIN users u ON u.id = v.user_id
                    WHERE v.created_at >= ? AND v.status IN ({placeholders})
                    GROUP BY v.user_id
                    ORDER BY cnt DESC
                    LIMIT 5
                    """,
                    (month_start, *BILLABLE_STATUSES),
                ).fetchall()
            else:
                top_rows = conn.execute(
                    f"""
                    SELECT user_id, NULL AS username, COUNT(*) AS cnt
                    FROM vision_usage
                    WHERE created_at >= ? AND status IN ({placeholders})
                    GROUP BY user_id
                    ORDER BY cnt DESC
                    LIMIT 5
                    """,
                    (month_start, *BILLABLE_STATUSES),
                ).fetchall()

            return {
                "today": self._period_stats(conn, today_start),
                "7d": self._period_stats(conn, week_start),
                "30d": self._period_stats(conn, month_start),
                "daily_limit": self.max_daily_images,
                "top_users": [
                    {"user_id": r["user_id"], "username": r["username"], "count": r["cnt"]}
                    for r in top_rows
                ],
            }

    def format_stats_html(self, now: datetime.datetime | None = None) -> str:
        s = self.get_stats(now=now)
        t, w, m = s["today"], s["7d"], s["30d"]

        def _fmt_period(title: str, p: dict, limit: int | None = None) -> str:
            cap = f" / {limit}" if limit is not None else ""
            rl = f" (נחסמו: {p['rate_limited']})" if p["rate_limited"] else ""
            total_tok = p["input_tokens"] + p["output_tokens"]
            return (
                f"<b>{title}:</b> {p['total']}{cap} תמונות{rl}\n"
                f"  • הצלחה: {p['success_rate']:.0f}% ({p['ok']} זוהו, {p['no_plate']} ללא לוחית, {p['error']} שגיאות)\n"
                f"  • זמן תגובה ממוצע: {p['avg_latency_ms']}ms\n"
                f"  • טוקנים: {total_tok:,} ({p['input_tokens']:,} in / {p['output_tokens']:,} out) · ~${p['cost_usd']:.4f}\n"
            )

        msg = "📊 <b>סטטיסטיקת זיהוי תמונות (Gemini Vision)</b>\n\n"
        msg += _fmt_period("היום", t, limit=s["daily_limit"]) + "\n"
        msg += _fmt_period("7 ימים אחרונים", w) + "\n"
        msg += _fmt_period("30 ימים אחרונים", m)

        if s["top_users"]:
            msg += "\n🏆 <b>5 המשתמשים הפעילים (30 יום):</b>\n"
            for i, u in enumerate(s["top_users"], 1):
                uname = f"@{html.escape(u['username'])}" if u["username"] else "ללא שם משתמש"
                msg += f"{i}. {uname} (<code>{u['user_id']}</code>) – {u['count']} תמונות\n"

        return msg
