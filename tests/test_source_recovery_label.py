# 실패 기관 자동 복구 재검증 성공을 기관 상세·운영 점검이 '자동 복구'로 세는지 확인하는 회귀 테스트
from news_summary.storage import Store
from news_summary.web import _operations_health_report, _source_collection_history


def _store_with_recovered_failure(tmp_path) -> Store:
    store = Store(tmp_path / "recovery.sqlite")
    store.init_db()
    # 2026-12-09 곡성 15:02 실패 → 15:11 스케줄러의 실패 기관 복구 재검증(scheduler.py, prefix '자동 복구 재검증') 성공.
    store.record_source_collection_status(
        "gokseong-county",
        "곡성군청 보도자료",
        "failed",
        "곡성군청 보도자료 목록에서 보도자료 후보를 찾지 못했습니다. 사이트 구조 변경 가능성",
        failure_stage="사이트 구조 변경",
        failure_reason="목록 후보 없음",
    )
    store.record_source_collection_status(
        "gokseong-county",
        "곡성군청 보도자료",
        "ok",
        "곡성군청 보도자료 자동 복구 재검증 통과: 원문 검증 통과 9건, 새로 저장 0건",
        releases_found=9,
    )
    return store


def test_source_history_counts_recovery_recheck_as_auto_recovery(tmp_path):
    history = _source_collection_history(_store_with_recovered_failure(tmp_path), "gokseong-county")

    assert history["history"][0]["status_label"] == "자동 복구"
    assert history["recent_recoveries"] == 1
    assert history["recent_failures"] == 1


def test_source_history_keeps_transient_recheck_and_plain_success_labels(tmp_path):
    store = Store(tmp_path / "labels.sqlite")
    store.init_db()
    store.record_source_collection_status(
        "haenam-county", "해남군청 보도자료", "ok", "해남군청 보도자료 일시 장애 1차 자동 재검증 통과, 원문 검증 통과 5건"
    )
    store.record_source_collection_status(
        "haenam-county", "해남군청 보도자료", "ok", "해남군청 보도자료 업무일 무수집 보정 점검 통과: 원문 검증 통과 5건"
    )
    store.record_source_collection_status("haenam-county", "해남군청 보도자료", "ok", "원문 검증 통과 5건, 새로 저장 0건")

    labels = [item["status_label"] for item in _source_collection_history(store, "haenam-county")["history"]]

    # 최신 행부터: 평상 성공, 무수집 보정 점검(복구가 아님), 일시 장애 재검증 성공
    assert labels == ["정상", "정상", "자동 복구"]


def test_operations_report_counts_recovery_recheck_success(tmp_path):
    report = _operations_health_report(_store_with_recovered_failure(tmp_path), None, {"total": 0})

    assert report["retry_success_count"] == 1
