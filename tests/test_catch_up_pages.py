# 긴 장애 뒤 목록 첫 화면에서 밀린 글을 다음 쪽에서 받는 동작의 시험
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from news_summary import service
from news_summary.collectors import CollectionError
from news_summary.models import PressRelease, Source
from news_summary.settings import load_sources
from news_summary.storage import Store

TODAY = datetime.now(timezone(timedelta(hours=9))).date().isoformat()


def _source(list_url="https://example.go.kr/bodo", source_type="html_board", **selectors):
    return Source(
        id="sample",
        name="시험 군청",
        region="전남",
        type=source_type,
        enabled=True,
        list_url=list_url,
        selectors=selectors or {"page_param": "page"},
    )


def _release(number, published_at=TODAY, url=None):
    return PressRelease(
        source_id="sample",
        source_name="시험 군청",
        region="전남",
        title=f"시험 보도자료 {number}",
        url=url or f"https://example.go.kr/bodo/{number}",
        content="시험 군은 새 사업을 추진한다고 밝혔다. 신청은 다음 달부터 가능하다.",
        published_at=published_at,
    )


def _store():
    store = Store(Path(f"data/.test_catch_up_{uuid4().hex}.sqlite").resolve())
    store.init_db()
    return store


def _pages(monkeypatch, pages):
    """쪽 번호(주소의 page 값)별 글 목록을 돌려주고 요청한 주소를 남긴다."""
    requested = []

    def fake_collect(source, limit=10):
        requested.append(source.list_url)
        page = int(source.list_url.split("page=")[1]) if "page=" in source.list_url else 1
        result = pages[page]
        if isinstance(result, Exception):
            raise result
        return result[:limit]

    monkeypatch.setattr(service, "collect_source", fake_collect)
    return requested


def test_reads_next_pages_until_a_stored_item(monkeypatch):
    store = _store()
    store.add_press_release(_release(5))
    requested = _pages(monkeypatch, {2: [_release(4), _release(5)]})

    releases = service.catch_up_next_pages(store, _source(), [_release(2), _release(3)], limit=30)

    assert [r.title[-1] for r in releases] == ["2", "3", "4", "5"]
    assert requested == ["https://example.go.kr/bodo?page=2"]


def test_no_request_when_last_item_is_stored(monkeypatch):
    store = _store()
    store.add_press_release(_release(3))
    requested = _pages(monkeypatch, {})

    releases = service.catch_up_next_pages(store, _source(), [_release(2), _release(3)], limit=30)

    assert len(releases) == 2
    assert requested == []


def test_no_request_when_last_item_is_outside_retention(monkeypatch):
    requested = _pages(monkeypatch, {})

    service.catch_up_next_pages(_store(), _source(), [_release(2), _release(3, "2020-01-02")], limit=30)

    assert requested == []


def test_no_request_without_page_param(monkeypatch):
    requested = _pages(monkeypatch, {})

    service.catch_up_next_pages(_store(), _source(item="li"), [_release(1)], limit=30)

    assert requested == []


def test_stops_at_third_page(monkeypatch):
    requested = _pages(monkeypatch, {2: [_release(2)], 3: [_release(3)]})

    releases = service.catch_up_next_pages(_store(), _source(), [_release(1)], limit=30)

    assert len(releases) == 3
    assert len(requested) == 2


def test_next_page_failure_keeps_collected_items(monkeypatch):
    _pages(monkeypatch, {2: CollectionError("목록 실패")})

    releases = service.catch_up_next_pages(_store(), _source(), [_release(1)], limit=30)

    assert len(releases) == 1


def test_refetches_first_page_when_limit_cut_it(monkeypatch):
    store = _store()
    store.add_press_release(_release(4))
    requested = _pages(monkeypatch, {1: [_release(1), _release(2), _release(3)], 2: [_release(4)]})

    releases = service.catch_up_next_pages(store, _source(), [_release(1), _release(2)], limit=2)

    assert [r.title[-1] for r in releases] == ["1", "2", "3", "4"]
    assert len(requested) == 2


def test_page_number_left_in_detail_url_is_restored(monkeypatch):
    view = "https://example.go.kr/view?nttId={}&nowPageNum={}&size=5"
    source = _source(page_param="nowPageNum")

    def fake_collect(page_source, limit=10):
        return [_release(2, url=view.format(2, 2))] if "nowPageNum=2" in page_source.list_url else []

    monkeypatch.setattr(service, "collect_source", fake_collect)

    releases = service.catch_up_next_pages(_store(), source, [_release(1, url=view.format(1, 1))], limit=30)

    assert releases[1].url == view.format(2, 1)


def test_json_board_advances_param_by_step(monkeypatch):
    source = _source(
        source_type="json_board",
        params={"BEGIN_ROW_IDX": "1"},
        page_param="BEGIN_ROW_IDX",
        page_step=10,
    )
    seen = []

    def fake_collect(page_source, limit=10):
        seen.append(page_source.selectors["params"]["BEGIN_ROW_IDX"])
        return [_release(len(seen) + 1)]

    monkeypatch.setattr(service, "collect_source", fake_collect)

    service.catch_up_next_pages(_store(), source, [_release(1)], limit=30)

    assert seen == [11, 21]


def test_scheduled_collection_saves_items_from_next_page(monkeypatch, tmp_path):
    config = tmp_path / "sources.yaml"
    config.write_text(
        "sources:\n"
        "  - id: sample\n    name: 시험 군청\n    type: html_board\n"
        "    list_url: https://example.go.kr/bodo\n    selectors:\n      page_param: page\n",
        encoding="utf-8",
    )
    store = _store()
    store.add_press_release(_release(2))
    _pages(monkeypatch, {1: [_release(1)], 2: [_release(3), _release(2)]})

    service.collect_enabled_sources(store, config)

    assert store.has_press_release(_release(3))


def test_every_board_source_declares_page_param():
    sources = load_sources(Path(__file__).resolve().parents[1] / "config" / "municipalities.yaml")

    missing = [s.id for s in sources if s.type != "rss" and not s.selectors.get("page_param")]

    assert missing == []
