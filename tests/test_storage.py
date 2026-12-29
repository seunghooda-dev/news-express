from pathlib import Path
from uuid import uuid4

from news_summary.models import ArticleDraft, PressRelease, PressReleaseAsset
from news_summary.storage import INDEX_STATEMENTS, POSTGRES_SCHEMA_INIT_LOCK_ID, Store


def _index_name(statement: str) -> str:
    marker = "CREATE INDEX IF NOT EXISTS "
    assert statement.startswith(marker)
    return statement.removeprefix(marker).split(" ", 1)[0]


def test_has_pending_press_release_follows_draft_existence():
    """헬스체크가 쓰는 가벼운 존재 확인 — 초안이 없는 원문이 있을 때만 True다."""
    db_path = Path(f"data/.test_has_pending_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    assert store.has_pending_press_release() is False

    release_id = store.add_press_release(
        PressRelease(
            source_id="boseong",
            source_name="보성군",
            region="전남",
            title="대기 원문",
            url="https://example.com/pending-check",
            content="초안이 아직 없는 원문입니다.",
            published_at="2026-05-20",
        )
    )

    assert store.has_pending_press_release() is True

    store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="대기 원문",
            body="초안 본문입니다.",
            review_note="",
            model="gemini-3.5-flash",
        )
    )

    assert store.has_pending_press_release() is False


def test_add_press_release_is_idempotent_on_duplicate_url():
    db_path = Path(f"data/.test_add_pr_dup_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    url = "https://www.boseong.go.kr/www/open_administration/city_news/press_release?idx=1158850&mode=view"

    def make(title: str, content: str) -> PressRelease:
        return PressRelease(
            source_id="boseong",
            source_name="보성군",
            region="전남",
            title=title,
            url=url,
            content=content,
            published_at="2026-05-20",
        )

    first = store.add_press_release(make("첫 제목", "첫 번째 본문 내용입니다."))
    assert first is not None

    # 같은 url을 다시 넣어도 유니크 제약 위반 없이 None(새 추가 아님)을 반환하고 내용은 갱신된다.
    second = store.add_press_release(make("갱신 제목", "갱신된 본문 내용입니다."))
    assert second is None

    rows = store.press_releases(limit=10)
    matching = [row for row in rows if row["url"] == url]
    assert len(matching) == 1
    assert matching[0]["title"] == "갱신 제목"


def test_app_metadata_cache_scope_reuses_prefetched_values():
    db_path = Path(f"data/.test_metadata_cache_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    store.set_app_metadata("sample", "before")

    with store.app_metadata_cache_scope():
        assert store.get_app_metadata("sample") == "before"
        with store.connect() as conn:
            conn.execute(
                """
                UPDATE app_metadata
                SET value = ?
                WHERE key = ?
                """,
                ("direct-update", "sample"),
            )
        assert store.get_app_metadata("sample") == "before"
        store.set_app_metadata("sample", "from-cache")
        assert store.get_app_metadata("sample") == "from-cache"

    assert store.get_app_metadata("sample") == "from-cache"


def test_init_db_creates_operational_indexes():
    db_path = Path(f"data/.test_operational_indexes_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)

    store.init_db()

    with store.connect() as conn:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()

    created_names = {str(row["name"]) for row in rows}
    expected_names = {_index_name(statement) for statement in INDEX_STATEMENTS}
    assert expected_names <= created_names


def test_operation_events_are_recorded_newest_first():
    db_path = Path(f"data/.test_operation_events_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    store.record_operation_event(
        "backup_created",
        actor="admin",
        masked_ip="10.0.*.*",
        target="older.zip",
        detail="이전 백업",
        created_at="2026-07-10T00:00:00+00:00",
    )
    store.record_operation_event(
        "manual_recrawl_requested",
        actor="admin",
        masked_ip="10.0.*.*",
        target="manual_recrawl",
        detail="collect_limit=30",
        created_at="2026-07-10T01:00:00+00:00",
    )

    rows = store.operation_events(limit=2)

    assert [row["event_type"] for row in rows] == ["manual_recrawl_requested", "backup_created"]
    assert rows[0]["detail"] == "collect_limit=30"


def test_prune_operation_events_removes_old_rows_only():
    db_path = Path(f"data/.test_operation_events_prune_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    store.record_operation_event("backup_created", created_at="2026-01-01T00:00:00+00:00")
    store.record_operation_event("backup_restored", created_at="2026-07-10T00:00:00+00:00")

    deleted = store.prune_operation_events("2026-07-01T00:00:00+00:00")
    rows = store.operation_events(limit=10)

    assert deleted == 1
    assert [row["event_type"] for row in rows] == ["backup_restored"]


def test_postgres_connection_enables_keepalives_and_connect_timeout(monkeypatch):
    """스레드마다 연결을 오래 붙들기 때문에 유휴 중 끊기면 OperationalError가 난다.

    TCP keepalive로 끊김을 줄이고, 연결 수립도 무한정 기다리지 않게 한다.
    """
    from news_summary import storage

    store = Store("postgresql://user:password@example.com/postgres")
    captured: dict[str, object] = {}

    class FakePsycopg:
        @staticmethod
        def connect(dsn, **kwargs):
            captured["dsn"] = dsn
            captured.update(kwargs)
            return object()

    monkeypatch.setattr(storage, "psycopg", FakePsycopg)

    store._new_connection()

    assert captured["keepalives"] == 1
    assert captured["keepalives_idle"] == 30
    assert captured["connect_timeout"] == storage.POSTGRES_CONNECT_TIMEOUT_SECONDS


def test_postgres_schema_init_uses_transaction_advisory_lock():
    store = Store("postgresql://user:password@example.com/postgres")
    calls = []

    class FakeConnection:
        def execute(self, sql, params=()):
            calls.append((sql, params))

    store._acquire_schema_init_lock(FakeConnection())

    assert calls == [("SELECT pg_advisory_xact_lock(?)", (POSTGRES_SCHEMA_INIT_LOCK_ID,))]


def test_recent_source_run_statuses_is_bounded_per_source():
    """연속 실패 판정에 필요한 만큼만 가져온다 — 전량 스캔이 전송량을 먹고 있었다.

    `source_collection_runs`는 활성 27개 × 매시라 하루 650건 넘게 늘고
    **지우는 코드가 없다.** 그런데 네 곳이 각자 WHERE도 LIMIT도 없이 전량을
    끌어왔고, 그중 하나는 공개 첫 화면이 매 요청마다 지난다(2026-08-11 감사).
    """
    db_path = Path(f"data/.test_recent_runs_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    for index in range(40):
        store.record_source_collection_status("damyang", "담양군청", "ok", f"{index}회차")
    for index in range(40):
        store.record_source_collection_status("gangjin", "강진군청", "ok", f"{index}회차")

    rows = store.recent_source_run_statuses(per_source=10)

    assert len(rows) == 20, f"소스별 10건씩이어야 하는데 {len(rows)}건을 가져왔다"
    assert {str(row["source_id"]) for row in rows} == {"damyang", "gangjin"}


def test_recent_source_run_statuses_keeps_consecutive_failure_detection():
    """경계값 확인 — 문턱이 3회이므로 최근 실패가 그 안에서 다 보여야 한다."""
    from news_summary.web import _consecutive_failure_counts

    db_path = Path(f"data/.test_recent_runs_fail_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    # 옛 성공이 잔뜩 쌓인 뒤 최근에 연속 실패한 소스.
    for index in range(30):
        store.record_source_collection_status("damyang", "담양군청", "ok", f"성공 {index}")
    for index in range(4):
        store.record_source_collection_status("damyang", "담양군청", "failed", f"실패 {index}")
    # 대조군 — 실패 뒤에 성공했으므로 연속 실패가 아니다.
    store.record_source_collection_status("gangjin", "강진군청", "failed", "실패")
    store.record_source_collection_status("gangjin", "강진군청", "ok", "성공")

    counts = _consecutive_failure_counts(store.recent_source_run_statuses())

    assert counts.get("damyang") == 4, "최근 연속 실패를 놓쳤다"
    assert "gangjin" not in counts, "성공으로 끊긴 소스를 연속 실패로 셌다"


def test_recent_source_run_statuses_keeps_enough_history_to_rank_outages():
    """연속 실패 횟수는 판정(문턱 3)뿐 아니라 **화면 문구와 복구 우선순위**에도 쓰인다.

    상한이 낮으면 3일 죽은 소스와 10시간 죽은 소스가 같은 값으로 붙어, 27곳 중
    어디를 먼저 고칠지가 흐려진다(2026-08-11 지적). 매시 수집이므로 기본값 50은
    이틀치다.
    """
    from news_summary.web import _consecutive_failure_counts

    db_path = Path(f"data/.test_recent_runs_depth_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    for index in range(30):
        store.record_source_collection_status("damyang", "담양군청", "failed", f"실패 {index}")
    for index in range(12):
        store.record_source_collection_status("gangjin", "강진군청", "failed", f"실패 {index}")

    counts = _consecutive_failure_counts(store.recent_source_run_statuses())

    assert counts["damyang"] == 30, f"오래 죽은 소스가 {counts['damyang']}회로 잘렸다"
    assert counts["gangjin"] == 12
    assert counts["damyang"] > counts["gangjin"], "더 오래 죽은 소스를 구분하지 못한다"


def test_opening_a_database_made_before_copy_model_adds_the_column():
    """`_ensure_column` 마이그레이션은 호출이 11곳인데 테스트가 **0건**이었다.

    모든 테스트가 DB를 새로 만들고 즉시 `init_db()`를 부르므로 `ALTER TABLE` 분기가
    한 번도 실행된 적이 없다. 이주가 안 돌면 `row["copy_model"]`을 읽는 공개
    `/card-news`와 관리 화면이 **동시에 500**이 된다(2026-08-10 추가한 컬럼).
    """
    import sqlite3

    db_path = Path(f"data/.test_oldschema_{uuid4().hex}.sqlite").resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # copy_model이 없던 시절의 스키마를 손으로 만든다.
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE card_news_sets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            draft_id INTEGER NOT NULL,
            press_release_id INTEGER NOT NULL,
            publish_date TEXT NOT NULL,
            cover TEXT NOT NULL,
            cards TEXT NOT NULL,
            tags TEXT NOT NULL DEFAULT '',
            source_label TEXT NOT NULL DEFAULT '',
            image_count INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'draft',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            published_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        "INSERT INTO card_news_sets (draft_id, press_release_id, publish_date, cover, cards,"
        " created_at, updated_at) VALUES (1, 1, '2026-08-09', '옛 표지', '[]', '', '')"
    )
    conn.commit()
    columns_before = {row[1] for row in conn.execute("PRAGMA table_info(card_news_sets)")}
    conn.close()
    assert "copy_model" not in columns_before, "표본이 구스키마가 아니다"

    store = Store(db_path)
    store.init_db()

    row = store.card_news_set(1)
    assert row is not None, "옛 행이 사라졌다"
    assert row["copy_model"] == "", "이주는 됐는데 옛 행의 값이 NULL이다"
    # 그 값을 읽는 쪽이 실제로 살아 있는지까지 본다.
    from news_summary.cardnews_service import decode_cards

    assert decode_cards(row).model == ""


def test_every_ensure_column_branch_actually_restores_its_column():
    """`_ensure_column`의 `ALTER TABLE` 분기 11곳이 **한 번도 실행된 적이 없었다.**

    모든 테스트가 DB를 새로 만들고 즉시 `init_db()`를 부르므로 컬럼이 이미 다 있다.
    이주가 안 돌면 그 칸을 읽는 화면이 500이 되는데, 그걸 지키는 것이 없었다.

    각 칸마다 **그 칸만 뺀 스키마**로 테이블을 만들고 `init_db()`를 태워 되살아나는지
    본다 — 개별 컬럼을 손으로 세지 않으므로 이주 목록이 늘어나면 자동으로 덮인다.

    **무엇을 잡고 무엇을 못 잡는지 분명히 해 둔다**(2026-08-11 실증).

    - 잡는다: 이주가 실제로 컬럼을 못 붙이는 경우(ALTER 문법·타입 오류 등)
    - 잡는다: 이주 줄이 사라지는 경우 — 아래 개수 가드가 운다
    - **못 잡는다**: `SCHEMA`에 칸을 새로 넣으면서 `_ensure_column`을 **안 쓴** 경우.
      그러면 이 목록이 안 늘어나 조용히 지나간다. 그 방향은
      `test_opening_a_database_made_before_copy_model_adds_the_column`처럼
      칸마다 구스키마 표본을 따로 만들어야 잡힌다.

    (처음에 "이주 목록의 칸이 새 DB에도 있는가"로 썼다가 버렸다. `init_db()`가 CREATE와
    ALTER를 둘 다 돌려서 SCHEMA에서 빼도 이주가 메워 준다 — 아무것도 못 잡는다.)
    """
    import re
    import sqlite3

    from news_summary import storage as storage_module

    source = Path(storage_module.__file__).read_text(encoding="utf-8")
    migrated = re.findall(r'_ensure_column\(\s*conn,\s*"([^"]+)",\s*"([^"]+)"', source)
    assert len(migrated) >= 11, f"이주 목록을 못 읽었다({len(migrated)}건) — 정규식이 깨졌다"

    def create_sql_without(table: str, column: str) -> str:
        match = re.search(
            rf"CREATE TABLE IF NOT EXISTS {table} \((.*?)\n\);", storage_module.SCHEMA, re.S
        )
        assert match, f"{table} 스키마를 못 찾았다"
        kept = [
            line
            for line in match.group(1).splitlines()
            if not re.match(rf"\s*{column}\s", line)
        ]
        # 뺀 줄이 마지막이었으면 앞 줄의 쉼표를 지워야 문법이 산다.
        body = "\n".join(kept).rstrip().rstrip(",")
        return f"CREATE TABLE {table} ({body}\n)"

    for table, column in migrated:
        db_path = Path(f"data/.test_alter_{table}_{column}_{uuid4().hex}.sqlite").resolve()
        conn = sqlite3.connect(db_path)
        conn.execute(create_sql_without(table, column))
        conn.commit()
        before = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        conn.close()
        assert column not in before, f"{table}.{column}을 빼지 못했다 — 표본이 틀렸다"

        store = Store(db_path)
        store.init_db()

        with store.connect() as check:
            after = {row["name"] for row in check.execute(f"PRAGMA table_info({table})").fetchall()}
        assert column in after, f"{table}.{column} 이주가 안 돌았다 — 기존 DB가 그 칸을 영영 못 받는다"


def test_get_app_metadata_prefix_returns_only_keys_with_the_exact_prefix():
    """기관별 키를 한 번의 쿼리로 읽는다. 밑줄이 LIKE 와일드카드라 접두어 비교는 문자열 그대로여야 한다."""
    db_path = Path(f"data/.test_metadata_prefix_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    store.set_app_metadata("source_latest_published:gangjin-county", "A")
    store.set_app_metadata("source_latest_published:yeonggwang-county", "B")
    store.set_app_metadata("sourceXlatestXpublished:other", "C")  # 밑줄을 와일드카드로 읽으면 걸리는 키
    store.set_app_metadata("relay_heartbeat", "D")

    found = store.get_app_metadata_prefix("source_latest_published:")

    assert found == {
        "source_latest_published:gangjin-county": "A",
        "source_latest_published:yeonggwang-county": "B",
    }
    assert store.get_app_metadata_prefix("no_such_prefix:") == {}


def test_get_app_metadata_prefix_reads_through_the_metadata_cache_scope():
    """/operations는 app_metadata_cache_scope 안에서 돈다 — 직접 조회와 같은 결과여야 한다."""
    db_path = Path(f"data/.test_metadata_prefix_cache_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    store.set_app_metadata("source_latest_published:a", "1")
    store.set_app_metadata("relay_heartbeat", "2")

    with store.app_metadata_cache_scope():
        cached = store.get_app_metadata_prefix("source_latest_published:")

    assert cached == {"source_latest_published:a": "1"}


def test_get_app_metadata_prefix_query_converts_to_two_postgres_placeholders():
    """프로덕션은 Postgres다 — 시험은 SQLite라 변환 결과만이라도 고정한다(`%`가 없어 이스케이프 문제도 없다)."""
    from news_summary.storage import _postgres_sql

    converted = _postgres_sql("SELECT key, value FROM app_metadata WHERE SUBSTR(key, 1, ?) = ?")

    assert converted == "SELECT key, value FROM app_metadata WHERE SUBSTR(key, 1, %s) = %s"


def test_add_press_release_keeps_asset_ids_for_unchanged_urls_on_recollect():
    """매시 재수집이 첨부 id를 바꾸면, 한 시간 전에 연 초안 화면의 미리보기·다운로드 주소가 404가 된다.

    2026-12-08 프로덕션 실측 — 해남 첨부 id가 19:37과 20:11 사이에 바뀌어 옛 미리보기 주소가 404였다.
    url이 그대로인 첨부는 행(id)을 남기고 바뀐 칸만 고친다. 사라진 첨부만 지우고, 새 첨부만 새로 넣는다.
    """
    db_path = Path(f"data/.test_asset_ids_stable_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    def make(assets: list[PressReleaseAsset]) -> PressRelease:
        return PressRelease(
            source_id="haenam-county",
            source_name="해남군청 보도자료",
            region="전남 해남",
            title="해남군, 첨부 유지 점검",
            url="https://example.com/press/stable-assets",
            content="해남군은 재수집 때 첨부 주소가 유지되는지 점검한다고 밝혔다.",
            published_at="2026-12-08",
            assets=assets,
        )

    photo_url = "https://example.com/upload/photo1.jpg"
    file_url = "https://example.com/download?fileId=1"
    new_photo_url = "https://example.com/upload/photo2.jpg"
    release_id = store.add_press_release(
        make(
            [
                PressReleaseAsset(url=photo_url, title="현장 사진", filename="photo1.jpg",
                                  content_type="image/jpeg", asset_type="image", is_image=True),
                PressReleaseAsset(url=file_url, title="보도자료 원문", filename="press.hwp",
                                  content_type="application/x-hwp"),
            ]
        )
    )
    assert release_id is not None
    before = {row["url"]: int(row["id"]) for row in store.press_release_assets(release_id)}

    # 재수집: 원문 hwp는 빠지고, 새 사진이 앞에 붙고, 남은 사진은 제목이 바뀌었다.
    assert store.add_press_release(
        make(
            [
                PressReleaseAsset(url=new_photo_url, title="추가 사진", filename="photo2.jpg",
                                  content_type="image/jpeg", asset_type="image", is_image=True),
                PressReleaseAsset(url=photo_url, title="현장 사진(수정)", filename="photo1.jpg",
                                  content_type="image/jpeg", asset_type="image", is_image=True),
            ]
        )
    ) is None

    rows = store.press_release_assets(release_id)
    assert [row["url"] for row in rows] == [new_photo_url, photo_url]
    kept = rows[1]
    assert int(kept["id"]) == before[photo_url]
    assert kept["title"] == "현장 사진(수정)"
    assert int(kept["sort_order"]) == 1
    assert int(rows[0]["id"]) not in before.values()
    # 열어 둔 화면의 옛 주소: 남은 사진은 그대로 열리고, 사라진 첨부만 없다.
    assert store.get_press_release_asset(before[photo_url]) is not None
    assert store.get_press_release_asset(before[file_url]) is None


def test_add_press_release_keeps_first_collected_at_on_recollect():
    """collected_at은 처음 수집한 시각이다 — 목록의 "수집 N분 전"이 그 값을 신선도로 보여 준다.

    매시 재수집이 덮어쓰면 며칠 된 원문도 방금 들어온 것처럼 보이고, 게시일 없는 원문은
    COALESCE(published_at, collected_at) 날짜 계산에서 날마다 '오늘'로 잡힌다.
    """
    db_path = Path(f"data/.test_first_collected_at_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    def make(title: str, collected_at: str) -> PressRelease:
        return PressRelease(
            source_id="haenam-county",
            source_name="해남군청 보도자료",
            region="전남 해남",
            title=title,
            url="https://example.com/press/first-collected",
            content="해남군은 재수집 때 처음 수집 시각이 유지되는지 점검한다고 밝혔다.",
            published_at="2026-12-08",
            collected_at=collected_at,
        )

    release_id = store.add_press_release(make("첫 제목", "2026-12-08T10:37:00+00:00"))
    assert release_id is not None
    assert store.add_press_release(make("갱신 제목", "2026-12-08T11:11:00+00:00")) is None

    row = store.get_press_release(release_id)
    assert row["title"] == "갱신 제목"
    assert row["collected_at"] == "2026-12-08T10:37:00+00:00"


MUAN_OLD_URL = "https://www.muan.go.kr/www/openmuan/new/report/report?idx=15208321&mode=view"
MUAN_NEW_URL = "https://www.muan.go.kr/www/bbs/170/89422?bbsClSeq=14"


def _muan_release(url: str, previous_url: str | None = None, assets: list[PressReleaseAsset] | None = None) -> PressRelease:
    return PressRelease(
        source_id="muan-county",
        source_name="무안군청 보도자료",
        region="전남 무안",
        title="무안군, 무안사랑상품권 가맹 착한가격업소 캐시백 행사 추진",
        url=url,
        content="무안군은 무안사랑상품권 가맹 착한가격업소에서 결제하면 캐시백을 돌려주는 행사를 추진한다고 밝혔다.",
        published_at="2026-12-04 16:31",
        previous_url=previous_url,
        assets=assets or [],
    )


def test_add_press_release_moves_old_url_release_to_new_url():
    """누리집 개편으로 글 주소만 바뀌면 같은 보도자료가 새 원문으로 다시 들어가 초안이 한 번 더 생긴다.

    2026-12-27 무안 개편 — 옛 글 주소 report?idx=15208321이 /www/bbs/170/89422가 됐다. 새 글의 originId가
    옛 idx라 수집기가 옛 주소(previous_url)를 알려 준다. 그 원문의 주소를 새것으로 옮기고 초안을 이어 쓴다.
    """
    db_path = Path(f"data/.test_moves_old_url_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    old_photo = "https://www.muan.go.kr/www/openmuan/new/report/ybmodule.file/board/www_report/1798084255.png"
    new_photo = "https://www.muan.go.kr/api/file/download/128771?fileMaskNm=1798084255.png&inline=true"
    release_id = store.add_press_release(
        _muan_release(
            MUAN_OLD_URL,
            assets=[PressReleaseAsset(url=old_photo, title="사진", filename="1798084255.png",
                                      content_type="image/png", asset_type="image", is_image=True)],
        )
    )
    assert release_id is not None
    draft_id = store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title="착한가격업소 캐시백",
            body="초안 본문입니다.",
            review_note="",
            model="gemini-3.5-flash",
        )
    )

    moved = store.add_press_release(
        _muan_release(
            MUAN_NEW_URL,
            previous_url=MUAN_OLD_URL,
            assets=[PressReleaseAsset(url=new_photo, title="붙임 사진", filename="붙임 사진.png",
                                      content_type="image/png", asset_type="image", is_image=True)],
        )
    )

    assert moved is None  # 새 원문이 아니다 — 초안을 다시 만들지 않는다.
    assert [row["url"] for row in store.press_releases(limit=10)] == [MUAN_NEW_URL]
    assert store.get_press_release(release_id)["url"] == MUAN_NEW_URL
    assert [row["url"] for row in store.press_release_assets(release_id)] == [new_photo]
    assert int(store.get_draft(draft_id)["press_release_id"]) == release_id
    assert store.has_pending_press_release() is False
    # 다음 회차는 새 주소로 바로 찾는다.
    assert store.add_press_release(_muan_release(MUAN_NEW_URL, previous_url=MUAN_OLD_URL)) is None
    assert len(store.press_releases(limit=10)) == 1


def _add_draft(store: Store, release_id: int, title: str) -> int:
    return store.add_article_draft(
        ArticleDraft(
            press_release_id=release_id,
            title=title,
            body=f"{title} 초안 본문입니다.",
            review_note="",
            model="gemini-3.5-flash",
        )
    )


def test_add_press_release_merges_new_url_duplicate_with_untouched_draft():
    """옮기기 전에 새 주소 원문이 따로 들어갔으면(무안 12-29 11:44, 옛 주소 형식을 잘못 잡아 9쌍) 하나로 합친다.

    originId로 같은 글임이 확실하다. 새 쪽 초안을 아무도 손대지 않았으면 새 쪽 원문·초안을 지우고
    옛 원문(먼저 만든 초안)을 새 주소로 옮긴다.
    """
    db_path = Path(f"data/.test_merge_new_dup_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    old_id = store.add_press_release(_muan_release(MUAN_OLD_URL))
    old_draft = _add_draft(store, old_id, "옛 주소 초안")
    new_id = store.add_press_release(_muan_release(MUAN_NEW_URL))
    new_draft = _add_draft(store, new_id, "새 주소 중복 초안")

    assert store.add_press_release(_muan_release(MUAN_NEW_URL, previous_url=MUAN_OLD_URL)) is None

    assert [int(row["id"]) for row in store.press_releases(limit=10)] == [old_id]
    assert store.get_press_release(old_id)["url"] == MUAN_NEW_URL
    assert int(store.get_draft(old_draft)["press_release_id"]) == old_id
    assert store.get_draft(new_draft) is None
    assert store.has_pending_press_release() is False


def test_add_press_release_keeps_new_url_duplicate_when_its_draft_was_touched():
    # 검수자가 새 쪽 초안을 손댔으면(상태 변경) 지우지 않는다 — 둘 다 그대로 둔다.
    db_path = Path(f"data/.test_keep_touched_dup_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()
    old_id = store.add_press_release(_muan_release(MUAN_OLD_URL))
    _add_draft(store, old_id, "옛 주소 초안")
    new_id = store.add_press_release(_muan_release(MUAN_NEW_URL))
    new_draft = _add_draft(store, new_id, "새 주소 중복 초안")
    with store.connect() as conn:
        conn.execute("UPDATE article_drafts SET status = 'approved' WHERE id = ?", (new_draft,))

    assert store.add_press_release(_muan_release(MUAN_NEW_URL, previous_url=MUAN_OLD_URL)) is None

    assert sorted(int(row["id"]) for row in store.press_releases(limit=10)) == sorted([old_id, new_id])
    assert store.get_press_release(old_id)["url"] == MUAN_OLD_URL
    assert store.get_draft(new_draft) is not None


def test_add_press_release_inserts_when_previous_url_is_unknown():
    # 옛 주소 원문이 저장돼 있지 않으면(보관 기간 밖·새 기관) 예전처럼 새 원문으로 넣는다.
    db_path = Path(f"data/.test_previous_url_unknown_{uuid4().hex}.sqlite").resolve()
    store = Store(db_path)
    store.init_db()

    release_id = store.add_press_release(_muan_release(MUAN_NEW_URL, previous_url=MUAN_OLD_URL))

    assert release_id is not None
    assert store.get_press_release(release_id)["url"] == MUAN_NEW_URL


def test_next_review_draft_id_walks_list_order_and_wraps(tmp_path):
    store = Store(tmp_path / "next-review.sqlite")
    store.init_db()
    ids = []
    for index in range(3):
        release_id = store.add_press_release(
            PressRelease(
                source_id="test-source",
                source_name="테스트 보도자료",
                region="광주",
                title=f"다음 검수 테스트 {index}",
                url=f"https://example.com/next-review-order-{index}",
                content="광주시는 새 사업을 추진한다고 밝혔다.",
                published_at="2026-12-29",
            )
        )
        ids.append(
            store.add_article_draft(
                ArticleDraft(
                    press_release_id=release_id,
                    title=f"초안 {index}",
                    body="본문",
                    review_note="",
                    model="gemini-3.5-flash:gemini",
                    created_at=f"2026-12-29T0{index}:00:00+00:00",
                )
            )
        )
    oldest, middle, newest = ids

    assert store.next_review_draft_id() == newest
    assert store.next_review_draft_id(newest) == middle
    assert store.next_review_draft_id(middle) == oldest
    assert store.next_review_draft_id(oldest) == newest

    store.update_draft(middle, "초안 1", "본문", "", status="approved", change_type="approved")
    assert store.next_review_draft_id(newest) == oldest
