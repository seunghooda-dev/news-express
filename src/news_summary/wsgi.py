from __future__ import annotations

from .ops_logging import configure_logging, get_logger
from .scheduler import build_auto_collector_from_env
from .settings import env_database, env_path, load_environment
from .storage import Store
from .web import create_app


load_environment()
configure_logging()

logger = get_logger("wsgi")
store = Store(env_database())
config_path = env_path("NEWS_SUMMARY_CONFIG", "config/municipalities.yaml")
store.init_db()

auto_collector = build_auto_collector_from_env(store, config_path)
app = create_app()
app.config["AUTO_COLLECTOR"] = auto_collector

# 여기서 수집 스레드를 띄우지 않는다. gunicorn이 앱을 미리 불러온 뒤 워커를 fork하면(preload) 여기서 띄운 스레드는
# 요청을 받지 않는 부모 프로세스에 남고, 워커는 첫 요청의 ensure_running으로 또 띄워 수집 루프가 둘이 된다
# (2026-12-10 운영: 같은 수집기 토큰의 pid 62·65). 요청을 받는 프로세스의 첫 요청(/healthz 등)에서
# web.py의 _ensure_auto_collector_running이 띄운다. Render는 healthCheckPath(/healthz)로 계속 두드린다.
if auto_collector and auto_collector.snapshot().enabled:
    logger.info("auto collector will start on the first request in the serving process")
elif auto_collector:
    logger.info("auto collector prepared but disabled for wsgi app")
