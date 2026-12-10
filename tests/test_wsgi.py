from __future__ import annotations

import importlib
import sys


def test_wsgi_app_exports_health_checked_flask_app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEWS_SUMMARY_DB", str(tmp_path / "wsgi.sqlite"))
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_COLLECT", "0")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_REQUIRED", "0")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "1")

    sys.modules.pop("news_summary.wsgi", None)
    module = importlib.import_module("news_summary.wsgi")

    response = module.app.test_client().get("/healthz")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["database"] == "ok"
    assert payload["ok"] is True
    assert payload["auto_collector"] == "disabled"
    assert payload["last_auto_finished_at"] is None
    assert module.app.config["AUTO_COLLECTOR"].snapshot().enabled is False


def test_wsgi_starts_collector_only_when_the_serving_process_gets_a_request(monkeypatch, tmp_path):
    # gunicorn이 앱을 미리 불러온 뒤(preload) 워커를 fork하면, 불러올 때 띄운 수집 스레드가 요청을 받지 않는 부모에
    # 남고 워커는 첫 요청에서 또 띄워 수집 루프가 둘이 됐다(2026-12-10 운영: 같은 수집기 토큰, pid 62·65).
    import threading

    monkeypatch.setenv("NEWS_SUMMARY_DB", str(tmp_path / "wsgi_collector.sqlite"))
    monkeypatch.setenv("NEWS_SUMMARY_AUTO_COLLECT", "1")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_REQUIRED", "0")
    monkeypatch.setenv("NEWS_SUMMARY_AUTH_DISABLED", "1")
    loop_started = threading.Event()

    def fake_loop(self):
        loop_started.set()
        self._stop_event.wait(5)

    monkeypatch.setattr("news_summary.scheduler.AutoCollector._loop", fake_loop)

    sys.modules.pop("news_summary.wsgi", None)
    module = importlib.import_module("news_summary.wsgi")
    collector = module.app.config["AUTO_COLLECTOR"]
    try:
        assert collector.snapshot().enabled is True
        assert not loop_started.wait(0.3)  # 불러오기만 한 프로세스(preload 부모)는 수집 루프를 띄우지 않는다

        assert module.app.test_client().get("/healthz").status_code == 200

        assert loop_started.wait(3)  # 요청을 받은 프로세스가 띄운다
    finally:
        collector._stop_event.set()
