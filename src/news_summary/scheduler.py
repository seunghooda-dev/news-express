from __future__ import annotations

import json
import math
import os
import socket
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from .backup import create_backup, verify_backup
from .memory import release_free_heap
from .models import Source
from .ops_logging import get_logger
from .service import (
    business_days_between,
    classify_collection_failure,
    collect_and_draft_cycle,
    catch_up_next_pages,
    collect_source_with_fallback,
    collection_retention_cutoff_date,
    draft_pending_releases,
    filter_releases_by_retention,
    gemini_cooldown_until,
    is_transient_site_failure,
    is_collection_business_day,
    prune_decorative_press_release_assets,
    repair_missing_published_dates,
    retention_holidays,
)
from .cardnews_service import prune_old_dates
from .settings import PROJECT_ROOT, collection_excluded_source_ids, env_path, load_sources
from .storage import Store


DEFAULT_AUTO_INTERVAL_SECONDS = 3600
DEFAULT_AUTO_COLLECT_LIMIT = 30
AUTO_COLLECT_ENABLED_KEY = "auto_collect_enabled"
LAST_AUTO_COLLECT_FINISHED_AT_KEY = "last_auto_collect_finished_at"
AUTO_COLLECT_STATUS_KEY = "auto_collect_status_snapshot"
# 같은 DB를 쓰는 서버 프로세스가 둘이면 정시 회차·유지보수가 둘 다 돌았다(2026-12-07 실측: 곡성 18:03 두 줄).
# 이 임대를 가진 프로세스만 수집·유지보수를 한다(docs/01-plan/features/collector-single-runner-lease.plan.md).
COLLECTOR_LEASE_KEY = "auto_collector_lease"
COLLECTOR_LEASE_TTL_SECONDS = 300
COLLECTOR_LEASE_RENEW_SECONDS = 60
COLLECTOR_LEASE_SKIPPED_MESSAGE = "다른 서버 프로세스가 수집 중이라 이번 회차는 건너뜁니다."
STARTUP_CATCHUP_ENV = "NEWS_SUMMARY_STARTUP_CATCHUP"
AUTO_QUEUE_DRAIN_ENV = "NEWS_SUMMARY_AUTO_QUEUE_DRAIN"
AUTO_QUEUE_DRAIN_INTERVAL_ENV = "NEWS_SUMMARY_AUTO_QUEUE_DRAIN_INTERVAL_SECONDS"
AUTO_QUEUE_DRAIN_LIMIT_ENV = "NEWS_SUMMARY_AUTO_QUEUE_DRAIN_LIMIT"
AUTO_QUEUE_DRAIN_READY_RECHECK_ENV = "NEWS_SUMMARY_AUTO_QUEUE_DRAIN_READY_RECHECK_SECONDS"
AUTO_RECOVERY_INTERVAL_ENV = "NEWS_SUMMARY_AUTO_RECOVERY_INTERVAL_SECONDS"
AUTO_RECOVERY_LIMIT_ENV = "NEWS_SUMMARY_AUTO_RECOVERY_LIMIT"
AUTO_NETWORK_FAILURE_RECHECK_COOLDOWN_ENV = "NEWS_SUMMARY_AUTO_NETWORK_FAILURE_RECHECK_COOLDOWN_SECONDS"
AUTO_QUIET_SOURCE_RECHECK_ENV = "NEWS_SUMMARY_AUTO_QUIET_SOURCE_RECHECK"
AUTO_QUIET_SOURCE_RECHECK_HOUR_ENV = "NEWS_SUMMARY_AUTO_QUIET_SOURCE_RECHECK_HOUR"
AUTO_FOCUSED_RECRAWL_LIMIT_ENV = "NEWS_SUMMARY_AUTO_FOCUSED_RECRAWL_LIMIT"
AUTO_ANOMALY_CHECK_HOUR_ENV = "NEWS_SUMMARY_AUTO_ANOMALY_CHECK_HOUR"
AUTO_DEDUPLICATE_ENV = "NEWS_SUMMARY_AUTO_DEDUPLICATE"
AUTO_DEDUPLICATE_LIMIT_ENV = "NEWS_SUMMARY_AUTO_DEDUPLICATE_LIMIT"
AUTO_URL_DISCOVERY_LIMIT_ENV = "NEWS_SUMMARY_AUTO_URL_DISCOVERY_LIMIT"
AUTO_BACKUP_CREATE_ENV = "NEWS_SUMMARY_AUTO_BACKUP_CREATE"
AUTO_BACKUP_MAX_AGE_HOURS_ENV = "NEWS_SUMMARY_AUTO_BACKUP_MAX_AGE_HOURS"
CARD_NEWS_KEEP_DAYS_ENV = "NEWS_SUMMARY_CARDNEWS_KEEP_DAYS"
AUTO_BACKUP_KEEP_COUNT_ENV = "NEWS_SUMMARY_AUTO_BACKUP_KEEP_COUNT"
AUTO_BACKUP_VERIFY_ENV = "NEWS_SUMMARY_AUTO_BACKUP_VERIFY"
OPERATION_EVENT_RETENTION_DAYS_ENV = "NEWS_SUMMARY_OPERATION_EVENT_RETENTION_DAYS"
DEFAULT_OPERATION_EVENT_RETENTION_DAYS = 180
# source_collection_runs는 활성 27곳 × 매시라 무한히 커지는데 지우는 코드가 없었다.
# 소스별 최근 N건만 남겨 크기 자체를 하드 바운드한다(2026-08-12 egress 대응 ②).
# 연속 실패 판정·최근 상태는 소스별 최근 50건까지만 보므로 500이면 넉넉하다.
SOURCE_RUN_KEEP_PER_SOURCE_ENV = "NEWS_SUMMARY_SOURCE_RUN_KEEP_PER_SOURCE"
DEFAULT_SOURCE_RUN_KEEP_PER_SOURCE = 500
# 커지는 테이블이 egress 사건의 선행 지표라, 유지보수가 크기를 재서 임계를 넘으면
# 경보한다(2026-08-12 ③). 메일 오기 전에 우리가 먼저 알게 하는 것이 목적이다.
TABLE_SIZE_WARN_THRESHOLD_ENV = "NEWS_SUMMARY_TABLE_SIZE_WARN_THRESHOLD"
DEFAULT_TABLE_SIZE_WARN_THRESHOLD = 100_000
TABLE_SIZE_STATUS_KEY = "table_size_snapshot"
_MONITORED_TABLES = (
    "press_releases",
    "article_drafts",
    "draft_history",
    "draft_generation_failures",
    "source_collection_runs",
    "operation_events",
    "visitor_access_logs",
    "card_news_sets",
)
PUBLIC_URL_ENV = "NEWS_SUMMARY_PUBLIC_URL"
AUTO_RECOVERY_STATUS_KEY = "auto_recovery_status_snapshot"
AUTO_QUEUE_DRAIN_STATUS_KEY = "auto_queue_drain_status_snapshot"
AUTO_DAILY_REPORT_KEY = "auto_daily_report_snapshot"
AUTO_URL_DISCOVERY_STATUS_KEY = "auto_url_discovery_snapshot"
AUTO_BACKUP_VERIFY_STATUS_KEY = "auto_backup_verify_snapshot"
# 같은 백업 파일을 다시 검증하기까지 기다리는 시간. 백업은 24시간마다 만들어지는데
# 검증 단계는 15분마다 돌아 **하루 96번** 같은 파일을 통째로 풀고 있었다.
BACKUP_REVERIFY_HOURS = 12
AUTO_SERVER_HEALTH_STATUS_KEY = "auto_server_health_snapshot"
AUTO_COLLECTION_ANOMALY_STATUS_KEY = "auto_collection_anomaly_snapshot"
AUTO_DEDUPLICATE_STATUS_KEY = "auto_deduplicate_snapshot"
AUTO_OPERATIONS_SUMMARY_STATUS_KEY = "auto_operations_summary_snapshot"
LOCAL_TZ = timezone(timedelta(hours=9))
logger = get_logger("scheduler")


def env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() not in {"0", "false", "no", "off", "아니오", "끄기"}


def env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        parsed = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return max(minimum, parsed)


def _created_draft_message_count(messages: list[str]) -> int:
    return sum(1 for message in messages if message.startswith("초안 #") and " 생성:" in message)


@dataclass
class AutoCollectorStatus:
    enabled: bool = False
    running: bool = False
    thread_alive: bool | None = None
    interval_seconds: int = DEFAULT_AUTO_INTERVAL_SECONDS
    collect_limit: int = DEFAULT_AUTO_COLLECT_LIMIT
    draft_limit: int = 250
    require_gemini: bool = True
    run_count: int = 0
    last_started_at: str | None = None
    last_finished_at: str | None = None
    last_auto_finished_at: str | None = None
    next_run_at: str | None = None
    last_error: str | None = None
    last_messages: list[str] = field(default_factory=list)
    active_label: str | None = None
    progress_phase: str = "idle"
    progress_current: int = 0
    progress_total: int = 0
    progress_source_name: str | None = None
    progress_message: str = "대기 중"


@dataclass(frozen=True)
class SourceRecoveryCandidate:
    source: Source
    reason: str


class AutoCollector:
    def __init__(
        self,
        store: Store,
        config_path: Path,
        interval_seconds: int = DEFAULT_AUTO_INTERVAL_SECONDS,
        collect_limit: int = DEFAULT_AUTO_COLLECT_LIMIT,
        draft_limit: int = 250,
        require_gemini: bool = True,
        enabled: bool = True,
    ) -> None:
        self.store = store
        self.config_path = config_path
        self.interval_seconds = interval_seconds
        self.collect_limit = collect_limit
        self.draft_limit = draft_limit
        self.require_gemini = require_gemini
        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._next_maintenance_at: datetime | None = None
        self._lease_token = uuid.uuid4().hex[:8]
        self._lease_stop: threading.Event | None = None
        self._lease_renewer: threading.Thread | None = None
        source_count = self._enabled_source_count()
        self._status = AutoCollectorStatus(
            enabled=enabled,
            interval_seconds=interval_seconds,
            collect_limit=collect_limit,
            draft_limit=draft_limit,
            require_gemini=require_gemini,
            progress_total=source_count,
            last_auto_finished_at=self.store.get_app_metadata(LAST_AUTO_COLLECT_FINISHED_AT_KEY),
            progress_message="다음 정각 자동 수집 대기 중" if enabled else "자동 수집 꺼짐",
        )

    def start(self) -> None:
        with self._state_lock:
            if not self._status.enabled:
                logger.info("auto collector start skipped disabled")
                return
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="news-summary-auto-collector", daemon=True)
        self._thread.start()
        logger.info("auto collector thread started interval=%s collect_limit=%s", self.interval_seconds, self.collect_limit)

    def ensure_running(self) -> bool:
        """Restart the hourly worker if auto collection is enabled but the thread is gone."""
        with self._state_lock:
            enabled = self._status.enabled
            running = self._status.running
        if not enabled or running:
            return False
        if self._thread and self._thread.is_alive():
            return False
        first_start = self._thread is None  # wsgi는 첫 요청에서 처음 띄운다 — 재시작 경고가 아니다.
        self.start()
        restarted = bool(self._thread and self._thread.is_alive())
        if restarted and first_start:
            logger.info("auto collector worker started on first request")
        elif restarted:
            logger.warning("auto collector worker restarted by health check")
        return restarted

    def stop(self) -> None:
        self._stop_event.set()
        with self._state_lock:
            self._status.next_run_at = None
            if not self._status.running:
                self._status.progress_message = "자동 수집 꺼짐"
        logger.info("auto collector stop requested")

    def set_enabled(self, enabled: bool) -> None:
        self.store.set_app_metadata(AUTO_COLLECT_ENABLED_KEY, "true" if enabled else "false")
        with self._state_lock:
            self._status.enabled = enabled
            if not enabled:
                self._status.next_run_at = None
                if not self._status.running:
                    self._status.progress_message = "자동 수집 꺼짐"
            elif not self._status.running:
                self._status.progress_message = "다음 정각 자동 수집 대기 중"
        if enabled:
            self.start()
        else:
            self.stop()

    def run_once(
        self,
        collect_limit: int | None = None,
        draft_limit: int | None = None,
        label: str = "자동 수집",
    ) -> list[str]:
        if not self._run_lock.acquire(blocking=False):
            logger.info("collector run skipped already running label=%s", label)
            return ["자동 수집이 이미 실행 중입니다."]

        try:
            if not self._acquire_collector_lease():
                logger.warning("collector run skipped another process holds lease label=%s", label)
                # 회차를 맡은 다른 프로세스의 완료 시각을 따라가야 이 프로세스의 상태 화면이 '지연'으로 보이지 않는다.
                finished_elsewhere = self.store.get_app_metadata(LAST_AUTO_COLLECT_FINISHED_AT_KEY)
                with self._state_lock:
                    if finished_elsewhere and finished_elsewhere > (self._status.last_auto_finished_at or ""):
                        self._status.last_auto_finished_at = finished_elsewhere
                return [COLLECTOR_LEASE_SKIPPED_MESSAGE]
            try:
                return self._execute_once(collect_limit=collect_limit, draft_limit=draft_limit, label=label)
            finally:
                self._release_collector_lease()
        finally:
            self._run_lock.release()

    def run_async_once(
        self,
        collect_limit: int | None = None,
        draft_limit: int | None = None,
        label: str = "수동 재수집",
    ) -> bool:
        if not self._run_lock.acquire(blocking=False):
            logger.info("async collector run skipped already running label=%s", label)
            return False
        if not self._acquire_collector_lease():
            self._run_lock.release()
            logger.warning("async collector run skipped another process holds lease label=%s", label)
            return False

        thread = threading.Thread(
            target=self._execute_async,
            kwargs={"collect_limit": collect_limit, "draft_limit": draft_limit, "label": label},
            name="news-summary-manual-recrawl",
            daemon=True,
        )
        thread.start()
        return True

    def _execute_async(self, collect_limit: int | None, draft_limit: int | None, label: str) -> None:
        try:
            self._execute_once(collect_limit=collect_limit, draft_limit=draft_limit, label=label)
        finally:
            try:
                self._release_collector_lease()
            finally:
                self._run_lock.release()

    @property
    def process_id(self) -> str:
        # PID는 매번 다시 읽는다 — 워커를 fork하면 객체는 복사돼도 PID가 달라 서로 다른 주인으로 구별된다.
        return f"{socket.gethostname()}:{os.getpid()}:{self._lease_token}"

    def _acquire_collector_lease(self) -> bool:
        """다른 서버 프로세스가 수집·유지보수 중이 아니면 임대를 잡고 True. 잡는 동안 보조 스레드가 갱신한다."""
        owner = self.process_id
        try:
            acquired = self.store.try_acquire_lease(COLLECTOR_LEASE_KEY, owner, COLLECTOR_LEASE_TTL_SECONDS)
        except Exception:  # noqa: BLE001 - 임대 확인 실패로 회차를 통째로 빠뜨리지 않는다.
            logger.exception("collector lease acquire failed — running without lease")
            return True
        if not acquired:
            return False
        stop = threading.Event()
        renewer = threading.Thread(
            target=self._renew_collector_lease,
            args=(owner, stop),
            name="news-summary-collector-lease",
            daemon=True,
        )
        self._lease_stop, self._lease_renewer = stop, renewer
        renewer.start()
        return True

    def _renew_collector_lease(self, owner: str, stop: threading.Event) -> None:
        while not stop.wait(COLLECTOR_LEASE_RENEW_SECONDS):
            try:
                if not self.store.try_acquire_lease(COLLECTOR_LEASE_KEY, owner, COLLECTOR_LEASE_TTL_SECONDS):
                    logger.warning("collector lease lost owner=%s", owner)
            except Exception:  # noqa: BLE001 - 갱신 한 번 실패는 TTL 안에서 다음 갱신이 메운다.
                logger.exception("collector lease renew failed owner=%s", owner)

    def _release_collector_lease(self) -> None:
        stop, renewer = self._lease_stop, self._lease_renewer
        self._lease_stop = self._lease_renewer = None
        if stop is None:
            return
        stop.set()
        if renewer is not None:
            # 갱신이 반납 뒤에 끝나면 임대를 다시 잡아 버린다 — 진행 중인 갱신이 끝나길 기다린다.
            renewer.join(timeout=30)
        try:
            self.store.release_lease(COLLECTOR_LEASE_KEY, self.process_id)
        except Exception:  # noqa: BLE001 - 못 반납해도 TTL이 지나면 다른 프로세스가 이어받는다.
            logger.exception("collector lease release failed")

    def _execute_once(
        self,
        collect_limit: int | None = None,
        draft_limit: int | None = None,
        label: str = "자동 수집",
    ) -> list[str]:
        collect_limit = collect_limit or self.collect_limit
        draft_limit = draft_limit or self.draft_limit
        total_sources = self._enabled_source_count()
        started = _now()
        logger.info(
            "collector run started label=%s sources=%s collect_limit=%s draft_limit=%s",
            label,
            total_sources,
            collect_limit,
            draft_limit,
        )
        with self._state_lock:
            self._status.running = True
            self._status.active_label = label
            self._status.last_started_at = started
            self._status.last_error = None
            self._status.progress_phase = "preparing"
            self._status.progress_current = 0
            self._status.progress_total = total_sources
            self._status.progress_source_name = None
            self._status.progress_message = f"{label} 준비 중"
        self._persist_status_snapshot()

        try:
            messages = collect_and_draft_cycle(
                self.store,
                self.config_path,
                collect_limit=collect_limit,
                draft_limit=draft_limit,
                require_gemini=self.require_gemini,
                progress_callback=self._update_progress,
            )
        except Exception as exc:  # noqa: BLE001 - background worker must keep the server alive.
            messages = []
            # 공개 대시보드에 그대로 나가므로 예외 원문(DB 호스트 등)은 빼고 종류만 남긴다.
            # 원문은 바로 아래 logger.exception이 운영 로그에 남긴다(2026-12-30).
            error = f"수집 중 오류가 났습니다({type(exc).__name__}). 자세한 내용은 운영 로그에 있습니다."
            logger.exception("collector run failed label=%s", label)
            with self._state_lock:
                self._status.last_error = error
        else:
            error = None
        finally:
            finished = _now()
            if label == "자동 수집" and not error:
                self.store.set_app_metadata(LAST_AUTO_COLLECT_FINISHED_AT_KEY, finished)
            with self._state_lock:
                self._status.running = False
                self._status.run_count += 1
                self._status.last_finished_at = finished
                if label == "자동 수집" and not error:
                    self._status.last_auto_finished_at = finished
                self._status.last_messages = messages[-12:]
                self._status.progress_phase = "error" if error else "done"
                if self._status.progress_total:
                    self._status.progress_current = self._status.progress_total
                self._status.progress_message = "수집 실패" if error else "수집 완료"
                if error:
                    self._status.last_error = error
            self._persist_status_snapshot()
            report_messages = list(messages[-12:])
            if error:
                report_messages.append(f"{label} 실패: {error}")
            self._refresh_collection_report_snapshots(report_messages, finished)
            # 회차가 펼친 힙(HTML 파싱·이미지)은 free돼도 glibc가 arena에 쥐고 있어
            # RSS가 내려가지 않는다. 회차마다 +50~150MB가 남아 512MB 한도를 넘겼다
            # (2026-08-29 OOM 재시작). 썸네일 경로에서 1건당 1MB→0.19MB로 효과가
            # 입증된 같은 호출을, 메모리를 가장 많이 쓰는 회차 끝에도 넣는다.
            # 실패해도 조용히 False를 돌려주므로 수집 결과에 영향을 주지 않는다.
            heap_released = release_free_heap()
        logger.info(
            "collector run finished label=%s error=%s messages=%s heap_released=%s",
            label,
            bool(error),
            len(messages),
            heap_released,
        )

        return messages

    def _refresh_collection_report_snapshots(self, messages: list[str], finished_at: str) -> None:
        """Keep operations reports aligned with the latest collection result."""
        refreshed_at = _parse_datetime(finished_at) or datetime.now(timezone.utc)
        if refreshed_at.tzinfo is None:
            refreshed_at = refreshed_at.replace(tzinfo=timezone.utc)
        try:
            self._persist_server_health_snapshot(refreshed_at)
            self._persist_collection_anomaly_snapshot(refreshed_at)
            self._persist_daily_report_snapshot(messages, refreshed_at)
            self._persist_operations_summary_snapshot(messages, refreshed_at)
        except Exception:  # noqa: BLE001 - report refresh must not break collection.
            logger.exception("collection report snapshot refresh failed")

    def snapshot(self) -> AutoCollectorStatus:
        thread_alive = bool(self._thread and self._thread.is_alive())
        with self._state_lock:
            return AutoCollectorStatus(
                enabled=self._status.enabled,
                running=self._status.running,
                thread_alive=thread_alive,
                interval_seconds=self._status.interval_seconds,
                collect_limit=self._status.collect_limit,
                draft_limit=self._status.draft_limit,
                require_gemini=self._status.require_gemini,
                run_count=self._status.run_count,
                last_started_at=self._status.last_started_at,
                last_finished_at=self._status.last_finished_at,
                last_auto_finished_at=self._status.last_auto_finished_at,
                next_run_at=self._status.next_run_at,
                last_error=self._status.last_error,
                last_messages=list(self._status.last_messages),
                active_label=self._status.active_label,
                progress_phase=self._status.progress_phase,
                progress_current=self._status.progress_current,
                progress_total=self._status.progress_total,
                progress_source_name=self._status.progress_source_name,
                progress_message=self._status.progress_message,
            )

    def _loop(self) -> None:
        if self._startup_catchup_needed():
            logger.info("auto collector startup catch-up run requested last_auto_finished_at=%s", self._status.last_auto_finished_at)
            self._set_next_run_at(datetime.now(timezone.utc), message="누락 자동 수집 보정 중")
            self.run_once()

        self._run_maintenance_if_due(force=True)

        while not self._stop_event.is_set():
            if not self.snapshot().enabled:
                break
            next_run_at = _next_hourly_run_at()
            wait_seconds = _wait_seconds_until(next_run_at)
            self._set_next_run_at(next_run_at, message="다음 정각 자동 수집 대기 중")
            logger.info("auto collector waiting for hourly run wait_seconds=%s next_run_at=%s", wait_seconds, next_run_at.isoformat())
            while not self._stop_event.is_set():
                remaining = _wait_seconds_until(next_run_at)
                if remaining <= 0:
                    break
                if self._stop_event.wait(min(remaining, self._maintenance_poll_seconds())):
                    break
                self._run_maintenance_if_due()
            if self._stop_event.is_set():
                break

            self.run_once()
            self._run_maintenance_if_due(force=True)

    def _set_next_run_at(self, next_run_at: datetime, message: str | None = None) -> None:
        with self._state_lock:
            self._status.next_run_at = next_run_at.astimezone(timezone.utc).isoformat()
            if message and not self._status.running:
                self._status.progress_message = message
        self._persist_status_snapshot()

    def _update_progress(self, event: dict[str, object]) -> None:
        with self._state_lock:
            if "phase" in event:
                self._status.progress_phase = str(event["phase"])
            if "current" in event:
                self._status.progress_current = max(0, int(event["current"] or 0))
            if "total" in event:
                self._status.progress_total = max(0, int(event["total"] or 0))
            if "source_name" in event:
                self._status.progress_source_name = str(event["source_name"] or "")
            if "message" in event:
                self._status.progress_message = str(event["message"] or "")
        self._persist_status_snapshot()

    def _enabled_source_count(self) -> int:
        try:
            return len([source for source in load_sources(self.config_path) if source.enabled])
        except Exception:  # noqa: BLE001 - progress should still render even if config is temporarily invalid.
            logger.exception("enabled source count failed config=%s", self.config_path)
            return 0

    def _persist_status_snapshot(self) -> None:
        try:
            with self._state_lock:
                payload = {
                    "enabled": self._status.enabled,
                    "running": self._status.running,
                    "thread_alive": bool(self._thread and self._thread.is_alive()),
                    "interval_seconds": self._status.interval_seconds,
                    "collect_limit": self._status.collect_limit,
                    "draft_limit": self._status.draft_limit,
                    "require_gemini": self._status.require_gemini,
                    "active_label": self._status.active_label or "",
                    "progress_current": self._status.progress_current,
                    "progress_total": self._status.progress_total,
                    "progress_message": self._status.progress_message,
                    "progress_source_name": self._status.progress_source_name or "",
                    "progress_phase": self._status.progress_phase,
                    "last_error": self._status.last_error,
                    "last_started_at": self._status.last_started_at,
                    "last_finished_at": self._status.last_finished_at,
                    "last_auto_finished_at": self._status.last_auto_finished_at,
                    "next_run_at": self._status.next_run_at,
                    "run_count": self._status.run_count,
                    "status_updated_at": _now(),
                }
            self.store.set_app_metadata(AUTO_COLLECT_STATUS_KEY, json.dumps(payload, ensure_ascii=False))
        except Exception:  # noqa: BLE001 - status persistence should not stop collection.
            logger.exception("auto collector status snapshot persistence failed")

    def _startup_catchup_needed(self) -> bool:
        if not env_bool(STARTUP_CATCHUP_ENV, True):
            return False
        return _should_run_startup_catchup(
            self._status.last_auto_finished_at,
            interval_seconds=self.interval_seconds,
        )

    def _maintenance_poll_seconds(self) -> int:
        base_seconds = max(60, min(_auto_queue_drain_interval_seconds(), _auto_recovery_interval_seconds(), 600))
        if self._next_maintenance_at:
            # 내림(int)하면 0.x초 일찍 깨 '아직 아님'으로 건너뛰고, 그다음엔 남은 시간이 0이라 기본 600초를 더 잤다.
            remaining = math.ceil((self._next_maintenance_at - datetime.now(timezone.utc)).total_seconds())
            if remaining > 0:
                return max(1, min(base_seconds, remaining))
        return base_seconds

    def _run_maintenance_if_due(self, force: bool = False) -> None:
        now = datetime.now(timezone.utc)
        if self._next_maintenance_at and not force and now < self._next_maintenance_at:
            return
        self._next_maintenance_at = self._next_maintenance_after(now)
        if not self._run_lock.acquire(blocking=False):
            logger.info("auto maintenance skipped collector busy")
            return
        try:
            if not self._acquire_collector_lease():
                logger.info("auto maintenance skipped another process holds lease")
                return
            try:
                self._execute_maintenance_once(now)
            except Exception as exc:  # noqa: BLE001 - maintenance failures must not stop the collector thread.
                logger.exception("auto maintenance failed")
                with self._state_lock:
                    self._status.last_error = f"자동 유지보수 실패: {type(exc).__name__} — 자세한 내용은 운영 로그에 있습니다."
                    if not self._status.running:
                        self._status.progress_message = "자동 유지보수 재시도 대기 중"
                self._persist_status_snapshot()
            finally:
                self._release_collector_lease()
        finally:
            self._run_lock.release()

    def _next_maintenance_after(self, now: datetime) -> datetime:
        interval = min(_auto_queue_drain_interval_seconds(), _auto_recovery_interval_seconds())
        next_at = now + timedelta(seconds=interval)
        if env_bool(AUTO_QUEUE_DRAIN_ENV, True):
            cooldown_until = gemini_cooldown_until(self.store)
            if cooldown_until:
                cooldown_at = cooldown_until.astimezone(timezone.utc)
                if now < cooldown_at < next_at:
                    return cooldown_at
            ready_recheck_at = self._queue_ready_recheck_at(now)
            if ready_recheck_at and ready_recheck_at < next_at:
                next_at = ready_recheck_at
        return next_at

    def _queue_ready_recheck_at(self, now: datetime) -> datetime | None:
        try:
            retry_due = int(self.store.draft_generation_failure_summary(limit=1).get("due") or 0)
        except Exception as exc:  # noqa: BLE001 - scheduling should stay conservative if diagnostics fail.
            logger.warning("auto queue retry due check failed error=%s", exc)
            return None
        if retry_due <= 0:
            return None
        return now + timedelta(seconds=_auto_queue_drain_ready_recheck_seconds())

    def _execute_maintenance_once(self, now: datetime) -> None:
        messages: list[str] = []

        def _health_messages() -> list[str]:
            report = self._persist_server_health_snapshot(now)
            if report.get("status_level") == "error":
                return [f"서버 상태 확인 필요: {report.get('message')}"]
            return []

        def _anomaly_messages() -> list[str]:
            report = self._persist_collection_anomaly_snapshot(now)
            if report.get("issue_count"):
                return [f"수집 이상치 {report.get('issue_count')}건 감지"]
            return []

        def _asset_messages() -> list[str]:
            cleanup = prune_decorative_press_release_assets(self.store)
            if cleanup["deleted"]:
                return [f"보도자료 장식 이미지 {cleanup['deleted']}건 정리"]
            return []

        def _as_messages(value: object) -> list[str]:
            if not value:
                return []
            if isinstance(value, list):
                return [str(item) for item in value]
            return [str(value)]

        # 각 단계를 독립적으로 실행한다. 한 단계가 실패해도 나머지 유지보수는 계속된다.
        steps = [
            ("서버 상태 점검", _health_messages),
            ("수집 이상치 점검", _anomaly_messages),
            ("중복 제거", lambda: _as_messages(self._deduplicate_press_releases_once())),
            ("초안 실패 정리", lambda: _as_messages(self._cleanup_stale_draft_failures_once())),
            ("운영 이벤트 정리", lambda: _as_messages(self._prune_old_operation_events_once(now))),
            ("수집 이력 정리", lambda: _as_messages(self._prune_old_source_collection_runs_once())),
            ("장식 이미지 정리", _asset_messages),
            ("소스 복구", lambda: _as_messages(self._recover_failed_sources_once())),
            ("대기열 처리", lambda: _as_messages(self._drain_pending_queue_once())),
            ("URL 후보 탐색", lambda: _as_messages(self._discover_fallback_url_candidates_once())),
            ("백업 생성", lambda: _as_messages(self._create_backup_if_needed_once(now))),
            ("오래된 백업 정리", lambda: _as_messages(self._prune_old_backups_once())),
            ("오래된 카드뉴스 정리", lambda: _as_messages(self._prune_old_card_news_once())),
            ("백업 검증", lambda: _as_messages(self._verify_latest_backup_once())),
            ("테이블 크기 점검", lambda: _as_messages(self._check_table_sizes_once())),
        ]
        for label, step in steps:
            try:
                messages.extend(step())
            except Exception as exc:  # noqa: BLE001 - 한 단계 실패가 전체 유지보수를 멈추지 않게 한다.
                logger.exception("auto maintenance step failed step=%s", label)
                messages.append(f"{label} 실패: {type(exc).__name__}")

        for snapshot_label, snapshot in (
            ("일일 리포트", lambda: self._persist_daily_report_snapshot(messages, now)),
            ("운영 요약", lambda: self._persist_operations_summary_snapshot(messages, now)),
        ):
            try:
                snapshot()
            except Exception:  # noqa: BLE001 - 스냅샷 기록 실패도 전체를 막지 않는다.
                logger.exception("auto maintenance snapshot failed step=%s", snapshot_label)

    def _persist_server_health_snapshot(self, now: datetime) -> dict[str, object]:
        started = now
        checks: list[dict[str, object]] = []
        status_level = "ok"
        message = "서버 내부 점검 정상"
        try:
            with self.store.connect() as conn:
                conn.execute("SELECT 1").fetchone()
            checks.append({"name": "database", "ok": True, "message": "DB 연결 정상"})
        except Exception as exc:  # noqa: BLE001 - health snapshot should report errors without stopping maintenance.
            status_level = "error"
            message = f"DB 연결 실패: {type(exc).__name__}"
            checks.append({"name": "database", "ok": False, "message": message})

        with self._state_lock:
            status_updated_at = _parse_datetime(self._status.last_finished_at or self._status.last_started_at)
            collector_enabled = self._status.enabled
            collector_running = self._status.running
            collector_thread_alive = bool(self._thread and self._thread.is_alive())
        if collector_enabled and not collector_running and status_updated_at:
            stale_minutes = int((started - status_updated_at.astimezone(timezone.utc)).total_seconds() // 60)
            if stale_minutes >= 120:
                status_level = "warning" if status_level == "ok" else status_level
                checks.append({"name": "auto_collector", "ok": False, "message": f"자동 수집 최근 실행 후 {stale_minutes}분 경과"})
            elif not collector_thread_alive:
                status_level = "warning" if status_level == "ok" else status_level
                checks.append({"name": "auto_collector", "ok": False, "message": "자동 수집 백그라운드 스레드 중단"})
            else:
                checks.append({"name": "auto_collector", "ok": True, "message": "자동 수집 상태 정상"})
        elif collector_enabled and collector_running:
            checks.append({"name": "auto_collector", "ok": True, "message": "자동 수집 실행 중"})
        elif collector_enabled and not collector_thread_alive:
            status_level = "warning" if status_level == "ok" else status_level
            checks.append({"name": "auto_collector", "ok": False, "message": "자동 수집 백그라운드 스레드 미시작"})
        elif not collector_enabled:
            status_level = "warning" if status_level == "ok" else status_level
            checks.append({"name": "auto_collector", "ok": False, "message": "자동 수집 꺼짐"})

        public_url = os.getenv(PUBLIC_URL_ENV, "").strip().rstrip("/")
        if public_url:
            health_url = f"{public_url}/healthz"
            try:
                response = httpx.get(health_url, timeout=5)
                response.raise_for_status()
                checks.append({"name": "public_url", "ok": True, "message": f"외부 healthz {response.status_code}"})
            except Exception as exc:  # noqa: BLE001 - public check is diagnostic only.
                status_level = "warning" if status_level == "ok" else status_level
                checks.append({"name": "public_url", "ok": False, "message": f"외부 healthz 실패: {type(exc).__name__}"})

        payload = {
            "updated_at": started.isoformat(),
            "status_level": status_level,
            "status_label": "정상" if status_level == "ok" else ("확인 필요" if status_level == "error" else "주의"),
            "message": message,
            "checks": checks,
        }
        self.store.set_app_metadata(AUTO_SERVER_HEALTH_STATUS_KEY, json.dumps(payload, ensure_ascii=False))
        return payload

    def _persist_collection_anomaly_snapshot(self, now: datetime) -> dict[str, object]:
        report = _collection_anomaly_snapshot(self.store, self.config_path, now=now)
        self.store.set_app_metadata(AUTO_COLLECTION_ANOMALY_STATUS_KEY, json.dumps(report, ensure_ascii=False))
        return report

    def _deduplicate_press_releases_once(self) -> str | None:
        if not env_bool(AUTO_DEDUPLICATE_ENV, True):
            return None
        limit = env_int(AUTO_DEDUPLICATE_LIMIT_ENV, 50, minimum=0)
        if limit <= 0:
            return None
        result = self.store.deduplicate_press_releases(limit=limit)
        payload = {"updated_at": _now(), **result}
        self.store.set_app_metadata(AUTO_DEDUPLICATE_STATUS_KEY, json.dumps(payload, ensure_ascii=False))
        merged = int(result.get("merged") or 0)
        skipped = int(result.get("skipped") or 0)
        if merged:
            return f"중복 원문 자동 정리 {merged}건"
        if skipped:
            return f"중복 원문 {skipped}건은 초안 충돌로 보류"
        return None

    def _cleanup_stale_draft_failures_once(self) -> str | None:
        result = self.store.cleanup_stale_draft_generation_failures()
        drafted_resolved = int(result.get("drafted_resolved") or 0)
        duplicate_resolved = int(result.get("duplicate_resolved") or 0)
        total = drafted_resolved + duplicate_resolved
        if total <= 0:
            return None
        return f"초안 실패 기록 자동 정리 {total}건"

    def _prune_old_operation_events_once(self, now: datetime) -> str | None:
        retention_days = env_int(
            OPERATION_EVENT_RETENTION_DAYS_ENV,
            DEFAULT_OPERATION_EVENT_RETENTION_DAYS,
            minimum=1,
        )
        cutoff = (now - timedelta(days=retention_days)).isoformat()
        deleted = self.store.prune_operation_events(cutoff)
        if deleted <= 0:
            return None
        return f"운영 변경 이력 {deleted}건 자동 정리"

    def _prune_old_source_collection_runs_once(self) -> str | None:
        """수집 이력을 소스별 최근 N건으로 하드 바운드한다(2026-08-12 egress 사건 ②).

        테이블 크기 자체를 묶어, 이 테이블을 무심코 전량 당기는 쿼리가 생겨도
        요청당 인출량이 무한히 커지지 않게 한다. 0이면 끈다.
        """
        keep = env_int(
            SOURCE_RUN_KEEP_PER_SOURCE_ENV,
            DEFAULT_SOURCE_RUN_KEEP_PER_SOURCE,
            minimum=0,
        )
        if keep <= 0:
            return None
        deleted = self.store.prune_source_collection_runs(keep)
        if deleted <= 0:
            return None
        logger.info("source collection runs pruned deleted=%s keep_per_source=%s", deleted, keep)
        return f"수집 이력 {deleted}건 자동 정리(소스별 최근 {keep}건 유지)"

    def _check_table_sizes_once(self) -> str | None:
        """감시 테이블의 행 수를 재서 임계를 넘으면 경보한다(2026-08-12 egress 사건 ③).

        커지는 테이블은 egress 사고의 선행 지표다 — 다음번엔 Supabase 메일이 아니라
        이 점검이 먼저 알린다. 스냅샷은 운영/헬스 화면이 읽어 간다.
        """
        threshold = env_int(
            TABLE_SIZE_WARN_THRESHOLD_ENV,
            DEFAULT_TABLE_SIZE_WARN_THRESHOLD,
            minimum=1,
        )
        counts = self.store.table_row_counts(list(_MONITORED_TABLES))
        if not counts:
            return None
        over = {name: n for name, n in counts.items() if n >= threshold}
        payload = {
            "updated_at": _now(),
            "threshold": threshold,
            "counts": counts,
            "over_threshold": sorted(over),
        }
        self.store.set_app_metadata(
            TABLE_SIZE_STATUS_KEY, json.dumps(payload, ensure_ascii=False)
        )
        if not over:
            return None
        detail = ", ".join(f"{name} {counts[name]:,}행" for name in sorted(over))
        logger.warning(
            "table size over threshold threshold=%s tables=%s", threshold, detail
        )
        return f"테이블 크기 경보(임계 {threshold:,}): {detail}"

    def _recover_failed_sources_once(self) -> list[str]:
        limit = env_int(AUTO_RECOVERY_LIMIT_ENV, 5, minimum=0)
        if limit <= 0:
            return []
        candidates = _source_recovery_candidates(self.store, self.config_path, limit)
        if not candidates:
            return []
        messages: list[str] = []
        retention_cutoff = collection_retention_cutoff_date()
        logger.info("auto recovery source recheck started sources=%s", len(candidates))
        for candidate in candidates:
            source = candidate.source
            prefix = {
                "quiet": "업무일 무수집 보정 점검",
                "focused": "이상치 집중 재수집",
            }.get(candidate.reason, "자동 복구 재검증")
            try:
                releases = collect_source_with_fallback(source, limit=max(5, min(self.collect_limit, 10)))
                releases = catch_up_next_pages(
                    self.store, source, releases, limit=max(5, min(self.collect_limit, 10))
                )
            except Exception as exc:  # noqa: BLE001 - recovery should record and continue per source.
                failure_stage, failure_reason = classify_collection_failure(exc)
                message = f"{source.name} {prefix} 실패: {type(exc).__name__}: {exc}"
                self.store.record_source_collection_status(
                    source.id,
                    source.name,
                    "failed",
                    message,
                    failure_stage=failure_stage,
                    failure_reason=failure_reason,
                )
                messages.append(message)
                logger.warning("auto recovery source recheck failed source_id=%s error=%s", source.id, exc)
                continue

            retained_releases, source_skipped = filter_releases_by_retention(releases, retention_cutoff)
            inserted = 0
            for release in retained_releases:
                if self.store.add_press_release(release):
                    inserted += 1
            repaired_dates = repair_missing_published_dates(self.store, source, limit=max(5, min(self.collect_limit, 10)))
            message = (
                f"{source.name} {prefix} 통과: "
                f"원문 {len(releases)}건, 새로 저장 {inserted}건"
            )
            if source_skipped:
                message += f", 보관 제외 {source_skipped}건"
            if repaired_dates:
                message += f", 게시일 보정 {repaired_dates}건"
            self.store.record_source_collection_status(
                source.id,
                source.name,
                "ok",
                message.removeprefix(f"{source.name} "),
                releases_found=len(releases),
                inserted_count=inserted,
                repaired_dates=repaired_dates,
            )
            messages.append(message)
        if messages:
            self.store.set_app_metadata(
                AUTO_RECOVERY_STATUS_KEY,
                json.dumps({"updated_at": _now(), "messages": messages[-10:]}, ensure_ascii=False),
            )
        return messages

    def _discover_fallback_url_candidates_once(self) -> list[str]:
        limit = env_int(AUTO_URL_DISCOVERY_LIMIT_ENV, 3, minimum=0)
        if limit <= 0:
            return []
        candidates = _url_discovery_candidates(self.store, self.config_path, limit)
        if not candidates:
            return []
        discoveries: list[dict[str, object]] = []
        messages: list[str] = []
        for source in candidates:
            urls = _discover_candidate_urls(source)
            if not urls:
                continue
            discoveries.append(
                {
                    "source_id": source.id,
                    "source_name": source.name,
                    "urls": urls,
                }
            )
            messages.append(f"{source.name} 대체 URL 후보 {len(urls)}개 발견")
        if discoveries:
            self.store.set_app_metadata(
                AUTO_URL_DISCOVERY_STATUS_KEY,
                json.dumps({"updated_at": _now(), "discoveries": discoveries[-10:]}, ensure_ascii=False),
            )
        return messages

    def _verify_latest_backup_once(self) -> str | None:
        if not env_bool(AUTO_BACKUP_VERIFY_ENV, True):
            return None
        backup_dir = env_path("NEWS_SUMMARY_BACKUP_DIR", "data/backups")
        latest_backup = _latest_backup_file(backup_dir)
        # 검증은 압축을 통째로 풀어 CRC를 보고(testzip), Postgres면 덤프 전체를
        # json.load 한다. 그런데 백업은 24시간마다 만들어지는데 이 단계는 유지보수
        # 주기(15분)마다 돈다 — **같은 파일을 하루 96번** 그렇게 했다. 파일이 그대로면
        # 결과도 그대로다. 다만 디스크 손상까지 영영 못 보면 안 되므로 하루에 한 번은
        # 다시 본다(2026-08-11 감사).
        if latest_backup and (skipped := self._recent_backup_verification(latest_backup)):
            return None if skipped.get("ok") else f"백업 자동 검증 확인 필요: {skipped.get('message')}"
        result = verify_backup(latest_backup) if latest_backup else {
            "ok": False,
            "status_label": "백업 없음",
            "message": "검증할 백업 파일이 없습니다.",
            "checked_sqlite": False,
        }
        payload = {
            "updated_at": _now(),
            "backup_name": latest_backup.name if latest_backup else "",
            "backup_fingerprint": _backup_fingerprint(latest_backup) if latest_backup else "",
            **result,
        }
        self.store.set_app_metadata(AUTO_BACKUP_VERIFY_STATUS_KEY, json.dumps(payload, ensure_ascii=False))
        if result.get("ok"):
            return None
        return f"백업 자동 검증 확인 필요: {result.get('message')}"

    def _recent_backup_verification(self, backup_path: Path) -> dict | None:
        """같은 파일을 최근에 검증했으면 그 결과를 돌려준다(없으면 None)."""
        raw = self.store.get_app_metadata(AUTO_BACKUP_VERIFY_STATUS_KEY)
        if not raw:
            return None
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("backup_fingerprint") != _backup_fingerprint(backup_path):
            return None
        checked_at = _parse_datetime(str(payload.get("updated_at") or ""))
        if checked_at is None:
            return None
        if datetime.now(timezone.utc) - checked_at > timedelta(hours=BACKUP_REVERIFY_HOURS):
            return None
        return payload

    def _create_backup_if_needed_once(self, now: datetime) -> str | None:
        if not env_bool(AUTO_BACKUP_CREATE_ENV, True):
            return None
        backup_dir = env_path("NEWS_SUMMARY_BACKUP_DIR", "data/backups")
        latest_backup = _latest_backup_file(backup_dir)
        max_age_hours = env_int(AUTO_BACKUP_MAX_AGE_HOURS_ENV, 24, minimum=1)
        if latest_backup and not _backup_is_stale(latest_backup, now, max_age_hours):
            return None
        try:
            backup_path = create_backup(PROJECT_ROOT, self.store.path, backup_dir)
        except Exception as exc:  # noqa: BLE001 - maintenance should report backup failures without stopping.
            logger.exception("auto backup creation failed")
            return f"자동 백업 생성 실패: {type(exc).__name__}: {exc}"
        reason = "백업 없음" if not latest_backup else f"최근 백업 {max_age_hours}시간 초과"
        logger.info("auto backup created path=%s reason=%s", backup_path, reason)
        return f"자동 백업 생성: {backup_path.name} ({reason})"

    def _prune_old_card_news_once(self) -> str | None:
        """오래된 카드뉴스를 그림·행 함께 지운다. 한 장 카드 실측으로 하루 약 0.6MB다."""
        keep_days = env_int(CARD_NEWS_KEEP_DAYS_ENV, 30, minimum=0)
        if keep_days <= 0:
            return None
        backup_dir = env_path("NEWS_SUMMARY_BACKUP_DIR", "data/backups")
        root = env_path("NEWS_SUMMARY_CARDNEWS_DIR", str(backup_dir.parent / "cardnews"))
        # store를 함께 넘겨 그림과 세트 행이 같이 걷히게 한다 — 그림만 지우면
        # 주민 화면에 제목만 있고 카드가 없는 기사가 남는다(2026-08-11 재현).
        removed = prune_old_dates(root, keep_days, self.store)
        if not removed:
            return None
        logger.info("card news pruned days=%s keep=%s", removed, keep_days)
        return f"오래된 카드뉴스 {removed}일분 정리"

    def _prune_old_backups_once(self) -> str | None:
        keep_count = env_int(AUTO_BACKUP_KEEP_COUNT_ENV, 7, minimum=0)
        if keep_count <= 0:
            return None
        backup_dir = env_path("NEWS_SUMMARY_BACKUP_DIR", "data/backups")
        files = _backup_files_newest_first(backup_dir)
        old_files = files[keep_count:]
        if not old_files:
            return None
        deleted = 0
        failed = 0
        for path in old_files:
            try:
                path.unlink()
                deleted += 1
            except OSError as exc:
                failed += 1
                logger.warning("auto backup prune failed path=%s error=%s", path, exc)
        if failed:
            return f"오래된 백업 자동 정리 {deleted}개 완료, {failed}개 실패"
        logger.info("auto backup pruned deleted=%s keep=%s dir=%s", deleted, keep_count, backup_dir)
        return f"오래된 백업 자동 정리 {deleted}개"

    def _drain_pending_queue_once(self) -> list[str]:
        if not env_bool(AUTO_QUEUE_DRAIN_ENV, True):
            return []
        limit = env_int(AUTO_QUEUE_DRAIN_LIMIT_ENV, 25, minimum=0)
        if limit <= 0:
            return []
        pending_total = int(self.store.pending_press_release_summary(limit=1).get("total") or 0)
        if pending_total <= 0:
            return []
        failure_before = self.store.draft_generation_failure_summary(limit=1)
        logger.info("auto queue drain started pending=%s limit=%s", pending_total, limit)
        messages = draft_pending_releases(self.store, limit=limit, require_gemini=self.require_gemini)
        pending_after = int(self.store.pending_press_release_summary(limit=1).get("total") or 0)
        failure_after = self.store.draft_generation_failure_summary(limit=1)
        processed_count = max(_created_draft_message_count(messages), pending_total - pending_after, 0)
        self.store.set_app_metadata(
            AUTO_QUEUE_DRAIN_STATUS_KEY,
            json.dumps(
                {
                    "updated_at": _now(),
                    "queue_pending_before": pending_total,
                    "queue_pending_after": pending_after,
                    "queue_processed_count": processed_count,
                    "queue_failure_before": int(failure_before.get("total") or 0),
                    "queue_failure_after": int(failure_after.get("total") or 0),
                    "queue_retry_due_before": int(failure_before.get("due") or 0),
                    "queue_retry_due_after": int(failure_after.get("due") or 0),
                    "queue_drain_messages": messages[-10:],
                },
                ensure_ascii=False,
            ),
        )
        return [
            f"Gemini 미변환 큐 자동 소진: 대기 {pending_total}건, 처리 {processed_count}건, 남음 {pending_after}건"
        ] + messages

    def _persist_daily_report_snapshot(self, messages: list[str], now: datetime) -> None:
        report = _daily_report_snapshot(self.store, now=now, messages=messages)
        self.store.set_app_metadata(AUTO_DAILY_REPORT_KEY, json.dumps(report, ensure_ascii=False))

    def _persist_operations_summary_snapshot(self, messages: list[str], now: datetime) -> None:
        report = _operations_summary_snapshot(self.store, now=now, messages=messages)
        self.store.set_app_metadata(AUTO_OPERATIONS_SUMMARY_STATUS_KEY, json.dumps(report, ensure_ascii=False))


def build_auto_collector_from_env(store: Store, config_path: Path) -> AutoCollector | None:
    collect_limit = env_int("NEWS_SUMMARY_AUTO_COLLECT_LIMIT", DEFAULT_AUTO_COLLECT_LIMIT)
    source_count = max(1, len([source for source in load_sources(config_path) if source.enabled]))
    default_draft_limit = max(collect_limit * source_count, 250)
    return AutoCollector(
        store=store,
        config_path=config_path,
        interval_seconds=DEFAULT_AUTO_INTERVAL_SECONDS,
        collect_limit=collect_limit,
        draft_limit=env_int("NEWS_SUMMARY_AUTO_DRAFT_LIMIT", default_draft_limit),
        require_gemini=env_bool("NEWS_SUMMARY_AUTO_REQUIRE_GEMINI", True),
        enabled=auto_collect_enabled(store),
    )


def auto_collect_enabled(store: Store) -> bool:
    stored = store.get_app_metadata(AUTO_COLLECT_ENABLED_KEY)
    if stored is not None:
        return stored.strip().lower() in {"1", "true", "yes", "on", "예", "켜기"}
    return env_bool("NEWS_SUMMARY_AUTO_COLLECT", True)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _auto_queue_drain_interval_seconds() -> int:
    return env_int(AUTO_QUEUE_DRAIN_INTERVAL_ENV, 900, minimum=60)


def _auto_queue_drain_ready_recheck_seconds() -> int:
    return env_int(AUTO_QUEUE_DRAIN_READY_RECHECK_ENV, 300, minimum=60)


def _auto_recovery_interval_seconds() -> int:
    return env_int(AUTO_RECOVERY_INTERVAL_ENV, 900, minimum=60)


def _network_failure_recheck_cooldown_seconds() -> int:
    return env_int(AUTO_NETWORK_FAILURE_RECHECK_COOLDOWN_ENV, 21600, minimum=900)


def _source_recovery_candidates(store: Store, config_path: Path, limit: int) -> list[SourceRecoveryCandidate]:
    failed = _failed_source_candidates(store, config_path, limit)
    remaining = max(0, limit - len(failed))
    focused = _focused_source_candidates(store, config_path, remaining) if remaining else []
    remaining = max(0, remaining - len(focused))
    quiet = _quiet_source_candidates(store, config_path, remaining) if remaining else []
    seen: set[str] = set()
    candidates: list[SourceRecoveryCandidate] = []
    for candidate in [*failed, *focused, *quiet]:
        if candidate.source.id in seen:
            continue
        seen.add(candidate.source.id)
        candidates.append(candidate)
    return candidates[:limit]


def _collectable_source_map(config_path: Path) -> dict[str, Source]:
    # 서버 수집·재시도 대상 소스 목록(제외 목록 반영). 화면 표시는 load_sources를 그대로 쓴다.
    excluded = collection_excluded_source_ids()
    return {
        source.id: source
        for source in load_sources(config_path)
        if source.enabled and source.id not in excluded
    }


def _failed_source_candidates(store: Store, config_path: Path, limit: int) -> list[SourceRecoveryCandidate]:
    source_map = _collectable_source_map(config_path)
    now = datetime.now(timezone.utc)
    network_cooldown = timedelta(seconds=_network_failure_recheck_cooldown_seconds())
    with store.connect() as conn:
        rows = conn.execute(
            """
            SELECT scr.source_id, scr.source_name, scr.failure_stage, scr.failure_reason, scr.checked_at
            FROM source_collection_runs scr
            JOIN (
                SELECT source_id, MAX(id) AS max_id
                FROM source_collection_runs
                GROUP BY source_id
            ) latest ON latest.max_id = scr.id
            WHERE scr.status = 'failed'
            ORDER BY scr.id DESC
            LIMIT ?
            """,
            (max(limit * 4, limit),),
        ).fetchall()
    candidates: list[SourceRecoveryCandidate] = []
    for row in rows:
        source_id = str(row["source_id"])
        if source_id not in source_map:
            continue
        stage = str(row["failure_stage"] or "")
        reason = str(row["failure_reason"] or "")
        checked_at = _parse_datetime(str(row["checked_at"] or ""))
        if is_transient_site_failure(stage, reason) and checked_at:
            elapsed = now.astimezone(timezone.utc) - checked_at.astimezone(timezone.utc)
            if elapsed < network_cooldown:
                continue
        candidates.append(SourceRecoveryCandidate(source_map[source_id], "failed"))
        if len(candidates) >= limit:
            break
    return candidates


def _quiet_source_candidates(store: Store, config_path: Path, limit: int) -> list[SourceRecoveryCandidate]:
    if limit <= 0 or not env_bool(AUTO_QUIET_SOURCE_RECHECK_ENV, True):
        return []
    now = datetime.now(LOCAL_TZ)
    today = now.date()
    holidays = retention_holidays({today.year - 1, today.year, today.year + 1})
    if not is_collection_business_day(today, holidays):
        return []
    check_hour = env_int(AUTO_QUIET_SOURCE_RECHECK_HOUR_ENV, 9, minimum=0)
    if now.hour < min(check_hour, 23):
        return []

    source_map = _collectable_source_map(config_path)
    if not source_map:
        return []
    local_start = datetime.combine(today, datetime.min.time(), tzinfo=LOCAL_TZ).astimezone(timezone.utc).isoformat()
    date_expr = (
        "REPLACE("
        "REPLACE("
        "SUBSTR(TRIM(COALESCE(NULLIF(published_at, ''), collected_at, '')), 1, 10), "
        "'.', '-'"
        "), "
        "'/', '-'"
        ")"
    )
    with store.connect() as conn:
        release_counts = {
            str(row["source_id"]): int(row["count"] or 0)
            for row in conn.execute(
                f"""
                SELECT source_id, COUNT(*) AS count
                FROM press_releases
                WHERE {date_expr} = ?
                GROUP BY source_id
                """,
                (today.isoformat(),),
            ).fetchall()
        }
        checked_today = {
            str(row["source_id"])
            for row in conn.execute(
                """
                SELECT DISTINCT source_id
                FROM source_collection_runs
                WHERE checked_at >= ?
                  AND message LIKE ?
                """,
                (local_start, "%업무일 무수집 보정%"),
            ).fetchall()
        }
        latest_statuses = {
            str(row["source_id"]): str(row["status"])
            for row in conn.execute(
                """
                SELECT scr.source_id, scr.status
                FROM source_collection_runs scr
                JOIN (
                    SELECT source_id, MAX(id) AS max_id
                    FROM source_collection_runs
                    GROUP BY source_id
                ) latest ON latest.max_id = scr.id
                """
            ).fetchall()
        }
    candidates = []
    for source in source_map.values():
        if release_counts.get(source.id, 0) > 0:
            continue
        if source.id in checked_today:
            continue
        if latest_statuses.get(source.id) == "failed":
            continue
        candidates.append(SourceRecoveryCandidate(source, "quiet"))
    return candidates[:limit]


def _focused_source_candidates(store: Store, config_path: Path, limit: int) -> list[SourceRecoveryCandidate]:
    if limit <= 0:
        return []
    focus_limit = env_int(AUTO_FOCUSED_RECRAWL_LIMIT_ENV, 3, minimum=0)
    if focus_limit <= 0:
        return []
    now = datetime.now(timezone.utc)
    anomaly_report = _collection_anomaly_snapshot(store, config_path, now=now)
    source_map = _collectable_source_map(config_path)
    local_today = now.astimezone(LOCAL_TZ).date()
    local_start = datetime.combine(local_today, datetime.min.time(), tzinfo=LOCAL_TZ).astimezone(timezone.utc).isoformat()
    with store.connect() as conn:
        checked_today = {
            str(row["source_id"])
            for row in conn.execute(
                """
                SELECT DISTINCT source_id
                FROM source_collection_runs
                WHERE checked_at >= ?
                  AND message LIKE ?
                """,
                (local_start, "%이상치 집중 재수집%"),
            ).fetchall()
        }
    candidates: list[SourceRecoveryCandidate] = []
    for issue in anomaly_report.get("issues", []):
        if not isinstance(issue, dict):
            continue
        if issue.get("type") not in {"today_zero", "drop"}:
            continue
        source_id = str(issue.get("source_id") or "")
        if source_id not in source_map or source_id in checked_today:
            continue
        candidates.append(SourceRecoveryCandidate(source_map[source_id], "focused"))
        if len(candidates) >= min(limit, focus_limit):
            break
    return candidates


def _url_discovery_candidates(store: Store, config_path: Path, limit: int) -> list[Source]:
    source_map = _collectable_source_map(config_path)
    if not source_map:
        return []
    with store.connect() as conn:
        latest_rows = conn.execute(
            """
            SELECT scr.*
            FROM source_collection_runs scr
            JOIN (
                SELECT source_id, MAX(id) AS max_id
                FROM source_collection_runs
                GROUP BY source_id
            ) latest ON latest.max_id = scr.id
            WHERE scr.status = 'failed'
            ORDER BY scr.id DESC
            LIMIT ?
            """,
            (max(limit * 3, limit),),
        ).fetchall()
    # 유지보수는 하루 96회 돈다 — 여기서 전량을 끌면 그 자체가 전송량이다.
    status_rows = store.recent_source_run_statuses()
    consecutive_failures = _consecutive_failure_counts(status_rows)
    candidates = []
    structural_stages = {"사이트 구조 변경", "수집 처리", "자료 파싱", "HTTP 상태 오류", "사이트 접속", "DNS 조회"}
    for row in latest_rows:
        source_id = str(row["source_id"])
        if source_id not in source_map:
            continue
        if consecutive_failures.get(source_id, 0) < 3:
            continue
        if str(row["failure_stage"] or "") not in structural_stages:
            continue
        candidates.append(source_map[source_id])
        if len(candidates) >= limit:
            break
    return candidates


def _consecutive_failure_counts(rows) -> dict[str, int]:
    counts: dict[str, int] = {}
    stopped_sources: set[str] = set()
    for row in rows:
        source_id = str(row["source_id"])
        if source_id in stopped_sources:
            continue
        if str(row["status"]) == "failed":
            counts[source_id] = counts.get(source_id, 0) + 1
        else:
            stopped_sources.add(source_id)
    return counts


def _discover_candidate_urls(source: Source, limit: int = 5) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    keywords = ("보도자료", "시정뉴스", "군정뉴스", "군정소식", "시정소식", "새소식", "뉴스")
    with httpx.Client(timeout=8, follow_redirects=True, verify=source.verify_ssl) as client:
        for home_url in _source_home_urls(source):
            try:
                response = client.get(home_url)
                response.raise_for_status()
            except Exception as exc:  # noqa: BLE001 - discovery is best-effort diagnostics.
                logger.info("url discovery homepage failed source_id=%s url=%s error=%s", source.id, home_url, exc)
                continue
            soup = BeautifulSoup(response.text, "html.parser")
            for node in soup.select("a[href]"):
                href = str(node.get("href") or "").strip()
                text = " ".join(node.get_text(" ").split())
                haystack = f"{text} {href}"
                if not any(keyword in haystack for keyword in keywords):
                    continue
                candidate_url = urljoin(str(response.url), href)
                if not _same_host(candidate_url, home_url):
                    continue
                normalized = candidate_url.split("#", 1)[0]
                if normalized in seen:
                    continue
                seen.add(normalized)
                urls.append(normalized)
                if len(urls) >= limit:
                    return urls
    return urls


def _source_home_urls(source: Source) -> list[str]:
    raw_urls = [source.base_url, source.list_url, source.feed_url]
    homes: list[str] = []
    seen: set[str] = set()
    for raw_url in raw_urls:
        if not raw_url:
            continue
        parsed = urlparse(raw_url)
        if not parsed.scheme or not parsed.netloc:
            continue
        for candidate in (raw_url, f"{parsed.scheme}://{parsed.netloc}/"):
            if candidate not in seen:
                seen.add(candidate)
                homes.append(candidate)
    return homes


def _same_host(url: str, base_url: str) -> bool:
    parsed = urlparse(url)
    base = urlparse(base_url)
    return bool(parsed.scheme and parsed.netloc and parsed.netloc == base.netloc)


def _backup_fingerprint(backup_path: Path) -> str:
    """같은 파일인지 가리는 지문. 이름만 보면 덮어쓴 백업을 못 알아본다."""
    try:
        stat = backup_path.stat()
    except OSError:
        return ""
    return f"{backup_path.name}:{stat.st_size}:{int(stat.st_mtime)}"


def _latest_backup_file(backup_dir: Path) -> Path | None:
    files = _backup_files_newest_first(backup_dir)
    if not files:
        return None
    return files[0]


def _backup_files_newest_first(backup_dir: Path) -> list[Path]:
    if not backup_dir.exists():
        return []
    return sorted(
        [path for path in backup_dir.glob("*.zip") if path.is_file()],
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )


def _backup_is_stale(backup_path: Path, now: datetime, max_age_hours: int) -> bool:
    try:
        modified_at = datetime.fromtimestamp(backup_path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return True
    return now.astimezone(timezone.utc) - modified_at >= timedelta(hours=max_age_hours)


def _collection_anomaly_snapshot(store: Store, config_path: Path, *, now: datetime) -> dict[str, object]:
    local_now = now.astimezone(LOCAL_TZ)
    today = local_now.date()
    holidays = retention_holidays({today.year - 1, today.year, today.year + 1})
    is_business_day = is_collection_business_day(today, holidays)
    check_hour = env_int(AUTO_ANOMALY_CHECK_HOUR_ENV, 10, minimum=0)
    enabled_sources = {source.id: source for source in load_sources(config_path) if source.enabled}
    if not enabled_sources:
        return {
            "updated_at": now.isoformat(),
            "status_level": "warning",
            "status_label": "소스 없음",
            "issue_count": 0,
            "issues": [],
        }

    cutoff = collection_retention_cutoff_date(today=today)
    date_expr = _press_release_date_expr()
    with store.connect() as conn:
        rows = conn.execute(
            f"""
            SELECT source_id, {date_expr} AS release_date, COUNT(*) AS count
            FROM press_releases
            WHERE {date_expr} >= ?
            GROUP BY source_id, {date_expr}
            """,
            (cutoff.isoformat(),),
        ).fetchall()

    counts: dict[str, dict[str, int]] = {}
    for row in rows:
        source_id = str(row["source_id"])
        release_date = str(row["release_date"] or "")
        if not source_id or not release_date:
            continue
        counts.setdefault(source_id, {})[release_date] = int(row["count"] or 0)

    issues: list[dict[str, object]] = []
    for source_id, source in enabled_sources.items():
        by_date = counts.get(source_id, {})
        today_count = by_date.get(today.isoformat(), 0)
        baseline_values = [
            count
            for release_date, count in by_date.items()
            if release_date != today.isoformat() and count > 0
        ]
        if not baseline_values:
            continue
        average = sum(baseline_values) / len(baseline_values)
        if is_business_day and local_now.hour >= min(check_hour, 23) and today_count == 0 and average >= 1:
            issues.append(
                {
                    "source_id": source_id,
                    "source_name": source.name,
                    "type": "today_zero",
                    "label": "오늘 0건",
                    "today_count": today_count,
                    "average": round(average, 1),
                }
            )
        elif is_business_day and local_now.hour >= min(check_hour + 3, 23) and average >= 2 and today_count < max(1, average * 0.3):
            issues.append(
                {
                    "source_id": source_id,
                    "source_name": source.name,
                    "type": "drop",
                    "label": "평소 대비 급감",
                    "today_count": today_count,
                    "average": round(average, 1),
                }
            )
        elif average >= 2 and today_count >= max(10, average * 4):
            issues.append(
                {
                    "source_id": source_id,
                    "source_name": source.name,
                    "type": "spike",
                    "label": "평소 대비 급증",
                    "today_count": today_count,
                    "average": round(average, 1),
                }
            )

    issues = sorted(
        issues,
        key=lambda item: (
            {"today_zero": 0, "drop": 1, "spike": 2}.get(str(item.get("type")), 9),
            str(item.get("source_name") or ""),
        ),
    )
    status_level = "warning" if issues else "ok"
    return {
        "updated_at": now.isoformat(),
        "status_level": status_level,
        "status_label": "확인 필요" if issues else "정상",
        "issue_count": len(issues),
        "issues": issues[:20],
    }


def _operations_summary_snapshot(store: Store, *, now: datetime, messages: list[str]) -> dict[str, object]:
    local_today = now.astimezone(LOCAL_TZ).date()
    local_start = datetime.combine(local_today, datetime.min.time(), tzinfo=LOCAL_TZ).astimezone(timezone.utc).isoformat()
    date_expr = _press_release_date_expr()
    with store.connect() as conn:
        source_runs = conn.execute(
            """
            SELECT status, COUNT(*) AS count
            FROM source_collection_runs
            WHERE checked_at >= ?
            GROUP BY status
            """,
            (local_start,),
        ).fetchall()
        recovery_successes = conn.execute(
            """
            SELECT COUNT(*) AS count
            FROM source_collection_runs
            WHERE checked_at >= ?
              AND status = 'ok'
              AND (
                message LIKE '%자동 복구 재검증%'
                OR message LIKE '%업무일 무수집 보정%'
                OR message LIKE '%이상치 집중 재수집%'
              )
            """,
            (local_start,),
        ).fetchone()["count"]
        today_sources = conn.execute(
            f"""
            SELECT COUNT(DISTINCT source_id) AS count
            FROM press_releases
            WHERE {date_expr} = ?
            """,
            (local_today.isoformat(),),
        ).fetchone()["count"]
    run_counts = {str(row["status"]): int(row["count"] or 0) for row in source_runs}
    draft_failures = store.draft_generation_failure_summary(limit=1)
    anomaly_raw = store.get_app_metadata(AUTO_COLLECTION_ANOMALY_STATUS_KEY)
    dedupe_raw = store.get_app_metadata(AUTO_DEDUPLICATE_STATUS_KEY)
    server_raw = store.get_app_metadata(AUTO_SERVER_HEALTH_STATUS_KEY)
    anomaly_count = _json_int(anomaly_raw, "issue_count")
    dedupe_merged = _json_int(dedupe_raw, "merged")
    server_level = _json_str(server_raw, "status_level") or "unknown"
    return {
        "date": local_today.isoformat(),
        "updated_at": now.isoformat(),
        "source_successes": run_counts.get("ok", 0),
        "source_failures": run_counts.get("failed", 0),
        "recovery_successes": int(recovery_successes or 0),
        "today_active_sources": int(today_sources or 0),
        "draft_failures": int(draft_failures.get("total") or 0),
        "anomaly_count": anomaly_count,
        "dedupe_merged": dedupe_merged,
        "server_status_level": server_level,
        "messages": messages[-8:],
    }


def _press_release_date_expr() -> str:
    return (
        "REPLACE("
        "REPLACE("
        "SUBSTR(TRIM(COALESCE(NULLIF(published_at, ''), collected_at, '')), 1, 10), "
        "'.', '-'"
        "), "
        "'/', '-'"
        ")"
    )


def _json_int(raw_value: str | None, key: str) -> int:
    if not raw_value:
        return 0
    try:
        payload = json.loads(raw_value)
    except json.JSONDecodeError:
        return 0
    if not isinstance(payload, dict):
        return 0
    try:
        return int(payload.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def _json_str(raw_value: str | None, key: str) -> str:
    if not raw_value:
        return ""
    try:
        payload = json.loads(raw_value)
    except json.JSONDecodeError:
        return ""
    if not isinstance(payload, dict):
        return ""
    return str(payload.get(key) or "")


def _daily_report_snapshot(store: Store, *, now: datetime, messages: list[str]) -> dict[str, object]:
    today = now.astimezone(LOCAL_TZ).date().isoformat()
    with store.connect() as conn:
        releases = conn.execute(
            """
            SELECT COUNT(*) AS count
            FROM press_releases
            WHERE SUBSTR(TRIM(COALESCE(NULLIF(published_at, ''), collected_at, '')), 1, 10) = ?
            """,
            (today,),
        ).fetchone()["count"]
        drafts = conn.execute(
            """
            SELECT COUNT(*) AS count
            FROM article_drafts
            WHERE SUBSTR(TRIM(COALESCE(updated_at, created_at, '')), 1, 10) = ?
            """,
            (today,),
        ).fetchone()["count"]
        pending = conn.execute(
            """
            SELECT COUNT(*) AS count
            FROM press_releases pr
            LEFT JOIN article_drafts ad ON ad.press_release_id = pr.id
            WHERE ad.id IS NULL
            """
        ).fetchone()["count"]
        failed_sources = conn.execute(
            """
            SELECT COUNT(*) AS count
            FROM source_collection_runs scr
            JOIN (
                SELECT source_id, MAX(id) AS max_id
                FROM source_collection_runs
                GROUP BY source_id
            ) latest ON latest.max_id = scr.id
            WHERE scr.status = 'failed'
            """
        ).fetchone()["count"]
    draft_failures = store.draft_generation_failure_summary(limit=1)
    return {
        "date": today,
        "updated_at": now.astimezone(timezone.utc).isoformat(),
        "today_releases": int(releases or 0),
        "today_drafts": int(drafts or 0),
        "pending_releases": int(pending or 0),
        "failed_sources": int(failed_sources or 0),
        "draft_failures": int(draft_failures.get("total") or 0),
        "draft_retry_due": int(draft_failures.get("due") or 0),
        "messages": messages[-12:],
    }


def _next_hourly_run_at(now: datetime | None = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    if now.minute == 0 and now.second == 0 and now.microsecond == 0:
        return now
    return now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def _wait_seconds_until(target: datetime, now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    remaining = (target.astimezone(timezone.utc) - now.astimezone(timezone.utc)).total_seconds()
    if remaining <= 0:
        return 0
    return max(1, int(remaining + 0.999))


def _should_run_startup_catchup(
    last_finished_at: str | None,
    *,
    now: datetime | None = None,
    interval_seconds: int = DEFAULT_AUTO_INTERVAL_SECONDS,
) -> bool:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    local_today = now.astimezone(LOCAL_TZ).date()
    holidays = retention_holidays({local_today.year - 1, local_today.year, local_today.year + 1})
    if not is_collection_business_day(local_today, holidays):
        return False
    if not last_finished_at:
        return True

    last_finished = _parse_datetime(last_finished_at)
    if last_finished is None:
        return True
    elapsed = now.astimezone(timezone.utc) - last_finished.astimezone(timezone.utc)
    if elapsed >= timedelta(seconds=max(interval_seconds * 1.5, interval_seconds + 900)):
        return True

    last_local_date = last_finished.astimezone(LOCAL_TZ).date()
    return business_days_between(last_local_date, local_today, holidays) >= 1


def _parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed
