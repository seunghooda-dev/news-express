"""서버 수집 임대 — 같은 DB를 쓰는 프로세스가 둘이어도 수집·유지보수는 한 곳에서만 돈다.

2026-12-07~08 운영 수집 이력에 같은 회차 기록이 두 줄씩 남았다(곡성 18:03 '새로 저장 6건'/'0건').
두 번째 수집기가 어디서 도는지와 무관하게 DB 임대 하나로 겹치지 않게 한다
(docs/01-plan/features/collector-single-runner-lease.plan.md).
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from news_summary import scheduler
from news_summary.scheduler import COLLECTOR_LEASE_KEY, COLLECTOR_LEASE_TTL_SECONDS, AutoCollector
from news_summary.storage import Store


def make_store(tmp_path: Path) -> Store:
    store = Store(tmp_path / f"lease_{uuid4().hex}.sqlite")
    store.init_db()
    return store


def test_lease_goes_to_one_owner_until_released(tmp_path):
    store = make_store(tmp_path)

    assert store.try_acquire_lease("job", "A", ttl_seconds=300) is True
    assert store.try_acquire_lease("job", "B", ttl_seconds=300) is False
    assert store.try_acquire_lease("job", "A", ttl_seconds=300) is True  # 주인은 갱신할 수 있다

    store.release_lease("job", "B")  # 남의 임대는 반납되지 않는다
    assert store.try_acquire_lease("job", "B", ttl_seconds=300) is False

    store.release_lease("job", "A")
    assert store.try_acquire_lease("job", "B", ttl_seconds=300) is True


def test_stale_lease_can_be_taken_over(tmp_path):
    store = make_store(tmp_path)
    assert store.try_acquire_lease("job", "A", ttl_seconds=300) is True
    stale = (datetime.now(timezone.utc) - timedelta(seconds=301)).isoformat(timespec="microseconds")
    with store.connect() as conn:
        conn.execute("UPDATE app_metadata SET updated_at = ? WHERE key = ?", (stale, "job"))

    assert store.try_acquire_lease("job", "B", ttl_seconds=300) is True
    assert store.get_app_metadata("job") == "B"


def _two_collectors(store: Store) -> tuple[AutoCollector, AutoCollector]:
    return (
        AutoCollector(store, Path("unused.yaml"), enabled=True),
        AutoCollector(store, Path("unused.yaml"), enabled=True),
    )


def test_second_process_skips_the_hourly_run_while_the_first_holds_the_lease(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    first, second = _two_collectors(store)
    calls: list[str] = []
    monkeypatch.setattr(scheduler, "collect_and_draft_cycle", lambda *a, **k: calls.append("run") or ["수집 완료"])
    assert first.process_id != second.process_id
    assert store.try_acquire_lease(COLLECTOR_LEASE_KEY, first.process_id, COLLECTOR_LEASE_TTL_SECONDS)

    messages = second.run_once(label="자동 수집")

    assert calls == []
    assert messages == ["다른 서버 프로세스가 수집 중이라 이번 회차는 건너뜁니다."]
    assert store.get_app_metadata(scheduler.LAST_AUTO_COLLECT_FINISHED_AT_KEY) is None


def test_skipping_process_follows_the_finish_time_of_the_process_that_ran(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    first, second = _two_collectors(store)
    monkeypatch.setattr(scheduler, "collect_and_draft_cycle", lambda *a, **k: ["수집 완료"])
    first.run_once(label="자동 수집")
    finished = store.get_app_metadata(scheduler.LAST_AUTO_COLLECT_FINISHED_AT_KEY)
    assert finished and second.snapshot().last_auto_finished_at != finished
    assert store.try_acquire_lease(COLLECTOR_LEASE_KEY, first.process_id, COLLECTOR_LEASE_TTL_SECONDS)

    second.run_once(label="자동 수집")

    # 그러지 않으면 회차를 계속 양보한 프로세스의 상태가 '마지막 자동 수집 후 N분'으로 경고된다.
    assert second.snapshot().last_auto_finished_at == finished


def test_second_process_skips_maintenance_and_manual_recrawl_while_the_first_holds_the_lease(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    first, second = _two_collectors(store)
    maintenance: list[str] = []
    monkeypatch.setattr(second, "_execute_maintenance_once", lambda now: maintenance.append("run"))
    assert store.try_acquire_lease(COLLECTOR_LEASE_KEY, first.process_id, COLLECTOR_LEASE_TTL_SECONDS)

    second._run_maintenance_if_due(force=True)
    started = second.run_async_once(label="수동 재수집")

    assert maintenance == []
    assert started is False
    # 거절된 쪽이 로컬 실행 잠금을 쥐고 있으면 안 된다 — 임대가 풀리면 바로 돌 수 있어야 한다.
    assert second._run_lock.acquire(blocking=False)
    second._run_lock.release()


def test_lease_is_released_after_a_run_so_the_other_process_can_run_next(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    first, second = _two_collectors(store)
    seen_holders: list[str | None] = []

    def fake_cycle(*args, **kwargs):
        seen_holders.append(store.get_app_metadata(COLLECTOR_LEASE_KEY))
        return ["수집 완료"]

    monkeypatch.setattr(scheduler, "collect_and_draft_cycle", fake_cycle)

    first.run_once(label="자동 수집")
    second.run_once(label="자동 수집")

    assert seen_holders == [first.process_id, second.process_id]  # 실행 중에는 실행하는 쪽이 임대 주인이다
    assert store.get_app_metadata(COLLECTOR_LEASE_KEY) == ""
