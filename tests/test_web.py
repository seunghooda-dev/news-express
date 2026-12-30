from datetime import date, datetime, timedelta, timezone
import io
import json
import os
import re
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from news_summary.models import ArticleDraft, PressRelease, PressReleaseAsset, Source
from news_summary.scheduler import (
    AUTO_COLLECTION_ANOMALY_STATUS_KEY,
    AUTO_DAILY_REPORT_KEY,
    AUTO_OPERATIONS_SUMMARY_STATUS_KEY,
    AUTO_QUEUE_DRAIN_STATUS_KEY,
    AUTO_SERVER_HEALTH_STATUS_KEY,
    AutoCollectorStatus,
)
from news_summary.storage import Store
from news_summary.web import (
    _asset_request_headers,
    _backup_health_payload,
    _collection_check_coverage_report,
    _date_warning,
    _db_health_report,
    _draft_conversion_coverage_report,
    _filter_drafts_by_review,
    _filter_drafts_by_date,
    _filter_drafts_by_query,
    _group_drafts_by_recent_dates,
    _max_asset_preview_bytes,
    _operations_snapshot_freshness_payload,
    _recovery_candidate_report,
    _service_health_summary,
    _source_coverage_report,
    _sort_drafts_latest_first,
    LOCAL_TZ,
    approval_checks,
    body_character_count,
    format_datetime_label,
    interval_label,
    model_badge_class,
    model_label,
    region_display_label,
    review_flags,
    source_display_label,
)
from news_summary.web import OPERATIONS_TABS


def operations_html(client, **params) -> str:
    """운영 관리 전체 화면(모든 탭)을 이어 붙여 돌려준다.

    2026-08-04에 운영 관리를 그룹별 탭으로 나눴다. 기존 테스트들은 "운영 관리에
    이 내용이 있다"를 검증하던 것이므로, 어느 탭에 있든 찾을 수 있게 한다.
    특정 탭에 있는지 자체를 검증하려면 client.get("/operations?tab=...")를 직접 쓴다.
    """
    parts = []
    for tab in OPERATIONS_TABS:
        response = client.get("/operations", query_string={"tab": tab["id"], **params})
        parts.append(response.data.decode("utf-8"))
    return "\n".join(parts)


def test_group_drafts_by_recent_dates_builds_five_daily_categories():
    drafts = [
        {
            "id": 1,
            "published_at": "2026-05-20 15:36",
            "created_at": "2026-05-20T07:00:00+00:00",
        },
        {
            "id": 2,
            "published_at": "2026-05-19",
            "created_at": "2026-05-20T07:00:00+00:00",
        },
        {
            "id": 3,
            "published_at": None,
            "created_at": "2026-05-18T15:00:00+00:00",
        },
        {
            "id": 4,
            "published_at": "2026-05-10",
            "created_at": "2026-05-20T07:00:00+00:00",
        },
    ]

    groups = _group_drafts_by_recent_dates(drafts, today=date(2026, 5, 20), days=5)

    assert [group["label"] for group in groups] == [
        "2026년 5월 20일 (오늘)",
        "2026년 5월 19일",
        "2026년 5월 18일",
        "2026년 5월 17일",
        "2026년 5월 16일",
    ]
    assert [len(group["drafts"]) for group in groups] == [1, 1, 1, 0, 0]
    assert groups[0]["iso_date"] == "2026-05-20"


def test_group_drafts_by_recent_dates_can_include_older_bucket():
    drafts = [
        {"id": 1, "published_at": "2026-05-20", "created_at": "2026-05-20T07:00:00+00:00"},
        {"id": 2, "published_at": "2026-05-10", "created_at": "2026-05-20T07:00:00+00:00"},
    ]

    groups = _group_drafts_by_recent_dates(drafts, today=date(2026, 5, 20), days=5, include_older=True)

    assert groups[-1]["label"] == "이전 검수 대기"
    assert groups[-1]["iso_date"] == ""
    assert [draft["id"] for draft in groups[-1]["drafts"]] == [2]


def test_group_drafts_by_recent_dates_can_use_created_date_for_dashboard():
    drafts = [
        {"id": 1, "published_at": "2026-05-10", "created_at": "2026-05-20T07:00:00+00:00"},
        {"id": 2, "published_at": "2026-05-20", "created_at": "2026-05-18T07:00:00+00:00"},
    ]

    groups = _group_drafts_by_recent_dates(drafts, today=date(2026, 5, 20), days=5, date_source="created")

    assert [draft["id"] for draft in groups[0]["drafts"]] == [1]
    assert [draft["id"] for draft in groups[2]["drafts"]] == [2]


def test_filter_drafts_by_date_uses_published_date_first():
    drafts = [
        {
            "id": 1,
            "published_at": "2026-05-20",
            "created_at": "2026-05-19T23:00:00+00:00",
        },
        {
            "id": 2,
            "published_at": None,
            "created_at": "2026-05-20T00:30:00+00:00",
        },
        {
            "id": 3,
            "published_at": "2026-05-19",
            "created_at": "2026-05-20T00:30:00+00:00",
        },
    ]

    filtered = _filter_drafts_by_date(drafts, date(2026, 5, 20))

    assert [draft["id"] for draft in filtered] == [1, 2]


def test_filter_drafts_by_query_searches_reporter_fields():
    drafts = [
        {
            "id": 1,
            "title": "해남 반값여행 접수",
            "source_name": "해남군",
            "region": "전남",
            "original_title": "땅끝해남 반값여행",
            "original_content": "관광객 환급",
            "review_note": "",
        },
        {
            "id": 2,
            "title": "함평 청렴 교육",
            "source_name": "함평군",
            "region": "전남",
            "original_title": "청렴 라이브",
            "original_content": "공직자 교육",
            "review_note": "",
        },
    ]

    filtered = _filter_drafts_by_query(drafts, "해남 환급")

    assert [draft["id"] for draft in filtered] == [1]


def test_review_flags_find_attention_reasons():
    draft = {
        "title": "신안군 행사 안내",
        "body": "신안군이 행사를 엽니다.",
        "review_note": "-",
        "model": "gemini-test:gemini",
        "original_title": "[카드뉴스] 신안군 행사 안내",
        "original_content": "짧은 카드뉴스 본문입니다.",
        "published_at": "(홍길동 / 2026-05-20)",
        "validation_note": "본문 90자, 제목 핵심어 1개 일치",
    }

    flags = review_flags(draft, duplicate_titles={"[카드뉴스] 신안군 행사 안내"})

    assert "게시일 확인" in flags
    assert "중복 제목" in flags
    assert "사진·카드뉴스" not in flags
    assert "원문 짧음" not in flags
    assert "메모 보강" not in flags


def test_filter_drafts_by_review_supports_attention_and_topic_filters():
    drafts = [
        {
            "id": 1,
            "title": "군민 지원금 신청",
            "body": "지원합니다.",
            "review_note": "확인 완료",
            "model": "gemini-test:gemini",
            "original_title": "군민 지원금 신청",
            "original_content": "군민 지원금 신청 접수를 시작한다. 대상자는 신청하면 된다.",
            "published_at": "2026-05-20",
            "validation_note": "본문 100자",
        },
        {
            "id": 2,
            "title": "사진뉴스",
            "body": "사진뉴스입니다.",
            "review_note": "-",
            "model": "gemini-test:gemini",
            "original_title": "〈사진뉴스〉 행사",
            "original_content": "짧음",
            "published_at": "담당자 2026-05-20",
            "validation_note": "본문 20자",
        },
    ]

    assert [draft["id"] for draft in _filter_drafts_by_review(drafts, "application", set())] == [1]
    assert [draft["id"] for draft in _filter_drafts_by_review(drafts, "support", set())] == [1]
    assert [draft["id"] for draft in _filter_drafts_by_review(drafts, "attention", set())] == [2]
    assert _date_warning(drafts[1]) == "게시일 앞 문구 확인"


def test_sort_drafts_latest_first_uses_published_date_before_id():
    drafts = [
        {"id": 10, "published_at": "2026-05-18", "created_at": "2026-05-20T00:00:00+00:00"},
        {"id": 11, "published_at": "2026-05-20", "created_at": "2026-05-18T00:00:00+00:00"},
        {"id": 12, "published_at": "담당자 2026-05-19", "created_at": "2026-05-21T00:00:00+00:00"},
    ]

    sorted_drafts = _sort_drafts_latest_first(drafts)

    assert [draft["id"] for draft in sorted_drafts] == [11, 12, 10]


def test_approval_checks_warn_before_approval():
    draft = {
        "title": "[뉴스 단신] 제목",
        "body": "[뉴스 단신] 제목\n\n본문",
        "review_note": "없음",
        "model": "gemini-test:gemini",
        "original_title": "모집 안내",
        "original_content": "군은 신청 대상자를 모집한다고 밝혔다.",
        "published_at": "담당자 2026-05-20",
        "validation_note": "본문 30자",
    }

    checks = approval_checks(draft, set())

    assert any(check["label"] == "주의 필요 표시 없음" and not check["ok"] for check in checks)
    assert any(check["label"] == "본문 3~4문단" and not check["ok"] for check in checks)
    assert any(check["label"] == "신청·모집 정보 반영" and not check["ok"] for check in checks)


def test_display_helpers_make_labels_readable():
    assert format_datetime_label("2026-05-20T07:30:00+00:00") == "2026.05.20 16:30"
    assert format_datetime_label("2026-05-20") == "2026.05.20"
    assert format_datetime_label("2026.05.14 13:56") == "2026.05.14 13:56"
    assert model_label("gemini-3.5-flash:gemini") == "Gemini Flash"
    assert model_label("gemini-3.1-flash-lite:gemini") == "Gemini Lite"
    assert model_badge_class("gemini-3.5-flash:gemini") == "badge-gemini-flash"
    assert model_badge_class("gemini-3.1-flash-lite:gemini") == "badge-gemini-lite"
    assert model_label("gpt-4.1-mini:rule-based") == "규칙 기반"
    assert interval_label(3600) == "매시간 정각"
    assert interval_label(7200) == "2시간마다"
    assert interval_label(600) == "10분마다"
    assert body_character_count("첫 문단\r\n둘째 문단") == len("첫 문단\n둘째 문단")
    assert body_character_count(None) == 0


def test_draft_detail_shows_body_character_count(monkeypatch):
    db_path = Path(f"data/.test_body_character_count_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    body = "첫 문단입니다.\n\n둘째 문단입니다.\n\n셋째 문단입니다."
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="글자수 테스트 원문",
            url="https://example.com/body-count",
            content="테스트 원문 내용입니다.",
            published_at="2026-05-20",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/body-count-photo.jpg",
                    title="현장 사진",
                    filename="body-count-photo.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    assert release_id is not None
    draft_id = store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="글자수 테스트 초안",
            body=body,
            review_note="메모",
            model="gemini-3.5-flash:gemini",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    html = client.get(f"/drafts/{draft_id}").data.decode("utf-8")

    assert "본문 총 글자수:" in html
    assert f'<span id="body-char-count-value">{body_character_count(body)}</span>자' in html
    assert 'body?.addEventListener("input", updateBodyCount);' in html
    assert '<details class="original original-details" open>' in html
    assert "originalDetails.open = false;" in html
    assert 'class="mobile-review-bar" aria-label="빠른 검수 작업"' not in html
    assert '<button type="submit" name="action" value="approved_next">승인 후 다음</button>' not in html
    assert 'class="mobile-review-spacer" aria-hidden="true"' not in html
    assert "승인 전 체크" not in html
    assert "수정 이력" not in html
    assert "첨부 사진/파일" in html
    assert "https://example.com/body-count-photo.jpg" in html
    assert "data-image-fallback" in html
    assert 'data-fallback-src="https://example.com/body-count-photo.jpg"' in html
    assert 'src="/press-releases/assets/' in html
    assert "/preview" in html
    assert "미리보기 없음" in html
    assert "fallbackAttempted" in html
    assert 'image.addEventListener("error", tryFallbackOrShow' in html
    assert "현장 사진" in html
    assert f'href="/press-releases/assets/' in html
    assert "다운로드" in html
    assert "이미지 없음" not in html
    assert html.index("본문 총 글자수:") < html.index("첨부 사진/파일") < html.index("검수 메모")


def test_base_template_versions_static_stylesheet(monkeypatch):
    db_path = Path(f"data/.test_static_asset_version_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_GIT_COMMIT", "abcdef1234567890")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    html = client.get("/").data.decode("utf-8")

    assert 'href="/static/app.css?v=abcdef1"' in html


def test_article_details_show_no_image_marker_when_only_file_assets(monkeypatch):
    db_path = Path(f"data/.test_no_image_marker_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="파일 첨부 테스트 원문",
            url="https://example.com/file-only",
            content="테스트 군은 파일 첨부 기능을 점검한다고 밝혔다.",
            published_at="2026-05-20",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/press-release.hwp",
                    title="보도자료 문서",
                    filename="press-release.hwp",
                    content_type="application/x-hwp",
                    asset_type="file",
                    is_image=False,
                )
            ],
        )
    )
    assert release_id is not None
    draft_id = store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="파일 첨부 테스트 초안",
            body="파일 첨부가 있는 테스트 기사입니다.",
            review_note="메모",
            model="gemini-3.5-flash:gemini",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    draft_html = client.get(f"/drafts/{draft_id}").data.decode("utf-8")
    release_html = client.get(f"/press-releases/{release_id}").data.decode("utf-8")

    for html in (draft_html, release_html):
        assert "첨부 사진/파일" in html
        assert "이미지 없음" in html
        assert "보도자료 문서" in html
        assert "press-release.hwp" in html
        assert f'href="/press-releases/assets/' in html
        assert "다운로드" in html


def test_drafts_list_shows_thumbnail_or_no_image_marker(monkeypatch):
    db_path = Path(f"data/.test_draft_list_thumbnails_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    image_release_id = store.add_press_release(
        PressRelease(
            source_id="gwangyang",
            source_name="광양시청 보도자료",
            region="전남 광양",
            title="이미지 포함 원문",
            url="https://example.com/image-release",
            content="광양시는 교육생을 모집한다고 밝혔다.",
            published_at="2026-05-20",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/gwangyang-thumb.jpg",
                    title="교육 현장 사진",
                    filename="gwangyang-thumb.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    no_image_release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="이미지 없는 원문",
            url="https://example.com/no-image-release",
            content="테스트 군은 보도자료를 배포했다고 밝혔다.",
            published_at="2026-05-19",
        )
    )
    assert image_release_id is not None
    assert no_image_release_id is not None
    image_draft_id = store.add_article_draft(
        ArticleDraft(
            press_release_id=image_release_id,
            title="광양시, 농산물 온라인 홍보 돕는 교육생 모집",
            body="본문입니다.",
            review_note="메모",
            model="gemini-3.5-flash:gemini",
        )
    )
    store.add_article_draft(
        ArticleDraft(
            press_release_id=no_image_release_id,
            title="이미지 없는 초안",
            body="본문입니다.",
            review_note="메모",
            model="gemini-3.5-flash:gemini",
        )
    )
    thumbnail_asset_id = store.press_release_assets(image_release_id)[0]["id"]
    thumbnail_src = f'src="/press-releases/assets/{thumbnail_asset_id}/preview"'

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    html = client.get("/drafts?status=needs_review").data.decode("utf-8")
    dashboard_html = client.get("/").data.decode("utf-8")

    assert 'class="row draft-row"' in html
    assert f'href="/drafts/{image_draft_id}"' in html
    assert thumbnail_src in html
    assert '<img src="https://example.com/gwangyang-thumb.jpg"' not in html
    assert 'data-image-fallback' in html
    assert 'data-fallback-src="https://example.com/gwangyang-thumb.jpg"' in html
    assert 'alt="교육 현장 사진"' in html
    assert "미리보기 없음" in html
    assert html.index(thumbnail_src) < html.index(
        "광양시, 농산물 온라인 홍보 돕는 교육생 모집"
    )
    assert "이미지 없음" in html
    assert 'class="row draft-row"' in dashboard_html
    assert f'href="/drafts/{image_draft_id}"' in dashboard_html
    assert thumbnail_src in dashboard_html
    assert '<img src="https://example.com/gwangyang-thumb.jpg"' not in dashboard_html
    assert 'data-image-fallback' in dashboard_html
    assert 'data-fallback-src="https://example.com/gwangyang-thumb.jpg"' in dashboard_html
    assert dashboard_html.index(thumbnail_src) < dashboard_html.index(
        "광양시, 농산물 온라인 홍보 돕는 교육생 모집"
    )


def test_dashboard_limits_pending_rows_but_counts_all_attention_items(monkeypatch):
    db_path = Path(f"data/.test_dashboard_pending_window_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    for index in range(25):
        release_id = store.add_press_release(
            PressRelease(
                source_id="sample",
                source_name="테스트 군청",
                region="전남",
                title=f"대시보드 속도 테스트 원문 {index}",
                url=f"https://example.com/dashboard-speed/{index}",
                content="테스트 군은 보도자료를 배포했다고 밝혔다.",
                published_at="2026-05-20",
                validation_note="제목 핵심어 0개" if index == 0 else "원문 제목과 본문 구조를 확인했습니다.",
            )
        )
        assert release_id is not None
        store.add_article_draft(
            ArticleDraft(
                press_release_id=release_id,
                title=f"대시보드 속도 테스트 초안 {index}",
                body="본문입니다.",
                review_note="메모",
                model="gemini-3.5-flash:gemini",
                created_at=f"2026-05-{index + 1:02d}T09:00:00+09:00",
            )
        )

    from news_summary import web as web_module

    limits = []
    original_listing = web_module._draft_rows_for_listing

    def listing_spy(*args, **kwargs):
        limits.append(kwargs.get("limit"))
        return original_listing(*args, **kwargs)

    monkeypatch.setattr(web_module, "_draft_rows_for_listing", listing_spy)
    monkeypatch.setattr(web_module, "_source_summaries", lambda store, config_path: [])
    app = web_module.create_app()
    app.testing = True

    html = app.test_client().get("/").data.decode("utf-8")

    assert limits[0] == web_module.DASHBOARD_PENDING_LIMIT + 1
    assert html.count('class="row draft-row"') == web_module.DASHBOARD_PENDING_LIMIT
    assert "<span>주의 필요</span><b>1</b>" in html


def test_dashboard_reuses_source_summary_cache(monkeypatch):
    db_path = Path(f"data/.test_dashboard_source_cache_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_DASHBOARD_SOURCE_CACHE_SECONDS", "60")
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    calls = []

    def fake_source_summaries(store, config_path):
        calls.append((store.display_location, str(config_path)))
        return []

    with web_module._dashboard_source_summary_cache_lock:
        web_module._dashboard_source_summary_cache.clear()
    monkeypatch.setattr(web_module, "_source_summaries", fake_source_summaries)
    app = web_module.create_app()
    app.testing = True
    client = app.test_client()

    assert client.get("/").status_code == 200
    assert client.get("/").status_code == 200
    assert len(calls) == 1


def test_article_views_hide_previously_saved_decorative_images(monkeypatch):
    db_path = Path(f"data/.test_hide_decorative_assets_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="gwangyang",
            source_name="광양시청 보도자료",
            region="전남 광양",
            title="장식 이미지 제외 테스트 원문",
            url="https://example.com/decorative-assets",
            content="광양시는 농업촬영 교육생을 모집한다고 밝혔다.",
            published_at="2026-05-20",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/images/main-banner.jpg",
                    title="시정 홍보 이미지",
                    filename="main-banner.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                ),
                PressReleaseAsset(
                    url="https://example.com/upload/editor/press-photo.jpg",
                    title="농업촬영 교육 사진",
                    filename="press-photo.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                ),
                PressReleaseAsset(
                    url="https://example.com/download?fileId=7&fileName=press.hwp",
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
    press_photo_asset_id = next(
        asset["id"] for asset in store.press_release_assets(release_id) if asset["filename"] == "press-photo.jpg"
    )
    draft_id = store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="광양시, 농업촬영 교육생 모집",
            body="본문입니다.",
            review_note="메모",
            model="gemini-3.5-flash:gemini",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    detail_html = client.get(f"/drafts/{draft_id}").data.decode("utf-8")
    drafts_html = client.get("/drafts?status=needs_review").data.decode("utf-8")

    assert "main-banner.jpg" not in detail_html
    assert "main-banner.jpg" not in drafts_html
    assert "press-photo.jpg" in detail_html
    assert "press.hwp" in detail_html
    assert f'src="/press-releases/assets/{press_photo_asset_id}/preview"' in drafts_html
    assert '<img src="https://example.com/upload/editor/press-photo.jpg"' not in drafts_html
    assert 'data-fallback-src="https://example.com/upload/editor/press-photo.jpg"' in drafts_html


def test_article_detail_rewrites_jeonnam_governor_source_links(monkeypatch):
    db_path = Path(f"data/.test_jeonnam_public_source_link_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    old_url = "https://governor.jeonnam.go.kr/boardView.do?pageId=jngj22&boardId=JG_0000000003&seq=78"
    public_url = (
        "https://www.jeonnam-gwangju.go.kr/boardView.do?"
        "pageId=jngj22&amp;boardId=JG_0000000003&amp;seq=78"
    )
    release_id = store.add_press_release(
        PressRelease(
            source_id="jeonnam-province",
            source_name="전남광주통합특별시청 보도자료",
            region="전남광주통합특별시",
            title="무등산권 세계지질공원 국제협력",
            url=old_url,
            content="전남광주통합특별시는 세계지질공원 국제협력을 추진한다고 밝혔다.",
            published_at="2026-07-08",
            assets=[
                PressReleaseAsset(
                    url="https://governor.jeonnam.go.kr/imageView/cardnews",
                    title="장마철 안전수칙",
                    filename="cardnews",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                ),
                PressReleaseAsset(
                    url="https://www.jeonnam-gwangju.go.kr/fileDownload.do?fileSe=BB&fileSn=2&boardId=JG_0000000003&seq=78",
                    title="스페인 그라나다 세계지질공원 방문단 (1).jpeg",
                    filename="스페인 그라나다 세계지질공원 방문단 (1).jpeg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                ),
            ],
        )
    )
    assert release_id is not None
    draft_id = store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="전남광주통합특별시, 세계지질공원 국제협력 논의",
            body="본문입니다.",
            review_note="메모",
            model="gemini-3.5-flash:gemini",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    draft_html = client.get(f"/drafts/{draft_id}").data.decode("utf-8")
    release_html = client.get(f"/press-releases/{release_id}").data.decode("utf-8")

    for html in (draft_html, release_html):
        assert public_url in html
        assert old_url not in html
        assert "장마철 안전수칙" not in html
        assert "스페인 그라나다 세계지질공원 방문단 (1).jpeg" in html


def test_dashboard_metric_cards_link_to_full_lists(monkeypatch):
    db_path = Path(f"data/.test_dashboard_metric_links_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="테스트 원문",
            url="https://example.com/original",
            content="테스트 원문 내용입니다.",
            published_at="2026-05-20",
        )
    )
    assert release_id is not None
    draft_id = store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="테스트 초안",
            body="본문입니다.",
            review_note="메모",
            model="gemini-3.5-flash:gemini",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    dashboard_html = client.get("/").data.decode("utf-8")
    assert 'href="/press-releases"' in dashboard_html
    assert 'href="/drafts"' in dashboard_html
    assert 'href="/drafts?status=needs_review"' in dashboard_html
    assert "테스트 원문" in dashboard_html
    assert "검수 완료" not in dashboard_html

    releases_html = client.get("/press-releases").data.decode("utf-8")
    assert "테스트 원문" in releases_html
    assert f'href="/drafts/{draft_id}"' in releases_html


def test_dashboard_renders_only_recent_release_preview_rows(monkeypatch):
    db_path = Path(f"data/.test_dashboard_release_preview_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()

    for index in range(12):
        store.add_press_release(
            PressRelease(
                source_id="sample",
                source_name="테스트 기관",
                region="전남",
                title=f"홈 원문 미리보기 {index:02d}",
                url=f"https://example.com/dashboard-release-preview-{index}",
                content="테스트 원문 내용입니다.",
                published_at=f"2026-05-{index + 1:02d}",
            )
        )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    dashboard_html = client.get("/").data.decode("utf-8")

    assert "홈 원문 미리보기 11" in dashboard_html
    assert "홈 원문 미리보기 02" in dashboard_html
    assert "홈 원문 미리보기 01" not in dashboard_html
    assert "홈 원문 미리보기 00" not in dashboard_html
    assert 'href="/press-releases"' in dashboard_html


def test_drafts_page_uses_load_more_pagination(monkeypatch):
    db_path = Path(f"data/.test_drafts_load_more_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()

    for index in range(55):
        release_id = store.add_press_release(
            PressRelease(
                source_id="sample",
                source_name="테스트 기관",
                region="전남",
                title=f"원문 {index:02d}",
                url=f"https://example.com/load-more-draft-{index}",
                content="테스트 원문 내용입니다.",
                published_at="2026-05-20",
            )
        )
        assert release_id is not None
        store.add_article_draft(
            ArticleDraft(
                press_release_id=release_id,
                title=f"초안 {index:02d}",
                body="본문입니다.",
                review_note="",
                model="gemini-3.5-flash:gemini",
            )
        )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    first_page = client.get("/drafts").data.decode("utf-8")
    expanded_page = client.get("/drafts?limit=100").data.decode("utf-8")

    assert "현재 50개를 표시하고 있습니다." in first_page
    assert "더보기" in first_page
    assert "limit=100" in first_page
    assert "초안 00" not in first_page
    assert "현재 55개를 표시하고 있습니다." in expanded_page
    assert "초안 00" in expanded_page
    assert "더보기" not in expanded_page


def test_drafts_page_filters_assets_and_models(monkeypatch):
    db_path = Path(f"data/.test_drafts_asset_model_filters_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()

    flash_release_id = store.add_press_release(
        PressRelease(
            source_id="sample-flash",
            source_name="테스트 기관",
            region="전남",
            title="사진 있는 Flash 초안 원문",
            url="https://example.com/drafts-flash-image",
            content="사진이 포함된 Flash 초안 원문입니다.",
            published_at="2026-07-10",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/drafts-flash-image.jpg",
                    title="Flash 사진",
                    filename="drafts-flash-image.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    lite_release_id = store.add_press_release(
        PressRelease(
            source_id="sample-lite",
            source_name="테스트 기관",
            region="전남",
            title="이미지 없는 Lite 초안 원문",
            url="https://example.com/drafts-lite-no-image",
            content="이미지가 없는 Lite 초안 원문입니다.",
            published_at="2026-07-10",
        )
    )
    lite_image_release_id = store.add_press_release(
        PressRelease(
            source_id="sample-lite-image",
            source_name="테스트 기관",
            region="전남",
            title="사진 있는 Lite 초안 원문",
            url="https://example.com/drafts-lite-image",
            content="사진이 포함된 Lite 초안 원문입니다.",
            published_at="2026-07-10",
            validation_note="제목 핵심어 0개",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/drafts-lite-image.jpg",
                    title="Lite 사진",
                    filename="drafts-lite-image.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    assert flash_release_id is not None
    assert lite_release_id is not None
    assert lite_image_release_id is not None

    store.add_article_draft(
        ArticleDraft(
            press_release_id=flash_release_id,
            title="사진 있는 Flash 초안",
            body="본문입니다.",
            review_note="",
            model="gemini-3.5-flash:gemini",
        )
    )
    store.add_article_draft(
        ArticleDraft(
            press_release_id=lite_release_id,
            title="이미지 없는 Lite 초안",
            body="본문입니다.",
            review_note="",
            model="gemini-3.1-flash-lite:gemini",
        )
    )
    store.add_article_draft(
        ArticleDraft(
            press_release_id=lite_image_release_id,
            title="사진 있는 Lite 초안",
            body="본문입니다.",
            review_note="",
            model="gemini-3.1-flash-lite:gemini",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    asset_page = client.get("/drafts?asset=with").data.decode("utf-8")
    lite_page = client.get("/drafts?model=lite").data.decode("utf-8")
    combined_page = client.get("/drafts?status=needs_review&asset=with&model=lite").data.decode("utf-8")

    assert "사진 포함 기사" in asset_page
    assert "사진 있는 Flash 초안" in asset_page
    assert "사진 있는 Lite 초안" in asset_page
    assert "이미지 없는 Lite 초안" not in asset_page

    assert "Gemini Lite 기사" in lite_page
    assert "이미지 없는 Lite 초안" in lite_page
    assert "사진 있는 Lite 초안" in lite_page
    assert "사진 있는 Flash 초안" not in lite_page
    assert '<option value="lite" selected>Gemini Lite</option>' in lite_page

    assert "Gemini Lite 검수 대기" in combined_page
    assert "사진 있는 Lite 초안" in combined_page
    assert "사진 있는 Flash 초안" not in combined_page
    assert "이미지 없는 Lite 초안" not in combined_page
    assert 'href="/drafts?status=needs_review"' in combined_page
    assert 'class="row-meta row-meta-main"' in combined_page
    assert 'class="row-meta row-meta-secondary"' in combined_page


def test_drafts_page_shows_active_filter_chips(monkeypatch):
    db_path = Path(f"data/.test_drafts_active_filter_chips_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()

    release_id = store.add_press_release(
        PressRelease(
            source_id="jindo-county",
            source_name="진도군청 보도자료",
            region="전남 진도",
            title="모집 공고가 있는 사진 기사",
            url="https://example.com/drafts-active-filters",
            content="진도군은 모집 공고를 안내했다.",
            published_at="2026-07-10",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/drafts-active.jpg",
                    title="현장 사진",
                    filename="drafts-active.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    assert release_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="진도군 모집 기사",
            body="본문입니다.",
            review_note="",
            model="gemini-3.1-flash-lite:gemini",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    html = client.get(
        "/drafts?status=needs_review&review=application&asset=with&model=lite&source=jindo-county&q=모집"
    ).data.decode("utf-8")

    assert 'aria-label="적용 중인 필터"' in html
    assert "진도군청 보도자료" in html
    assert "신청·모집" in html
    assert "사진 포함" in html
    assert "Gemini Lite" in html
    assert "검색: 모집" in html
    assert (
        'href="/drafts?status=needs_review&amp;review=application&amp;asset=with&amp;model=lite&amp;q=%EB%AA%A8%EC%A7%91"'
        in html
    )
    assert (
        'href="/drafts?status=needs_review&amp;review=application&amp;asset=with&amp;model=lite&amp;source=jindo-county"'
        in html
    )


def test_press_releases_page_uses_load_more_pagination(monkeypatch):
    db_path = Path(f"data/.test_releases_load_more_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()

    for index in range(55):
        store.add_press_release(
            PressRelease(
                source_id="sample",
                source_name="테스트 기관",
                region="전남",
                title=f"원문 목록 {index:02d}",
                url=f"https://example.com/load-more-release-{index}",
                content="테스트 원문 내용입니다.",
                published_at="2026-05-20",
            )
        )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    first_page = client.get("/press-releases").data.decode("utf-8")
    expanded_page = client.get("/press-releases?limit=100").data.decode("utf-8")

    assert "현재 50개를 표시하고 있습니다." in first_page
    assert "더보기" in first_page
    assert "limit=100" in first_page
    assert "원문 목록 00" not in first_page
    assert "현재 55개를 표시하고 있습니다." in expanded_page
    assert "원문 목록 00" in expanded_page
    assert "더보기" not in expanded_page


def test_press_releases_page_filters_missing_drafts_date_source_and_query(monkeypatch):
    db_path = Path(f"data/.test_releases_filters_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()

    today = datetime.now(LOCAL_TZ).date()
    yesterday = today - timedelta(days=1)
    missing_today_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="오늘 미변환 원문",
            url="https://example.com/missing-today",
            content="특별검색 원문 내용입니다.",
            published_at=today.isoformat(),
        )
    )
    assert missing_today_id is not None
    drafted_today_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="오늘 초안 생성 원문",
            url="https://example.com/drafted-today",
            content="초안 생성 내용입니다.",
            published_at=today.isoformat(),
        )
    )
    assert drafted_today_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=drafted_today_id,
            title="오늘 생성 초안",
            body="본문입니다.",
            review_note="",
            model="gemini-3.5-flash:gemini",
        )
    )
    store.add_press_release(
        PressRelease(
            source_id="other",
            source_name="다른 기관",
            region="전남",
            title="어제 미변환 원문",
            url="https://example.com/missing-yesterday",
            content="어제 내용입니다.",
            published_at=yesterday.isoformat(),
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    missing_page = client.get("/press-releases?draft=missing").data.decode("utf-8")
    drafted_page = client.get("/press-releases?draft=drafted").data.decode("utf-8")
    today_missing_page = client.get(f"/press-releases?draft=missing&date={today.isoformat()}").data.decode("utf-8")
    source_page = client.get("/press-releases?source=other").data.decode("utf-8")
    query_page = client.get("/press-releases?q=특별검색").data.decode("utf-8")

    assert "초안 없는 원문" in missing_page
    assert "오늘 미변환 원문" in missing_page
    assert "어제 미변환 원문" in missing_page
    assert "오늘 초안 생성 원문" not in missing_page
    assert "초안 생성 원문" in drafted_page
    assert "오늘 초안 생성 원문" in drafted_page
    assert "오늘 미변환 원문" not in drafted_page
    assert "오늘 미변환 원문" in today_missing_page
    assert "어제 미변환 원문" not in today_missing_page
    assert "어제 미변환 원문" in source_page
    assert "오늘 미변환 원문" not in source_page
    assert "오늘 미변환 원문" in query_page
    assert "오늘 초안 생성 원문" not in query_page


def test_press_releases_page_filters_models(monkeypatch):
    db_path = Path(f"data/.test_releases_model_filters_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()

    flash_release_id = store.add_press_release(
        PressRelease(
            source_id="sample-flash",
            source_name="테스트 기관",
            region="전남",
            title="Flash 원문",
            url="https://example.com/release-flash",
            content="Flash 초안이 생성된 원문입니다.",
            published_at="2026-07-10",
        )
    )
    lite_release_id = store.add_press_release(
        PressRelease(
            source_id="sample-lite",
            source_name="테스트 기관",
            region="전남",
            title="Lite 원문",
            url="https://example.com/release-lite",
            content="Lite 초안이 생성된 원문입니다.",
            published_at="2026-07-10",
        )
    )
    missing_release_id = store.add_press_release(
        PressRelease(
            source_id="sample-missing",
            source_name="테스트 기관",
            region="전남",
            title="초안 없는 원문",
            url="https://example.com/release-missing",
            content="초안이 아직 없는 원문입니다.",
            published_at="2026-07-10",
        )
    )
    assert flash_release_id is not None
    assert lite_release_id is not None
    assert missing_release_id is not None

    store.add_article_draft(
        ArticleDraft(
            press_release_id=flash_release_id,
            title="Flash 기사 초안",
            body="본문입니다.",
            review_note="",
            model="gemini-3.5-flash:gemini",
        )
    )
    store.add_article_draft(
        ArticleDraft(
            press_release_id=lite_release_id,
            title="Lite 기사 초안",
            body="본문입니다.",
            review_note="",
            model="gemini-3.1-flash-lite:gemini",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    lite_page = client.get("/press-releases?model=lite").data.decode("utf-8")
    flash_page = client.get("/press-releases?draft=drafted&model=flash").data.decode("utf-8")

    assert "Gemini Lite 원문" in lite_page
    assert "Lite 원문" in lite_page
    assert "Flash 원문" not in lite_page
    assert "초안 없는 원문" not in lite_page
    assert '<option value="lite" selected>Gemini Lite</option>' in lite_page
    assert 'href="/press-releases?draft=drafted&amp;asset=&amp;model=lite' in lite_page or 'href="/press-releases?draft=drafted&amp;model=lite' in lite_page

    assert "초안 생성 원문 · Gemini Flash 원문" in flash_page
    assert "Flash 원문" in flash_page
    assert "Lite 원문" not in flash_page
    assert "초안 없는 원문" not in flash_page
    assert 'class="row-content"' in flash_page
    assert 'class="row-meta row-meta-main"' in flash_page


def test_dashboard_preview_rows_split_primary_and_secondary_meta(monkeypatch):
    db_path = Path(f"data/.test_dashboard_preview_row_meta_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()

    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="대시보드 미리보기 테스트 원문",
            url="https://example.com/dashboard-preview-meta",
            content="대시보드 메타 정보 테스트입니다.",
            published_at="2026-07-10",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/dashboard-preview.jpg",
                    title="대시보드 사진",
                    filename="dashboard-preview.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    assert release_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="대시보드 미리보기 테스트 초안",
            body="본문입니다.",
            review_note="",
            model="gemini-3.5-flash:gemini",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    html = app.test_client().get("/").data.decode("utf-8")

    assert 'class="row draft-row"' in html
    assert 'class="row-content"' in html
    assert html.count('class="row-meta row-meta-main"') >= 2
    # 검수 대기 초안 행은 여전히 보조 메타 줄을 쓴다.
    assert html.count('class="row-meta row-meta-secondary"') >= 1
    # 수집 원문 행은 게시 일자와 첨부 배지가 첫 메타 줄(기관명 오른쪽)에 함께 온다.
    release_main_meta = re.findall(r'row-meta row-meta-main">(.*?)</span>\s*</span>', html, re.S)
    assert any(("게시" in block) and ("첨부 1개" in block) for block in release_main_meta)


def test_press_releases_page_shows_active_filter_chips(monkeypatch):
    db_path = Path(f"data/.test_releases_active_filter_chips_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()

    release_id = store.add_press_release(
        PressRelease(
            source_id="jindo-county",
            source_name="진도군청 보도자료",
            region="전남 진도",
            title="보도 사진이 포함된 원문",
            url="https://example.com/releases-active-filters",
            content="진도군은 보도자료를 배포했다.",
            published_at="2026-07-10",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/releases-active.jpg",
                    title="원문 사진",
                    filename="releases-active.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    assert release_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="진도군 보도 기사",
            body="본문입니다.",
            review_note="",
            model="gemini-3.5-flash:gemini",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    html = client.get(
        "/press-releases?draft=drafted&asset=with&model=flash&source=jindo-county&q=보도"
    ).data.decode("utf-8")

    assert 'aria-label="적용 중인 필터"' in html
    assert "진도군청 보도자료" in html
    assert "초안 있음" in html
    assert "첨부 포함" in html
    assert "Gemini Flash" in html
    assert "검색: 보도" in html
    assert (
        'href="/press-releases?draft=drafted&amp;asset=with&amp;model=flash&amp;q=%EB%B3%B4%EB%8F%84"'
        in html
    )
    assert (
        'href="/press-releases?draft=drafted&amp;asset=with&amp;model=flash&amp;source=jindo-county"'
        in html
    )


def test_press_releases_page_filters_date_issues(monkeypatch):
    db_path = Path(f"data/.test_releases_date_issue_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("NEWS_SUMMARY_DATABASE_URL", "")
    store = Store(db_path)
    store.init_db()

    store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="게시일 미정 원문",
            url="https://example.com/date-issue",
            content="게시일이 아직 정리되지 않은 원문입니다.",
            published_at="미정",
        )
    )
    store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="정상 게시일 원문",
            url="https://example.com/date-ok",
            content="정상 게시일 형식 원문입니다.",
            published_at="2026-07-08 13:20",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    html = client.get("/press-releases?draft=date_issue").data.decode("utf-8")

    assert "게시일 확인 원문" in html
    assert "게시일 미정 원문" in html
    assert "게시일 파싱 실패" in html
    assert "정상 게시일 원문" not in html
    assert '/press-releases?draft=date_issue' in html


def test_press_releases_page_filters_asset_releases(monkeypatch):
    db_path = Path(f"data/.test_releases_asset_filter_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("NEWS_SUMMARY_DATABASE_URL", "")
    store = Store(db_path)
    store.init_db()

    store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="첨부 포함 원문",
            url="https://example.com/with-asset",
            content="첨부 파일이 포함된 원문입니다.",
            published_at="2026-07-08",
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
    )
    store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="첨부 없는 원문",
            url="https://example.com/without-asset",
            content="첨부 파일이 없는 원문입니다.",
            published_at="2026-07-08",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    html = client.get("/press-releases?asset=with").data.decode("utf-8")

    assert "첨부 포함 원문" in html
    assert "첨부 1개" in html
    assert "첨부 없는 원문" not in html
    assert '/press-releases?asset=with' in html


def test_dashboard_source_cards_show_yesterday_and_today_counts(monkeypatch):
    db_path = Path(f"data/.test_dashboard_source_counts_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    today = datetime.now(LOCAL_TZ).date()
    yesterday = today - timedelta(days=1)

    store = Store(db_path)
    store.init_db()
    for title, published_at in (("오늘 보도자료", today), ("어제 보도자료", yesterday)):
        store.add_press_release(
            PressRelease(
                source_id="mokpo-city",
                source_name="목포시청 보도자료",
                region="목포",
                title=title,
                url=f"https://example.com/{title}",
                content="기관별 수집 상태 테스트 본문입니다.",
                published_at=published_at.isoformat(),
            )
        )
    store.record_source_collection_status(
        source_id="mokpo-city",
        source_name="목포시청 보도자료",
        status="failed",
        message="ReadTimeout",
        failure_stage="외부 사이트 응답 지연",
        failure_reason="응답 지연 또는 타임아웃",
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    dashboard_html = client.get("/").data.decode("utf-8")

    assert '<details class="source-board">' in dashboard_html
    assert '<details class="source-board" open' not in dashboard_html
    assert "목포 ·" in dashboard_html
    assert "전남광주통합특별시 목포 ·" not in dashboard_html
    assert "어제 1건 · 오늘 1건" in dashboard_html
    assert "누적 2건" not in dashboard_html
    assert "mobile-source-board" not in dashboard_html
    assert "목포시청 보도자료" in dashboard_html
    assert "오늘 원문 1건이 수집돼 정상으로 봅니다" in dashboard_html
    assert 'href="/sources/mokpo-city"' in dashboard_html


def test_region_display_label_removes_common_integrated_city_prefix():
    assert region_display_label("전남광주통합특별시 진도") == "진도"
    assert region_display_label("전남광주특별시 목포") == "목포"
    assert region_display_label("전남광주통합특별시") == "광주·전남 전체"
    assert region_display_label("광주 북구") == "광주 북구"


def test_source_display_label_removes_common_integrated_city_prefix():
    assert source_display_label("전남광주통합특별시 광주청사 보도자료") == "광주청사 보도자료"
    assert source_display_label("전남광주특별시 목포시청 보도자료") == "목포시청 보도자료"
    assert source_display_label("전남광주통합특별시청 보도자료") == "통합특별시청 보도자료"
    assert source_display_label("전남광주특별시청 보도자료") == "특별시청 보도자료"
    assert source_display_label("광주 북구청 보도자료") == "광주 북구청 보도자료"


def test_region_checkbox_filter_limits_dashboard_drafts_and_releases(monkeypatch):
    db_path = Path(f"data/.test_region_filter_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    today = datetime.now(LOCAL_TZ).date().isoformat()

    release_id_gwangju = store.add_press_release(
        PressRelease(
            source_id="gwangju-city",
            source_name="광주광역시청 보도자료",
            region="광주",
            title="광주 지역 원문",
            url="https://example.com/gwangju-region",
            content="광주시는 지역 사업을 추진한다고 밝혔다.",
            published_at=today,
        )
    )
    release_id_jindo = store.add_press_release(
        PressRelease(
            source_id="jindo-county",
            source_name="진도군청 보도자료",
            region="전남 진도",
            title="진도 지역 원문",
            url="https://example.com/jindo-region",
            content="진도군은 지역 사업을 추진한다고 밝혔다.",
            published_at=today,
        )
    )
    assert release_id_gwangju is not None
    assert release_id_jindo is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id_gwangju,
            title="광주 지역 초안",
            body="본문입니다.",
            review_note="메모",
            model="gemini-3.5-flash:gemini",
        )
    )
    store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id_jindo,
            title="진도 지역 초안",
            body="본문입니다.",
            review_note="메모",
            model="gemini-3.5-flash:gemini",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    dashboard_html = client.get("/?region=전남광주통합특별시+진도").data.decode("utf-8")
    assert 'name="region" value="전남광주통합특별시 진도" checked' in dashboard_html
    assert "<span>진도</span>" in dashboard_html
    assert "<span>광주·전남 전체</span>" in dashboard_html
    assert '<details class="region-filter-panel">' in dashboard_html
    assert '<details class="region-filter-panel" open' not in dashboard_html
    assert "data-auto-submit" not in dashboard_html
    assert "선택 변경됨. 적용을 눌러 반영하세요." in dashboard_html
    assert "진도군청 보도자료" in dashboard_html
    assert "진도 지역 초안" in dashboard_html
    assert "전남광주통합특별시 광주청사 보도자료" not in dashboard_html
    assert "광주 지역 초안" not in dashboard_html
    assert "/press-releases?region=" in dashboard_html

    drafts_html = client.get("/drafts?region=전남광주통합특별시+진도").data.decode("utf-8")
    assert "진도 지역 초안" in drafts_html
    assert "광주 지역 초안" not in drafts_html

    releases_html = client.get("/press-releases?region=전남광주통합특별시+진도").data.decode("utf-8")
    assert "진도 지역 원문" in releases_html
    assert "광주 지역 원문" not in releases_html


def test_parent_region_filter_shows_child_region_pending_drafts_on_dashboard(monkeypatch):
    db_path = Path(f"data/.test_parent_region_filter_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()

    release_id = store.add_press_release(
        PressRelease(
            source_id="jindo-county",
            source_name="진도군청 보도자료",
            region="전남 진도",
            title="진도 오래된 원문",
            url="https://example.com/jindo-old-region",
            content="진도군은 지역 사업을 추진한다고 밝혔다.",
            published_at="2026-05-10",
        )
    )
    assert release_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="진도 오래된 검수 대기 초안",
            body="본문입니다.",
            review_note="메모",
            model="gemini-3.5-flash:gemini",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    dashboard_html = client.get("/?region=전남광주통합특별시").data.decode("utf-8")

    assert 'name="region" value="전남광주통합특별시" checked' in dashboard_html
    assert "진도 오래된 검수 대기 초안" in dashboard_html
    assert "초안 " in dashboard_html
    assert "게시 2026.05.10" in dashboard_html

    drafts_html = client.get("/drafts?status=needs_review&region=전남광주통합특별시").data.decode("utf-8")
    assert "진도 오래된 검수 대기 초안" in drafts_html


def test_dashboard_shows_latest_pending_drafts_across_dates(monkeypatch):
    db_path = Path(f"data/.test_dashboard_latest_pending_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    today = datetime.now(LOCAL_TZ)
    yesterday = today - timedelta(days=1)

    for index in range(4):
        release_id = store.add_press_release(
            PressRelease(
                source_id="sample",
                source_name="테스트 군청",
                region="전남",
                title=f"오늘 원문 {index:02d}",
                url=f"https://example.com/today-pending-{index}",
                content="테스트 군은 지역 사업을 추진한다고 밝혔다.",
                published_at=today.date().isoformat(),
            )
        )
        assert release_id is not None
        store.add_article_draft(
            ArticleDraft(
                press_release_id=release_id,
                title=f"오늘 생성된 검수 대기 초안 {index:02d}",
                body="본문입니다.",
                review_note="메모",
                model="gemini-3.5-flash:gemini",
                created_at=(today - timedelta(minutes=index)).isoformat(),
            )
        )

    for index in range(21):
        release_id = store.add_press_release(
            PressRelease(
                source_id="sample",
                source_name="테스트 군청",
                region="전남",
                title=f"어제 원문 {index:02d}",
                url=f"https://example.com/yesterday-pending-{index}",
                content="테스트 군은 지역 사업을 추진한다고 밝혔다.",
                published_at=yesterday.date().isoformat(),
            )
        )
        assert release_id is not None
        store.add_article_draft(
            ArticleDraft(
                press_release_id=release_id,
                title=f"어제 생성된 검수 대기 초안 {index:02d}",
                body="본문입니다.",
                review_note="메모",
                model="gemini-3.5-flash:gemini",
                created_at=(yesterday - timedelta(minutes=index)).isoformat(),
            )
        )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    dashboard_html = client.get("/").data.decode("utf-8")

    assert "오늘 생성된 검수 대기 초안 00" in dashboard_html
    assert "어제 생성된 검수 대기 초안 00" in dashboard_html
    assert "어제 생성된 검수 대기 초안 16" not in dashboard_html
    assert f"{today.year}년 {today.month}월 {today.day}일 (오늘)" not in dashboard_html
    assert "초안 " in dashboard_html


def test_region_filter_keeps_regions_of_sources_filled_by_local_relay():
    # 서버 수집을 끈(enabled: false) 기관은 로컬 PC 중계가 원문을 계속 채운다(2026-12-04 도청·광주 4개 구청 편입).
    # 지역 필터에서 빠지면 그 기관 글을 지역으로 고를 수 없고, 도청이 빠지면 '광주·전남 전체'까지 사라진다.
    from news_summary.settings import load_sources
    from news_summary.web import _region_options

    config_path = Path("config/municipalities.yaml")
    sources = load_sources(config_path)
    relay_regions = [source.region for source in sources if not source.enabled]
    assert relay_regions  # 중계 기관이 없으면 이 테스트가 아무것도 지키지 않는다

    options = _region_options(config_path)

    for region in relay_regions:
        assert region in options
    assert "전남광주통합특별시" in options
    assert len(options) == len(set(options)) == len({source.region for source in sources})


def test_source_status_records_collection_failures(monkeypatch):
    db_path = Path(f"data/.test_source_status_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    store.record_source_collection_status(
        "mokpo-city",
        "목포시청 보도자료",
        "failed",
        "목포시청 보도자료 수집 실패: 타임아웃",
        failure_stage="사이트 접속",
        failure_reason="응답 지연 또는 타임아웃",
    )
    release_id = store.add_press_release(
        PressRelease(
            source_id="mokpo-city",
            source_name="목포시청 보도자료",
            region="목포",
            title="첨부 표시 테스트 원문",
            url="https://example.com/gwangju-asset-release",
            content="광주시는 첨부 표시 기능을 점검한다고 밝혔다.",
            published_at="2026-05-20",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/gwangju-photo.png",
                    title="광주 현장 사진",
                    filename="gwangju-photo.png",
                    content_type="image/png",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    assert release_id is not None
    asset_id = store.press_release_assets(release_id)[0]["id"]
    preview_src = f'src="/press-releases/assets/{asset_id}/preview"'

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    dashboard_html = client.get("/").data.decode("utf-8")
    detail_html = client.get("/sources/mokpo-city").data.decode("utf-8")

    assert "외부 사이트 응답 지연" in dashboard_html
    assert "응답 지연 또는 타임아웃" in dashboard_html
    assert "최근 수집 점검" in detail_html
    assert "외부 사이트 응답 지연" in detail_html
    assert "목포시청 보도자료 수집 실패: 타임아웃" in detail_html
    assert "최근 첨부 사진/파일" in detail_html
    assert preview_src in detail_html
    assert '<img src="https://example.com/gwangju-photo.png"' not in detail_html
    assert 'data-fallback-src="https://example.com/gwangju-photo.png"' in detail_html
    assert "data-image-fallback" in detail_html
    assert "미리보기 없음" in detail_html
    assert "광주 현장 사진" in detail_html
    assert f'href="/press-releases/{release_id}"' in detail_html
    assert 'href="https://example.com/gwangju-photo.png"' not in detail_html
    assert 'href="/press-releases/assets/' in detail_html

    release_html = client.get(f"/press-releases/{release_id}").data.decode("utf-8")
    assert "첨부 표시 테스트 원문" in release_html
    assert "광주시는 첨부 표시 기능을 점검한다고 밝혔다." in release_html
    assert "첨부 사진/파일" in release_html
    assert "광주 현장 사진" in release_html
    assert "data-image-fallback" in release_html
    assert 'data-fallback-src="https://example.com/gwangju-photo.png"' in release_html
    assert preview_src in release_html
    assert 'href="https://example.com/gwangju-photo.png"' in release_html
    assert 'href="/press-releases/assets/' in release_html

    class FakeAssetResponse:
        content = b"fake image"
        headers = {"content-type": "image/png"}

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def raise_for_status(self):
            return None

        def iter_bytes(self):
            yield self.content

    class FakeAssetClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def stream(self, method, url):
            assert method == "GET"
            assert url == "https://example.com/gwangju-photo.png"
            return FakeAssetResponse()

    monkeypatch.setattr("news_summary.web.httpx.Client", FakeAssetClient)
    download = client.get(f"/press-releases/assets/{asset_id}/download")
    assert download.status_code == 200
    assert download.data == b"fake image"
    assert download.headers["Content-Disposition"].startswith("attachment;")


def test_asset_download_rejects_oversized_response(monkeypatch):
    db_path = Path(f"data/.test_asset_download_too_large_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_MAX_ASSET_DOWNLOAD_MB", "1")
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="큰 첨부 차단 테스트 원문",
            url="https://example.com/large-asset-release",
            content="테스트 군은 큰 첨부파일 차단 기능을 점검한다고 밝혔다.",
            published_at="2026-05-20",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/large-photo.jpg",
                    title="큰 사진",
                    filename="large-photo.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    assert release_id is not None
    asset_id = store.press_release_assets(release_id)[0]["id"]

    class FakeLargeResponse:
        headers = {"content-type": "image/jpeg", "content-length": str(2 * 1024 * 1024)}

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def raise_for_status(self):
            return None

        def iter_bytes(self):
            yield b"not reached"

    class FakeAssetClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def stream(self, method, url):
            return FakeLargeResponse()

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    monkeypatch.setattr("news_summary.web.httpx.Client", FakeAssetClient)
    response = app.test_client().get(f"/press-releases/assets/{asset_id}/download")

    assert response.status_code == 302
    assert response.headers["Location"].endswith(f"/press-releases/{release_id}")


def test_asset_download_rejects_html_error_response(monkeypatch):
    db_path = Path(f"data/.test_asset_download_html_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="HTML 첨부 차단 테스트 원문",
            url="https://example.com/html-asset-release",
            content="테스트 군은 HTML 오류 응답 차단 기능을 점검한다고 밝혔다.",
            published_at="2026-05-20",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/photo.jpg",
                    title="사진",
                    filename="photo.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    assert release_id is not None
    asset_id = store.press_release_assets(release_id)[0]["id"]

    class FakeHtmlResponse:
        content = b"<!doctype html><html><body>error</body></html>"
        headers = {"content-type": "text/html; charset=utf-8"}

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def raise_for_status(self):
            return None

        def iter_bytes(self):
            yield self.content

    class FakeAssetClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def stream(self, method, url):
            return FakeHtmlResponse()

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    monkeypatch.setattr("news_summary.web.httpx.Client", FakeAssetClient)
    response = app.test_client().get(f"/press-releases/assets/{asset_id}/download")

    assert response.status_code == 302
    assert response.headers["Location"].endswith(f"/press-releases/{release_id}")


def test_asset_download_accepts_octet_stream_when_image_magic_matches(monkeypatch):
    db_path = Path(f"data/.test_asset_download_octet_image_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="이미지 시그니처 테스트 원문",
            url="https://example.com/octet-image-release",
            content="테스트 군은 이미지 첨부 기능을 점검한다고 밝혔다.",
            published_at="2026-05-20",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/download?fileId=1",
                    title="첨부 사진",
                    filename="",
                    content_type="",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    assert release_id is not None
    asset_id = store.press_release_assets(release_id)[0]["id"]

    class FakeOctetImageResponse:
        content = b"\x89PNG\r\n\x1a\n" + b"\x00" * 12
        headers = {"content-type": "application/octet-stream"}

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def raise_for_status(self):
            return None

        def iter_bytes(self):
            yield self.content

    streamed_urls = []

    class FakeAssetClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def stream(self, method, url):
            streamed_urls.append(url)
            return FakeOctetImageResponse()

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    monkeypatch.setattr("news_summary.web.httpx.Client", FakeAssetClient)
    client = app.test_client()
    response = client.get(f"/press-releases/assets/{asset_id}/download")

    assert response.status_code == 200
    assert response.data == FakeOctetImageResponse.content
    assert response.headers["Content-Type"].startswith("image/png")
    assert ".png" in response.headers["Content-Disposition"]

    preview = client.get(f"/press-releases/assets/{asset_id}/preview")
    assert preview.status_code == 200
    assert preview.data == FakeOctetImageResponse.content
    assert preview.headers["Content-Type"].startswith("image/png")
    assert preview.headers["Cache-Control"] == "public, max-age=3600, stale-if-error=21600"
    assert preview.headers["ETag"].startswith('"asset-preview-')
    assert preview.headers["X-News-Express-Preview-Cache"] == "MISS"
    assert "Content-Disposition" not in preview.headers

    cached_preview = client.get(f"/press-releases/assets/{asset_id}/preview")
    assert cached_preview.status_code == 200
    assert cached_preview.data == FakeOctetImageResponse.content
    assert cached_preview.headers["ETag"] == preview.headers["ETag"]
    assert cached_preview.headers["X-News-Express-Preview-Cache"] == "HIT"

    not_modified = client.get(
        f"/press-releases/assets/{asset_id}/preview",
        headers={"If-None-Match": preview.headers["ETag"]},
    )
    assert not_modified.status_code == 304
    assert not_modified.data == b""
    assert not_modified.headers["ETag"] == preview.headers["ETag"]
    assert not_modified.headers["X-News-Express-Preview-Cache"] == "HIT"
    assert streamed_urls == [
        "https://example.com/download?fileId=1",
        "https://example.com/download?fileId=1",
    ]


def test_asset_request_headers_include_press_referer_for_image_assets():
    headers = _asset_request_headers(
        "https://files.example.go.kr/download/photo.jpg",
        {
            "is_image": 1,
            "press_url": "https://www.example.go.kr/news/press?idx=10&mode=view",
        },
    )

    assert headers["Referer"] == "https://www.example.go.kr/news/press?idx=10&mode=view"
    assert headers["Accept"].startswith("image/")
    assert "NewsExpress" in headers["User-Agent"]
    assert "ko-KR" in headers["Accept-Language"]


def test_asset_preview_sends_browser_like_headers(monkeypatch):
    db_path = Path(f"data/.test_asset_preview_headers_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    # 이 테스트는 다운로드 요청 헤더를 검증하므로 디스크 캐시(응답 지름길)를 끈다.
    monkeypatch.setenv("NEWS_SUMMARY_PREVIEW_DISK_CACHE_MB", "0")
    store = Store(db_path)
    store.init_db()
    release_url = "https://www.example.go.kr/news/press?idx=20&mode=view"
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="헤더 첨부 테스트 원문",
            url=release_url,
            content="테스트 군은 첨부 미리보기 요청 헤더를 점검한다고 밝혔다.",
            published_at="2026-05-20",
            assets=[
                PressReleaseAsset(
                    url="https://files.example.go.kr/download/photo.jpg",
                    title="첨부 사진",
                    filename="photo.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    assert release_id is not None
    asset_id = store.press_release_assets(release_id)[0]["id"]

    class FakeImageResponse:
        content = b"\xff\xd8\xff" + b"\x00" * 12
        headers = {"content-type": "image/jpeg"}

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def raise_for_status(self):
            return None

        def iter_bytes(self):
            yield self.content

    client_headers = []

    class FakeAssetClient:
        def __init__(self, **kwargs):
            client_headers.append(kwargs.get("headers") or {})

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def stream(self, method, url):
            assert method == "GET"
            assert url == "https://files.example.go.kr/download/photo.jpg"
            return FakeImageResponse()

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    monkeypatch.setattr("news_summary.web.httpx.Client", FakeAssetClient)
    response = app.test_client().get(f"/press-releases/assets/{asset_id}/preview")

    assert response.status_code == 200
    assert client_headers
    assert client_headers[0]["Referer"] == release_url
    assert client_headers[0]["Accept"].startswith("image/")
    assert "NewsExpress" in client_headers[0]["User-Agent"]


def test_default_asset_preview_limit_allows_large_press_photos(monkeypatch):
    monkeypatch.delenv("NEWS_SUMMARY_MAX_ASSET_PREVIEW_MB", raising=False)

    assert _max_asset_preview_bytes() == 12 * 1024 * 1024


def test_gangjin_asset_preview_redirects_to_source_image(monkeypatch):
    db_path = Path(f"data/.test_gangjin_asset_preview_redirect_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    gangjin_image_url = (
        "https://www.gangjin.go.kr/www/government/news/"
        "ybmodule.file/board_www/www_press/980x1x100/1783500277.jpg"
    )
    release_id = store.add_press_release(
        PressRelease(
            source_id="gangjin-county",
            source_name="강진군청 보도자료",
            region="전남 강진",
            title="강진 이미지 미리보기 테스트 원문",
            url="https://www.gangjin.go.kr/www/government/news/press?idx=664241&mode=view",
            content="강진군은 보도자료 첨부 이미지 미리보기 기능을 점검한다고 밝혔다.",
            published_at="2026-07-08",
            assets=[
                PressReleaseAsset(
                    url=gangjin_image_url,
                    title="강진 현장 사진",
                    filename="1783500277.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    assert release_id is not None
    asset_id = store.press_release_assets(release_id)[0]["id"]

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    response = app.test_client().get(f"/press-releases/assets/{asset_id}/preview")

    assert response.status_code == 302
    assert response.headers["Location"] == gangjin_image_url

    from news_summary.web import _should_redirect_asset_preview

    assert _should_redirect_asset_preview(
        "https://files.gangjin.go.kr/www/ybmodule.file/board_www/2026/field-photo.JPG?download=1"
    )
    assert _should_redirect_asset_preview(
        "https://www.gangjin.go.kr/www/government/news/ybmodule.file/board_www/www_press/1783500702.jpg"
    )
    assert _should_redirect_asset_preview(
        "https://www.gangjin.go.kr/www/government/news/ybmodule.file/board_www/www_press/980x1x100/1783500876.JPG"
    )
    assert not _should_redirect_asset_preview("https://www.gangjin.go.kr/download?file=1783500277.jpg")


def test_asset_preview_retries_ssl_certificate_failure_without_verification(monkeypatch):
    db_path = Path(f"data/.test_asset_preview_ssl_retry_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    # 이 테스트는 SSL 재시도 다운로드 경로를 검증하므로 디스크 캐시(응답 지름길)를 끈다.
    monkeypatch.setenv("NEWS_SUMMARY_PREVIEW_DISK_CACHE_MB", "0")
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="인증서 재시도 테스트 원문",
            url="https://example.com/ssl-retry-release",
            content="테스트 군은 이미지 인증서 재시도 기능을 점검한다고 밝혔다.",
            published_at="2026-05-20",
            assets=[
                PressReleaseAsset(
                    url="https://bad-chain.example.com/press-photo.jpg",
                    title="첨부 사진",
                    filename="press-photo.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    assert release_id is not None
    asset_id = store.press_release_assets(release_id)[0]["id"]

    class FakeImageResponse:
        content = b"\xff\xd8\xff" + b"\x00" * 12
        headers = {"content-type": "image/jpeg"}

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def raise_for_status(self):
            return None

        def iter_bytes(self):
            yield self.content

    client_verify_values = []

    class FakeAssetClient:
        def __init__(self, **kwargs):
            self.verify = kwargs.get("verify", True)
            client_verify_values.append(self.verify)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def stream(self, method, url):
            if self.verify is not False:
                raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
            return FakeImageResponse()

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    monkeypatch.setattr("news_summary.web.httpx.Client", FakeAssetClient)
    response = app.test_client().get(f"/press-releases/assets/{asset_id}/preview")

    assert response.status_code == 200
    assert response.data == FakeImageResponse.content
    assert response.headers["Content-Type"].startswith("image/jpeg")
    assert response.headers["X-News-Express-Preview-Cache"] == "MISS"
    assert client_verify_values == [True, False]


def test_asset_preview_disk_cache_survives_restart(monkeypatch, tmp_path):
    """썸네일은 재시작 후에도 디스크에서 나와야 한다.

    메모리 캐시는 재시작마다 사라져 전부 다시 만들었고, 그 재생성이 물음표
    실패와 RSS 폭식의 뿌리였다(2026-08-03 실측: ~10장 생성 순간 +139MB).
    """
    db_path = Path(f"data/.test_asset_preview_disk_cache_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_PREVIEW_CACHE_DIR", str(tmp_path / "previews"))
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="디스크 캐시 테스트 원문",
            url="https://example.com/disk-cache-release",
            content="테스트 군은 썸네일 영구 캐시를 점검한다고 밝혔다.",
            published_at="2026-08-03",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/download?fileId=disk",
                    title="첨부 사진",
                    filename="",
                    content_type="",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    assert release_id is not None
    asset_id = store.press_release_assets(release_id)[0]["id"]

    from news_summary.web import create_app

    calls = {"count": 0}

    def fake_download(url, asset, max_bytes=None):
        calls["count"] += 1
        return "image/png", b"\x89PNG\r\n\x1a\n" + b"\x22" * 40

    monkeypatch.setattr("news_summary.web._download_asset_content_from_url", fake_download)
    app = create_app()
    app.testing = True
    first = app.test_client().get(f"/press-releases/assets/{asset_id}/preview")
    assert first.status_code == 200
    assert calls["count"] == 1
    assert list((tmp_path / "previews").glob("*.png"))

    # 재시작(새 앱 = 메모리 캐시 초기화) + 원본 호스트 다운 상황에서도 디스크에서 나온다.
    def broken_download(url, asset, max_bytes=None):
        raise httpx.ReadTimeout("image host down")

    monkeypatch.setattr("news_summary.web._download_asset_content_from_url", broken_download)
    restarted_app = create_app()
    restarted_app.testing = True
    second = restarted_app.test_client().get(f"/press-releases/assets/{asset_id}/preview")
    assert second.status_code == 200
    assert second.data == first.data
    assert calls["count"] == 1


def test_release_free_heap_never_raises_off_glibc():
    """glibc가 아니면 조용히 넘어가야 한다 — 메모리 반납 실패가 이미지를 막으면 안 된다."""
    from news_summary.web import _release_free_heap

    # 반복 호출해도 예외가 없어야 하고, 반환값은 bool이다.
    assert isinstance(_release_free_heap(), bool)
    assert isinstance(_release_free_heap(), bool)


def test_preview_generation_releases_free_heap(monkeypatch, tmp_path):
    """새로 만든 썸네일 뒤에는 힙 반납을 시도해야 한다(2026-08-06 실측 대응).

    생성 1건당 약 1MB가 glibc arena에 남아, 새 기사가 들어오는 낮 동안
    4시간에 +71MB씩 올랐다. 디스크·메모리 캐시에서 나온 건은 원본을 펼치지
    않으므로 호출할 이유가 없다.
    """
    db_path = Path(f"data/.test_preview_trim_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_PREVIEW_CACHE_DIR", str(tmp_path / "previews"))
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="힙 반납 점검 원문",
            url="https://example.com/trim-release",
            content="테스트 군은 메모리 반납을 점검한다고 밝혔다.",
            published_at="2026-08-06",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/download?fileId=trim",
                    title="첨부 사진",
                    filename="",
                    content_type="",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    asset_id = store.press_release_assets(release_id)[0]["id"]

    monkeypatch.setattr(
        "news_summary.web._download_asset_content_from_url",
        lambda url, asset, max_bytes=None: ("image/png", b"\x89PNG\r\n\x1a\n" + b"\x33" * 40),
    )
    calls = {"count": 0}
    monkeypatch.setattr(
        "news_summary.web._release_free_heap",
        lambda: calls.__setitem__("count", calls["count"] + 1) or True,
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    first = client.get(f"/press-releases/assets/{asset_id}/preview")
    assert first.status_code == 200
    assert first.headers["X-News-Express-Preview-Cache"] == "MISS"
    assert calls["count"] == 1, "새로 만든 뒤에는 반납해야 한다"

    # 캐시에서 나온 건은 원본을 펼치지 않으므로 반납할 것도 없다.
    second = client.get(f"/press-releases/assets/{asset_id}/preview")
    assert second.headers["X-News-Express-Preview-Cache"] in {"HIT", "DISK"}
    assert calls["count"] == 1, "캐시 적중까지 반납을 부르면 낭비다"


def test_preview_disk_cache_evicts_oldest_when_over_budget(monkeypatch, tmp_path):
    """디스크는 백업·로그와 1GB를 나눠 쓰므로 상한을 넘으면 오래된 것부터 지운다."""
    import os as os_module

    from news_summary.web import _preview_disk_get, _preview_disk_put

    monkeypatch.setenv("NEWS_SUMMARY_PREVIEW_DISK_CACHE_MB", "0.001")  # 1048바이트

    _preview_disk_put(tmp_path, 1, "https://example.com/a", "image/jpeg", b"a" * 600)
    old_file = next(tmp_path.glob("1-*.jpg"))
    os_module.utime(old_file, (1000, 1000))
    _preview_disk_put(tmp_path, 2, "https://example.com/b", "image/jpeg", b"b" * 600)

    assert _preview_disk_get(tmp_path, 1, "https://example.com/a") is None
    assert _preview_disk_get(tmp_path, 2, "https://example.com/b") is not None


def test_asset_preview_serves_stale_cache_when_refresh_fails(monkeypatch):
    db_path = Path(f"data/.test_asset_preview_stale_cache_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_ASSET_PREVIEW_CACHE_SECONDS", "1")
    monkeypatch.setenv("NEWS_SUMMARY_ASSET_PREVIEW_STALE_SECONDS", "5")
    # 디스크 캐시가 있으면 만료 시 STALE 대신 DISK로 응답한다(더 나은 경로).
    # 이 테스트는 디스크가 비어 있거나 꺼진 상황의 스테일 폴백을 검증하므로 끈다.
    monkeypatch.setenv("NEWS_SUMMARY_PREVIEW_DISK_CACHE_MB", "0")
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="만료 캐시 테스트 원문",
            url="https://example.com/stale-image-release",
            content="테스트 군은 이미지 미리보기 안정화 기능을 점검한다고 밝혔다.",
            published_at="2026-05-20",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/download?fileId=stale",
                    title="첨부 사진",
                    filename="",
                    content_type="",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    assert release_id is not None
    asset_id = store.press_release_assets(release_id)[0]["id"]

    class FakeOctetImageResponse:
        content = b"\x89PNG\r\n\x1a\n" + b"\x11" * 12
        headers = {"content-type": "application/octet-stream"}

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def raise_for_status(self):
            return None

        def iter_bytes(self):
            yield self.content

    stream_count = {"value": 0}

    class FakeAssetClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def stream(self, method, url):
            stream_count["value"] += 1
            if stream_count["value"] == 1:
                return FakeOctetImageResponse()
            raise httpx.ReadTimeout("temporary image host timeout")

    clock = {"value": 1000.0}

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    monkeypatch.setattr("news_summary.web.httpx.Client", FakeAssetClient)
    monkeypatch.setattr("news_summary.web.time.time", lambda: clock["value"])
    client = app.test_client()

    first = client.get(f"/press-releases/assets/{asset_id}/preview")
    assert first.status_code == 200
    assert first.data == FakeOctetImageResponse.content
    assert first.headers["X-News-Express-Preview-Cache"] == "MISS"

    clock["value"] = 1002.0
    stale = client.get(f"/press-releases/assets/{asset_id}/preview")
    assert stale.status_code == 200
    assert stale.data == FakeOctetImageResponse.content
    assert stale.headers["X-News-Express-Preview-Cache"] == "STALE"
    assert stale.headers["Cache-Control"] == "public, max-age=1, stale-if-error=5"
    assert stream_count["value"] == 2

    clock["value"] = 1007.0
    expired = client.get(f"/press-releases/assets/{asset_id}/preview")
    assert expired.status_code == 502
    assert stream_count["value"] == 3


def test_asset_download_rejects_octet_stream_when_image_magic_is_missing(monkeypatch):
    db_path = Path(f"data/.test_asset_download_bad_octet_image_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 군청",
            region="전남",
            title="이미지 아닌 첨부 차단 테스트 원문",
            url="https://example.com/bad-octet-image-release",
            content="테스트 군은 잘못된 이미지 응답 차단 기능을 점검한다고 밝혔다.",
            published_at="2026-05-20",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/download?fileId=2",
                    title="첨부 사진",
                    filename="",
                    content_type="",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    assert release_id is not None
    asset_id = store.press_release_assets(release_id)[0]["id"]

    class FakeBadOctetImageResponse:
        content = b"not an image"
        headers = {"content-type": "application/octet-stream"}

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def raise_for_status(self):
            return None

        def iter_bytes(self):
            yield self.content

    class FakeAssetClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def stream(self, method, url):
            return FakeBadOctetImageResponse()

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    monkeypatch.setattr("news_summary.web.httpx.Client", FakeAssetClient)
    response = app.test_client().get(f"/press-releases/assets/{asset_id}/download")

    assert response.status_code == 302
    assert response.headers["Location"].endswith(f"/press-releases/{release_id}")


def test_admin_login_is_required_when_password_is_configured(monkeypatch):
    db_path = Path(f"data/.test_admin_login_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    # 첫 화면 /는 로그인 없이도 대시보드를 보여 준다(2026-08-12 지시). 내부 화면은 로그인.
    # (2026-08-03 "보기는 누구나, 변경은 관리자만" + 2026-08-12 편집 목록만 게이트)
    assert client.get("/card-news", follow_redirects=False).status_code == 200
    assert client.get("/", follow_redirects=False).status_code == 200
    response = client.get("/writing-settings", follow_redirects=False)
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]

    wrong = client.post("/login", data={"password": "wrong"}, follow_redirects=True)
    assert "관리자 비밀번호가 올바르지 않습니다." in wrong.data.decode("utf-8")

    right = client.post("/login", data={"password": "secret1234", "next": "/"}, follow_redirects=True)
    html = right.data.decode("utf-8")
    assert right.status_code == 200
    assert "KBC NEWS EXPRESS" in html
    assert "로그아웃" in html

    logout = client.post("/logout", follow_redirects=False)
    assert logout.status_code == 302


def test_sensitive_routes_require_login_when_auth_is_enabled(monkeypatch):
    db_path = Path(f"data/.test_sensitive_route_auth_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    # 주민 열람(카드뉴스)은 공개. 첫 화면 /는 로그인 없이도 대시보드를 보여 준다.
    assert client.get("/card-news", follow_redirects=False).status_code == 200
    assert client.get("/", follow_redirects=False).status_code == 200

    # 편집 목록(/drafts·/press-releases)은 2026-08-12에 로그인 게이트로 옮겼다 —
    # 무인증으로 열려 있어 봇이 매 요청마다 DB를 당겨 egress를 키웠다.
    protected_get_paths = [
        "/drafts",
        "/press-releases",
        "/writing-settings",
        "/gemini-usage",
        "/ops-logs",
        "/operations",
        "/operations/backups/example.zip",
        "/healthz/details",
    ]
    for path in protected_get_paths:
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 302, path
        assert "/login" in response.headers["Location"], path

    reset_response = client.post("/gemini-usage/reset", follow_redirects=False)
    assert reset_response.status_code == 302
    assert "/login" in reset_response.headers["Location"]

    health_response = client.get("/healthz", follow_redirects=False)
    assert health_response.status_code == 200


def test_operations_page_requires_password_when_site_auth_is_disabled(monkeypatch):
    db_path = Path(f"data/.test_operations_access_auth_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "1")
    monkeypatch.setenv("NEWS_SUMMARY_TEST_OPERATIONS_AUTH", "1")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    dashboard = client.get("/")
    assert dashboard.status_code == 200

    blocked = client.get("/operations", follow_redirects=False)
    assert blocked.status_code == 302
    assert "/operations/login" in blocked.headers["Location"]

    log_blocked = client.get("/ops-logs", follow_redirects=False)
    assert log_blocked.status_code == 302
    assert "/operations/login" in log_blocked.headers["Location"]

    # 기사 설정·Gemini 사용량은 "운영 관리" 안에서만 들어가는 하위 화면이라, 사이트
    # 인증을 꺼도(나머지 전부 공개) 운영 비밀번호로 보호된다(2026-08-18 사용자 지시
    # "운영관리만 비밀번호, 나머지 공개").
    for internal_path in ("/writing-settings", "/gemini-usage"):
        gated = client.get(internal_path, follow_redirects=False)
        assert gated.status_code == 302, internal_path
        assert "/operations/login" in gated.headers["Location"], internal_path

    wrong = client.post(
        "/operations/login",
        data={"password": "wrong", "next": "/operations"},
        follow_redirects=True,
    )
    assert "관리자 비밀번호가 올바르지 않습니다." in wrong.data.decode("utf-8")

    right = client.post(
        "/operations/login",
        data={"password": "secret1234", "next": "/operations"},
        follow_redirects=True,
    )
    right_html = right.data.decode("utf-8")
    assert "운영 관리" in right_html
    assert "서비스 상태 요약" in right_html

    logs = client.get("/ops-logs")
    assert logs.status_code == 200


def test_operations_access_expires_after_unlock_window(monkeypatch):
    """운영 관리는 열어 둔 지 30분(기본)이 지나면 다시 비밀번호를 요구한다.

    자리를 비운 사이 운영 화면이 계속 열려 있지 않게 한다(2026-08-04 사용자 지시).
    """
    db_path = Path(f"data/.test_operations_access_ttl_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "1")
    monkeypatch.setenv("NEWS_SUMMARY_TEST_OPERATIONS_AUTH", "1")

    from news_summary.web import OPERATIONS_ACCESS_UNLOCKED_AT_KEY, create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    unlocked = client.post(
        "/operations/login",
        data={"password": "secret1234", "next": "/operations"},
        follow_redirects=True,
    )
    assert "운영 관리" in unlocked.data.decode("utf-8")
    assert client.get("/operations", follow_redirects=False).status_code == 200

    # 해제한 지 31분이 지난 세션으로 되돌린다.
    stale_at = (datetime.now(timezone.utc) - timedelta(minutes=31)).isoformat()
    with client.session_transaction() as sess:
        sess[OPERATIONS_ACCESS_UNLOCKED_AT_KEY] = stale_at

    expired = client.get("/operations", follow_redirects=False)
    assert expired.status_code == 302
    assert "/operations/login" in expired.headers["Location"]

    # 다시 로그인하면 정상 진입한다.
    again = client.post(
        "/operations/login",
        data={"password": "secret1234", "next": "/operations"},
        follow_redirects=True,
    )
    assert "운영 관리" in again.data.decode("utf-8")


def test_visitor_logs_export_returns_csv_for_excel(monkeypatch):
    """접속 이력을 CSV로 내려받아 밖에서 분석할 수 있어야 한다(2026-08-04 요청)."""
    db_path = Path(f"data/.test_visitor_csv_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    store.record_visitor_access(
        masked_ip="211.234.x.x",
        method="GET",
        path="/drafts",
        endpoint="drafts",
        status_code=200,
        user_agent="Mozilla/5.0 (iPhone)",
        visited_at=datetime.now(timezone.utc).isoformat(),
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    response = client.get("/operations/visitor-logs/export")
    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("text/csv")
    assert "visitor-logs-" in response.headers["Content-Disposition"]
    body = response.data.decode("utf-8-sig")  # 엑셀 호환 BOM 확인을 겸한다
    assert "마스킹 IP" in body.splitlines()[0]
    assert "211.234.x.x" in body
    assert "/drafts" in body


def test_font_is_served_with_long_cache(monkeypatch):
    """2MB 폰트를 방문마다 재확인하면 로딩도 전송량도 손해다(2026-08-04)."""
    db_path = Path(f"data/.test_font_cache_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    response = app.test_client().get("/static/fonts/PretendardVariable-common.woff2")

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "public, max-age=31536000, immutable"


def test_font_is_split_into_common_and_on_demand_rare_files():
    """2MB 글꼴을 모든 화면이 받던 것을 자주 쓰는 글자와 드문 글자로 나눴다(2026-12-30).

    드문 글자 파일은 unicode-range에 든 글자가 화면에 있을 때만 받는다. 범위에 흔한 한글이
    섞이면 늘 받게 되고, 빠진 글자가 있으면 그 글자만 시스템 글꼴로 보인다.
    """
    package = Path(__file__).resolve().parents[1] / "src/news_summary"
    static = package / "static"
    css = (static / "app.css").read_text(encoding="utf-8")
    layout = (package / "templates/base.html").read_text(encoding="utf-8")

    common_at = css.index('src: url("fonts/PretendardVariable-common.woff2")')
    rare_at = css.index('src: url("fonts/PretendardVariable-rare.woff2")')
    # 겹치는 범위에서는 뒤에 정의한 규칙을 먼저 본다 — rare가 뒤에 있어야 한다.
    assert common_at < rare_at
    assert "PretendardVariable.woff2" not in css
    assert "PretendardVariable.woff2" not in layout
    assert (static / "fonts/PretendardVariable-common.woff2").stat().st_size < 450_000
    # 원본은 카드뉴스(Pillow)가 직접 읽으므로 남긴다 — 웹 화면만 참조하지 않으면 된다.
    assert (static / "fonts/PretendardVariable.woff2").exists()

    faces = re.findall(r"@font-face \{(.*?)\}", css, re.S)
    assert len(faces) == 2
    assert "unicode-range" not in faces[0]
    rare_range = re.search(r"unicode-range: ([^;]+);", faces[1]).group(1)
    rare_codepoints = set()
    for part in rare_range.split(", "):
        start, _, end = part[2:].partition("-")
        rare_codepoints.update(range(int(start, 16), int(end or start, 16) + 1))

    hangul = set(range(0xAC00, 0xD7A4))
    ks_hangul = {c for c in hangul if len(chr(c).encode("euc_kr")) == 2}
    assert len(ks_hangul) == 2350
    assert rare_codepoints & hangul == hangul - ks_hangul
    # 화면마다 나오는 글자가 rare에 있으면 모든 화면이 1MB를 더 받는다.
    for char in " Aa0.,·…‘’“”※○□①㎡～「」ㆍ\ufeff\n":
        assert ord(char) not in rare_codepoints, repr(char)


def test_versioned_static_asset_is_served_with_long_cache(monkeypatch):
    """?v=<커밋>이 붙은 정적 파일은 배포마다 주소가 바뀌므로 길게 캐시해도 안전하다."""
    db_path = Path(f"data/.test_static_cache_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    versioned = client.get("/static/app.css?v=abc1234")
    assert versioned.status_code == 200
    assert versioned.headers["Cache-Control"] == "public, max-age=31536000, immutable"

    # 버전이 없으면 낡은 파일이 굳을 수 있으니 그대로 둔다.
    plain = client.get("/static/app.css")
    assert plain.status_code == 200
    assert "immutable" not in plain.headers.get("Cache-Control", "")


def test_list_pages_show_relative_time(monkeypatch):
    """목록 화면은 대시보드와 같은 상대 시간 표기를 써야 한다.

    2026-08-04에 대시보드에만 적용해 초안·원문 목록은 절대 시각으로 남아 있었다.
    """
    db_path = Path(f"data/.test_list_relative_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    now_iso = datetime.now(LOCAL_TZ).isoformat()
    release_id = store.add_press_release(
        PressRelease(
            source_id="damyang-county",
            source_name="담양군청 보도자료",
            region="전남 담양",
            title="상대 시간 표기 점검 원문",
            url="https://example.com/relative-time",
            content="담양군은 점검을 진행했다고 밝혔다.",
            published_at=now_iso,
        )
    )
    assert release_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="상대 시간 표기 점검 초안",
            body="본문",
            review_note="점검",
            model="gemini-3.5-flash-lite",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    import re

    for path in ("/drafts", "/press-releases"):
        html = client.get(path).data.decode("utf-8")
        # 오늘 게시분은 경과 시간으로 읽힌다(방금 전 / N분 전 / N시간 전).
        assert re.search(r"(방금 전|\d+분 전|\d+시간 전)", html), path
        # 마우스를 올리면 정확한 시각을 볼 수 있어야 정보가 사라지지 않는다.
        assert "title=" in html, path


def test_date_only_publish_date_never_shows_fabricated_hours(monkeypatch):
    """원문이 날짜만 줄 때 시각을 지어내면 안 된다(2026-08-05 사용자 신고).

    "2026-08-05"를 00:00으로 채우는 바람에, 방금 수집한 기사가 오후에는
    "17시간 전"으로 보였다. 시각을 모르면 날짜 단위로만 말해야 한다.
    """
    from news_summary.web import format_relative_time_label

    today = datetime.now(LOCAL_TZ).date()
    # 신고 상황 그대로 — 오늘 날짜, 시각 없음
    assert format_relative_time_label(today.isoformat()) == "오늘"
    assert format_relative_time_label(today.strftime("%Y.%m.%d")) == "오늘"
    assert format_relative_time_label((today - timedelta(days=1)).isoformat()) == "어제"
    assert format_relative_time_label((today - timedelta(days=3)).isoformat()) == "3일 전"

    # 시각이 있는 값은 종전대로 시·분 단위로 읽힌다.
    precise = (datetime.now(LOCAL_TZ) - timedelta(hours=2)).isoformat()
    assert format_relative_time_label(precise) == "2시간 전"


def test_lists_lead_with_known_time_not_publish_date(monkeypatch):
    """목록의 앞 시각은 정확히 아는 값(수집·초안 생성)이어야 한다.

    게시일은 원문이 날짜만 주는 일이 잦아 신선도를 나타내지 못한다.
    """
    db_path = Path(f"data/.test_list_lead_time_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    today = datetime.now(LOCAL_TZ).date().isoformat()
    release_id = store.add_press_release(
        PressRelease(
            source_id="damyang-county",
            source_name="담양군청 보도자료",
            region="전남 담양",
            title="방금 수집한 기사",
            url="https://example.com/just-collected",
            content="담양군은 폭염 현장을 점검했다고 밝혔다.",
            published_at=today,  # 날짜만 — 실제 사이트가 주는 형태
        )
    )
    store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="방금 만든 초안",
            body="본문",
            review_note="점검",
            model="gemini-3.5-flash-lite",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    import re

    for path in ("/", "/drafts", "/press-releases"):
        html = client.get(path).data.decode("utf-8")
        # 방금 들어온 항목이니 앞 시각은 분 단위로 최신이어야 한다.
        assert re.search(r"(방금 전|\d+분 전)", html), path
        # 날짜만 아는 게시일을 시간 단위로 지어내지 않는다.
        assert "게시 오늘" in html or "게시" not in html, path


def test_hourly_collection_does_not_warn_between_normal_runs(monkeypatch):
    """정상 운영에서 매시간 경고가 켜지면 진짜 이상을 가린다.

    완주 간격은 "주기 + 회차 소요"라 매시간 실행이면 80~95분이 정상이다.
    2026-08-05 실측에서 lag 92분에 경고가 떴다.
    """
    db_path = Path(f"data/.test_hourly_no_warn_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import _auto_collector_timing_health

    finished = (datetime.now(LOCAL_TZ) - timedelta(minutes=92)).isoformat()
    status = {
        "enabled": True,
        "running": False,
        "thread_alive": True,
        "interval_seconds": 3600,
        "last_auto_finished_at": finished,
        "next_run_at": (datetime.now(LOCAL_TZ) + timedelta(minutes=10)).isoformat(),
    }
    health = _auto_collector_timing_health(status)
    assert health["status"] == "ok", health["message"]
    assert health["overdue"] is False

    # 두 주기를 넘기면(예: 3시간) 실제 이상이므로 경고해야 한다.
    status["last_auto_finished_at"] = (datetime.now(LOCAL_TZ) - timedelta(minutes=190)).isoformat()
    late = _auto_collector_timing_health(status)
    assert late["status"] == "warning"
    assert late["overdue"] is True


def test_relative_time_label_reads_as_elapsed_time():
    """목록에서는 절대 시각보다 경과 시간이 잘 읽힌다(2026-08-04 요청)."""
    from news_summary.web import LOCAL_TZ, format_relative_time_label

    now = datetime.now(LOCAL_TZ)
    assert format_relative_time_label(now.isoformat()) == "방금 전"
    assert format_relative_time_label((now - timedelta(minutes=25)).isoformat()) == "25분 전"
    assert format_relative_time_label((now - timedelta(hours=3)).isoformat()) == "3시간 전"
    assert format_relative_time_label((now - timedelta(days=1, hours=2)).isoformat()) == "어제"
    assert format_relative_time_label((now - timedelta(days=3)).isoformat()) == "3일 전"
    # 일주일이 넘으면 상대 표기가 오히려 헷갈려 날짜로 되돌린다.
    assert "." in format_relative_time_label((now - timedelta(days=40)).isoformat())
    assert format_relative_time_label(None) == "일시 미상"


def test_search_route_sends_query_to_draft_and_release_lists(monkeypatch):
    """검색 진입 경로가 없어 이용자가 /search를 직접 쳤고 404가 반복됐다(2026-08-04).

    검색 자체는 기사 목록·원문 목록에 이미 있으므로, /search는 그 검색으로 넘긴다.
    """
    db_path = Path(f"data/.test_search_route_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    to_drafts = client.get("/search", query_string={"q": "담양군"}, follow_redirects=False)
    assert to_drafts.status_code == 302
    assert "/drafts" in to_drafts.headers["Location"]
    assert "q=%EB%8B%B4%EC%96%91%EA%B5%B0" in to_drafts.headers["Location"]

    to_releases = client.get(
        "/search", query_string={"q": "담양군", "scope": "releases"}, follow_redirects=False
    )
    assert "/press-releases" in to_releases.headers["Location"]

    # 빈 검색어는 목록으로만 보낸다.
    empty = client.get("/search", query_string={"q": "  "}, follow_redirects=False)
    assert empty.status_code == 302
    assert empty.headers["Location"].endswith("/drafts")


def test_search_finds_collected_article_by_title_and_source(monkeypatch):
    """검색은 제목·기관명·원문 본문을 모두 훑어야 한다."""
    db_path = Path(f"data/.test_search_matching_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    store.add_press_release(
        PressRelease(
            source_id="damyang-county",
            source_name="담양군청 보도자료",
            region="전남 담양",
            title="담양군, 여름철 교통안전 캠페인 전개",
            url="https://example.com/damyang-traffic",
            content="담양군은 죽녹원 일대에서 교통안전 캠페인을 벌였다고 밝혔다.",
            published_at="2026-08-04",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    by_title = client.get("/press-releases", query_string={"q": "교통안전"}).data.decode("utf-8")
    assert "여름철 교통안전 캠페인" in by_title

    by_content = client.get("/press-releases", query_string={"q": "죽녹원"}).data.decode("utf-8")
    assert "여름철 교통안전 캠페인" in by_content

    no_hit = client.get("/press-releases", query_string={"q": "존재하지않는단어zzz"}).data.decode("utf-8")
    assert "여름철 교통안전 캠페인" not in no_hit


def test_search_treats_like_wildcards_as_literal_characters(monkeypatch):
    """%·_는 LIKE 와일드카드가 아니라 찾는 글자여야 한다 — 아니면 전량이 걸린다."""
    db_path = Path(f"data/.test_search_wildcard_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    store.add_press_release(
        PressRelease(
            source_id="damyang-county",
            source_name="담양군청 보도자료",
            region="전남 담양",
            title="담양군 관광객 30% 증가",
            url="https://example.com/damyang-percent",
            content="지난해 대비 30% 늘었다.",
            published_at="2026-08-04",
        )
    )
    store.add_press_release(
        PressRelease(
            source_id="damyang-county",
            source_name="담양군청 보도자료",
            region="전남 담양",
            title="담양군 죽녹원 야간개장",
            url="https://example.com/damyang-night",
            content="죽녹원을 야간에 연다.",
            published_at="2026-08-04",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    def titles(q):
        html = client.get("/press-releases", query_string={"q": q}).data.decode("utf-8")
        return ("30% 증가" in html, "죽녹원 야간개장" in html)

    # % 만 검색하면 %를 가진 기사만 나와야 한다(와일드카드였다면 둘 다 나온다).
    assert titles("%") == (True, False)
    # _ 도 마찬가지로 글자 그대로다 — 어느 기사에도 없으니 결과가 없어야 한다.
    assert titles("_") == (False, False)
    # 정상 검색어는 그대로 동작해야 한다.
    assert titles("죽녹원") == (False, True)
    assert titles("30%") == (True, False)


def test_operations_page_hosts_moved_menus_and_group_jumps(monkeypatch):
    """상단 메뉴에서 내린 두 화면은 운영 관리에서 들어갈 수 있어야 한다.

    카드가 30개가 넘어 스크롤로만 찾던 문제도 그룹 바로가기로 함께 해결한다.
    """
    db_path = Path(f"data/.test_ops_jump_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    html = operations_html(app.test_client())

    assert 'href="/gemini-usage"' in html
    assert 'href="/writing-settings"' in html
    for tab_id in ("core", "collect", "backup", "log", "access", "detail"):
        assert f"tab={tab_id}" in html, tab_id


def test_visitor_overview_separates_humans_from_bots(monkeypatch):
    """실사용자 수를 세려면 감시 스크립트·크롤러를 빼야 한다(2026-08-04 요청)."""
    db_path = Path(f"data/.test_visitor_humans_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    # 실제 요청 경로로 기록한다 — 저장되는 값은 원본 UA가 아니라 요약 표기라서,
    # 직접 넣으면 운영과 다른 데이터로 검증하게 된다(2026-08-04 실수).
    iphone_safari = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0) AppleWebKit/605.1.15 Safari/604.1"
    for forwarded_ip, user_agent in (
        ("211.234.10.5", iphone_safari),
        ("211.234.10.5", iphone_safari),  # 같은 사람의 두 번째 조회 → 1명으로 센다
        ("117.111.20.7", "Mozilla/5.0 (Windows NT 10.0; Win64) Chrome/126.0 Safari/537.36"),
        ("222.102.30.9", "python-httpx/0.28.1"),
        ("222.102.30.9", ""),
    ):
        client.get("/", headers={"CF-Connecting-IP": forwarded_ip, "User-Agent": user_agent})

    html = client.get("/operations", query_string={"tab": "access"}).data.decode("utf-8")

    assert "실사용자 2명 · 3건" in html
    assert "봇·자동화 2건" in html


def test_operations_health_ignores_disabled_source_failures(monkeypatch, tmp_path):
    """비활성 기관의 마지막 실패 기록이 영원히 경고로 남으면 안 된다.

    강진은 2026-07-30에 수집에서 뺐는데 마지막 상태가 "failed"로 굳어
    "반복 실패 1곳"이 계속 떴다. 수집 대상이 아니면 실패 목록에서 제외한다.
    """
    db_path = Path(f"data/.test_ops_health_disabled_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    store.record_source_collection_status(
        "gangjin-county",
        "강진군청 보도자료",
        "failed",
        "연결 실패",
        failure_stage="연결",
        failure_reason="timeout",
    )

    config_path = tmp_path / "sources.yaml"
    config_path.write_text(
        """
sources:
  - id: gangjin-county
    name: 강진군청 보도자료
    region: 전남 강진
    type: html_board
    enabled: false
""",
        encoding="utf-8",
    )

    from news_summary.web import _operations_health_report

    with_config = _operations_health_report(store, None, {"total": 0}, config_path)
    without_config = _operations_health_report(store, None, {"total": 0})

    assert with_config["priority_sources"] == []
    # 설정을 못 읽는 경우에는 종전대로 보수적으로 남긴다.
    assert len(without_config["priority_sources"]) == 1


def test_source_collection_health_ignores_disabled_source_failures(tmp_path):
    """서버가 수집하지 않는(중계로 넘긴) 기관의 마지막 실패 행이 "일시 장애 재검증"으로 영구히 남으면 안 된다.

    2026-11-19 실측: 영광+강진·남구·구례 4곳이 24시간이 지나도 빠지지 않았고, 중계 기관이 늘 때마다 하나씩 늘었다.
    """
    db_path = Path(f"data/.test_source_collection_health_disabled_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    store.record_source_collection_status(
        "gangjin-county", "강진군청 보도자료", "failed", "연결 실패",
        failure_stage="연결", failure_reason="ConnectTimeout",
    )
    store.record_source_collection_status(
        "active-county", "활성군청 보도자료", "failed", "연결 실패",
        failure_stage="연결", failure_reason="ConnectTimeout",
    )
    config_path = tmp_path / "sources.yaml"
    config_path.write_text(
        """
sources:
  - id: gangjin-county
    name: 강진군청 보도자료
    region: 전남 강진
    type: html_board
    enabled: false
  - id: active-county
    name: 활성군청 보도자료
    region: 전남 활성
    type: html_board
""",
        encoding="utf-8",
    )

    from news_summary.web import _source_collection_health_payload

    with_config = _source_collection_health_payload(store, config_path)
    without_config = _source_collection_health_payload(store)

    # 활성 기관의 실패는 그대로 센다 — 비활성만 빠진다.
    assert with_config["source_collection_temporary_count"] == 1
    assert with_config["source_collection_recent_failure_count"] == 1
    assert [item["source_id"] for item in with_config["source_collection_recent_failed_sources"]] == ["active-county"]
    assert with_config["source_collection_message"] == "일시 장애 재검증 대상 1곳"
    # 설정을 못 읽는 경우에는 종전대로 보수적으로 모두 센다.
    assert without_config["source_collection_temporary_count"] == 2
    assert without_config["source_collection_recent_failure_count"] == 2


def test_source_collection_health_is_ok_when_only_disabled_sources_failed(tmp_path):
    db_path = Path(f"data/.test_source_collection_health_only_disabled_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    for _ in range(3):
        store.record_source_collection_status(
            "gangjin-county", "강진군청 보도자료", "failed", "연결 실패",
            failure_stage="연결", failure_reason="ConnectTimeout",
        )
    config_path = tmp_path / "sources.yaml"
    config_path.write_text(
        """
sources:
  - id: gangjin-county
    name: 강진군청 보도자료
    region: 전남 강진
    type: html_board
    enabled: false
""",
        encoding="utf-8",
    )

    from news_summary.web import _source_collection_health_payload

    payload = _source_collection_health_payload(store, config_path)

    assert payload["source_collection_status"] == "ok"
    assert payload["source_collection_unresolved_count"] == 0
    assert payload["source_collection_temporary_count"] == 0
    assert payload["source_collection_recent_failure_count"] == 0
    assert payload["source_collection_message"] == "지자체 수집 상태 정상 범위"


LONG_TRANSIENT_SOURCES_YAML = """
sources:
  - id: active-county
    name: 활성군청 보도자료
    region: 전남 활성
    type: html_board
"""


def _record_runs_hours_ago(store: Store, hours_ago: list[float], status: str = "failed") -> None:
    """활성군청 점검 기록을 오래된 것부터 넣고 checked_at을 그 시각으로 되돌린다(id 순서 = 시간 순서)."""
    for hours in hours_ago:
        if status == "failed":
            store.record_source_collection_status(
                "active-county", "활성군청 보도자료", "failed", "활성군청 보도자료 수집 실패: ConnectTimeout",
                failure_stage="외부 사이트 응답 지연", failure_reason="응답 지연 또는 타임아웃",
            )
        else:
            store.record_source_collection_status("active-county", "활성군청 보도자료", "ok", "정상 수집")
        checked_at = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        with store.connect() as conn:
            row_id = conn.execute("SELECT MAX(id) AS id FROM source_collection_runs").fetchone()["id"]
            conn.execute("UPDATE source_collection_runs SET checked_at = ? WHERE id = ?", (checked_at, row_id))


def test_source_collection_health_flags_timeouts_lasting_over_six_hours_as_unresolved(tmp_path):
    """타임아웃(일시 장애)이라도 성공 없이 6시간 넘게 이어지면 미복구다.

    2026-12-04: 도청·광주 4개 구청이 7일 내내 타임아웃이었는데 '일시 장애 재검증'으로만 남아 경고가 안 떴다.
    """
    store = Store(Path(f"data/.test_long_transient_{uuid4().hex}.sqlite").resolve())
    store.init_db()
    _record_runs_hours_ago(store, [7, 6, 5, 4, 3, 2, 1, 0])
    config_path = tmp_path / "sources.yaml"
    config_path.write_text(LONG_TRANSIENT_SOURCES_YAML, encoding="utf-8")

    from news_summary.web import _source_collection_health_payload

    payload = _source_collection_health_payload(store, config_path)

    assert payload["source_collection_status"] == "error"
    assert payload["source_collection_message"] == "미복구 수집 실패 기관 1곳"
    assert payload["source_collection_unresolved_count"] == 1
    assert payload["source_collection_temporary_count"] == 0
    assert payload["source_collection_unresolved_sources"][0]["source_id"] == "active-county"


def test_source_collection_health_keeps_short_timeouts_temporary(tmp_path):
    """성공 뒤 2시간째 타임아웃(연속 4회)은 종전대로 일시 장애 재검증 대상이다."""
    store = Store(Path(f"data/.test_short_transient_{uuid4().hex}.sqlite").resolve())
    store.init_db()
    _record_runs_hours_ago(store, [3], status="ok")
    _record_runs_hours_ago(store, [2, 1.5, 1, 0])
    config_path = tmp_path / "sources.yaml"
    config_path.write_text(LONG_TRANSIENT_SOURCES_YAML, encoding="utf-8")

    from news_summary.web import _source_collection_health_payload

    payload = _source_collection_health_payload(store, config_path)

    assert payload["source_collection_status"] == "warning"
    assert payload["source_collection_message"] == "일시 장애 재검증 대상 1곳"
    assert payload["source_collection_unresolved_count"] == 0
    assert payload["source_collection_temporary_count"] == 1


def test_operations_health_flags_timeouts_lasting_over_six_hours_as_unresolved(monkeypatch, tmp_path):
    """운영 화면 점검도 서비스 상태와 같은 규칙으로 긴 타임아웃을 미복구 기관에 올린다."""
    db_path = Path(f"data/.test_ops_long_transient_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    _record_runs_hours_ago(store, [7, 6, 5, 4, 3, 2, 1, 0])
    config_path = tmp_path / "sources.yaml"
    config_path.write_text(LONG_TRANSIENT_SOURCES_YAML, encoding="utf-8")

    from news_summary.web import _operations_health_report

    report = _operations_health_report(store, None, {"total": 0}, config_path)

    assert report["unresolved_count"] == 1
    assert report["temporary_count"] == 0
    assert any(issue.startswith("미복구 기관: 활성군청 보도자료 8회 연속 실패") for issue in report["issues"])


def test_visitor_logs_export_requires_operations_password(monkeypatch):
    """CSV 내보내기도 운영 관리 잠금 뒤에 있어야 한다."""
    db_path = Path(f"data/.test_visitor_csv_auth_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "1")
    monkeypatch.setenv("NEWS_SUMMARY_TEST_OPERATIONS_AUTH", "1")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    blocked = client.get("/operations/visitor-logs/export", follow_redirects=False)
    assert blocked.status_code == 302
    assert "/operations/login" in blocked.headers["Location"]


def test_operations_requires_dedicated_password_even_when_admin_logged_in(monkeypatch):
    from werkzeug.security import generate_password_hash

    db_path = Path(f"data/.test_operations_dedicated_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "adminpass1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_REQUIRED", "1")
    monkeypatch.delenv("NEWS_SUMMARY_AUTH_DISABLED", raising=False)
    monkeypatch.setenv(
        "NEWS_SUMMARY_OPERATIONS_PASSWORD_HASH", generate_password_hash("opspass9999")
    )
    monkeypatch.setenv("NEWS_SUMMARY_TEST_OPERATIONS_AUTH", "1")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    # 관리자 로그인만으로는 운영 관리에 바로 들어갈 수 없다.
    client.post("/login", data={"password": "adminpass1234", "next": "/operations"})
    blocked = client.get("/operations", follow_redirects=False)
    assert blocked.status_code == 302
    assert "/operations/login" in blocked.headers["Location"]

    # 관리자 비밀번호로는 운영 전용 게이트를 통과하지 못한다.
    wrong = client.post(
        "/operations/login",
        data={"password": "adminpass1234", "next": "/operations"},
        follow_redirects=True,
    )
    assert "관리자 비밀번호가 올바르지 않습니다." in wrong.data.decode("utf-8")

    # 운영 전용 비밀번호로만 진입할 수 있다.
    right = client.post(
        "/operations/login",
        data={"password": "opspass9999", "next": "/operations"},
        follow_redirects=True,
    )
    assert "운영 관리" in right.data.decode("utf-8")


def test_operations_page_redirects_to_admin_setup_when_password_is_missing(monkeypatch):
    db_path = Path(f"data/.test_operations_access_setup_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "1")
    monkeypatch.setenv("NEWS_SUMMARY_TEST_OPERATIONS_AUTH", "1")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    response = client.get("/operations", follow_redirects=False)

    assert response.status_code == 302
    assert "/admin/setup" in response.headers["Location"]


def test_pages_have_distinct_browser_titles(monkeypatch):
    db_path = Path(f"data/.test_titles_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    # 컨텍스트 프로세서 기본 제목(뷰가 page_title을 안 넘기는 페이지)
    assert "<title>대시보드 · KBC NEWS EXPRESS</title>" in client.get("/").get_data(as_text=True)
    assert "<title>Gemini 사용량 · KBC NEWS EXPRESS</title>" in client.get("/gemini-usage").get_data(as_text=True)
    # 뷰가 page_title을 넘기는 페이지(초안)는 그 값이 제목에 반영된다.
    drafts_html = client.get("/drafts").get_data(as_text=True)
    assert "· KBC NEWS EXPRESS</title>" in drafts_html
    assert "<title>KBC NEWS EXPRESS</title>" not in drafts_html


def test_security_headers_are_applied(monkeypatch):
    db_path = Path(f"data/.test_security_headers_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    response = client.get("/")
    assert response.headers["X-Request-ID"]
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "same-origin"
    assert "camera=()" in response.headers["Permissions-Policy"]
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]

    # script-src는 'unsafe-inline' 대신 요청별 nonce를 쓰고, 인라인 스크립트에 같은 nonce가 붙는다.
    csp = response.headers["Content-Security-Policy"]
    assert "script-src 'self' 'unsafe-inline'" not in csp
    nonce_match = re.search(r"script-src 'self' 'nonce-([A-Za-z0-9_-]+)'", csp)
    assert nonce_match
    assert f'<script nonce="{nonce_match.group(1)}">' in response.get_data(as_text=True)

    operations = client.get("/operations")
    assert operations.headers["Cache-Control"] == "no-store, max-age=0"
    assert operations.headers["Pragma"] == "no-cache"
    assert operations.headers["Expires"] == "0"

    gemini_usage = client.get("/gemini-usage")
    assert gemini_usage.headers["Cache-Control"] == "no-store, max-age=0"

    health_details = client.get("/healthz/details")
    assert health_details.headers["Cache-Control"] == "no-store, max-age=0"


def test_request_id_header_accepts_safe_incoming_value(monkeypatch):
    db_path = Path(f"data/.test_request_id_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    response = app.test_client().get("/", headers={"X-Request-ID": "support-case-123"})

    assert response.headers["X-Request-ID"] == "support-case-123"


def test_unhandled_error_response_includes_request_id(monkeypatch):
    db_path = Path(f"data/.test_request_id_error_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = False

    @app.get("/boom")
    def boom():
        raise RuntimeError("forced failure")

    response = app.test_client().get("/boom", headers={"X-Request-ID": "support-case-500"})

    assert response.status_code == 500
    assert response.headers["X-Request-ID"] == "support-case-500"
    assert "요청 ID: support-case-500" in response.data.decode("utf-8")


def test_https_security_headers_and_session_cookie_defaults_on_render(monkeypatch):
    db_path = Path(f"data/.test_render_security_headers_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-test")
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")
    monkeypatch.setenv("NEWS_SUMMARY_SECRET_KEY", "test-secret-key-long-enough-for-session")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    response = client.get("/", base_url="https://news-express.example.com")
    assert response.headers["Strict-Transport-Security"] == "max-age=31536000; includeSubDomains"
    assert app.config["SESSION_COOKIE_HTTPONLY"] is True
    assert app.config["SESSION_COOKIE_SAMESITE"] == "Lax"
    assert app.config["SESSION_COOKIE_SECURE"] is True

    login = client.post(
        "/login",
        data={"password": "secret1234", "next": "/"},
        base_url="https://news-express.example.com",
    )
    cookie = login.headers["Set-Cookie"]
    assert "Secure" in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=Lax" in cookie


def test_csrf_protection_rejects_missing_token_when_enabled(monkeypatch):
    db_path = Path(f"data/.test_csrf_missing_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_TEST_CSRF", "1")
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    response = client.post("/login", data={"password": "secret1234"}, follow_redirects=False)

    assert response.status_code == 400
    assert "요청 보안 토큰이 유효하지 않습니다." in response.data.decode("utf-8")


def test_csrf_protection_accepts_rendered_token_when_enabled(monkeypatch):
    db_path = Path(f"data/.test_csrf_valid_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_TEST_CSRF", "1")
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    page = client.get("/login")
    token_match = re.search(r'name="_csrf_token" value="([^"]+)"', page.data.decode("utf-8"))
    assert token_match

    response = client.post(
        "/login",
        data={"password": "secret1234", "next": "/", "_csrf_token": token_match.group(1)},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/")


def test_auth_rate_limit_blocks_repeated_failed_login(monkeypatch):
    db_path = Path(f"data/.test_auth_rate_limit_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_TEST_AUTH_RATE_LIMIT", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_RATE_LIMIT_MAX_FAILURES", "2")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_RATE_LIMIT_WINDOW_SECONDS", "60")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_RATE_LIMIT_LOCK_SECONDS", "60")
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")

    from news_summary import web as web_module

    web_module._auth_rate_limit_attempts.clear()
    app = web_module.create_app()
    app.testing = True
    client = app.test_client()

    first = client.post("/login", data={"password": "wrong"}, follow_redirects=False)
    second = client.post("/login", data={"password": "wrong-again"}, follow_redirects=False)
    blocked = client.post("/login", data={"password": "secret1234", "next": "/"}, follow_redirects=False)

    assert first.status_code == 200
    assert second.status_code == 200
    assert blocked.status_code == 429
    assert "비밀번호 입력 시도가 많아 잠시 제한했습니다." in blocked.data.decode("utf-8")


def test_auth_rate_limit_success_clears_failed_login_count(monkeypatch):
    db_path = Path(f"data/.test_auth_rate_limit_clear_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_TEST_AUTH_RATE_LIMIT", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_RATE_LIMIT_MAX_FAILURES", "2")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_RATE_LIMIT_WINDOW_SECONDS", "60")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_RATE_LIMIT_LOCK_SECONDS", "60")
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")

    from news_summary import web as web_module

    web_module._auth_rate_limit_attempts.clear()
    app = web_module.create_app()
    app.testing = True
    client = app.test_client()

    client.post("/login", data={"password": "wrong"}, follow_redirects=False)
    first_success = client.post("/login", data={"password": "secret1234", "next": "/"}, follow_redirects=False)
    client.post("/logout", follow_redirects=False)
    client.post("/login", data={"password": "wrong"}, follow_redirects=False)
    second_success = client.post("/login", data={"password": "secret1234", "next": "/"}, follow_redirects=False)

    assert first_success.status_code == 302
    assert second_success.status_code == 302


def test_client_ip_prefers_rightmost_forwarded_for(monkeypatch):
    db_path = Path(f"data/.test_client_ip_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import _client_ip, create_app

    app = create_app()

    # 공격자가 왼쪽에 위조 IP를 끼워도 신뢰 프록시가 마지막에 붙인 맨 오른쪽만 취한다.
    with app.test_request_context(headers={"X-Forwarded-For": "1.2.3.4, 203.0.113.9"}):
        assert _client_ip() == "203.0.113.9"
    # CF-Connecting-IP는 Cloudflare가 채우는 실제 방문자 IP이므로 최우선 신뢰한다.
    with app.test_request_context(
        headers={"CF-Connecting-IP": "9.9.9.9", "X-Forwarded-For": "1.2.3.4, 203.0.113.9"}
    ):
        assert _client_ip() == "9.9.9.9"
    # X-Forwarded-For가 없으면 remote_addr로 폴백한다.
    with app.test_request_context(environ_base={"REMOTE_ADDR": "198.51.100.7"}):
        assert _client_ip() == "198.51.100.7"


def test_auth_rate_limit_keys_on_cloudflare_connecting_ip(monkeypatch):
    db_path = Path(f"data/.test_auth_rate_limit_cf_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_TEST_AUTH_RATE_LIMIT", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_RATE_LIMIT_MAX_FAILURES", "2")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_RATE_LIMIT_WINDOW_SECONDS", "60")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_RATE_LIMIT_LOCK_SECONDS", "60")
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")

    from news_summary import web as web_module

    web_module._auth_rate_limit_attempts.clear()
    app = web_module.create_app()
    app.testing = True
    client = app.test_client()

    # Cloudflare 뒤에서는 CF-Connecting-IP가 실제 방문자다. 요청마다 엣지 노드가 바뀌어
    # X-Forwarded-For가 달라져도(172.69·141.101·104.22 등), CF-Connecting-IP가 같으면
    # 같은 방문자로 묶여 잠금이 유지돼야 한다.
    client.post("/login", data={"password": "wrong"},
                headers={"CF-Connecting-IP": "203.0.113.9", "X-Forwarded-For": "172.69.1.1"})
    client.post("/login", data={"password": "wrong"},
                headers={"CF-Connecting-IP": "203.0.113.9", "X-Forwarded-For": "141.101.2.2"})
    blocked = client.post("/login", data={"password": "secret1234", "next": "/"},
                          headers={"CF-Connecting-IP": "203.0.113.9", "X-Forwarded-For": "104.22.3.3"})

    assert blocked.status_code == 429


def test_auth_rate_limit_not_bypassed_by_spoofed_forwarded_for(monkeypatch):
    db_path = Path(f"data/.test_auth_rate_limit_spoof_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_TEST_AUTH_RATE_LIMIT", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_RATE_LIMIT_MAX_FAILURES", "2")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_RATE_LIMIT_WINDOW_SECONDS", "60")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_RATE_LIMIT_LOCK_SECONDS", "60")
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")

    from news_summary import web as web_module

    web_module._auth_rate_limit_attempts.clear()
    app = web_module.create_app()
    app.testing = True
    client = app.test_client()

    # 공격자가 매 요청 왼쪽 위조 IP를 바꿔도 신뢰 프록시가 붙인 오른쪽 IP는 동일하다.
    client.post(
        "/login",
        data={"password": "wrong"},
        headers={"X-Forwarded-For": "10.0.0.1, 203.0.113.9"},
    )
    client.post(
        "/login",
        data={"password": "wrong"},
        headers={"X-Forwarded-For": "10.0.0.2, 203.0.113.9"},
    )
    blocked = client.post(
        "/login",
        data={"password": "secret1234", "next": "/"},
        headers={"X-Forwarded-For": "10.0.0.3, 203.0.113.9"},
    )

    assert blocked.status_code == 429


def test_auth_rate_limit_not_bypassed_by_user_agent_rotation(monkeypatch):
    db_path = Path(f"data/.test_auth_rate_limit_ua_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_TEST_AUTH_RATE_LIMIT", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_RATE_LIMIT_MAX_FAILURES", "2")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_RATE_LIMIT_WINDOW_SECONDS", "60")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_RATE_LIMIT_LOCK_SECONDS", "60")
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")

    from news_summary import web as web_module

    web_module._auth_rate_limit_attempts.clear()
    app = web_module.create_app()
    app.testing = True
    client = app.test_client()

    # 같은 IP에서 User-Agent만 매번 바꿔도 잠금이 유지돼야 한다.
    client.post(
        "/login",
        data={"password": "wrong"},
        headers={"X-Forwarded-For": "203.0.113.9", "User-Agent": "rotating-agent-1"},
    )
    client.post(
        "/login",
        data={"password": "wrong"},
        headers={"X-Forwarded-For": "203.0.113.9", "User-Agent": "rotating-agent-2"},
    )
    blocked = client.post(
        "/login",
        data={"password": "secret1234", "next": "/"},
        headers={"X-Forwarded-For": "203.0.113.9", "User-Agent": "rotating-agent-3"},
    )

    assert blocked.status_code == 429


def test_login_clears_prior_session_state_on_success(monkeypatch):
    db_path = Path(f"data/.test_login_session_rotate_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")

    from news_summary import web as web_module

    web_module._auth_rate_limit_attempts.clear()
    app = web_module.create_app()
    app.testing = True
    client = app.test_client()

    # 로그인 전 익명 세션에 잔여 값을 심어 둔다.
    with client.session_transaction() as sess:
        sess["planted_stale_flag"] = "attacker"

    response = client.post(
        "/login", data={"password": "secret1234", "next": "/"}, follow_redirects=False
    )
    assert response.status_code == 302

    # 로그인 성공 시 세션이 재발급되어 이전 값은 사라지고 인증 플래그만 남는다.
    with client.session_transaction() as sess:
        assert sess.get("admin_authenticated") is True
        assert "planted_stale_flag" not in sess


def test_dangerous_operations_render_confirmation_prompts(monkeypatch):
    db_path = Path(f"data/.test_operation_confirmations_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    dashboard_html = client.get("/").data.decode("utf-8")
    operations_page = operations_html(client)
    gemini_html = client.get("/gemini-usage").data.decode("utf-8")

    assert "수동 재수집을 시작할까요?" in dashboard_html
    assert "자동 수집 설정을 변경할까요?" in operations_page
    assert "백업 복구 작업을 진행할까요?" in operations_page
    assert "로컬 Gemini 사용량 기록을 초기화할까요?" in gemini_html


def test_admin_setup_enables_login_without_env_password(monkeypatch):
    db_path = Path(f"data/.test_admin_setup_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")
    monkeypatch.delenv("NEWS_SUMMARY_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("NEWS_SUMMARY_ADMIN_PASSWORD_HASH", raising=False)

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    setup = client.post(
        "/admin/setup",
        data={"password": "PressRoom-47-Delta", "confirm_password": "PressRoom-47-Delta"},
        follow_redirects=True,
    )
    assert "관리자 로그인을 활성화했습니다." in setup.data.decode("utf-8")

    client.post("/logout")
    # 첫 화면 /는 로그인 없이도 대시보드를 보여 준다(2026-08-12 지시), 내부 화면은 로그인.
    assert client.get("/card-news", follow_redirects=False).status_code == 200
    assert client.get("/", follow_redirects=False).status_code == 200
    protected = client.get("/writing-settings", follow_redirects=False)
    assert protected.status_code == 302
    assert "/login" in protected.headers["Location"]


def test_admin_setup_is_accessible_when_auth_required_without_password(monkeypatch):
    db_path = Path(f"data/.test_admin_required_setup_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_REQUIRED", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")
    monkeypatch.delenv("NEWS_SUMMARY_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("NEWS_SUMMARY_ADMIN_PASSWORD_HASH", raising=False)

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    setup_page = client.get("/admin/setup", follow_redirects=False)
    assert setup_page.status_code == 200
    assert "관리자 비밀번호" in setup_page.data.decode("utf-8")

    setup = client.post(
        "/admin/setup",
        data={"password": "PressRoom-48-Delta", "confirm_password": "PressRoom-48-Delta"},
        follow_redirects=True,
    )
    assert "관리자 로그인을 활성화했습니다." in setup.data.decode("utf-8")


def test_admin_setup_rejects_weak_password(monkeypatch):
    db_path = Path(f"data/.test_admin_setup_weak_password_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")
    monkeypatch.delenv("NEWS_SUMMARY_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("NEWS_SUMMARY_ADMIN_PASSWORD_HASH", raising=False)

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    response = client.post(
        "/admin/setup",
        data={"password": "news1234", "confirm_password": "news1234"},
        follow_redirects=True,
    )

    html = response.data.decode("utf-8")
    assert "관리자 비밀번호가 상용 운영 기준에 약합니다" in html
    assert "12자 미만" in html
    assert "예측 쉬운 단어" in html

    protected = client.get("/", follow_redirects=False)
    assert protected.status_code == 200


def test_operations_password_change_stores_weak_db_password(monkeypatch):
    db_path = Path(f"data/.test_ops_pw_change_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "skwmakzl1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "1")
    monkeypatch.setenv("NEWS_SUMMARY_TEST_OPERATIONS_AUTH", "1")

    from news_summary.auth import operations_password_source, verify_operations_password
    from news_summary.storage import Store
    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    # 현재는 관리자 비밀번호(skwmakzl1)로 운영 접근을 연다.
    client.post("/operations/login", data={"password": "skwmakzl1", "next": "/operations"})

    # 잘못된 현재 비밀번호는 거부.
    wrong = client.post(
        "/operations/password",
        data={"current_password": "nope", "new_password": "op99", "confirm_password": "op99"},
        follow_redirects=True,
    )
    assert "현재 운영 관리 비밀번호가 올바르지 않습니다." in wrong.data.decode("utf-8")

    # 약한 새 비밀번호(op99)도 허용되어 DB에 저장된다.
    ok = client.post(
        "/operations/password",
        data={"current_password": "skwmakzl1", "new_password": "op99", "confirm_password": "op99"},
        follow_redirects=True,
    )
    assert "운영 관리 비밀번호를 변경했습니다." in ok.data.decode("utf-8")

    store = Store(db_path)
    assert operations_password_source(store) == "database"
    assert verify_operations_password(store, "op99") is True
    # DB 전용 비밀번호가 생겼으므로 이제 관리자 비밀번호로는 운영 로그인이 안 된다.
    assert verify_operations_password(store, "skwmakzl1") is False


def test_operations_password_change_rejects_too_short(monkeypatch):
    db_path = Path(f"data/.test_ops_pw_short_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "skwmakzl1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "1")
    monkeypatch.setenv("NEWS_SUMMARY_TEST_OPERATIONS_AUTH", "1")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()
    client.post("/operations/login", data={"password": "skwmakzl1", "next": "/operations"})

    resp = client.post(
        "/operations/password",
        data={"current_password": "skwmakzl1", "new_password": "ab", "confirm_password": "ab"},
        follow_redirects=True,
    )
    assert "새 비밀번호를 사용할 수 없습니다" in resp.data.decode("utf-8")


def test_operations_page_changes_database_admin_password(monkeypatch):
    db_path = Path(f"data/.test_admin_password_change_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")
    monkeypatch.delenv("NEWS_SUMMARY_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("NEWS_SUMMARY_ADMIN_PASSWORD_HASH", raising=False)

    from news_summary.auth import set_admin_password
    from news_summary.web import create_app

    store = Store(db_path)
    store.init_db()
    set_admin_password(store, "oldpass123")

    app = create_app()
    app.testing = True
    client = app.test_client()

    client.post("/login", data={"password": "oldpass123", "next": "/"})
    operations_page = operations_html(client)
    assert "관리자 비밀번호" in operations_page
    assert "확인 후 변경 열기" in operations_page
    assert 'action="/operations/admin-password"' not in operations_page

    wrong_unlock = client.post(
        "/operations/admin-password/unlock",
        data={"current_password": "wrong"},
        follow_redirects=True,
    )
    wrong_unlock_html = wrong_unlock.data.decode("utf-8")
    assert "현재 관리자 비밀번호가 올바르지 않습니다." in wrong_unlock_html
    assert 'action="/operations/admin-password"' not in wrong_unlock_html

    unlock = client.post(
        "/operations/admin-password/unlock",
        data={"current_password": "oldpass123"},
        follow_redirects=True,
    )
    unlocked_html = unlock.data.decode("utf-8")
    assert "관리자 비밀번호 변경 입력칸을 열었습니다." in unlocked_html
    assert "비밀번호 변경" in unlocked_html
    assert 'action="/operations/admin-password"' in unlocked_html

    weak_change = client.post(
        "/operations/admin-password",
        data={"new_password": "newpass123", "confirm_password": "newpass123"},
        follow_redirects=True,
    )
    assert "새 관리자 비밀번호가 상용 운영 기준에 약합니다" in weak_change.data.decode("utf-8")

    changed = client.post(
        "/operations/admin-password",
        data={"new_password": "NextPass-48!", "confirm_password": "NextPass-48!"},
        follow_redirects=True,
    )
    assert "관리자 비밀번호를 변경했습니다." in changed.data.decode("utf-8")

    client.post("/logout")
    old_login = client.post("/login", data={"password": "oldpass123"}, follow_redirects=True)
    assert "관리자 비밀번호가 올바르지 않습니다." in old_login.data.decode("utf-8")

    new_login = client.post("/login", data={"password": "NextPass-48!", "next": "/"}, follow_redirects=True)
    assert "로그아웃" in new_login.data.decode("utf-8")


def test_operations_page_does_not_override_environment_admin_password(monkeypatch):
    db_path = Path(f"data/.test_env_admin_password_change_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "envpass123")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    client.post("/login", data={"password": "envpass123", "next": "/"})
    operations_page = operations_html(client)
    assert ".env 관리" in operations_page

    response = client.post(
        "/operations/admin-password",
        data={"current_password": "envpass123", "new_password": "newpass123", "confirm_password": "newpass123"},
        follow_redirects=True,
    )
    html = response.data.decode("utf-8")
    assert ".env의 관리자 비밀번호 설정이 우선 적용 중" in html

    client.post("/logout")
    new_login = client.post("/login", data={"password": "newpass123"}, follow_redirects=True)
    assert "관리자 비밀번호가 올바르지 않습니다." in new_login.data.decode("utf-8")


def test_environment_admin_password_takes_priority_over_stored_hash(monkeypatch):
    db_path = Path(f"data/.test_env_admin_password_priority_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "envpass123")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")

    store = Store(db_path)
    store.init_db()
    from news_summary.auth import set_admin_password

    set_admin_password(store, "dbpass123")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    db_login = client.post("/login", data={"password": "dbpass123"}, follow_redirects=True)
    assert "관리자 비밀번호가 올바르지 않습니다." in db_login.data.decode("utf-8")

    env_login = client.post("/login", data={"password": "envpass123", "next": "/"}, follow_redirects=True)
    assert "로그아웃" in env_login.data.decode("utf-8")


def test_source_detail_uses_current_config_name_for_existing_rows(monkeypatch):
    db_path = Path(f"data/.test_source_detail_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="jindo-county",
            source_name="진도군 농업기술센터 보도자료",
            region="전남 진도",
            title="진도군 군정뉴스",
            url="https://example.com/jindo-news",
            content="진도군은 군정 소식을 안내한다고 밝혔다.",
            published_at="2026-05-20",
        )
    )
    assert release_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="진도군 군정뉴스",
            body="진도군이 군정 소식을 안내했습니다.",
            review_note="",
            model="gemini-3.1-flash-lite:gemini",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    html = client.get("/sources/jindo-county").data.decode("utf-8")
    releases_html = client.get("/press-releases").data.decode("utf-8")

    assert "진도군청 보도자료" in html
    # 글마다 붙는 모델 배지는 숨긴다(2026-11-25 요청). 목록에는 글 자체가 보여야 한다.
    assert "진도군 군정뉴스" in html and "진도군 군정뉴스" in releases_html
    assert 'class="badge badge-gemini-lite"' not in html
    assert 'class="badge badge-gemini-lite"' not in releases_html
    assert "진도군 농업기술센터 보도자료" not in releases_html
    assert 'href="/press-releases?draft=missing&amp;source=jindo-county"' in html
    assert 'href="/press-releases?draft=date_issue&amp;source=jindo-county"' in html
    assert 'href="/press-releases?asset=with&amp;source=jindo-county"' in html
    assert 'href="/press-releases?source=jindo-county"' in html
    assert 'href="/ops-logs?tab=collector&amp;q=source_id%3Djindo-county"' in html


def test_source_detail_shows_operational_counts_and_shortcuts(monkeypatch):
    db_path = Path(f"data/.test_source_detail_shortcuts_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("NEWS_SUMMARY_DATABASE_URL", "")
    store = Store(db_path)
    store.init_db()
    today_iso = datetime.now(LOCAL_TZ).date().isoformat()
    drafted_id = store.add_press_release(
        PressRelease(
            source_id="jindo-county",
            source_name="진도군청 보도자료",
            region="전남 진도",
            title="오늘 수집 원문",
            url="https://example.com/jindo-today",
            content="오늘 수집된 정상 보도자료입니다.",
            published_at=today_iso,
            assets=[
                PressReleaseAsset(
                    url="https://example.com/jindo-thumb.jpg",
                    title="현장 사진",
                    filename="jindo-thumb.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    assert drafted_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=drafted_id,
            title="오늘 수집 원문",
            body="오늘 수집된 정상 보도자료입니다.",
            review_note="",
            model="gemini-3.5-flash:gemini",
        )
    )
    store.add_press_release(
        PressRelease(
            source_id="jindo-county",
            source_name="진도군청 보도자료",
            region="전남 진도",
            title="게시일 미정 원문",
            url="https://example.com/jindo-date-issue",
            content="게시일이 아직 정리되지 않은 보도자료입니다.",
            published_at="미정",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    html = client.get("/sources/jindo-county").data.decode("utf-8")

    assert f'href="/press-releases?source=jindo-county&amp;date={today_iso}"' in html
    assert 'href="/press-releases?draft=missing&amp;source=jindo-county"' in html
    assert 'href="/press-releases?draft=date_issue&amp;source=jindo-county"' in html
    assert 'href="/press-releases?asset=with&amp;source=jindo-county"' in html
    assert "운영 확인:" in html
    assert "초안 없는 원문 1건" in html
    assert "게시일 확인 원문 1건" in html
    assert "게시일 파싱 실패" in html
    assert "첨부 1개" in html


def test_source_detail_shows_recent_activity_trend(monkeypatch):
    db_path = Path(f"data/.test_source_detail_activity_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("NEWS_SUMMARY_DATABASE_URL", "")
    store = Store(db_path)
    store.init_db()
    today = datetime.now(LOCAL_TZ).date()
    yesterday = today - timedelta(days=1)
    two_days_ago = today - timedelta(days=2)

    today_release_id = store.add_press_release(
        PressRelease(
            source_id="jindo-county",
            source_name="진도군청 보도자료",
            region="전남 진도",
            title="오늘 원문",
            url="https://example.com/jindo-trend-today",
            content="오늘 원문입니다.",
            published_at=today.isoformat(),
        )
    )
    yesterday_release_id = store.add_press_release(
        PressRelease(
            source_id="jindo-county",
            source_name="진도군청 보도자료",
            region="전남 진도",
            title="어제 원문",
            url="https://example.com/jindo-trend-yesterday",
            content="어제 원문입니다.",
            published_at=yesterday.isoformat(),
        )
    )
    store.add_press_release(
        PressRelease(
            source_id="jindo-county",
            source_name="진도군청 보도자료",
            region="전남 진도",
            title="그제 원문",
            url="https://example.com/jindo-trend-two-days",
            content="그제 원문입니다.",
            published_at=two_days_ago.isoformat(),
        )
    )
    assert today_release_id is not None
    assert yesterday_release_id is not None

    today_draft_id = store.add_article_draft(
        ArticleDraft(
            press_release_id=today_release_id,
            title="오늘 초안",
            body="오늘 초안입니다.",
            review_note="",
            model="gemini-3.5-flash:gemini",
        )
    )
    yesterday_draft_id = store.add_article_draft(
        ArticleDraft(
            press_release_id=yesterday_release_id,
            title="어제 초안",
            body="어제 초안입니다.",
            review_note="",
            model="gemini-3.5-flash:gemini",
        )
    )
    assert today_draft_id is not None
    assert yesterday_draft_id is not None
    store.set_draft_status(yesterday_draft_id, "approved")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    html = app.test_client().get("/sources/jindo-county").data.decode("utf-8")

    assert "최근 3일 수집/초안 추이" in html
    assert "원문 1건 · 초안 1건" in html
    assert "미변환 0건" in html
    assert "검수 대기 1건" in html
    assert "미변환 1건" in html
    assert f'href="/press-releases?source=jindo-county&amp;date={today.isoformat()}"' in html
    assert f'href="/press-releases?source=jindo-county&amp;date={yesterday.isoformat()}"' in html
    assert f'href="/press-releases?source=jindo-county&amp;date={two_days_ago.isoformat()}"' in html
    assert f'href="/drafts?source=jindo-county&amp;date={today.isoformat()}"' in html


def test_source_detail_highlights_activity_alerts(monkeypatch):
    db_path = Path(f"data/.test_source_detail_activity_alerts_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("NEWS_SUMMARY_DATABASE_URL", "")
    store = Store(db_path)
    store.init_db()
    today = datetime.now(LOCAL_TZ).date()
    yesterday = today - timedelta(days=1)
    two_days_ago = today - timedelta(days=2)

    yesterday_release_id = store.add_press_release(
        PressRelease(
            source_id="jindo-county",
            source_name="진도군청 보도자료",
            region="전남 진도",
            title="어제 원문",
            url="https://example.com/jindo-alert-yesterday",
            content="어제 원문입니다.",
            published_at=yesterday.isoformat(),
        )
    )
    store.add_press_release(
        PressRelease(
            source_id="jindo-county",
            source_name="진도군청 보도자료",
            region="전남 진도",
            title="그제 원문",
            url="https://example.com/jindo-alert-two-days",
            content="그제 원문입니다.",
            published_at=two_days_ago.isoformat(),
        )
    )
    assert yesterday_release_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=yesterday_release_id,
            title="어제 초안",
            body="어제 초안입니다.",
            review_note="",
            model="gemini-3.5-flash:gemini",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    html = app.test_client().get("/sources/jindo-county").data.decode("utf-8")

    assert "오늘 수집 없음" in html
    assert "최근 3일 미변환 1건" in html
    assert "미변환 1건" in html
    assert f'href="/press-releases?source=jindo-county&amp;date={today.isoformat()}"' in html


def test_source_detail_shows_recent_collection_history(monkeypatch):
    db_path = Path(f"data/.test_source_detail_history_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("NEWS_SUMMARY_DATABASE_URL", "")
    store = Store(db_path)
    store.init_db()
    now_utc = datetime.now(timezone.utc)
    with store.connect() as conn:
        conn.execute(
            """
            INSERT INTO source_collection_runs
            (source_id, source_name, status, message, failure_stage, failure_reason,
             releases_found, inserted_count, repaired_dates, checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "jindo-county",
                "진도군청 보도자료",
                "failed",
                "TLS 연결 시간 초과",
                "외부 사이트 응답 지연",
                "TLS 연결 시간 초과",
                0,
                0,
                0,
                (now_utc - timedelta(minutes=40)).isoformat(),
            ),
        )
        conn.execute(
            """
            INSERT INTO source_collection_runs
            (source_id, source_name, status, message, failure_stage, failure_reason,
             releases_found, inserted_count, repaired_dates, checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "jindo-county",
                "진도군청 보도자료",
                "ok",
                "자동 재검증 통과 · 원문 검증 통과 2건, 새로 저장 1건",
                "",
                "",
                2,
                1,
                0,
                (now_utc - timedelta(minutes=20)).isoformat(),
            ),
        )
        conn.execute(
            """
            INSERT INTO source_collection_runs
            (source_id, source_name, status, message, failure_stage, failure_reason,
             releases_found, inserted_count, repaired_dates, checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "jindo-county",
                "진도군청 보도자료",
                "ok",
                "원문 검증 통과 3건, 새로 저장 2건",
                "",
                "",
                3,
                2,
                1,
                (now_utc - timedelta(minutes=5)).isoformat(),
            ),
        )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    html = client.get("/sources/jindo-county").data.decode("utf-8")

    assert "최근 수집 이력" in html
    assert "최근 24시간 실패 1건" in html
    assert "자동 복구 1건" in html
    assert "일시 지연" in html
    assert "자동 복구" in html
    assert "정상" in html
    assert "외부 사이트 응답 지연" in html
    assert "확인 2건 · 저장 1건" in html
    assert "확인 3건 · 저장 2건 · 보정 1건" in html


def test_source_detail_shows_failure_summary(monkeypatch):
    db_path = Path(f"data/.test_source_detail_failure_summary_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("NEWS_SUMMARY_DATABASE_URL", "")
    store = Store(db_path)
    store.init_db()
    now_utc = datetime.now(timezone.utc)
    with store.connect() as conn:
        for payload in (
            (
                "failed",
                "TLS 연결 시간 초과",
                "외부 사이트 응답 지연",
                "TLS 연결 시간 초과",
                0,
                0,
                0,
                (now_utc - timedelta(hours=6)).isoformat(),
            ),
            (
                "failed",
                "TLS 연결 시간 초과",
                "외부 사이트 응답 지연",
                "TLS 연결 시간 초과",
                0,
                0,
                0,
                (now_utc - timedelta(hours=5)).isoformat(),
            ),
            (
                "failed",
                "본문 파싱 실패",
                "본문 파싱 실패",
                "선택자 불일치",
                0,
                0,
                0,
                (now_utc - timedelta(hours=2)).isoformat(),
            ),
            (
                "ok",
                "원문 검증 통과 2건, 새로 저장 1건",
                "",
                "",
                2,
                1,
                0,
                (now_utc - timedelta(minutes=20)).isoformat(),
            ),
        ):
            status, message, failure_stage, failure_reason, releases_found, inserted_count, repaired_dates, checked_at = payload
            conn.execute(
                """
                INSERT INTO source_collection_runs
                (source_id, source_name, status, message, failure_stage, failure_reason,
                 releases_found, inserted_count, repaired_dates, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "jindo-county",
                    "진도군청 보도자료",
                    status,
                    message,
                    failure_stage,
                    failure_reason,
                    releases_found,
                    inserted_count,
                    repaired_dates,
                    checked_at,
                ),
            )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    html = client.get("/sources/jindo-county").data.decode("utf-8")

    assert "최근 실패 원인 요약" in html
    assert "최근 7일 실패 3건" in html
    assert "일시 장애 2건" in html
    assert "구조 문제 1건" in html
    assert "외부 사이트 응답 지연" in html
    assert "2건" in html
    assert "본문 파싱 실패" in html
    assert "선택자 불일치" in html
    assert "마지막 정상 수집" in html


def test_source_detail_lists_recent_failure_messages(monkeypatch):
    # 2026-12-23 해남: 단계 건수만 보여 몇 시간 지난 '구조 변경'이 무엇이었는지(목록 응답 크기·제목) 볼 수 없었다.
    db_path = Path(f"data/.test_source_detail_failure_messages_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("NEWS_SUMMARY_DATABASE_URL", "")
    store = Store(db_path)
    store.init_db()
    now_utc = datetime.now(timezone.utc)
    with store.connect() as conn:
        for hours_ago, status, message, stage in (
            (9, "failed", "가장 오래된 실패 메시지", "사이트 접속"),
            (8, "failed", "진도군청 보도자료 목록에서 보도자료 후보를 찾지 못했습니다. (목록 응답 812자 · 제목 '시스템 점검 안내')", "사이트 구조 변경"),
            (7, "failed", "ReadTimeout: 목록 응답이 늦습니다", "외부 사이트 응답 지연"),
            (6, "failed", "진도군청 보도자료 목록에서 보도자료 후보를 찾지 못했습니다. (목록 응답 790자 · 제목 '접근 차단')", "사이트 구조 변경"),
        ) + tuple((hours_ago, "ok", "원문 검증 통과 2건, 새로 저장 0건", "") for hours_ago in (5, 4, 3, 2, 1, 0.5)):
            conn.execute(
                """
                INSERT INTO source_collection_runs
                (source_id, source_name, status, message, failure_stage, failure_reason,
                 releases_found, inserted_count, repaired_dates, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "jindo-county",
                    "진도군청 보도자료",
                    status,
                    message,
                    stage,
                    "",
                    0,
                    0,
                    0,
                    (now_utc - timedelta(hours=hours_ago)).isoformat(),
                ),
            )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    html = app.test_client().get("/sources/jindo-county").data.decode("utf-8")

    assert "최근 실패 기록" in html
    assert "목록 응답 790자 · 제목 &#39;접근 차단&#39;" in html
    assert "ReadTimeout: 목록 응답이 늦습니다" in html
    assert "목록 응답 812자 · 제목 &#39;시스템 점검 안내&#39;" in html
    assert html.index("접근 차단") < html.index("ReadTimeout") < html.index("시스템 점검 안내")
    assert "가장 오래된 실패 메시지" not in html


def test_source_detail_shows_route_diagnostics(monkeypatch):
    db_path = Path(f"data/.test_source_detail_routes_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("NEWS_SUMMARY_DATABASE_URL", "")
    store = Store(db_path)
    store.init_db()
    store.set_app_metadata(
        "auto_url_discovery_snapshot",
        json.dumps(
            {
                "updated_at": "2026-07-10T14:30:00+09:00",
                "discoveries": [
                    {
                        "source_id": "route-source",
                        "source_name": "전남광주통합특별시 테스트군청 보도자료",
                        "urls": [
                            "https://example.com/discovered/press",
                            "https://example.com/discovered/news",
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        ),
    )

    from news_summary import web as web_module

    source = Source(
        id="route-source",
        name="전남광주통합특별시 테스트군청 보도자료",
        region="전남 테스트",
        type="html",
        list_url="https://example.com/list",
        feed_url="https://example.com/feed.xml",
        base_url="https://example.com/",
        fallback_urls=[
            "https://example.com/fallback/press",
            "https://example.com/fallback/news",
        ],
    )
    monkeypatch.setattr(web_module, "_source_by_id", lambda config_path, source_id: source if source_id == "route-source" else None)
    monkeypatch.setattr(
        web_module,
        "_source_summary_by_id",
        lambda store, config_path, source_id: {
            "id": "route-source",
            "name": source.name,
            "region": source.region,
            "releases": 0,
            "yesterday_releases": 0,
            "today_releases": 0,
            "last_collected": None,
            "issue": "",
            "status_label": "점검 전",
            "status_level": "warning",
            "status_detail": "기관 설정은 있지만 아직 수집 점검 기록이 없습니다.",
            "business_gap": None,
            "consecutive_failures": 0,
            "last_status": "unknown",
            "last_checked_at": None,
            "last_message": "",
            "failure_stage": "",
            "failure_reason": "",
        },
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    html = app.test_client().get("/sources/route-source").data.decode("utf-8")

    assert "수집 경로 점검" in html
    assert "목록 주소" in html
    assert "기본 사이트" in html
    assert "피드 주소" in html
    assert "대체 경로:" in html
    assert "자동 탐색 후보 2개" in html
    assert "https://example.com/list" in html
    assert "https://example.com/feed.xml" in html
    assert "https://example.com/fallback/press" in html
    assert "https://example.com/discovered/press" in html
    assert "테스트군청 보도자료" in html


def test_source_detail_shows_action_recommendations(monkeypatch):
    db_path = Path(f"data/.test_source_detail_actions_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("NEWS_SUMMARY_DATABASE_URL", "")
    store = Store(db_path)
    store.init_db()
    store.set_app_metadata(
        "auto_url_discovery_snapshot",
        json.dumps(
            {
                "updated_at": "2026-07-10T15:00:00+09:00",
                "discoveries": [
                    {
                        "source_id": "action-source",
                        "source_name": "테스트시청 보도자료",
                        "urls": ["https://example.com/candidate/press"],
                    }
                ],
            },
            ensure_ascii=False,
        ),
    )

    from news_summary import web as web_module

    source = Source(
        id="action-source",
        name="테스트시청 보도자료",
        region="전남 테스트",
        type="html",
        list_url="https://example.com/list",
        fallback_urls=["https://example.com/fallback/press"],
    )
    monkeypatch.setattr(web_module, "_source_by_id", lambda config_path, source_id: source if source_id == "action-source" else None)
    monkeypatch.setattr(
        web_module,
        "_source_summary_by_id",
        lambda store, config_path, source_id: {
            "id": "action-source",
            "name": source.name,
            "region": source.region,
            "releases": 5,
            "yesterday_releases": 2,
            "today_releases": 0,
            "last_collected": None,
            "issue": "수집 실패",
            "status_label": "수집 실패",
            "status_level": "error",
            "status_detail": "4회 연속 실패했습니다.",
            "business_gap": 2,
            "consecutive_failures": 4,
            "last_status": "failed",
            "last_checked_at": "2026-07-10T14:40:00+09:00",
            "last_message": "본문 파싱 실패",
            "failure_stage": "본문 파싱 실패",
            "failure_reason": "선택자 불일치",
        },
    )
    monkeypatch.setattr(
        web_module,
        "_source_detail_metrics",
        lambda store, source_id: {
            "missing_drafts": 3,
            "date_issues": 1,
            "assets": 0,
        },
    )
    monkeypatch.setattr(
        web_module,
        "_source_failure_summary",
        lambda store, source_id, days=7, limit=4: {
            "days": 7,
            "total_failures": 4,
            "transient_failures": 1,
            "structural_failures": 3,
            "last_success_at": "2026-07-09T11:00:00+09:00",
            "stages": [
                {"stage": "본문 파싱 실패", "count": 3, "reason": "선택자 불일치"},
            ],
        },
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    html = app.test_client().get("/sources/action-source").data.decode("utf-8")

    assert "권장 조치" in html
    assert "후보 URL 검토" in html
    assert 'href="#source-routes"' in html
    assert "기관 로그 확인" in html
    assert 'href="/ops-logs?tab=collector&amp;q=source_id%3Daction-source"' in html
    assert "구조 변경 점검" in html
    assert 'href="#source-failure-summary"' in html
    assert "초안 변환 확인" in html
    assert 'href="/press-releases?draft=missing&amp;source=action-source"' in html
    assert "게시일 점검" in html
    assert 'href="/press-releases?draft=date_issue&amp;source=action-source"' in html


def test_recrawl_route_runs_collect_and_gemini_draft_cycle(monkeypatch):
    db_path = Path(f"data/.test_recrawl_route_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    calls = []

    def fake_cycle(store, config_path, collect_limit, draft_limit, require_gemini):
        calls.append(
            {
                "collect_limit": collect_limit,
                "draft_limit": draft_limit,
                "require_gemini": require_gemini,
            }
        )
        return ["수동 재수집 완료"]

    monkeypatch.setattr("news_summary.web.collect_and_draft_cycle", fake_cycle)
    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    dashboard = client.get("/")
    dashboard_html = dashboard.data.decode("utf-8")
    assert "수동 재수집" in dashboard_html
    assert "<summary>메뉴</summary>" in dashboard_html
    assert "대시 모드" not in dashboard_html
    assert "초안 검수" in dashboard_html
    # Gemini 사용량·기사 설정은 상단 메뉴에서 내려 운영 관리 안으로 옮겼다(2026-08-04).
    assert "Gemini 사용량" not in dashboard_html
    assert 'href="/gemini-usage"' not in dashboard_html
    assert "초안 목록" not in dashboard_html
    assert "승인 기사</a>" not in dashboard_html
    assert 'href="/drafts?status=approved"' in dashboard_html
    assert 'class="gemini-usage"' not in dashboard_html
    assert "운영 로그" not in dashboard_html
    assert "news_summary.log" not in dashboard_html
    assert "원문 수집" not in dashboard_html
    assert "초안 생성" not in dashboard_html
    assert "승인 기사 내보내기" not in dashboard_html

    default_response = client.post("/recrawl", data={}, follow_redirects=True)
    response = client.post("/recrawl", data={"limit": "7"}, follow_redirects=True)

    assert default_response.status_code == 200
    assert response.status_code == 200
    assert calls[0]["collect_limit"] == 30
    assert calls[0]["draft_limit"] >= 30
    assert calls[0]["require_gemini"] is True
    assert calls[1] == {"collect_limit": 7, "draft_limit": 250, "require_gemini": True}


def test_ops_logs_page_shows_recent_warnings(monkeypatch, tmp_path):
    db_path = Path(f"data/.test_ops_logs_page_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_LOG_DIR", str(tmp_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    log_path = tmp_path / "news_summary.log"
    log_path.write_text(
        "2026-06-02 INFO [news_summary.test] 정상 로그\n"
        "2026-06-02 WARNING [news_summary.test] 수집 실패 테스트\n",
        encoding="utf-8",
    )
    client = app.test_client()

    html = client.get("/ops-logs").data.decode("utf-8")

    assert "운영 로그" in html
    assert "오류" in html
    assert "Gemini" in html
    assert "자동수집" in html
    assert "전체" in html
    assert "수집 실패 테스트" in html


def test_ops_logs_page_filters_categories(monkeypatch, tmp_path):
    db_path = Path(f"data/.test_ops_logs_filters_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_LOG_DIR", str(tmp_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    log_path = tmp_path / "news_summary.log"
    log_path.write_text(
        "2026-06-02 INFO [news_summary.writer] Gemini 초안 생성 완료\n"
        "2026-06-02 INFO [news_summary.scheduler] auto collector waiting\n"
        "2026-06-02 WARNING [news_summary.web] slow web request path=/drafts\n",
        encoding="utf-8",
    )
    client = app.test_client()

    gemini_html = client.get("/ops-logs?tab=gemini").data.decode("utf-8")
    collector_html = client.get("/ops-logs?tab=collector").data.decode("utf-8")
    invalid_html = client.get("/ops-logs?tab=unknown").data.decode("utf-8")

    assert "Gemini 초안 생성 완료" in gemini_html
    assert "auto collector waiting" not in gemini_html
    assert "auto collector waiting" in collector_html
    assert "Gemini 초안 생성 완료" not in collector_html
    assert "slow web request path=/drafts" in invalid_html


def test_ops_logs_page_filters_by_query_and_preserves_tab(monkeypatch, tmp_path):
    db_path = Path(f"data/.test_ops_logs_query_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_LOG_DIR", str(tmp_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    log_path = tmp_path / "news_summary.log"
    log_path.write_text(
        "2026-06-02 WARNING [news_summary.service] source collection failed source_id=gangjin source_name=강진군청 보도자료 error=ConnectTimeout\n"
        "2026-06-02 INFO [news_summary.service] source collection succeeded source_id=sinan source_name=신안군청 보도자료 releases=3 inserted=2\n",
        encoding="utf-8",
    )
    client = app.test_client()

    html = client.get("/ops-logs?tab=collector&q=source_id=gangjin").data.decode("utf-8")

    assert "강진군청 보도자료" in html
    assert "신안군청 보도자료" not in html
    assert 'value="source_id=gangjin"' in html
    assert 'href="/ops-logs?tab=collector&amp;q=source_id%3Dgangjin"' in html
    assert "현재 필터:" in html
    assert "검색 1줄 / 전체 2줄" in html


def test_operations_page_shows_recent_log_summary(monkeypatch, tmp_path):
    db_path = Path(f"data/.test_operations_log_summary_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_LOG_DIR", str(tmp_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    log_path = tmp_path / "news_summary.log"
    log_path.write_text(
        "2026-07-10 INFO [news_summary.scheduler] auto collector waiting\n"
        "2026-07-10 INFO [news_summary.writer] Gemini 초안 생성 완료\n"
        "2026-07-10 WARNING [news_summary.web] slow web request path=/drafts\n",
        encoding="utf-8",
    )
    html = operations_html(app.test_client())

    assert "최근 운영 로그" in html
    assert "최근 운영 로그 3줄 중 오류/경고 1줄을 확인했습니다." in html
    assert "최근 3줄 기준" in html
    assert 'href="/ops-logs?tab=errors"' in html
    assert 'href="/ops-logs?tab=gemini"' in html
    assert 'href="/ops-logs?tab=collector"' in html
    assert "slow web request path=/drafts" in html
    assert "Gemini 초안 생성 완료" in html
    assert "auto collector waiting" in html


def test_operations_page_toggles_auto_collection(monkeypatch):
    db_path = Path(f"data/.test_operations_auto_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "1")

    from news_summary.web import create_app

    class FakeCollector:
        def __init__(self):
            self.enabled = False
            self.calls = []

        def snapshot(self):
            return AutoCollectorStatus(enabled=self.enabled, progress_message="자동 수집 꺼짐")

        def set_enabled(self, enabled):
            self.enabled = enabled
            self.calls.append(enabled)

    collector = FakeCollector()
    app = create_app()
    app.config["AUTO_COLLECTOR"] = collector
    app.testing = True
    client = app.test_client()

    html = operations_html(client)

    assert "운영 관리" in html
    assert "자동 수집 켜기" in html
    assert "운영 변경 잠금" in html

    locked_response = client.post("/operations/auto-collect", data={"enabled": "true"}, follow_redirects=True)
    assert "운영 변경 기능은 관리자 비밀번호 확인 후 사용할 수 있습니다." in locked_response.data.decode("utf-8")
    assert collector.calls == []

    unlock_response = client.post(
        "/operations/write-access/unlock",
        data={"current_password": "secret1234"},
        follow_redirects=True,
    )
    assert "운영 변경 기능 잠금을 해제했습니다." in unlock_response.data.decode("utf-8")

    enabled_response = client.post("/operations/auto-collect", data={"enabled": "true"}, follow_redirects=True)
    disabled_response = client.post("/operations/auto-collect", data={"enabled": "false"}, follow_redirects=True)

    assert enabled_response.status_code == 200
    assert disabled_response.status_code == 200
    assert collector.calls == [True, False]


def test_operations_page_reuses_short_diagnostics_cache(monkeypatch):
    db_path = Path(f"data/.test_operations_report_cache_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_OPERATIONS_REPORT_CACHE_SECONDS", "60")

    from news_summary import web as web_module

    web_module._clear_operations_report_cache()
    deployment_calls = []

    def fake_deployment_version_report():
        deployment_calls.append("called")
        return {
            "status_label": "최신 배포",
            "status_level": "ok",
            "running_commit": "abc1234",
            "latest_commit": "abc1234",
            "repo": "seunghooda-dev/news-express",
            "branch": "codex/news-express",
            "auto_deploy_label": "커밋 시 자동 배포",
            "auto_deploy_trigger": "commit",
            "auto_deploy_level": "ok",
        }

    monkeypatch.setattr(web_module, "_deployment_version_report", fake_deployment_version_report)
    monkeypatch.setattr(
        web_module,
        "_cloudflare_quick_tunnel_status",
        lambda: {"running": False, "public_url": "", "log_path": "", "updated_at": None, "label": "터널 미감지"},
    )

    app = web_module.create_app()
    app.testing = True
    client = app.test_client()

    first = client.get("/operations")
    second = client.get("/operations")

    assert first.status_code == 200
    assert second.status_code == 200
    assert deployment_calls == ["called"]


def test_operations_page_shows_retention_queue_and_tunnel_status(monkeypatch):
    db_path = Path(f"data/.test_operations_status_cards_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="Gemini 대기 원문",
            url="https://example.com/pending-queue",
            content="Gemini 초안을 기다리는 원문입니다.",
            published_at="2026-06-26 09:00",
        )
    )
    store.record_source_collection_status(
        "sample",
        "테스트 기관",
        "failed",
        "테스트 기관 수집 실패: ReadTimeout",
        failure_stage="외부 사이트 응답 지연",
        failure_reason="응답 지연 또는 타임아웃",
    )
    store.record_source_collection_status(
        "sample",
        "테스트 기관",
        "ok",
        "일시 장애 1차 자동 재검증 통과, 원문 검증 통과 1건, 새로 저장 0건",
        releases_found=1,
    )
    store.record_draft_generation_failure(
        1,
        "generation_error",
        "Gemini 응답이 비어 있습니다.",
        "gemini-3.5-flash",
        (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat(),
    )
    store.set_app_metadata(
        "auto_queue_drain_status_snapshot",
        json.dumps(
            {
                "updated_at": "2026-07-09T09:00:00+09:00",
                "queue_pending_before": 8,
                "queue_pending_after": 5,
                "queue_processed_count": 3,
                "queue_drain_messages": ["Gemini 미변환 큐 자동 소진"],
            },
            ensure_ascii=False,
        ),
    )

    from news_summary import web as web_module

    monkeypatch.setattr(
        web_module,
        "_cloudflare_quick_tunnel_status",
        lambda: {
            "running": True,
            "public_url": "https://sample.trycloudflare.com",
            "log_path": "data/tmp/cloudflare_quick_tunnel.err.log",
            "updated_at": "2026-06-29T10:00:00+09:00",
            "label": "외부 접속 정상",
        },
    )
    monkeypatch.setattr(
        web_module,
        "_deployment_version_report",
        lambda: {
            "status_label": "최신 배포",
            "status_level": "ok",
            "running_commit": "abc1234",
            "latest_commit": "abc1234",
            "repo": "seunghooda-dev/news-express",
            "branch": "codex/news-express",
            "auto_deploy_label": "커밋 시 자동 배포",
            "auto_deploy_trigger": "commit",
            "auto_deploy_level": "ok",
            "change_report": {
                "changed_count": 2,
                "runtime_change_count": 1,
                "sample_files": ["README.md", "src/news_summary/web.py"],
                "runtime_sample_files": ["src/news_summary/web.py"],
                "compare_url": "https://github.com/seunghooda-dev/news-express/compare/abc1234...abc1234",
            },
        },
    )
    app = web_module.create_app()
    app.testing = True
    client = app.test_client()

    html = operations_html(client)

    assert "수집 보관 기준" in html
    assert "공휴일이 있으면" in html
    assert "자동 복구 점검" in html
    assert "최근 24시간 실패 1건" in html
    assert "자동 복구 1건" in html
    assert "외부 사이트 응답 지연 1건" in html
    assert "반복 실패 기관 우선순위" in html
    assert "0곳" in html
    assert "실패 상위 기관" in html
    assert "테스트 기관 1건 · 외부 사이트 응답 지연" in html
    assert "배포 버전" in html
    assert "최신 배포" in html
    assert "자동 배포 커밋 시 자동 배포" in html
    assert "상용 준비 점검" in html
    assert "GitHub 변경 비교" in html
    assert "런타임 파일:" in html
    assert "src/news_summary/web.py" in html
    assert "백업 자동 생성" in html
    assert "최근 7개 유지" in html


def test_production_readiness_report_flags_render_operating_gaps(monkeypatch):
    db_path = Path(f"data/.test_production_readiness_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-test")
    monkeypatch.setenv("NEWS_SUMMARY_PUBLIC_URL", "https://news-express.example.com")
    monkeypatch.setenv("NEWS_SUMMARY_LOG_DIR", "/tmp/news-express/logs")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("NEWS_SUMMARY_DATABASE_URL", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("NEWS_SUMMARY_SECRET_KEY", raising=False)

    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    monkeypatch.setattr(
        web_module,
        "_source_coverage_report",
        lambda config_path: {"status_level": "ok", "message": "필수 기관 설정 정상"},
    )
    monkeypatch.setattr(
        web_module,
        "_render_deploy_config_report",
        lambda: {
            "auto_deploy_trigger": "commit",
            "auto_deploy_label": "커밋 시 자동 배포",
            "auto_deploy_level": "ok",
        },
    )

    report = web_module._production_readiness_report(
        store,
        Path("/tmp/news-express/backups"),
        {"enabled": False, "thread_alive": False},
        Path("config/municipalities.yaml"),
    )

    assert report["status_level"] == "error"
    assert report["error_count"] >= 3
    issue_names = {item["name"] for item in report["issue_items"]}
    assert {"데이터베이스", "Gemini 키", "자동 수집", "접근 보호", "백업 보관", "운영 로그"} <= issue_names


def test_production_readiness_accepts_google_api_key_and_reports_gemini_models(monkeypatch):
    db_path = Path(f"data/.test_production_readiness_google_key_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("GOOGLE_API_KEY", "google-key")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    monkeypatch.setattr(web_module, "_source_coverage_report", lambda config_path: {"status_level": "ok", "message": "필수 기관 설정 정상"})
    monkeypatch.setattr(web_module, "_render_deploy_config_report", lambda: {"auto_deploy_level": "ok", "auto_deploy_label": "커밋 시 자동 배포"})

    report = web_module._production_readiness_report(
        store,
        Path("data/backups"),
        {"enabled": True, "thread_alive": True},
        Path("config/municipalities.yaml"),
    )

    items = {item["name"]: item for item in report["items"]}
    assert items["Gemini 키"]["status_level"] == "ok"
    assert items["Gemini 모델"]["status_level"] == "ok"
    assert items["Gemini 모델"]["status_label"] == "스마트 선택"


def test_production_readiness_flags_auth_disabled_on_render(monkeypatch):
    db_path = Path(f"data/.test_production_readiness_auth_disabled_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-test")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "1")
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    monkeypatch.setattr(web_module, "_source_coverage_report", lambda config_path: {"status_level": "ok", "message": "필수 기관 설정 정상"})
    monkeypatch.setattr(web_module, "_render_deploy_config_report", lambda: {"auto_deploy_level": "ok", "auto_deploy_label": "커밋 시 자동 배포"})

    report = web_module._production_readiness_report(
        store,
        Path("data/backups"),
        {"enabled": True, "thread_alive": True},
        Path("config/municipalities.yaml"),
    )

    items = {item["name"]: item for item in report["items"]}
    assert items["접근 보호"]["status_level"] == "error"
    assert items["접근 보호"]["status_label"] == "강제 비활성"
    assert items["상세 헬스체크"]["status_level"] == "error"
    assert items["상세 헬스체크"]["status_label"] == "공개"
    assert "접근 보호" in {item["name"] for item in report["issue_items"]}
    assert "상세 헬스체크" in {item["name"] for item in report["issue_items"]}


def test_production_readiness_flags_disabled_request_protection_on_render(monkeypatch):
    db_path = Path(f"data/.test_production_readiness_request_protection_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-test")
    monkeypatch.setenv("NEWS_SUMMARY_CSRF_DISABLED", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_RATE_LIMIT_DISABLED", "1")
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD_HASH", "scrypt:32768:8:1$sample$safe")
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    monkeypatch.setattr(web_module, "_source_coverage_report", lambda config_path: {"status_level": "ok", "message": "필수 기관 설정 정상"})
    monkeypatch.setattr(web_module, "_render_deploy_config_report", lambda: {"auto_deploy_level": "ok", "auto_deploy_label": "커밋 시 자동 배포"})

    report = web_module._production_readiness_report(
        store,
        Path("data/backups"),
        {"enabled": True, "thread_alive": True},
        Path("config/municipalities.yaml"),
    )

    items = {item["name"]: item for item in report["items"]}
    assert items["요청 보호"]["status_level"] == "error"
    assert items["요청 보호"]["status_label"] == "꺼짐"
    assert items["로그인 시도 제한"]["status_level"] == "error"
    assert items["로그인 시도 제한"]["status_label"] == "꺼짐"
    assert {"요청 보호", "로그인 시도 제한"} <= {item["name"] for item in report["issue_items"]}


def test_production_readiness_flags_public_health_details_on_render(monkeypatch):
    db_path = Path(f"data/.test_production_readiness_public_health_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-test")
    monkeypatch.setenv("NEWS_SUMMARY_PUBLIC_HEALTH_DETAILS", "1")
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD_HASH", "scrypt:32768:8:1$sample$safe")
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    monkeypatch.setattr(web_module, "_source_coverage_report", lambda config_path: {"status_level": "ok", "message": "필수 기관 설정 정상"})
    monkeypatch.setattr(web_module, "_render_deploy_config_report", lambda: {"auto_deploy_level": "ok", "auto_deploy_label": "커밋 시 자동 배포"})

    report = web_module._production_readiness_report(
        store,
        Path("data/backups"),
        {"enabled": True, "thread_alive": True},
        Path("config/municipalities.yaml"),
    )

    items = {item["name"]: item for item in report["items"]}
    assert items["상세 헬스체크"]["status_level"] == "error"
    assert items["상세 헬스체크"]["status_label"] == "공개"
    assert "상세 헬스체크" in {item["name"] for item in report["issue_items"]}


def test_production_readiness_flags_required_auth_without_password(monkeypatch):
    db_path = Path(f"data/.test_production_readiness_auth_setup_required_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-test")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_REQUIRED", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")
    monkeypatch.delenv("NEWS_SUMMARY_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("NEWS_SUMMARY_ADMIN_PASSWORD_HASH", raising=False)
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    monkeypatch.setattr(web_module, "_source_coverage_report", lambda config_path: {"status_level": "ok", "message": "필수 기관 설정 정상"})
    monkeypatch.setattr(web_module, "_render_deploy_config_report", lambda: {"auto_deploy_level": "ok", "auto_deploy_label": "커밋 시 자동 배포"})

    report = web_module._production_readiness_report(
        store,
        Path("data/backups"),
        {"enabled": True, "thread_alive": True},
        Path("config/municipalities.yaml"),
    )

    items = {item["name"]: item for item in report["items"]}
    assert items["접근 보호"]["status_level"] == "error"
    assert items["접근 보호"]["status_label"] == "설정 필요"
    assert "NEWS_SUMMARY_ADMIN_PASSWORD_HASH" in items["접근 보호"]["message"]


def test_production_readiness_flags_http_public_url_on_render(monkeypatch):
    db_path = Path(f"data/.test_production_readiness_http_url_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-test")
    monkeypatch.setenv("NEWS_SUMMARY_PUBLIC_URL", "http://news-express.example.com")
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    monkeypatch.setattr(web_module, "_source_coverage_report", lambda config_path: {"status_level": "ok", "message": "필수 기관 설정 정상"})
    monkeypatch.setattr(web_module, "_render_deploy_config_report", lambda: {"auto_deploy_level": "ok", "auto_deploy_label": "커밋 시 자동 배포"})

    report = web_module._production_readiness_report(
        store,
        Path("data/backups"),
        {"enabled": True, "thread_alive": True},
        Path("config/municipalities.yaml"),
    )

    items = {item["name"]: item for item in report["items"]}
    assert items["공개 URL"]["status_level"] == "error"
    assert items["공개 URL"]["status_label"] == "HTTP"
    assert "https:// 주소" in items["공개 URL"]["message"]
    assert "공개 URL" in {item["name"] for item in report["issue_items"]}


def test_production_readiness_flags_weak_session_secret_on_render(monkeypatch):
    db_path = Path(f"data/.test_production_readiness_session_secret_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-test")
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD_HASH", "scrypt:32768:8:1$sample$safe")
    monkeypatch.delenv("NEWS_SUMMARY_SECRET_KEY", raising=False)
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    monkeypatch.setattr(web_module, "_source_coverage_report", lambda config_path: {"status_level": "ok", "message": "필수 기관 설정 정상"})
    monkeypatch.setattr(web_module, "_render_deploy_config_report", lambda: {"auto_deploy_level": "ok", "auto_deploy_label": "커밋 시 자동 배포"})

    report = web_module._production_readiness_report(
        store,
        Path("data/backups"),
        {"enabled": True, "thread_alive": True},
        Path("config/municipalities.yaml"),
    )
    items = {item["name"]: item for item in report["items"]}
    assert items["세션 비밀키"]["status_level"] == "error"
    assert items["세션 비밀키"]["status_label"] == "기본값"

    monkeypatch.setenv("NEWS_SUMMARY_SECRET_KEY", "short-secret")
    report = web_module._production_readiness_report(
        store,
        Path("data/backups"),
        {"enabled": True, "thread_alive": True},
        Path("config/municipalities.yaml"),
    )
    items = {item["name"]: item for item in report["items"]}
    assert items["세션 비밀키"]["status_level"] == "error"
    assert items["세션 비밀키"]["status_label"] == "짧음"

    monkeypatch.setenv("NEWS_SUMMARY_SECRET_KEY", "render-secret-key-with-enough-entropy")
    report = web_module._production_readiness_report(
        store,
        Path("data/backups"),
        {"enabled": True, "thread_alive": True},
        Path("config/municipalities.yaml"),
    )
    items = {item["name"]: item for item in report["items"]}
    assert items["세션 비밀키"]["status_level"] == "ok"


def test_production_readiness_warns_for_weak_plain_admin_password(monkeypatch):
    db_path = Path(f"data/.test_production_readiness_weak_admin_password_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-test")
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "news1234")
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    monkeypatch.setattr(web_module, "_source_coverage_report", lambda config_path: {"status_level": "ok", "message": "필수 기관 설정 정상"})
    monkeypatch.setattr(web_module, "_render_deploy_config_report", lambda: {"auto_deploy_level": "ok", "auto_deploy_label": "커밋 시 자동 배포"})

    report = web_module._production_readiness_report(
        store,
        Path("data/backups"),
        {"enabled": True, "thread_alive": True},
        Path("config/municipalities.yaml"),
    )

    items = {item["name"]: item for item in report["items"]}
    assert items["관리자 비밀번호"]["status_level"] == "error"
    assert items["관리자 비밀번호"]["status_label"] == "강도 낮음"
    assert "12자 미만" in items["관리자 비밀번호"]["message"]
    assert "예측 쉬운 단어" in items["관리자 비밀번호"]["message"]

    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "PressRoom-47-Delta")
    report = web_module._production_readiness_report(
        store,
        Path("data/backups"),
        {"enabled": True, "thread_alive": True},
        Path("config/municipalities.yaml"),
    )

    items = {item["name"]: item for item in report["items"]}
    assert items["관리자 비밀번호"]["status_level"] == "warning"
    assert items["관리자 비밀번호"]["status_label"] == "평문 설정"


def test_production_readiness_accepts_admin_password_hash_on_render(monkeypatch):
    db_path = Path(f"data/.test_production_readiness_admin_hash_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-test")
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD_HASH", "scrypt:32768:8:1$sample$safe")
    monkeypatch.delenv("NEWS_SUMMARY_ADMIN_PASSWORD", raising=False)
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    monkeypatch.setattr(web_module, "_source_coverage_report", lambda config_path: {"status_level": "ok", "message": "필수 기관 설정 정상"})
    monkeypatch.setattr(web_module, "_render_deploy_config_report", lambda: {"auto_deploy_level": "ok", "auto_deploy_label": "커밋 시 자동 배포"})

    report = web_module._production_readiness_report(
        store,
        Path("data/backups"),
        {"enabled": True, "thread_alive": True},
        Path("config/municipalities.yaml"),
    )

    items = {item["name"]: item for item in report["items"]}
    assert items["관리자 비밀번호"]["status_level"] == "ok"
    assert items["관리자 비밀번호"]["status_label"] == "해시 설정"


def test_production_readiness_reports_env_backup_policy(monkeypatch):
    db_path = Path(f"data/.test_production_readiness_backup_policy_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-test")
    monkeypatch.setenv("NEWS_SUMMARY_BACKUP_INCLUDE_ENV", "1")
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    monkeypatch.setattr(web_module, "_source_coverage_report", lambda config_path: {"status_level": "ok", "message": "필수 기관 설정 정상"})
    monkeypatch.setattr(web_module, "_render_deploy_config_report", lambda: {"auto_deploy_level": "ok", "auto_deploy_label": "커밋 시 자동 배포"})

    report = web_module._production_readiness_report(
        store,
        Path("data/backups"),
        {"enabled": True, "thread_alive": True},
        Path("config/municipalities.yaml"),
    )

    items = {item["name"]: item for item in report["items"]}
    assert items["백업 보안"]["status_level"] == "warning"
    assert items["백업 보안"]["status_label"] == ".env 포함"

    monkeypatch.setenv("NEWS_SUMMARY_BACKUP_INCLUDE_ENV", "0")
    report = web_module._production_readiness_report(
        store,
        Path("data/backups"),
        {"enabled": True, "thread_alive": True},
        Path("config/municipalities.yaml"),
    )

    items = {item["name"]: item for item in report["items"]}
    assert items["백업 보안"]["status_level"] == "ok"
    assert items["백업 보안"]["status_label"] == ".env 제외"


def test_production_readiness_warns_when_gemini_flash_model_is_missing(monkeypatch):
    db_path = Path(f"data/.test_production_readiness_gemini_model_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    monkeypatch.setattr(web_module, "current_gemini_models", lambda: ["gemini-3.1-flash-lite"])
    monkeypatch.setattr(web_module, "_source_coverage_report", lambda config_path: {"status_level": "ok", "message": "필수 기관 설정 정상"})
    monkeypatch.setattr(web_module, "_render_deploy_config_report", lambda: {"auto_deploy_level": "ok", "auto_deploy_label": "커밋 시 자동 배포"})

    report = web_module._production_readiness_report(
        store,
        Path("data/backups"),
        {"enabled": True, "thread_alive": True},
        Path("config/municipalities.yaml"),
    )

    items = {item["name"]: item for item in report["items"]}
    assert items["Gemini 모델"]["status_level"] == "warning"
    assert items["Gemini 모델"]["status_label"] == "Flash 없음"
    assert "Gemini 모델" in {item["name"] for item in report["issue_items"]}


def test_service_health_summary_includes_production_readiness_warning():
    summary = _service_health_summary(
        {
            "ok": True,
            "database": "ok",
            "production_readiness_status": "warning",
            "production_readiness_message": "상용 운영 전 권장 보완 2건이 있습니다.",
        }
    )

    assert summary["service_status_level"] == "warning"
    assert summary["service_status_message"] == "상용 운영 전 권장 보완 2건이 있습니다."
    assert summary["service_status_issues"][0]["component"] == "production_readiness"


def test_service_health_summary_includes_stale_operations_snapshot_warning():
    summary = _service_health_summary(
        {
            "ok": True,
            "database": "ok",
            "operations_snapshot_status": "warning",
            "operations_snapshot_message": "운영 스냅샷 갱신 지연: Gemini 큐 점검 241분 전",
        }
    )

    assert summary["service_status_level"] == "warning"
    assert summary["service_status_message"] == "운영 스냅샷 갱신 지연: Gemini 큐 점검 241분 전"
    assert summary["service_status_issues"][0]["component"] == "operations_snapshot"


def test_service_health_summary_includes_backup_warning():
    summary = _service_health_summary(
        {
            "ok": True,
            "database": "ok",
            "backup_status": "warning",
            "backup_message": "최근 DB 백업이 31시간 전입니다. 자동 백업 상태를 확인하세요.",
        }
    )

    assert summary["service_status_level"] == "warning"
    assert summary["service_status_message"] == "최근 DB 백업이 31시간 전입니다. 자동 백업 상태를 확인하세요."
    assert summary["service_status_issues"][0]["component"] == "backup"


def _add_undrafted_release(store: Store) -> None:
    """초안이 없는 원문 하나 — Gemini 큐에 대기 건이 있는 상태를 만든다."""
    store.add_press_release(
        PressRelease(
            source_id="alpha",
            source_name="전남광주통합특별시 테스트군청 보도자료",
            region="전남 테스트",
            title="초안 대기 원문",
            url=f"https://example.com/queue-pending-{uuid4().hex}",
            content="큐에 대기 중인 원문입니다.",
            published_at="2026-07-10",
        )
    )


def test_operations_snapshot_freshness_warns_when_metadata_is_stale(monkeypatch):
    db_path = Path(f"data/.test_operations_snapshot_stale_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    # 큐 점검 스냅샷은 대기 건이 있을 때만 갱신된다 — 대기 건이 있는데 멈춘 것이 진짜 지연이다.
    _add_undrafted_release(store)
    now = datetime(2026, 7, 10, 9, 0, tzinfo=timezone.utc)
    stale_at = (now - timedelta(hours=4, minutes=1)).isoformat()
    fresh_at = (now - timedelta(minutes=20)).isoformat()

    for key in (
        AUTO_DAILY_REPORT_KEY,
        AUTO_OPERATIONS_SUMMARY_STATUS_KEY,
        AUTO_COLLECTION_ANOMALY_STATUS_KEY,
        AUTO_SERVER_HEALTH_STATUS_KEY,
    ):
        store.set_app_metadata(key, json.dumps({"updated_at": fresh_at}, ensure_ascii=False))
    store.set_app_metadata(
        AUTO_QUEUE_DRAIN_STATUS_KEY,
        json.dumps({"updated_at": stale_at}, ensure_ascii=False),
    )
    monkeypatch.setenv("NEWS_SUMMARY_OPERATIONS_SNAPSHOT_STALE_MINUTES", "180")

    payload = _operations_snapshot_freshness_payload(store, now=now)

    assert payload["operations_snapshot_status"] == "warning"
    assert payload["operations_snapshot_stale_count"] == 1
    assert payload["operations_snapshot_oldest_age_minutes"] == 241
    assert payload["operations_snapshot_message"] == "운영 스냅샷 갱신 지연: Gemini 큐 점검 241분 전"


def test_operations_snapshot_freshness_ignores_idle_queue_drain_snapshot(monkeypatch):
    """대기열이 비면 큐 점검 스냅샷이 안 갱신되는 것이 정상이다 — 오탐으로 경고하지 않는다.

    2026-11-19 실측: 대기 건이 없는데 "Gemini 큐 점검 692분 전" 경고가 상시 떠 있었다.
    """
    db_path = Path(f"data/.test_operations_snapshot_idle_queue_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    now = datetime(2026, 7, 10, 9, 0, tzinfo=timezone.utc)
    stale_at = (now - timedelta(hours=11, minutes=32)).isoformat()
    fresh_at = (now - timedelta(minutes=20)).isoformat()

    for key in (
        AUTO_DAILY_REPORT_KEY,
        AUTO_OPERATIONS_SUMMARY_STATUS_KEY,
        AUTO_COLLECTION_ANOMALY_STATUS_KEY,
        AUTO_SERVER_HEALTH_STATUS_KEY,
    ):
        store.set_app_metadata(key, json.dumps({"updated_at": fresh_at}, ensure_ascii=False))
    store.set_app_metadata(
        AUTO_QUEUE_DRAIN_STATUS_KEY,
        json.dumps({"updated_at": stale_at}, ensure_ascii=False),
    )
    monkeypatch.setenv("NEWS_SUMMARY_OPERATIONS_SNAPSHOT_STALE_MINUTES", "180")

    payload = _operations_snapshot_freshness_payload(store, now=now)

    assert payload["operations_snapshot_status"] == "ok"
    assert payload["operations_snapshot_stale_count"] == 0
    # 나이는 점검 목록에 계속 보인다 — 경고로만 세지 않을 뿐이다.
    queue_check = next(item for item in payload["operations_snapshot_checks"] if item["component"] == "queue_drain")
    assert queue_check["age_minutes"] == 692

    # 다른 스냅샷이 멈춘 것은 대기열이 비어도 그대로 경고한다.
    store.set_app_metadata(
        AUTO_SERVER_HEALTH_STATUS_KEY,
        json.dumps({"updated_at": stale_at}, ensure_ascii=False),
    )
    payload = _operations_snapshot_freshness_payload(store, now=now)

    assert payload["operations_snapshot_status"] == "warning"
    assert payload["operations_snapshot_stale_count"] == 1
    assert payload["operations_snapshot_message"] == "운영 스냅샷 갱신 지연: 서버 상태 점검 692분 전"


def test_operations_snapshot_freshness_counts_stale_queue_when_pending_check_fails(monkeypatch):
    """대기 건 조회가 실패하면 지연을 숨기지 않고 종전처럼 경고하며, 헬스체크는 예외 없이 응답한다."""
    db_path = Path(f"data/.test_operations_snapshot_pending_fail_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    now = datetime(2026, 7, 10, 9, 0, tzinfo=timezone.utc)
    stale_at = (now - timedelta(hours=11)).isoformat()
    fresh_at = (now - timedelta(minutes=20)).isoformat()
    for key in (
        AUTO_DAILY_REPORT_KEY,
        AUTO_OPERATIONS_SUMMARY_STATUS_KEY,
        AUTO_COLLECTION_ANOMALY_STATUS_KEY,
        AUTO_SERVER_HEALTH_STATUS_KEY,
    ):
        store.set_app_metadata(key, json.dumps({"updated_at": fresh_at}, ensure_ascii=False))
    store.set_app_metadata(AUTO_QUEUE_DRAIN_STATUS_KEY, json.dumps({"updated_at": stale_at}, ensure_ascii=False))
    monkeypatch.setenv("NEWS_SUMMARY_OPERATIONS_SNAPSHOT_STALE_MINUTES", "180")

    def broken():
        raise RuntimeError("DB 연결 끊김")

    monkeypatch.setattr(store, "has_pending_press_release", broken)

    payload = _operations_snapshot_freshness_payload(store, now=now)

    assert payload["operations_snapshot_status"] == "warning"
    assert payload["operations_snapshot_stale_count"] == 1


def test_healthz_details_ignores_failures_of_sources_disabled_in_the_config(monkeypatch):
    """/healthz/details가 설정 경로를 넘겨 비활성 기관(강진)의 마지막 실패를 거른다."""
    db_path = Path(f"data/.test_healthz_disabled_source_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    store.record_source_collection_status(
        "gangjin-county", "강진군청 보도자료", "failed", "연결 실패",
        failure_stage="연결", failure_reason="ConnectTimeout",
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["source_collection_temporary_count"] == 0
    assert payload["source_collection_status"] == "ok"


def test_operations_service_status_skips_failures_of_disabled_sources(monkeypatch, tmp_path):
    """운영 화면의 서비스 상태 요약도 설정 경로를 넘겨 비활성 기관의 마지막 실패를 거른다."""
    db_path = Path(f"data/.test_ops_status_disabled_source_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    store.record_source_collection_status(
        "gangjin-county", "강진군청 보도자료", "failed", "연결 실패",
        failure_stage="연결", failure_reason="ConnectTimeout",
    )
    config_path = tmp_path / "sources.yaml"
    config_path.write_text(
        """
sources:
  - id: gangjin-county
    name: 강진군청 보도자료
    region: 전남 강진
    type: html_board
    enabled: false
""",
        encoding="utf-8",
    )

    from news_summary.web import _operations_service_status_report, create_app

    app = create_app()
    with app.test_request_context():  # 요약이 url_for로 카드 링크를 만든다
        report = _operations_service_status_report(store, config_path, None, {})

    assert "source_collection" not in [issue["component"] for issue in report["issues"]]


def test_operations_page_shows_attention_source_queue(monkeypatch):
    db_path = Path(f"data/.test_operations_attention_sources_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    store.add_press_release(
        PressRelease(
            source_id="alpha",
            source_name="전남광주통합특별시 테스트군청 보도자료",
            region="전남 테스트",
            title="게시일 미정 원문",
            url="https://example.com/alpha-missing",
            content="게시일 점검이 필요한 원문입니다.",
            published_at="미정",
        )
    )
    drafted_id = store.add_press_release(
        PressRelease(
            source_id="beta",
            source_name="테스트시청 보도자료",
            region="전남 테스트",
            title="정상 원문",
            url="https://example.com/beta-normal",
            content="정상 원문입니다.",
            published_at="2026-07-10",
        )
    )
    assert drafted_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=drafted_id,
            title="정상 초안",
            body="정상 초안입니다.",
            review_note="",
            model="gemini-3.5-flash:gemini",
        )
    )
    store.set_app_metadata(
        "auto_url_discovery_snapshot",
        json.dumps(
            {
                "updated_at": "2026-07-10T15:10:00+09:00",
                "discoveries": [
                    {
                        "source_id": "alpha",
                        "source_name": "전남광주통합특별시 테스트군청 보도자료",
                        "urls": [
                            "https://example.com/alpha/candidate-1",
                            "https://example.com/alpha/candidate-2",
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        ),
    )

    from news_summary import web as web_module

    original_load_sources = web_module.load_sources
    monkeypatch.setattr(
        web_module,
        "_source_summaries",
        lambda store, config_path: [
            {
                "id": "alpha",
                "name": "전남광주통합특별시 테스트군청 보도자료",
                "region": "전남 테스트",
                "releases": 1,
                "yesterday_releases": 0,
                "today_releases": 0,
                "last_collected": None,
                "issue": "수집 실패",
                "status_label": "수집 실패",
                "status_level": "error",
                "status_detail": "4회 연속 실패했습니다. 선택자 불일치",
                "business_gap": 2,
                "consecutive_failures": 4,
                "last_status": "failed",
                "last_checked_at": "2026-07-10T15:00:00+09:00",
                "last_message": "본문 파싱 실패",
                "failure_stage": "본문 파싱 실패",
                "failure_reason": "선택자 불일치",
            },
            {
                "id": "beta",
                "name": "테스트시청 보도자료",
                "region": "전남 테스트",
                "releases": 1,
                "yesterday_releases": 0,
                "today_releases": 1,
                "last_collected": None,
                "issue": "",
                "status_label": "정상",
                "status_level": "ok",
                "status_detail": "",
                "business_gap": 0,
                "consecutive_failures": 0,
                "last_status": "ok",
                "last_checked_at": "2026-07-10T15:00:00+09:00",
                "last_message": "",
                "failure_stage": "",
                "failure_reason": "",
            },
        ],
    )
    monkeypatch.setattr(
        web_module,
        "load_sources",
        lambda config_path: [
            Source(
                id="alpha",
                name="전남광주통합특별시 테스트군청 보도자료",
                region="전남 테스트",
                type="html",
                fallback_urls=["https://example.com/alpha/fallback"],
            ),
            *[source for source in original_load_sources(config_path) if source.id != "alpha"],
        ],
    )

    app = web_module.create_app()
    app.testing = True
    html = operations_html(app.test_client())

    assert "즉시 확인 기관" in html
    assert "테스트군청 보도자료" in html
    assert "연속 실패 4회" in html
    assert "미변환 1건" in html
    assert "게시일 1건" in html
    assert "대체 URL 1개" in html
    assert "후보 URL 2개" in html
    assert "4회 연속 실패했습니다. 선택자 불일치" in html
    assert 'href="/sources/alpha"' in html
    assert 'href="/press-releases?draft=missing&amp;source=alpha"' in html
    assert 'href="/press-releases?draft=date_issue&amp;source=alpha"' in html
    assert 'href="/sources/alpha#source-routes"' in html
    assert 'href="/ops-logs?tab=collector&amp;q=source_id%3Dalpha"' in html


def test_operations_page_shows_actionable_overview_links(monkeypatch):
    db_path = Path(f"data/.test_operations_overview_links_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary import web as web_module

    monkeypatch.setattr(
        web_module.Store,
        "pending_press_release_summary",
        lambda self, limit=5: {
            "total": 7,
            "by_date": [{"date": "2026-07-10", "count": 4}],
            "by_source": [{"source_id": "gwangyang", "source_name": "광양시청 보도자료", "count": 4}],
            "latest_published_at": "2026-07-10 15:00",
            "oldest_published_at": "2026-07-09 08:00",
        },
    )
    monkeypatch.setattr(
        web_module.Store,
        "draft_generation_failure_summary",
        lambda self, limit=5: {
            "total": 5,
            "due": 3,
            "next_retry_at": "2026-07-10T06:30:00+00:00",
            "by_kind": [],
            "latest": [],
        },
    )
    monkeypatch.setattr(
        web_module,
        "_draft_conversion_coverage_report",
        lambda store: {
            "status_level": "warning",
            "status_label": "주의",
            "message": "오늘 수집 원문 중 초안 미변환이 남아 있습니다.",
            "date": "2026-07-10",
            "today_releases": 12,
            "today_drafted": 8,
            "drafted_percent": 67,
            "today_pending": 4,
            "retry_ready_pending": 3,
            "retry_scheduled_pending": 1,
            "retry_ready_label": "자동 처리 대기",
            "effective_next_retry_at": "2026-07-10T15:30:00+09:00",
            "next_retry_at": "2026-07-10T15:30:00+09:00",
            "latest_pending_at": "2026-07-10 15:00",
            "oldest_pending_at": "2026-07-09 08:00",
            "pending_sources": [],
            "pending_source_total": 0,
        },
    )
    monkeypatch.setattr(
        web_module,
        "_date_issue_report",
        lambda store: {
            "status_label": "확인 필요",
            "status_level": "warning",
            "issue_count": 2,
            "by_source": [],
            "samples": [],
        },
    )
    monkeypatch.setattr(
        web_module,
        "_operations_health_report",
        lambda store, auto_status, pending_queue, config_path=None: {
            "status_label": "주의",
            "status_level": "warning",
            "failure_count": 4,
            "retry_success_count": 1,
            "unresolved_count": 2,
            "last_auto_finished_at": "2026-07-10T14:00:00+09:00",
            "top_failure_stages": [],
            "top_failure_sources": [],
            "issues": [],
            "priority_sources": [
                {
                    "source_id": "gangjin",
                    "source_name": "강진군청 보도자료",
                    "priority_label": "우선 확인",
                    "consecutive_failures": 4,
                    "failure_stage": "외부 사이트 응답 지연",
                    "failure_reason": "TLS 연결 시간 초과",
                    "checked_at": "2026-07-10T14:05:00+09:00",
                    "level": "error",
                }
            ],
        },
    )
    monkeypatch.setattr(
        web_module,
        "_operations_service_status_report",
        lambda store, config_path, auto_status, reports: {
            "status_level": "warning",
            "status_label": "주의",
            "message": "즉시 확인이 필요한 운영 항목이 있습니다.",
            "issues": [],
        },
    )

    app = web_module.create_app()
    app.testing = True
    html = operations_html(app.test_client())

    assert "운영 핵심 현황" in html
    assert "전체 미변환" in html
    assert "7건" in html
    assert 'href="/press-releases?draft=missing"' in html
    assert "오늘 미변환" in html
    assert 'href="/press-releases?draft=missing&amp;date=2026-07-10"' in html
    assert "재처리 대기" in html
    assert '#ops-gemini-retry-queue' in html
    assert "자동 처리 대기 3건" in html
    assert "게시일 확인" in html
    assert 'href="/press-releases?draft=date_issue"' in html
    assert "반복 실패" in html
    assert '#ops-priority-sources' in html


def test_operations_page_collapses_secondary_reference_cards_by_default(monkeypatch):
    db_path = Path(f"data/.test_operations_secondary_section_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    html = operations_html(app.test_client())

    assert '<details class="ops-secondary-section">' in html
    assert '<details class="ops-secondary-section" open' not in html
    assert "상세 진단 펼치기" in html
    assert "13개" in html
    assert "일일 운영 리포트" in html
    assert "운영 요약" in html
    assert "서버 상태 점검" in html
    assert "수집 이상치" in html
    assert "대체 URL 준비" in html
    assert "URL 후보 탐색" in html
    assert "접속자 현황" in html
    assert "DB 백업" in html


def test_operations_page_shows_repeated_failure_priority_sources(monkeypatch):
    db_path = Path(f"data/.test_operations_priority_sources_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("NEWS_SUMMARY_DATABASE_URL", "")
    store = Store(db_path)
    store.init_db()
    now_utc = datetime.now(timezone.utc)
    with store.connect() as conn:
        for checked_at in (
            now_utc - timedelta(hours=3),
            now_utc - timedelta(hours=2),
            now_utc - timedelta(hours=1),
        ):
            conn.execute(
                """
                INSERT INTO source_collection_runs
                (source_id, source_name, status, message, failure_stage, failure_reason,
                 releases_found, inserted_count, repaired_dates, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "alpha",
                    "알파군청 보도자료",
                    "failed",
                    "본문 파싱 실패",
                    "본문 파싱 실패",
                    "선택자 불일치",
                    0,
                    0,
                    0,
                    checked_at.isoformat(),
                ),
            )
        conn.execute(
            """
            INSERT INTO source_collection_runs
            (source_id, source_name, status, message, failure_stage, failure_reason,
             releases_found, inserted_count, repaired_dates, checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "beta",
                "베타군청 보도자료",
                "failed",
                "TLS 연결 시간 초과",
                "외부 사이트 응답 지연",
                "TLS 연결 시간 초과",
                0,
                0,
                0,
                (now_utc - timedelta(minutes=30)).isoformat(),
            ),
        )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    html = operations_html(app.test_client())

    assert "반복 실패 기관 우선순위" in html
    assert "알파군청 보도자료" in html
    assert "미복구 우선" in html
    assert "3회 연속" in html
    assert "본문 파싱 실패" in html
    assert "선택자 불일치" in html
    assert "베타군청 보도자료" in html
    assert "재검증 대기" in html
    assert html.index("알파군청 보도자료") < html.index("베타군청 보도자료")
    assert 'href="/sources/alpha"' in html
    assert 'href="/ops-logs?tab=collector&amp;q=source_id%3Dalpha"' in html


def test_operations_page_links_date_issue_items_to_filtered_press_releases(monkeypatch):
    db_path = Path(f"data/.test_operations_date_issue_links_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("NEWS_SUMMARY_DATABASE_URL", "")

    from news_summary import web as web_module

    monkeypatch.setattr(
        web_module,
        "_date_issue_report",
        lambda store: {
            "status_label": "확인 필요",
            "status_level": "warning",
            "issue_count": 2,
            "by_source": [{"source_id": "sample", "source_name": "테스트 기관", "count": 2}],
            "samples": [
                {
                    "id": 17,
                    "source_id": "sample",
                    "source_name": "테스트 기관",
                    "title": "작성일 표기 원문",
                    "published_at": "작성일 2026.07.08 09:00",
                    "warning": "게시일 앞 문구 확인",
                }
            ],
        },
    )
    app = web_module.create_app()
    app.testing = True

    html = operations_html(app.test_client())

    assert 'href="/press-releases?draft=date_issue"' in html
    assert 'href="/press-releases?draft=date_issue&amp;source=sample"' in html
    assert 'href="/press-releases/17"' in html
    assert "게시일 앞 문구 확인" in html


def test_operations_page_warns_when_gemini_retry_failures_are_due(monkeypatch):
    db_path = Path(f"data/.test_operations_gemini_retry_due_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("NEWS_SUMMARY_DATABASE_URL", "")
    monkeypatch.setenv("NEWS_SUMMARY_GEMINI_RETRY_DUE_WARNING_COUNT", "2")
    store = Store(db_path)
    store.init_db()

    due_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    for index in range(2):
        release_id = store.add_press_release(
            PressRelease(
                source_id="sample",
                source_name="테스트 기관",
                region="전남",
                title=f"재시도 대기 원문 {index + 1}",
                url=f"https://example.com/retry-due-{index}",
                content="Gemini 재시도가 필요한 원문입니다.",
                published_at="2026-06-26 09:00",
            )
        )
        assert release_id is not None
        store.record_draft_generation_failure(
            release_id,
            "quota_or_cooldown",
            "Gemini 요청 한도 감지",
            "gemini-3.5-flash",
            due_at,
        )

    from news_summary import web as web_module

    monkeypatch.setattr(
        web_module,
        "_cloudflare_quick_tunnel_status",
        lambda: {"running": False, "public_url": "", "log_path": "", "updated_at": None, "label": "터널 미감지"},
    )
    monkeypatch.setattr(
        web_module,
        "_deployment_version_report",
        lambda: {
            "status_label": "최신 배포",
            "status_level": "ok",
            "running_commit": "abc1234",
            "latest_commit": "abc1234",
            "repo": "seunghooda-dev/news-express",
            "branch": "codex/news-express",
            "auto_deploy_label": "커밋 시 자동 배포",
            "auto_deploy_trigger": "commit",
            "auto_deploy_level": "ok",
        },
    )

    app = web_module.create_app()
    app.testing = True
    client = app.test_client()

    html = operations_html(client)

    assert "자동 복구 점검" in html
    assert "주의" in html
    assert "Gemini 자동 재처리 대기 원문 2건" in html
    assert "자동 처리 대기 2건" in html
    assert "재시도 대기 원문 1" in html
    assert "재시도 대기 원문 2" in html
    assert "/press-releases/1" in html


def test_operations_page_formats_collection_anomaly_counts_without_duplication(monkeypatch):
    db_path = Path(f"data/.test_operations_anomaly_counts_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary import web as web_module

    monkeypatch.setattr(
        web_module,
        "_collection_anomaly_report",
        lambda store: {
            "updated_at": "2026-07-09T10:00:00+09:00",
            "status_level": "warning",
            "status_label": "확인 필요",
            "issue_count": 2,
            "issues": [
                {
                    "source_id": "zero-source",
                    "source_name": "강진군청 보도자료",
                    "type": "today_zero",
                    "label": "오늘 0건",
                    "today_count": 0,
                    "average": 12.0,
                },
                {
                    "source_id": "drop-source",
                    "source_name": "무안군청 보도자료",
                    "type": "drop",
                    "label": "평소 대비 급감",
                    "today_count": 1,
                    "average": 5.5,
                },
            ],
        },
    )
    app = web_module.create_app()
    app.testing = True
    html = operations_html(app.test_client())

    assert 'href="/sources/zero-source"' in html
    assert "강진군청 보도자료</a>" in html
    assert "오늘 0건 / 평균 12.0건" in html
    assert "오늘 0건 0건/평균" not in html
    assert 'href="/sources/drop-source"' in html
    assert "무안군청 보도자료</a>" in html
    assert "평소 대비 급감 · 오늘 1건 / 평균 5.5건" in html


def test_operations_page_shows_gemini_cooldown_reason(monkeypatch):
    db_path = Path(f"data/.test_operations_gemini_cooldown_reason_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    store.set_app_metadata(
        "gemini_cooldown_until",
        (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat(),
    )
    store.set_app_metadata("gemini_cooldown_reason", "자동 초안 생성 재개 대기")

    from news_summary import web as web_module

    monkeypatch.setattr(
        web_module,
        "_cloudflare_quick_tunnel_status",
        lambda: {"running": False, "public_url": "", "log_path": "", "updated_at": None, "label": "터널 미감지"},
    )
    monkeypatch.setattr(
        web_module,
        "_deployment_version_report",
        lambda: {
            "status_label": "최신 배포",
            "status_level": "ok",
            "running_commit": "abc1234",
            "latest_commit": "abc1234",
            "repo": "seunghooda-dev/news-express",
            "branch": "codex/news-express",
            "auto_deploy_label": "커밋 시 자동 배포",
            "auto_deploy_trigger": "commit",
            "auto_deploy_level": "ok",
        },
    )

    app = web_module.create_app()
    app.testing = True
    html = operations_html(app.test_client())

    assert "Gemini 처리 재개 대기:" in html
    assert "메모: 자동 초안 생성 재개 대기" in html


def test_operations_page_prefetches_metadata_once(monkeypatch):
    from contextlib import contextmanager

    db_path = Path(f"data/.test_operations_metadata_cache_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary import web as web_module

    calls = []
    original_scope = Store.app_metadata_cache_scope

    @contextmanager
    def spy_metadata_cache_scope(self):
        calls.append(self.display_location)
        with original_scope(self):
            yield

    monkeypatch.setattr(Store, "app_metadata_cache_scope", spy_metadata_cache_scope)
    monkeypatch.setattr(
        web_module,
        "_cloudflare_quick_tunnel_status",
        lambda: {"running": False, "public_url": "", "log_path": "", "updated_at": None, "label": "터널 미감지"},
    )
    monkeypatch.setattr(
        web_module,
        "_deployment_version_report",
        lambda: {
            "status_label": "최신 배포",
            "status_level": "ok",
            "running_commit": "abc1234",
            "latest_commit": "abc1234",
            "repo": "seunghooda-dev/news-express",
            "branch": "codex/news-express",
            "auto_deploy_label": "커밋 시 자동 배포",
            "auto_deploy_trigger": "commit",
            "auto_deploy_level": "ok",
        },
    )

    app = web_module.create_app()
    app.testing = True
    response = app.test_client().get("/operations")

    assert response.status_code == 200
    assert calls == [str(db_path)]


def test_source_summary_treats_weekend_gap_as_holiday_wait(monkeypatch):
    db_path = Path(f"data/.test_source_holiday_wait_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module
    from news_summary.models import Source

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 7, 6, 12, 0, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    monkeypatch.setattr(
        web_module,
        "load_sources",
        lambda config_path: [Source(id="sample", name="테스트 기관", region="전남", type="html_board")],
    )
    with store.connect() as conn:
        conn.execute(
            """
            INSERT INTO source_collection_runs
            (source_id, source_name, status, message, failure_stage, failure_reason,
             releases_found, inserted_count, repaired_dates, checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "sample",
                "테스트 기관",
                "ok",
                "원문 검증 통과 0건, 새로 저장 0건",
                "",
                "",
                0,
                0,
                0,
                "2026-07-03T05:00:00+00:00",
            ),
        )

    summary = web_module._source_summaries(store, Path("unused.yaml"))[0]

    assert summary["issue"] == ""
    assert summary["status_label"] == "휴일 이후 대기"
    assert summary["status_level"] == "ok"


def test_source_summary_marks_stale_business_day_gap_as_delayed(monkeypatch):
    db_path = Path(f"data/.test_source_business_delay_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module
    from news_summary.models import Source

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 7, 7, 12, 0, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    monkeypatch.setattr(
        web_module,
        "load_sources",
        lambda config_path: [Source(id="sample", name="테스트 기관", region="전남", type="html_board")],
    )
    with store.connect() as conn:
        conn.execute(
            """
            INSERT INTO source_collection_runs
            (source_id, source_name, status, message, failure_stage, failure_reason,
             releases_found, inserted_count, repaired_dates, checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "sample",
                "테스트 기관",
                "ok",
                "원문 검증 통과 0건, 새로 저장 0건",
                "",
                "",
                0,
                0,
                0,
                "2026-07-03T05:00:00+00:00",
            ),
        )

    summary = web_module._source_summaries(store, Path("unused.yaml"))[0]

    assert summary["issue"] == "점검 지연"
    assert summary["status_label"] == "점검 지연"
    assert summary["status_level"] == "warning"


def test_source_summary_marks_transient_failure_after_today_success_as_temporary_delay(monkeypatch):
    db_path = Path(f"data/.test_source_temporary_delay_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module
    from news_summary.models import Source

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 7, 6, 15, 0, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    monkeypatch.setattr(
        web_module,
        "load_sources",
        lambda config_path: [Source(id="gangjin", name="강진군청 보도자료", region="전남 강진", type="html_board")],
    )
    store.add_press_release(
        PressRelease(
            source_id="gangjin",
            source_name="강진군청 보도자료",
            region="전남 강진",
            title="강진군, 지역 사업 추진",
            url="https://example.com/gangjin/1",
            content="강진군은 지역 사업을 추진한다고 밝혔다. 주민 편의를 높이기 위해 현장 점검을 이어갈 계획이라고 설명했다.",
            published_at="2026-07-06",
            collected_at="2026-07-06T05:05:00+00:00",
        )
    )
    with store.connect() as conn:
        for status, checked_at in (
            ("ok", "2026-07-06T05:05:00+00:00"),
            ("failed", "2026-07-06T05:11:00+00:00"),
        ):
            conn.execute(
                """
                INSERT INTO source_collection_runs
                (source_id, source_name, status, message, failure_stage, failure_reason,
                 releases_found, inserted_count, repaired_dates, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "gangjin",
                    "강진군청 보도자료",
                    status,
                    "TLS 연결 시간 초과" if status == "failed" else "원문 검증 통과 1건, 새로 저장 1건",
                    "외부 사이트 응답 지연" if status == "failed" else "",
                    "TLS 연결 시간 초과" if status == "failed" else "",
                    0 if status == "failed" else 1,
                    0 if status == "failed" else 1,
                    0,
                    checked_at,
                ),
            )

    summary = web_module._source_summaries(store, Path("unused.yaml"))[0]

    assert summary["issue"] == ""
    assert summary["status_label"] == "정상"
    assert summary["status_level"] == "ok"
    assert "오늘 원문 1건" in summary["status_detail"]
    assert "정상으로 봅니다" in summary["status_detail"]


def test_source_summary_keeps_current_day_releases_normal_after_repeated_transient_failures(monkeypatch):
    db_path = Path(f"data/.test_source_today_release_repeated_failure_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module
    from news_summary.models import Source

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 7, 6, 15, 0, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    monkeypatch.setattr(
        web_module,
        "load_sources",
        lambda config_path: [Source(id="gangjin", name="강진군청 보도자료", region="전남 강진", type="html_board")],
    )
    store.add_press_release(
        PressRelease(
            source_id="gangjin",
            source_name="강진군청 보도자료",
            region="전남 강진",
            title="강진군, 여름철 안전 점검",
            url="https://example.com/gangjin/2",
            content="강진군은 여름철 안전 점검을 추진한다고 밝혔다. 관계 기관과 함께 시설 점검을 이어갈 계획이다.",
            published_at="2026-07-06",
            collected_at="2026-07-06T05:05:00+00:00",
        )
    )
    with store.connect() as conn:
        for checked_at in (
            "2026-07-06T05:10:00+00:00",
            "2026-07-06T05:20:00+00:00",
            "2026-07-06T05:30:00+00:00",
        ):
            conn.execute(
                """
                INSERT INTO source_collection_runs
                (source_id, source_name, status, message, failure_stage, failure_reason,
                 releases_found, inserted_count, repaired_dates, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "gangjin",
                    "강진군청 보도자료",
                    "failed",
                    "TLS 연결 시간 초과",
                    "외부 사이트 응답 지연",
                    "TLS 연결 시간 초과",
                    0,
                    0,
                    0,
                    checked_at,
                ),
            )

    summary = web_module._source_summaries(store, Path("unused.yaml"))[0]

    assert summary["issue"] == ""
    assert summary["status_label"] == "정상"
    assert summary["status_level"] == "ok"
    assert summary["consecutive_failures"] == 3
    assert "오늘 원문 1건" in summary["status_detail"]
    assert "자동 복구 대상" in summary["status_detail"]


def test_source_summary_marks_repeated_network_failures_as_connection_waiting(monkeypatch):
    db_path = Path(f"data/.test_source_repeated_network_failure_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module
    from news_summary.models import Source

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 7, 6, 15, 0, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    monkeypatch.setattr(
        web_module,
        "load_sources",
        lambda config_path: [Source(id="gangjin", name="강진군청 보도자료", region="전남 강진", type="html_board")],
    )
    with store.connect() as conn:
        for checked_at in (
            "2026-07-06T05:00:00+00:00",
            "2026-07-06T05:10:00+00:00",
            "2026-07-06T05:20:00+00:00",
        ):
            conn.execute(
                """
                INSERT INTO source_collection_runs
                (source_id, source_name, status, message, failure_stage, failure_reason,
                 releases_found, inserted_count, repaired_dates, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "gangjin",
                    "강진군청 보도자료",
                    "failed",
                    "TLS 연결 시간 초과",
                    "외부 사이트 응답 지연",
                    "TLS 연결 시간 초과",
                    0,
                    0,
                    0,
                    checked_at,
                ),
            )

    summary = web_module._source_summaries(store, Path("unused.yaml"))[0]

    assert summary["issue"] == "연결 대기"
    assert summary["status_label"] == "연결 대기"
    assert summary["status_level"] == "warning"
    assert summary["consecutive_failures"] == 3
    assert "외부 사이트 연결 장애" in summary["status_detail"]


def test_source_summary_marks_three_consecutive_structural_failures_as_failed(monkeypatch):
    db_path = Path(f"data/.test_source_three_structural_failures_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module
    from news_summary.models import Source

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 7, 6, 15, 0, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    monkeypatch.setattr(
        web_module,
        "load_sources",
        lambda config_path: [Source(id="suncheon", name="순천시청 보도자료", region="전남 순천", type="html_board")],
    )
    with store.connect() as conn:
        for checked_at in (
            "2026-07-06T05:00:00+00:00",
            "2026-07-06T05:10:00+00:00",
            "2026-07-06T05:20:00+00:00",
        ):
            conn.execute(
                """
                INSERT INTO source_collection_runs
                (source_id, source_name, status, message, failure_stage, failure_reason,
                 releases_found, inserted_count, repaired_dates, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "suncheon",
                    "순천시청 보도자료",
                    "failed",
                    "목록 후보를 찾지 못했습니다",
                    "사이트 구조 변경",
                    "목록/본문 선택자 확인 필요",
                    0,
                    0,
                    0,
                    checked_at,
                ),
            )

    summary = web_module._source_summaries(store, Path("unused.yaml"))[0]

    assert summary["issue"] == "사이트 구조 변경"
    assert summary["status_label"] == "수집 실패"
    assert summary["status_level"] == "error"
    assert summary["consecutive_failures"] == 3


def test_visitor_access_skips_thumbnail_preview_requests(monkeypatch):
    db_path = Path(f"data/.test_visitor_skip_preview_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import _should_record_visitor_access, create_app

    app = create_app()
    # 썸네일 프리뷰는 페이지 로드마다 자동으로 불리는 부수 요청 — 접속 이력에서 제외한다.
    with app.test_request_context("/assets/1/preview"):
        assert _should_record_visitor_access("preview_press_release_asset", "GET") is False
    # 다운로드는 의도적 행동이라 기록 유지, 일반 페이지도 기록.
    with app.test_request_context("/assets/1/download"):
        assert _should_record_visitor_access("download_press_release_asset", "GET") is True
    with app.test_request_context("/"):
        assert _should_record_visitor_access("dashboard", "GET") is True


def test_purge_proxy_visitor_logs_removes_only_proxy_rows(monkeypatch):
    db_path = Path(f"data/.test_visitor_proxy_cleanup_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "1")

    store = Store(db_path)
    store.init_db()
    # 앞단 Cloudflare 엣지 IP가 방문자 대신 기록된 행들
    for masked_ip in ("172.69.xxx.xxx", "141.101.xxx.xxx", "104.22.xxx.xxx"):
        store.record_visitor_access(masked_ip, "GET", "/", "dashboard", 200, "Chrome")
    # 실제 방문자 IP로 정상 기록된 행
    store.record_visitor_access("203.0.xxx.xxx", "GET", "/", "dashboard", 200, "Chrome")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    def masked_ips() -> set[str]:
        return {row["masked_ip"] for row in store.visitor_access_logs_since("1970-01-01T00:00:00+00:00")}

    # 운영 변경 잠금 상태에서는 지워지지 않는다.
    locked = client.post("/operations/visitor-logs/proxy-cleanup", follow_redirects=True)
    assert "운영 변경 기능은 관리자 비밀번호 확인 후 사용할 수 있습니다." in locked.data.decode("utf-8")
    assert "172.69.xxx.xxx" in masked_ips()

    client.post(
        "/operations/write-access/unlock",
        data={"current_password": "secret1234"},
        follow_redirects=True,
    )
    response = client.post("/operations/visitor-logs/proxy-cleanup", follow_redirects=True)

    assert "접속 이력 3건을 정리했습니다" in response.data.decode("utf-8")
    remaining = masked_ips()
    # 프록시 IP 기록만 사라지고 실제 방문자 기록은 남는다.
    assert not [ip for ip in remaining if ip.startswith(("172.69.", "141.101.", "104.22."))]
    assert "203.0.xxx.xxx" in remaining


def test_operations_page_records_masked_visitor_access(monkeypatch):
    db_path = Path(f"data/.test_visitor_access_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    client.get(
        "/drafts",
        headers={
            "X-Forwarded-For": "123.45.67.89",
            "User-Agent": "Mozilla/5.0 Chrome/120.0",
        },
    )
    html = operations_html(client)

    assert "접속자 현황" in html
    assert "최근 7일" in html
    assert "123.45.xxx.xxx" in html
    assert "123.45.67.89" not in html
    assert "GET /drafts" in html
    assert "Chrome" in html


def test_visitor_access_prune_is_throttled(monkeypatch):
    db_path = Path(f"data/.test_visitor_prune_throttle_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary import web as web_module

    monkeypatch.setattr(web_module, "_visitor_access_last_pruned_at", -web_module.VISITOR_ACCESS_PRUNE_INTERVAL_SECONDS)
    prune_calls = []

    def fake_prune(self, cutoff_iso):
        prune_calls.append(cutoff_iso)
        return 0

    monkeypatch.setattr(Store, "prune_visitor_access_logs", fake_prune)

    app = web_module.create_app()
    app.testing = True
    client = app.test_client()

    first = client.get("/drafts")
    second = client.get("/press-releases")

    assert first.status_code == 200
    assert second.status_code == 200
    assert len(prune_calls) == 1


def test_operations_page_filters_visitor_access_by_recent_date(monkeypatch):
    db_path = Path(f"data/.test_visitor_access_date_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()

    yesterday = datetime.now(LOCAL_TZ).date() - timedelta(days=1)
    yesterday_visited_at = datetime.combine(yesterday, datetime.min.time(), tzinfo=LOCAL_TZ).astimezone(timezone.utc)
    old_visited_at = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat()
    store.record_visitor_access(
        "10.20.xxx.xxx",
        "GET",
        "/yesterday",
        "drafts",
        200,
        "Mobile Chrome",
        visited_at=yesterday_visited_at.isoformat(),
    )
    store.record_visitor_access(
        "88.99.xxx.xxx",
        "GET",
        "/too-old",
        "drafts",
        200,
        "Chrome",
        visited_at=old_visited_at,
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    html = client.get(f"/operations?tab=access&access_date={yesterday.isoformat()}").data.decode("utf-8")

    assert "접속자 현황" in html
    assert "10.20.xxx.xxx" in html
    assert "GET /yesterday" in html
    assert "88.99.xxx.xxx" not in html
    assert "/too-old" not in html


def test_operations_page_summarizes_top_visitor_paths_and_errors(monkeypatch):
    db_path = Path(f"data/.test_visitor_access_summary_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()

    now_utc = datetime.now(timezone.utc).isoformat()
    store.record_visitor_access("10.10.xxx.xxx", "GET", "/drafts", "drafts", 200, "Chrome", visited_at=now_utc)
    store.record_visitor_access("11.11.xxx.xxx", "GET", "/drafts", "drafts", 200, "Chrome", visited_at=now_utc)
    store.record_visitor_access("12.12.xxx.xxx", "GET", "/operations", "operations", 500, "Chrome", visited_at=now_utc)

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    html = operations_html(app.test_client())

    assert "오류 응답 1건" in html
    assert "자주 열린 경로:" in html
    assert "GET /drafts 2건" in html
    assert "GET /operations" in html


def test_cloudflare_tunnel_status_detects_active_connection(tmp_path, monkeypatch):
    log_path = tmp_path / "cloudflare.log"
    log_path.write_text(
        "\n".join(
            [
                "ERR Serve tunnel error",
                "INF | https://active-sample.trycloudflare.com |",
                "INF Registered tunnel connection",
            ]
        ),
        encoding="utf-8",
    )

    from news_summary import web as web_module

    monkeypatch.setattr(web_module, "_cloudflared_running", lambda: True)

    status = web_module._cloudflare_quick_tunnel_status(log_path)

    assert status["public_url"] == "https://active-sample.trycloudflare.com"
    assert status["label"] == "외부 접속 정상"


def test_cloudflare_tunnel_status_detects_reconnecting_log(tmp_path, monkeypatch):
    log_path = tmp_path / "cloudflare.log"
    log_path.write_text(
        "\n".join(
            [
                "INF | https://stale-sample.trycloudflare.com |",
                "INF Registered tunnel connection",
                "ERR failed to serve tunnel connection",
                "ERR Serve tunnel error",
            ]
        ),
        encoding="utf-8",
    )

    from news_summary import web as web_module

    monkeypatch.setattr(web_module, "_cloudflared_running", lambda: True)

    status = web_module._cloudflare_quick_tunnel_status(log_path)

    assert status["public_url"] == "https://stale-sample.trycloudflare.com"
    assert status["label"] == "터널 재연결 중"


def test_deployment_report_treats_docs_only_changes_as_current(monkeypatch):
    from news_summary import web as web_module

    monkeypatch.setenv("NEWS_SUMMARY_GITHUB_REPO", "owner/repo")
    monkeypatch.setenv("NEWS_SUMMARY_GITHUB_BRANCH", "codex/news-express")
    monkeypatch.setenv("NEWS_SUMMARY_GIT_COMMIT", "aaa111")
    monkeypatch.setattr(web_module, "_latest_github_commit", lambda repo, branch: "bbb222")
    monkeypatch.setattr(web_module, "_github_compare_files", lambda repo, base, head: ["README.md", ".github/workflows/render-deploy.yml"])

    report = web_module._deployment_version_report()

    assert report["status_label"] == "문서 변경만 미배포"
    assert report["status_level"] == "ok"
    assert report["change_report"]["changed_count"] == 2
    assert report["change_report"]["runtime_change_count"] == 0


def test_deployment_report_marks_runtime_changes_as_deploy_needed(monkeypatch):
    from news_summary import web as web_module

    monkeypatch.setenv("NEWS_SUMMARY_GITHUB_REPO", "owner/repo")
    monkeypatch.setenv("NEWS_SUMMARY_GITHUB_BRANCH", "codex/news-express")
    monkeypatch.setenv("NEWS_SUMMARY_GIT_COMMIT", "aaa111")
    monkeypatch.setattr(web_module, "_latest_github_commit", lambda repo, branch: "bbb222")
    monkeypatch.setattr(web_module, "_github_compare_files", lambda repo, base, head: ["README.md", "src/news_summary/web.py"])

    report = web_module._deployment_version_report()

    assert report["status_label"] == "배포 필요"
    assert report["status_level"] == "warning"
    assert report["change_report"]["runtime_change_count"] == 1
    assert report["change_report"]["runtime_sample_files"] == ["src/news_summary/web.py"]
    assert report["change_report"]["compare_url"] == "https://github.com/owner/repo/compare/aaa111...bbb222"


def test_cloudflare_tunnel_status_skips_process_check_on_render(monkeypatch):
    from news_summary import web as web_module

    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-test")
    monkeypatch.setenv("NEWS_SUMMARY_PUBLIC_URL", "https://news-express.example.com")
    monkeypatch.setattr(
        web_module,
        "_cloudflared_running",
        lambda: (_ for _ in ()).throw(AssertionError("cloudflared process check should be skipped on Render")),
    )

    status = web_module._cloudflare_quick_tunnel_status()

    assert status["label"] == "Render 공개 URL 사용"
    assert status["public_url"] == "https://news-express.example.com"
    assert status["running"] is False


def test_latest_github_commit_uses_short_process_cache(monkeypatch):
    from news_summary import web as web_module

    web_module._latest_github_commit_cache.clear()
    calls = []

    class FakeGithubResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"sha": "abcdef1234567890"}

    def fake_get(url, timeout, headers):
        calls.append((url, timeout, headers))
        return FakeGithubResponse()

    monkeypatch.setattr(web_module.httpx, "get", fake_get)

    assert web_module._latest_github_commit("owner/repo", "main") == "abcdef1234567890"
    assert web_module._latest_github_commit("owner/repo", "main") == "abcdef1234567890"
    assert len(calls) == 1


def test_healthz_reports_database_status(monkeypatch):
    db_path = Path(f"data/.test_healthz_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    response = client.get("/healthz")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["database"] == "ok"
    assert payload["ok"] is True
    assert payload["generated_at"]
    assert payload["generated_at_label"]
    assert payload["timezone"] == "Asia/Seoul"
    assert payload["auto_collector"] in {"enabled", "running", "disabled", "stopped", "unavailable"}
    assert payload["details_url"] == "/healthz/details"
    assert payload["service_status_level"] in {"ok", "warning", "error"}
    assert payload["service_status_label"]
    assert isinstance(payload["service_status_issues"], list)
    assert "gemini_queue_status" not in payload
    assert "source_collection_status" not in payload
    assert "collection_check_coverage_status" not in payload
    assert "draft_conversion_coverage_status" not in payload
    if payload["auto_collector"] != "unavailable":
        assert "auto_collector_thread_alive" in payload


def test_healthz_details_requires_login_when_auth_is_enabled(monkeypatch):
    db_path = Path(f"data/.test_healthz_details_auth_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    health = client.get("/healthz")
    details = client.get("/healthz/details", follow_redirects=False)

    assert health.status_code == 200
    assert details.status_code == 302
    assert "/login" in details.headers["Location"]


def test_healthz_details_can_be_explicitly_public_for_external_monitoring(monkeypatch):
    db_path = Path(f"data/.test_healthz_details_public_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")
    monkeypatch.setenv("NEWS_SUMMARY_PUBLIC_HEALTH_DETAILS", "1")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["database"] == "ok"
    assert payload["ok"] is True
    assert "gemini_queue_status" in payload
    assert payload["database_schema_status"] == "ok"
    assert payload["database_schema_missing_tables"] == []
    assert payload["database_schema_missing_indexes"] == []


def test_healthz_details_shows_which_process_holds_the_collector_lease(monkeypatch):
    """두 번째 수집 프로세스의 정체(워커·인스턴스·다른 서비스)를 운영 화면 밖에서 가릴 수 있어야 한다."""
    db_path = Path(f"data/.test_healthz_collector_lease_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.scheduler import COLLECTOR_LEASE_KEY, COLLECTOR_LEASE_TTL_SECONDS, AutoCollector
    from news_summary.storage import Store
    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    store = Store(db_path)
    collector = AutoCollector(store, Path("unused.yaml"), enabled=False)
    app.config["AUTO_COLLECTOR"] = collector
    assert store.try_acquire_lease(COLLECTOR_LEASE_KEY, "other-host:7:abcd", COLLECTOR_LEASE_TTL_SECONDS)

    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["auto_collector_process"] == collector.process_id
    assert payload["auto_collector_lease_holder"] == "other-host:7:abcd"


def test_healthz_details_warns_when_database_index_is_missing(monkeypatch):
    db_path = Path(f"data/.test_healthz_missing_index_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.storage import Store
    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    with Store(db_path).connect() as conn:
        conn.execute("DROP INDEX IF EXISTS idx_operation_events_created")

    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["database"] == "ok"
    assert payload["database_schema_status"] == "warning"
    assert "idx_operation_events_created" in payload["database_schema_missing_indexes"]
    assert any(issue["component"] == "database_schema" for issue in payload["service_status_issues"])


def test_healthz_details_reports_deployment_version_warning(monkeypatch):
    db_path = Path(f"data/.test_healthz_deployment_version_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_GIT_COMMIT", "aaa111")
    monkeypatch.setenv("NEWS_SUMMARY_GITHUB_REPO", "owner/repo")
    monkeypatch.setenv("NEWS_SUMMARY_GITHUB_BRANCH", "codex/news-express")

    from news_summary import web as web_module

    monkeypatch.setattr(web_module, "_latest_github_commit", lambda repo, branch: "bbb222")
    monkeypatch.setattr(web_module, "_github_compare_files", lambda repo, base, head: ["src/news_summary/web.py"])
    app = web_module.create_app()
    app.testing = True
    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["deployment_version_status"] == "warning"
    assert payload["deployment_version_label"] == "배포 필요"
    assert payload["deployment_running_commit"] == "aaa111"
    assert payload["deployment_latest_commit"] == "bbb222"
    assert payload["deployment_runtime_change_count"] == 1
    assert payload["deployment_version_message"] == "운영 버전이 GitHub 최신 커밋보다 뒤처져 있습니다: 운영 aaa111 · GitHub bbb222"
    assert any(
        issue["component"] == "deployment_version"
        and issue["message"] == payload["deployment_version_message"]
        for issue in payload["service_status_issues"]
    )


def _relay_heartbeat_store(monkeypatch, relayed_labels, heartbeat=None):
    """중계 점검 테스트용 — 중계 대상 기관을 주입하고, 필요하면 heartbeat 기록을 심은 Store를 돌려준다."""
    from news_summary import web as web_module

    db_path = Path(f"data/.test_relay_heartbeat_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setattr(
        web_module,
        "_source_coverage_report",
        lambda config_path: {
            "status_level": "warning" if relayed_labels else "ok",
            "message": "테스트 주입",
            "disabled_labels": list(relayed_labels),
        },
    )
    store = Store(db_path)
    store.init_db()
    if heartbeat is not None:
        store.set_app_metadata(web_module.RELAY_HEARTBEAT_KEY, json.dumps(heartbeat, ensure_ascii=False))
    return web_module, store


def test_relay_heartbeat_warns_when_no_record_exists(monkeypatch):
    web_module, store = _relay_heartbeat_store(monkeypatch, ["강진", "광주 남구"])

    payload = web_module._relay_heartbeat_health_payload(store, Path("unused.yaml"))

    assert payload["relay_status"] == "warning"
    assert payload["relay_age_minutes"] is None
    assert "강진·광주 남구" in payload["relay_message"]
    assert "기록이 없습니다" in payload["relay_message"]


def test_relay_heartbeat_is_ok_when_recent_and_names_the_host(monkeypatch):
    now = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)
    heartbeat = {"updated_at": (now - timedelta(minutes=30)).isoformat(), "host": "OFFICE-PC"}
    web_module, store = _relay_heartbeat_store(monkeypatch, ["강진"], heartbeat)

    payload = web_module._relay_heartbeat_health_payload(store, Path("unused.yaml"), now=now)

    assert payload["relay_status"] == "ok"
    assert payload["relay_age_minutes"] == 30
    assert payload["relay_host"] == "OFFICE-PC"
    assert "OFFICE-PC" in payload["relay_message"]


def test_relay_heartbeat_warns_only_after_the_stale_threshold(monkeypatch):
    now = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)
    web_module, store = _relay_heartbeat_store(monkeypatch, ["강진"])

    def payload_for(age_minutes):
        heartbeat = {"updated_at": (now - timedelta(minutes=age_minutes)).isoformat(), "host": "MY-PC"}
        store.set_app_metadata(web_module.RELAY_HEARTBEAT_KEY, json.dumps(heartbeat))
        return web_module._relay_heartbeat_health_payload(store, Path("unused.yaml"), now=now)

    assert payload_for(web_module.RELAY_STALE_MINUTES)["relay_status"] == "ok"
    stale = payload_for(web_module.RELAY_STALE_MINUTES + 1)
    assert stale["relay_status"] == "warning"
    assert "MY-PC" in stale["relay_message"]
    assert "강진" in stale["relay_message"]
    assert "5시간" in payload_for(5 * 60)["relay_message"]


def test_relay_heartbeat_is_not_checked_when_server_collects_every_source(monkeypatch):
    web_module, store = _relay_heartbeat_store(monkeypatch, [])

    payload = web_module._relay_heartbeat_health_payload(store, Path("unused.yaml"))

    assert payload["relay_status"] == "neutral"


def test_healthz_details_reports_relay_warning_in_service_status(monkeypatch):
    web_module, _store = _relay_heartbeat_store(monkeypatch, ["강진", "구례"])
    app = web_module.create_app()
    app.testing = True

    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["relay_status"] == "warning"
    assert any(
        issue["component"] == "relay" and "강진·구례" in issue["message"]
        for issue in payload["service_status_issues"]
    )


def test_service_health_summary_merges_duplicate_operational_warnings():
    summary = _service_health_summary(
        {
            "ok": True,
            "database": "ok",
            "source_collection_status": "warning",
            "source_collection_message": "일시 장애 재검증 대상 1곳",
            "collection_check_coverage_status": "warning",
            "collection_check_coverage_message": "전체 기관은 점검됐고 실패 기록 1곳은 자동 복구 대상입니다.",
            "collection_check_coverage_failed_today": 1,
            "collection_check_coverage_unchecked_count": 0,
            "draft_conversion_coverage_status": "warning",
            "draft_conversion_coverage_message": "오늘 수집 원문 중 초안 미변환 13건이 남아 있습니다.",
            "draft_conversion_today_pending": 13,
            "gemini_queue_status": "warning",
            "gemini_queue_message": "Gemini 처리 재개 대기: 2026.07.09 14:23까지",
            "gemini_cooldown_active": True,
        }
    )

    assert summary["service_status_level"] == "warning"
    assert summary["service_status_message"] == "일시 장애 재검증 대상 1곳 외 1건"
    assert [issue["component"] for issue in summary["service_status_issues"]] == [
        "source_collection",
        "draft_conversion_coverage",
    ]


def test_service_health_summary_keeps_distinct_collection_check_warning():
    summary = _service_health_summary(
        {
            "ok": True,
            "database": "ok",
            "source_collection_status": "ok",
            "collection_check_coverage_status": "warning",
            "collection_check_coverage_message": "미점검 기관 2곳",
            "collection_check_coverage_failed_today": 0,
            "collection_check_coverage_unchecked_count": 2,
        }
    )

    assert summary["service_status_level"] == "warning"
    assert summary["service_status_message"] == "미점검 기관 2곳"
    assert [issue["component"] for issue in summary["service_status_issues"]] == [
        "collection_check_coverage"
    ]


def test_service_health_summary_merges_retry_due_when_today_pending_covers_it():
    summary = _service_health_summary(
        {
            "ok": True,
            "database": "ok",
            "draft_conversion_coverage_status": "warning",
            "draft_conversion_coverage_message": "오늘 수집 원문 중 초안 미변환 29건이 남아 있습니다. 자동 처리 대기 29건입니다.",
            "draft_conversion_today_pending": 29,
            "gemini_queue_status": "warning",
            "gemini_queue_message": "Gemini 자동 재처리 대기 원문 29건",
            "gemini_retry_due": 29,
        }
    )

    assert summary["service_status_level"] == "warning"
    assert summary["service_status_message"] == "오늘 수집 원문 중 초안 미변환 29건이 남아 있습니다. 자동 처리 대기 29건입니다."
    assert [issue["component"] for issue in summary["service_status_issues"]] == [
        "draft_conversion_coverage"
    ]


def test_service_health_summary_keeps_retry_due_when_it_exceeds_today_pending():
    summary = _service_health_summary(
        {
            "ok": True,
            "database": "ok",
            "draft_conversion_coverage_status": "warning",
            "draft_conversion_coverage_message": "오늘 수집 원문 중 초안 미변환 29건이 남아 있습니다.",
            "draft_conversion_today_pending": 29,
            "gemini_queue_status": "warning",
            "gemini_queue_message": "Gemini 자동 재처리 대기 원문 35건",
            "gemini_retry_due": 35,
        }
    )

    assert summary["service_status_level"] == "warning"
    assert summary["service_status_message"] == "오늘 수집 원문 중 초안 미변환 29건이 남아 있습니다. 외 1건"
    assert [issue["component"] for issue in summary["service_status_issues"]] == [
        "draft_conversion_coverage",
        "gemini_queue",
    ]


def test_service_health_summary_keeps_gemini_wait_when_queue_exceeds_today_pending():
    summary = _service_health_summary(
        {
            "ok": True,
            "database": "ok",
            "draft_conversion_coverage_status": "warning",
            "draft_conversion_coverage_message": "오늘 수집 원문 중 초안 미변환 10건이 남아 있습니다.",
            "draft_conversion_today_pending": 10,
            "draft_conversion_retry_ready_pending": 10,
            "gemini_queue_status": "warning",
            "gemini_queue_message": "Gemini 처리 재개 대기: 2026.07.09 16:29까지 · 전체 대기 14건, 처리 재개 대기 10건",
            "gemini_cooldown_active": True,
            "gemini_pending_total": 14,
            "gemini_retry_due": 10,
        }
    )

    assert summary["service_status_level"] == "warning"
    assert summary["service_status_message"] == "오늘 수집 원문 중 초안 미변환 10건이 남아 있습니다. 외 1건"
    assert [issue["component"] for issue in summary["service_status_issues"]] == [
        "draft_conversion_coverage",
        "gemini_queue",
    ]


def test_preview_downscales_large_images_for_thumbnails():
    import io as _io

    from PIL import Image

    from news_summary.web import _downscale_preview_image

    buffer = _io.BytesIO()
    Image.effect_noise((2000, 1500), 60).convert("RGB").save(buffer, format="JPEG", quality=92)
    original = buffer.getvalue()

    content_type, resized = _downscale_preview_image("image/jpeg", original)

    # 목록 한 화면에 수십 장이 붙으므로 원본 그대로 내보내면 모바일에서 끊긴다.
    assert content_type == "image/jpeg"
    assert len(resized) < len(original)
    with Image.open(_io.BytesIO(resized)) as image:
        assert max(image.size) == 480


def test_preview_keeps_small_images_untouched():
    import io as _io

    from PIL import Image

    from news_summary.web import _downscale_preview_image

    buffer = _io.BytesIO()
    Image.new("RGB", (200, 150), (90, 120, 160)).save(buffer, format="JPEG")
    original = buffer.getvalue()

    content_type, resized = _downscale_preview_image("image/jpeg", original)

    assert content_type == "image/jpeg"
    assert resized == original


def test_preview_passes_through_content_it_cannot_resize():
    from news_summary.web import _downscale_preview_image

    # 이미지로 열 수 없는 응답은 축소하지 않고 그대로 보낸다(표시가 사라지지 않도록).
    content_type, resized = _downscale_preview_image("application/octet-stream", b"not an image at all")

    assert content_type == "application/octet-stream"
    assert resized == b"not an image at all"


def test_healthz_flags_sources_that_stopped_attaching_images(monkeypatch):
    db_path = Path(f"data/.test_healthz_image_coverage_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_IMAGE_COVERAGE_MIN_RELEASES", "2")
    store = Store(db_path)
    store.init_db()

    def add(source_id, source_name, index, with_image):
        release_id = store.add_press_release(
            PressRelease(
                source_id=source_id,
                source_name=source_name,
                region="전남",
                title=f"{source_name} 사업 추진 {index}",
                url=f"https://example.com/{source_id}/{index}",
                content=(
                    "군은 주민 편의를 높이기 위해 사업을 추진한다고 밝혔다. "
                    "관계 기관 협의를 거쳐 다음 달부터 본격적으로 시작할 계획이다."
                ),
                published_at="2026-07-28",
                assets=[
                    PressReleaseAsset(
                        url=f"https://example.com/{source_id}/{index}.jpg",
                        title="사진",
                        filename=f"{index}.jpg",
                        content_type="image/jpeg",
                        asset_type="image",
                        is_image=True,
                    )
                ]
                if with_image
                else [
                    PressReleaseAsset(
                        url=f"https://example.com/{source_id}/{index}.hwp",
                        title="첨부",
                        filename=f"{index}.hwp",
                        content_type="application/x-hwp",
                        asset_type="file",
                        is_image=False,
                    )
                ],
            )
        )
        assert release_id is not None

    for index in range(2):
        add("with-photo", "사진 있는 기관", index, True)
        add("no-photo", "사진 없는 기관", index, False)

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    payload = app.test_client().get("/healthz/details").get_json()

    # 원문은 들어오는데 사진이 한 장도 없는 기관만 짚어낸다.
    assert payload["image_coverage_status"] == "warning"
    assert payload["image_coverage_missing_sources"] == ["사진 없는 기관"]
    assert payload["image_coverage_missing_count"] == 1
    assert payload["image_coverage_with_image_total"] == 1
    assert payload["image_coverage_source_total"] == 2
    assert any(issue["component"] == "image_coverage" for issue in payload["service_status_issues"])


def test_healthz_image_coverage_skips_boards_that_publish_no_photos(monkeypatch):
    db_path = Path(f"data/.test_healthz_image_coverage_textonly_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_IMAGE_COVERAGE_MIN_RELEASES", "2")
    store = Store(db_path)
    store.init_db()

    for index in range(3):
        store.add_press_release(
            PressRelease(
                source_id="text-only",
                source_name="사진 없는 게시판",
                region="전남",
                title=f"사진 없는 게시판 사업 추진 {index}",
                url=f"https://example.com/text-only/{index}",
                content=(
                    "군은 주민 편의를 높이기 위해 사업을 추진한다고 밝혔다. "
                    "관계 기관 협의를 거쳐 다음 달부터 본격적으로 시작할 계획이다."
                ),
                published_at="2026-07-28",
            )
        )

    from news_summary import web as web_module

    monkeypatch.setattr(
        web_module,
        "load_sources",
        lambda config_path: [
            Source(
                id="text-only",
                name="사진 없는 게시판",
                region="전남",
                type="html_board",
                expects_images=False,
            )
        ],
    )

    app = web_module.create_app()
    app.testing = True
    payload = app.test_client().get("/healthz/details").get_json()

    # 원래 사진을 싣지 않는 게시판은 경고 대상이 아니지만, 제외했다는 사실은 남긴다.
    assert payload["image_coverage_status"] == "ok"
    assert payload["image_coverage_missing_count"] == 0
    assert payload["image_coverage_text_only_sources"] == ["사진 없는 게시판"]
    assert payload["image_coverage_text_only_count"] == 1


def test_healthz_image_coverage_ok_when_every_source_has_photos(monkeypatch):
    db_path = Path(f"data/.test_healthz_image_coverage_ok_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_IMAGE_COVERAGE_MIN_RELEASES", "2")
    store = Store(db_path)
    store.init_db()

    for index in range(2):
        store.add_press_release(
            PressRelease(
                source_id="with-photo",
                source_name="사진 있는 기관",
                region="전남",
                title=f"사진 있는 기관 사업 추진 {index}",
                url=f"https://example.com/with-photo/{index}",
                content=(
                    "군은 주민 편의를 높이기 위해 사업을 추진한다고 밝혔다. "
                    "관계 기관 협의를 거쳐 다음 달부터 본격적으로 시작할 계획이다."
                ),
                published_at="2026-07-28",
                assets=[
                    PressReleaseAsset(
                        url=f"https://example.com/with-photo/{index}.jpg",
                        title="사진",
                        filename=f"{index}.jpg",
                        content_type="image/jpeg",
                        asset_type="image",
                        is_image=True,
                    )
                ],
            )
        )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["image_coverage_status"] == "ok"
    assert payload["image_coverage_missing_count"] == 0
    assert not any(issue["component"] == "image_coverage" for issue in payload["service_status_issues"])


def test_healthz_reports_collection_check_coverage(monkeypatch):
    db_path = Path(f"data/.test_healthz_collection_check_coverage_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_COLLECTION_COVERAGE_CHECK_HOUR", "9")
    store = Store(db_path)
    store.init_db()
    sources = [
        Source(id="checked", name="점검 기관", region="전남", type="html_board"),
        Source(id="missing", name="미점검 기관", region="전남", type="html_board"),
    ]

    from news_summary import web as web_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 6, 10, 0, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    monkeypatch.setattr(web_module, "load_sources", lambda config_path: sources)
    with store.connect() as conn:
        conn.execute(
            """
            INSERT INTO source_collection_runs
            (source_id, source_name, status, message, failure_stage, failure_reason,
             releases_found, inserted_count, repaired_dates, checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "checked",
                "점검 기관",
                "ok",
                "원문 검증 통과 1건, 새로 저장 1건",
                "",
                "",
                1,
                1,
                0,
                "2026-07-06T00:30:00+00:00",
            ),
        )

    app = web_module.create_app()
    app.testing = True
    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["collection_check_coverage_status"] == "warning"
    assert payload["collection_check_coverage_label"] == "미점검"
    assert payload["collection_check_coverage_enabled_total"] == 2
    assert payload["collection_check_coverage_checked_today"] == 1
    assert payload["collection_check_coverage_success_today"] == 1
    assert payload["collection_check_coverage_failed_today"] == 0
    assert payload["collection_check_coverage_unchecked_count"] == 1
    assert payload["collection_check_coverage_unchecked_sources"] == ["미점검 기관"]


def test_healthz_collection_check_coverage_uses_latest_source_status(monkeypatch):
    db_path = Path(f"data/.test_healthz_collection_latest_status_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_COLLECTION_COVERAGE_CHECK_HOUR", "9")
    store = Store(db_path)
    store.init_db()
    sources = [Source(id="flaky", name="불안정 기관", region="전남", type="html_board")]

    from news_summary import web as web_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 6, 10, 0, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    monkeypatch.setattr(web_module, "load_sources", lambda config_path: sources)
    with store.connect() as conn:
        for status, checked_at in (
            ("ok", "2026-07-06T00:10:00+00:00"),
            ("failed", "2026-07-06T00:30:00+00:00"),
        ):
            conn.execute(
                """
                INSERT INTO source_collection_runs
                (source_id, source_name, status, message, failure_stage, failure_reason,
                 releases_found, inserted_count, repaired_dates, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "flaky",
                    "불안정 기관",
                    status,
                    "점검 기록",
                    "",
                    "",
                    0,
                    0,
                    0,
                    checked_at,
                ),
            )

    app = web_module.create_app()
    app.testing = True
    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["collection_check_coverage_status"] == "warning"
    assert payload["collection_check_coverage_label"] == "실패 포함"
    assert payload["collection_check_coverage_checked_today"] == 1
    assert payload["collection_check_coverage_success_today"] == 0
    assert payload["collection_check_coverage_failed_today"] == 1
    assert payload["collection_check_coverage_failed_sources"] == ["불안정 기관"]


def test_healthz_collection_check_coverage_marks_complete_before_check_hour(monkeypatch):
    db_path = Path(f"data/.test_healthz_collection_complete_early_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_COLLECTION_COVERAGE_CHECK_HOUR", "9")
    store = Store(db_path)
    store.init_db()
    sources = [
        Source(id="first", name="첫 기관", region="전남", type="html_board"),
        Source(id="second", name="둘째 기관", region="전남", type="html_board"),
    ]

    from news_summary import web as web_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 6, 8, 30, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    monkeypatch.setattr(web_module, "load_sources", lambda config_path: sources)
    with store.connect() as conn:
        for source in sources:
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
                    "ok",
                    "점검 완료",
                    "",
                    "",
                    0,
                    0,
                    0,
                    "2026-07-05T23:30:00+00:00",
                ),
            )

    app = web_module.create_app()
    app.testing = True
    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["collection_check_coverage_status"] == "ok"
    assert payload["collection_check_coverage_label"] == "정상"
    assert payload["collection_check_coverage_checked_today"] == 2
    assert payload["collection_check_coverage_success_today"] == 2
    assert payload["collection_check_coverage_failed_today"] == 0


def test_healthz_reports_draft_conversion_coverage(monkeypatch):
    db_path = Path(f"data/.test_healthz_draft_conversion_coverage_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 6, 14, 0, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    drafted_id = store.add_press_release(
        PressRelease(
            source_id="gwangyang",
            source_name="광양시청 보도자료",
            region="전남",
            title="초안 생성 완료 원문",
            url="https://example.com/healthz-drafted",
            content="오늘 초안 변환 커버리지 점검용 원문입니다.",
            published_at="2026.07.06 09:30",
        )
    )
    store.add_press_release(
        PressRelease(
            source_id="suncheon",
            source_name="순천시청 보도자료",
            region="전남",
            title="초안 미변환 원문",
            url="https://example.com/healthz-pending",
            content="오늘 초안 변환 미처리 점검용 원문입니다.",
            published_at="2026-07-06 11:00",
        )
    )
    assert drafted_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=drafted_id,
            title="초안 제목",
            body="초안 본문입니다.",
            review_note="검수 필요",
            model="gemini-3.5-flash",
        )
    )

    app = web_module.create_app()
    app.testing = True
    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["draft_conversion_coverage_status"] == "warning"
    assert payload["draft_conversion_coverage_label"] == "미변환"
    assert payload["draft_conversion_today_releases"] == 2
    assert payload["draft_conversion_today_drafted"] == 1
    assert payload["draft_conversion_today_pending"] == 1
    assert payload["draft_conversion_retry_ready_pending"] == 1
    assert payload["draft_conversion_retry_scheduled_pending"] == 0
    assert payload["draft_conversion_retry_scope"] == "today_releases"
    assert payload["draft_conversion_next_retry_at"] is None
    assert payload["draft_conversion_effective_next_retry_at"] is None
    assert payload["draft_conversion_drafted_percent"] == 50
    assert payload["draft_conversion_pending_sources"] == [
        {"source_id": "suncheon", "source_name": "순천시청 보도자료", "count": 1}
    ]
    assert payload["draft_conversion_pending_source_total"] == 1
    assert payload["service_status_level"] in {"warning", "error"}
    assert any(
        issue["component"] == "draft_conversion_coverage"
        and issue["message"] == payload["draft_conversion_coverage_message"]
        for issue in payload["service_status_issues"]
    )


def test_healthz_reports_unresolved_source_collection_failures(monkeypatch):
    db_path = Path(f"data/.test_healthz_source_collection_failures_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    for _ in range(3):
        store.record_source_collection_status(
            "sample-source",
            "전남광주통합특별시 테스트 기관 보도자료",
            "failed",
            "테스트 기관 수집 실패: 본문 구조 변경",
            failure_stage="본문 파싱 실패",
            failure_reason="본문 선택자를 찾지 못했습니다",
        )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["ok"] is True
    assert payload["source_collection_status"] == "error"
    assert payload["source_collection_recent_failure_count"] == 3
    assert payload["source_collection_unresolved_count"] == 1
    assert payload["source_collection_temporary_count"] == 0
    assert payload["source_collection_message"] == "미복구 수집 실패 기관 1곳"
    assert payload["source_collection_recent_failed_sources"] == [
        {
            "source_id": "sample-source",
            "source_name": "테스트 기관 보도자료",
            "failure_count": 3,
            "latest_failure_stage": "본문 파싱 실패",
        }
    ]
    assert payload["source_collection_recovered_recent_sources"] == []
    assert payload["source_collection_failure_stages"] == [
        {"stage": "본문 파싱 실패", "count": 3}
    ]
    assert payload["source_collection_unresolved_sources"] == [
        {
            "source_id": "sample-source",
            "source_name": "테스트 기관 보도자료",
            "consecutive_failures": 3,
            "failure_stage": "본문 파싱 실패",
        }
    ]
    assert payload["service_status_level"] == "error"
    assert any(
        issue["component"] == "source_collection"
        and issue["message"] == "미복구 수집 실패 기관 1곳"
        for issue in payload["service_status_issues"]
    )


def test_healthz_treats_recent_collection_failures_recovered_by_latest_ok_as_ok(monkeypatch):
    db_path = Path(f"data/.test_healthz_source_collection_recovered_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    with store.connect() as conn:
        for status, checked_at in (
            ("failed", "2026-07-08T23:00:00+00:00"),
            ("failed", "2026-07-08T23:05:00+00:00"),
            ("ok", "2026-07-08T23:10:00+00:00"),
        ):
            conn.execute(
                """
                INSERT INTO source_collection_runs
                (source_id, source_name, status, message, failure_stage, failure_reason,
                 releases_found, inserted_count, repaired_dates, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "sample-source",
                    "전남광주통합특별시 테스트 기관 보도자료",
                    status,
                    "최신 점검 정상" if status == "ok" else "일시 연결 지연",
                    "외부 사이트 응답 지연" if status == "failed" else "",
                    "ReadTimeout" if status == "failed" else "",
                    1 if status == "ok" else 0,
                    1 if status == "ok" else 0,
                    0,
                    checked_at,
                ),
            )

    from news_summary import web as web_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 9, 8, 30, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    app = web_module.create_app()
    app.testing = True
    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["source_collection_status"] == "ok"
    assert payload["source_collection_recent_failure_count"] == 2
    assert payload["source_collection_recovered_recent_failure_count"] == 2
    assert payload["source_collection_unresolved_count"] == 0
    assert payload["source_collection_temporary_count"] == 0
    assert payload["source_collection_recent_failed_sources"] == []
    assert payload["source_collection_recovered_recent_sources"] == [
        {
            "source_id": "sample-source",
            "source_name": "테스트 기관 보도자료",
            "failure_count": 2,
            "latest_failure_stage": "외부 사이트 응답 지연",
        }
    ]
    assert payload["source_collection_message"] == "최근 실패 2건은 최신 점검에서 복구됐습니다."


def test_healthz_reports_gemini_queue_warning(monkeypatch):
    db_path = Path(f"data/.test_healthz_gemini_queue_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_GEMINI_RETRY_DUE_WARNING_COUNT", "2")
    store = Store(db_path)
    store.init_db()
    due_at = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    store.set_app_metadata(
        "auto_queue_drain_status_snapshot",
        json.dumps(
            {
                "updated_at": "2026-07-09T00:30:00+00:00",
                "queue_pending_before": 7,
                "queue_pending_after": 5,
                "queue_processed_count": 2,
                "queue_failure_before": 4,
                "queue_failure_after": 3,
                "queue_retry_due_before": 4,
                "queue_retry_due_after": 3,
                "queue_drain_messages": [
                    "오래된 메시지",
                    "Gemini 미변환 큐 자동 소진: 대기 7건, 처리 한도 25건",
                    "초안 생성 완료 2건",
                ],
            },
            ensure_ascii=False,
        ),
    )
    for index in range(2):
        release_id = store.add_press_release(
            PressRelease(
                source_id="sample",
                source_name="테스트 기관",
                region="전남",
                title=f"헬스 체크 재시도 원문 {index + 1}",
                url=f"https://example.com/healthz-retry-{index}",
                content="Gemini 헬스 체크 대기열 테스트 원문입니다.",
                published_at="2026-06-26 09:00",
            )
        )
        assert release_id is not None
        store.record_draft_generation_failure(
            release_id,
            "quota",
            "Gemini 처리 재개 대기",
            "gemini-3.5-flash",
            due_at,
        )

    from news_summary import web as web_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 9, 0, 31, tzinfo=timezone.utc)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    app = web_module.create_app()
    app.testing = True
    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["ok"] is True
    assert payload["gemini_queue_status"] == "warning"
    assert payload["gemini_pending_total"] == 2
    assert payload["gemini_failure_total"] == 2
    assert payload["gemini_retry_due"] == 2
    assert payload["gemini_queue_scope"] == "all_releases"
    assert payload["gemini_next_retry_at"] == due_at
    assert payload["gemini_effective_next_retry_at"] == due_at
    assert payload["gemini_oldest_first_failed_at"]
    assert payload["gemini_last_queue_drain_at"] == "2026-07-09T00:30:00+00:00"
    assert payload["gemini_next_queue_drain_at"] == "2026-07-09T00:35:00+00:00"
    assert payload["gemini_last_queue_pending_before"] == 7
    assert payload["gemini_last_queue_pending_after"] == 5
    assert payload["gemini_last_queue_processed_count"] == 2
    assert payload["gemini_last_queue_failure_before"] == 4
    assert payload["gemini_last_queue_failure_after"] == 3
    assert payload["gemini_last_queue_retry_due_before"] == 4
    assert payload["gemini_last_queue_retry_due_after"] == 3
    assert payload["gemini_last_queue_drain_messages"] == [
        "오래된 메시지",
        "Gemini 미변환 큐 자동 소진: 대기 7건, 처리 기준 25건",
        "초안 생성 완료 2건",
    ]
    assert payload["gemini_queue_message"] == "Gemini 자동 재처리 대기 원문 2건"
    assert payload["gemini_cooldown_active"] is False


def test_queue_drain_next_run_does_not_return_past_time(monkeypatch):
    from news_summary import web as web_module

    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUEUE_DRAIN_INTERVAL_SECONDS", "900")
    now = datetime(2026, 7, 9, 2, 0, tzinfo=timezone.utc)

    next_run_at = web_module._queue_drain_next_run_at(
        "2026-07-09T01:30:00+00:00",
        now=now,
    )

    assert next_run_at == "2026-07-09T02:00:00+00:00"


def test_queue_drain_next_run_waits_for_later_gemini_resume(monkeypatch):
    from news_summary import web as web_module

    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUEUE_DRAIN_INTERVAL_SECONDS", "900")
    next_run_at = web_module._queue_drain_next_run_at(
        "2026-07-09T01:30:00+00:00",
        cooldown_until=datetime(2026, 7, 9, 2, 0, tzinfo=timezone.utc),
        now=datetime(2026, 7, 9, 1, 40, tzinfo=timezone.utc),
    )

    assert next_run_at == "2026-07-09T02:00:00+00:00"


def test_healthz_reports_small_gemini_queue_without_warning(monkeypatch):
    db_path = Path(f"data/.test_healthz_small_gemini_queue_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_GEMINI_RETRY_DUE_WARNING_COUNT", "2")
    store = Store(db_path)
    store.init_db()
    due_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="소량 재처리 가능 원문",
            url="https://example.com/healthz-small-retry",
            content="Gemini 헬스 체크 소량 대기열 테스트 원문입니다.",
            published_at="2026-07-09 09:00",
        )
    )
    assert release_id is not None
    store.record_draft_generation_failure(
        release_id,
        "quota",
        "Gemini 처리 재개 대기",
        "gemini-3.5-flash",
        due_at,
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["ok"] is True
    assert payload["gemini_queue_status"] == "ok"
    assert payload["gemini_pending_total"] == 1
    assert payload["gemini_failure_total"] == 1
    assert payload["gemini_retry_due"] == 1
    assert payload["gemini_queue_message"] == "Gemini 자동 재처리 대기 원문 1건"


def test_healthz_reports_gemini_cooldown_window(monkeypatch):
    db_path = Path(f"data/.test_healthz_gemini_cooldown_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    cooldown_until = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    store.set_app_metadata("gemini_cooldown_until", cooldown_until)
    store.set_app_metadata("gemini_cooldown_reason", "자동 초안 생성 재개 대기")
    store.set_app_metadata(
        "auto_queue_drain_status_snapshot",
        json.dumps(
            {
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "queue_pending_before": 5,
                "queue_pending_after": 5,
                "queue_processed_count": 0,
                "queue_drain_messages": [],
            },
            ensure_ascii=False,
        ),
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["ok"] is True
    assert payload["gemini_queue_status"] == "warning"
    assert payload["gemini_cooldown_active"] is True
    assert payload["gemini_cooldown_until"] == cooldown_until
    assert payload["gemini_cooldown_reason"] == "자동 초안 생성 재개 대기"
    assert payload["gemini_effective_next_retry_at"] is None
    assert payload["gemini_queue_message"].startswith("Gemini 처리 재개 대기:")
    assert payload["gemini_queue_message"].endswith("까지")
    assert payload["gemini_next_queue_drain_at"] == cooldown_until


def test_healthz_reports_effective_gemini_retry_time_during_wait(monkeypatch):
    db_path = Path(f"data/.test_healthz_effective_gemini_retry_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    retry_at = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    cooldown_until = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="재개 대기 중 재처리 원문",
            url="https://example.com/effective-gemini-retry",
            content="Gemini 재개 대기 시각 계산용 원문입니다.",
            published_at="2026-07-09 09:00",
        )
    )
    assert release_id is not None
    store.record_draft_generation_failure(
        release_id,
        "quota",
        "Gemini 처리 재개 대기",
        "gemini-3.5-flash",
        retry_at,
    )
    store.set_app_metadata("gemini_cooldown_until", cooldown_until)

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["gemini_next_retry_at"] == retry_at
    assert payload["gemini_effective_next_retry_at"] == cooldown_until
    assert payload["gemini_queue_status"] == "warning"
    assert payload["gemini_queue_message"].startswith("Gemini 처리 재개 대기:")
    assert "전체 대기 1건" in payload["gemini_queue_message"]
    assert "처리 재개 대기 1건" in payload["gemini_queue_message"]


def test_healthz_warns_when_gemini_queue_resume_is_overdue(monkeypatch):
    db_path = Path(f"data/.test_healthz_gemini_queue_resume_overdue_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_GEMINI_RETRY_DUE_WARNING_COUNT", "50")
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_QUEUE_DRAIN_READY_RECHECK_SECONDS", "300")
    store = Store(db_path)
    store.init_db()
    due_at = datetime(2026, 7, 9, 1, 0, tzinfo=timezone.utc).isoformat()
    store.set_app_metadata(
        "auto_queue_drain_status_snapshot",
        json.dumps(
            {
                "updated_at": "2026-07-09T00:50:00+00:00",
                "queue_pending_before": 1,
                "queue_pending_after": 1,
                "queue_processed_count": 0,
                "queue_failure_before": 1,
                "queue_failure_after": 1,
                "queue_retry_due_before": 1,
                "queue_retry_due_after": 1,
                "queue_drain_messages": [],
            },
            ensure_ascii=False,
        ),
    )
    release_id = store.add_press_release(
        PressRelease(
            source_id="sample",
            source_name="테스트 기관",
            region="전남",
            title="재처리 점검 지연 원문",
            url="https://example.com/gemini-queue-overdue",
            content="Gemini 재처리 점검 지연 테스트 원문입니다.",
            published_at="2026-07-09 09:00",
        )
    )
    assert release_id is not None
    store.record_draft_generation_failure(
        release_id,
        "quota",
        "Gemini 처리 재개 대기",
        "gemini-3.5-flash",
        due_at,
    )

    from news_summary import web as web_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 9, 1, 10, tzinfo=timezone.utc)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    app = web_module.create_app()
    app.testing = True
    payload = app.test_client().get("/healthz/details").get_json()

    assert payload["gemini_queue_status"] == "warning"
    assert payload["gemini_queue_resume_overdue"] is True
    assert payload["gemini_queue_resume_overdue_minutes"] == 10
    assert payload["gemini_retry_due"] == 1
    assert payload["gemini_queue_message"].startswith("Gemini 자동 재처리 점검 지연:")
    assert "전체 대기 1건" in payload["gemini_queue_message"]
    assert "처리 재개 대기 1건" in payload["gemini_queue_message"]


def test_healthz_and_operations_report_stopped_auto_collector_thread(monkeypatch):
    db_path = Path(f"data/.test_healthz_stopped_collector_thread_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    class StoppedCollector:
        def snapshot(self):
            return AutoCollectorStatus(
                enabled=True,
                running=False,
                thread_alive=False,
                progress_total=29,
                progress_message="다음 정각 자동 수집 대기 중",
            )

    app = create_app()
    app.config["AUTO_COLLECTOR"] = StoppedCollector()
    app.testing = True
    client = app.test_client()

    health = client.get("/healthz").get_json()
    operations_page = operations_html(client)

    assert health["auto_collector"] == "stopped"
    assert health["auto_collector_thread_alive"] is False
    assert "자동 수집 백그라운드 스레드 중단" in operations_page


def test_healthz_stays_healthy_when_auto_collector_status_raises(monkeypatch):
    """진단 정보 조회 실패는 500이 되면 안 된다.

    500을 주면 Render 헬스체크가 살아 있는 인스턴스를 죽이고, 재시작이 기동 보충
    수집을 띄워 자동 수집이 완주하지 못하는 순환에 빠진다(2026-07-30 실측).
    """
    db_path = Path(f"data/.test_healthz_collector_status_raises_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    class BrokenCollector:
        def snapshot(self):
            raise RuntimeError("snapshot exploded")

    app = create_app()
    app.config["AUTO_COLLECTOR"] = BrokenCollector()
    app.testing = True
    client = app.test_client()

    response = client.get("/healthz")
    payload = response.get_json()

    assert response.status_code == 200
    assert payload["ok"] is True
    assert payload["database"] == "ok"
    assert payload["auto_collector"] == "unavailable"
    assert payload["auto_collector_error"] == "RuntimeError"


def test_page_retries_once_when_the_pooled_connection_was_dropped(monkeypatch):
    """끊긴 풀 연결 때문에 사용자 화면에 오류 페이지가 뜨면 안 된다.

    before_request가 연결을 잡다 실패하면 핸들러 실행 전에 500이 나간다.
    2026-07-31 실측으로 이 예외가 psycopg OperationalError임을 확인했다.
    첫 실패가 상한 연결을 닫으므로 두 번째는 새 연결로 간다.
    """
    db_path = Path(f"data/.test_request_conn_retry_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.storage import Store
    from news_summary.web import create_app

    app = create_app()
    app.testing = False
    client = app.test_client()

    original_scope = Store.reusable_connection_scope
    calls = {"count": 0}

    class DroppedConnectionScope:
        """실제와 같은 지점에서 실패시킨다 — contextmanager는 __enter__에서 몸통이 돈다."""

        def __enter__(self):
            raise RuntimeError("server closed the connection unexpectedly")

        def __exit__(self, *_exc):
            return False

    def flaky_scope(self):
        calls["count"] += 1
        if calls["count"] == 1:
            return DroppedConnectionScope()
        return original_scope(self)

    monkeypatch.setattr(Store, "reusable_connection_scope", flaky_scope)

    response = client.get("/")

    assert response.status_code == 200
    assert calls["count"] >= 2


def test_public_can_read_news_but_writes_require_admin_login(monkeypatch):
    """로그인 보호가 켜져도 뉴스 열람은 공개다(2026-08-03 사용자 지시).

    원래 문제는 인증 없는 /recrawl·/writing-settings 같은 조작 경로였지 열람이
    아니다. 읽기 GET은 통과, 조작·내부 화면은 로그인으로 보낸다.
    """
    db_path = Path(f"data/.test_public_read_admin_write_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "0")
    store = Store(db_path)
    store.init_db()

    from news_summary.auth import set_admin_password

    set_admin_password(store, "Str0ng!AdminPass123")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    # 주민 열람은 공개: 카드뉴스는 200. 첫 화면 /는 로그인 없이도 대시보드를 보여 준다.
    assert client.get("/card-news", follow_redirects=False).status_code == 200
    assert client.get("/", follow_redirects=False).status_code == 200

    # 내부 화면·조작·**편집 목록**: 로그인으로 리다이렉트
    # (/drafts·/press-releases는 2026-08-12에 egress·노출 때문에 게이트로 옮겼다.
    #  주민이 전문을 읽는 상세(/drafts/<id>)는 공개로 남는다.)
    for method, path in (
        ("GET", "/drafts"),
        ("GET", "/press-releases"),
        ("GET", "/writing-settings"),
        ("GET", "/gemini-usage"),
        ("POST", "/recrawl"),
        ("POST", "/collect"),
        ("POST", "/drafts/1"),
    ):
        response = client.open(path, method=method)
        assert response.status_code == 302, f"{method} {path}"
        assert "/login" in response.headers.get("Location", ""), f"{method} {path}"


def test_healthz_exposes_memory_and_preview_cache_size(monkeypatch):
    """512MB OOM의 원인을 추측하지 않으려면 메모리 수치가 밖에서 보여야 한다."""
    db_path = Path(f"data/.test_healthz_memory_metrics_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    payload = client.get("/healthz").get_json()

    # 캐시 크기는 플랫폼 무관하게 항상 노출된다(비어 있으면 0.0).
    assert payload["asset_preview_cache_mb"] == 0.0
    # 프로세스 메모리는 리눅스(/proc)에서만 노출된다 — 있으면 양수여야 한다.
    if "process_memory_mb" in payload:
        assert payload["process_memory_mb"] > 0


def test_healthz_recovers_from_a_single_dropped_database_connection(monkeypatch):
    """연결이 한 번 튄 것으로 인스턴스를 죽이면 안 된다.

    재시작은 상대 DB의 일시적 연결 거절을 고치지 못하고 진행 중이던 수집만 잃는다.
    첫 시도가 실패해도 두 번째가 새 연결로 성공하면 정상으로 본다.
    """
    db_path = Path(f"data/.test_healthz_db_retry_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.storage import Store
    from news_summary.web import create_app

    app = create_app()
    app.testing = False
    client = app.test_client()

    original_scope = Store.reusable_connection_scope
    attempts = {"count": 0}

    def flaky_scope(self):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("connection reset by peer")
        return original_scope(self)

    monkeypatch.setattr(Store, "reusable_connection_scope", flaky_scope)

    response = client.get("/healthz")
    payload = response.get_json()

    assert response.status_code == 200
    assert payload["database"] == "ok"
    assert attempts["count"] >= 2


def test_healthz_reports_503_when_the_database_keeps_failing(monkeypatch):
    """진짜 DB 장애는 여전히 503으로 보고한다 — 재시작이 실제로 도움이 되는 경우다."""
    db_path = Path(f"data/.test_healthz_db_down_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.storage import Store
    from news_summary.web import create_app

    app = create_app()
    app.testing = False
    client = app.test_client()

    def always_broken(self):
        raise RuntimeError("database is down")

    monkeypatch.setattr(Store, "reusable_connection_scope", always_broken)

    response = client.get("/healthz")
    payload = response.get_json()

    assert response.status_code == 503
    assert payload["ok"] is False
    assert payload["database"] == "error"


def test_healthz_survives_when_request_scoped_connection_cannot_open(monkeypatch):
    """요청 시작 시 DB 연결 확보에 실패해도 헬스체크는 죽으면 안 된다.

    before_request의 scope.__enter__()가 실패하면 핸들러 실행 전에 500이 되어
    liveness 래퍼도 "DB 오류는 503" 경로도 건너뛴다. 그러면 Render가 살아 있는
    인스턴스를 죽인다(2026-07-31 실측: 래퍼 도입 후에도 일반 오류 페이지로 500 발생).
    """
    db_path = Path(f"data/.test_healthz_scope_open_fails_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.storage import Store
    from news_summary.web import create_app

    app = create_app()
    app.testing = False
    client = app.test_client()

    def broken_scope(self):
        raise RuntimeError("connection pool exhausted")

    monkeypatch.setattr(Store, "reusable_connection_scope", broken_scope)

    response = client.get("/healthz")

    # 핵심은 500이 아니라는 것이다. 고치기 전에는 before_request의 scope.__enter__()가
    # 그대로 터져 핸들러 실행 전에 500이 나갔고, 그래서 아래 503 경로 자체가 실행되지
    # 못했다. 지금은 DB를 못 잡으면 "저하 상태"로 정직하게 503을 낸다.
    assert response.status_code == 503
    assert response.get_json()["database"] == "error"


def test_healthz_fails_when_scheduler_is_wedged_so_the_instance_restarts(monkeypatch):
    """살아 있는 채로 먹통이 된 스케줄러는 재시작으로만 복구된다.

    자동 유지보수가 정각 대기 루프 안에서 멎으면 스레드는 살아 있는데 정각 수집이 영영
    시작되지 않는다(2026-07-31 실측: next_run_at 09:00 고정, 80분 경과, running False).
    파이썬은 스레드를 죽일 수 없고 스레드가 살아 있어 자체 복구 대상도 아니므로,
    헬스체크를 실패로 내려 Render가 인스턴스를 교체하게 한다.
    """
    db_path = Path(f"data/.test_healthz_scheduler_wedged_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    wedged_next_run_at = (datetime.now(LOCAL_TZ) - timedelta(minutes=45)).isoformat()

    class WedgedCollector:
        def snapshot(self):
            return AutoCollectorStatus(
                enabled=True,
                running=False,
                thread_alive=True,
                interval_seconds=3600,
                next_run_at=wedged_next_run_at,
                progress_total=27,
                progress_message="다음 정각 자동 수집 대기 중",
            )

    app = create_app()
    app.config["AUTO_COLLECTOR"] = WedgedCollector()
    app.testing = True
    client = app.test_client()

    response = client.get("/healthz")
    payload = response.get_json()

    assert response.status_code == 503
    assert payload["ok"] is False
    assert payload["auto_collector_wedged"] is True


def test_healthz_stays_healthy_while_a_slow_collection_is_still_running(monkeypatch):
    """오래 걸리는 정상 회차를 죽이면 안 된다.

    2026-07-30에 실행 중인 회차가 재시작으로 끊겨 완주하지 못하는 일이 반복됐다.
    실행 중이면 정각이 한참 지났어도 먹통이 아니다.
    """
    db_path = Path(f"data/.test_healthz_slow_run_not_wedged_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    started_at = (datetime.now(LOCAL_TZ) - timedelta(minutes=50)).isoformat()
    passed_next_run_at = (datetime.now(LOCAL_TZ) - timedelta(minutes=45)).isoformat()

    class SlowRunningCollector:
        def snapshot(self):
            return AutoCollectorStatus(
                enabled=True,
                running=True,
                thread_alive=True,
                interval_seconds=3600,
                last_started_at=started_at,
                next_run_at=passed_next_run_at,
                progress_total=27,
                progress_message="수집 중",
            )

    app = create_app()
    app.config["AUTO_COLLECTOR"] = SlowRunningCollector()
    app.testing = True
    client = app.test_client()

    response = client.get("/healthz")
    payload = response.get_json()

    assert response.status_code == 200
    assert "auto_collector_wedged" not in payload


def test_healthz_never_returns_500_when_status_building_breaks(monkeypatch):
    """liveness 프로브는 어떤 코드 버그에도 500을 주면 안 된다.

    Render는 이 응답으로 인스턴스를 죽일지 결정한다. 진단 코드의 버그로 500이 나가면
    살아 있는 인스턴스가 종료되고, 재기동이 기동 보충 수집을 띄워 자동 수집이 완주하지
    못하는 순환에 빠진다(2026-07-30 실측). 상세 조회는 진단용이라 그대로 500을 낸다.
    """
    db_path = Path(f"data/.test_healthz_liveness_never_500_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    import news_summary.web as web_module

    def broken_summary(_payload):
        raise ValueError("summary exploded")

    monkeypatch.setattr(web_module, "_service_health_summary", broken_summary)

    app = web_module.create_app()
    app.testing = False
    client = app.test_client()

    response = client.get("/healthz")
    payload = response.get_json()

    assert response.status_code == 200
    assert payload["ok"] is True
    assert payload["health_error"] == "ValueError"


def test_healthz_restarts_enabled_auto_collector_thread(monkeypatch):
    db_path = Path(f"data/.test_healthz_restart_collector_thread_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_STARTUP_CATCHUP", "false")
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [])

    from news_summary.scheduler import AutoCollector
    from news_summary.web import create_app

    store = Store(db_path)
    store.init_db()
    collector = AutoCollector(store, Path("unused.yaml"), enabled=True)
    app = create_app()
    app.config["AUTO_COLLECTOR"] = collector
    app.testing = True
    client = app.test_client()

    try:
        health = client.get("/healthz").get_json()

        assert health["auto_collector"] == "enabled"
        assert health["auto_collector_thread_alive"] is True
        assert collector.snapshot().thread_alive is True
    finally:
        collector.stop()
        if collector._thread:
            collector._thread.join(timeout=1)


def test_healthz_reports_overdue_auto_collection_timing(monkeypatch):
    db_path = Path(f"data/.test_healthz_overdue_auto_collection_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_FINISH_OVERDUE_MINUTES", "90")

    from news_summary.web import create_app

    old_finished_at = (datetime.now(LOCAL_TZ) - timedelta(hours=3)).isoformat()
    next_run_at = (datetime.now(LOCAL_TZ) + timedelta(minutes=20)).isoformat()

    class IdleCollector:
        def snapshot(self):
            return AutoCollectorStatus(
                enabled=True,
                running=False,
                thread_alive=True,
                interval_seconds=3600,
                last_auto_finished_at=old_finished_at,
                next_run_at=next_run_at,
                progress_total=29,
                progress_message="다음 정각 자동 수집 대기 중",
            )

    app = create_app()
    app.config["AUTO_COLLECTOR"] = IdleCollector()
    app.testing = True
    health = app.test_client().get("/healthz").get_json()

    assert health["ok"] is True
    assert health["auto_collector"] == "enabled"
    assert health["auto_collector_timing"] == "warning"
    assert health["auto_collector_overdue"] is True
    assert health["auto_collector_lag_minutes"] >= 170
    assert "마지막 자동 수집 후" in health["auto_collector_health_message"]


def test_healthz_and_operations_report_missed_next_auto_run(monkeypatch):
    db_path = Path(f"data/.test_healthz_missed_next_auto_run_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_NEXT_RUN_GRACE_MINUTES", "5")

    from news_summary.web import create_app

    missed_next_run_at = (datetime.now(LOCAL_TZ) - timedelta(minutes=20)).isoformat()

    class IdleCollector:
        def snapshot(self):
            return AutoCollectorStatus(
                enabled=True,
                running=False,
                thread_alive=True,
                interval_seconds=3600,
                next_run_at=missed_next_run_at,
                progress_total=29,
                progress_message="다음 정각 자동 수집 대기 중",
            )

    app = create_app()
    app.config["AUTO_COLLECTOR"] = IdleCollector()
    app.testing = True
    client = app.test_client()

    health = client.get("/healthz").get_json()
    operations_page = operations_html(client)

    assert health["auto_collector_timing"] == "warning"
    assert health["auto_collector_overdue"] is True
    assert health["auto_collector_schedule_delay_minutes"] >= 19
    assert "다음 실행 예정 시각" in health["auto_collector_health_message"]
    assert "다음 실행 예정 시각" in operations_page


def test_healthz_and_operations_warn_long_running_auto_collection(monkeypatch):
    db_path = Path(f"data/.test_healthz_long_running_auto_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_RUNNING_WARN_MINUTES", "60")

    from news_summary.web import create_app

    old_started_at = (datetime.now(LOCAL_TZ) - timedelta(hours=2)).isoformat()

    class RunningCollector:
        def snapshot(self):
            return AutoCollectorStatus(
                enabled=True,
                running=True,
                thread_alive=True,
                interval_seconds=3600,
                last_started_at=old_started_at,
                progress_current=4,
                progress_total=29,
                progress_message="4/29 광주 남구청 보도자료 연결 확인 중",
                progress_source_name="광주 남구청 보도자료",
            )

    app = create_app()
    app.config["AUTO_COLLECTOR"] = RunningCollector()
    app.testing = True
    client = app.test_client()

    health = client.get("/healthz").get_json()
    operations_page = operations_html(client)

    assert health["auto_collector"] == "running"
    assert health["auto_collector_timing"] == "warning"
    assert health["auto_collector_overdue"] is True
    assert health["auto_collector_run_minutes"] >= 119
    assert "분째 실행 중" in health["auto_collector_health_message"]
    assert "분째 실행 중" in operations_page


def test_source_coverage_report_covers_required_municipal_sources():
    report = _source_coverage_report(Path("config/municipalities.yaml"))

    # 서버(싱가포르)에서 연결이 차단된 곳은 자동 수집에서 빼고 로컬 PC 중계가
    # 대신 채운다 — 강진(2026-08-26 실측) · 광주 남구(2026-09-01 실측, 개편된 새
    # 주소도 서버에서는 ConnectTimeout) · 구례(2026-09-06) ·
    # 장성(2026-11-21부터 연속 HTTP 400, 로컬은 정상) ·
    # 전남광주통합특별시청·광주 동구·서구·북구·광산구(2026-12-04 확인, 7일 내내 타임아웃, 로컬은 정상) ·
    # 화순(2026-12-09 확인, 7일 내내 HTTP 400, 로컬은 정상).
    # 필수 목록에는 남겨 두어 운영 화면이 계속
    # 상기시키므로 warning이 정상 상태다. 되살릴 때 이 테스트가 실패하며 함께 갱신된다.
    # 영광은 2026-12-23 되살렸다(개편한 새 누리집은 서버 IP를 막지 않는다).
    assert report["status_level"] == "warning"
    assert report["expected_total"] == 28
    assert report["configured_required_count"] == 28
    assert report["enabled_required_count"] == 18
    assert report["missing_labels"] == []
    assert report["disabled_labels"] == [
        "광주 동구",
        "광주 서구",
        "광주 남구",
        "광주 북구",
        "광주 광산구",
        "전남광주통합특별시청",
        "구례",
        "화순",
        "강진",
        "장성",
    ]
    assert report["duplicate_ids"] == []


def test_source_coverage_report_flags_missing_disabled_and_duplicate_sources(tmp_path):
    config_path = tmp_path / "sources.yaml"
    config_path.write_text(
        """
sources:
  - id: gwangju-seogu
    name: 광주 서구청
    region: 광주 서구
    type: html_board
    enabled: false
  - id: gwangju-seogu
    name: 광주 서구청 중복
    region: 광주 서구
    type: html_board
  - id: unexpected-source
    name: 추가 소스
    region: 기타
    type: html_board
""",
        encoding="utf-8",
    )

    report = _source_coverage_report(config_path)

    assert report["status_level"] == "warning"
    assert report["expected_total"] == 28
    assert report["configured_required_count"] == 1
    assert report["enabled_required_count"] == 1
    assert "광주 동구" in report["missing_labels"]
    assert "gwangju-seogu" in report["duplicate_ids"]
    assert report["extra_ids"] == ["unexpected-source"]


def test_operations_page_shows_source_coverage_card(monkeypatch):
    db_path = Path(f"data/.test_operations_source_coverage_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    html = operations_html(client)

    assert "수집 대상 커버리지" in html
    # 강진·광주 남구·구례·장성·화순과 도청·광주 동구·서구·북구·광산구를 자동 수집에서 뺐으므로
    # 18/28로 표시되고 비활성화 경고가 뜬다(영광은 2026-12-23 되살렸다).
    assert "18/28" in html
    assert "필수 기관 10곳이 비활성화되어 있습니다." in html


def test_collection_check_coverage_report_flags_unchecked_business_day_sources(monkeypatch):
    db_path = Path(f"data/.test_collection_check_coverage_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    sources = [
        Source(id="checked", name="점검 기관", region="전남", type="html_board"),
        Source(id="missing", name="미점검 기관", region="전남", type="html_board"),
    ]

    from news_summary import web as web_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 6, 10, 0, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    monkeypatch.setenv("NEWS_SUMMARY_COLLECTION_COVERAGE_CHECK_HOUR", "9")
    monkeypatch.setattr(web_module, "load_sources", lambda config_path: sources)
    with store.connect() as conn:
        conn.execute(
            """
            INSERT INTO source_collection_runs
            (source_id, source_name, status, message, failure_stage, failure_reason,
             releases_found, inserted_count, repaired_dates, checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "checked",
                "점검 기관",
                "ok",
                "원문 검증 통과 1건, 새로 저장 1건",
                "",
                "",
                1,
                1,
                0,
                "2026-07-06T00:30:00+00:00",
            ),
        )
    store.add_press_release(
        PressRelease(
            source_id="checked",
            source_name="점검 기관",
            region="전남",
            title="오늘 원문",
            url="https://example.com/today-release",
            content="오늘 수집 커버리지 점검용 원문입니다.",
            published_at="2026-07-06",
        )
    )

    report = _collection_check_coverage_report(store, Path("unused.yaml"))

    assert report["status_level"] == "warning"
    assert report["status_label"] == "미점검"
    assert report["enabled_total"] == 2
    assert report["checked_today"] == 1
    assert report["success_today"] == 1
    assert report["today_release_sources"] == 1
    assert report["unchecked_items"] == [{"source_id": "missing", "source_name": "미점검 기관"}]
    assert report["unchecked_labels"] == ["미점검 기관"]


def test_collection_check_coverage_report_does_not_warn_on_holidays(monkeypatch):
    db_path = Path(f"data/.test_collection_check_coverage_holiday_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    source = Source(id="holiday", name="휴일 기관", region="전남", type="html_board")

    from news_summary import web as web_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 5, 12, 0, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    monkeypatch.setattr(web_module, "load_sources", lambda config_path: [source])

    report = _collection_check_coverage_report(store, Path("unused.yaml"))

    assert report["status_level"] == "ok"
    assert report["status_label"] == "휴일 대기"
    assert report["enabled_total"] == 1
    assert report["checked_today"] == 0
    assert "공휴일" in report["message"]


def test_operations_page_shows_collection_check_coverage_card(monkeypatch):
    db_path = Path(f"data/.test_operations_collection_check_coverage_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary import web as web_module
    from news_summary.web import create_app

    monkeypatch.setattr(
        web_module,
        "_collection_check_coverage_report",
        lambda store, config_path: {
            "status_level": "warning",
            "status_label": "미점검",
            "date": "2026-07-06",
            "enabled_total": 2,
            "checked_today": 1,
            "success_today": 1,
            "failed_today": 0,
            "today_release_sources": 1,
            "unchecked_items": [{"source_id": "missing", "source_name": "미점검 기관"}],
            "failed_items": [],
            "unchecked_labels": ["미점검 기관"],
            "failed_labels": [],
            "message": "오늘 아직 점검되지 않은 기관이 1곳 있습니다.",
        },
    )

    app = create_app()
    app.testing = True
    html = operations_html(app.test_client())

    assert "오늘 수집 점검 커버리지" in html
    assert "1/2" in html
    assert "오늘 아직 점검되지 않은 기관이 1곳 있습니다." in html
    assert 'href="/sources/missing"' in html
    assert "미점검 기관" in html


def test_draft_conversion_coverage_report_flags_today_pending_releases(monkeypatch):
    db_path = Path(f"data/.test_draft_conversion_coverage_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 6, 14, 0, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    drafted_id = store.add_press_release(
        PressRelease(
            source_id="gwangyang",
            source_name="광양시청 보도자료",
            region="전남",
            title="초안 생성 완료 원문",
            url="https://example.com/drafted",
            content="오늘 초안 변환 커버리지 점검용 원문입니다.",
            published_at="2026.07.06 09:30",
        )
    )
    pending_id = store.add_press_release(
        PressRelease(
            source_id="suncheon",
            source_name="순천시청 보도자료",
            region="전남",
            title="초안 미변환 원문",
            url="https://example.com/pending",
            content="오늘 초안 변환 미처리 점검용 원문입니다.",
            published_at="2026-07-06 11:00",
        )
    )
    store.add_press_release(
        PressRelease(
            source_id="old",
            source_name="이전 기관 보도자료",
            region="전남",
            title="이전 날짜 원문",
            url="https://example.com/old",
            content="이전 날짜 원문입니다.",
            published_at="2026-07-05 11:00",
        )
    )
    assert drafted_id is not None
    assert pending_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=drafted_id,
            title="초안 제목",
            body="초안 본문입니다.",
            review_note="검수 필요",
            model="gemini-3.5-flash",
        )
    )

    report = _draft_conversion_coverage_report(store)

    assert report["status_level"] == "warning"
    assert report["status_label"] == "미변환"
    assert report["today_releases"] == 2
    assert report["today_drafted"] == 1
    assert report["today_pending"] == 1
    assert report["retry_ready_pending"] == 1
    assert report["retry_scheduled_pending"] == 0
    assert report["next_retry_at"] is None
    assert report["drafted_percent"] == 50
    assert report["pending_sources"] == [{"source_id": "suncheon", "source_name": "순천시청 보도자료", "count": 1}]
    assert "미변환 1건" in report["message"]


def test_draft_conversion_coverage_report_splits_ready_and_scheduled_pending(monkeypatch):
    db_path = Path(f"data/.test_draft_conversion_retry_split_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 6, 14, 0, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    ready_id = store.add_press_release(
        PressRelease(
            source_id="ready",
            source_name="즉시 기관 보도자료",
            region="전남",
            title="즉시 재시도 원문",
            url="https://example.com/ready-draft",
            content="즉시 재시도 가능한 오늘 원문입니다.",
            published_at="2026-07-06 10:00",
        )
    )
    scheduled_id = store.add_press_release(
        PressRelease(
            source_id="scheduled",
            source_name="예약 기관 보도자료",
            region="전남",
            title="예약 대기 원문",
            url="https://example.com/scheduled-draft",
            content="예약 대기 중인 오늘 원문입니다.",
            published_at="2026-07-06 11:00",
        )
    )
    assert ready_id is not None
    assert scheduled_id is not None
    store.record_draft_generation_failure(
        scheduled_id,
        "quota",
        "예약 대기 테스트",
        "gemini-3.5-flash",
        "2026-07-06T06:30:00+00:00",
    )

    report = _draft_conversion_coverage_report(store)

    assert report["today_releases"] == 2
    assert report["today_pending"] == 2
    assert report["retry_ready_pending"] == 1
    assert report["retry_ready_label"] == "자동 처리 대기"
    assert report["retry_scheduled_pending"] == 1
    assert report["pending_source_total"] == 2
    assert report["next_retry_at"] == "2026-07-06T06:30:00+00:00"
    assert report["effective_next_retry_at"] == "2026-07-06T06:30:00+00:00"
    assert "자동 처리 대기 1건" in report["message"]
    assert "예약 대기 1건" in report["message"]


def test_draft_conversion_coverage_report_uses_collected_time_for_date_only_pending(monkeypatch):
    db_path = Path(f"data/.test_draft_conversion_date_only_pending_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 6, 14, 0, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    store.add_press_release(
        PressRelease(
            source_id="date-only",
            source_name="날짜 기관 보도자료",
            region="전남",
            title="게시일 날짜만 있는 원문",
            url="https://example.com/date-only-pending",
            content="게시일은 날짜만 있고 수집 시간은 별도로 있는 원문입니다.",
            published_at="2026-07-06",
            collected_at="2026-07-06T04:30:00+00:00",
        )
    )

    report = _draft_conversion_coverage_report(store)

    assert report["today_pending"] == 1
    assert report["latest_pending_at"] == "2026-07-06T04:30:00+00:00"
    assert report["oldest_pending_at"] == "2026-07-06T04:30:00+00:00"


def test_draft_conversion_coverage_report_uses_latest_unresolved_failure_per_release(monkeypatch):
    db_path = Path(f"data/.test_draft_conversion_latest_failure_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 6, 14, 0, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    release_id = store.add_press_release(
        PressRelease(
            source_id="retry",
            source_name="재처리 기관 보도자료",
            region="전남",
            title="중복 실패 기록 원문",
            url="https://example.com/latest-failure-draft-coverage",
            content="오늘 초안 변환 현황에서 중복 실패 기록이 한 번만 집계되어야 합니다.",
            published_at="2026-07-06 11:00",
        )
    )
    assert release_id is not None
    with store.connect() as conn:
        conn.execute(
            """
            INSERT INTO draft_generation_failures
            (press_release_id, failure_kind, message, attempted_models,
             attempts, first_failed_at, last_failed_at, next_retry_at, resolved_at)
            VALUES (?, 'generation_error', '이전 실패', 'gemini-3.5-flash', 1,
                    '2026-07-06T04:00:00+00:00', '2026-07-06T04:00:00+00:00',
                    '2026-07-06T04:30:00+00:00', NULL)
            """,
            (release_id,),
        )
        conn.execute(
            """
            INSERT INTO draft_generation_failures
            (press_release_id, failure_kind, message, attempted_models,
             attempts, first_failed_at, last_failed_at, next_retry_at, resolved_at)
            VALUES (?, 'quota', '최신 실패', 'gemini-3.5-flash', 2,
                    '2026-07-06T04:00:00+00:00', '2026-07-06T05:00:00+00:00',
                    '2026-07-06T06:30:00+00:00', NULL)
            """,
            (release_id,),
        )

    report = _draft_conversion_coverage_report(store)

    assert report["today_pending"] == 1
    assert report["retry_ready_pending"] == 0
    assert report["retry_scheduled_pending"] == 1
    assert report["next_retry_at"] == "2026-07-06T06:30:00+00:00"
    assert "예약 대기 1건" in report["message"]


def test_draft_conversion_coverage_report_uses_effective_retry_time_during_gemini_wait(monkeypatch):
    db_path = Path(f"data/.test_draft_conversion_effective_retry_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 6, 14, 0, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    scheduled_id = store.add_press_release(
        PressRelease(
            source_id="scheduled",
            source_name="예약 기관 보도자료",
            region="전남",
            title="예약 대기 원문",
            url="https://example.com/effective-scheduled-draft",
            content="재개 시각 기준 메시지 점검용 원문입니다.",
            published_at="2026-07-06 11:00",
        )
    )
    assert scheduled_id is not None
    store.record_draft_generation_failure(
        scheduled_id,
        "quota",
        "예약 대기 테스트",
        "gemini-3.5-flash",
        "2026-07-06T06:30:00+00:00",
    )
    monkeypatch.setattr(
        web_module,
        "gemini_cooldown_until",
        lambda store: datetime(2026, 7, 6, 7, 0, tzinfo=timezone.utc),
    )

    report = _draft_conversion_coverage_report(store)

    assert report["next_retry_at"] == "2026-07-06T06:30:00+00:00"
    assert report["effective_next_retry_at"] == "2026-07-06T07:00:00+00:00"
    assert "다음 처리 가능 시각은 2026.07.06 16:00" in report["message"]
    assert "초안 생성 재개 예정" not in report["message"]


def test_draft_conversion_coverage_report_marks_complete_when_all_today_releases_have_drafts(monkeypatch):
    db_path = Path(f"data/.test_draft_conversion_coverage_complete_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    from news_summary import web as web_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 7, 6, 14, 0, tzinfo=LOCAL_TZ)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(web_module, "datetime", FixedDatetime)
    release_id = store.add_press_release(
        PressRelease(
            source_id="mokpo",
            source_name="목포시청 보도자료",
            region="전남",
            title="오늘 원문",
            url="https://example.com/complete",
            content="오늘 초안 변환 완료 점검용 원문입니다.",
            published_at="2026-07-06 10:00",
        )
    )
    assert release_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="초안 제목",
            body="초안 본문입니다.",
            review_note="검수 필요",
            model="gemini-3.5-flash",
        )
    )

    report = _draft_conversion_coverage_report(store)

    assert report["status_level"] == "ok"
    assert report["status_label"] == "정상"
    assert report["today_releases"] == 1
    assert report["today_drafted"] == 1
    assert report["today_pending"] == 0
    assert report["drafted_percent"] == 100
    assert report["pending_sources"] == []


def test_operations_page_shows_draft_conversion_coverage_card(monkeypatch):
    db_path = Path(f"data/.test_operations_draft_conversion_coverage_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary import web as web_module

    monkeypatch.setattr(
        web_module,
        "_draft_conversion_coverage_report",
        lambda store: {
            "status_level": "warning",
            "status_label": "미변환",
            "date": "2026-07-06",
            "today_releases": 4,
            "today_drafted": 3,
            "today_pending": 1,
            "retry_ready_pending": 1,
            "retry_scheduled_pending": 0,
            "next_retry_at": None,
            "drafted_percent": 75,
            "pending_sources": [{"source_id": "suncheon-city", "source_name": "순천시청 보도자료", "count": 1}],
            "latest_pending_at": "2026-07-06 11:00",
            "oldest_pending_at": "2026-07-06 11:00",
            "message": "오늘 수집 원문 중 초안 미변환 1건이 남아 있습니다.",
        },
    )
    app = web_module.create_app()
    app.testing = True
    html = operations_html(app.test_client())

    assert "오늘 초안 변환 커버리지" in html
    assert "3/4" in html
    assert "변환율 75%" in html
    assert "자동 처리 대기 1건" in html
    assert "예약 대기 0건" not in html
    assert "오늘 수집 원문 중 초안 미변환 1건이 남아 있습니다." in html
    assert "순천시청 보도자료 1건" in html
    assert 'href="/press-releases?draft=missing&amp;date=2026-07-06&amp;source=suncheon-city"' in html


def test_operations_page_shows_hidden_pending_source_count(monkeypatch):
    db_path = Path(f"data/.test_operations_pending_source_total_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary import web as web_module

    monkeypatch.setattr(
        web_module,
        "_draft_conversion_coverage_report",
        lambda store: {
            "status_level": "warning",
            "status_label": "미변환",
            "date": "2026-07-06",
            "today_releases": 12,
            "today_drafted": 5,
            "today_pending": 7,
            "retry_ready_pending": 7,
            "retry_ready_label": "자동 처리 대기",
            "retry_scheduled_pending": 0,
            "next_retry_at": None,
            "effective_next_retry_at": None,
            "drafted_percent": 42,
            "pending_sources": [
                {"source_id": f"source-{i}", "source_name": f"기관{i} 보도자료", "count": 1}
                for i in range(5)
            ],
            "pending_source_total": 7,
            "latest_pending_at": None,
            "oldest_pending_at": None,
            "message": "오늘 수집 원문 중 초안 미변환 7건이 남아 있습니다.",
        },
    )
    app = web_module.create_app()
    app.testing = True
    html = operations_html(app.test_client())

    assert "미변환 기관" in html
    assert "기관0 보도자료 1건" in html
    assert "기관4 보도자료 1건" in html
    assert 'href="/press-releases?draft=missing&amp;date=2026-07-06&amp;source=source-0"' in html
    assert "외 2곳" in html


def test_operations_page_hides_zero_ready_retry_counts(monkeypatch):
    db_path = Path(f"data/.test_operations_draft_conversion_scheduled_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary import web as web_module

    monkeypatch.setattr(
        web_module,
        "_draft_conversion_coverage_report",
        lambda store: {
            "status_level": "warning",
            "status_label": "미변환",
            "date": "2026-07-06",
            "today_releases": 4,
            "today_drafted": 3,
            "today_pending": 1,
            "retry_ready_pending": 0,
            "retry_scheduled_pending": 1,
            "next_retry_at": "2026-07-06T06:30:00+00:00",
            "effective_next_retry_at": "2026-07-06T06:30:00+00:00",
            "drafted_percent": 75,
            "pending_sources": [],
            "latest_pending_at": None,
            "oldest_pending_at": None,
            "message": "오늘 수집 원문 중 초안 미변환 1건이 남아 있습니다.",
        },
    )
    app = web_module.create_app()
    app.testing = True
    html = operations_html(app.test_client())

    assert "자동 처리 대기 0건" not in html
    assert "예약 대기 1건" in html
    assert "다음 처리 2026.07.06 15:30" in html


def test_recovery_candidate_report_lists_sources_due_for_recheck(monkeypatch):
    db_path = Path(f"data/.test_recovery_candidate_report_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    source = Source(id="sample-source", name="테스트 기관 보도자료", region="전남", type="html_board")
    store.record_source_collection_status(
        source.id,
        source.name,
        "failed",
        "목록 후보를 찾지 못했습니다",
        failure_stage="사이트 구조 변경",
        failure_reason="목록/본문 선택자 확인 필요",
    )

    monkeypatch.setenv("NEWS_SUMMARY_AUTO_RECOVERY_LIMIT", "3")
    monkeypatch.setattr("news_summary.scheduler.load_sources", lambda config_path: [source])

    report = _recovery_candidate_report(store, Path("unused.yaml"))

    assert report["status_level"] == "warning"
    assert report["status_label"] == "대기"
    assert report["count"] == 1
    assert report["limit"] == 3
    assert report["candidates"][0]["source_name"] == "테스트 기관 보도자료"
    assert report["candidates"][0]["reason_label"] == "실패 재검증"


def test_recovery_candidate_report_handles_disabled_recovery(monkeypatch):
    db_path = Path(f"data/.test_recovery_candidate_report_disabled_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    monkeypatch.setenv("NEWS_SUMMARY_AUTO_RECOVERY_LIMIT", "0")

    report = _recovery_candidate_report(store, Path("unused.yaml"))

    assert report["status_level"] == "ok"
    assert report["status_label"] == "꺼짐"
    assert report["count"] == 0
    assert report["message"] == "자동 복구 후보 재검증이 꺼져 있습니다."


def test_operations_page_shows_recovery_candidate_card(monkeypatch):
    db_path = Path(f"data/.test_operations_recovery_candidates_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary import web as web_module
    from news_summary.web import create_app

    monkeypatch.setattr(
        web_module,
        "_recovery_candidate_report",
        lambda store, config_path: {
            "status_level": "warning",
            "status_label": "대기",
            "count": 1,
            "limit": 5,
            "candidates": [
                {
                    "source_id": "sample-source",
                    "source_name": "전남광주통합특별시 테스트 기관",
                    "region": "전남",
                    "reason": "focused",
                    "reason_label": "이상치 집중 재수집",
                }
            ],
            "message": "다음 자동 유지보수에서 1곳을 우선 재검증합니다.",
        },
    )

    app = create_app()
    app.testing = True
    html = operations_html(app.test_client())

    assert "자동 복구 예정" in html
    assert "다음 자동 유지보수에서 1곳을 우선 재검증합니다." in html
    assert "테스트 기관 · 이상치 집중 재수집" in html
    assert 'href="/sources/sample-source"' in html


def test_operations_page_shows_service_status_summary_card(monkeypatch):
    db_path = Path(f"data/.test_operations_service_status_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary import web as web_module
    from news_summary.web import create_app

    monkeypatch.setattr(
        web_module,
        "_operations_service_status_report",
        lambda store, config_path, auto_status, reports: {
            "status_level": "warning",
            "status_label": "주의",
            "message": "오늘 수집 원문 중 초안 미변환 4건이 남아 있습니다. 외 1건",
            "issues": [
                {
                    "level": "warning",
                    "component": "draft_conversion_coverage",
                    "message": "오늘 수집 원문 중 초안 미변환 4건이 남아 있습니다.",
                    "anchor_id": "ops-draft-conversion",
                    "anchor_href": "/operations?tab=detail#ops-draft-conversion",
                    "card_label": "오늘 초안 변환 커버리지",
                },
                {
                    "level": "warning",
                    "component": "gemini_queue",
                    "message": "Gemini 자동 재처리 대기 원문 2건",
                    "anchor_id": "ops-gemini-retry-queue",
                    "anchor_href": "/operations?tab=collect#ops-gemini-retry-queue",
                    "card_label": "Gemini 재처리 대기열",
                },
            ],
        },
    )

    app = create_app()
    app.testing = True
    html = operations_html(app.test_client())

    assert "서비스 상태 요약" in html
    assert "오늘 수집 원문 중 초안 미변환 4건이 남아 있습니다. 외 1건" in html
    assert '#ops-draft-conversion' in html
    assert '#ops-gemini-retry-queue' in html
    assert "오늘 초안 변환 커버리지" in html
    assert "Gemini 재처리 대기열" in html


def test_operations_page_links_fallback_and_url_discovery_items(monkeypatch):
    db_path = Path(f"data/.test_operations_url_cards_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary import web as web_module
    from news_summary.web import create_app

    monkeypatch.setattr(
        web_module,
        "_fallback_url_report",
        lambda config_path: {
            "prepared_count": 1,
            "total_count": 29,
            "sources": [
                {
                    "source_id": "gangjin",
                    "name": "강진군청 보도자료",
                    "count": 2,
                    "first_url": "https://example.com/gangjin/fallback",
                }
            ],
        },
    )
    monkeypatch.setattr(
        web_module,
        "_url_discovery_report",
        lambda store: {
            "updated_at": "2026-07-10T09:00:00+09:00",
            "discoveries": [
                {
                    "source_id": "gangjin",
                    "source_name": "강진군청 보도자료",
                    "url_count": 3,
                    "preview_urls": [
                        "https://example.com/gangjin/press",
                        "https://example.com/gangjin/news",
                    ],
                    "urls": [
                        "https://example.com/gangjin/press",
                        "https://example.com/gangjin/news",
                        "https://example.com/gangjin/board",
                    ],
                }
            ],
        },
    )

    app = create_app()
    app.testing = True
    html = operations_html(app.test_client())

    assert "대체 URL 준비" in html
    assert 'href="/sources/gangjin"' in html
    assert 'href="https://example.com/gangjin/fallback"' in html
    assert "URL 후보 탐색" in html
    assert 'href="/ops-logs?tab=collector&amp;q=source_id%3Dgangjin"' in html
    assert 'href="https://example.com/gangjin/press"' in html
    assert 'href="https://example.com/gangjin/news"' in html
    assert "후보 3개" in html


def test_operations_page_creates_and_restores_backup(monkeypatch):
    db_path = Path(f"data/.test_operations_backup_{uuid4().hex}.sqlite").resolve()
    backup_dir = Path(f"data/tmp/test_operations_backups_{uuid4().hex}").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_BACKUP_DIR", str(backup_dir))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "1")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    locked_response = client.post("/operations/backup", follow_redirects=True)
    locked_html = locked_response.data.decode("utf-8")

    assert "운영 변경 기능은 관리자 비밀번호 확인 후 사용할 수 있습니다." in locked_html
    assert not list(backup_dir.glob("*.zip"))

    unlock_response = client.post(
        "/operations/write-access/unlock",
        data={"current_password": "secret1234"},
        follow_redirects=True,
    )
    assert "운영 변경 기능 잠금을 해제했습니다." in unlock_response.data.decode("utf-8")

    backup_response = client.post("/operations/backup", follow_redirects=True)
    backup_html = backup_response.data.decode("utf-8")
    backups = sorted(backup_dir.glob("*.zip"))

    assert backup_response.status_code == 200
    assert "백업을 생성했습니다" in backup_html
    assert len(backups) == 1

    backup_name = backups[0].name
    operations_page = operations_html(client)
    assert f"검증 대상 {backup_name}" in operations_page
    assert "SQLite 무결성" in operations_page
    assert "최신 백업 다운로드" in operations_page
    assert "최신 백업 복구 대상 확인" in operations_page
    assert f'value="{backup_name}"' in operations_page
    assert "최근 운영 변경 이력" in operations_page
    assert "백업 생성" in operations_page
    assert backup_name in operations_page

    download_response = client.get(f"/operations/backups/{backup_name}")
    assert download_response.status_code == 200
    assert download_response.headers["Cache-Control"] == "no-store, max-age=0"
    assert download_response.headers["Pragma"] == "no-cache"
    assert download_response.headers["Expires"] == "0"
    assert f"filename={backup_name}" in download_response.headers["Content-Disposition"]

    preview_response = client.post(
        "/operations/restore",
        data={"backup_name": backup_name, "action": "preview"},
        follow_redirects=True,
    )
    preview_html = preview_response.data.decode("utf-8")

    assert "복구 대상:" in preview_html
    assert "data/.test_operations_backup_" in preview_html
    assert "주의: 설정 파일도 덮어씁니다" in preview_html

    blocked_response = client.post(
        "/operations/restore",
        data={"backup_name": backup_name, "action": "restore"},
        follow_redirects=True,
    )
    blocked_html = blocked_response.data.decode("utf-8")

    assert "확인 체크박스" in blocked_html

    config_blocked_response = client.post(
        "/operations/restore",
        data={"backup_name": backup_name, "action": "restore", "confirm_restore": "yes"},
        follow_redirects=True,
    )
    config_blocked_html = config_blocked_response.data.decode("utf-8")

    assert "설정 파일 덮어쓰기 확인 체크박스" in config_blocked_html

    restore_response = client.post(
        "/operations/restore",
        data={
            "backup_name": backup_name,
            "action": "restore",
            "confirm_restore": "yes",
            "confirm_config_restore": "yes",
        },
        follow_redirects=True,
    )
    restore_html = restore_response.data.decode("utf-8")

    assert restore_response.status_code == 200
    assert "백업을 복구했습니다" in restore_html
    assert len(list(backup_dir.glob("*.zip"))) >= 2
    event_types = [row["event_type"] for row in Store(db_path).operation_events(limit=5)]
    assert "backup_restored" in event_types


def test_public_operations_write_access_can_be_locked_again(monkeypatch):
    db_path = Path(f"data/.test_operations_write_lock_{uuid4().hex}.sqlite").resolve()
    backup_dir = Path(f"data/tmp/test_operations_write_lock_{uuid4().hex}").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_BACKUP_DIR", str(backup_dir))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "1")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    operations_page = operations_html(client)
    assert "운영 변경 잠금" in operations_page
    assert "운영 변경 잠금 해제" in operations_page
    assert "disabled>지금 백업 생성</button>" in operations_page

    wrong_unlock = client.post(
        "/operations/write-access/unlock",
        data={"current_password": "wrong"},
        follow_redirects=True,
    )
    assert "관리자 비밀번호가 올바르지 않습니다." in wrong_unlock.data.decode("utf-8")

    right_unlock = client.post(
        "/operations/write-access/unlock",
        data={"current_password": "secret1234"},
        follow_redirects=True,
    )
    assert "운영 변경 기능 잠금을 해제했습니다." in right_unlock.data.decode("utf-8")
    assert "해제됨" in right_unlock.data.decode("utf-8")

    backup_response = client.post("/operations/backup", follow_redirects=True)
    backup_html = backup_response.data.decode("utf-8")
    assert "백업을 생성했습니다" in backup_html
    backup_name = sorted(backup_dir.glob("*.zip"))[0].name

    lock_response = client.post("/operations/write-access/lock", follow_redirects=True)
    assert "운영 변경 기능을 다시 잠갔습니다." in lock_response.data.decode("utf-8")

    download_response = client.get(f"/operations/backups/{backup_name}", follow_redirects=True)
    assert "운영 변경 기능은 관리자 비밀번호 확인 후 사용할 수 있습니다." in download_response.data.decode("utf-8")


def test_operations_write_access_expires_automatically(monkeypatch):
    db_path = Path(f"data/.test_operations_write_expiry_{uuid4().hex}.sqlite").resolve()
    backup_dir = Path(f"data/tmp/test_operations_write_expiry_{uuid4().hex}").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_BACKUP_DIR", str(backup_dir))
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "secret1234")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "1")
    monkeypatch.setenv("NEWS_SUMMARY_OPERATIONS_WRITE_UNLOCK_MINUTES", "5")

    from news_summary.web import OPERATIONS_WRITE_UNLOCKED_AT_KEY, create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    locked_html = operations_html(client)
    assert "5분 동안 사용할 수 있습니다." in locked_html

    unlocked = client.post(
        "/operations/write-access/unlock",
        data={"current_password": "secret1234"},
        follow_redirects=True,
    )
    assert "해제됨" in unlocked.data.decode("utf-8")
    assert "까지 유지됩니다." in unlocked.data.decode("utf-8")

    first_backup = client.post("/operations/backup", follow_redirects=True)
    assert "백업을 생성했습니다" in first_backup.data.decode("utf-8")
    assert len(list(backup_dir.glob("*.zip"))) == 1

    with client.session_transaction() as session_data:
        session_data[OPERATIONS_WRITE_UNLOCKED_AT_KEY] = (
            datetime.now(timezone.utc) - timedelta(minutes=10)
        ).isoformat()

    expired_backup = client.post("/operations/backup", follow_redirects=True)
    expired_html = expired_backup.data.decode("utf-8")

    assert "운영 변경 기능은 관리자 비밀번호 확인 후 사용할 수 있습니다." in expired_html
    assert "잠김" in expired_html
    assert len(list(backup_dir.glob("*.zip"))) == 1


def test_operations_write_access_unlocks_with_operations_password(monkeypatch):
    from werkzeug.security import generate_password_hash

    db_path = Path(f"data/.test_operations_write_opspw_{uuid4().hex}.sqlite").resolve()
    backup_dir = Path(f"data/tmp/test_operations_write_opspw_{uuid4().hex}").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_BACKUP_DIR", str(backup_dir))
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "1")
    monkeypatch.setenv(
        "NEWS_SUMMARY_OPERATIONS_PASSWORD_HASH", generate_password_hash("opspass9999")
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    # 관리자 비밀번호가 없어도 운영 전용 비밀번호가 있으면 잠금 해제 폼이 보인다.
    locked_html = operations_html(client)
    assert "운영 관리 비밀번호 확인 후" in locked_html

    # 운영 전용 비밀번호로 쓰기 작업 잠금을 해제할 수 있다.
    unlocked = client.post(
        "/operations/write-access/unlock",
        data={"current_password": "opspass9999"},
        follow_redirects=True,
    )
    assert "해제됨" in unlocked.data.decode("utf-8")

    created = client.post("/operations/backup", follow_redirects=True)
    assert "백업을 생성했습니다" in created.data.decode("utf-8")
    assert len(list(backup_dir.glob("*.zip"))) == 1


def test_backup_verify_report_refreshes_stale_metadata(monkeypatch):
    db_path = Path(f"data/.test_backup_verify_stale_{uuid4().hex}.sqlite").resolve()
    backup_dir = Path(f"data/tmp/test_backup_verify_stale_{uuid4().hex}").resolve()
    store = Store(db_path)
    store.init_db()

    from news_summary.backup import create_backup
    from news_summary.scheduler import AUTO_BACKUP_VERIFY_STATUS_KEY
    from news_summary.web import _backup_verify_report

    backup_path = create_backup(Path.cwd(), db_path, backup_dir)
    store.set_app_metadata(
        AUTO_BACKUP_VERIFY_STATUS_KEY,
        json.dumps(
            {
                "ok": False,
                "status_label": "백업 없음",
                "message": "검증할 백업 파일이 없습니다.",
                "backup_name": "old-backup.zip",
                "updated_at": "2026-07-08T00:00:00+00:00",
            },
            ensure_ascii=False,
        ),
    )

    report = _backup_verify_report(store, backup_dir)

    assert report["ok"] is True
    assert report["status_label"] == "검증 정상"
    assert report["backup_name"] == backup_path.name
    assert "SQLite 무결성" in str(report["message"])


def test_backup_health_payload_warns_when_latest_backup_is_stale(monkeypatch):
    db_path = Path(f"data/.test_backup_health_stale_{uuid4().hex}.sqlite").resolve()
    backup_dir = Path(f"data/tmp/test_backup_health_stale_{uuid4().hex}").resolve()
    store = Store(db_path)
    store.init_db()

    from news_summary.backup import create_backup

    backup_path = create_backup(Path.cwd(), db_path, backup_dir)
    now = datetime(2026, 7, 10, 9, 0, tzinfo=timezone.utc)
    stale_timestamp = (now - timedelta(hours=31, minutes=5)).timestamp()
    backup_path.touch()

    os.utime(backup_path, (stale_timestamp, stale_timestamp))
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_BACKUP_MAX_AGE_HOURS", "24")

    payload = _backup_health_payload(
        backup_dir,
        {
            "ok": True,
            "status_label": "검증 정상",
            "message": "백업 검증 정상",
            "backup_name": backup_path.name,
        },
        now=now,
    )

    assert payload["backup_status"] == "warning"
    assert payload["backup_label"] == "백업 지연"
    assert payload["backup_age_hours"] == 31
    assert payload["backup_message"] == "최근 DB 백업이 31시간 전입니다. 자동 백업 상태를 확인하세요."


def test_backup_health_payload_warns_when_backup_contains_sensitive_config_keys():
    backup_dir = Path(f"data/tmp/test_backup_health_sensitive_{uuid4().hex}").resolve()
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / "news-express-sensitive.zip"
    backup_path.write_text("placeholder", encoding="utf-8")

    payload = _backup_health_payload(
        backup_dir,
        {
            "ok": True,
            "status_label": "검증 정상",
            "message": "압축과 SQLite 무결성을 확인했습니다.",
            "sensitive_config_keys": ["GEMINI_API_KEY"],
        },
        now=datetime.now(timezone.utc),
    )

    assert payload["backup_status"] == "warning"
    assert payload["backup_label"] == "보안 주의"
    assert payload["backup_sensitive_config_keys"] == ["GEMINI_API_KEY"]


def test_backup_health_payload_reports_env_backup_policy(monkeypatch):
    backup_dir = Path(f"data/tmp/test_backup_health_policy_{uuid4().hex}").resolve()
    backup_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("NEWS_SUMMARY_BACKUP_INCLUDE_ENV", "0")
    payload = _backup_health_payload(
        backup_dir,
        {
            "ok": False,
            "status_label": "백업 없음",
            "message": "검증할 백업 파일이 없습니다.",
            "sensitive_config_keys": [],
        },
        now=datetime.now(timezone.utc),
    )

    assert payload["backup_include_env"] is False
    assert payload["backup_env_policy_label"] == ".env 제외"
    assert ".env 설정 파일을 제외" in payload["backup_env_policy_message"]

    monkeypatch.setenv("NEWS_SUMMARY_BACKUP_INCLUDE_ENV", "1")
    payload = _backup_health_payload(
        backup_dir,
        {
            "ok": False,
            "status_label": "백업 없음",
            "message": "검증할 백업 파일이 없습니다.",
            "sensitive_config_keys": [],
        },
        now=datetime.now(timezone.utc),
    )

    assert payload["backup_include_env"] is True
    assert payload["backup_env_policy_label"] == ".env 포함"


def test_db_health_report_warns_when_backup_dir_is_temporary():
    db_path = Path(f"data/.test_db_health_temp_backup_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    report = _db_health_report(store, Path("/tmp/news-express/backups"))

    assert report["status_level"] == "warning"
    assert report["status_label"] == "백업 필요"
    assert "임시 경로" in str(report["note"])


def test_operations_page_warns_for_temporary_backup_storage(monkeypatch):
    db_path = Path(f"data/.test_operations_temp_backup_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_BACKUP_DIR", "/tmp/news-express/backups")

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    html = operations_html(app.test_client())

    assert "DB 백업" in html
    assert "백업 필요" in html
    assert "임시 경로" in html


def test_gemini_usage_page_is_separate_from_dashboard(monkeypatch):
    db_path = Path(f"data/.test_gemini_usage_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_GEMINI_LITE_UNTIL", "")
    from news_summary.web import create_app

    store = Store(db_path)
    store.init_db()
    press_release_id = store.add_press_release(
        PressRelease(
            source_id="test",
            source_name="테스트",
            region="전남",
            title="Gemini 사용량 테스트",
            url="https://example.com/gemini-usage",
            content="테스트 본문입니다.",
            published_at="2026-05-20",
        )
    )
    assert press_release_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=press_release_id,
            title="Gemini 초안",
            body="본문입니다.",
            review_note="메모",
            model="gemini-3.5-flash:gemini",
        )
    )
    legacy_release_id = store.add_press_release(
        PressRelease(
            source_id="test",
            source_name="테스트",
            region="전남",
            title="Gemini 과거 사용량 테스트",
            url="https://example.com/gemini-usage-legacy",
            content="테스트 본문입니다.",
            published_at="2026-05-20",
        )
    )
    assert legacy_release_id is not None
    store.add_article_draft(
        ArticleDraft(
            press_release_id=legacy_release_id,
            title="Gemini 과거 초안",
            body="본문입니다.",
            review_note="메모",
            model="gemini-3.1-flash-lite:gemini",
        )
    )

    app = create_app()
    app.testing = True
    client = app.test_client()

    response = client.get("/gemini-usage")
    html = response.data.decode("utf-8")

    assert response.status_code == 200
    assert 'class="gemini-usage"' in html
    assert "전체 2회" in html
    assert "현재 사용 모델:" in html
    assert "Gemini Flash 1회" in html
    assert "과거 사용 기록:" not in html
    assert "Gemini Lite 1회" in html
    assert "많이 쓴 모델" not in html
    assert "사용량 초기화" in html
    assert "Google AI Studio 사용량 확인" in html
    assert "운영 로그" not in html

    reset_response = client.post("/gemini-usage/reset", follow_redirects=True)
    reset_html = reset_response.data.decode("utf-8")

    assert reset_response.status_code == 200
    assert "전체 0회" in reset_html
    assert "초기화 시각:" in reset_html
    assert Store(db_path).counts()["drafts"] == 2


def test_recrawl_dashboard_shows_live_progress_and_starts_background_job(monkeypatch):
    db_path = Path(f"data/.test_recrawl_progress_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    from news_summary.web import create_app

    class FakeCollector:
        def __init__(self):
            self.calls = []

        def snapshot(self):
            return AutoCollectorStatus(
                enabled=True,
                running=True,
                progress_current=2,
                progress_total=19,
                progress_source_name="전라남도청 보도자료",
                progress_message="2/19 전라남도청 보도자료 연결 확인 중",
                progress_phase="collecting",
            )

        def run_async_once(self, collect_limit=None, draft_limit=None, label="수동 재수집"):
            self.calls.append((collect_limit, draft_limit, label))
            return True

    collector = FakeCollector()
    app = create_app()
    app.config["AUTO_COLLECTOR"] = collector
    app.testing = True
    client = app.test_client()

    dashboard = client.get("/")
    html = dashboard.data.decode("utf-8")
    assert "2/19" in html
    assert "전라남도청 보도자료" in html
    assert "수집 범위:" not in html
    assert "마지막 자동 수집 아직 없음" not in html
    assert "재수집 건수" not in html
    assert 'name="limit"' not in html
    assert 'class="manual-recrawl"' in html
    assert html.index('class="auto-status"') < html.index("수동 재수집")
    assert "/recrawl/status" in html
    assert "window.setInterval" not in html
    assert "window.setTimeout(poll" in html

    response = client.post("/recrawl", data={"limit": "10"}, follow_redirects=True)
    assert response.status_code == 200
    # 초안 한도는 max(활성 기관 수 × 10, 250)이다. 중계로 넘긴 10곳 비활성화로
    # 활성 18곳 × 10 = 180이 바닥값 250보다 작아져 250이 적용된다.
    assert collector.calls == [(10, 250, "수동 재수집")]

    status = client.get("/recrawl/status").get_json()
    assert status["progress_current"] == 2
    assert status["progress_total"] == 19
    assert "next_run_at" in status
    assert "gemini_cooldown_until" in status


def test_recrawl_status_uses_persisted_auto_collector_snapshot(monkeypatch):
    db_path = Path(f"data/.test_recrawl_persisted_status_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.scheduler import AUTO_COLLECT_STATUS_KEY
    from news_summary.web import create_app

    store = Store(db_path)
    store.init_db()
    # 고정 날짜는 실시간 stale 판정에 걸려 시간이 지나면 깨진다(2026-09 만료) — 지금 기준 상대 시각을 쓴다.
    recent_status_updated_at = (datetime.now(LOCAL_TZ) - timedelta(minutes=3)).isoformat()
    store.set_app_metadata(
        AUTO_COLLECT_STATUS_KEY,
        json.dumps(
            {
                "enabled": True,
                "running": True,
                "active_label": "자동 수집",
                "progress_current": 7,
                "progress_total": 29,
                "progress_message": "7/29 수집 중",
                "progress_source_name": "전남광주통합특별시청 보도자료",
                "progress_phase": "collecting",
                "last_error": None,
                "last_started_at": recent_status_updated_at,
                "last_finished_at": None,
                "last_auto_finished_at": "2026-07-03T04:15:43+00:00",
                "next_run_at": None,
                "run_count": 0,
                "status_updated_at": recent_status_updated_at,
            },
            ensure_ascii=False,
        ),
    )

    class IdleCollector:
        def snapshot(self):
            return AutoCollectorStatus(enabled=True, progress_total=29, progress_message="대기 중")

    app = create_app()
    app.config["AUTO_COLLECTOR"] = IdleCollector()
    app.testing = True
    client = app.test_client()

    status = client.get("/recrawl/status").get_json()

    assert status["running"] is True
    assert status["active_label"] == "자동 수집"
    assert status["progress_current"] == 7
    assert status["progress_message"] == "7/29 수집 중"
    assert status["progress_source_name"] == "통합특별시청 보도자료"


def test_recrawl_status_ignores_stale_running_snapshot(monkeypatch):
    db_path = Path(f"data/.test_recrawl_stale_running_status_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_RUNNING_STALE_MINUTES", "60")

    from news_summary.scheduler import AUTO_COLLECT_STATUS_KEY
    from news_summary.web import create_app

    store = Store(db_path)
    store.init_db()
    old_status_updated_at = (datetime.now(LOCAL_TZ) - timedelta(hours=3)).isoformat()
    store.set_app_metadata(
        AUTO_COLLECT_STATUS_KEY,
        json.dumps(
            {
                "enabled": True,
                "running": True,
                "active_label": "자동 수집",
                "progress_current": 7,
                "progress_total": 29,
                "progress_message": "7/29 수집 중",
                "progress_source_name": "전남광주통합특별시청 보도자료",
                "progress_phase": "collecting",
                "last_error": None,
                "last_started_at": old_status_updated_at,
                "last_finished_at": None,
                "last_auto_finished_at": "2026-07-03T04:15:43+00:00",
                "next_run_at": None,
                "run_count": 0,
                "status_updated_at": old_status_updated_at,
            },
            ensure_ascii=False,
        ),
    )

    class IdleCollector:
        def snapshot(self):
            return AutoCollectorStatus(
                enabled=True,
                running=False,
                progress_total=29,
                progress_message="다음 정각 자동 수집 대기 중",
                next_run_at="2026-07-06T05:00:00+00:00",
            )

    app = create_app()
    app.config["AUTO_COLLECTOR"] = IdleCollector()
    app.testing = True
    client = app.test_client()

    status = client.get("/recrawl/status").get_json()
    html = operations_html(client)
    health = client.get("/healthz").get_json()

    assert status["running"] is False
    assert status["progress_current"] == 0
    assert status["progress_message"] == "이전 실행 상태 만료, 다음 정각 자동 수집 대기 중"
    assert status["stale_running_snapshot"] is True
    assert "오래된 자동 수집 실행 표시 자동 보정" in html
    assert health["auto_collector"] == "enabled"


def test_operations_uses_persisted_next_auto_run_time(monkeypatch):
    db_path = Path(f"data/.test_operations_next_run_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.scheduler import AUTO_COLLECT_STATUS_KEY
    from news_summary.web import create_app

    store = Store(db_path)
    store.init_db()
    store.set_app_metadata(
        AUTO_COLLECT_STATUS_KEY,
        (
            '{"enabled": true, "running": false, "active_label": "", '
            '"progress_current": 0, "progress_total": 29, '
            '"progress_message": "다음 정각 자동 수집 대기 중", "progress_source_name": "", '
            '"progress_phase": "idle", "last_error": null, '
            '"last_started_at": null, "last_finished_at": null, '
            '"last_auto_finished_at": "2026-07-06T04:15:43+00:00", '
            '"next_run_at": "2026-07-06T05:00:00+00:00", '
            '"run_count": 0, "status_updated_at": "2026-07-06T04:39:54+00:00"}'
        ),
    )

    class IdleCollector:
        def snapshot(self):
            return AutoCollectorStatus(enabled=True, progress_total=29, progress_message="대기 중")

    app = create_app()
    app.config["AUTO_COLLECTOR"] = IdleCollector()
    app.testing = True
    client = app.test_client()

    html = operations_html(client)
    health = client.get("/healthz").get_json()

    assert "매시간 정각 실행" in html
    assert "다음 실행 2026.07.06 14:00" in html
    assert "주기 미상" not in html
    assert "다음 실행 일시 미상" not in html
    assert "마지막 자동 수집 2026.07.06 13:15" in html
    assert health["next_run_at"] == "2026-07-06T05:00:00+00:00"


def test_draft_actions_can_advance_to_next_review_item(monkeypatch):
    db_path = Path(f"data/.test_next_review_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    draft_ids = []
    for index in range(2):
        release_id = store.add_press_release(
            PressRelease(
                source_id="gwangju-city",
                source_name="광주광역시청 보도자료",
                region="광주",
                title=f"검수 큐 테스트 {index}",
                url=f"https://example.com/next-review-{index}",
                content="광주시는 새 사업을 추진한다고 밝혔다.",
                published_at="2026-05-20",
            )
        )
        assert release_id is not None
        draft_ids.append(
            store.add_article_draft(
                ArticleDraft(
                    press_release_id=release_id,
                    title=f"검수 큐 초안 {index}",
                    body="첫 문단입니다.\n\n둘째 문단입니다.\n\n셋째 문단입니다.",
                    review_note="메모",
                    model="gemini-3.5-flash:gemini",
                )
            )
        )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    next_response = client.get("/drafts/next", follow_redirects=False)
    assert next_response.headers["Location"].endswith(f"/drafts/{draft_ids[-1]}")

    detail_html = client.get(f"/drafts/{draft_ids[-1]}").data.decode("utf-8")
    assert "다음 검수할 기사" in detail_html
    assert "승인 후 다음" not in detail_html

    response = client.post(
        f"/drafts/{draft_ids[-1]}",
        data={
            "title": "승인할 제목",
            "body": "첫 문단입니다.\n\n둘째 문단입니다.\n\n셋째 문단입니다.",
            "review_note": "확인",
            "status": "needs_review",
            "action": "approved_next",
        },
        follow_redirects=False,
    )

    assert response.headers["Location"].endswith(f"/drafts/{draft_ids[0]}")
    assert Store(db_path).get_draft(draft_ids[-1])["status"] == "approved"


def test_draft_history_records_and_restores_previous_version(monkeypatch):
    db_path = Path(f"data/.test_draft_history_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="gwangju-city",
            source_name="광주광역시청 보도자료",
            region="광주",
            title="이력 테스트 원문",
            url="https://example.com/history-test",
            content="광주시는 새 사업을 추진한다고 밝혔다.",
            published_at="2026-05-20",
        )
    )
    assert release_id is not None
    draft_id = store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="처음 제목",
            body="처음 본문입니다.",
            review_note="처음 메모",
            model="gemini-3.5-flash:gemini",
        )
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    update = client.post(
        f"/drafts/{draft_id}",
        data={
            "title": "수정 제목",
            "body": "수정 본문입니다.",
            "review_note": "수정 메모",
            "status": "needs_review",
        },
        follow_redirects=True,
    )
    html = update.data.decode("utf-8")
    assert "수정 이력" not in html
    history = Store(db_path).draft_history(draft_id)
    assert len(history) == 1

    restore = client.post(
        f"/drafts/{draft_id}/history/{history[0]['id']}/restore",
        follow_redirects=True,
    )

    assert restore.status_code == 200
    restored = Store(db_path).get_draft(draft_id)
    assert restored["title"] == "처음 제목"
    assert len(Store(db_path).draft_history(draft_id)) == 2


def test_export_defaults_to_unexported_and_supports_today_scope(monkeypatch):
    db_path = Path(f"data/.test_export_scopes_{uuid4().hex}.sqlite").resolve()
    export_dir = Path(f"data/tmp/.test_exports_{uuid4().hex}").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_EXPORT_DIR", str(export_dir))
    store = Store(db_path)
    store.init_db()
    draft_ids = []
    for index in range(2):
        release_id = store.add_press_release(
            PressRelease(
                source_id="gwangju-city",
                source_name="광주광역시청 보도자료",
                region="광주",
                title=f"내보내기 테스트 {index}",
                url=f"https://example.com/export-{index}",
                content="광주시는 새 사업을 추진한다고 밝혔다.",
                published_at="2026-05-20",
            )
        )
        assert release_id is not None
        draft_id = store.add_article_draft(
            ArticleDraft(
                press_release_id=release_id,
                title=f"내보내기 초안 {index}",
                body="첫 문단입니다.\n\n둘째 문단입니다.\n\n셋째 문단입니다.",
                review_note="메모",
                model="gemini-3.5-flash:gemini",
            )
        )
        store.update_draft(
            draft_id,
            title=f"내보내기 초안 {index}",
            body="첫 문단입니다.\n\n둘째 문단입니다.\n\n셋째 문단입니다.",
            review_note="메모",
            status="approved",
        )
        draft_ids.append(draft_id)
    store.mark_exported([draft_ids[0]])

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    response = client.post("/export", data={"scope": "unexported"}, follow_redirects=True)
    html = response.data.decode("utf-8")

    assert response.status_code == 200
    assert "미내보내기 승인 기사 1건" in html

    today_response = client.post("/export", data={"scope": "today"}, follow_redirects=True)
    today_html = today_response.data.decode("utf-8")

    assert today_response.status_code == 200
    assert "오늘 승인 기사 2건" in today_html


def test_refine_route_updates_current_draft_with_gemini(monkeypatch):
    db_path = Path(f"data/.test_refine_route_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    store = Store(db_path)
    store.init_db()
    press_release_id = store.add_press_release(
        PressRelease(
            source_id="sinan",
            source_name="신안군청 보도자료",
            region="전남 신안",
            title="교육 프로그램 운영",
            url="https://example.com/refine-test",
            content="신안군 저녁노을미술관이 교육 프로그램을 운영한다.",
            published_at="2026-05-20",
        )
    )
    assert press_release_id is not None
    draft_id = store.add_article_draft(
        ArticleDraft(
            press_release_id=press_release_id,
            title="기존 제목",
            body="기존 본문입니다.\n\n둘째 문단입니다.\n\n셋째 문단입니다.",
            review_note="기존 메모",
            model="gemini-test:gemini",
        )
    )

    def fake_refine(draft, instruction, current_title, current_body, current_review_note):
        assert "신청 방법" in instruction
        assert current_title == "현재 화면 제목"
        return ArticleDraft(
            press_release_id=draft["press_release_id"],
            title="Gemini 재작성 제목",
            body="다듬은 첫 문단입니다.\n\n다듬은 둘째 문단입니다.\n\n다듬은 셋째 문단입니다.",
            review_note="Gemini 재다듬기 완료",
            model="gemini-test:gemini-refine",
        )

    monkeypatch.setattr("news_summary.web.refine_draft_with_gemini", fake_refine)
    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    detail = client.get(f"/drafts/{draft_id}")
    detail_html = detail.data.decode("utf-8")
    assert 'data-refine-url="' in detail_html
    assert 'data-initial-url="' in detail_html
    assert "최초 초안 복원" in detail_html
    assert "제목 간결화" in detail_html
    assert "본문 간결화" in detail_html
    assert "90% 수준으로 분량을 줄여 간결하게 작성해줘." in detail_html
    assert "본문 보강" in detail_html
    assert "다듬는 중..." in detail_html
    assert "현재 원문에서 빠진 핵심 정보가 있으면 보충해서 문장 내용을 110% 로 더 풍부하게 다듬어줘. 단, 원문에 없는 사실은 추가하지 말고 문단 형식은 유지해줘." in detail_html
    assert "3문단 재정리" not in detail_html
    assert "신청 정보 중심" not in detail_html
    assert 'data-refine-instruction="대상, 비용' not in detail_html

    response = client.post(
        f"/drafts/{draft_id}/refine",
        data={
            "title": "현재 화면 제목",
            "body": "현재 화면 본문",
            "review_note": "현재 화면 메모",
            "status": "needs_review",
            "refine_instruction": "",
            "preset_instruction": "신청 방법 중심으로 다듬기",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    updated = store.get_draft(draft_id)
    assert updated["title"] == "Gemini 재작성 제목"
    assert updated["model"] == "gemini-test:gemini-refine"


def test_refine_route_reports_gemini_cooldown_without_calling_api(monkeypatch):
    db_path = Path(f"data/.test_refine_cooldown_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    store = Store(db_path)
    store.init_db()
    press_release_id = store.add_press_release(
        PressRelease(
            source_id="sinan",
            source_name="신안군청 보도자료",
            region="전남 신안",
            title="교육 프로그램 운영",
            url="https://example.com/refine-cooldown-test",
            content="신안군 저녁노을미술관이 교육 프로그램을 운영한다.",
            published_at="2026-05-20",
        )
    )
    assert press_release_id is not None
    draft_id = store.add_article_draft(
        ArticleDraft(
            press_release_id=press_release_id,
            title="기존 제목",
            body="기존 본문입니다.\n\n둘째 문단입니다.\n\n셋째 문단입니다.",
            review_note="기존 메모",
            model="gemini-test:gemini",
        )
    )
    cooldown_until = datetime.now(LOCAL_TZ) + timedelta(minutes=20)
    store.set_app_metadata("gemini_cooldown_until", cooldown_until.isoformat())

    calls = []

    def fail_refine(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("Gemini refine should not run during cooldown")

    monkeypatch.setattr("news_summary.web.refine_draft_with_gemini", fail_refine)
    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    detail_html = client.get(f"/drafts/{draft_id}").data.decode("utf-8")
    assert "Gemini 처리 재개 대기:" in detail_html
    assert "수동 다듬기를 기다립니다." in detail_html
    assert 'data-gemini-cooldown-until="' in detail_html

    response = client.post(
        f"/drafts/{draft_id}/refine",
        data={
            "title": "수정 중 제목",
            "body": "수정 중 본문",
            "review_note": "수정 중 메모",
            "status": "needs_review",
            "refine_instruction": "",
            "preset_instruction": "",
        },
        follow_redirects=True,
    )
    html = response.data.decode("utf-8")

    assert response.status_code == 200
    assert "Gemini 처리 재개 대기:" in html
    assert "수동 다듬기를 기다립니다." in html
    assert calls == []
    assert Store(db_path).get_draft(draft_id)["title"] == "기존 제목"


def test_restore_initial_draft_route_returns_first_gemini_version(monkeypatch):
    db_path = Path(f"data/.test_restore_initial_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    store = Store(db_path)
    store.init_db()
    press_release_id = store.add_press_release(
        PressRelease(
            source_id="sinan",
            source_name="신안군청 보도자료",
            region="전남 신안",
            title="교육 프로그램 운영",
            url="https://example.com/restore-test",
            content="신안군 저녁노을미술관이 교육 프로그램을 운영한다.",
            published_at="2026-05-20",
        )
    )
    assert press_release_id is not None
    draft_id = store.add_article_draft(
        ArticleDraft(
            press_release_id=press_release_id,
            title="처음 제목",
            body="처음 첫 문단입니다.\n\n처음 둘째 문단입니다.\n\n처음 셋째 문단입니다.",
            review_note="처음 메모",
            model="gemini-test:gemini",
        )
    )
    store.update_draft(
        draft_id=draft_id,
        title="수정 제목",
        body="수정 본문",
        review_note="수정 메모",
        status="needs_review",
        model="gemini-test:gemini-refine",
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    response = client.post(
        f"/drafts/{draft_id}/restore-initial",
        data={"status": "needs_review"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    restored = store.get_draft(draft_id)
    assert restored["title"] == "처음 제목"
    assert restored["body"].startswith("처음 첫 문단")
    assert restored["review_note"] == "처음 메모"
    assert restored["model"] == "gemini-test:gemini"


def test_robots_txt_is_served_without_login(monkeypatch):
    """robots.txt가 인증 뒤에 있으면 크롤러는 규칙을 못 읽고 전부 긁어 간다.

    2026-08-10 프로덕션 실측에서 /robots.txt가 /login?next=/robots.txt 로 302를
    주고 있었다. 이 서비스는 0.5 CPU · 512MB이고 DB 전송량이 이미 무료 한도를
    넘긴 상태라, 크롤 제한이 없는 것이 실제 비용이 된다.
    """
    db_path = Path(f"data/.test_robots_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    # conftest가 인증을 꺼 두므로 이 테스트에서만 되살린다 — 안 그러면
    # "인증이 없어서 열렸다"가 되어 검증이 헛돈다.
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_REQUIRED", "1")
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "pw-for-test")

    from news_summary.web import create_app

    app = create_app()
    app.testing = False
    client = app.test_client()

    # 인증이 실제로 켜졌는지 먼저 확인한다(이게 아니면 아래 단언이 무의미하다).
    # 운영 tier(/operations·/writing-settings 등)는 인증이 꺼져 있어도
    # /operations/login으로 302라("...login" 포함) 인증 ON을 구별하지 못한다.
    # 인증이 켜졌을 때만 /login으로 튕기고 꺼지면 공개(200)인 /drafts로 확인한다.
    guard = client.get("/drafts", follow_redirects=False)
    assert guard.status_code == 302 and "/login" in guard.headers["Location"]

    response = client.get("/robots.txt", follow_redirects=False)

    assert response.status_code == 200, "robots.txt가 로그인으로 넘어가면 안 된다"
    assert response.mimetype == "text/plain"
    body = response.get_data(as_text=True)
    assert "User-agent: *" in body


def test_robots_txt_closes_heavy_pages_but_keeps_card_news_open(monkeypatch):
    """카드뉴스는 카톡·밴드 확산이 목적이라 열어 두고, 무거운 운영 화면만 닫는다."""
    db_path = Path(f"data/.test_robots_rules_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    body = app.test_client().get("/robots.txt").get_data(as_text=True)

    assert "Allow: /card-news" in body, "카드뉴스를 막으면 링크 미리보기가 죽는다"
    for path in ("/drafts", "/press-releases", "/search", "/operations"):
        assert f"Disallow: {path}" in body, f"{path}가 크롤에 열려 있다"
    # ?q= 는 아무 값이나 받아 200을 돌려준다 — 서로 다른 URL이 무한히 생긴다.
    assert "Disallow: /*?" in body


def test_admin_setup_cannot_be_rerun_anonymously_once_a_password_exists(monkeypatch):
    """비번이 이미 있으면 익명 재-POST로 갈아치울 수 없어야 한다.

    `/admin/setup`은 AUTH_EXEMPT_ENDPOINTS라 앞단 방어가 없고, 라우트 안의
    가드 한 줄이 전부다. 그 줄을 지우면 **누구나 익명 POST 한 번으로 운영
    중인 사이트의 관리자 비밀번호를 갈아치울 수 있는데**, 지금까지 그것을
    잡는 테스트가 없었다(2026-08-10 감사에서 적발 — 기존 테스트 3개는 전부
    비번이 없는 부트스트랩 방향만 본다).
    """
    from news_summary.auth import set_admin_password, verify_admin_password

    db_path = Path(f"data/.test_setup_rerun_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_REQUIRED", "1")
    monkeypatch.delenv("NEWS_SUMMARY_ADMIN_PASSWORD", raising=False)

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    store = Store(db_path)
    store.init_db()
    set_admin_password(store, "원래비번1234")

    # 세션을 물려받지 않은 완전한 익명 클라이언트로 다시 설정을 시도한다.
    response = app.test_client().post(
        "/admin/setup",
        data={"password": "공격자비번9999", "confirm_password": "공격자비번9999"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert "/login" in response.headers["Location"]
    # 리다이렉트만 보면 부족하다 — 비번이 실제로 안 바뀌었는지가 핵심이다.
    assert verify_admin_password(store, "원래비번1234"), "원래 비밀번호가 무효가 됐다"
    assert not verify_admin_password(store, "공격자비번9999"), "익명 재설정이 통과했다"


def test_attention_count_still_flags_a_body_that_repeats_the_title(monkeypatch):
    """본문을 앞부분만 가져오도록 줄였다 — 그래도 '형식 확인'을 놓치면 안 된다.

    이 질의는 숫자 하나를 세려고 도는데 종전에는 대기 초안 본문을 통째로 옮겼다
    (행당 4KB 남짓 × 수백 건, 공개 첫 화면이 매 요청마다). review_flags가 본문을
    쓰는 곳은 맨 앞이 제목으로 시작하는지 한 줄뿐이라 앞 400자면 충분하다.
    """
    from news_summary.web import _attention_count_for_dashboard

    db_path = Path(f"data/.test_attention_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()

    title = "담양군, 폭염 취약 현장 점검"
    long_tail = "뒤에 붙는 긴 본문입니다. " * 200  # 본문 상한을 넘길 만큼 길게
    cases = [
        # (본문, 주의 표시가 떠야 하나)
        (f"{title} 관련 내용입니다.\n\n{long_tail}", True),  # 제목으로 시작 → 형식 확인
        (f"\n\n  {title} 로 시작합니다.\n\n{long_tail}", True),  # 선행 공백이 있어도
        (f"담양군이 현장을 점검했습니다.\n\n{long_tail}", False),  # 정상
    ]
    for index, (body, _) in enumerate(cases):
        release_id = store.add_press_release(
            PressRelease(
                source_id="damyang-county",
                source_name="담양군청 보도자료",
                region="전남 담양",
                title=f"{title} {index}",
                url=f"https://example.com/{uuid4().hex}",
                content="원문입니다.",
                published_at="2026-08-09",
                assets=[],
            )
        )
        store.add_article_draft(
            ArticleDraft(
                press_release_id=release_id,
                title=title,
                body=body,
                review_note="",
                model="gemini-3.5-flash",
            )
        )

    count = _attention_count_for_dashboard(store, None, set())

    assert count == sum(1 for _, flagged in cases if flagged), (
        "본문을 잘라 가져오면서 형식 확인 판정이 달라졌다"
    )


def test_preview_falls_back_instead_of_decoding_a_pixel_bomb():
    """바이트 상한은 여기서 아무 방어도 못 한다 — PNG 압축률에 한계가 없다.

    평면 스캔 공고는 **0.1MB 파일이 36MP로 펼쳐진다.** 실측(2026-08-11)에서 그 한
    장이 피크 614.7MB였고 컨테이너는 512MB다. 걸리면 원본을 그대로 돌려준다 —
    평면 PNG는 원본 자체가 작아서 손해가 없다.
    """
    from PIL import Image, ImageDraw

    from news_summary.web import _downscale_preview_image

    canvas = Image.new("RGB", (6000, 6000), (255, 255, 255))
    draw = ImageDraw.Draw(canvas)
    for offset in range(0, 6000, 120):
        draw.rectangle([0, offset, 6000, offset + 60], fill=(30, 80, 160))
    buffer = io.BytesIO()
    canvas.save(buffer, format="PNG", compress_level=9)
    canvas.close()
    original = buffer.getvalue()

    content_type, content = _downscale_preview_image("image/png", original)

    assert content is original, "화소 폭탄을 펼쳤다"
    assert content_type == "image/png"


def test_preview_flattens_transparency_onto_white_after_downscaling():
    """알파 합성을 축소 뒤로 옮겼다 — 투명 배경이 검게 나오면 안 된다."""
    from PIL import Image

    from news_summary.web import _downscale_preview_image

    canvas = Image.new("RGBA", (1200, 1200), (0, 0, 0, 0))  # 전부 투명
    canvas.paste((200, 30, 30, 255), (400, 400, 800, 800))  # 가운데만 빨강
    buffer = io.BytesIO()
    canvas.save(buffer, format="PNG")
    canvas.close()

    content_type, content = _downscale_preview_image("image/png", buffer.getvalue())

    assert content_type == "image/jpeg"
    result = Image.open(io.BytesIO(content)).convert("RGB")
    corner = result.getpixel((2, 2))
    middle = result.getpixel((result.width // 2, result.height // 2))
    result.close()
    assert min(corner) > 230, f"투명 배경이 흰색으로 안 깔렸다: {corner}"
    assert middle[0] > middle[1] and middle[0] > middle[2], f"가운데 색이 사라졌다: {middle}"


def _concrete_path(rule) -> str:
    """`<int:draft_id>` 같은 자리를 채워 실제로 요청할 수 있는 경로를 만든다."""
    values = {}
    for argument in rule.arguments:
        converter = rule._converters.get(argument)
        values[argument] = 1 if converter.__class__.__name__ == "IntegerConverter" else "x"
    return rule.build(values, append_unknown=False)[1]


def _auth_enabled_client(monkeypatch, name: str):
    db_path = Path(f"data/.test_{name}_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_REQUIRED", "1")
    monkeypatch.setenv("NEWS_SUMMARY_ADMIN_PASSWORD", "pw-for-test")
    # CSRF가 켜져 있으면 토큰 없는 POST가 인증 검사 **앞에서** 400으로 끊겨,
    # 인증을 통째로 지워도 통과하는 헛도는 테스트가 된다(2026-08-11 재현).
    monkeypatch.setenv("NEWS_SUMMARY_CSRF_DISABLED", "1")

    from news_summary.web import create_app

    app = create_app()
    app.testing = False
    return app, app.test_client()


def test_every_state_changing_route_requires_login(monkeypatch):
    """새 POST 라우트가 기본값으로 무보호가 되는 것을 막는다.

    라우트를 하나씩 세는 대신 url_map을 돌아 **앞으로 추가될 것까지** 덮는다.
    2026-08-11 감사 시점에 로그인 요구가 검증되지 않던 POST가 11개였다.
    """
    from news_summary.web import AUTH_EXEMPT_ENDPOINTS, OPERATIONS_ACCESS_ENDPOINTS

    app, client = _auth_enabled_client(monkeypatch, "post_guard")

    checked = 0
    for rule in app.url_map.iter_rules():
        endpoint = rule.endpoint
        if endpoint == "static" or "POST" not in rule.methods:
            continue
        if endpoint in AUTH_EXEMPT_ENDPOINTS or endpoint in OPERATIONS_ACCESS_ENDPOINTS:
            continue
        response = client.post(_concrete_path(rule), follow_redirects=False)
        assert response.status_code == 302, f"{endpoint}가 로그인을 요구하지 않는다"
        assert "/login" in response.headers["Location"], f"{endpoint}가 로그인으로 안 보낸다"
        checked += 1

    # 기준선은 11이다 — 2026-08-18에 update_writing_settings·reset_gemini_usage·
    # collect·recrawl 네 POST를 운영 tier로 옮겨(운영 비밀번호로 보호) 이 루프의
    # 대상에서 빠졌다. 네 라우트는 test_every_operations_route_needs_more_than_admin_login이
    # 대신 덮는다.
    assert checked >= 11, f"검사한 POST가 {checked}개뿐이다 — 라우트 수집이 깨졌다"


def test_auth_exempt_list_is_exactly_what_we_intend():
    """면제 목록은 **눈으로 승인한 것만** 들어 있어야 한다.

    위 메타테스트는 라우트를 돌며 검사하므로, 누가 엔드포인트를 면제 목록에
    넣어 버리면 검사 대상에서 빠져 조용히 통과한다(2026-08-11 실증: 개수
    단언에만 걸렸다). 목록 자체를 못박아 두면 추가가 바로 드러난다.
    """
    from news_summary.web import AUTH_EXEMPT_ENDPOINTS

    assert AUTH_EXEMPT_ENDPOINTS == {
        "favicon",  # 204만 돌려준다
        "healthz",  # 감시가 로그인 없이 읽어야 한다
        "login",
        "logout",
        "admin_setup",  # 부트스트랩용 — 재실행 방어는 라우트 안에 있다
        "operations_login",
        "robots_txt",  # 인증 뒤에 있으면 크롤러가 규칙을 못 읽는다
        "static",
    }, "인증 면제 목록이 바뀌었다 — 의도한 변경인지 확인하고 이 목록도 함께 고칠 것"


def test_every_operations_route_needs_more_than_admin_login(monkeypatch):
    """운영 관리는 **관리자 로그인만으로는** 못 들어간다 — 전용 비밀번호가 따로 있다.

    익명으로 찌르면 관리자 로그인에서 먼저 걸려 게이트 자체를 검증하지 못한다.
    로그인한 상태로 확인해야 두 번째 층이 실제로 사는지 알 수 있다.
    """
    from werkzeug.security import generate_password_hash

    from news_summary.web import OPERATIONS_ACCESS_ENDPOINTS

    monkeypatch.setenv(
        "NEWS_SUMMARY_OPERATIONS_PASSWORD_HASH", generate_password_hash("opspass9999")
    )
    monkeypatch.setenv("NEWS_SUMMARY_TEST_OPERATIONS_AUTH", "1")
    app, client = _auth_enabled_client(monkeypatch, "ops_guard")
    client.post("/login", data={"password": "pw-for-test"})
    # 로그인이 실제로 됐는지 먼저 확인한다 — 아니면 아래가 헛돈다. 기준 페이지는
    # 관리자 로그인만으로 열리고 운영 tier가 아닌 /drafts를 쓴다(/writing-settings는
    # 2026-08-18에 운영 tier로 옮겨져 더 이상 이 검증의 기준이 될 수 없다).
    assert client.get("/drafts", follow_redirects=False).status_code == 200

    checked = 0
    for rule in app.url_map.iter_rules():
        if rule.endpoint not in OPERATIONS_ACCESS_ENDPOINTS:
            continue
        method = "POST" if "POST" in rule.methods else "GET"
        response = client.open(_concrete_path(rule), method=method, follow_redirects=False)
        assert response.status_code == 302, f"{rule.endpoint}가 관리자 로그인만으로 열렸다"
        assert "/operations/login" in response.headers["Location"], (
            f"{rule.endpoint}가 운영 게이트로 안 보낸다: {response.headers['Location']}"
        )
        checked += 1

    assert checked >= 9, f"검사한 운영 라우트가 {checked}개뿐이다"


def test_public_read_endpoints_stay_open_when_auth_is_on(monkeypatch):
    """공개 읽기가 조용히 닫히면 주민 화면과 카톡 미리보기가 죽는다.

    특히 `card_news_image`가 집합에서 빠지면 카드 PNG가 /login으로 302되어
    **링크 미리보기가 사라진다** — 화면은 멀쩡해 보이고 아무도 못 잡는다.
    """
    from news_summary.web import PUBLIC_READ_ENDPOINTS

    app, client = _auth_enabled_client(monkeypatch, "public_read")

    checked = 0
    for rule in app.url_map.iter_rules():
        if rule.endpoint not in PUBLIC_READ_ENDPOINTS or "GET" not in rule.methods:
            continue
        response = client.get(_concrete_path(rule), follow_redirects=False)
        # 데이터가 없어 404·400이 나는 것은 상관없다. **로그인으로 튕기면** 안 된다.
        if response.status_code == 302:
            assert "/login" not in response.headers["Location"], (
                f"{rule.endpoint}가 로그인으로 튕긴다 — 공개 경로가 닫혔다"
            )
        checked += 1

    assert "card_news_image" in PUBLIC_READ_ENDPOINTS, "카드 이미지가 공개에서 빠졌다"
    # 편집 목록(/drafts·/press-releases)은 2026-08-12에 공개에서 뺐다(상세는 유지) —
    # 그래서 공개 읽기 라우트 수가 12 → 10으로 줄었다. 여기가 크게 줄면 주민 경로가
    # 닫힌 것이니 최소선을 지킨다.
    assert checked >= 7, f"검사한 공개 읽기 라우트가 {checked}개뿐이다 — 공개가 과도하게 닫혔다"


def test_editorial_pages_require_login_after_egress_fix(monkeypatch):
    """편집 페이지를 무인증으로 열어 두니 봇·프로브가 매 요청마다 DB를 당겨
    Supabase egress를 키웠고, 초안이 외부에 그대로 노출됐다(2026-08-12 사건).

    이제 /drafts·/press-releases는 로그인으로 가고, 루트 /는 익명이면 **DB를
    건드리지 않고** 주민용 /card-news로 간다.
    """
    app, client = _auth_enabled_client(monkeypatch, "editorial_gate")

    for path in ("/drafts", "/press-releases"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 302, f"{path}가 무인증으로 열려 있다"
        assert "/login" in response.headers["Location"], f"{path}가 로그인으로 가지 않는다"

    # 첫 화면 /는 로그인 여부와 무관하게 기사 초안 대시보드를 보여 준다(2026-08-12 지시).
    root = client.get("/", follow_redirects=False)
    assert root.status_code == 200, "첫 화면이 대시보드를 보여 주지 않는다"

    # 상세는 공개로 남아야 한다 — 주민이 카드뉴스의 "기사 전문 보기"로 전문을 읽는 경로다.
    # 여기를 게이트하면 화면은 멀쩡해 보이는데 주민이 링크를 눌러도 로그인 벽에 막힌다.
    from news_summary.web import PUBLIC_READ_ENDPOINTS

    assert "draft_detail" in PUBLIC_READ_ENDPOINTS, "기사 전문(draft_detail)이 닫혀 주민이 못 본다"
    assert "press_release_detail" in PUBLIC_READ_ENDPOINTS, "원문(press_release_detail)이 닫혔다"


def test_asset_download_is_bounded_and_releases_its_slot(monkeypatch, tmp_path):
    """익명으로 열린 경로가 25MB를 통째로 메모리에 담는다 — 동시 실행을 묶는다.

    threads 8 x (내려받는 동안 순간 2벌) = 400MB로 512MB를 넘긴다. 자리가 없으면
    기다리지 않고(스레드가 물리면 다른 화면까지 느려진다) 잠시 뒤 다시 받게 한다.
    """
    from news_summary import web as web_module

    db_path = Path(f"data/.test_asset_slot_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="damyang-county",
            source_name="담양군청 보도자료",
            region="전남 담양",
            title="첨부 있는 기사",
            url=f"https://example.com/{uuid4().hex}",
            content="본문",
            published_at="2026-08-09",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/photo.jpg",
                    title="첨부",
                    filename="photo.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    asset_id = store.press_release_assets(release_id)[0]["id"]

    downloads = {"count": 0}
    monkeypatch.setattr(
        web_module,
        "_download_asset_content_from_url",
        lambda url, asset, **kwargs: (downloads.__setitem__("count", downloads["count"] + 1), ("image/jpeg", b"x" * 64))[1],
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    # 자리가 전부 차 있으면 내려받지 않고 안내로 돌려보낸다.
    held = [web_module._asset_fetch_slot.acquire(blocking=False) for _ in range(3)]
    try:
        assert all(held)
        blocked = client.get(f"/press-releases/assets/{asset_id}/download", follow_redirects=False)
        assert blocked.status_code == 302
        assert downloads["count"] == 0, "자리가 없는데 내려받았다"
    finally:
        for _ in held:
            web_module._asset_fetch_slot.release()

    # 자리를 놓아 준 뒤에는 정상으로 받아진다.
    ok = client.get(f"/press-releases/assets/{asset_id}/download")
    assert ok.status_code == 200
    assert downloads["count"] == 1
    assert web_module._asset_fetch_slot.acquire(blocking=False), "성공 뒤 자리가 잠긴 채 남았다"
    web_module._asset_fetch_slot.release()


def test_asset_download_slot_is_released_when_the_source_fails(monkeypatch):
    """실패해도 자리를 놓아야 한다 — 새면 그 뒤로 아무도 첨부를 못 받는다."""
    import httpx as httpx_module

    from news_summary import web as web_module

    db_path = Path(f"data/.test_asset_slot_fail_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    release_id = store.add_press_release(
        PressRelease(
            source_id="damyang-county",
            source_name="담양군청 보도자료",
            region="전남 담양",
            title="첨부 있는 기사",
            url=f"https://example.com/{uuid4().hex}",
            content="본문",
            published_at="2026-08-09",
            assets=[
                PressReleaseAsset(
                    url="https://example.com/photo.jpg",
                    title="첨부",
                    filename="photo.jpg",
                    content_type="image/jpeg",
                    asset_type="image",
                    is_image=True,
                )
            ],
        )
    )
    asset_id = store.press_release_assets(release_id)[0]["id"]
    monkeypatch.setattr(
        web_module,
        "_download_asset_content_from_url",
        lambda url, asset, **kwargs: (_ for _ in ()).throw(httpx_module.ConnectError("원문 서버 접속 실패")),
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    response = client.get(f"/press-releases/assets/{asset_id}/download", follow_redirects=False)

    assert response.status_code == 302
    assert web_module._asset_fetch_slot.acquire(blocking=False), "실패 뒤 자리가 잠긴 채 남았다"
    web_module._asset_fetch_slot.release()


def test_preview_downscales_palette_images_smoothly(monkeypatch):
    """Pillow의 resize는 모드가 "P"나 "1"이면 요청 필터를 무시하고 NEAREST를 쓴다.

    축소를 알파 합성 앞으로 옮기면서 팔레트 이미지가 그 경로에 걸렸다 — 실측
    (2026-08-11): 사선 줄무늬 PNG-8의 고유색이 81 → **2**로 떨어졌다. 지자체
    공고 스캔이 이 부류라 계단현상이 그대로 남는다.
    """
    import random

    from PIL import Image, ImageDraw

    from news_summary.web import _downscale_preview_image

    random.seed(7)
    canvas = Image.new("RGB", (3000, 3000), (250, 250, 248))
    draw = ImageDraw.Draw(canvas)
    for offset in range(0, 3000, 5):
        draw.line([(0, offset), (3000, offset + 40)], fill=(30, 70, 150), width=2)
    for _ in range(2000):
        x, y = random.randrange(3000), random.randrange(3000)
        draw.rectangle([x, y, x + random.randrange(4, 30), y + random.randrange(4, 14)], fill=(40, 40, 40))
    palette = canvas.convert("P", palette=Image.ADAPTIVE, colors=64)
    canvas.close()
    buffer = io.BytesIO()
    palette.save(buffer, format="PNG", optimize=True)
    palette.close()

    content_type, content = _downscale_preview_image("image/png", buffer.getvalue())

    assert content_type == "image/jpeg", "축소가 일어나지 않았다 — 표본이 잘못됐다"
    result = Image.open(io.BytesIO(content)).convert("RGB")
    colors = len(result.getcolors(maxcolors=1_000_000) or [])
    result.close()
    # NEAREST면 원본 팔레트 수(64) 언저리에 머문다. 부드럽게 줄면 중간색이 쏟아진다.
    assert colors > 1000, f"팔레트 이미지가 NEAREST로 줄었다(고유색 {colors})"


def test_robots_txt_neither_opens_a_db_scope_nor_logs_a_visit():
    """크롤러가 가장 자주 치는 URL이고, 이 라우트의 목적이 DB 부하 감축이다.

    면제 집합이 셋인데 하나에만 넣어 두면 나머지 둘에서 조용히 비용이 난다 —
    요청마다 연결 스코프를 열고 `visitor_access_logs`에 INSERT가 하나씩 생긴다.
    """
    from news_summary.web import (
        AUTH_EXEMPT_ENDPOINTS,
        CONNECTION_SCOPE_EXEMPT_ENDPOINTS,
        _should_record_visitor_access,
    )

    assert "robots_txt" in AUTH_EXEMPT_ENDPOINTS
    assert "robots_txt" in CONNECTION_SCOPE_EXEMPT_ENDPOINTS, "요청마다 DB 연결을 연다"
    assert _should_record_visitor_access("robots_txt", "GET") is False, "봇 히트가 방문 통계를 오염시킨다"


def test_operations_action_invalidates_the_diagnostics_cache(monkeypatch):
    """캐시가 **이제 실제로 맞으므로** 무효화가 빠지면 조용히 낡은 화면이 나간다.

    2026-08-11 이전에는 캐시 키에 로그 파일 서명이 들어 있어 한 번도 안 맞았다 —
    그래서 무효화가 빠져도 아무 일이 없었고, 그것을 지키는 테스트도 없었다.
    이제는 운영자가 조작하고 그 결과를 최대 20초간 못 보는 일이 생길 수 있다.
    """
    db_path = Path(f"data/.test_ops_cache_invalidate_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_OPERATIONS_REPORT_CACHE_SECONDS", "60")

    from news_summary import web as web_module

    web_module._clear_operations_report_cache()
    calls: list[str] = []

    monkeypatch.setattr(
        web_module,
        "_deployment_version_report",
        lambda: calls.append("x")
        or {
            "status_label": "최신 배포",
            "status_level": "ok",
            "running_commit": "abc1234",
            "latest_commit": "abc1234",
            "repo": "seunghooda-dev/news-express",
            "branch": "codex/news-express",
            "auto_deploy_label": "커밋 시 자동 배포",
            "auto_deploy_trigger": "commit",
            "auto_deploy_level": "ok",
        },
    )
    monkeypatch.setattr(
        web_module,
        "_cloudflare_quick_tunnel_status",
        lambda: {"running": False, "public_url": "", "log_path": "", "updated_at": None, "label": "터널 미감지"},
    )

    app = web_module.create_app()
    app.testing = True
    client = app.test_client()
    # 운영 변경은 비밀번호 확인 뒤에만 열린다 — 안 열면 POST가 302로 튕겨
    # **조작 자체가 일어나지 않고**, 무효화가 안 되는 것이 정상이 되어 버린다.
    from datetime import datetime, timezone

    from news_summary.auth import set_admin_password
    from news_summary.storage import Store as _Store

    admin_store = _Store(db_path)
    admin_store.init_db()
    set_admin_password(admin_store, "opspass1234")
    # 비밀번호를 설정하면 인증이 켜진다 — 로그인하지 않으면 /operations가 튕긴다.
    client.post("/login", data={"password": "opspass1234"})
    with client.session_transaction() as session:
        session[web_module.OPERATIONS_WRITE_UNLOCKED_KEY] = True
        session[web_module.OPERATIONS_WRITE_UNLOCKED_AT_KEY] = datetime.now(timezone.utc).isoformat()

    client.get("/operations")
    client.get("/operations")
    assert calls == ["x"], "캐시가 안 맞고 있다 — 이 테스트의 전제가 깨졌다"

    # 운영 조작 하나를 실제로 수행한다 — 프록시 방문 기록 정리는 자동 수집
    # 컨트롤러가 없어도 끝까지 도는 경로다(auto-collect는 테스트 앱에 컨트롤러가
    # 없어 "준비되지 않았습니다" 분기로 빠져 조작 자체가 일어나지 않는다).
    done = client.post("/operations/visitor-logs/proxy-cleanup", follow_redirects=False)
    assert done.status_code == 302, "조작이 수행되지 않았다"
    location = done.headers.get("Location", "")
    assert "/admin/setup" not in location and "tab=backup" not in location, (
        f"조작이 권한에서 튕겼다({location}) — 이 테스트는 무효화를 검증하지 못한다"
    )
    client.get("/operations")

    assert len(calls) == 2, "조작 뒤에도 옛 리포트를 그대로 내줬다 — 무효화가 빠졌다"


def test_every_session_dependent_page_forbids_shared_caching():
    """같은 URL이 익명에게는 로그인으로 튕기고 관리자에게만 내용을 준다.

    공유 캐시가 그 응답을 저장하면 뒤이은 익명 요청에 그대로 내준다. 이 프로젝트는
    Cloudflare 터널을 쓴 이력이 있어 가정이 아니다 — 2026-08-11에 카드 이미지에서
    같은 문제를 고쳤고, 전수로 훑어 넷을 더 찾았다(`card_news_manage`는 발행 전
    문안을, `export_visitor_logs`는 방문 기록 IP를 담는다).

    라우트를 하나씩 세는 대신 `url_map`을 돌아 **앞으로 추가될 것까지** 덮는다.
    """
    from news_summary.web import (
        AUTH_EXEMPT_ENDPOINTS,
        NO_STORE_ENDPOINTS,
        OPERATIONS_ACCESS_ENDPOINTS,
        PUBLIC_READ_ENDPOINTS,
        create_app,
    )

    app = create_app()
    missing: list[str] = []
    checked = 0
    for rule in app.url_map.iter_rules():
        endpoint = rule.endpoint
        if endpoint == "static" or "GET" not in rule.methods:
            continue
        if endpoint in AUTH_EXEMPT_ENDPOINTS or endpoint in PUBLIC_READ_ENDPOINTS:
            continue
        # 남는 것은 로그인 전용과 운영 게이트 — 둘 다 세션에 따라 달라진다.
        checked += 1
        if endpoint not in NO_STORE_ENDPOINTS:
            missing.append(endpoint)

    assert checked >= 8, f"검사한 라우트가 {checked}개뿐이다 — 수집이 깨졌다"
    assert not missing, f"세션에 따라 달라지는데 no-store가 없다: {sorted(missing)}"


def test_card_manage_page_is_sent_with_no_store(monkeypatch):
    """목록만 맞추고 실제 응답 헤더를 안 보면, 적용 지점이 빠져도 통과한다."""
    db_path = Path(f"data/.test_nostore_manage_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin_authenticated"] = True

    response = client.get("/card-news/manage")

    assert response.status_code == 200, "관리 화면이 안 열렸다 — 표본이 틀렸다"
    assert "no-store" in response.headers.get("Cache-Control", "")


def test_every_endpoint_set_entry_names_a_real_endpoint():
    """다섯 집합의 이름이 오타면 **조용히 아무 일도 안 한다.**

    이름이 라우트와 안 맞아도 파이썬은 아무 말을 하지 않고, 집합에 넣은 의도만
    사라진다. 방향이 나쁜 쪽으로 갈리는 것이 문제다.

    - `NO_STORE_ENDPOINTS` 오타 -> **fail-open**. 민감한 화면에 캐시 금지 헤더가
      안 붙어 공유 캐시에 남을 수 있다.
    - `CONNECTION_SCOPE_EXEMPT_ENDPOINTS` 오타 -> 요청마다 DB 연결과 방문 로그
      INSERT가 되살아난다(robots.txt에서 실제로 겪은 비용이다).

    기존 시험들은 **엔드포인트 -> 집합** 방향만 본다. 오타를 잡으려면 반대
    방향이 필요하다(2026-08-12 감사에서 확인 — 그때는 유령 0건이었다).
    """
    from news_summary.web import (
        AUTH_EXEMPT_ENDPOINTS,
        CONNECTION_SCOPE_EXEMPT_ENDPOINTS,
        NO_STORE_ENDPOINTS,
        OPERATIONS_ACCESS_ENDPOINTS,
        PUBLIC_READ_ENDPOINTS,
        create_app,
    )

    app = create_app()
    registered = set(app.view_functions)

    named_sets = {
        "AUTH_EXEMPT_ENDPOINTS": AUTH_EXEMPT_ENDPOINTS,
        "PUBLIC_READ_ENDPOINTS": PUBLIC_READ_ENDPOINTS,
        "CONNECTION_SCOPE_EXEMPT_ENDPOINTS": CONNECTION_SCOPE_EXEMPT_ENDPOINTS,
        "OPERATIONS_ACCESS_ENDPOINTS": OPERATIONS_ACCESS_ENDPOINTS,
        "NO_STORE_ENDPOINTS": NO_STORE_ENDPOINTS,
    }
    ghosts = {
        name: sorted(entry for entry in values if entry not in registered)
        for name, values in named_sets.items()
    }
    ghosts = {name: missing for name, missing in ghosts.items() if missing}

    assert not ghosts, f"실존하지 않는 엔드포인트 이름이 들어 있다: {ghosts}"


STALENESS_CONFIG = """
sources:
  - id: stale-county
    name: 정체군청 보도자료
    region: 전남 정체
    type: html_board
  - id: fresh-county
    name: 활발군청 보도자료
    region: 전남 활발
    type: html_board
  - id: relayed-county
    name: 중계군청 보도자료
    region: 전남 중계
    type: html_board
    enabled: false
  - id: old-check-county
    name: 확인오래군청 보도자료
    region: 전남 확인
    type: html_board
"""


def _staleness_fixture(tmp_path, records):
    """기관별 최신 게시일 기록을 심은 저장소와 설정 경로를 돌려준다. records: {id: (latest, checked_at)}."""
    from news_summary.service import SOURCE_LATEST_PUBLISHED_PREFIX

    db_path = Path(f"data/.test_staleness_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    for source_id, (latest, checked_at) in records.items():
        store.set_app_metadata(
            SOURCE_LATEST_PUBLISHED_PREFIX + source_id,
            json.dumps({"latest": latest, "checked_at": checked_at}),
        )
    config_path = tmp_path / "sources.yaml"
    config_path.write_text(STALENESS_CONFIG, encoding="utf-8")
    return store, config_path


STALENESS_NOW = datetime(2026, 11, 23, 12, 0, tzinfo=LOCAL_TZ)  # 월요일
STALENESS_FRESH_CHECK = "2026-11-23T02:00:00+00:00"


def test_source_staleness_flags_sources_without_new_posts_for_five_business_days(tmp_path):
    """구례처럼 중계는 정상인데 군청이 4주째 안 올리는 기관을 잡는다(2026-11-19 실측)."""
    from news_summary.web import _source_staleness_health_payload

    store, config_path = _staleness_fixture(
        tmp_path,
        {
            "stale-county": ("2026-10-22", STALENESS_FRESH_CHECK),
            "fresh-county": ("2026-11-20", STALENESS_FRESH_CHECK),  # 금요일 → 월요일, 1영업일
            "relayed-county": ("2026-11-13", STALENESS_FRESH_CHECK),  # 비활성(중계) 기관도 점검한다 — 어제까지 5영업일
            "old-check-county": ("2026-10-01", "2026-11-20T02:00:00+00:00"),  # 마지막 확인이 48시간보다 오래됨 → 건너뜀
            "ghost-county": ("2026-01-01", STALENESS_FRESH_CHECK),  # 설정에 없는 기관 → 무시
        },
    )

    payload = _source_staleness_health_payload(store, config_path, now=STALENESS_NOW)

    assert payload["source_staleness_status"] == "warning"
    assert payload["source_staleness_count"] == 2
    assert [item["source_id"] for item in payload["source_staleness_sources"]] == ["stale-county", "relayed-county"]
    assert payload["source_staleness_sources"][0]["latest_published"] == "2026-10-22"
    assert payload["source_staleness_sources"][1]["business_days"] == 5
    assert payload["source_staleness_threshold_business_days"] == 5
    assert "정체군청" in payload["source_staleness_message"]
    assert "5영업일" in payload["source_staleness_message"]


@pytest.mark.parametrize(
    ("latest", "now", "expected_status"),
    [
        # 금요일에 올리고 다음 월요일까지 한 주를 통째로 못 올림 = 어제까지 5영업일, 문턱 포함
        ("2026-11-13", datetime(2026, 11, 23, 12, 0, tzinfo=LOCAL_TZ), "warning"),
        # 같은 기관의 다음 금요일 — 오늘 아직 안 올린 것은 세지 않는다(어제까지 4영업일). 매주 같은 요일에 올리는
        # 기관이 그 요일 자정에 오경보가 나지 않아야 한다.
        ("2026-11-13", datetime(2026, 11, 20, 12, 0, tzinfo=LOCAL_TZ), "ok"),
        ("2026-11-16", datetime(2026, 11, 23, 12, 0, tzinfo=LOCAL_TZ), "ok"),  # 월→다음 월, 어제까지 4영업일
        ("2026-11-20", datetime(2026, 11, 23, 12, 0, tzinfo=LOCAL_TZ), "ok"),  # 금→월, 주말은 세지 않는다
        ("2026-11-23", datetime(2026, 11, 23, 12, 0, tzinfo=LOCAL_TZ), "ok"),  # 오늘 올림
        # 추석 연휴(2026-09-24~28)를 영업일에서 빼면 어제까지 3~4영업일이라 정상이다. 연휴를 평일로 세면 6이라 경고가 된다.
        ("2026-09-22", datetime(2026, 10, 1, 12, 0, tzinfo=LOCAL_TZ), "ok"),
    ],
)
def test_source_staleness_counts_business_days_not_calendar_days(tmp_path, latest, now, expected_status):
    from news_summary.web import _source_staleness_health_payload

    store, config_path = _staleness_fixture(
        tmp_path, {"stale-county": (latest, now.astimezone(timezone.utc).isoformat())}
    )

    payload = _source_staleness_health_payload(store, config_path, now=now)

    assert payload["source_staleness_status"] == expected_status


def test_source_staleness_is_neutral_without_records_and_never_raises(tmp_path, monkeypatch):
    """배포 직후 첫 회차 전에는 기록이 없다. 점검이 실패해도 상세 헬스체크를 500으로 만들면 안 된다."""
    from news_summary.web import _source_staleness_health_payload

    store, config_path = _staleness_fixture(tmp_path, {})

    payload = _source_staleness_health_payload(store, config_path, now=STALENESS_NOW)

    assert payload["source_staleness_status"] == "neutral"
    assert payload["source_staleness_count"] == 0

    def broken(prefix):
        raise RuntimeError("DB 연결 끊김")

    monkeypatch.setattr(store, "get_app_metadata_prefix", broken)

    failed = _source_staleness_health_payload(store, config_path, now=STALENESS_NOW)

    assert failed["source_staleness_status"] == "neutral"
    assert "RuntimeError" in failed["source_staleness_message"]


def test_source_staleness_skips_corrupted_records_instead_of_failing(tmp_path):
    """DB를 손으로 고쳐 기록이 깨져도 상세 헬스체크가 500이 되면 안 된다(이 라우트에는 바깥 보호가 없다)."""
    from news_summary.web import _source_staleness_health_payload

    store, config_path = _staleness_fixture(
        tmp_path,
        {
            "stale-county": ("2026-10-22", "2026-13-45 10:00"),  # 날짜 형식은 맞지만 값이 불가능한 확인 시각
            "fresh-county": ("not-a-date", STALENESS_FRESH_CHECK),
            "relayed-county": ("2026-10-22", STALENESS_FRESH_CHECK),  # 유일하게 정상인 기록
        },
    )
    from news_summary.service import SOURCE_LATEST_PUBLISHED_PREFIX

    store.set_app_metadata(SOURCE_LATEST_PUBLISHED_PREFIX + "old-check-county", json.dumps(["list", "not", "dict"]))

    payload = _source_staleness_health_payload(store, config_path, now=STALENESS_NOW)

    assert payload["source_staleness_status"] == "warning"
    assert [item["source_id"] for item in payload["source_staleness_sources"]] == ["relayed-county"]


def test_service_health_summary_includes_source_staleness_warning():
    summary = _service_health_summary(
        {
            "ok": True,
            "database": "ok",
            "source_staleness_status": "warning",
            "source_staleness_message": "새 글이 5영업일 이상 없는 기관 1곳 — 구례 22영업일",
        }
    )

    assert summary["service_status_level"] == "warning"
    assert summary["service_status_issues"][0]["component"] == "source_staleness"
    assert summary["service_status_message"] == "새 글이 5영업일 이상 없는 기관 1곳 — 구례 22영업일"


def test_healthz_details_exposes_source_staleness_but_the_plain_healthz_does_not(monkeypatch):
    db_path = Path(f"data/.test_healthz_staleness_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()
    details = client.get("/healthz/details").get_json()
    plain = client.get("/healthz").get_json()

    assert details["source_staleness_status"] == "neutral"  # 기록이 아직 없다
    assert "source_staleness_status" not in plain


def test_operations_service_status_lists_source_staleness_with_its_card_link(monkeypatch, tmp_path):
    """운영 화면의 서비스 상태 요약에도 연결돼 있어야 한다(상세 헬스체크와 자동 동기화되지 않는다)."""
    db_path = Path(f"data/.test_ops_staleness_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    from news_summary.service import SOURCE_LATEST_PUBLISHED_PREFIX

    store.set_app_metadata(
        SOURCE_LATEST_PUBLISHED_PREFIX + "stale-county",
        json.dumps({"latest": "2026-10-22", "checked_at": datetime.now(timezone.utc).isoformat()}),
    )
    config_path = tmp_path / "sources.yaml"
    config_path.write_text(STALENESS_CONFIG, encoding="utf-8")

    from news_summary.web import _operations_service_status_report, create_app

    app = create_app()
    with app.test_request_context():
        report = _operations_service_status_report(store, config_path, None, {})

    issues = [issue for issue in report["issues"] if issue["component"] == "source_staleness"]
    assert len(issues) == 1
    assert issues[0]["anchor_id"] == "ops-collection-coverage"


def test_show_model_badge_hides_the_label_of_normal_gemini_drafts_only():
    """기사마다 같은 "Gemini Lite"·"Gemini Flash"가 붙어 소음이다(2026-11-25 요청).

    Gemini가 정상으로 쓴 글(`…:gemini`, 다듬기 `…:gemini-refine`)의 배지는 숨기고, 규칙 기반·OpenAI·모델 미상·
    Gemini 실패 뒤 대체 초안은 이상 신호라 남긴다.
    """
    from news_summary.web import show_model_badge

    assert show_model_badge("gemini-3.1-flash-lite:gemini") is False
    assert show_model_badge("gemini-3.5-flash:gemini") is False
    assert show_model_badge("gemini-3.5-pro:gemini") is False
    assert show_model_badge("gemini-3.5-flash:gemini-refine") is False
    assert show_model_badge("gpt-4.1-mini:rule-based") is True  # 규칙 기반 = 모델이 못 써서 만든 대체 초안
    assert show_model_badge("gemini-3.5-flash:gemini-error:ReadTimeout:rule-based") is True  # Gemini 실패 뒤 대체
    assert show_model_badge("gpt-4.1-mini") is True
    assert show_model_badge(None) is True  # "모델 미상"도 눈에 띄어야 한다


def test_fallback_draft_after_a_gemini_failure_reads_as_rule_based_not_gemini_lite():
    """Gemini가 실패해 만든 대체 초안은 모델 이름에 gemini가 들어 있어 "Gemini Lite" 배지로 보였다 — 이상 신호로 읽혀야 한다."""
    model = "gemini-3.1-flash-lite:gemini-error:ReadTimeout:rule-based"

    assert model_label(model) == "규칙 기반"
    assert model_badge_class(model) == "badge-warning"
    # 기존 표시는 그대로다.
    assert model_label("gemini-3.1-flash-lite:gemini") == "Gemini Lite"
    assert model_label("gpt-4.1-mini:rule-based") == "규칙 기반"


def test_article_lists_and_details_do_not_show_the_gemini_lite_badge(monkeypatch):
    db_path = Path(f"data/.test_model_badge_hidden_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    draft_ids = {}
    release_ids = {}
    for key, model in (
        ("lite", "gemini-3.1-flash-lite:gemini"),
        ("flash", "gemini-3.5-flash:gemini"),
        ("rule", "gpt-4.1-mini:rule-based"),
        # Gemini 실패 뒤 대체 초안 — 모델 이름에 gemini가 들어 있어도 정상 Gemini 글처럼 숨겨지거나 Lite로 보이면 안 된다.
        ("fallback", "gemini-3.1-flash-lite:gemini-error:ReadTimeout:rule-based"),
    ):
        release_id = release_ids[key] = store.add_press_release(
            PressRelease(
                source_id="gwangju-seogu",  # 기관 상세 페이지는 설정에 있는 기관만 열린다
                source_name="광주 서구청 보도자료",
                region="광주 서구",
                title=f"{key} 모델 원문",
                url=f"https://example.com/model-badge-{key}",
                content=f"{key} 모델 배지 시험용 원문입니다. " * 3,
                published_at=datetime.now(LOCAL_TZ).date().isoformat(),
            )
        )
        draft_ids[key] = store.add_article_draft(
            ArticleDraft(
                press_release_id=release_id,
                title=f"{key} 모델 초안",
                body="본문입니다.",
                review_note="",
                model=model,
            )
        )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    lite_markup = 'class="badge badge-gemini-lite"'
    flash_markup = 'class="badge badge-gemini-flash"'
    rule_markup = "규칙 기반</span>"

    # 초안 목록(대시보드·초안·기관 상세)과 원문 목록 — 새 글이 어느 화면에 먼저 뜨든 같은 규칙이어야 한다.
    for path in ("/", "/drafts", "/sources/gwangju-seogu", "/press-releases"):
        html = client.get(path).data.decode("utf-8")
        assert "lite 모델" in html and "flash 모델" in html, f"{path}: 시험 데이터가 목록에 없다"
        assert lite_markup not in html, f"{path}: Gemini Lite 배지가 남아 있다"
        assert flash_markup not in html, f"{path}: Gemini Flash 배지가 남아 있다"
    # 모델이 못 써서 만든 대체 초안의 배지는 이상 신호라 남는다.
    assert rule_markup in client.get("/drafts").data.decode("utf-8")
    assert rule_markup in client.get("/press-releases").data.decode("utf-8")

    # 상세 화면
    for key in ("lite", "flash"):
        detail = client.get(f"/drafts/{draft_ids[key]}").data.decode("utf-8")
        assert lite_markup not in detail and flash_markup not in detail
        release_detail = client.get(f"/press-releases/{release_ids[key]}").data.decode("utf-8")
        assert lite_markup not in release_detail and flash_markup not in release_detail
    assert rule_markup in client.get(f"/drafts/{draft_ids['rule']}").data.decode("utf-8")
    assert rule_markup in client.get(f"/press-releases/{release_ids['rule']}").data.decode("utf-8")
    # 대체 초안은 원문 화면에서 "AI 확인" 같은 다른 신호가 없어 이 배지가 유일한 단서다.
    for path in (f"/drafts/{draft_ids['fallback']}", f"/press-releases/{release_ids['fallback']}"):
        detail = client.get(path).data.decode("utf-8")
        assert rule_markup in detail, path
        assert lite_markup not in detail, path


def test_relay_heartbeat_warns_when_a_relayed_source_keeps_failing(monkeypatch):
    # 2026-12-17 영광 누리집 개편 뒤 중계가 닷새 동안 영광을 매시간 실패했는데, heartbeat가 프로세스 생존만
    # 적어 서버는 내내 '로컬 중계 정상'이었다. 중계가 남기는 기관별 연속 실패 회차로 경고한다.
    now = datetime(2026, 12, 22, 10, 30, tzinfo=timezone.utc)
    heartbeat = {
        "updated_at": (now - timedelta(minutes=27)).isoformat(),
        "host": "HSH",
        "failure_streaks": {"yeonggwang-county": 112, "gurye-county": 2},
    }
    web_module, store = _relay_heartbeat_store(monkeypatch, ["영광", "구례"], heartbeat)

    payload = web_module._relay_heartbeat_health_payload(store, Path("unused.yaml"), now=now)

    assert payload["relay_status"] == "warning"
    assert "영광 112회" in payload["relay_message"]
    assert "구례" not in payload["relay_message"]  # 2회는 아직 일시 장애로 본다
    assert payload["relay_failing_sources"] == [{"source_id": "yeonggwang-county", "label": "영광", "streak": 112}]


def test_relay_heartbeat_stays_ok_for_short_failure_streaks(monkeypatch):
    now = datetime(2026, 12, 22, 10, 30, tzinfo=timezone.utc)
    heartbeat = {
        "updated_at": (now - timedelta(minutes=27)).isoformat(),
        "host": "HSH",
        "failure_streaks": {"yeonggwang-county": 2},
    }
    web_module, store = _relay_heartbeat_store(monkeypatch, ["영광"], heartbeat)

    payload = web_module._relay_heartbeat_health_payload(store, Path("unused.yaml"), now=now)

    assert payload["relay_status"] == "ok"
    assert payload["relay_failing_sources"] == []


# --- 2026-12-30 UI·UX 1·2순위 (docs/01-plan/features/ui-ux-review-2026-12-30.plan.md) ---


def _seed_review_drafts(monkeypatch, name: str, count: int):
    db_path = Path(f"data/.test_{name}_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    store = Store(db_path)
    store.init_db()
    draft_ids = []
    for index in range(count):
        release_id = store.add_press_release(
            PressRelease(
                source_id="gwangju-city",
                source_name="광주광역시청 보도자료",
                region="광주",
                title=f"검수 순서 테스트 {index}",
                url=f"https://example.com/{name}-{index}",
                content="광주시는 새 사업을 추진한다고 밝혔다.",
                published_at="2026-12-29",
            )
        )
        draft_ids.append(
            store.add_article_draft(
                ArticleDraft(
                    press_release_id=release_id,
                    title=f"검수 순서 초안 {index}",
                    body="첫 문단입니다.\n\n둘째 문단입니다.",
                    review_note="메모",
                    model="gemini-3.5-flash:gemini",
                )
            )
        )
    return db_path, store, draft_ids


def test_next_review_link_walks_down_the_list_instead_of_bouncing(monkeypatch):
    _db_path, _store, draft_ids = _seed_review_drafts(monkeypatch, "next_review_walk", 3)
    newest, middle, oldest = draft_ids[2], draft_ids[1], draft_ids[0]

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    assert f'href="/drafts/{middle}"' in client.get(f"/drafts/{newest}").data.decode("utf-8")
    assert f'href="/drafts/{oldest}"' in client.get(f"/drafts/{middle}").data.decode("utf-8")
    # 맨 끝이면 맨 앞(가장 최신)으로 돌아간다.
    assert f'href="/drafts/{newest}"' in client.get(f"/drafts/{oldest}").data.decode("utf-8")


def test_draft_detail_title_is_multiline_and_has_copy_button(monkeypatch):
    _db_path, _store, draft_ids = _seed_review_drafts(monkeypatch, "draft_title_copy", 1)

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    html = app.test_client().get(f"/drafts/{draft_ids[0]}").data.decode("utf-8")

    # 한 줄 input이면 Enter가 폼의 유일한 제출 버튼(Gemini 다듬기)을 눌렀다.
    assert '<textarea id="title" name="title" rows="2" class="title-input">검수 순서 초안 0</textarea>' in html
    assert '<input id="title"' not in html
    assert 'id="copy-article"' in html
    assert "제목+본문 복사" in html
    assert 'if (event.key === "Enter") event.preventDefault();' in html
    assert "지금 고친 내용은 사라집니다. 계속할까요?" in html
    assert 'window.addEventListener("beforeunload"' in html


def test_update_draft_flattens_newlines_in_title(monkeypatch):
    db_path, _store, draft_ids = _seed_review_drafts(monkeypatch, "draft_title_newline", 1)

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    app.test_client().post(
        f"/drafts/{draft_ids[0]}",
        data={"title": "첫 줄\r\n 둘째 줄", "body": "본문입니다.", "review_note": "", "status": "needs_review"},
    )

    assert Store(db_path).get_draft(draft_ids[0])["title"] == "첫 줄 둘째 줄"


def test_http_errors_render_korean_page_and_keep_allow_header(monkeypatch):
    db_path = Path(f"data/.test_error_page_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = False
    client = app.test_client()

    missing = client.get("/no-such-page")
    assert missing.status_code == 404
    assert "찾는 화면이 없습니다" in missing.data.decode("utf-8")
    assert missing.mimetype == "text/html"

    # /recrawl은 POST 전용 — 주소창으로 열면 영어 Werkzeug 405 화면이 떴다.
    wrong_method = client.get("/recrawl", headers={"Referer": "http://localhost/drafts?status=needs_review"})
    body = wrong_method.data.decode("utf-8")
    assert wrong_method.status_code == 405
    assert "POST" in wrong_method.headers.get("Allow", "")
    assert "이 주소는 바로 열 수 없습니다" in body
    assert 'href="/drafts?status=needs_review"' in body
    assert "Method Not Allowed" not in body


def test_unhandled_error_page_is_korean_html_with_request_id(monkeypatch):
    db_path = Path(f"data/.test_error_page_500_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = False

    @app.get("/boom-page")
    def boom_page():
        raise RuntimeError("db host secret-db.internal unreachable")

    response = app.test_client().get("/boom-page", headers={"X-Request-ID": "case-777"})
    body = response.data.decode("utf-8")

    assert response.status_code == 500
    assert response.mimetype == "text/html"
    assert "서버 오류가 발생했습니다" in body
    assert "요청 ID: case-777" in body
    assert "secret-db.internal" not in body


def test_expired_login_on_post_returns_to_the_page_that_sent_it(monkeypatch):
    app, client = _auth_enabled_client(monkeypatch, "expired_post_next")

    response = client.post(
        "/recrawl",
        headers={"Referer": "http://localhost/drafts?status=needs_review"},
        follow_redirects=False,
    )

    location = response.headers.get("Location", "")
    assert response.status_code == 302
    assert "/login" in location
    # POST 전용 주소(/recrawl)로 돌아가면 로그인 뒤 405가 났다.
    assert "next=/drafts?status%3Dneeds_review" in location or "next=%2Fdrafts%3Fstatus%3Dneeds_review" in location
    with client.session_transaction() as flask_session:
        flashes = [message for _category, message in flask_session.get("_flashes", [])]
    assert any("다시 눌러 주세요" in message for message in flashes)


def test_expired_login_on_post_ignores_foreign_referrer(monkeypatch):
    app, client = _auth_enabled_client(monkeypatch, "expired_post_foreign")

    response = client.post("/recrawl", headers={"Referer": "https://evil.example/phish"}, follow_redirects=False)

    location = response.headers.get("Location", "")
    assert "evil.example" not in location
    assert "next=/" in location or "next=%2F" in location


def test_dashboard_shows_today_new_drafts_and_hides_idle_source(monkeypatch):
    _db_path, _store, _draft_ids = _seed_review_drafts(monkeypatch, "dashboard_today", 2)

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    html = app.test_client().get("/").data.decode("utf-8")

    assert "<span>오늘 새 초안</span><b>2</b>" in html
    assert "<span>기사 초안</span>" not in html


def test_drafts_filters_collapse_on_mobile_but_stay_open_when_active(monkeypatch):
    _db_path, _store, _draft_ids = _seed_review_drafts(monkeypatch, "drafts_filter_drawer", 1)

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    plain = client.get("/drafts").data.decode("utf-8")
    assert '<details class="filter-drawer" open data-mobile-collapse>' in plain
    assert "<summary>필터 더 보기</summary>" in plain
    assert plain.index('class="filter-drawer"') < plain.index('class="quick-filters"') < plain.index('class="searchbar"')

    filtered = client.get("/drafts?asset=with").data.decode("utf-8")
    assert '<details class="filter-drawer" open data-mobile-collapse data-keep-open>' in filtered


# --- 2026-12-30 UI·UX 3순위 ---


def test_rejected_status_uses_its_own_badge_color():
    from news_summary.web import status_badge_class

    # 노란 badge-warning이 반려·검수 플래그·오류를 모두 뜻했다.
    assert status_badge_class("rejected") == "badge-danger"
    assert status_badge_class("approved") == "badge-approved"
    assert status_badge_class("needs_review") == "badge-neutral"


def test_layout_preloads_font_and_settings_reset_asks_first(monkeypatch):
    db_path = Path(f"data/.test_preload_confirm_{uuid4().hex}.sqlite").resolve()
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    client = app.test_client()

    dashboard_html = client.get("/").data.decode("utf-8")
    # app.css의 url("fonts/PretendardVariable-common.woff2")와 같은 주소여야 한 번만 받는다.
    assert '<link rel="preload" href="/static/fonts/PretendardVariable-common.woff2" as="font" type="font/woff2" crossorigin>' in dashboard_html
    assert 'document.querySelectorAll("button[data-confirm]")' in dashboard_html
    # 주의 0건이면 경고색을 칠하지 않는다.
    assert 'class="summary-link summary-warning"' not in dashboard_html

    settings_html = client.get("/writing-settings").data.decode("utf-8")
    assert 'value="reset" data-confirm="기사 설정을 모두 기본값으로 되돌릴까요?' in settings_html


def test_app_css_meets_contrast_and_drops_dead_review_bar_rules():
    css = (Path(__file__).resolve().parents[1] / "src/news_summary/static/app.css").read_text(encoding="utf-8")

    assert "--muted: #6b6b6b;" in css
    assert ":focus-visible {" in css
    assert ".mobile-review-bar" not in css
    assert ".draft-history" not in css
