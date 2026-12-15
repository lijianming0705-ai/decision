# -*- coding: utf-8 -*-
"""
Decision — SQLite persistence layer.

Manages WAL-mode SQLite connections, schema initialization, atomic OAuth state
consumption, user/session management, subscription & token usage ledger, and
user-scoped decision history.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_WORKSPACE_DIR = BASE_DIR / "workspace"
DEFAULT_DB_PATH = DEFAULT_WORKSPACE_DIR / "decision.db"


class QuotaExceededError(Exception):
    """Raised when a user's active subscription token quota is exhausted or inactive."""

    def __init__(self, message: str = "Monthly token quota exceeded", usage: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.usage = usage or {}


class AppError(Exception):
    """Structured HTTP error carrying both detail and machine-readable code."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        code: str = "ERROR",
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.code = code
        self.extra = extra or {}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def current_period_key(dt: datetime | None = None) -> str:
    ref = dt or utc_now()
    return ref.strftime("%Y-%m")


def current_month_bounds(dt: datetime | None = None) -> tuple[str, str]:
    ref = dt or utc_now()
    start = ref.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)
    return start.strftime("%Y-%m-%dT%H:%M:%SZ"), end.strftime("%Y-%m-%dT%H:%M:%SZ")


def get_db_path() -> Path:
    env_path = (os.environ.get("DECISION_DB_PATH") or "").strip()
    if env_path:
        return Path(env_path)
    return DEFAULT_DB_PATH


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection | None = None) -> Iterator[sqlite3.Connection]:
    own = conn is None
    c = get_connection() if own else conn
    try:
        c.execute("BEGIN IMMEDIATE;")
        yield c
        c.execute("COMMIT;")
    except Exception:
        try:
            if c.in_transaction:
                c.execute("ROLLBACK;")
        except Exception:
            pass
        raise
    finally:
        if own:
            c.close()


def init_db(db_path: Path | None = None) -> Path:
    path = db_path or get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = get_connection(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                google_sub TEXT UNIQUE,
                email TEXT NOT NULL,
                email_verified INTEGER NOT NULL DEFAULT 0,
                name TEXT NOT NULL,
                avatar_url TEXT NOT NULL DEFAULT '',
                locale TEXT NOT NULL DEFAULT 'en',
                is_sandbox INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_sandbox
                ON users(email, is_sandbox);

            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                token_hash TEXT UNIQUE NOT NULL,
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_sessions_user
                ON sessions(user_id);

            CREATE TABLE IF NOT EXISTS oauth_states (
                state TEXT PRIMARY KEY,
                code_verifier TEXT NOT NULL,
                redirect_to TEXT NOT NULL DEFAULT '/',
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS subscriptions (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
                plan_id TEXT NOT NULL,
                status TEXT NOT NULL,
                monthly_token_quota INTEGER NOT NULL,
                stripe_customer_id TEXT,
                stripe_subscription_id TEXT,
                current_period_start TEXT NOT NULL,
                current_period_end TEXT NOT NULL,
                cancel_at_period_end INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS token_usage_ledger (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                decision_id TEXT,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                mode TEXT NOT NULL,
                input_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL,
                total_tokens INTEGER NOT NULL,
                period_key TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_usage_user_period
                ON token_usage_ledger(user_id, period_key);

            CREATE TABLE IF NOT EXISTS billing_events (
                id TEXT PRIMARY KEY,
                stripe_event_id TEXT UNIQUE,
                user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
                event_type TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'processed',
                payload_json TEXT NOT NULL,
                processed_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS decisions (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                category TEXT NOT NULL,
                prompt TEXT NOT NULL,
                recommended_option TEXT NOT NULL,
                confidence INTEGER NOT NULL,
                verdict TEXT NOT NULL,
                decision_json TEXT NOT NULL,
                chain_json TEXT NOT NULL,
                tokens_used INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_decisions_user_created
                ON decisions(user_id, created_at DESC);
            """
        )
    finally:
        conn.close()
    return path


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


def _ensure_default_subscription_tx(conn: sqlite3.Connection, user_id: str) -> dict[str, Any]:
    existing = conn.execute(
        "SELECT * FROM subscriptions WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    if existing:
        return dict(existing)

    now_iso = utc_now_iso()
    p_start, p_end = current_month_bounds()
    sub_id = f"sub_{uuid.uuid4().hex[:12]}"
    conn.execute(
        """
        INSERT INTO subscriptions (
            id, user_id, plan_id, status, monthly_token_quota,
            stripe_customer_id, stripe_subscription_id,
            current_period_start, current_period_end, cancel_at_period_end, updated_at
        ) VALUES (?, ?, 'free', 'active', 25000, NULL, NULL, ?, ?, 0, ?)
        """,
        (sub_id, user_id, p_start, p_end, now_iso),
    )
    row = conn.execute("SELECT * FROM subscriptions WHERE id = ?", (sub_id,)).fetchone()
    return dict(row)


def create_oauth_state(
    state: str,
    code_verifier: str,
    redirect_to: str = "/",
    ttl_seconds: int = 600,
) -> None:
    now = utc_now()
    expires = now + timedelta(seconds=ttl_seconds)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    exp_iso = expires.strftime("%Y-%m-%dT%H:%M:%SZ")
    with transaction() as conn:
        conn.execute("DELETE FROM oauth_states WHERE expires_at <= ?", (now_iso,))
        conn.execute(
            """
            INSERT INTO oauth_states (state, code_verifier, redirect_to, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (state, code_verifier, redirect_to, now_iso, exp_iso),
        )


def consume_oauth_state(state: str) -> dict[str, Any] | None:
    if not state:
        return None
    now_iso = utc_now_iso()
    with transaction() as conn:
        row = conn.execute(
            "SELECT state, code_verifier, redirect_to, created_at, expires_at FROM oauth_states WHERE state = ?",
            (state,),
        ).fetchone()
        conn.execute("DELETE FROM oauth_states WHERE state = ?", (state,))
        conn.execute("DELETE FROM oauth_states WHERE expires_at <= ?", (now_iso,))
        if not row:
            return None
        if row["expires_at"] <= now_iso:
            return None
        return dict(row)


def upsert_google_user(
    *,
    google_sub: str,
    email: str,
    email_verified: bool,
    name: str,
    avatar_url: str = "",
    locale: str = "en",
) -> dict[str, Any]:
    now_iso = utc_now_iso()
    email_norm = email.strip().lower()
    with transaction() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE google_sub = ? AND is_sandbox = 0",
            (google_sub,),
        ).fetchone()
        if row:
            conn.execute(
                """
                UPDATE users
                SET email = ?, email_verified = ?, name = ?, avatar_url = ?, updated_at = ?
                WHERE id = ?
                """,
                (email_norm, 1 if email_verified else 0, name, avatar_url, now_iso, row["id"]),
            )
            user_id = row["id"]
        else:
            user_id = f"usr_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO users (
                    id, google_sub, email, email_verified, name, avatar_url, locale, is_sandbox, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    user_id,
                    google_sub,
                    email_norm,
                    1 if email_verified else 0,
                    name,
                    avatar_url,
                    locale or "en",
                    now_iso,
                    now_iso,
                ),
            )
        _ensure_default_subscription_tx(conn, user_id)
        updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(updated)


def upsert_sandbox_user(
    *,
    email: str,
    name: str,
    avatar_url: str = "",
    locale: str = "en",
) -> dict[str, Any]:
    now_iso = utc_now_iso()
    email_norm = email.strip().lower()
    with transaction() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE email = ? AND is_sandbox = 1",
            (email_norm,),
        ).fetchone()
        if row:
            conn.execute(
                """
                UPDATE users
                SET name = ?, avatar_url = ?, updated_at = ?
                WHERE id = ?
                """,
                (name, avatar_url, now_iso, row["id"]),
            )
            user_id = row["id"]
        else:
            user_id = f"usr_{uuid.uuid4().hex[:12]}"
            sandbox_sub = f"sandbox_{uuid.uuid4().hex[:16]}"
            conn.execute(
                """
                INSERT INTO users (
                    id, google_sub, email, email_verified, name, avatar_url, locale, is_sandbox, created_at, updated_at
                ) VALUES (?, ?, ?, 1, ?, ?, ?, 1, ?, ?)
                """,
                (user_id, sandbox_sub, email_norm, name, avatar_url, locale or "en", now_iso, now_iso),
            )
        _ensure_default_subscription_tx(conn, user_id)
        updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(updated)


def create_session(user_id: str, token_hash: str, ttl_days: int = 14) -> dict[str, Any]:
    now = utc_now()
    expires = now + timedelta(days=ttl_days)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    exp_iso = expires.strftime("%Y-%m-%dT%H:%M:%SZ")
    sess_id = f"sess_{uuid.uuid4().hex[:12]}"
    with transaction() as conn:
        conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now_iso,))
        conn.execute(
            """
            INSERT INTO sessions (id, user_id, token_hash, expires_at, created_at, last_seen_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (sess_id, user_id, token_hash, exp_iso, now_iso, now_iso),
        )
        row = conn.execute("SELECT * FROM sessions WHERE id = ?", (sess_id,)).fetchone()
        return dict(row)


def get_user_by_session_hash(token_hash: str) -> dict[str, Any] | None:
    if not token_hash:
        return None
    now_iso = utc_now_iso()
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT u.*, s.id AS session_id, s.expires_at AS session_expires_at
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = ? AND s.expires_at > ?
            """,
            (token_hash, now_iso),
        ).fetchone()
        if not row:
            return None
        user = dict(row)
        conn.execute(
            "UPDATE sessions SET last_seen_at = ? WHERE id = ?",
            (now_iso, user["session_id"]),
        )
        return user
    finally:
        conn.close()


def delete_session_by_hash(token_hash: str) -> None:
    if not token_hash:
        return
    with transaction() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))


def get_subscription(user_id: str) -> dict[str, Any]:
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM subscriptions WHERE user_id = ?", (user_id,)).fetchone()
        if row:
            return dict(row)
    finally:
        conn.close()
    with transaction() as conn:
        return _ensure_default_subscription_tx(conn, user_id)


def get_usage_summary(user_id: str, period: str | None = None) -> dict[str, Any]:
    pkey = period or current_period_key()
    conn = get_connection()
    try:
        sub_row = conn.execute("SELECT * FROM subscriptions WHERE user_id = ?", (user_id,)).fetchone()
        if not sub_row:
            conn.close()
            sub = get_subscription(user_id)
            conn = get_connection()
        else:
            sub = dict(sub_row)
        used_row = conn.execute(
            """
            SELECT COALESCE(SUM(total_tokens), 0) AS used_tokens
            FROM token_usage_ledger
            WHERE user_id = ? AND period_key = ?
            """,
            (user_id, pkey),
        ).fetchone()
        used_tokens = int(used_row["used_tokens"] or 0) if used_row else 0
        quota = int(sub["monthly_token_quota"])
        return {
            "period_key": pkey,
            "plan_id": sub["plan_id"],
            "status": sub["status"],
            "used_tokens": used_tokens,
            "monthly_token_quota": quota,
            "remaining_tokens": max(0, quota - used_tokens),
        }
    finally:
        conn.close()


def get_usage_ledger(user_id: str, period: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    pkey = period or current_period_key()
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT id, user_id, decision_id, provider, model, mode,
                   input_tokens, output_tokens, total_tokens, period_key, created_at
            FROM token_usage_ledger
            WHERE user_id = ? AND period_key = ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (user_id, pkey, max(1, min(limit, 200))),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def commit_decision_and_usage(
    *,
    user_id: str,
    prompt: str,
    decision: dict[str, Any],
    provider: str,
    model: str,
    mode: str,
    input_tokens: int,
    output_tokens: int,
    total_tokens: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Atomically re-check quota, persist the user-scoped decision record, and
    append the token usage ledger entry in a single BEGIN IMMEDIATE transaction.
    """
    now_iso = utc_now_iso()
    pkey = current_period_key()
    dec_id = str(decision.get("record_id") or "").strip() or f"dec_{uuid.uuid4().hex[:8]}"
    decision_copy = dict(decision)
    decision_copy["record_id"] = dec_id
    chain_obj = decision_copy.get("decision_chain") or {"nodes": [], "edges": []}

    inp = max(0, int(input_tokens))
    out = max(0, int(output_tokens))
    tot = max(0, int(total_tokens))
    if tot <= 0 and (inp + out) > 0:
        tot = inp + out

    with transaction() as conn:
        sub_row = _ensure_default_subscription_tx(conn, user_id)
        used_row = conn.execute(
            """
            SELECT COALESCE(SUM(total_tokens), 0) AS used_tokens
            FROM token_usage_ledger
            WHERE user_id = ? AND period_key = ?
            """,
            (user_id, pkey),
        ).fetchone()
        used_before = int(used_row["used_tokens"] or 0) if used_row else 0
        quota = int(sub_row["monthly_token_quota"])
        status = str(sub_row["status"])

        if status not in ("active", "trialing") or used_before >= quota:
            raise QuotaExceededError(
                "Monthly token quota exhausted",
                usage={
                    "period_key": pkey,
                    "plan_id": sub_row["plan_id"],
                    "status": status,
                    "used_tokens": used_before,
                    "monthly_token_quota": quota,
                    "remaining_tokens": max(0, quota - used_before),
                },
            )

        # Avoid primary-key collision if caller passed a duplicate record_id
        existing_dec = conn.execute("SELECT id FROM decisions WHERE id = ?", (dec_id,)).fetchone()
        if existing_dec:
            dec_id = f"dec_{uuid.uuid4().hex[:8]}"
            decision_copy["record_id"] = dec_id

        conn.execute(
            """
            INSERT INTO decisions (
                id, user_id, title, category, prompt, recommended_option,
                confidence, verdict, decision_json, chain_json, tokens_used, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                dec_id,
                user_id,
                str(decision_copy.get("title") or "Untitled Decision"),
                str(decision_copy.get("category") or "General"),
                prompt,
                str(decision_copy.get("recommended_option") or ""),
                int(decision_copy.get("confidence") or 80),
                str(decision_copy.get("verdict") or ""),
                json.dumps(decision_copy, ensure_ascii=False),
                json.dumps(chain_obj, ensure_ascii=False),
                tot,
                now_iso,
            ),
        )

        use_id = f"use_{uuid.uuid4().hex[:12]}"
        conn.execute(
            """
            INSERT INTO token_usage_ledger (
                id, user_id, decision_id, provider, model, mode,
                input_tokens, output_tokens, total_tokens, period_key, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (use_id, user_id, dec_id, provider, model, mode, inp, out, tot, pkey, now_iso),
        )

        used_after = used_before + tot
        updated_quota = {
            "period_key": pkey,
            "plan_id": sub_row["plan_id"],
            "status": status,
            "used_tokens": used_after,
            "monthly_token_quota": quota,
            "remaining_tokens": max(0, quota - used_after),
        }
        return decision_copy, updated_quota


def list_user_decisions(user_id: str, limit: int = 20) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT id, user_id, title, category, prompt, recommended_option,
                   confidence, verdict, tokens_used, created_at
            FROM decisions
            WHERE user_id = ?
            ORDER BY created_at DESC, rowid DESC
            LIMIT ?
            """,
            (user_id, max(1, min(limit, 100))),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_user_decision(user_id: str, decision_id: str) -> dict[str, Any] | None:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM decisions WHERE id = ? AND user_id = ?",
            (decision_id, user_id),
        ).fetchone()
        if not row:
            return None
        rec = dict(row)
        try:
            dec_obj = json.loads(rec["decision_json"])
        except Exception:
            dec_obj = {}
        try:
            chain_obj = json.loads(rec["chain_json"])
        except Exception:
            chain_obj = dec_obj.get("decision_chain") or {"nodes": [], "edges": []}
        if not dec_obj.get("decision_chain"):
            dec_obj["decision_chain"] = chain_obj
        return {
            "id": rec["id"],
            "user_id": rec["user_id"],
            "title": rec["title"],
            "category": rec["category"],
            "prompt": rec["prompt"],
            "recommended_option": rec["recommended_option"],
            "confidence": rec["confidence"],
            "verdict": rec["verdict"],
            "tokens_used": rec["tokens_used"],
            "created_at": rec["created_at"],
            "decision": dec_obj,
            "decision_chain": chain_obj,
        }
    finally:
        conn.close()


def delete_user_decisions(user_id: str) -> int:
    with transaction() as conn:
        cur = conn.execute("DELETE FROM decisions WHERE user_id = ?", (user_id,))
        return int(cur.rowcount or 0)


def delete_user_decision(user_id: str, decision_id: str) -> bool:
    with transaction() as conn:
        cur = conn.execute(
            "DELETE FROM decisions WHERE id = ? AND user_id = ?",
            (decision_id, user_id),
        )
        return (cur.rowcount or 0) > 0
