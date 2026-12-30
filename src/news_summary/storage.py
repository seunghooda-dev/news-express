from __future__ import annotations

from contextlib import contextmanager
import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .collectors import _canonical_url, _normalize_published_at
from .models import ArticleDraft, PressRelease, PressReleaseAsset, Source


try:
    import psycopg
    from psycopg.rows import dict_row
except ModuleNotFoundError:  # pragma: no cover - exercised only when PostgreSQL is configured without psycopg.
    psycopg = None
    dict_row = None


SCHEMA = """
CREATE TABLE IF NOT EXISTS press_releases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    region TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    content TEXT NOT NULL,
    published_at TEXT,
    collected_at TEXT NOT NULL,
    validation_status TEXT NOT NULL DEFAULT '검증 완료',
    validation_note TEXT NOT NULL DEFAULT '기존 수집 원문입니다.'
);

CREATE TABLE IF NOT EXISTS press_release_assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    press_release_id INTEGER NOT NULL,
    asset_type TEXT NOT NULL DEFAULT 'file',
    url TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL DEFAULT '',
    content_type TEXT NOT NULL DEFAULT '',
    is_image INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE(press_release_id, url),
    FOREIGN KEY (press_release_id) REFERENCES press_releases(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS article_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    press_release_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    review_note TEXT NOT NULL,
    model TEXT NOT NULL,
    created_at TEXT NOT NULL,
    initial_title TEXT,
    initial_body TEXT,
    initial_review_note TEXT,
    initial_model TEXT,
    status TEXT NOT NULL DEFAULT 'needs_review',
    updated_at TEXT,
    exported_at TEXT,
    FOREIGN KEY (press_release_id) REFERENCES press_releases(id)
);

CREATE TABLE IF NOT EXISTS app_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS draft_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    review_note TEXT NOT NULL,
    status TEXT NOT NULL,
    model TEXT NOT NULL,
    change_type TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    FOREIGN KEY (draft_id) REFERENCES article_drafts(id)
);

CREATE TABLE IF NOT EXISTS draft_generation_failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    press_release_id INTEGER NOT NULL,
    failure_kind TEXT NOT NULL,
    message TEXT NOT NULL,
    attempted_models TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 1,
    first_failed_at TEXT NOT NULL,
    last_failed_at TEXT NOT NULL,
    next_retry_at TEXT NOT NULL,
    resolved_at TEXT,
    FOREIGN KEY (press_release_id) REFERENCES press_releases(id)
);

CREATE TABLE IF NOT EXISTS source_collection_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    status TEXT NOT NULL,
    message TEXT NOT NULL,
    failure_stage TEXT NOT NULL DEFAULT '',
    failure_reason TEXT NOT NULL DEFAULT '',
    releases_found INTEGER NOT NULL DEFAULT 0,
    inserted_count INTEGER NOT NULL DEFAULT 0,
    repaired_dates INTEGER NOT NULL DEFAULT 0,
    checked_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS visitor_access_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    masked_ip TEXT NOT NULL,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    status_code INTEGER NOT NULL DEFAULT 0,
    user_agent TEXT NOT NULL DEFAULT '',
    visited_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS operation_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    masked_ip TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS card_news_sets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id INTEGER NOT NULL,
    press_release_id INTEGER NOT NULL,
    publish_date TEXT NOT NULL,
    cover TEXT NOT NULL,
    cards TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '',
    source_label TEXT NOT NULL DEFAULT '',
    copy_model TEXT NOT NULL DEFAULT '',
    image_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'draft',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    published_at TEXT NOT NULL DEFAULT ''
);
"""

POSTGRES_CONNECTION_HEALTH_CHECK_SECONDS = 60.0
POSTGRES_CONNECT_TIMEOUT_SECONDS = 10
POSTGRES_SCHEMA_INIT_LOCK_ID = 907_260_718_101

# `table_row_counts`가 셀 수 있는 테이블 화이트리스트. 테이블명은 SQL에 문자열로
# 들어가므로(파라미터화 불가), 코드가 정한 이 목록 밖은 절대 받지 않는다.
_COUNTABLE_TABLES = frozenset(
    {
        "press_releases",
        "article_drafts",
        "draft_history",
        "draft_generation_failures",
        "source_collection_runs",
        "operation_events",
        "visitor_access_logs",
        "card_news_sets",
    }
)


POSTGRES_SCHEMA = """
CREATE TABLE IF NOT EXISTS press_releases (
    id BIGSERIAL PRIMARY KEY,
    source_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    region TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    content TEXT NOT NULL,
    published_at TEXT,
    collected_at TEXT NOT NULL,
    validation_status TEXT NOT NULL DEFAULT '검증 완료',
    validation_note TEXT NOT NULL DEFAULT '기존 수집 원문입니다.'
);

CREATE TABLE IF NOT EXISTS press_release_assets (
    id BIGSERIAL PRIMARY KEY,
    press_release_id BIGINT NOT NULL REFERENCES press_releases(id) ON DELETE CASCADE,
    asset_type TEXT NOT NULL DEFAULT 'file',
    url TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL DEFAULT '',
    content_type TEXT NOT NULL DEFAULT '',
    is_image INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE(press_release_id, url)
);

CREATE TABLE IF NOT EXISTS article_drafts (
    id BIGSERIAL PRIMARY KEY,
    press_release_id BIGINT NOT NULL REFERENCES press_releases(id),
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    review_note TEXT NOT NULL,
    model TEXT NOT NULL,
    created_at TEXT NOT NULL,
    initial_title TEXT,
    initial_body TEXT,
    initial_review_note TEXT,
    initial_model TEXT,
    status TEXT NOT NULL DEFAULT 'needs_review',
    updated_at TEXT,
    exported_at TEXT
);

CREATE TABLE IF NOT EXISTS app_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS draft_history (
    id BIGSERIAL PRIMARY KEY,
    draft_id BIGINT NOT NULL REFERENCES article_drafts(id),
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    review_note TEXT NOT NULL,
    status TEXT NOT NULL,
    model TEXT NOT NULL,
    change_type TEXT NOT NULL,
    changed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS draft_generation_failures (
    id BIGSERIAL PRIMARY KEY,
    press_release_id BIGINT NOT NULL REFERENCES press_releases(id),
    failure_kind TEXT NOT NULL,
    message TEXT NOT NULL,
    attempted_models TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 1,
    first_failed_at TEXT NOT NULL,
    last_failed_at TEXT NOT NULL,
    next_retry_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS source_collection_runs (
    id BIGSERIAL PRIMARY KEY,
    source_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    status TEXT NOT NULL,
    message TEXT NOT NULL,
    failure_stage TEXT NOT NULL DEFAULT '',
    failure_reason TEXT NOT NULL DEFAULT '',
    releases_found INTEGER NOT NULL DEFAULT 0,
    inserted_count INTEGER NOT NULL DEFAULT 0,
    repaired_dates INTEGER NOT NULL DEFAULT 0,
    checked_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS visitor_access_logs (
    id BIGSERIAL PRIMARY KEY,
    masked_ip TEXT NOT NULL,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    status_code INTEGER NOT NULL DEFAULT 0,
    user_agent TEXT NOT NULL DEFAULT '',
    visited_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS operation_events (
    id BIGSERIAL PRIMARY KEY,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    masked_ip TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS card_news_sets (
    id BIGSERIAL PRIMARY KEY,
    draft_id INTEGER NOT NULL,
    press_release_id INTEGER NOT NULL,
    publish_date TEXT NOT NULL,
    cover TEXT NOT NULL,
    cards TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '',
    source_label TEXT NOT NULL DEFAULT '',
    copy_model TEXT NOT NULL DEFAULT '',
    image_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'draft',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    published_at TEXT NOT NULL DEFAULT ''
);
"""

INDEX_STATEMENTS = (
    "CREATE INDEX IF NOT EXISTS idx_article_drafts_press_release_id ON article_drafts(press_release_id)",
    "CREATE INDEX IF NOT EXISTS idx_article_drafts_status_updated ON article_drafts(status, updated_at, id)",
    "CREATE INDEX IF NOT EXISTS idx_article_drafts_updated ON article_drafts(updated_at, id)",
    "CREATE INDEX IF NOT EXISTS idx_article_drafts_model_dates ON article_drafts(model, created_at, updated_at)",
    "CREATE INDEX IF NOT EXISTS idx_article_drafts_status_exported_updated ON article_drafts(status, exported_at, updated_at, created_at, id)",
    "CREATE INDEX IF NOT EXISTS idx_press_releases_title ON press_releases(title)",
    "CREATE INDEX IF NOT EXISTS idx_press_releases_published_collected ON press_releases(published_at, collected_at, id)",
    "CREATE INDEX IF NOT EXISTS idx_press_releases_source_published ON press_releases(source_id, published_at, collected_at, id)",
    "CREATE INDEX IF NOT EXISTS idx_press_releases_region_published ON press_releases(region, published_at, collected_at, id)",
    "CREATE INDEX IF NOT EXISTS idx_press_release_assets_release ON press_release_assets(press_release_id, sort_order, id)",
    "CREATE INDEX IF NOT EXISTS idx_press_release_assets_image ON press_release_assets(is_image, id)",
    "CREATE INDEX IF NOT EXISTS idx_draft_history_draft_id ON draft_history(draft_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_draft_generation_failures_press_release ON draft_generation_failures(press_release_id, resolved_at, next_retry_at)",
    "CREATE INDEX IF NOT EXISTS idx_draft_generation_failures_retry ON draft_generation_failures(resolved_at, next_retry_at, id)",
    "CREATE INDEX IF NOT EXISTS idx_source_collection_runs_source_id ON source_collection_runs(source_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_source_collection_runs_source_checked ON source_collection_runs(source_id, checked_at, id)",
    "CREATE INDEX IF NOT EXISTS idx_source_collection_runs_checked_status ON source_collection_runs(checked_at, status, id)",
    "CREATE INDEX IF NOT EXISTS idx_source_collection_runs_status_id ON source_collection_runs(status, id)",
    "CREATE INDEX IF NOT EXISTS idx_visitor_access_logs_visited ON visitor_access_logs(visited_at, id)",
    "CREATE INDEX IF NOT EXISTS idx_card_news_sets_publish ON card_news_sets(publish_date, status, id)",
    "CREATE INDEX IF NOT EXISTS idx_card_news_sets_draft ON card_news_sets(draft_id)",
    "CREATE INDEX IF NOT EXISTS idx_operation_events_created ON operation_events(created_at, id)",
    "CREATE INDEX IF NOT EXISTS idx_operation_events_type_created ON operation_events(event_type, created_at, id)",
)


class _PostgresCursor:
    def __init__(self, cursor: Any, lastrowid: int | None = None) -> None:
        self._cursor = cursor
        self.lastrowid = lastrowid

    def fetchone(self) -> Any:
        return self._cursor.fetchone()

    def fetchall(self) -> list[Any]:
        return self._cursor.fetchall()

    @property
    def rowcount(self) -> int:
        return int(getattr(self._cursor, "rowcount", 0) or 0)


class _PostgresConnection:
    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def __enter__(self) -> "_PostgresConnection":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if exc_type is None:
            self._conn.commit()
        else:
            self._conn.rollback()
        self._conn.close()

    def execute(self, sql: str, params: tuple[object, ...] | list[object] = ()) -> _PostgresCursor:
        translated = _postgres_sql(sql)
        cursor = self._conn.execute(translated, params)
        return _PostgresCursor(cursor)

    def executemany(self, sql: str, rows: list[tuple[object, ...]]) -> None:
        if not rows:
            return
        translated = _postgres_sql(sql)
        with self._conn.cursor() as cursor:
            cursor.executemany(translated, rows)

    def executescript(self, script: str) -> None:
        for statement in _split_sql_script(script):
            self.execute(statement)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()

    @property
    def closed(self) -> bool:
        return bool(getattr(self._conn, "closed", False))


class _ScopedConnection:
    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def __enter__(self) -> Any:
        return self._conn

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None


def _split_sql_script(script: str) -> list[str]:
    return [statement.strip() for statement in script.split(";") if statement.strip()]


def _postgres_sql(sql: str) -> str:
    return sql.replace("%", "%%").replace("?", "%s")


def _redact_database_url(url: str) -> str:
    parsed = urlsplit(url)
    if not parsed.password:
        return url
    username = parsed.username or ""
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    userinfo = f"{username}:***@" if username else ""
    return urlunsplit((parsed.scheme, f"{userinfo}{host}{port}", parsed.path, parsed.query, parsed.fragment))


class Store:
    def __init__(self, path: Path | str) -> None:
        self.location = str(path)
        self.is_postgres = self.location.startswith(("postgresql://", "postgres://"))
        self.path = path if self.is_postgres else Path(path)
        self.display_location = _redact_database_url(self.location) if self.is_postgres else str(self.path)
        self._local = threading.local()
        if isinstance(self.path, Path):
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def connect(self) -> Any:
        scoped_connection = getattr(self._local, "connection", None)
        if scoped_connection is not None:
            return _ScopedConnection(scoped_connection)
        return self._new_connection()

    @contextmanager
    def connection_scope(self) -> Any:
        existing = getattr(self._local, "connection", None)
        if existing is not None:
            yield existing
            return

        context = self._new_connection()
        conn = context.__enter__()
        self._local.connection = conn
        try:
            yield conn
        except Exception as exc:
            context.__exit__(type(exc), exc, exc.__traceback__)
            raise
        else:
            context.__exit__(None, None, None)
        finally:
            if not self.is_postgres:
                context.close()
            if hasattr(self._local, "connection"):
                del self._local.connection

    @contextmanager
    def reusable_connection_scope(self) -> Any:
        if not self.is_postgres:
            with self.connection_scope() as conn:
                yield conn
            return

        existing = getattr(self._local, "connection", None)
        if existing is not None:
            yield existing
            return

        conn = self._persistent_postgres_connection()
        self._local.connection = conn
        try:
            yield conn
        except Exception:
            try:
                conn.rollback()
            finally:
                self._close_persistent_postgres_connection()
            raise
        else:
            try:
                conn.commit()
            except Exception:
                self._close_persistent_postgres_connection()
                raise
        finally:
            if hasattr(self._local, "connection"):
                del self._local.connection

    @contextmanager
    def app_metadata_cache_scope(self) -> Any:
        existing = getattr(self._local, "app_metadata_cache", None)
        if existing is not None:
            yield existing
            return

        with self.connect() as conn:
            rows = conn.execute("SELECT key, value FROM app_metadata").fetchall()
        cache = {str(row["key"]): str(row["value"]) for row in rows}
        self._local.app_metadata_cache = cache
        try:
            yield cache
        finally:
            if hasattr(self._local, "app_metadata_cache"):
                del self._local.app_metadata_cache

    def _persistent_postgres_connection(self) -> Any:
        conn = getattr(self._local, "persistent_connection", None)
        if conn is not None and not conn.closed:
            last_checked_at = getattr(self._local, "persistent_connection_checked_at", 0.0)
            if time.monotonic() - last_checked_at < POSTGRES_CONNECTION_HEALTH_CHECK_SECONDS:
                return conn
            if self._postgres_connection_is_usable(conn):
                self._local.persistent_connection_checked_at = time.monotonic()
                return conn

        self._close_persistent_postgres_connection()
        context = self._new_connection()
        conn = context.__enter__()
        self._local.persistent_connection = conn
        self._local.persistent_connection_checked_at = time.monotonic()
        return conn

    def _postgres_connection_is_usable(self, conn: Any) -> bool:
        try:
            conn.execute("SELECT 1").fetchone()
            conn.commit()
        except Exception:
            return False
        return True

    def _close_persistent_postgres_connection(self) -> None:
        conn = getattr(self._local, "persistent_connection", None)
        if conn is None:
            return
        try:
            conn.close()
        except Exception:
            pass
        finally:
            if hasattr(self._local, "persistent_connection"):
                del self._local.persistent_connection
            if hasattr(self._local, "persistent_connection_checked_at"):
                del self._local.persistent_connection_checked_at

    def _new_connection(self) -> Any:
        if self.is_postgres:
            if psycopg is None:
                raise RuntimeError("PostgreSQL을 사용하려면 psycopg 패키지가 필요합니다. python -m pip install -e .")
            # 스레드마다 연결을 오래 붙들기 때문에, 유휴 중 상대가 조용히 끊으면 다음
            # 사용에서 OperationalError가 난다(2026-07-31 실측). TCP keepalive로 연결이
            # 살아 있음을 알려 끊김을 줄이고, 연결 수립도 무한정 기다리지 않게 한다.
            conn = psycopg.connect(
                self.location,
                row_factory=dict_row,
                connect_timeout=POSTGRES_CONNECT_TIMEOUT_SECONDS,
                keepalives=1,
                keepalives_idle=30,
                keepalives_interval=10,
                keepalives_count=3,
            )
            return _PostgresConnection(conn)
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def init_db(self) -> None:
        with self.connect() as conn:
            self._acquire_schema_init_lock(conn)
            conn.executescript(POSTGRES_SCHEMA if self.is_postgres else SCHEMA)
            self._ensure_column(conn, "article_drafts", "initial_title", "TEXT")
            self._ensure_column(conn, "article_drafts", "initial_body", "TEXT")
            self._ensure_column(conn, "article_drafts", "initial_review_note", "TEXT")
            self._ensure_column(conn, "article_drafts", "initial_model", "TEXT")
            self._ensure_column(conn, "article_drafts", "updated_at", "TEXT")
            self._ensure_column(conn, "article_drafts", "exported_at", "TEXT")
            self._ensure_column(conn, "press_releases", "validation_status", "TEXT DEFAULT '검증 완료'")
            self._ensure_column(conn, "press_releases", "validation_note", "TEXT DEFAULT '기존 수집 원문입니다.'")
            self._ensure_column(conn, "card_news_sets", "copy_model", "TEXT DEFAULT ''")
            self._ensure_column(conn, "source_collection_runs", "failure_stage", "TEXT DEFAULT ''")
            self._ensure_column(conn, "source_collection_runs", "failure_reason", "TEXT DEFAULT ''")
            self._backfill_initial_draft_columns(conn)
            self._remove_news_brief_prefixes(conn)
            self._remove_leading_titles_from_bodies(conn)
            self._normalize_published_dates(conn)
            self._normalize_press_release_urls(conn)
            self._ensure_single_draft_index(conn)
            self._ensure_indexes(conn)

    def _acquire_schema_init_lock(self, conn: Any) -> None:
        if self.is_postgres:
            conn.execute("SELECT pg_advisory_xact_lock(?)", (POSTGRES_SCHEMA_INIT_LOCK_ID,))

    def _ensure_indexes(self, conn: Any) -> None:
        for statement in INDEX_STATEMENTS:
            conn.execute(statement)

    def _ensure_column(self, conn: Any, table: str, column: str, definition: str) -> None:
        if self.is_postgres:
            columns = {
                row["column_name"]
                for row in conn.execute(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND table_name = ?
                    """,
                    (table,),
                ).fetchall()
            }
        else:
            columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def _backfill_initial_draft_columns(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            UPDATE article_drafts
            SET initial_title = COALESCE(initial_title, title),
                initial_body = COALESCE(initial_body, body),
                initial_review_note = COALESCE(initial_review_note, review_note),
                initial_model = COALESCE(initial_model, model)
            WHERE initial_title IS NULL
               OR initial_body IS NULL
               OR initial_review_note IS NULL
               OR initial_model IS NULL
            """
        )

    def _remove_news_brief_prefixes(self, conn: sqlite3.Connection) -> None:
        for column in ("title", "initial_title"):
            conn.execute(
                f"""
                UPDATE article_drafts
                SET {column} = LTRIM(SUBSTR({column}, 8))
                WHERE SUBSTR({column}, 1, 7) = '[뉴스 단신]'
                """
            )

    def _remove_leading_titles_from_bodies(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute(
            "SELECT id, title, body, initial_title, initial_body FROM article_drafts"
        ).fetchall()
        for row in rows:
            body = _strip_leading_body_title(row["body"], row["title"])
            initial_body = _strip_leading_body_title(row["initial_body"], row["initial_title"])
            if body != row["body"] or initial_body != row["initial_body"]:
                conn.execute(
                    """
                    UPDATE article_drafts
                    SET body = ?, initial_body = ?
                    WHERE id = ?
                    """,
                    (body, initial_body, row["id"]),
                )

    def _normalize_published_dates(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute("SELECT id, published_at FROM press_releases").fetchall()
        for row in rows:
            normalized = _normalize_published_at(row["published_at"])
            if normalized and normalized != row["published_at"]:
                conn.execute(
                    "UPDATE press_releases SET published_at = ? WHERE id = ?",
                    (normalized, row["id"]),
                )

    def _normalize_press_release_urls(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute("SELECT id, url FROM press_releases ORDER BY id").fetchall()
        canonical_ids: dict[str, int] = {}
        for row in rows:
            release_id = int(row["id"])
            canonical_url = _canonical_url(str(row["url"]))
            existing_id = canonical_ids.get(canonical_url)
            if existing_id is None:
                canonical_ids[canonical_url] = release_id
                if canonical_url != row["url"]:
                    duplicate = conn.execute(
                        "SELECT id FROM press_releases WHERE url = ? AND id != ?",
                        (canonical_url, release_id),
                    ).fetchone()
                    if duplicate:
                        canonical_ids[canonical_url] = int(duplicate["id"])
                        self._merge_press_release_duplicate(conn, int(duplicate["id"]), release_id)
                    else:
                        conn.execute("UPDATE press_releases SET url = ? WHERE id = ?", (canonical_url, release_id))
                continue

            self._merge_press_release_duplicate(conn, existing_id, release_id)

    def _merge_press_release_duplicate(
        self,
        conn: sqlite3.Connection,
        keep_id: int,
        duplicate_id: int,
    ) -> bool:
        keep_draft = conn.execute("SELECT id FROM article_drafts WHERE press_release_id = ?", (keep_id,)).fetchone()
        duplicate_draft = conn.execute(
            "SELECT id FROM article_drafts WHERE press_release_id = ?",
            (duplicate_id,),
        ).fetchone()
        if duplicate_draft and not keep_draft:
            conn.execute("UPDATE article_drafts SET press_release_id = ? WHERE press_release_id = ?", (keep_id, duplicate_id))
        elif duplicate_draft and keep_draft:
            return False
        conn.execute(
            "UPDATE draft_generation_failures SET press_release_id = ? WHERE press_release_id = ?",
            (keep_id, duplicate_id),
        )

        conn.execute(
            """
            UPDATE press_releases
            SET source_id = duplicate.source_id,
                source_name = duplicate.source_name,
                region = duplicate.region,
                title = duplicate.title,
                content = duplicate.content,
                published_at = COALESCE(duplicate.published_at, press_releases.published_at),
                collected_at = duplicate.collected_at,
                validation_status = duplicate.validation_status,
                validation_note = duplicate.validation_note
            FROM press_releases AS duplicate
            WHERE press_releases.id = ?
              AND duplicate.id = ?
            """,
            (keep_id, duplicate_id),
        )
        conn.execute("DELETE FROM press_releases WHERE id = ?", (duplicate_id,))
        return True

    def deduplicate_press_releases(self, limit: int = 50) -> dict[str, int]:
        if limit <= 0:
            return {"groups": 0, "merged": 0, "skipped": 0}
        published_date_expr = _published_date_expr("published_at")
        with self.connect() as conn:
            groups = conn.execute(
                f"""
                SELECT source_id,
                       LOWER(TRIM(title)) AS normalized_title,
                       {published_date_expr} AS published_date,
                       COUNT(*) AS count
                FROM press_releases
                WHERE TRIM(COALESCE(title, '')) != ''
                  AND {published_date_expr} != ''
                GROUP BY source_id, LOWER(TRIM(title)), {published_date_expr}
                HAVING COUNT(*) > 1
                ORDER BY count DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            merged = 0
            skipped = 0
            for group in groups:
                rows = conn.execute(
                    f"""
                    SELECT pr.id,
                           CASE WHEN ad.id IS NULL THEN 0 ELSE 1 END AS has_draft
                    FROM press_releases pr
                    LEFT JOIN article_drafts ad ON ad.press_release_id = pr.id
                    WHERE pr.source_id = ?
                      AND LOWER(TRIM(pr.title)) = ?
                      AND {published_date_expr.replace('published_at', 'pr.published_at')} = ?
                    ORDER BY has_draft DESC, pr.id ASC
                    """,
                    (group["source_id"], group["normalized_title"], group["published_date"]),
                ).fetchall()
                if len(rows) < 2:
                    continue
                keep_id = int(rows[0]["id"])
                for row in rows[1:]:
                    if self._merge_press_release_duplicate(conn, keep_id, int(row["id"])):
                        merged += 1
                    else:
                        skipped += 1
            return {"groups": len(groups), "merged": merged, "skipped": skipped}

    def _ensure_single_draft_index(self, conn: sqlite3.Connection) -> None:
        duplicate = conn.execute(
            """
            SELECT press_release_id
            FROM article_drafts
            GROUP BY press_release_id
            HAVING COUNT(*) > 1
            LIMIT 1
            """
        ).fetchone()
        if duplicate:
            return
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_article_drafts_press_release_id
            ON article_drafts(press_release_id)
            """
        )

    def get_app_metadata(self, key: str) -> str | None:
        cache = getattr(self._local, "app_metadata_cache", None)
        if cache is not None:
            return cache.get(key)
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM app_metadata WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else None

    def get_app_metadata_prefix(self, prefix: str) -> dict[str, str]:
        """접두어로 시작하는 키를 한 번의 쿼리로 읽는다(기관별 키를 기관 수만큼 쿼리하지 않으려는 용도).

        LIKE는 `_`를 와일드카드로 읽으므로 SUBSTR로 문자열 그대로 비교한다.
        """
        cache = getattr(self._local, "app_metadata_cache", None)
        if cache is not None:
            return {key: value for key, value in cache.items() if key.startswith(prefix)}
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT key, value FROM app_metadata WHERE SUBSTR(key, 1, ?) = ?",
                (len(prefix), prefix),
            ).fetchall()
        return {str(row["key"]): str(row["value"]) for row in rows}

    def set_app_metadata(self, key: str, value: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO app_metadata (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, now),
            )
        cache = getattr(self._local, "app_metadata_cache", None)
        if cache is not None:
            cache[key] = value

    def try_acquire_lease(self, key: str, owner: str, ttl_seconds: int) -> bool:
        """같은 DB를 쓰는 여러 프로세스 중 한 곳만 작업하도록 app_metadata 행 하나를 임대한다.

        비어 있거나(반납됨) 내 것이거나(갱신) 마지막 갱신이 ttl_seconds보다 오래된(주인이 죽음) 임대만
        가져온다. 조건부 upsert 한 문장이라 두 프로세스가 동시에 시도해도 하나만 성공한다.
        """
        now = datetime.now(timezone.utc)
        stale_before = (now - timedelta(seconds=ttl_seconds)).isoformat(timespec="microseconds")
        with self.connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO app_metadata (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                WHERE app_metadata.value = excluded.value
                    OR app_metadata.value = ''
                    OR app_metadata.updated_at < ?
                """,
                (key, owner, now.isoformat(timespec="microseconds"), stale_before),
            )
            return cursor.rowcount == 1

    def release_lease(self, key: str, owner: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE app_metadata SET value = '', updated_at = ? WHERE key = ? AND value = ?",
                (datetime.now(timezone.utc).isoformat(timespec="microseconds"), key, owner),
            )

    def sync_source_metadata(self, sources: list[Source]) -> None:
        if not sources:
            return
        with self.connect() as conn:
            for source in sources:
                conn.execute(
                    """
                    UPDATE press_releases
                    SET source_name = ?, region = ?
                    WHERE source_id = ?
                      AND (source_name != ? OR region != ?)
                    """,
                    (source.name, source.region, source.id, source.name, source.region),
                )

    def has_press_release(self, item: PressRelease) -> bool:
        urls = [url for url in (item.url, item.previous_url) if url]
        with self.connect() as conn:
            return any(
                conn.execute("SELECT 1 FROM press_releases WHERE url = ?", (_canonical_url(url),)).fetchone()
                for url in urls
            )

    def add_press_release(self, item: PressRelease) -> int | None:
        item_url = _canonical_url(item.url)
        with self.connect() as conn:
            existing = conn.execute("SELECT id FROM press_releases WHERE url = ?", (item_url,)).fetchone()
            previous = None
            if item.previous_url and _canonical_url(item.previous_url) != item_url:
                # 누리집 개편으로 주소만 바뀐 글(무안 2026-12-27)은 옛 주소 원문을 새 주소로 옮긴다.
                # 새로 넣으면 같은 보도자료 초안이 한 번 더 생기고, 중복 정리는 양쪽 초안이 있으면 건너뛴다.
                previous = conn.execute(
                    "SELECT id FROM press_releases WHERE url = ?",
                    (_canonical_url(item.previous_url),),
                ).fetchone()
            if previous and existing:
                # 옮기기 전에 새 주소로 따로 들어간 원문이 있다(무안 12-29 11:44, 옛 주소 형식을 잘못 잡아 9쌍).
                # 새 쪽 초안을 아무도 손대지 않았을 때만 새 쪽을 지우고 옛 원문을 새 주소로 옮긴다.
                if self._drop_untouched_release(conn, int(existing["id"])):
                    existing = previous
            elif previous:
                existing = previous
            if existing:
                release_id = int(existing["id"])
                conn.execute(
                    """
                    UPDATE press_releases
                    SET source_id = ?, source_name = ?, region = ?, title = ?, url = ?,
                        content = ?, published_at = COALESCE(?, published_at),
                        validation_status = ?, validation_note = ?
                    WHERE id = ?
                    """,
                    (
                        item.source_id,
                        item.source_name,
                        item.region,
                        item.title,
                        item_url,
                        item.content,
                        item.published_at,
                        item.validation_status,
                        item.validation_note,
                        release_id,
                    ),
                )
                self._replace_press_release_assets(conn, release_id, item.assets)
                return None

            # SELECT 후 INSERT 사이에 다른 트랜잭션이 같은 url을 먼저 넣는 경합(특히 PostgreSQL)에
            # 대비해 원자적 upsert로 삽입한다. 경합이 나면 DO NOTHING으로 무시되어 아무 행도 반환되지 않는다.
            insert_sql = """
                INSERT INTO press_releases
                (source_id, source_name, region, title, url, content, published_at, collected_at,
                 validation_status, validation_note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (url) DO NOTHING
                RETURNING id
                """
            cur = conn.execute(
                insert_sql,
                (
                    item.source_id,
                    item.source_name,
                    item.region,
                    item.title,
                    item_url,
                    item.content,
                    item.published_at,
                    item.collected_at,
                    item.validation_status,
                    item.validation_note,
                ),
            )
            row = cur.fetchone()
            if row is None:
                # 다른 트랜잭션이 같은 url을 먼저 저장했다. 새로 추가된 것으로 보지 않는다.
                return None
            release_id = int(row["id"])
            self._replace_press_release_assets(conn, release_id, item.assets)
            return release_id

    def _drop_untouched_release(self, conn: Any, release_id: int) -> bool:
        # 초안에 사람 손이 간 흔적(상태·제목·본문 변경, 내보내기, 수정 이력, 카드뉴스)이 있으면 지우지 않는다.
        draft = conn.execute(
            """
            SELECT id, status, title, body, initial_title, initial_body, exported_at
            FROM article_drafts
            WHERE press_release_id = ?
            """,
            (release_id,),
        ).fetchone()
        if draft:
            draft_id = int(draft["id"])
            touched = (
                draft["status"] != "needs_review"
                or bool(draft["exported_at"])
                or draft["title"] != draft["initial_title"]
                or draft["body"] != draft["initial_body"]
                or conn.execute("SELECT 1 FROM draft_history WHERE draft_id = ? LIMIT 1", (draft_id,)).fetchone()
                or conn.execute("SELECT 1 FROM card_news_sets WHERE draft_id = ? LIMIT 1", (draft_id,)).fetchone()
            )
            if touched:
                return False
            conn.execute("DELETE FROM article_drafts WHERE id = ?", (draft_id,))
        conn.execute("DELETE FROM draft_generation_failures WHERE press_release_id = ?", (release_id,))
        conn.execute("DELETE FROM press_release_assets WHERE press_release_id = ?", (release_id,))
        conn.execute("DELETE FROM press_releases WHERE id = ?", (release_id,))
        return True

    def _replace_press_release_assets(
        self,
        conn: Any,
        press_release_id: int,
        assets: list[PressReleaseAsset],
    ) -> None:
        # 매시 재수집마다 지우고 다시 넣으면 첨부 id가 바뀌어, 열어 둔 화면의 미리보기·다운로드
        # 주소(id 기반)가 404가 된다(2026-12-08 해남 실측). url이 그대로인 첨부는 행을 남기고
        # 바뀐 칸만 고치며, 사라진 첨부만 지우고 새 첨부만 넣는다.
        wanted: dict[str, tuple[object, ...]] = {}
        for index, asset in enumerate(assets):
            if not asset.url:
                continue
            url = _canonical_url(asset.url)
            if url in wanted:
                continue  # 같은 url은 처음 것만 — 예전 ON CONFLICT DO NOTHING과 같은 결과다.
            wanted[url] = (
                asset.asset_type,
                asset.title,
                asset.filename,
                asset.content_type,
                1 if asset.is_image else 0,
                index,
            )
        existing = conn.execute(
            """
            SELECT id, url, asset_type, title, filename, content_type, is_image, sort_order
            FROM press_release_assets
            WHERE press_release_id = ?
            """,
            (press_release_id,),
        ).fetchall()
        stale_ids: list[int] = []
        updates: list[tuple[object, ...]] = []
        for row in existing:
            values = wanted.pop(str(row["url"]), None)
            if values is None:
                stale_ids.append(int(row["id"]))
                continue
            current = (
                row["asset_type"],
                row["title"],
                row["filename"],
                row["content_type"],
                int(row["is_image"]),
                int(row["sort_order"]),
            )
            if current != values:
                updates.append((*values, int(row["id"])))
        if stale_ids:
            placeholders = ",".join("?" for _ in stale_ids)
            conn.execute(f"DELETE FROM press_release_assets WHERE id IN ({placeholders})", tuple(stale_ids))
        if updates:
            conn.executemany(
                """
                UPDATE press_release_assets
                SET asset_type = ?, title = ?, filename = ?, content_type = ?, is_image = ?, sort_order = ?
                WHERE id = ?
                """,
                updates,
            )
        if not wanted:
            return
        now = _now()
        conn.executemany(
            """
            INSERT INTO press_release_assets
            (press_release_id, asset_type, url, title, filename, content_type, is_image, sort_order, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (press_release_id, url) DO NOTHING
            """,
            [
                (press_release_id, asset_type, url, title, filename, content_type, is_image, sort_order, now)
                for url, (asset_type, title, filename, content_type, is_image, sort_order) in wanted.items()
            ],
        )

    def press_release_assets(self, press_release_id: int) -> list[Any]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT *
                FROM press_release_assets
                WHERE press_release_id = ?
                ORDER BY sort_order ASC, id ASC
                """,
                (press_release_id,),
            ).fetchall()

    def image_asset_coverage_since(self, cutoff_iso: str) -> list[Any]:
        # 기관별로 "원문은 들어오는데 사진이 하나도 안 붙는" 상태를 찾기 위한 집계다.
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT pr.source_id AS source_id,
                       pr.source_name AS source_name,
                       COUNT(*) AS release_count,
                       SUM(CASE WHEN img.image_count > 0 THEN 1 ELSE 0 END) AS image_release_count
                FROM press_releases pr
                LEFT JOIN (
                    SELECT press_release_id, COUNT(*) AS image_count
                    FROM press_release_assets
                    WHERE is_image = 1
                    GROUP BY press_release_id
                ) img ON img.press_release_id = pr.id
                WHERE pr.collected_at >= ?
                GROUP BY pr.source_id, pr.source_name
                ORDER BY pr.source_name
                """,
                (cutoff_iso,),
            ).fetchall()

    def get_press_release_asset(self, asset_id: int) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT pra.*, pr.source_id, pr.title AS press_title, pr.url AS press_url
                FROM press_release_assets pra
                JOIN press_releases pr ON pr.id = pra.press_release_id
                WHERE pra.id = ?
                """,
                (asset_id,),
            ).fetchone()

    def press_release_assets_by_ids(self, press_release_ids: list[int]) -> dict[int, list[Any]]:
        if not press_release_ids:
            return {}
        placeholders = ",".join("?" for _ in press_release_ids)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT *
                FROM press_release_assets
                WHERE press_release_id IN ({placeholders})
                ORDER BY press_release_id ASC, sort_order ASC, id ASC
                """,
                tuple(press_release_ids),
            ).fetchall()
        grouped: dict[int, list[Any]] = {}
        for row in rows:
            grouped.setdefault(int(row["press_release_id"]), []).append(row)
        return grouped

    def existing_draft_ids(self, draft_ids: list[int]) -> set[int]:
        """살아 있는 초안 id만 돌려준다.

        원문·초안 보관은 **영업일 3일**인데 카드뉴스는 최신 30개 날짜 폴더를
        남긴다. 그래서 카드가 원본보다 오래 사는 것이 정상 상태이고, 그때
        `기사 전문 보기`가 없는 초안을 가리킨다(2026-08-12 프로덕션 실측).
        존재 확인만 하면 되므로 `get_draft`의 JOIN 대신 id만 한 번에 읽는다.
        """
        if not draft_ids:
            return set()
        placeholders = ",".join("?" for _ in draft_ids)
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT id FROM article_drafts WHERE id IN ({placeholders})",
                tuple(draft_ids),
            ).fetchall()
        return {int(row["id"]) for row in rows}

    def press_release_assets_by_source(self, source_id: str, limit: int = 30) -> list[Any]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT pra.*, pr.title AS press_title, pr.published_at, pr.url AS press_url,
                       ad.id AS draft_id, ad.status AS draft_status, ad.model AS draft_model
                FROM press_release_assets pra
                JOIN press_releases pr ON pr.id = pra.press_release_id
                LEFT JOIN article_drafts ad ON ad.press_release_id = pr.id
                WHERE pr.source_id = ?
                ORDER BY CASE WHEN pr.published_at IS NULL OR TRIM(pr.published_at) = '' THEN 1 ELSE 0 END ASC,
                         pr.published_at DESC,
                         pr.collected_at DESC,
                         pr.id DESC,
                         pra.sort_order ASC,
                         pra.id ASC
                LIMIT ?
                """,
                (source_id, limit),
            ).fetchall()

    def press_release_image_assets(self, limit: int = 2000) -> list[Any]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT *
                FROM press_release_assets
                WHERE is_image = 1
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

    def delete_press_release_assets(self, asset_ids: list[int]) -> int:
        if not asset_ids:
            return 0
        placeholders = ",".join("?" for _ in asset_ids)
        with self.connect() as conn:
            cursor = conn.execute(
                f"DELETE FROM press_release_assets WHERE id IN ({placeholders})",
                tuple(asset_ids),
            )
            return int(getattr(cursor, "rowcount", 0) or 0)

    def get_press_release(self, release_id: int) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT pr.*, ad.id AS draft_id, ad.status AS draft_status, ad.model AS draft_model
                FROM press_releases pr
                LEFT JOIN article_drafts ad ON ad.press_release_id = pr.id
                WHERE pr.id = ?
                """,
                (release_id,),
            ).fetchone()

    def pending_press_releases(self, limit: int) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT pr.*
                FROM press_releases pr
                LEFT JOIN article_drafts ad ON ad.press_release_id = pr.id
                WHERE ad.id IS NULL
                ORDER BY CASE WHEN pr.published_at IS NULL OR TRIM(pr.published_at) = '' THEN 1 ELSE 0 END ASC,
                         pr.published_at DESC,
                         pr.collected_at DESC,
                         pr.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

    def pending_press_releases_ready_for_retry(self, limit: int) -> list[sqlite3.Row]:
        now = _now()
        with self.connect() as conn:
            return conn.execute(
                """
                WITH latest_failure AS (
                    SELECT dgf.*
                    FROM draft_generation_failures dgf
                    JOIN (
                        SELECT press_release_id, MAX(id) AS max_id
                        FROM draft_generation_failures
                        WHERE resolved_at IS NULL
                        GROUP BY press_release_id
                    ) latest ON latest.max_id = dgf.id
                )
                SELECT pr.*
                FROM press_releases pr
                LEFT JOIN article_drafts ad ON ad.press_release_id = pr.id
                LEFT JOIN latest_failure dgf ON dgf.press_release_id = pr.id
                WHERE ad.id IS NULL
                  AND (dgf.id IS NULL OR dgf.next_retry_at <= ?)
                ORDER BY CASE WHEN dgf.id IS NULL THEN 0 ELSE 1 END ASC,
                         CASE WHEN pr.published_at IS NULL OR TRIM(pr.published_at) = '' THEN 1 ELSE 0 END ASC,
                         pr.published_at DESC,
                         pr.collected_at DESC,
                         pr.id DESC
                LIMIT ?
                """,
                (now, limit),
            ).fetchall()

    def record_draft_generation_failure(
        self,
        press_release_id: int,
        failure_kind: str,
        message: str,
        attempted_models: str,
        next_retry_at: str,
    ) -> None:
        now = _now()
        with self.connect() as conn:
            existing = conn.execute(
                """
                SELECT id, attempts
                FROM draft_generation_failures
                WHERE press_release_id = ?
                  AND resolved_at IS NULL
                ORDER BY id DESC
                LIMIT 1
                """,
                (press_release_id,),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE draft_generation_failures
                    SET failure_kind = ?,
                        message = ?,
                        attempted_models = ?,
                        attempts = ?,
                        last_failed_at = ?,
                        next_retry_at = ?
                    WHERE id = ?
                    """,
                    (
                        failure_kind,
                        message[:1000],
                        attempted_models[:300],
                        int(existing["attempts"] or 0) + 1,
                        now,
                        next_retry_at,
                        existing["id"],
                    ),
                )
                return
            conn.execute(
                """
                INSERT INTO draft_generation_failures
                (press_release_id, failure_kind, message, attempted_models,
                 attempts, first_failed_at, last_failed_at, next_retry_at, resolved_at)
                VALUES (?, ?, ?, ?, 1, ?, ?, ?, NULL)
                """,
                (
                    press_release_id,
                    failure_kind,
                    message[:1000],
                    attempted_models[:300],
                    now,
                    now,
                    next_retry_at,
                ),
            )

    def mark_draft_generation_success(self, press_release_id: int) -> None:
        with self.connect() as conn:
            self._resolve_draft_generation_failures(conn, press_release_id)

    def _resolve_draft_generation_failures(self, conn: Any, press_release_id: int) -> None:
        conn.execute(
            """
            UPDATE draft_generation_failures
            SET resolved_at = ?
            WHERE press_release_id = ?
              AND resolved_at IS NULL
            """,
            (_now(), press_release_id),
        )

    def cleanup_stale_draft_generation_failures(self) -> dict[str, int]:
        resolved_at = _now()
        with self.connect() as conn:
            drafted = conn.execute(
                """
                UPDATE draft_generation_failures
                SET resolved_at = ?
                WHERE resolved_at IS NULL
                  AND EXISTS (
                      SELECT 1
                      FROM article_drafts ad
                      WHERE ad.press_release_id = draft_generation_failures.press_release_id
                  )
                """,
                (resolved_at,),
            ).rowcount
            duplicates = conn.execute(
                """
                UPDATE draft_generation_failures
                SET resolved_at = ?
                WHERE resolved_at IS NULL
                  AND id NOT IN (
                      SELECT max_id
                      FROM (
                          SELECT press_release_id, MAX(id) AS max_id
                          FROM draft_generation_failures
                          WHERE resolved_at IS NULL
                          GROUP BY press_release_id
                      ) latest
                  )
                """,
                (resolved_at,),
            ).rowcount
        return {"drafted_resolved": int(drafted or 0), "duplicate_resolved": int(duplicates or 0)}

    def draft_generation_failure_summary(self, limit: int = 5) -> dict[str, object]:
        now = _now()
        with self.connect() as conn:
            summary = conn.execute(
                """
                WITH latest_failure AS (
                    SELECT dgf.*
                    FROM draft_generation_failures dgf
                    JOIN (
                        SELECT press_release_id, MAX(id) AS max_id
                        FROM draft_generation_failures
                        WHERE resolved_at IS NULL
                        GROUP BY press_release_id
                    ) latest ON latest.max_id = dgf.id
                ),
                pending_failure AS (
                    SELECT dgf.*
                    FROM latest_failure dgf
                    LEFT JOIN article_drafts ad ON ad.press_release_id = dgf.press_release_id
                    WHERE ad.id IS NULL
                )
                SELECT
                    COUNT(*) AS total_count,
                    SUM(CASE WHEN next_retry_at <= ? THEN 1 ELSE 0 END) AS due_count,
                    MIN(next_retry_at) AS next_retry_at,
                    MIN(first_failed_at) AS first_failed_at
                FROM pending_failure
                """,
                (now,),
            ).fetchone()
            by_kind = conn.execute(
                """
                WITH latest_failure AS (
                    SELECT dgf.*
                    FROM draft_generation_failures dgf
                    JOIN (
                        SELECT press_release_id, MAX(id) AS max_id
                        FROM draft_generation_failures
                        WHERE resolved_at IS NULL
                        GROUP BY press_release_id
                    ) latest ON latest.max_id = dgf.id
                )
                SELECT dgf.failure_kind, COUNT(*) AS count
                FROM latest_failure dgf
                LEFT JOIN article_drafts ad ON ad.press_release_id = dgf.press_release_id
                WHERE ad.id IS NULL
                GROUP BY dgf.failure_kind
                ORDER BY count DESC, failure_kind ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            latest = conn.execute(
                """
                WITH latest_failure AS (
                    SELECT dgf.*
                    FROM draft_generation_failures dgf
                    JOIN (
                        SELECT press_release_id, MAX(id) AS max_id
                        FROM draft_generation_failures
                        WHERE resolved_at IS NULL
                        GROUP BY press_release_id
                    ) latest ON latest.max_id = dgf.id
                )
                SELECT dgf.*, pr.title, pr.source_name
                FROM latest_failure dgf
                JOIN press_releases pr ON pr.id = dgf.press_release_id
                LEFT JOIN article_drafts ad ON ad.press_release_id = dgf.press_release_id
                WHERE ad.id IS NULL
                ORDER BY dgf.last_failed_at DESC, dgf.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return {
            "total": int(summary["total_count"] or 0) if summary else 0,
            "due": int(summary["due_count"] or 0) if summary else 0,
            "next_retry_at": str(summary["next_retry_at"] or "") if summary else "",
            "oldest_first_failed_at": str(summary["first_failed_at"] or "") if summary else "",
            "by_kind": [
                {"kind": str(row["failure_kind"]), "count": int(row["count"])}
                for row in by_kind
            ],
            "latest": [
                {
                    "press_release_id": int(row["press_release_id"]),
                    "title": str(row["title"]),
                    "source_name": str(row["source_name"]),
                    "failure_kind": str(row["failure_kind"]),
                    "attempts": int(row["attempts"] or 0),
                    "next_retry_at": str(row["next_retry_at"]),
                }
                for row in latest
            ],
        }

    def pending_press_releases_for_date(
        self,
        published_date: str,
        limit: int,
        *,
        oldest_first: bool = False,
    ) -> list[sqlite3.Row]:
        direction = "ASC" if oldest_first else "DESC"
        with self.connect() as conn:
            return conn.execute(
                f"""
                SELECT pr.*
                FROM press_releases pr
                LEFT JOIN article_drafts ad ON ad.press_release_id = pr.id
                WHERE ad.id IS NULL
                  AND pr.published_at LIKE ?
                ORDER BY pr.published_at {direction},
                         pr.collected_at {direction},
                         pr.id {direction}
                LIMIT ?
                """,
                (f"{published_date}%", limit),
            ).fetchall()

    def count_pending_press_releases_for_date(self, published_date: str) -> int:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS count
                FROM press_releases pr
                LEFT JOIN article_drafts ad ON ad.press_release_id = pr.id
                WHERE ad.id IS NULL
                  AND pr.published_at LIKE ?
                """,
                (f"{published_date}%",),
            ).fetchone()
        return int(row["count"])

    def has_pending_press_release(self) -> bool:
        """초안이 없는 원문이 하나라도 있는가 — 헬스체크용 가벼운 존재 확인.

        pending_press_release_summary는 날짜·기관별 집계까지 쿼리 5개를 돌려, 상세 헬스체크가
        부를 때마다 쓰기엔 무겁다.
        """
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT 1 AS found
                FROM press_releases pr
                LEFT JOIN article_drafts ad ON ad.press_release_id = pr.id
                WHERE ad.id IS NULL
                LIMIT 1
                """
            ).fetchone()
        return row is not None

    def pending_press_release_summary(self, limit: int = 5) -> dict[str, object]:
        published_date_expr = _published_date_expr("pr.published_at")
        with self.connect() as conn:
            total = conn.execute(
                """
                SELECT COUNT(*) AS count
                FROM press_releases pr
                LEFT JOIN article_drafts ad ON ad.press_release_id = pr.id
                WHERE ad.id IS NULL
                """
            ).fetchone()["count"]
            by_date = conn.execute(
                f"""
                SELECT
                    CASE
                        WHEN {published_date_expr} = '' THEN '게시일 없음'
                        ELSE {published_date_expr}
                    END AS published_date,
                    COUNT(*) AS count
                FROM press_releases pr
                LEFT JOIN article_drafts ad ON ad.press_release_id = pr.id
                WHERE ad.id IS NULL
                GROUP BY
                    CASE
                        WHEN {published_date_expr} = '' THEN '게시일 없음'
                        ELSE {published_date_expr}
                    END
                ORDER BY published_date DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            by_source = conn.execute(
                """
                SELECT pr.source_id, pr.source_name, COUNT(*) AS count
                FROM press_releases pr
                LEFT JOIN article_drafts ad ON ad.press_release_id = pr.id
                WHERE ad.id IS NULL
                GROUP BY pr.source_id, pr.source_name
                ORDER BY count DESC, pr.source_name ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            latest = conn.execute(
                f"""
                SELECT pr.published_at
                FROM press_releases pr
                LEFT JOIN article_drafts ad ON ad.press_release_id = pr.id
                WHERE ad.id IS NULL
                  AND {published_date_expr} != ''
                ORDER BY {published_date_expr} DESC, pr.collected_at DESC, pr.id DESC
                LIMIT 1
                """
            ).fetchone()
            oldest = conn.execute(
                f"""
                SELECT pr.published_at
                FROM press_releases pr
                LEFT JOIN article_drafts ad ON ad.press_release_id = pr.id
                WHERE ad.id IS NULL
                  AND {published_date_expr} != ''
                ORDER BY {published_date_expr} ASC, pr.collected_at ASC, pr.id ASC
                LIMIT 1
                """
            ).fetchone()
        return {
            "total": int(total),
            "by_date": [
                {"date": str(row["published_date"]), "count": int(row["count"])}
                for row in by_date
            ],
            "by_source": [
                {
                    "source_id": str(row["source_id"]),
                    "source_name": str(row["source_name"]),
                    "count": int(row["count"]),
                }
                for row in by_source
            ],
            "latest_published_at": str(latest["published_at"]) if latest else None,
            "oldest_published_at": str(oldest["published_at"]) if oldest else None,
        }

    def delete_press_releases_before(self, cutoff_date: str) -> dict[str, int]:
        published_date_expr = _published_date_expr("published_at")
        press_where = f"TRIM(COALESCE(published_at, '')) != '' AND {published_date_expr} < ?"
        joined_where = f"TRIM(COALESCE(pr.published_at, '')) != '' AND {_published_date_expr('pr.published_at')} < ?"
        with self.connect() as conn:
            press_count = int(
                conn.execute(
                    f"SELECT COUNT(*) AS count FROM press_releases WHERE {press_where}",
                    (cutoff_date,),
                ).fetchone()["count"]
            )
            draft_count = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*) AS count
                    FROM article_drafts ad
                    JOIN press_releases pr ON pr.id = ad.press_release_id
                    WHERE {joined_where}
                    """,
                    (cutoff_date,),
                ).fetchone()["count"]
            )
            history_count = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*) AS count
                    FROM draft_history dh
                    JOIN article_drafts ad ON ad.id = dh.draft_id
                    JOIN press_releases pr ON pr.id = ad.press_release_id
                    WHERE {joined_where}
                    """,
                    (cutoff_date,),
                ).fetchone()["count"]
            )
            if press_count <= 0:
                return {"press_releases": 0, "drafts": 0, "draft_history": 0}
            conn.execute(
                f"""
                DELETE FROM draft_generation_failures
                WHERE press_release_id IN (
                    SELECT id
                    FROM press_releases
                    WHERE {press_where}
                )
                """,
                (cutoff_date,),
            )
            conn.execute(
                f"""
                DELETE FROM draft_history
                WHERE draft_id IN (
                    SELECT ad.id
                    FROM article_drafts ad
                    JOIN press_releases pr ON pr.id = ad.press_release_id
                    WHERE {joined_where}
                )
                """,
                (cutoff_date,),
            )
            conn.execute(
                f"""
                DELETE FROM article_drafts
                WHERE press_release_id IN (
                    SELECT id
                    FROM press_releases
                    WHERE {press_where}
                )
                """,
                (cutoff_date,),
            )
            conn.execute(
                f"DELETE FROM press_releases WHERE {press_where}",
                (cutoff_date,),
            )
        return {"press_releases": press_count, "drafts": draft_count, "draft_history": history_count}

    def add_article_draft(self, draft: ArticleDraft) -> int:
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT id FROM article_drafts WHERE press_release_id = ?",
                (draft.press_release_id,),
            ).fetchone()
            if existing:
                self._resolve_draft_generation_failures(conn, draft.press_release_id)
                return int(existing["id"])
            if self.is_postgres:
                insert_sql = """
                INSERT INTO article_drafts
                (press_release_id, title, body, review_note, model, created_at,
                 initial_title, initial_body, initial_review_note, initial_model)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (press_release_id) DO NOTHING
                RETURNING id
                """
            else:
                insert_sql = """
                INSERT OR IGNORE INTO article_drafts
                (press_release_id, title, body, review_note, model, created_at,
                 initial_title, initial_body, initial_review_note, initial_model)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """
            cur = conn.execute(
                insert_sql,
                (
                    draft.press_release_id,
                    draft.title,
                    draft.body,
                    draft.review_note,
                    draft.model,
                    draft.created_at,
                    draft.title,
                    draft.body,
                    draft.review_note,
                    draft.model,
                ),
            )
            if self.is_postgres:
                row = cur.fetchone()
                if row:
                    self._resolve_draft_generation_failures(conn, draft.press_release_id)
                    return int(row["id"])
                existing = conn.execute(
                    "SELECT id FROM article_drafts WHERE press_release_id = ?",
                    (draft.press_release_id,),
                ).fetchone()
                if existing:
                    self._resolve_draft_generation_failures(conn, draft.press_release_id)
                return int(existing["id"]) if existing else 0
            if cur.lastrowid:
                self._resolve_draft_generation_failures(conn, draft.press_release_id)
                return int(cur.lastrowid)
            existing = conn.execute(
                "SELECT id FROM article_drafts WHERE press_release_id = ?",
                (draft.press_release_id,),
            ).fetchone()
            if existing:
                self._resolve_draft_generation_failures(conn, draft.press_release_id)
            return int(existing["id"]) if existing else 0

    def counts(self) -> dict[str, int]:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM press_releases) AS releases,
                    COUNT(*) AS drafts,
                    SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS today_drafts,
                    SUM(CASE WHEN status = 'approved' THEN 1 ELSE 0 END) AS approved,
                    SUM(CASE WHEN status = 'needs_review' THEN 1 ELSE 0 END) AS needs_review
                FROM article_drafts
                """,
                (kst_today_start_utc_iso(),),
            ).fetchone()
        return {
            "press_releases": int(row["releases"] or 0),
            "drafts": int(row["drafts"] or 0),
            "today_drafts": int(row["today_drafts"] or 0),
            "approved": int(row["approved"] or 0),
            "needs_review": int(row["needs_review"] or 0),
        }

    def press_releases(self, limit: int = 50) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT pr.*, ad.id AS draft_id, ad.status AS draft_status, ad.model AS draft_model,
                       (
                         SELECT COUNT(*)
                         FROM press_release_assets pra
                         WHERE pra.press_release_id = pr.id
                       ) AS asset_count
                FROM press_releases pr
                LEFT JOIN article_drafts ad ON ad.press_release_id = pr.id
                ORDER BY CASE WHEN pr.published_at IS NULL OR TRIM(pr.published_at) = '' THEN 1 ELSE 0 END ASC,
                         pr.published_at DESC,
                         pr.collected_at DESC,
                         pr.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

    def press_releases_by_source(self, source_id: str, limit: int = 50) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT pr.*, ad.id AS draft_id, ad.status AS draft_status, ad.model AS draft_model,
                       (
                         SELECT COUNT(*)
                         FROM press_release_assets pra
                         WHERE pra.press_release_id = pr.id
                       ) AS asset_count
                FROM press_releases pr
                LEFT JOIN article_drafts ad ON ad.press_release_id = pr.id
                WHERE pr.source_id = ?
                ORDER BY CASE WHEN pr.published_at IS NULL OR TRIM(pr.published_at) = '' THEN 1 ELSE 0 END ASC,
                         pr.published_at DESC,
                         pr.collected_at DESC,
                         pr.id DESC
                LIMIT ?
                """,
                (source_id, limit),
            ).fetchall()

    def press_releases_missing_published_at(self, source_id: str, limit: int = 20) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT id, source_id, source_name, title, url, published_at
                FROM press_releases
                WHERE source_id = ?
                  AND (published_at IS NULL OR TRIM(published_at) = '')
                ORDER BY id DESC
                LIMIT ?
                """,
                (source_id, limit),
            ).fetchall()

    def update_press_release_published_at(self, release_id: int, published_at: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE press_releases SET published_at = ? WHERE id = ?",
                (published_at, release_id),
            )

    def recent_drafts(self, limit: int) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT ad.*, pr.source_name, pr.url
                FROM article_drafts ad
                JOIN press_releases pr ON pr.id = ad.press_release_id
                ORDER BY COALESCE(ad.updated_at, ad.created_at) DESC,
                         ad.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

    def drafts(self, status: str | None = None, limit: int = 50) -> list[sqlite3.Row]:
        query = """
                SELECT ad.*, pr.source_id, pr.source_name, pr.region, pr.url, pr.content AS original_content,
                   pr.title AS original_title, pr.published_at,
                   pr.validation_status, pr.validation_note
            FROM article_drafts ad
            JOIN press_releases pr ON pr.id = ad.press_release_id
        """
        params: tuple[object, ...]
        if status:
            query += " WHERE ad.status = ?"
            params = (status, limit)
        else:
            params = (limit,)
        query += " ORDER BY COALESCE(ad.updated_at, ad.created_at) DESC, ad.id DESC LIMIT ?"
        with self.connect() as conn:
            return conn.execute(query, params).fetchall()

    def next_review_draft_id(self, current_id: int | None = None) -> int | None:
        # 목록 순서(최근 수정·생성 순)에서 지금 기사 바로 다음 검수 대기 기사. 끝이면 맨 앞으로 돌아간다.
        # 예전엔 "지금 것 뺀 가장 최신"이라 두 기사 사이만 오갔고, 본문까지 1000행을 읽었다(2026-12-30).
        with self.connect() as conn:
            if current_id is not None:
                current = conn.execute(
                    "SELECT COALESCE(updated_at, created_at) AS sort_at FROM article_drafts WHERE id = ?",
                    (current_id,),
                ).fetchone()
                if current is not None and current["sort_at"] is not None:
                    row = conn.execute(
                        """
                        SELECT id FROM article_drafts
                        WHERE status = 'needs_review'
                          AND (COALESCE(updated_at, created_at) < ?
                               OR (COALESCE(updated_at, created_at) = ? AND id < ?))
                        ORDER BY COALESCE(updated_at, created_at) DESC, id DESC
                        LIMIT 1
                        """,
                        (current["sort_at"], current["sort_at"], current_id),
                    ).fetchone()
                    if row is not None:
                        return int(row["id"])
            row = conn.execute(
                """
                SELECT id FROM article_drafts
                WHERE status = 'needs_review' AND id <> ?
                ORDER BY COALESCE(updated_at, created_at) DESC, id DESC
                LIMIT 1
                """,
                (current_id if current_id is not None else -1,),
            ).fetchone()
            return int(row["id"]) if row is not None else None

    def drafts_by_source(
        self,
        source_id: str,
        status: str | None = None,
        limit: int = 50,
    ) -> list[sqlite3.Row]:
        query = """
                SELECT ad.*, pr.source_id, pr.source_name, pr.region, pr.url, pr.content AS original_content,
                   pr.title AS original_title, pr.published_at,
                   pr.validation_status, pr.validation_note
            FROM article_drafts ad
            JOIN press_releases pr ON pr.id = ad.press_release_id
            WHERE pr.source_id = ?
        """
        params: tuple[object, ...]
        if status:
            query += " AND ad.status = ?"
            params = (source_id, status, limit)
        else:
            params = (source_id, limit)
        query += " ORDER BY COALESCE(ad.updated_at, ad.created_at) DESC, ad.id DESC LIMIT ?"
        with self.connect() as conn:
            return conn.execute(query, params).fetchall()

    def get_draft(self, draft_id: int) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT ad.*, pr.source_id, pr.source_name, pr.region, pr.url,
                       pr.title AS original_title, pr.content AS original_content,
                       pr.published_at, pr.collected_at,
                       pr.validation_status, pr.validation_note
                FROM article_drafts ad
                JOIN press_releases pr ON pr.id = ad.press_release_id
                WHERE ad.id = ?
                """,
                (draft_id,),
            ).fetchone()

    def update_draft(
        self,
        draft_id: int,
        title: str,
        body: str,
        review_note: str,
        status: str,
        model: str | None = None,
        change_type: str = "manual",
    ) -> None:
        with self.connect() as conn:
            previous = conn.execute("SELECT * FROM article_drafts WHERE id = ?", (draft_id,)).fetchone()
            if previous and _draft_changed(previous, title, body, review_note, status, model):
                self._record_draft_history(conn, previous, change_type)
            if model is None:
                conn.execute(
                    """
                    UPDATE article_drafts
                    SET title = ?, body = ?, review_note = ?, status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (title, body, review_note, status, _now(), draft_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE article_drafts
                    SET title = ?, body = ?, review_note = ?, status = ?, model = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (title, body, review_note, status, model, _now(), draft_id),
                )

    def restore_initial_draft(self, draft_id: int, status: str) -> None:
        with self.connect() as conn:
            previous = conn.execute("SELECT * FROM article_drafts WHERE id = ?", (draft_id,)).fetchone()
            if previous:
                self._record_draft_history(conn, previous, "restore_initial")
            conn.execute(
                """
                UPDATE article_drafts
                SET title = COALESCE(initial_title, title),
                    body = COALESCE(initial_body, body),
                    review_note = COALESCE(initial_review_note, review_note),
                    model = COALESCE(initial_model, model),
                    status = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (status, _now(), draft_id),
            )

    def set_draft_status(self, draft_id: int, status: str) -> None:
        with self.connect() as conn:
            previous = conn.execute("SELECT * FROM article_drafts WHERE id = ?", (draft_id,)).fetchone()
            if previous and previous["status"] != status:
                self._record_draft_history(conn, previous, "status")
            conn.execute(
                "UPDATE article_drafts SET status = ?, updated_at = ? WHERE id = ?",
                (status, _now(), draft_id),
            )

    def approved_drafts(self, limit: int | None = None, unexported_only: bool = False) -> list[sqlite3.Row]:
        limit_clause = "" if limit is None else "LIMIT ?"
        params: tuple[object, ...] = () if limit is None else (limit,)
        where = "WHERE ad.status = 'approved'"
        if unexported_only:
            where += " AND ad.exported_at IS NULL"
        with self.connect() as conn:
            return conn.execute(
                f"""
                SELECT ad.*, COALESCE(ad.updated_at, ad.created_at) AS approved_time,
                       pr.source_name, pr.region, pr.url, pr.title AS original_title, pr.published_at
                FROM article_drafts ad
                JOIN press_releases pr ON pr.id = ad.press_release_id
                {where}
                ORDER BY COALESCE(ad.updated_at, ad.created_at) DESC, ad.id DESC
                {limit_clause}
                """,
                params,
            ).fetchall()

    def mark_exported(self, draft_ids: list[int]) -> None:
        if not draft_ids:
            return
        placeholders = ",".join("?" for _ in draft_ids)
        with self.connect() as conn:
            conn.execute(
                f"UPDATE article_drafts SET exported_at = ? WHERE id IN ({placeholders})",
                (_now(), *draft_ids),
            )

    def draft_history(self, draft_id: int, limit: int = 20) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT *
                FROM draft_history
                WHERE draft_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (draft_id, limit),
            ).fetchall()

    def get_draft_history_item(self, draft_id: int, history_id: int) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT *
                FROM draft_history
                WHERE draft_id = ? AND id = ?
                """,
                (draft_id, history_id),
            ).fetchone()

    def record_source_collection_status(
        self,
        source_id: str,
        source_name: str,
        status: str,
        message: str,
        failure_stage: str = "",
        failure_reason: str = "",
        releases_found: int = 0,
        inserted_count: int = 0,
        repaired_dates: int = 0,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO source_collection_runs
                (source_id, source_name, status, message, failure_stage, failure_reason,
                 releases_found, inserted_count, repaired_dates, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_id,
                    source_name,
                    status,
                    message,
                    failure_stage,
                    failure_reason,
                    max(0, releases_found),
                    max(0, inserted_count),
                    max(0, repaired_dates),
                    _now(),
                ),
            )

    def latest_source_collection_statuses(self) -> dict[str, sqlite3.Row]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT scr.*
                FROM source_collection_runs scr
                JOIN (
                    SELECT source_id, MAX(id) AS max_id
                    FROM source_collection_runs
                    GROUP BY source_id
                ) latest ON latest.max_id = scr.id
                """
            ).fetchall()
        return {str(row["source_id"]): row for row in rows}

    def record_visitor_access(
        self,
        masked_ip: str,
        method: str,
        path: str,
        endpoint: str,
        status_code: int,
        user_agent: str,
        visited_at: str | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO visitor_access_logs
                (masked_ip, method, path, endpoint, status_code, user_agent, visited_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    masked_ip,
                    method[:12],
                    path[:300],
                    endpoint[:80],
                    int(status_code or 0),
                    user_agent[:80],
                    visited_at or _now(),
                ),
            )

    def visitor_access_logs_since(self, cutoff_iso: str, limit: int = 2000) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT *
                FROM visitor_access_logs
                WHERE visited_at >= ?
                ORDER BY visited_at DESC, id DESC
                LIMIT ?
                """,
                (cutoff_iso, limit),
            ).fetchall()

    def save_card_news_set(
        self,
        *,
        draft_id: int,
        press_release_id: int,
        publish_date: str,
        cover: str,
        cards: list,
        tags: list[str],
        source_label: str,
        image_count: int,
        copy_model: str = "",
    ) -> int:
        """카드뉴스 세트를 저장한다. 같은 초안을 다시 만들면 덮어쓴다(재생성 지원)."""
        now = _now()
        cards_json = json.dumps(cards, ensure_ascii=False)
        tags_json = json.dumps(tags, ensure_ascii=False)
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT id FROM card_news_sets WHERE draft_id = ?", (draft_id,)
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE card_news_sets
                    SET publish_date = ?, cover = ?, cards = ?, tags = ?, source_label = ?,
                        copy_model = ?, image_count = ?, updated_at = ?, status = 'draft',
                        published_at = ''
                    WHERE id = ?
                    """,
                    (
                        publish_date,
                        cover,
                        cards_json,
                        tags_json,
                        source_label,
                        copy_model,
                        image_count,
                        now,
                        existing["id"],
                    ),
                )
                return int(existing["id"])
            insert_sql = """
                INSERT INTO card_news_sets
                (draft_id, press_release_id, publish_date, cover, cards, tags, source_label,
                 copy_model, image_count, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?)
            """
            params = (
                draft_id,
                press_release_id,
                publish_date,
                cover,
                cards_json,
                tags_json,
                source_label,
                copy_model,
                image_count,
                now,
                now,
            )
            if self.is_postgres:
                row = conn.execute(insert_sql + " RETURNING id", params).fetchone()
                return int(row["id"]) if row else 0
            cur = conn.execute(insert_sql, params)
            return int(cur.lastrowid or 0)

    def card_news_set(self, set_id: int):
        with self.connect() as conn:
            return conn.execute("SELECT * FROM card_news_sets WHERE id = ?", (set_id,)).fetchone()

    def card_news_set_by_draft(self, draft_id: int):
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM card_news_sets WHERE draft_id = ?", (draft_id,)
            ).fetchone()

    def card_news_sets_for_date(self, publish_date: str, status: str | None = None) -> list:
        sql = "SELECT * FROM card_news_sets WHERE publish_date = ?"
        params: list[object] = [publish_date]
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY id ASC"
        with self.connect() as conn:
            return conn.execute(sql, tuple(params)).fetchall()

    def card_news_published_dates(self, limit: int = 30) -> list[str]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT publish_date
                FROM card_news_sets
                WHERE status = 'published'
                ORDER BY publish_date DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [str(row["publish_date"]) for row in rows]

    def update_card_news_copy(self, set_id: int, cover: str, cards: list) -> None:
        """사람이 손질한 문안을 저장한다. AI 재생성 말고 한 글자만 고치고 싶을 때 쓴다.

        image_count는 건드리지 않는다 — 여기서는 몇 장이 그려질지 알 수 없다.
        실제로 그리는 쪽(set_card_news_image_count)이 적는다. 전에는 폐기된
        공식(len(cards)+1)으로 틀린 값을 덮어썼다(2026-08-10 검토에서 적발).
        """
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE card_news_sets
                SET cover = ?, cards = ?, updated_at = ?,
                    status = 'draft', published_at = ''
                WHERE id = ?
                """,
                (cover, json.dumps(cards, ensure_ascii=False), _now(), set_id),
            )

    def set_card_news_image_count(self, set_id: int, image_count: int) -> None:
        """실제로 그린 장수를 적는다. 그림을 쓴 쪽만 이 값을 안다."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE card_news_sets SET image_count = ?, updated_at = ? WHERE id = ?",
                (image_count, _now(), set_id),
            )

    def set_card_news_status(self, set_id: int, status: str) -> None:
        now = _now()
        published_at = now if status == "published" else ""
        with self.connect() as conn:
            conn.execute(
                "UPDATE card_news_sets SET status = ?, published_at = ?, updated_at = ? WHERE id = ?",
                (status, published_at, now, set_id),
            )

    def delete_card_news_set(self, set_id: int) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM card_news_sets WHERE id = ?", (set_id,))

    def delete_card_news_sets_for_date(self, publish_date: str) -> int:
        """그 날짜 세트를 통째로 지운다 — 보관 정리가 그림과 행을 함께 걷게 한다."""
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM card_news_sets WHERE publish_date = ?", (publish_date,))
            return int(cur.rowcount or 0)

    def recent_source_run_statuses(self, per_source: int = 50) -> list:
        """소스별 **최근 몇 건만** 돌려준다 — 연속 실패 판정에 필요한 전부다.

        쓰는 쪽(`_consecutive_failure_counts`)은 소스별로 첫 성공에서 멈추고
        판정 문턱이 3회다. 다만 그 **횟수 자체가 화면 문구("연속 실패 N회")와
        복구 우선순위 정렬에도 쓰인다** — 상한이 낮으면 3일 죽은 곳과 10시간 죽은
        곳이 같은 값으로 붙어 어디를 먼저 고칠지가 흐려진다(2026-08-11 지적).
        매시 수집이므로 50이면 이틀치다. 27개 × 50 = 1350행이라 전송량은 여전히
        무시할 만하다.

        그런데 종전에는 네 곳이 각자 `ORDER BY source_id, id DESC`로
        **전량**을 가져왔다(WHERE도 LIMIT도 없이). 이 테이블은 활성 27개 × 매시라
        하루 650건 넘게 늘고 **지우는 코드가 어디에도 없어** 계속 자란다 —
        그중 하나는 공개 첫 화면이 매 요청마다 부른다. 무료 DB 전송량이 이미
        한도를 넘긴 서비스에서 이 조합은 그대로 비용이다(2026-08-11 감사).
        """
        # checked_at은 연속 실패가 언제부터인지 보려고 함께 준다 — 일시 장애가 6시간 넘게 이어지면 미복구로 올린다
        # (docs/01-plan/features/long-transient-failure-alert.plan.md).
        sql = """
            SELECT source_id, status, checked_at
            FROM (
                SELECT source_id, status, checked_at, id,
                       ROW_NUMBER() OVER (PARTITION BY source_id ORDER BY id DESC) AS rn
                FROM source_collection_runs
            ) ranked
            WHERE rn <= ?
            ORDER BY source_id, id DESC
        """
        with self.connect() as conn:
            return conn.execute(sql, (per_source,)).fetchall()

    def prune_visitor_access_logs(self, cutoff_iso: str) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS count FROM visitor_access_logs WHERE visited_at < ?",
                (cutoff_iso,),
            ).fetchone()
            conn.execute("DELETE FROM visitor_access_logs WHERE visited_at < ?", (cutoff_iso,))
        return int(row["count"] or 0)

    def delete_visitor_access_logs_by_ip_prefixes(self, prefixes: tuple[str, ...]) -> int:
        # 마스킹 IP가 주어진 접두사로 시작하는 기록만 지운다(프록시 엣지 IP 정리용).
        if not prefixes:
            return 0
        clause = " OR ".join(["masked_ip LIKE ?"] * len(prefixes))
        params = tuple(f"{prefix}%" for prefix in prefixes)
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS count FROM visitor_access_logs WHERE {clause}",
                params,
            ).fetchone()
            conn.execute(f"DELETE FROM visitor_access_logs WHERE {clause}", params)
        return int(row["count"] or 0)

    def record_operation_event(
        self,
        event_type: str,
        *,
        actor: str = "",
        masked_ip: str = "",
        target: str = "",
        detail: str = "",
        created_at: str | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO operation_events
                (event_type, actor, masked_ip, target, detail, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    event_type[:80],
                    actor[:80],
                    masked_ip[:80],
                    target[:200],
                    detail[:1000],
                    created_at or _now(),
                ),
            )

    def operation_events(self, limit: int = 20) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT *
                FROM operation_events
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

    def prune_operation_events(self, cutoff_iso: str) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS count FROM operation_events WHERE created_at < ?",
                (cutoff_iso,),
            ).fetchone()
            conn.execute("DELETE FROM operation_events WHERE created_at < ?", (cutoff_iso,))
        return int(row["count"] or 0)

    def prune_source_collection_runs(self, keep_per_source: int) -> int:
        """소스별 최근 `keep_per_source`건만 남기고 나머지를 지운다.

        이 테이블은 활성 27곳 × 매시라 하루 650건씩 무한히 커지는데 지우는 코드가
        없었다. 크기 자체를 묶지 않으면, 이 테이블을 무심코 전량 당기는 쿼리가 하나만
        생겨도 요청마다 인출량이 커져 Supabase egress가 눈덩이처럼 는다(2026-08-12
        사건의 뿌리). 나이가 아니라 소스별 건수로 하드 바운드한다 — 연속 실패 판정과
        최근 상태 조회가 소스별 최근 몇십 건만 보므로, 넉넉히 남겨도 안전하다.
        """
        if keep_per_source <= 0:
            return 0
        with self.connect() as conn:
            cursor = conn.execute(
                """
                DELETE FROM source_collection_runs
                WHERE id NOT IN (
                    SELECT id FROM (
                        SELECT id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY source_id ORDER BY id DESC
                               ) AS rn
                        FROM source_collection_runs
                    ) ranked
                    WHERE rn <= ?
                )
                """,
                (keep_per_source,),
            )
            return int(cursor.rowcount or 0)

    def table_row_counts(self, tables: list[str]) -> dict[str, int]:
        """감시할 테이블들의 행 수. **커지는 테이블이 egress 사건의 선행 지표**라,
        유지보수가 이 값을 주기적으로 재서 임계를 넘으면 경보한다(2026-08-12 ③).

        테이블명은 코드가 정하는 화이트리스트만 받는다 — 외부 입력을 SQL에 넣지 않는다.
        """
        counts: dict[str, int] = {}
        allowed = {name for name in tables if name in _COUNTABLE_TABLES}
        with self.connect() as conn:
            for name in sorted(allowed):
                row = conn.execute(f"SELECT COUNT(*) AS count FROM {name}").fetchone()
                counts[name] = int(row["count"] or 0)
        return counts

    def _record_draft_history(self, conn: sqlite3.Connection, row: sqlite3.Row, change_type: str) -> None:
        conn.execute(
            """
            INSERT INTO draft_history
            (draft_id, title, body, review_note, status, model, change_type, changed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["id"],
                row["title"],
                row["body"],
                row["review_note"],
                row["status"],
                row["model"],
                change_type,
                _now(),
            ),
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _published_date_expr(column: str) -> str:
    return f"REPLACE(REPLACE(SUBSTR(TRIM(COALESCE({column}, '')), 1, 10), '.', '-'), '/', '-')"


def _draft_changed(
    previous: sqlite3.Row,
    title: str,
    body: str,
    review_note: str,
    status: str,
    model: str | None,
) -> bool:
    next_model = previous["model"] if model is None else model
    return any(
        (
            previous["title"] != title,
            previous["body"] != body,
            previous["review_note"] != review_note,
            previous["status"] != status,
            previous["model"] != next_model,
        )
    )


def _strip_leading_body_title(body: str | None, title: str | None) -> str | None:
    if not body:
        return body
    title_key = _compare_key(title or "")
    lines = body.splitlines()
    stripped: list[str] = []
    skipping = True

    for line in lines:
        text = line.strip()
        cleaned = _strip_news_brief_prefix(text)
        cleaned = cleaned.removeprefix("제목:").strip()
        cleaned = _strip_news_brief_prefix(cleaned)
        is_title = title_key and _compare_key(cleaned) == title_key
        is_label = cleaned in {"본문", "본문:", "제목", "제목:"}
        if skipping and (not text or is_title or is_label):
            continue
        skipping = False
        stripped.append(line)

    return "\n".join(stripped).strip() or body


def _strip_news_brief_prefix(text: str) -> str:
    return text.removeprefix("[뉴스 단신]").strip()


def kst_today_start_utc_iso() -> str:
    # 대시보드 "오늘 새 초안" 기준 — 한국 자정을 created_at 저장 형식(UTC isoformat)으로 바꾼다(2026-12-30).
    kst = timezone(timedelta(hours=9))
    start = datetime.now(kst).replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).isoformat()


def _compare_key(text: str) -> str:
    return "".join(ch for ch in text.casefold() if ch.isalnum())
