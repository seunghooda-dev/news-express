import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import httpx

from news_summary.collectors import CollectionError
from news_summary.models import ArticleDraft, PressRelease, PressReleaseAsset, Source
from news_summary.scheduler import (
    AUTO_BACKUP_VERIFY_STATUS_KEY,
    AUTO_COLLECTION_ANOMALY_STATUS_KEY,
    DEFAULT_AUTO_COLLECT_LIMIT,
    AUTO_DAILY_REPORT_KEY,
    AUTO_OPERATIONS_SUMMARY_STATUS_KEY,
    AUTO_QUEUE_DRAIN_STATUS_KEY,
    AutoCollector,
    build_auto_collector_from_env,
    _collection_anomaly_snapshot,
    _next_hourly_run_at,
    _should_run_startup_catchup,
    _wait_seconds_until,
)
from news_summary.service import (
    collect_enabled_sources,
    collection_retention_cutoff_date,
    draft_pending_releases,
    draft_pending_releases_for_date,
    gemini_cooldown_message,
    gemini_cooldown_until,
    prune_decorative_press_release_assets,
    repair_missing_published_dates,
    retention_holidays,
)
from news_summary.storage import Store
from news_summary.writer import GeminiDraftError


def test_draft_pending_releases_keeps_item_pending_when_gemini_required(monkeypatch):
    db_path = Path(f"data/.test_service_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="테스트 군, 새 사업 추진",
            url="https://example.com/press/1",
            content="테스트 군은 새 사업을 추진한다고 밝혔다. 신청은 다음 달부터 가능하다.",
            published_at="2026-05-20",
        )
    )
    assert release_id is not None

    def fail_gemini(item_id, item, model=None, require_gemini=False):
        assert require_gemini is True
        raise GeminiDraftError("Gemini 요청 한도가 찼습니다.", ["gemini-test"])

    monkeypatch.setattr("news_summary.service.generate_draft", fail_gemini)

    messages = draft_pending_releases(store, limit=5, require_gemini=True)

    assert "초안 생성 대기" in messages[0]
    assert len(store.pending_press_releases(5)) == 1
    assert store.drafts(limit=5) == []


def test_draft_pending_releases_starts_cooldown_after_gemini_quota(monkeypatch):
    db_path = Path(f"data/.test_service_cooldown_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    for index in range(2):
        store.add_press_release(
            PressRelease(
                source_id="sample",
                source_name="테스트 군청",
                region="전남",
                title=f"테스트 군, 새 사업 추진 {index}",
                url=f"https://example.com/press/quota-{index}",
                content="테스트 군은 새 사업을 추진한다고 밝혔다. 신청은 다음 달부터 가능하다.",
                published_at="2026-05-20",
            )
        )
    calls = []

    def fail_quota(item_id, item, model=None, require_gemini=False):
        calls.append(item_id)
        raise GeminiDraftError("Gemini 요청 한도가 찼습니다.", ["gemini-3.5-flash"])

    monkeypatch.setattr("news_summary.service.DEFAULT_GEMINI_COOLDOWN_SECONDS", 60)
    monkeypatch.setattr("news_summary.service.generate_draft", fail_quota)

    messages = draft_pending_releases(store, limit=5, require_gemini=True)
    second_messages = draft_pending_releases(store, limit=5, require_gemini=True)

    assert len(calls) == 1
    assert any("초안 생성 대기" in message for message in messages)
    assert any("초안 생성을 다시 시도" in message for message in messages)
    assert len(second_messages) == 1
    assert "초안 생성을 다시 시도" in second_messages[0]
    assert gemini_cooldown_until(store) is not None
    assert len(store.pending_press_releases(5)) == 2


def test_draft_pending_releases_records_generation_failure_queue(monkeypatch):
    db_path = Path(f"data/.test_service_draft_failure_queue_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="Gemini 실패 큐 테스트",
            url="https://example.com/press/failure-queue",
            content="테스트 군은 새 사업을 추진한다고 밝혔다.",
            published_at="2026-05-20",
        )
    )

    def fail_gemini(item_id, item, model=None, require_gemini=False):
        raise GeminiDraftError("Gemini 응답이 비어 있습니다.", ["gemini-3.5-flash"])

    monkeypatch.setenv("NEWS_SUMMARY_GEMINI_FAILURE_RETRY_SECONDS", "900")
    monkeypatch.setattr("news_summary.service.generate_draft", fail_gemini)

    first_messages = draft_pending_releases(store, limit=5, require_gemini=True)
    second_messages = draft_pending_releases(store, limit=5, require_gemini=True)
    summary = store.draft_generation_failure_summary()

    assert any("초안 생성 대기" in message for message in first_messages)
    assert summary["total"] == 1
    assert summary["due"] == 0
    assert summary["next_retry_at"]
    assert summary["oldest_first_failed_at"]
    assert summary["by_kind"] == [{"kind": "generation_error", "count": 1}]
    assert "Gemini 재처리 대기 중" in second_messages[0]
    assert len(store.pending_press_releases(5)) == 1


def test_draft_generation_failure_summary_ignores_items_that_already_have_drafts():
    db_path = Path(f"data/.test_draft_failure_summary_drafted_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    ready_id = store.add_press_release(
        PressRelease(
            source_id="ready",
            source_name="재처리 기관",
            region="전남",
            title="재처리 대상 원문",
            url="https://example.com/ready-summary",
            content="아직 초안이 없어 재처리 집계에 포함되어야 합니다.",
            published_at="2026-07-09 09:00",
        )
    )
    drafted_id = store.add_press_release(
        PressRelease(
            source_id="drafted",
            source_name="초안 완료 기관",
            region="전남",
            title="초안 완료 원문",
            url="https://example.com/drafted-summary",
            content="초안이 있으므로 오래된 실패 기록이 있어도 집계에서 제외되어야 합니다.",
            published_at="2026-07-09 10:00",
        )
    )
    assert ready_id is not None
    assert drafted_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=drafted_id,
            title="초안 완료 원문",
            body="초안 본문",
            review_note="검수 메모",
            model="gemini-3.5-flash",
        )
    )
    due_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    store.record_draft_generation_failure(ready_id, "quota", "재처리 대기", "gemini-3.5-flash", due_at)
    store.record_draft_generation_failure(drafted_id, "quota", "오래된 실패 기록", "gemini-3.5-flash", due_at)

    summary = store.draft_generation_failure_summary()
    ready_rows = store.pending_press_releases_ready_for_retry(10)

    assert summary["total"] == 1
    assert summary["due"] == 1
    assert summary["latest"][0]["press_release_id"] == ready_id
    assert [int(row["id"]) for row in ready_rows] == [ready_id]


def test_draft_generation_failure_summary_uses_latest_unresolved_failure_per_release():
    db_path = Path(f"data/.test_draft_failure_summary_latest_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="retry",
            source_name="재처리 기관",
            region="전남",
            title="중복 실패 기록 원문",
            url="https://example.com/duplicate-failures",
            content="중복 실패 기록이 있어도 원문 기준으로 한 번만 집계되어야 합니다.",
            published_at="2026-07-09 09:00",
        )
    )
    assert release_id is not None
    now = datetime.now(timezone.utc)
    older_due_at = (now - timedelta(minutes=10)).isoformat()
    latest_retry_at = (now + timedelta(minutes=30)).isoformat()
    with store.connect() as conn:
        conn.execute(
            """
            INSERT INTO draft_generation_failures
            (press_release_id, failure_kind, message, attempted_models,
             attempts, first_failed_at, last_failed_at, next_retry_at, resolved_at)
            VALUES (?, 'generation_error', '이전 실패', 'gemini-3.5-flash', 1, ?, ?, ?, NULL)
            """,
            (release_id, older_due_at, older_due_at, older_due_at),
        )
        conn.execute(
            """
            INSERT INTO draft_generation_failures
            (press_release_id, failure_kind, message, attempted_models,
             attempts, first_failed_at, last_failed_at, next_retry_at, resolved_at)
            VALUES (?, 'quota', '최신 실패', 'gemini-3.5-flash', 2, ?, ?, ?, NULL)
            """,
            (release_id, older_due_at, now.isoformat(), latest_retry_at),
        )

    summary = store.draft_generation_failure_summary()
    ready_rows = store.pending_press_releases_ready_for_retry(10)

    assert summary["total"] == 1
    assert summary["due"] == 0
    assert summary["next_retry_at"] == latest_retry_at
    assert summary["by_kind"] == [{"kind": "quota", "count": 1}]
    assert summary["latest"][0]["press_release_id"] == release_id
    assert summary["latest"][0]["failure_kind"] == "quota"
    assert ready_rows == []


def test_cleanup_stale_draft_generation_failures_resolves_duplicates_and_drafted_items():
    db_path = Path(f"data/.test_cleanup_stale_draft_failures_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    pending_id = store.add_press_release(
        PressRelease(
            source_id="pending",
            source_name="대기 기관",
            region="전남",
            title="대기 원문",
            url="https://example.com/stale-pending",
            content="최신 실패 기록만 남아야 합니다.",
            published_at="2026-07-09 09:00",
        )
    )
    drafted_id = store.add_press_release(
        PressRelease(
            source_id="drafted",
            source_name="완료 기관",
            region="전남",
            title="완료 원문",
            url="https://example.com/stale-drafted",
            content="초안이 있으므로 실패 기록은 정리되어야 합니다.",
            published_at="2026-07-09 10:00",
        )
    )
    assert pending_id is not None
    assert drafted_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=drafted_id,
            title="완료 원문",
            body="초안 본문",
            review_note="검수 메모",
            model="gemini-3.5-flash",
        )
    )
    now = datetime.now(timezone.utc)
    old_at = (now - timedelta(minutes=20)).isoformat()
    next_at = (now + timedelta(minutes=20)).isoformat()
    with store.connect() as conn:
        conn.execute(
            """
            INSERT INTO draft_generation_failures
            (press_release_id, failure_kind, message, attempted_models,
             attempts, first_failed_at, last_failed_at, next_retry_at, resolved_at)
            VALUES (?, 'generation_error', '이전 실패', 'gemini-3.5-flash', 1, ?, ?, ?, NULL)
            """,
            (pending_id, old_at, old_at, old_at),
        )
        conn.execute(
            """
            INSERT INTO draft_generation_failures
            (press_release_id, failure_kind, message, attempted_models,
             attempts, first_failed_at, last_failed_at, next_retry_at, resolved_at)
            VALUES (?, 'quota', '최신 실패', 'gemini-3.5-flash', 2, ?, ?, ?, NULL)
            """,
            (pending_id, old_at, now.isoformat(), next_at),
        )
        conn.execute(
            """
            INSERT INTO draft_generation_failures
            (press_release_id, failure_kind, message, attempted_models,
             attempts, first_failed_at, last_failed_at, next_retry_at, resolved_at)
            VALUES (?, 'quota', '완료 후 남은 실패', 'gemini-3.5-flash', 1, ?, ?, ?, NULL)
            """,
            (drafted_id, old_at, old_at, old_at),
        )

    result = store.cleanup_stale_draft_generation_failures()
    summary = store.draft_generation_failure_summary()
    with store.connect() as conn:
        unresolved_rows = conn.execute(
            """
            SELECT press_release_id, failure_kind
            FROM draft_generation_failures
            WHERE resolved_at IS NULL
            ORDER BY id
            """
        ).fetchall()

    assert result == {"drafted_resolved": 1, "duplicate_resolved": 1}
    assert summary["total"] == 1
    assert summary["next_retry_at"] == next_at
    assert [(int(row["press_release_id"]), row["failure_kind"]) for row in unresolved_rows] == [
        (pending_id, "quota")
    ]


def test_auto_maintenance_cleans_stale_draft_failure_records(monkeypatch):
    db_path = Path(f"data/.test_auto_cleanup_stale_draft_failures_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="pending",
            source_name="대기 기관",
            region="전남",
            title="자동 정리 대상 원문",
            url="https://example.com/auto-cleanup-stale-failures",
            content="자동 유지보수에서 이전 실패 기록을 정리해야 합니다.",
            published_at="2026-07-09 09:00",
        )
    )
    assert release_id is not None
    now = datetime.now(timezone.utc)
    with store.connect() as conn:
        for offset, kind in ((20, "generation_error"), (10, "quota")):
            failed_at = (now - timedelta(minutes=offset)).isoformat()
            conn.execute(
                """
                INSERT INTO draft_generation_failures
                (press_release_id, failure_kind, message, attempted_models,
                 attempts, first_failed_at, last_failed_at, next_retry_at, resolved_at)
                VALUES (?, ?, '자동 정리 테스트', 'gemini-3.5-flash', 1, ?, ?, ?, NULL)
                """,
                (release_id, kind, failed_at, failed_at, failed_at),
            )

    collector = AutoCollector(store, Path("unused.yaml"), enabled=True)
    monkeypatch.setattr(collector, "_persist_server_health_snapshot", lambda now: {"status_level": "ok"})
    monkeypatch.setattr(collector, "_persist_collection_anomaly_snapshot", lambda now: {"issue_count": 0})
    monkeypatch.setattr(collector, "_deduplicate_press_releases_once", lambda: None)
    monkeypatch.setattr(collector, "_recover_failed_sources_once", lambda: [])
    monkeypatch.setattr(collector, "_drain_pending_queue_once", lambda: [])
    monkeypatch.setattr(collector, "_discover_fallback_url_candidates_once", lambda: [])
    monkeypatch.setattr(collector, "_create_backup_if_needed_once", lambda now: None)
    monkeypatch.setattr(collector, "_prune_old_backups_once", lambda: None)
    monkeypatch.setattr(collector, "_verify_latest_backup_once", lambda: None)

    collector._execute_maintenance_once(now)
    summary = store.draft_generation_failure_summary()
    daily = json.loads(store.get_app_metadata(AUTO_DAILY_REPORT_KEY) or "{}")

    assert summary["total"] == 1
    assert any("초안 실패 기록 자동 정리 1건" in message for message in daily["messages"])


def test_gemini_cooldown_message_uses_korean_time_label():
    cooldown_until = datetime(2026, 7, 1, 21, 39, tzinfo=timezone.utc)

    message = gemini_cooldown_message(cooldown_until)

    assert "UTC" not in message
    assert "한국 시간 2026.07.02 06:39" in message
    assert "초안 생성을 다시 시도합니다." in message


def test_store_saves_and_replaces_press_release_assets():
    db_path = Path(f"data/.test_press_release_assets_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    release = PressRelease(
        source_id="sample",
        source_name="테스트 군청",
        region="전남",
        title="첨부 저장 테스트 원문",
        url="https://example.com/assets-release",
        content="테스트 군은 첨부 저장 기능을 점검한다고 밝혔다.",
        published_at="2026-05-20",
        assets=[
            PressReleaseAsset(
                url="https://example.com/photo.jpg",
                title="현장 사진",
                filename="photo.jpg",
                content_type="image/jpeg",
                asset_type="image",
                is_image=True,
            )
        ],
    )

    release_id = store.add_press_release(release)
    assert release_id is not None

    rows = store.press_release_assets(release_id)
    assert len(rows) == 1
    assert rows[0]["title"] == "현장 사진"
    assert rows[0]["is_image"] == 1

    store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="첨부 저장 테스트 원문 수정",
            url="https://example.com/assets-release",
            content="테스트 군은 첨부 저장 기능을 다시 점검한다고 밝혔다.",
            published_at="2026-05-20",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/report.hwp",
                    title="보도자료 원문",
                    filename="report.hwp",
                    content_type="application/x-hwp",
                )
            ],
        )
    )

    rows = store.press_release_assets(release_id)
    assert len(rows) == 1
    assert rows[0]["url"] == "https://example.com/report.hwp"
    assert rows[0]["is_image"] == 0


def test_prune_decorative_press_release_assets_removes_stored_homepage_images():
    db_path = Path(f"data/.test_prune_decorative_assets_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="첨부 정리 테스트 원문",
            url="https://example.com/cleanup-assets-release",
            content="테스트 군은 보도자료 첨부 이미지 정리 기능을 점검한다고 밝혔다.",
            published_at="2026-05-20",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/images/main-banner.jpg",
                    title="홈페이지 상단 홍보 이미지",
                    filename="main-banner.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                ),
                PressReleaseAsset(
                    url="https://example.com/upload/editor/press-photo.jpg",
                    title="현장 사진",
                    filename="press-photo.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                ),
                PressReleaseAsset(
                    url="https://example.com/download?fileId=1&fileName=press.hwp",
                    title="보도자료 원문",
                    filename="press.hwp",
                    content_type="application/x-hwp",
                    asset_type="file",
                    is_image=False,
                ),
            ],
        )
    )
    assert release_id is not None

    result = prune_decorative_press_release_assets(store)
    rows = store.press_release_assets(release_id)

    assert result == {"checked": 2, "deleted": 1}
    assert [row["filename"] for row in rows] == ["press-photo.jpg", "press.hwp"]


def test_collect_enabled_sources_reports_source_progress(monkeypatch):
    db_path = Path(f"data/.test_service_progress_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    sources = [
        Source(id="one", name="첫 기관", region="전남", type="html_board"),
        Source(id="two", name="둘째 기관", region="전남", type="html_board"),
    ]

    def fake_collect(source, limit):
        return [
            PressRelease(
                source_id=source.id,
                source_name=source.name,
                region=source.region,
                title=f"{source.name} 보도자료",
                url=f"https://example.com/{source.id}/{uuid4().hex}",
                content=f"{source.name}은 새 사업을 추진한다고 밝혔다.",
            )
        ]

    events = []
    monkeypatch.setattr("news_summary.service.load_sources", lambda config_path: sources)
    monkeypatch.setattr("news_summary.service.collect_source", fake_collect)

    messages = collect_enabled_sources(store, Path("unused.yaml"), limit=3, progress_callback=events.append)

    assert "새 원문 2건" in messages[-1]
    assert any(event["message"].startswith("1/2 첫 기관") for event in events)
    assert any(event["message"].startswith("2/2 둘째 기관") for event in events)
    assert events[-1]["message"] == "수집 완료"


def test_collect_enabled_sources_filters_by_source_ids(monkeypatch):
    db_path = Path(f"data/.test_service_source_filter_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    sources = [
        Source(id="one", name="첫 기관", region="전남", type="html_board"),
        Source(id="gangjin-county", name="강진군청 보도자료", region="전남", type="html_board"),
    ]
    collected_ids = []

    def fake_collect(source, limit):
        collected_ids.append(source.id)
        return [
            PressRelease(
                source_id=source.id,
                source_name=source.name,
                region=source.region,
                title=f"{source.name} 보도자료",
                url=f"https://example.com/{source.id}/{uuid4().hex}",
                content=f"{source.name}은 새 사업을 추진한다고 밝혔다.",
            )
        ]

    monkeypatch.setattr("news_summary.service.load_sources", lambda config_path: sources)
    monkeypatch.setattr("news_summary.service.collect_source", fake_collect)

    messages = collect_enabled_sources(
        store, Path("unused.yaml"), limit=3, source_ids=["gangjin-county"]
    )

    # 지정한 소스만 수집하고 나머지는 건드리지 않는다.
    assert collected_ids == ["gangjin-county"]
    assert "새 원문 1건" in messages[-1]


def test_collect_enabled_sources_respects_exclusion_env(monkeypatch):
    db_path = Path(f"data/.test_service_exclusion_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    sources = [
        Source(id="one", name="첫 기관", region="전남", type="html_board"),
        Source(id="gangjin-county", name="강진군청 보도자료", region="전남", type="html_board"),
    ]
    collected_ids = []

    def fake_collect(source, limit):
        collected_ids.append(source.id)
        return []

    monkeypatch.setattr("news_summary.service.load_sources", lambda config_path: sources)
    monkeypatch.setattr("news_summary.service.collect_source", fake_collect)
    monkeypatch.setenv("NEWS_SUMMARY_COLLECT_EXCLUDE_SOURCES", "gangjin-county")

    # 서버 기본 수집은 제외 목록을 건너뛴다.
    collect_enabled_sources(store, Path("unused.yaml"), limit=3)
    assert collected_ids == ["one"]

    # 명시 --source 지정은 제외 목록보다 우선한다(로컬 수집 경로).
    collected_ids.clear()
    collect_enabled_sources(store, Path("unused.yaml"), limit=3, source_ids=["gangjin-county"])
    assert collected_ids == ["gangjin-county"]


def test_collectable_source_map_respects_exclusion_env(monkeypatch):
    from news_summary.scheduler import _collectable_source_map

    sources = [
        Source(id="one", name="첫 기관", region="전남", type="html_board"),
        Source(id="gangjin-county", name="강진군청 보도자료", region="전남", type="html_board"),
    ]
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: sources)
    monkeypatch.setenv("NEWS_SUMMARY_COLLECT_EXCLUDE_SOURCES", "gangjin-county")

    source_map = _collectable_source_map(Path("unused.yaml"))

    assert set(source_map) == {"one"}


def test_collection_retention_cutoff_skips_weekends_and_holidays(monkeypatch):
    monkeypatch.setenv("NEWS_SUMMARY_RETENTION_DAYS", "3")
    monkeypatch.setenv("NEWS_SUMMARY_RETENTION_HOLIDAYS", "")

    assert collection_retention_cutoff_date(today=date(2026, 6, 29)) == date(2026, 6, 25)

    monkeypatch.setenv("NEWS_SUMMARY_RETENTION_HOLIDAYS", "2026-06-26")

    assert collection_retention_cutoff_date(today=date(2026, 6, 29)) == date(2026, 6, 24)


def test_retention_holidays_use_current_builtin_fallback_when_library_fails(monkeypatch):
    from news_summary import service as service_module

    class BrokenHolidayLibrary:
        @staticmethod
        def country_holidays(*args, **kwargs):
            raise ImportError("simulated holiday package failure")

    monkeypatch.setattr(service_module, "holidays_lib", BrokenHolidayLibrary)
    monkeypatch.setattr(service_module, "_LIBRARY_KOREA_HOLIDAYS_CACHE", {})
    monkeypatch.setattr(service_module, "_LIBRARY_KOREA_HOLIDAYS_FAILED_KEYS", set())
    monkeypatch.setenv("NEWS_SUMMARY_RETENTION_HOLIDAYS", "")

    holidays = retention_holidays({2026, 2027})

    assert date(2026, 5, 1) in holidays
    assert date(2026, 7, 17) in holidays
    assert date(2026, 9, 24) in holidays
    assert date(2026, 9, 25) in holidays
    assert date(2026, 10, 6) not in holidays
    assert date(2027, 5, 3) in holidays
    assert date(2027, 6, 7) in holidays
    assert date(2027, 12, 27) in holidays


def test_collection_retention_cutoff_skips_new_labor_day_public_holiday(monkeypatch):
    monkeypatch.setenv("NEWS_SUMMARY_RETENTION_DAYS", "2")
    monkeypatch.setenv("NEWS_SUMMARY_RETENTION_HOLIDAYS", "")

    assert collection_retention_cutoff_date(today=date(2026, 5, 4)) == date(2026, 4, 30)


def test_startup_catchup_runs_after_weekend_but_not_on_holiday():
    friday_finished = "2026-07-03T05:15:00+00:00"
    monday_noon = datetime(2026, 7, 6, 3, 0, tzinfo=timezone.utc)
    sunday_noon = datetime(2026, 7, 5, 3, 0, tzinfo=timezone.utc)

    assert _should_run_startup_catchup(friday_finished, now=monday_noon)
    assert not _should_run_startup_catchup(friday_finished, now=sunday_noon)


def test_startup_catchup_runs_when_hourly_runs_were_missed():
    previous = "2026-07-06T00:00:00+00:00"
    late_same_day = datetime(2026, 7, 6, 2, 45, tzinfo=timezone.utc)
    fresh_same_day = datetime(2026, 7, 6, 0, 50, tzinfo=timezone.utc)

    assert _should_run_startup_catchup(previous, now=late_same_day)
    assert not _should_run_startup_catchup(previous, now=fresh_same_day)


def test_auto_maintenance_drains_pending_queue(monkeypatch):
    db_path = Path(f"data/.test_auto_queue_drain_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="자동 큐 소진 원문",
            url="https://example.com/auto-queue-drain",
            content="자동 큐 소진으로 초안을 만들 원문입니다.",
            published_at="2026-07-06",
        )
    )

    def fake_generate_draft(item_id, item, require_gemini=False):
        return ArticleDraft(
            press_release_id=item_id,
            title=item.title,
            body="자동 큐 소진 초안입니다.",
            review_note="",
            model="gemini-3.5-flash:gemini",
        )

    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUEUE_DRAIN", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUEUE_DRAIN_LIMIT", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_RECOVERY_LIMIT", "0")
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [])
    monkeypatch.setattr("news_summary.service.generate_draft", fake_generate_draft)

    collector = AutoCollector(store, Path("unused.yaml"), enabled=True, require_gemini=True)
    messages = collector._drain_pending_queue_once()

    assert any("Gemini 미변환 큐 자동 소진" in message for message in messages)
    assert store.pending_press_release_summary()["total"] == 0
    snapshot = json.loads(store.get_app_metadata(AUTO_QUEUE_DRAIN_STATUS_KEY) or "{}")
    assert snapshot["queue_pending_before"] == 1
    assert snapshot["queue_pending_after"] == 0
    assert snapshot["queue_processed_count"] == 1
    assert snapshot["queue_failure_before"] == 0
    assert snapshot["queue_failure_after"] == 0
    assert snapshot["queue_retry_due_before"] == 0
    assert snapshot["queue_retry_due_after"] == 0


def test_auto_maintenance_counts_created_drafts_when_pending_queue_grows(monkeypatch):
    db_path = Path(f"data/.test_auto_queue_drain_grows_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="자동 큐 소진 중 기존 원문",
            url="https://example.com/auto-queue-existing",
            content="자동 큐 소진 중 초안을 만들 원문입니다.",
            published_at="2026-07-06",
        )
    )
    inserted_new_release = False

    def fake_generate_draft(item_id, item, require_gemini=False):
        nonlocal inserted_new_release
        if not inserted_new_release:
            store.add_press_release(
                PressRelease(
                    source_id="sample",
                    source_name="테스트 기관",
                    region="전남",
                    title="자동 큐 소진 중 새 원문",
                    url="https://example.com/auto-queue-new",
                    content="같은 점검 중 새로 들어온 원문입니다.",
                    published_at="2026-07-06 10:00",
                )
            )
            inserted_new_release = True
        return ArticleDraft(
            press_release_id=item_id,
            title=item.title,
            body="자동 큐 소진 초안입니다.",
            review_note="",
            model="gemini-3.5-flash:gemini",
        )

    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUEUE_DRAIN", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUEUE_DRAIN_LIMIT", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_RECOVERY_LIMIT", "0")
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [])
    monkeypatch.setattr("news_summary.service.generate_draft", fake_generate_draft)

    collector = AutoCollector(store, Path("unused.yaml"), enabled=True, require_gemini=True)
    messages = collector._drain_pending_queue_once()

    assert any("처리 1건" in message for message in messages)
    assert store.pending_press_release_summary()["total"] == 1
    snapshot = json.loads(store.get_app_metadata(AUTO_QUEUE_DRAIN_STATUS_KEY) or "{}")
    assert snapshot["queue_pending_before"] == 1
    assert snapshot["queue_pending_after"] == 1
    assert snapshot["queue_processed_count"] == 1


def test_auto_collector_runs_maintenance_immediately_when_worker_starts(monkeypatch):
    db_path = Path(f"data/.test_auto_immediate_maintenance_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    collector = AutoCollector(store, Path("unused.yaml"), enabled=True, require_gemini=True)
    calls: list[bool] = []

    monkeypatch.setattr(collector, "_startup_catchup_needed", lambda: False)

    def fake_maintenance(*, force: bool = False) -> None:
        calls.append(force)
        collector._stop_event.set()

    monkeypatch.setattr(collector, "_run_maintenance_if_due", fake_maintenance)
    monkeypatch.setattr(
        "news_summary.scheduler._next_hourly_run_at",
        lambda now=None: datetime(2026, 7, 6, 1, 0, tzinfo=timezone.utc),
    )

    collector._loop()

    assert calls == [True]


def test_auto_maintenance_failure_is_recorded_without_raising(monkeypatch):
    db_path = Path(f"data/.test_auto_maintenance_failure_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    collector = AutoCollector(store, Path("unused.yaml"), enabled=True, require_gemini=True)

    def fail_maintenance(now):
        raise FileNotFoundError("missing config")

    monkeypatch.setattr(collector, "_execute_maintenance_once", fail_maintenance)

    collector._run_maintenance_if_due(force=True)

    snapshot = collector.snapshot()
    assert "자동 유지보수 실패: FileNotFoundError" in str(snapshot.last_error)
    assert snapshot.progress_message == "자동 유지보수 재시도 대기 중"


def test_auto_maintenance_step_failure_does_not_abort_remaining_steps(monkeypatch):
    db_path = Path(f"data/.test_auto_maint_isolation_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    collector = AutoCollector(store, Path("unused.yaml"), enabled=True)

    monkeypatch.setattr(collector, "_persist_server_health_snapshot", lambda now: {"status_level": "ok"})
    monkeypatch.setattr(collector, "_persist_collection_anomaly_snapshot", lambda now: {"issue_count": 0})

    def boom():
        raise RuntimeError("dedupe exploded")

    monkeypatch.setattr(collector, "_deduplicate_press_releases_once", boom)
    monkeypatch.setattr(collector, "_cleanup_stale_draft_failures_once", lambda: None)
    monkeypatch.setattr(collector, "_prune_old_operation_events_once", lambda now: None)
    monkeypatch.setattr(collector, "_recover_failed_sources_once", lambda: [])
    monkeypatch.setattr(collector, "_drain_pending_queue_once", lambda: [])
    monkeypatch.setattr(collector, "_discover_fallback_url_candidates_once", lambda: [])
    monkeypatch.setattr(collector, "_create_backup_if_needed_once", lambda now: None)
    monkeypatch.setattr(collector, "_prune_old_backups_once", lambda: None)

    ran = {"verify": False}

    def verify_spy():
        ran["verify"] = True
        return None

    monkeypatch.setattr(collector, "_verify_latest_backup_once", verify_spy)

    now = datetime.now(timezone.utc)
    # 중복 제거 단계가 터져도 예외가 전파되지 않고, 이후 단계(백업 검증)가 계속 실행된다.
    collector._execute_maintenance_once(now)

    assert ran["verify"] is True
    daily = json.loads(store.get_app_metadata(AUTO_DAILY_REPORT_KEY) or "{}")
    assert any("중복 제거 실패" in str(m) for m in daily.get("messages", []))


def test_auto_maintenance_schedules_next_run_at_gemini_resume_time(monkeypatch):
    db_path = Path(f"data/.test_auto_maintenance_resume_time_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    resume_at = datetime.now(timezone.utc) + timedelta(minutes=2)
    store.set_app_metadata("gemini_cooldown_until", resume_at.isoformat())
    collector = AutoCollector(store, Path("unused.yaml"), enabled=True, require_gemini=True)

    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUEUE_DRAIN", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUEUE_DRAIN_INTERVAL_SECONDS", "900")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_RECOVERY_INTERVAL_SECONDS", "900")
    monkeypatch.setattr(collector, "_execute_maintenance_once", lambda now: None)

    collector._run_maintenance_if_due(force=True)

    assert collector._next_maintenance_at is not None
    assert abs((collector._next_maintenance_at - resume_at).total_seconds()) < 2
    assert collector._maintenance_poll_seconds() <= 120


def test_auto_maintenance_schedules_retry_due_queue_soon(monkeypatch):
    db_path = Path(f"data/.test_auto_maintenance_retry_due_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="재처리 가능 원문",
            url="https://example.com/retry-ready",
            content="재처리 가능한 원문입니다.",
            published_at="2026-07-06",
        )
    )
    assert release_id is not None
    store.record_draft_generation_failure(
        release_id,
        "generation_error",
        "임시 실패",
        "gemini-3.5-flash",
        (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
    )
    collector = AutoCollector(store, Path("unused.yaml"), enabled=True, require_gemini=True)

    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUEUE_DRAIN", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUEUE_DRAIN_INTERVAL_SECONDS", "900")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUEUE_DRAIN_READY_RECHECK_SECONDS", "300")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_RECOVERY_INTERVAL_SECONDS", "900")
    monkeypatch.setattr(collector, "_execute_maintenance_once", lambda now: None)

    before = datetime.now(timezone.utc)
    collector._run_maintenance_if_due(force=True)

    assert collector._next_maintenance_at is not None
    seconds_until_next = (collector._next_maintenance_at - before).total_seconds()
    assert 295 <= seconds_until_next <= 305


def test_auto_maintenance_creates_missing_backup_and_verifies(monkeypatch):
    db_path = Path(f"data/.test_auto_backup_{uuid4().hex}.sqlite").resolve()
    backup_dir = Path(f"data/tmp/test_auto_backup_{uuid4().hex}").resolve()
    store = Store(db_path)
    store.init_db()
    store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="자동 백업 대상 원문",
            url="https://example.com/auto-backup",
            content="자동 백업 생성 검증용 원문입니다.",
            published_at="2026-07-06",
        )
    )

    monkeypatch.setenv("NEWS_SUMMARY_BACKUP_DIR", str(backup_dir))
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_BACKUP_CREATE", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_BACKUP_VERIFY", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUEUE_DRAIN", "0")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_RECOVERY_LIMIT", "0")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_DEDUPLICATE", "0")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_URL_DISCOVERY_LIMIT", "0")
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [])

    collector = AutoCollector(store, Path("unused.yaml"), enabled=True, require_gemini=True)
    collector._execute_maintenance_once(datetime(2026, 7, 6, 3, 0, tzinfo=timezone.utc))

    backups = sorted(backup_dir.glob("*.zip"))
    assert len(backups) == 1
    verify_payload = json.loads(store.get_app_metadata(AUTO_BACKUP_VERIFY_STATUS_KEY) or "{}")
    assert verify_payload["ok"] is True
    assert verify_payload["backup_name"] == backups[0].name
    daily_report = json.loads(store.get_app_metadata(AUTO_DAILY_REPORT_KEY) or "{}")
    assert any("자동 백업 생성" in message for message in daily_report["messages"])


def test_auto_maintenance_prunes_old_backups_and_verifies_latest(monkeypatch):
    db_path = Path(f"data/.test_auto_backup_prune_{uuid4().hex}.sqlite").resolve()
    backup_dir = Path(f"data/tmp/test_auto_backup_prune_{uuid4().hex}").resolve()
    store = Store(db_path)
    store.init_db()
    store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="자동 백업 정리 대상 원문",
            url="https://example.com/auto-backup-prune",
            content="자동 백업 정리 검증용 원문입니다.",
            published_at="2026-07-06",
        )
    )

    from news_summary.backup import create_backup

    backup_paths = [create_backup(Path.cwd(), db_path, backup_dir) for _ in range(3)]
    for index, path in enumerate(backup_paths):
        timestamp = 1_700_000_000 + index
        path.touch()
        os.utime(path, (timestamp, timestamp))

    monkeypatch.setenv("NEWS_SUMMARY_BACKUP_DIR", str(backup_dir))
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_BACKUP_CREATE", "0")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_BACKUP_KEEP_COUNT", "2")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_BACKUP_VERIFY", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUEUE_DRAIN", "0")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_RECOVERY_LIMIT", "0")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_DEDUPLICATE", "0")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_URL_DISCOVERY_LIMIT", "0")
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [])

    collector = AutoCollector(store, Path("unused.yaml"), enabled=True, require_gemini=True)
    collector._execute_maintenance_once(datetime(2026, 7, 6, 3, 0, tzinfo=timezone.utc))

    remaining = sorted(backup_dir.glob("*.zip"), key=lambda path: path.stat().st_mtime)
    assert len(remaining) == 2
    assert backup_paths[0] not in remaining
    verify_payload = json.loads(store.get_app_metadata(AUTO_BACKUP_VERIFY_STATUS_KEY) or "{}")
    assert verify_payload["ok"] is True
    assert verify_payload["backup_name"] == backup_paths[-1].name
    daily_report = json.loads(store.get_app_metadata(AUTO_DAILY_REPORT_KEY) or "{}")
    assert any("오래된 백업 자동 정리 1개" in message for message in daily_report["messages"])


def test_auto_maintenance_prunes_old_operation_events(monkeypatch):
    db_path = Path(f"data/.test_auto_operation_event_prune_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    store.record_operation_event("backup_created", created_at="2026-01-01T00:00:00+00:00")
    store.record_operation_event("backup_restored", created_at="2026-07-10T00:00:00+00:00")

    monkeypatch.setenv("NEWS_SUMMARY_OPERATION_EVENT_RETENTION_DAYS", "30")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_BACKUP_CREATE", "0")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_BACKUP_VERIFY", "0")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUEUE_DRAIN", "0")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_RECOVERY_LIMIT", "0")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_DEDUPLICATE", "0")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_URL_DISCOVERY_LIMIT", "0")
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [])

    collector = AutoCollector(store, Path("unused.yaml"), enabled=True, require_gemini=True)
    collector._execute_maintenance_once(datetime(2026, 7, 10, 3, 0, tzinfo=timezone.utc))

    rows = store.operation_events(limit=10)
    daily_report = json.loads(store.get_app_metadata(AUTO_DAILY_REPORT_KEY) or "{}")

    assert [row["event_type"] for row in rows] == ["backup_restored"]
    assert any("운영 변경 이력 1건 자동 정리" in message for message in daily_report["messages"])


def test_auto_maintenance_recovers_failed_sources(monkeypatch):
    db_path = Path(f"data/.test_auto_source_recovery_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    source = Source(id="sample", name="테스트 기관", region="전남", type="html_board")
    store.record_source_collection_status(
        source.id,
        source.name,
        "failed",
        "테스트 기관 수집 실패: TLS 연결 시간 초과",
        failure_stage="외부 사이트 응답 지연",
        failure_reason="TLS 연결 시간 초과",
    )
    with store.connect() as conn:
        conn.execute(
            "UPDATE source_collection_runs SET checked_at = ? WHERE source_id = ?",
            ("2000-01-01T00:00:00+00:00", source.id),
        )

    def fake_collect_source_with_fallback(source, limit):
        return [
            PressRelease(
                source_id=source.id,
                source_name=source.name,
                region=source.region,
                title="자동 복구 원문",
                url="https://example.com/auto-source-recovery",
                content="자동 복구 재검증으로 확인된 원문입니다.",
                published_at="2026-07-06",
            )
        ]

    monkeypatch.setenv("NEWS_SUMMARY_AUTO_RECOVERY_LIMIT", "1")
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [source])
    monkeypatch.setattr("news_summary.scheduler.collect_source_with_fallback", fake_collect_source_with_fallback)
    monkeypatch.setattr("news_summary.scheduler.repair_missing_published_dates", lambda store, source, limit=20: 0)

    collector = AutoCollector(store, Path("unused.yaml"), enabled=True)
    messages = collector._recover_failed_sources_once()
    status = store.latest_source_collection_statuses()[source.id]

    assert any("자동 복구 재검증 통과" in message for message in messages)
    assert status["status"] == "ok"
    assert status["releases_found"] == 1


def test_auto_maintenance_skips_recent_transient_network_failures(monkeypatch):
    db_path = Path(f"data/.test_auto_source_recovery_cooldown_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    source = Source(id="sample", name="테스트 기관", region="전남", type="html_board")
    with store.connect() as conn:
        conn.execute(
            """
            INSERT INTO source_collection_runs
            (source_id, source_name, status, message, failure_stage, failure_reason,
             releases_found, inserted_count, repaired_dates, checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source.id,
                source.name,
                "failed",
                "테스트 기관 수집 실패: TLS 연결 시간 초과",
                "외부 사이트 응답 지연",
                "TLS 연결 시간 초과",
                0,
                0,
                0,
                "2026-07-07T00:50:00+00:00",
            ),
        )

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 7, 10, 0, tzinfo=timezone(timedelta(hours=9)))
            return value if tz is None else value.astimezone(tz)

    calls = {"count": 0}

    def fake_collect_source_with_fallback(source, limit):
        calls["count"] += 1
        return []

    monkeypatch.setenv("NEWS_SUMMARY_AUTO_RECOVERY_LIMIT", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_NETWORK_FAILURE_RECHECK_COOLDOWN_SECONDS", "21600")
    monkeypatch.setattr("news_summary.scheduler.datetime", FixedDatetime)
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [source])
    monkeypatch.setattr("news_summary.scheduler.collect_source_with_fallback", fake_collect_source_with_fallback)

    collector = AutoCollector(store, Path("unused.yaml"), enabled=True)
    messages = collector._recover_failed_sources_once()

    assert messages == []
    assert calls["count"] == 0


def test_auto_maintenance_rechecks_quiet_business_day_sources(monkeypatch):
    db_path = Path(f"data/.test_auto_quiet_source_recheck_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    source = Source(id="quiet", name="조용한 기관", region="전남", type="html_board")
    store.record_source_collection_status(
        source.id,
        source.name,
        "ok",
        "원문 검증 통과 0건, 새로 저장 0건",
        releases_found=0,
    )

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 6, 10, 0, tzinfo=timezone(timedelta(hours=9)))
            return value if tz is None else value.astimezone(tz)

    def fake_collect_source_with_fallback(source, limit):
        return [
            PressRelease(
                source_id=source.id,
                source_name=source.name,
                region=source.region,
                title="업무일 보정 원문",
                url="https://example.com/quiet-source-recheck",
                content="업무일 보정 재점검으로 확인된 원문입니다.",
                published_at="2026-07-06",
            )
        ]

    monkeypatch.setenv("NEWS_SUMMARY_AUTO_RECOVERY_LIMIT", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUIET_SOURCE_RECHECK", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUIET_SOURCE_RECHECK_HOUR", "9")
    monkeypatch.setattr("news_summary.scheduler.datetime", FixedDatetime)
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [source])
    monkeypatch.setattr("news_summary.scheduler.collection_retention_cutoff_date", lambda today=None: date(2026, 7, 2))
    monkeypatch.setattr("news_summary.scheduler.collect_source_with_fallback", fake_collect_source_with_fallback)
    monkeypatch.setattr("news_summary.scheduler.repair_missing_published_dates", lambda store, source, limit=20: 0)

    collector = AutoCollector(store, Path("unused.yaml"), enabled=True)
    messages = collector._recover_failed_sources_once()
    status = store.latest_source_collection_statuses()[source.id]

    assert any("업무일 무수집 보정 점검 통과" in message for message in messages)
    assert status["status"] == "ok"
    assert status["inserted_count"] == 1


def test_auto_maintenance_focused_recrawls_anomaly_sources(monkeypatch):
    db_path = Path(f"data/.test_auto_focused_recrawl_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    source = Source(id="focus", name="집중 기관", region="전남", type="html_board")
    for index in range(2):
        store.add_press_release(
            PressRelease(
                source_id=source.id,
                source_name=source.name,
                region=source.region,
                title=f"이전 원문 {index}",
                url=f"https://example.com/focus-old-{index}",
                content="이전 영업일 원문입니다.",
                published_at="2026-07-03",
            )
        )

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 6, 11, 0, tzinfo=timezone(timedelta(hours=9)))
            return value if tz is None else value.astimezone(tz)

    def fake_collect_source_with_fallback(source, limit):
        return [
            PressRelease(
                source_id=source.id,
                source_name=source.name,
                region=source.region,
                title="집중 재수집 원문",
                url="https://example.com/focused-recrawl",
                content="이상치 집중 재수집으로 확인된 원문입니다.",
                published_at="2026-07-06",
            )
        ]

    monkeypatch.setenv("NEWS_SUMMARY_AUTO_RECOVERY_LIMIT", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_FOCUSED_RECRAWL_LIMIT", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_ANOMALY_CHECK_HOUR", "10")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUIET_SOURCE_RECHECK", "0")
    monkeypatch.setattr("news_summary.scheduler.datetime", FixedDatetime)
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [source])
    monkeypatch.setattr("news_summary.scheduler.collection_retention_cutoff_date", lambda today=None: date(2026, 7, 3))
    monkeypatch.setattr("news_summary.scheduler.collect_source_with_fallback", fake_collect_source_with_fallback)
    monkeypatch.setattr("news_summary.scheduler.repair_missing_published_dates", lambda store, source, limit=20: 0)

    collector = AutoCollector(store, Path("unused.yaml"), enabled=True)
    messages = collector._recover_failed_sources_once()
    anomaly = _collection_anomaly_snapshot(store, Path("unused.yaml"), now=FixedDatetime.now(timezone.utc))

    assert any("이상치 집중 재수집 통과" in message for message in messages)
    assert anomaly["issue_count"] == 0


def test_store_deduplicates_press_releases_by_title_date():
    db_path = Path(f"data/.test_storage_title_date_dedupe_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    first_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="중복 제목",
            url="https://example.com/dedupe-title-1",
            content="첫 번째 원문입니다.",
            published_at="2026-07-06",
        )
    )
    second_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="중복 제목",
            url="https://example.com/dedupe-title-2",
            content="두 번째 원문입니다.",
            published_at="2026-07-06",
        )
    )
    assert first_id is not None
    assert second_id is not None

    result = store.deduplicate_press_releases(limit=10)

    assert result["merged"] == 1
    with store.connect() as conn:
        rows = conn.execute("SELECT id, title, content FROM press_releases").fetchall()
    assert len(rows) == 1
    assert rows[0]["title"] == "중복 제목"


def test_collect_enabled_sources_keeps_only_retention_window(monkeypatch):
    db_path = Path(f"data/.test_service_retention_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    sources = [Source(id="sample", name="테스트 기관", region="전남", type="html_board")]

    def fake_collect(source, limit):
        return [
            PressRelease(
                source_id=source.id,
                source_name=source.name,
                region=source.region,
                title="보관 기준 이전 원문",
                url="https://example.com/retention-old",
                content="기준 이전 원문입니다.",
                published_at="2026-06-24",
            ),
            PressRelease(
                source_id=source.id,
                source_name=source.name,
                region=source.region,
                title="보관 기준 안 원문",
                url="https://example.com/retention-new",
                content="기준 안 원문입니다.",
                published_at="2026-06-25",
            ),
            PressRelease(
                source_id=source.id,
                source_name=source.name,
                region=source.region,
                title="게시일 없는 원문",
                url="https://example.com/retention-no-date",
                content="게시일 없는 원문입니다.",
                published_at=None,
            ),
        ]

    monkeypatch.setattr("news_summary.service.load_sources", lambda config_path: sources)
    monkeypatch.setattr("news_summary.service.collect_source", fake_collect)
    monkeypatch.setattr("news_summary.service.collection_retention_cutoff_date", lambda: date(2026, 6, 25))
    monkeypatch.setattr("news_summary.service.repair_missing_published_dates", lambda store, source, limit=20: 0)

    messages = collect_enabled_sources(store, Path("unused.yaml"), limit=3)

    with store.connect() as conn:
        titles = [row["title"] for row in conn.execute("SELECT title FROM press_releases ORDER BY title").fetchall()]
    status = store.latest_source_collection_statuses()["sample"]

    assert titles == ["게시일 없는 원문", "보관 기준 안 원문"]
    assert any("보관 기준 제외 1건" in message for message in messages)
    assert status["releases_found"] == 3
    assert status["inserted_count"] == 2


def test_store_deletes_old_press_releases_with_linked_drafts():
    db_path = Path(f"data/.test_storage_retention_delete_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    old_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="오래된 원문",
            url="https://example.com/delete-old",
            content="오래된 원문입니다.",
            published_at="2026.06.24 10:00",
        )
    )
    new_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="보관할 원문",
            url="https://example.com/delete-new",
            content="보관할 원문입니다.",
            published_at="2026-06-25",
        )
    )
    assert old_id is not None
    assert new_id is not None
    draft_id = store.add_article_draft(
        ArticleDraft(
            press_release_id=old_id,
            title="오래된 초안",
            body="본문입니다.",
            review_note="메모",
            model="gemini-3.5-flash:gemini",
        )
    )
    store.update_draft(draft_id, "오래된 초안 수정", "본문 수정", "메모", "needs_review")

    deleted = store.delete_press_releases_before("2026-06-25")

    assert deleted == {"press_releases": 1, "drafts": 1, "draft_history": 1}
    with store.connect() as conn:
        releases = conn.execute("SELECT title FROM press_releases").fetchall()
        drafts = conn.execute("SELECT title FROM article_drafts").fetchall()
        history = conn.execute("SELECT * FROM draft_history").fetchall()
    assert [row["title"] for row in releases] == ["보관할 원문"]
    assert drafts == []
    assert history == []


def test_collect_enabled_sources_classifies_connection_failures(monkeypatch):
    db_path = Path(f"data/.test_service_failure_reason_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    sources = [Source(id="timeout-source", name="응답 지연 기관", region="전남", type="html_board")]

    def fail_collect(source, limit):
        raise httpx.TimeoutException("timed out")

    monkeypatch.setattr("news_summary.service.load_sources", lambda config_path: sources)
    monkeypatch.setattr("news_summary.service.collect_source", fail_collect)

    messages = collect_enabled_sources(store, Path("unused.yaml"), limit=3)
    status = store.latest_source_collection_statuses()["timeout-source"]

    assert "수집 실패" in messages[0]
    assert status["status"] == "failed"
    assert status["failure_stage"] == "외부 사이트 응답 지연"
    assert status["failure_reason"] == "응답 지연 또는 타임아웃"


def test_collect_enabled_sources_retries_transient_dns_failures(monkeypatch):
    db_path = Path(f"data/.test_service_dns_retry_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    sources = [Source(id="dns-source", name="DNS 임시 장애 기관", region="전남", type="html_board")]
    calls = {"count": 0}

    def collect_after_dns_retry(source, limit):
        calls["count"] += 1
        if calls["count"] == 1:
            raise httpx.ConnectError("[Errno 11002] getaddrinfo failed")
        return [
            PressRelease(
                source_id=source.id,
                source_name=source.name,
                region=source.region,
                title="DNS 복구 보도자료",
                url="https://example.com/dns-recovered",
                content="DNS 장애가 복구된 뒤 수집된 보도자료입니다.",
            )
        ]

    monkeypatch.setattr("news_summary.service.load_sources", lambda config_path: sources)
    monkeypatch.setattr("news_summary.service.collect_source", collect_after_dns_retry)
    monkeypatch.setattr("news_summary.service.repair_missing_published_dates", lambda store, source, limit=20: 0)
    monkeypatch.setattr("news_summary.service.TRANSIENT_COLLECTION_RETRY_DELAY_SECONDS", 0)

    messages = collect_enabled_sources(store, Path("unused.yaml"), limit=3)
    status = store.latest_source_collection_statuses()["dns-source"]

    assert calls["count"] == 2
    assert any("자동 재검증 통과" in message for message in messages)
    assert "새 원문 1건" in messages[-1]
    assert status["status"] == "ok"
    assert status["failure_stage"] == ""
    assert "자동 재검증 통과" in status["message"]


def test_collect_enabled_sources_retries_tls_timeouts(monkeypatch):
    db_path = Path(f"data/.test_service_tls_retry_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    sources = [Source(id="tls-source", name="TLS 지연 기관", region="전남", type="html_board")]
    calls = {"count": 0}

    def collect_after_tls_retry(source, limit):
        calls["count"] += 1
        if calls["count"] == 1:
            raise httpx.ConnectTimeout("TLS 연결 시간 초과")
        return [
            PressRelease(
                source_id=source.id,
                source_name=source.name,
                region=source.region,
                title="TLS 복구 보도자료",
                url="https://example.com/tls-recovered",
                content="TLS 연결 지연 뒤 다시 수집된 보도자료입니다.",
            )
        ]

    monkeypatch.setattr("news_summary.service.load_sources", lambda config_path: sources)
    monkeypatch.setattr("news_summary.service.collect_source", collect_after_tls_retry)
    monkeypatch.setattr("news_summary.service.repair_missing_published_dates", lambda store, source, limit=20: 0)
    monkeypatch.setattr("news_summary.service.TRANSIENT_COLLECTION_RETRY_DELAY_SECONDS", 0)

    messages = collect_enabled_sources(store, Path("unused.yaml"), limit=3)
    status = store.latest_source_collection_statuses()["tls-source"]

    assert calls["count"] == 2
    assert any("자동 재검증 통과" in message for message in messages)
    assert "새 원문 1건" in messages[-1]
    assert status["status"] == "ok"
    assert status["failure_stage"] == ""


def test_collect_enabled_sources_retries_http_503_failures(monkeypatch):
    db_path = Path(f"data/.test_service_http_503_retry_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    sources = [Source(id="http-source", name="HTTP 임시 장애 기관", region="전남", type="html_board")]
    calls = {"count": 0}

    def collect_after_http_retry(source, limit):
        calls["count"] += 1
        if calls["count"] == 1:
            request = httpx.Request("GET", "https://example.com/http-503")
            response = httpx.Response(503, request=request)
            raise httpx.HTTPStatusError("Service Unavailable", request=request, response=response)
        return [
            PressRelease(
                source_id=source.id,
                source_name=source.name,
                region=source.region,
                title="HTTP 복구 보도자료",
                url="https://example.com/http-recovered",
                content="HTTP 503 이후 다시 수집된 보도자료입니다.",
            )
        ]

    monkeypatch.setattr("news_summary.service.load_sources", lambda config_path: sources)
    monkeypatch.setattr("news_summary.service.collect_source", collect_after_http_retry)
    monkeypatch.setattr("news_summary.service.repair_missing_published_dates", lambda store, source, limit=20: 0)
    monkeypatch.setattr("news_summary.service.TRANSIENT_COLLECTION_RETRY_DELAY_SECONDS", 0)

    messages = collect_enabled_sources(store, Path("unused.yaml"), limit=3)
    status = store.latest_source_collection_statuses()["http-source"]

    assert calls["count"] == 2
    assert any("자동 재검증 통과" in message for message in messages)
    assert "새 원문 1건" in messages[-1]
    assert status["status"] == "ok"
    assert status["failure_stage"] == ""


def test_collect_enabled_sources_uses_fallback_url_after_structure_failure(monkeypatch):
    db_path = Path(f"data/.test_service_fallback_url_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    sources = [
        Source(
            id="fallback-source",
            name="대체 URL 기관",
            region="전남",
            type="html_board",
            list_url="https://example.com/old-board",
            fallback_urls=["https://example.com/new-board"],
        )
    ]
    requested_urls: list[str] = []

    def collect_after_fallback(source, limit):
        requested_urls.append(source.list_url)
        if source.list_url == "https://example.com/old-board":
            raise CollectionError("목록에서 보도자료 후보를 찾지 못했습니다. 사이트 구조 변경 가능성")
        return [
            PressRelease(
                source_id=source.id,
                source_name=source.name,
                region=source.region,
                title="대체 URL 보도자료",
                url="https://example.com/fallback-recovered",
                content="대체 URL로 수집된 보도자료입니다.",
            )
        ]

    monkeypatch.setattr("news_summary.service.load_sources", lambda config_path: sources)
    monkeypatch.setattr("news_summary.service.collect_source", collect_after_fallback)
    monkeypatch.setattr("news_summary.service.repair_missing_published_dates", lambda store, source, limit=20: 0)

    messages = collect_enabled_sources(store, Path("unused.yaml"), limit=3)
    status = store.latest_source_collection_statuses()["fallback-source"]

    assert requested_urls == ["https://example.com/old-board", "https://example.com/new-board"]
    assert "새 원문 1건" in messages[-1]
    assert status["status"] == "ok"
    assert status["releases_found"] == 1


def test_store_normalizes_existing_published_at_metadata():
    db_path = Path(f"data/.test_storage_dates_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="yeongam",
            source_name="영암군",
            region="전남",
            title="영암군 소식",
            url="https://example.com/date-normalize",
            content="영암군은 새 사업을 추진한다고 밝혔다.",
            published_at="(이용우 / 2026-05-20 14:03)",
        )
    )
    assert release_id is not None

    store.init_db()

    with store.connect() as conn:
        row = conn.execute("SELECT published_at FROM press_releases WHERE id = ?", (release_id,)).fetchone()
    assert row["published_at"] == "2026-05-20 14:03"


def test_store_canonicalizes_press_release_urls_for_duplicate_detection():
    db_path = Path(f"data/.test_storage_canonical_urls_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    first_id = store.add_press_release(
        PressRelease(
            source_id="gwangju-city",
            source_name="광주광역시청 보도자료",
            region="광주",
            title="광주시 보도자료",
            url="https://www.gwangju.go.kr/boardView.do?pageId=www789&boardId=BD_0000000027&seq=22205&movePage=1&recordCnt=15",
            content="광주시는 시민 생활 안전을 위해 관련 교육과 현장 점검을 추진한다고 밝혔다.",
            published_at="2026-06-26",
        )
    )
    second_id = store.add_press_release(
        PressRelease(
            source_id="gwangju-city",
            source_name="광주광역시청 보도자료",
            region="광주",
            title="광주시 보도자료 수정",
            url="https://www.gwangju.go.kr/boardView.do?pageId=www789&boardId=BD_0000000027&seq=22205&movePage=1&recordCnt=30",
            content="광주시는 시민 생활 안전을 위해 관련 교육과 현장 점검을 추진한다고 설명했다.",
            published_at="2026-06-26",
        )
    )

    assert first_id is not None
    assert second_id is None
    with store.connect() as conn:
        rows = conn.execute("SELECT title, url FROM press_releases").fetchall()
    assert len(rows) == 1
    assert rows[0]["title"] == "광주시 보도자료 수정"
    assert "recordCnt" not in rows[0]["url"]
    assert "movePage" not in rows[0]["url"]


def test_store_merges_existing_press_release_urls_after_canonicalization():
    db_path = Path(f"data/.test_storage_merge_canonical_urls_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    with store.connect() as conn:
        for record_count in (15, 30):
            conn.execute(
                """
                INSERT INTO press_releases
                (source_id, source_name, region, title, url, content, published_at, collected_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "gwangju-city",
                    "광주광역시청 보도자료",
                    "광주",
                    f"광주시 보도자료 {record_count}",
                    f"https://www.gwangju.go.kr/boardView.do?pageId=www789&boardId=BD_0000000027&seq=22205&movePage=1&recordCnt={record_count}",
                    "광주시는 시민 생활 안전을 위해 관련 교육과 현장 점검을 추진한다고 밝혔다.",
                    "2026-06-26",
                    "2026-06-26T10:00:00+00:00",
                ),
            )

    store.init_db()

    with store.connect() as conn:
        rows = conn.execute("SELECT title, url FROM press_releases").fetchall()
    assert len(rows) == 1
    assert rows[0]["title"] == "광주시 보도자료 30"
    assert "recordCnt" not in rows[0]["url"]


def test_store_configures_sqlite_for_concurrent_app_usage():
    db_path = Path(f"data/.test_storage_pragmas_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    with store.connect() as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_store_reuses_existing_draft_for_same_press_release():
    db_path = Path(f"data/.test_storage_single_draft_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="테스트 군, 새 사업 추진",
            url="https://example.com/single-draft",
            content="테스트 군은 새 사업을 추진한다고 밝혔다.",
            published_at="2026-05-20",
        )
    )
    assert release_id is not None

    first_id = store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="첫 초안",
            body="본문입니다.",
            review_note="메모",
            model="gemini-3.5-flash:gemini",
        )
    )
    second_id = store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="중복 초안",
            body="중복 본문입니다.",
            review_note="중복 메모",
            model="gemini-3.5-flash:gemini",
        )
    )

    assert second_id == first_id
    assert store.counts()["drafts"] == 1
    assert store.get_draft(first_id)["title"] == "첫 초안"


def test_pending_press_releases_are_sorted_by_published_time_not_id():
    db_path = Path(f"data/.test_storage_pending_release_sort_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="먼저 저장된 오래된 원문",
            url="https://example.com/pending-old",
            content="테스트 군은 오래된 원문을 안내한다고 밝혔다.",
            published_at="2026-05-20 09:00",
        )
    )
    store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="나중에 저장된 최신 원문",
            url="https://example.com/pending-new",
            content="테스트 군은 최신 원문을 안내한다고 밝혔다.",
            published_at="2026-05-20 10:00",
        )
    )
    store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="게시일 없는 원문",
            url="https://example.com/pending-no-date",
            content="테스트 군은 게시일 없는 원문을 안내한다고 밝혔다.",
            published_at=None,
        )
    )

    assert [row["title"] for row in store.pending_press_releases(limit=10)] == [
        "나중에 저장된 최신 원문",
        "먼저 저장된 오래된 원문",
        "게시일 없는 원문",
    ]


def test_draft_pending_releases_for_date_filters_date_and_supports_oldest_first(monkeypatch):
    db_path = Path(f"data/.test_service_draft_date_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    older_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="오전 보도자료",
            url="https://example.com/date-old",
            content="테스트 군은 오전 보도자료를 안내한다고 밝혔다.",
            published_at="2026-06-26 09:00",
        )
    )
    newer_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="오후 보도자료",
            url="https://example.com/date-new",
            content="테스트 군은 오후 보도자료를 안내한다고 밝혔다.",
            published_at="2026-06-26 15:00",
        )
    )
    other_date_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="전날 보도자료",
            url="https://example.com/date-other",
            content="테스트 군은 전날 보도자료를 안내한다고 밝혔다.",
            published_at="2026-06-25 17:00",
        )
    )
    assert older_id is not None
    assert newer_id is not None
    assert other_date_id is not None
    generated_titles = []

    def fake_generate_draft(item_id, item, model=None, require_gemini=False):
        assert require_gemini is True
        generated_titles.append(item.title)
        return ArticleDraft(
            press_release_id=item_id,
            title=f"{item.title} 초안",
            body="첫 문단입니다.\n\n둘째 문단입니다.\n\n셋째 문단입니다.",
            review_note="메모",
            model="gemini-3.5-flash:gemini",
        )

    monkeypatch.setattr("news_summary.service.generate_draft", fake_generate_draft)

    messages = draft_pending_releases_for_date(
        store,
        "2026-06-26",
        limit=10,
        require_gemini=True,
        oldest_first=True,
    )

    assert generated_titles == ["오전 보도자료", "오후 보도자료"]
    assert messages == ["초안 #1 생성: 오전 보도자료 초안", "초안 #2 생성: 오후 보도자료 초안"]
    assert store.count_pending_press_releases_for_date("2026-06-26") == 0
    assert store.count_pending_press_releases_for_date("2026-06-25") == 1


def test_drafts_are_sorted_by_draft_activity_time_not_id():
    db_path = Path(f"data/.test_storage_draft_sort_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    newer_release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="먼저 저장된 원문",
            url="https://example.com/draft-sort-newer",
            content="테스트 군은 먼저 저장된 원문 내용을 안내한다고 밝혔다.",
            published_at="2026-05-20",
        )
    )
    older_release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="나중에 저장된 원문",
            url="https://example.com/draft-sort-older",
            content="테스트 군은 나중에 저장된 원문 내용을 안내한다고 밝혔다.",
            published_at="2026-05-20",
        )
    )
    assert newer_release_id is not None
    assert older_release_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=newer_release_id,
            title="생성일이 최신인 초안",
            body="본문입니다.",
            review_note="메모",
            model="gemini-3.5-flash:gemini",
            created_at="2026-05-20T10:00:00+00:00",
        )
    )
    store.add_article_draft(
        ArticleDraft(
            press_release_id=older_release_id,
            title="id는 크지만 생성일이 오래된 초안",
            body="본문입니다.",
            review_note="메모",
            model="gemini-3.5-flash:gemini",
            created_at="2026-05-20T09:00:00+00:00",
        )
    )

    assert [row["title"] for row in store.recent_drafts(limit=10)] == [
        "생성일이 최신인 초안",
        "id는 크지만 생성일이 오래된 초안",
    ]
    assert [row["title"] for row in store.drafts(limit=10)] == [
        "생성일이 최신인 초안",
        "id는 크지만 생성일이 오래된 초안",
    ]
    assert [row["title"] for row in store.drafts_by_source("sample", limit=10)] == [
        "생성일이 최신인 초안",
        "id는 크지만 생성일이 오래된 초안",
    ]


def test_store_keeps_existing_published_at_when_recrawl_has_no_date():
    db_path = Path(f"data/.test_storage_keep_date_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    url = "https://example.com/keep-date"
    release_id = store.add_press_release(
        PressRelease(
            source_id="shinan",
            source_name="신안군",
            region="전남",
            title="신안군 소식",
            url=url,
            content="신안군은 새 사업을 추진한다고 밝혔다.",
            published_at="2026-05-11 17:28:00",
        )
    )
    assert release_id is not None

    store.add_press_release(
        PressRelease(
            source_id="shinan",
            source_name="신안군",
            region="전남",
            title="신안군 소식",
            url=url,
            content="신안군은 새 사업을 다시 안내했다.",
            published_at=None,
        )
    )

    with store.connect() as conn:
        row = conn.execute("SELECT published_at FROM press_releases WHERE id = ?", (release_id,)).fetchone()
    assert row["published_at"] == "2026-05-11 17:28:00"


def test_press_releases_are_sorted_by_published_time_not_collection_order():
    db_path = Path(f"data/.test_storage_release_sort_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="먼저 수집된 오래된 보도자료",
            url="https://example.com/old-first",
            content="테스트 군은 먼저 수집된 오래된 보도자료를 안내한다고 밝혔다.",
            published_at="2026-05-19 09:00",
            collected_at="2026-05-20T10:00:00+00:00",
        )
    )
    store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="나중에 수집된 최신 보도자료",
            url="https://example.com/new-second",
            content="테스트 군은 나중에 수집된 최신 보도자료를 안내한다고 밝혔다.",
            published_at="2026-05-20 08:00",
            collected_at="2026-05-20T09:00:00+00:00",
        )
    )
    store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="게시일 없는 원문",
            url="https://example.com/no-date",
            content="테스트 군은 게시일이 없는 원문을 안내한다고 밝혔다.",
            published_at=None,
            collected_at="2026-05-21T09:00:00+00:00",
        )
    )

    releases = store.press_releases(limit=10)
    source_releases = store.press_releases_by_source("sample", limit=10)

    expected = ["나중에 수집된 최신 보도자료", "먼저 수집된 오래된 보도자료", "게시일 없는 원문"]
    assert [row["title"] for row in releases] == expected
    assert [row["title"] for row in source_releases] == expected


def test_repair_missing_published_dates_reads_detail_registration_date(monkeypatch):
    db_path = Path(f"data/.test_repair_dates_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="shinan-county",
            source_name="신안군청 보도자료/해명",
            region="전남 신안",
            title="신안군 소식",
            url="https://example.com/shinan/141205",
            content="신안군은 나눔 봉사를 진행했다고 밝혔다.",
            published_at=None,
        )
    )
    assert release_id is not None

    class FakeResponse:
        text = """
        <table class="show_form">
          <tr><th><label>등록일</label></th><td><span>2026-05-08 13:08:00</span></td></tr>
          <tr><th><label>내용</label></th><td>본문</td></tr>
        </table>
        """

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def get(self, url):
            assert url == "https://example.com/shinan/141205"
            return FakeResponse()

    monkeypatch.setattr("news_summary.service.httpx.Client", FakeClient)
    source = Source(
        id="shinan-county",
        name="신안군청 보도자료/해명",
        region="전남 신안",
        type="html_board",
        selectors={"detail_published_at": ".show_form"},
    )

    repaired = repair_missing_published_dates(store, source)

    assert repaired == 1
    with store.connect() as conn:
        row = conn.execute("SELECT published_at FROM press_releases WHERE id = ?", (release_id,)).fetchone()
    assert row["published_at"] == "2026-05-08 13:08:00"


def test_collection_cycle_returns_freed_heap_to_the_os(monkeypatch):
    """회차가 펼친 힙을 OS에 돌려주지 않으면 RSS가 계단식으로 올라 512MB에서 죽는다.

    2026-08-29 OOM 재시작 대응이다. 파이썬이 free해도 glibc가 arena에 쥐고 있어
    회차마다 +50~150MB가 남았다. **성공·실패 어느 쪽으로 끝나도 반납해야 한다** —
    실패한 회차도 이미 메모리를 다 쓴 뒤이고, 오히려 그쪽이 더 위험하다.
    """
    db_path = Path(f"data/.test_collect_heap_release_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    calls: list[str] = []

    def _fake_release() -> bool:
        calls.append("released")
        return True

    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [])
    monkeypatch.setattr("news_summary.scheduler.release_free_heap", _fake_release)

    monkeypatch.setattr("news_summary.scheduler.collect_and_draft_cycle", lambda *args, **kwargs: ["수집 완료"])
    collector = AutoCollector(store, Path("unused.yaml"))
    collector.run_once(label="자동 수집")

    assert calls == ["released"], "정상 회차 뒤에 힙을 반납하지 않았다"

    def _boom(*args, **kwargs):
        raise RuntimeError("수집 실패")

    monkeypatch.setattr("news_summary.scheduler.collect_and_draft_cycle", _boom)
    collector.run_once(label="자동 수집")

    assert calls == ["released", "released"], "실패한 회차 뒤에 힙을 반납하지 않았다"


def test_auto_collector_tracks_last_automatic_finish_separately(monkeypatch):
    db_path = Path(f"data/.test_auto_collect_metadata_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [])
    monkeypatch.setattr("news_summary.scheduler.collect_and_draft_cycle", lambda *args, **kwargs: ["수집 완료"])

    collector = AutoCollector(store, Path("unused.yaml"))
    collector.run_once(label="수동 재수집")

    assert collector.snapshot().last_finished_at is not None
    assert collector.snapshot().last_auto_finished_at is None

    collector.run_once(label="자동 수집")
    last_auto_finished_at = collector.snapshot().last_auto_finished_at

    assert last_auto_finished_at is not None
    restored = AutoCollector(store, Path("unused.yaml"))
    assert restored.snapshot().last_auto_finished_at == last_auto_finished_at


def test_auto_collector_refreshes_operations_snapshots_after_collection(monkeypatch):
    db_path = Path(f"data/.test_auto_collect_report_refresh_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    source = Source(id="gangjin-county", name="강진군청 보도자료", region="전남 강진", type="html_board")

    store.add_press_release(
        PressRelease(
            source_id=source.id,
            source_name=source.name,
            region=source.region,
            title="이전 강진 원문",
            url="https://example.com/gangjin-old",
            content="이전 업무일 원문입니다.",
            published_at="2026-07-07",
        )
    )
    store.record_source_collection_status(
        source.id,
        source.name,
        "failed",
        "강진군청 보도자료 수집 실패",
        failure_stage="외부 사이트 응답 지연",
        failure_reason="TLS 연결 시간 초과",
    )
    store.set_app_metadata(
        AUTO_COLLECTION_ANOMALY_STATUS_KEY,
        json.dumps({"issue_count": 1, "status_level": "warning", "issues": [{"source_id": source.id}]}),
    )

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 8, 12, 0, tzinfo=timezone(timedelta(hours=9)))
            return value if tz is None else value.astimezone(tz)

    def fake_collect_and_draft_cycle(*args, **kwargs):
        store.add_press_release(
            PressRelease(
                source_id=source.id,
                source_name=source.name,
                region=source.region,
                title="오늘 강진 원문",
                url="https://example.com/gangjin-today",
                content="오늘 수집된 원문입니다.",
                published_at="2026-07-08",
            )
        )
        store.record_source_collection_status(
            source.id,
            source.name,
            "ok",
            "원문 검증 통과 1건, 새로 저장 1건",
            releases_found=1,
            inserted_count=1,
        )
        return ["수집 완료"]

    monkeypatch.setattr("news_summary.scheduler.datetime", FixedDatetime)
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [source])
    monkeypatch.setattr("news_summary.scheduler.collect_and_draft_cycle", fake_collect_and_draft_cycle)

    collector = AutoCollector(store, Path("unused.yaml"))
    collector.run_once(label="자동 수집")

    anomaly = json.loads(store.get_app_metadata(AUTO_COLLECTION_ANOMALY_STATUS_KEY) or "{}")
    daily_report = json.loads(store.get_app_metadata(AUTO_DAILY_REPORT_KEY) or "{}")
    operations_summary = json.loads(store.get_app_metadata(AUTO_OPERATIONS_SUMMARY_STATUS_KEY) or "{}")

    assert anomaly["issue_count"] == 0
    assert daily_report["today_releases"] == 1
    assert daily_report["failed_sources"] == 0
    assert operations_summary["anomaly_count"] == 0
    assert operations_summary["today_active_sources"] == 1


def test_auto_collector_waits_until_the_next_hourly_boundary():
    exact_hour = datetime(2026, 5, 21, 9, 0, tzinfo=timezone.utc)
    middle_of_hour = datetime(2026, 5, 21, 9, 20, 10, tzinfo=timezone.utc)
    almost_next_hour = datetime(2026, 5, 21, 9, 59, 59, 500000, tzinfo=timezone.utc)

    assert _next_hourly_run_at(exact_hour) == exact_hour
    assert _next_hourly_run_at(middle_of_hour) == datetime(2026, 5, 21, 10, 0, tzinfo=timezone.utc)
    assert _wait_seconds_until(_next_hourly_run_at(middle_of_hour), now=middle_of_hour) == 2390
    assert _wait_seconds_until(_next_hourly_run_at(almost_next_hour), now=almost_next_hour) == 1


def test_auto_collector_interval_is_fixed_to_hourly_boundary(monkeypatch):
    db_path = Path(f"data/.test_auto_collect_fixed_interval_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_INTERVAL_SECONDS", "600")
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [])

    collector = build_auto_collector_from_env(store, Path("unused.yaml"))

    assert collector is not None
    assert collector.snapshot().interval_seconds == 3600
    assert collector.snapshot().collect_limit == DEFAULT_AUTO_COLLECT_LIMIT


def test_auto_collector_default_collect_limit_covers_full_board_pages(monkeypatch):
    db_path = Path(f"data/.test_auto_collect_default_limit_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    monkeypatch.delenv("NEWS_SUMMARY_AUTO_COLLECT_LIMIT", raising=False)
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [])

    collector = build_auto_collector_from_env(store, Path("unused.yaml"))

    assert collector is not None
    assert collector.snapshot().collect_limit == 30


def test_auto_collector_enabled_state_can_be_persisted(monkeypatch):
    db_path = Path(f"data/.test_auto_collect_enabled_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_COLLECT", "false")
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [])

    collector = build_auto_collector_from_env(store, Path("unused.yaml"))

    assert collector is not None
    assert collector.snapshot().enabled is False

    collector.set_enabled(True)
    restored = build_auto_collector_from_env(store, Path("unused.yaml"))

    assert restored is not None
    assert restored.snapshot().enabled is True


def test_auto_collector_snapshot_reports_thread_alive(monkeypatch):
    db_path = Path(f"data/.test_auto_collect_thread_alive_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    monkeypatch.setenv("NEWS_SUMMARY_STARTUP_CATCHUP", "false")
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [])

    collector = AutoCollector(store, Path("unused.yaml"), enabled=True)

    assert collector.snapshot().thread_alive is False

    collector.start()
    try:
        assert collector.snapshot().thread_alive is True
    finally:
        collector.stop()
        if collector._thread:
            collector._thread.join(timeout=1)


def test_auto_collector_ensure_running_restarts_missing_thread(monkeypatch):
    db_path = Path(f"data/.test_auto_collect_ensure_thread_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    monkeypatch.setenv("NEWS_SUMMARY_STARTUP_CATCHUP", "false")
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [])

    collector = AutoCollector(store, Path("unused.yaml"), enabled=True)

    assert collector.snapshot().thread_alive is False
    assert collector.ensure_running() is True
    try:
        assert collector.snapshot().thread_alive is True
        assert collector.ensure_running() is False
    finally:
        collector.stop()
        if collector._thread:
            collector._thread.join(timeout=1)


def test_backup_verification_skips_a_file_it_already_checked(monkeypatch, tmp_path):
    """검증은 압축을 통째로 풀고(testzip) Postgres면 덤프 전체를 json.load 한다.

    백업은 24시간마다 만들어지는데 이 단계는 유지보수 주기(15분)마다 돈다 —
    같은 파일을 **하루 96번** 그렇게 하고 있었다(2026-08-11 감사).
    """
    from news_summary import scheduler as scheduler_module

    db_path = Path(f"data/.test_backup_reverify_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    backup_file = backup_dir / "backup-2026-08-11.zip"
    backup_file.write_bytes(b"PK\x03\x04 pretend archive")
    monkeypatch.setenv("NEWS_SUMMARY_BACKUP_DIR", str(backup_dir))

    calls = {"count": 0}

    def counting_verify(path):
        calls["count"] += 1
        return {"ok": True, "status_label": "검증 정상", "message": "확인했습니다.", "checked_sqlite": True}

    monkeypatch.setattr(scheduler_module, "verify_backup", counting_verify)
    collector = AutoCollector(store, Path("unused.yaml"), enabled=True)

    collector._verify_latest_backup_once()
    collector._verify_latest_backup_once()
    collector._verify_latest_backup_once()

    assert calls["count"] == 1, f"같은 백업을 {calls['count']}번 검증했다"

    # 백업이 새로 만들어지면 다시 검증해야 한다.
    backup_file.write_bytes(b"PK\x03\x04 a different archive entirely")
    collector._verify_latest_backup_once()

    assert calls["count"] == 2, "새 백업인데 검증을 건너뛰었다"


def test_backup_verification_still_reports_a_failure_it_remembered(monkeypatch, tmp_path):
    """건너뛰더라도 실패는 계속 보고해야 한다 — 조용해지면 손상을 놓친다."""
    from news_summary import scheduler as scheduler_module

    db_path = Path(f"data/.test_backup_reverify_fail_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    (backup_dir / "backup-2026-08-11.zip").write_bytes(b"PK\x03\x04 broken")
    monkeypatch.setenv("NEWS_SUMMARY_BACKUP_DIR", str(backup_dir))
    monkeypatch.setattr(
        scheduler_module,
        "verify_backup",
        lambda path: {"ok": False, "status_label": "백업 손상", "message": "압축이 깨졌습니다.", "checked_sqlite": False},
    )
    collector = AutoCollector(store, Path("unused.yaml"), enabled=True)

    first = collector._verify_latest_backup_once()
    second = collector._verify_latest_backup_once()

    assert first and "확인 필요" in first
    assert second and "확인 필요" in second, "두 번째 주기에서 실패가 조용해졌다"


def _staleness_release(source, published_at, number=0):
    return PressRelease(
        source_id=source.id,
        source_name=source.name,
        region=source.region,
        title=f"정체 점검 원문 {number}",
        url=f"https://example.com/latest-published-{source.id}-{number}",
        content="최신 게시일 기록 시험용 본문입니다.",
        published_at=published_at,
    )


def test_record_source_latest_published_keeps_the_newest_date_and_ignores_future_typos():
    """기관 목록에서 가장 최근 게시일을 기관별 키에 남긴다. 미래 날짜(오타)는 무시해야 정체가 영영 안 잡히는 일이 없다."""
    from news_summary.service import LOCAL_TZ, SOURCE_LATEST_PUBLISHED_PREFIX, record_source_latest_published

    db_path = Path(f"data/.test_latest_published_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    source = Source(id="sample", name="테스트 기관", region="전남", type="html_board")
    today = datetime.now(LOCAL_TZ).date()
    releases = [
        _staleness_release(source, (today - timedelta(days=5)).isoformat(), 1),
        _staleness_release(source, (today - timedelta(days=2)).isoformat() + " 10:30", 2),
        _staleness_release(source, "2099-01-01", 3),
        _staleness_release(source, "미정", 4),
        _staleness_release(source, None, 5),
    ]

    result = record_source_latest_published(store, source, releases)

    assert result == today - timedelta(days=2)
    stored = json.loads(store.get_app_metadata(SOURCE_LATEST_PUBLISHED_PREFIX + "sample"))
    assert stored["latest"] == (today - timedelta(days=2)).isoformat()
    assert "checked_at" in stored


def test_record_source_latest_published_keeps_the_previous_value_when_no_date_parses():
    from news_summary.service import SOURCE_LATEST_PUBLISHED_PREFIX, record_source_latest_published

    db_path = Path(f"data/.test_latest_published_keep_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    source = Source(id="sample", name="테스트 기관", region="전남", type="html_board")
    key = SOURCE_LATEST_PUBLISHED_PREFIX + "sample"
    store.set_app_metadata(key, json.dumps({"latest": "2026-10-22", "checked_at": "2026-11-23T00:00:00+00:00"}))

    assert record_source_latest_published(store, source, []) is None
    assert record_source_latest_published(store, source, [_staleness_release(source, "미정")]) is None

    assert json.loads(store.get_app_metadata(key))["latest"] == "2026-10-22"


def test_record_source_latest_published_never_raises_when_the_store_fails():
    """기록은 부가 작업이다 — 저장이 실패해도 수집의 성공·실패 판정을 바꾸지 않는다."""
    from news_summary.service import record_source_latest_published

    class BrokenStore:
        def set_app_metadata(self, key, value):
            raise RuntimeError("DB 연결 끊김")

    source = Source(id="sample", name="테스트 기관", region="전남", type="html_board")
    releases = [_staleness_release(source, "2026-11-20")]

    assert record_source_latest_published(BrokenStore(), source, releases) is None


def test_collect_enabled_sources_records_the_latest_published_date_before_retention_filtering(monkeypatch):
    """보관 필터가 지운 오래된 글만 있어도 목록 기준 최신 게시일은 남는다(정체 감지의 재료)."""
    from news_summary.service import SOURCE_LATEST_PUBLISHED_PREFIX

    db_path = Path(f"data/.test_latest_published_collect_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    sources = [Source(id="sample", name="테스트 기관", region="전남", type="html_board")]

    def fake_collect(source, limit):
        return [
            _staleness_release(source, "2026-10-22", 1),
            _staleness_release(source, "2026-10-20", 2),
        ]

    monkeypatch.setattr("news_summary.service.load_sources", lambda config_path: sources)
    monkeypatch.setattr("news_summary.service.collect_source", fake_collect)
    monkeypatch.setattr("news_summary.service.collection_retention_cutoff_date", lambda: date(2026, 11, 17))
    monkeypatch.setattr("news_summary.service.repair_missing_published_dates", lambda store, source, limit=20: 0)

    collect_enabled_sources(store, Path("unused.yaml"), limit=3)

    with store.connect() as conn:
        stored_rows = conn.execute("SELECT COUNT(*) AS count FROM press_releases").fetchone()["count"]
    assert stored_rows == 0  # 둘 다 보관 기간 밖이라 저장되지 않았다
    assert json.loads(store.get_app_metadata(SOURCE_LATEST_PUBLISHED_PREFIX + "sample"))["latest"] == "2026-10-22"


def _per_source_setup(monkeypatch, source_ids, events, preseeded_urls=()):
    """기관 여러 곳을 가짜로 수집하는 환경. 수집·변환 호출 순서를 events에 남긴다."""
    db_path = Path(f"data/.test_service_per_source_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    sources = [Source(id=sid, name=f"기관 {sid}", region="전남", type="html_board") for sid in source_ids]

    def fake_collect(source, limit):
        events.append(f"collect:{source.id}")
        return [
            PressRelease(
                source_id=source.id,
                source_name=source.name,
                region=source.region,
                title=f"{source.id} 보도자료",
                url=f"https://example.com/per-source/{source.id}",
                content="기관별 즉시 변환 시험용 본문입니다. " * 3,
                published_at="2026-11-25",
            )
        ]

    for url in preseeded_urls:
        store.add_press_release(
            PressRelease(
                source_id="pre",
                source_name="기존",
                region="전남",
                title="이미 있는 원문",
                url=url,
                content="이미 저장된 원문입니다. " * 3,
                published_at="2026-11-25",
            )
        )
    monkeypatch.setattr("news_summary.service.load_sources", lambda config_path: sources)
    monkeypatch.setattr("news_summary.service.collect_source", fake_collect)
    monkeypatch.setattr("news_summary.service.collection_retention_cutoff_date", lambda: date(2026, 11, 1))
    monkeypatch.setattr("news_summary.service.repair_missing_published_dates", lambda store, source, limit=20: 0)
    return store


def test_collect_enabled_sources_calls_after_source_inserted_only_for_sources_with_new_releases(monkeypatch):
    events: list[str] = []
    store = _per_source_setup(
        monkeypatch, ["s1", "s2", "s3"], events, preseeded_urls=["https://example.com/per-source/s2"]
    )

    def after(source, new_count):
        events.append(f"after:{source.id}:{new_count}")
        return [f"변환 {source.id}"]

    messages = collect_enabled_sources(store, Path("unused.yaml"), limit=3, after_source_inserted=after)

    # s2는 이미 저장된 글이라 새 글이 0건 — 호출하지 않는다. 변환은 다음 기관 수집보다 먼저 끝난다.
    assert events == ["collect:s1", "after:s1:1", "collect:s2", "collect:s3", "after:s3:1"]
    assert "변환 s1" in messages and "변환 s3" in messages


def test_collect_enabled_sources_keeps_collecting_when_the_after_source_hook_fails(monkeypatch):
    """변환 쪽 문제로 나머지 기관의 수집이 중단되면 안 된다."""
    events: list[str] = []
    store = _per_source_setup(monkeypatch, ["s1", "s2", "s3"], events)

    def after(source, new_count):
        raise RuntimeError("초안 변환 중 예상 못한 오류")

    collect_enabled_sources(store, Path("unused.yaml"), limit=3, after_source_inserted=after)

    assert events == ["collect:s1", "collect:s2", "collect:s3"]
    with store.connect() as conn:
        stored = conn.execute("SELECT COUNT(*) AS count FROM press_releases").fetchone()["count"]
    assert stored == 3


def test_collect_and_draft_cycle_drafts_each_source_before_collecting_the_next(monkeypatch):
    """2026-11-25 실측: 23개 기관을 다 수집한 뒤에야 변환해 먼저 수집된 글이 회차 끝까지 11분 미변환이었다."""
    from news_summary.service import collect_and_draft_cycle

    events: list[str] = []
    store = _per_source_setup(monkeypatch, ["s1", "s2"], events)

    def fake_generate(item_id, item, model=None, require_gemini=False):
        events.append(f"draft:{item.source_id}")
        return ArticleDraft(press_release_id=item_id, title=item.title, body="초안 본문", review_note="", model="test")

    monkeypatch.setattr("news_summary.service.generate_draft", fake_generate)

    messages = collect_and_draft_cycle(store, Path("unused.yaml"), collect_limit=3, draft_limit=50)

    assert events == ["collect:s1", "draft:s1", "collect:s2", "draft:s2"]
    assert len(store.drafts(limit=10)) == 2
    assert store.pending_press_release_summary(limit=1)["total"] == 0
    # 회차 끝의 일괄 변환은 안전망으로 남아 있고, 이미 다 변환했으니 할 일이 없다고 알린다.
    assert "초안을 만들 새 원문이 없습니다." in messages


def test_collect_and_draft_cycle_still_drafts_leftovers_at_the_end(monkeypatch):
    """기관별 변환이 한도(25건)나 오류로 못 한 글은 회차 끝 일괄 변환이 맡는다."""
    from news_summary.service import collect_and_draft_cycle

    events: list[str] = []
    store = _per_source_setup(monkeypatch, ["s1", "s2"], events)
    calls = {"n": 0}

    def flaky_generate(item_id, item, model=None, require_gemini=False):
        calls["n"] += 1
        if calls["n"] == 1:  # 기관 s1의 인라인 변환이 처음 한 번 실패한다
            raise RuntimeError("일시 오류")
        events.append(f"draft:{item.source_id}")
        return ArticleDraft(press_release_id=item_id, title=item.title, body="초안 본문", review_note="", model="test")

    monkeypatch.setattr("news_summary.service.generate_draft", flaky_generate)

    collect_and_draft_cycle(store, Path("unused.yaml"), collect_limit=3, draft_limit=50)

    # s1 인라인 변환은 실패했지만 s2 수집은 계속됐고, 두 글 모두 결국 변환됐다.
    assert [e for e in events if e.startswith("collect")] == ["collect:s1", "collect:s2"]
    assert len(store.drafts(limit=10)) == 2
    assert store.pending_press_release_summary(limit=1)["total"] == 0


def test_collect_and_draft_cycle_final_sweep_drafts_what_the_inline_call_could_not(monkeypatch):
    """마지막 기관의 인라인 변환이 실패하면 그 글은 회차 끝 일괄 변환으로만 변환된다 — 안전망이 실제로 일한다."""
    from news_summary.service import collect_and_draft_cycle

    events: list[str] = []
    store = _per_source_setup(monkeypatch, ["s1", "s2"], events)
    calls = {"n": 0}

    def fail_second(item_id, item, model=None, require_gemini=False):
        calls["n"] += 1
        if calls["n"] == 2:  # 기관 s2의 인라인 변환(전체 두 번째 호출)만 실패
            raise RuntimeError("일시 오류")
        events.append(f"draft:{item.source_id}")
        return ArticleDraft(press_release_id=item_id, title=item.title, body="초안 본문", review_note="", model="test")

    monkeypatch.setattr("news_summary.service.generate_draft", fail_second)

    messages = collect_and_draft_cycle(store, Path("unused.yaml"), collect_limit=3, draft_limit=50)

    assert events == ["collect:s1", "draft:s1", "collect:s2", "draft:s2"]
    assert calls["n"] == 3  # s1 인라인, s2 인라인(실패), s2 회차 끝 일괄
    assert "s2 보도자료" in messages[-1]  # 마지막 메시지는 회차 끝 일괄 변환이 만든 초안이다
    assert store.pending_press_release_summary(limit=1)["total"] == 0


def test_collect_and_draft_cycle_keeps_require_gemini_for_inline_and_final_drafting(monkeypatch):
    """자동 수집은 Gemini 필수다 — 인라인 호출이 이 인자를 빼면 오류 때 규칙 기반 대체 초안이 영구 저장된다."""
    from news_summary.service import collect_and_draft_cycle

    events: list[str] = []
    store = _per_source_setup(monkeypatch, ["s1", "s2"], events)
    seen: list[bool] = []

    def record(item_id, item, model=None, require_gemini=False):
        seen.append(require_gemini)
        return ArticleDraft(press_release_id=item_id, title=item.title, body="초안 본문", review_note="", model="test")

    monkeypatch.setattr("news_summary.service.generate_draft", record)

    collect_and_draft_cycle(store, Path("unused.yaml"), collect_limit=3, draft_limit=50, require_gemini=True)

    assert seen == [True, True]


def test_collect_and_draft_cycle_reports_the_gemini_cooldown_once_not_per_source(monkeypatch):
    """쿨다운 중에는 기관마다 같은 안내가 쌓이면 상태 꼬리(최근 12줄)가 가려진다 — 회차 끝 일괄 변환이 한 번만 낸다."""
    from news_summary.service import collect_and_draft_cycle, gemini_cooldown_message, mark_gemini_cooldown

    events: list[str] = []
    store = _per_source_setup(monkeypatch, ["s1", "s2", "s3"], events)
    until = mark_gemini_cooldown(store, reason="시험용 쿨다운")

    def never(item_id, item, model=None, require_gemini=False):
        raise AssertionError("쿨다운 중에는 Gemini를 부르면 안 된다")

    monkeypatch.setattr("news_summary.service.generate_draft", never)

    messages = collect_and_draft_cycle(store, Path("unused.yaml"), collect_limit=3, draft_limit=50, require_gemini=True)

    assert messages.count(gemini_cooldown_message(until)) == 1
    assert events == ["collect:s1", "collect:s2", "collect:s3"]


def test_real_gemini_quota_error_starts_cooldown_and_stops_drafting(monkeypatch, tmp_path):
    # 작성기(writer)가 429를 '처리 가능 시간이 지나면 다시 시도합니다…' 안내 문장으로 바꿔 넘기면서(2026-07-09 3284230)
    # 이 판정이 찾는 '429'·'quota'·'요청 한도'가 사라졌다. 그래서 대기가 걸리지 않고 남은 원문마다 모델 2개씩
    # 계속 두드렸다(2026-12-10 18:26 한 번에 19건 실패, 쿨다운 없음). 가짜 오류 문구가 아니라 실제 작성기를 거친다.
    store = Store(tmp_path / "quota.sqlite")
    store.init_db()
    for index in range(3):
        store.add_press_release(
            PressRelease(
                source_id="sample",
                source_name="테스트 군청",
                region="전남",
                title=f"테스트 군, 새 사업 추진 {index}",
                url=f"https://example.com/press/real-quota-{index}",
                content="테스트 군은 새 사업을 추진한다고 밝혔다. 신청은 다음 달부터 가능하다.",
                published_at="2026-12-10",
            )
        )
    calls = []

    def always_quota(item_id, press_release, api_key, model_name):
        calls.append((item_id, model_name))
        raise RuntimeError("429 RESOURCE_EXHAUSTED quota exceeded")

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr("news_summary.writer._generate_gemini_draft", always_quota)
    monkeypatch.setattr("news_summary.service.DEFAULT_GEMINI_COOLDOWN_SECONDS", 60)

    messages = draft_pending_releases(store, limit=5, require_gemini=True)

    assert len({item_id for item_id, _model in calls}) == 1  # 첫 원문에서 멈춘다
    assert gemini_cooldown_until(store) is not None
    assert any("초안 생성을 다시 시도" in message for message in messages)
    assert len(store.pending_press_releases(5)) == 3


def test_daily_gemini_quota_is_named_in_queue_messages_and_cooldown(monkeypatch, tmp_path):
    # 일일 한도로 막히면 대기 안내·쿨다운 사유·실패 기록에 그 사실과 초기화 시각 안내가 남아야 한다(2026-12-11).
    from google.genai import errors

    store = Store(tmp_path / "daily-quota.sqlite")
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="테스트 군, 새 사업 추진",
            url="https://example.com/press/daily-quota",
            content="테스트 군은 새 사업을 추진한다고 밝혔다. 신청은 다음 달부터 가능하다.",
            published_at="2026-12-10",
        )
    )

    def daily(item_id, press_release, api_key, model_name):
        raise errors.ClientError(
            429,
            {
                "error": {
                    "code": 429,
                    "message": "You exceeded your current quota.",
                    "status": "RESOURCE_EXHAUSTED",
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                            "violations": [
                                {
                                    "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
                                    "quotaValue": "20",
                                }
                            ],
                        }
                    ],
                }
            },
        )

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr("news_summary.writer._generate_gemini_draft", daily)

    messages = draft_pending_releases(store, limit=5, require_gemini=True)

    held = next(message for message in messages if "초안 생성 대기" in message)
    assert "일일 한도" in held
    assert "오후 4~5시" in held
    assert gemini_cooldown_until(store) is not None
    assert store.get_app_metadata("gemini_cooldown_reason") == "Gemini 일일 한도 소진"
    with store.connect() as conn:
        failure = conn.execute(
            "SELECT message FROM draft_generation_failures WHERE press_release_id = ?", (release_id,)
        ).fetchone()
    assert "GenerateRequestsPerDayPerProjectPerModel-FreeTier" in failure[0]


def test_maintenance_poll_does_not_oversleep_when_due_in_under_a_second(monkeypatch, tmp_path):
    # 2026-12-11: 남은 시간을 int로 내려 0.x초 일찍 깨면 '아직 아님'으로 건너뛰고, 그다음 대기를 기본 600초로 잡았다.
    # Gemini 쿨다운이 06:11에 풀렸는데 대기열 처리는 06:21에야 돌았다(15분 주기도 실제로는 약 25분).
    store = Store(tmp_path / "poll.sqlite")
    store.init_db()
    collector = AutoCollector(store, Path("unused.yaml"), enabled=True, require_gemini=True)
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUEUE_DRAIN_INTERVAL_SECONDS", "900")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_RECOVERY_INTERVAL_SECONDS", "900")

    collector._next_maintenance_at = datetime.now(timezone.utc) + timedelta(milliseconds=400)
    assert collector._maintenance_poll_seconds() == 1

    collector._next_maintenance_at = datetime.now(timezone.utc) + timedelta(seconds=305.5)
    assert collector._maintenance_poll_seconds() == 306


def test_collector_failure_shows_only_exception_type_on_public_status(monkeypatch):
    # 공개 대시보드에 그대로 나가므로 DB 호스트 같은 예외 원문을 남기지 않는다(2026-12-30).
    db_path = Path(f"data/.test_collector_failure_text_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    collector = AutoCollector(store, Path("config/municipalities.yaml"), enabled=True, require_gemini=True)

    def fail_cycle(*args, **kwargs):
        raise RuntimeError("connection to server at secret-db.internal failed")

    monkeypatch.setattr("news_summary.scheduler.collect_and_draft_cycle", fail_cycle)

    collector.run_once(label="자동 수집")

    snapshot = collector.snapshot()
    assert "RuntimeError" in str(snapshot.last_error)
    assert "secret-db.internal" not in str(snapshot.last_error)
    assert "운영 로그" in str(snapshot.last_error)
