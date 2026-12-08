# 로컬 중계 기관(config enabled: false) 상세 화면의 헤더 수치·점검 상태 회귀 테스트
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from uuid import uuid4

from news_summary.models import PressRelease
from news_summary.storage import Store
from news_summary.web import LOCAL_TZ


def _write_relay_config(path: Path) -> None:
    path.write_text(
        "sources:\n"
        "  - id: relay-county\n"
        "    name: 중계군청 보도자료\n"
        "    region: 전남 중계\n"
        "    enabled: false\n"
        "    type: html_board\n"
        "    list_url: \"https://example.com/relay/list\"\n"
        "  - id: server-county\n"
        "    name: 서버군청 보도자료\n"
        "    region: 전남 서버\n"
        "    type: html_board\n"
        "    list_url: \"https://example.com/server/list\"\n",
        encoding="utf-8",
    )


def test_source_detail_counts_releases_of_relay_source(monkeypatch, tmp_path):
    # 중계 기관은 서버 설정에서 enabled: false다. 목록 요약(_source_summaries)이 활성 기관만 세서 상세 헤더가
    # '누적 0 · 오늘 0'으로 떴다(2026-12-08 도청: 아래 목록에는 오늘 11건).
    db_path = Path(f"data/.test_relay_source_counts_{uuid4().hex}.sqlite").resolve()
    config_path = tmp_path / "relay_sources.yaml"
    _write_relay_config(config_path)
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_CONFIG", str(config_path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("NEWS_SUMMARY_DATABASE_URL", "")
    store = Store(db_path)
    store.init_db()
    today = datetime.now(LOCAL_TZ).date()
    for index, published in enumerate((today, today, today - timedelta(days=1))):
        store.add_press_release(
            PressRelease(
                source_id="relay-county",
                source_name="중계군청 보도자료",
                region="전남 중계",
                title=f"중계 원문 {index}",
                url=f"https://example.com/relay/{index}",
                content="로컬 중계가 넣은 보도자료입니다.",
                published_at=published.isoformat(),
            )
        )

    from news_summary import web as web_module
    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    html = app.test_client().get("/sources/relay-county").data.decode("utf-8")

    assert "<b>3</b><span>누적 원문</span>" in html
    assert "<b>2</b><span>오늘 원문</span>" in html
    assert "기관 설정은 있지만 아직 수집 점검 기록이 없습니다." not in html
    # 대시보드·운영 요약은 지금처럼 서버가 수집하는 활성 기관만 센다.
    assert [summary["id"] for summary in web_module._source_summaries(store, config_path)] == ["server-county"]


def test_source_detail_relay_source_does_not_show_stale_server_failures(monkeypatch, tmp_path):
    # 중계는 source_collection_runs를 쓰지 않는다. 거기 남은 것은 중계 전환 전 서버의 실패뿐이라(도청 7일 378건)
    # 그대로 쓰면 '연속 실패 N회 · 수집 경로 보강'이 지금 상태처럼 뜬다. 중계가 기관마다 남기는 목록 확인 시각을 쓴다.
    db_path = Path(f"data/.test_relay_source_status_{uuid4().hex}.sqlite").resolve()
    config_path = tmp_path / "relay_sources.yaml"
    _write_relay_config(config_path)
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(db_path))
    monkeypatch.setenv("NEWS_SUMMARY_CONFIG", str(config_path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("NEWS_SUMMARY_DATABASE_URL", "")
    store = Store(db_path)
    store.init_db()
    today_iso = datetime.now(LOCAL_TZ).date().isoformat()
    store.add_press_release(
        PressRelease(
            source_id="relay-county",
            source_name="중계군청 보도자료",
            region="전남 중계",
            title="중계 원문",
            url="https://example.com/relay/today",
            content="로컬 중계가 넣은 보도자료입니다.",
            published_at=today_iso,
        )
    )
    for _ in range(3):
        store.record_source_collection_status(
            "relay-county",
            "중계군청 보도자료",
            "failed",
            "중계군청 보도자료 일시 장애 2차 자동 재검증 실패: ConnectTimeout: timed out",
            failure_stage="외부 사이트 응답 지연",
            failure_reason="TLS 연결 시간 초과",
        )
    from news_summary.service import SOURCE_LATEST_PUBLISHED_PREFIX

    store.set_app_metadata(
        SOURCE_LATEST_PUBLISHED_PREFIX + "relay-county",
        json.dumps({"latest": today_iso, "checked_at": datetime.now(timezone.utc).isoformat()}),
    )

    from news_summary.web import create_app

    app = create_app()
    app.testing = True
    html = app.test_client().get("/sources/relay-county").data.decode("utf-8")

    assert "로컬 PC 중계가 수집하는 기관입니다" in html
    assert "<strong>failed</strong>" not in html
    assert "연속 실패 3회" not in html
    assert "수집 경로 보강" not in html
    assert "아직 수집 점검 기록이 없습니다." not in html
