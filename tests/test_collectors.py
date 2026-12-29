from pathlib import Path

from bs4 import BeautifulSoup
import httpx
import pytest

from news_summary.collectors import (
    CollectionError,
    _canonical_url,
    _extract_labeled_date,
    _extract_detail_content,
    _normalize_published_at,
    _validated_release,
    collect_html_board,
    collect_json_board,
    public_press_release_url,
)
from news_summary.models import Source
from news_summary.service import (
    _should_retry_transient_collection_failure,
    classify_collection_failure,
    is_transient_site_failure,
)
from news_summary.settings import load_sources


GWANGYANG_DETAIL_HTML = """
<div class="p-wrap bbs bbs_view"><table class="p-table block">
 <caption>보도자료 상세페이지로 제목, 작성자, 등록일, 조회수, 첨부파일, 내용의 정보를 제공</caption>
 <thead><tr><th class="bbs_tit">광양시, 윤동주 유고 보존 정병욱 가옥</th></tr></thead>
 <tbody><tr><th>작성자</th><td>관광과</td><th>등록일</th><td>2026.12.29 17:04</td></tr>
  <tr><th>조회수</th><td>296</td></tr>
  <tr><td colspan="4" class="view_content"><p><b><span>- </span><span>12</span><span>월 </span><span>30</span><span>일 윤동주 탄생 </span><span>109</span><span>주년</span></b></p>
  <p><span>『</span><span>하늘과 바람과 별과 시</span><span>』</span><span>의 육필 원고가 보존됐던 정병욱 가옥은 한국 문학사의 특별한 공간이다.</span></p>
  <p>담당부서: 관광과 / 연락처: 797-3717</p></td></tr>
  <tr><th>첨부파일</th><td class="view_file"><ul></ul></td></tr>
 </tbody></table></div>
"""


def test_extract_detail_content_reads_only_gwangyang_body_cell_without_span_gaps():
    soup = BeautifulSoup(GWANGYANG_DETAIL_HTML, "html.parser")

    text = _extract_detail_content(soup, {"content": ["td.view_content"], "content_inline_join": True})

    assert text.startswith("- 12월 30일 윤동주 탄생 109주년")
    assert "『하늘과 바람과 별과 시』의 육필 원고" in text
    assert "보도자료 상세페이지로" not in text
    assert "조회수" not in text
    assert not text.endswith("첨부파일")


def test_extract_detail_content_keeps_span_separator_without_inline_join():
    soup = BeautifulSoup(GWANGYANG_DETAIL_HTML, "html.parser")

    text = _extract_detail_content(soup, {"content": ["td.view_content"]})

    assert "12 월 30 일" in text


def test_gwangyang_source_reads_body_cell_with_inline_join():
    gwangyang = next(source for source in load_sources(Path("config/municipalities.yaml")) if source.id == "gwangyang-city")

    assert gwangyang.selectors["content"] == ["td.view_content"]
    assert gwangyang.selectors["content_inline_join"] is True


def test_extract_detail_content_keeps_form_wrapped_board_body():
    soup = BeautifulSoup(
        """
        <div class="board_view">
          <form>
            <h1>광주시, 사업 추진</h1>
            <p>광주시는 지역 사업을 추진한다고 밝혔다.</p>
            <p>시는 다음 달부터 시민 신청을 받을 예정이다.</p>
          </form>
          <div class="btn_set">목록</div>
          <div class="siiruModal">개인정보 열람 안내</div>
        </div>
        """,
        "html.parser",
    )

    text = _extract_detail_content(soup, {"content": [".board_view"]})

    assert "지역 사업" in text
    assert "개인정보" not in text


def test_extract_detail_content_prefers_article_body_over_attachment_metadata():
    soup = BeautifulSoup(
        """
        <section>
          <div class="bbs_view">
            <h3>전남도, 2027년 국고 건의사업 대응전략 논의</h3>
            <span>작성일 2026-05-20</span>
            <span>담당부서 예산담당관</span>
            <span>전남도, 2027년 국고 건의사업 대응전략 논의.hwp 다운로드 미리보기 바로듣기</span>
          </div>
          <div class="bbs_view_contnet">
            <iframe src="about:blank"></iframe>
            전남도, 2027년 국고 건의사업 대응전략 논의<br>
            - 중간보고회 열어 중앙부처의 예산요구서 반영여부 점검 -<br>
            전라남도가 2027년 국고 확보를 위해 건의사업의 중앙부처 반영 상황을 점검하고,
            기획예산처 심의 단계 대응 전략 마련에 나섰다.<br><br>
            전남도는 20일 도청 서재필실에서 국고 건의사업 중앙부처 반영 중간 보고회를 열었다.
          </div>
        </section>
        """,
        "html.parser",
    )

    text = _extract_detail_content(soup, {"content": [".bbs_view", ".bbs_view_contnet"]})

    assert "전라남도가 2027년 국고 확보" in text
    assert "다운로드" not in text


def test_extract_labeled_date_keeps_written_at_time():
    text = "작성일2026.05.14 13:56 등록자 홍보팀 조회수 72"

    assert _extract_labeled_date(text) == "2026.05.14 13:56"
    assert _normalize_published_at("(이용우 / 2026-05-20 14:03)") == "2026-05-20 14:03"
    assert _normalize_published_at("등록일\t2026-05-11 17:28:00") == "2026-05-11 17:28:00"
    assert _normalize_published_at(text) == "2026-05-14 13:56"
    assert _normalize_published_at("2026/06/26 13:36") == "2026-06-26 13:36"


def test_extract_detail_content_trims_haenam_contact_header():
    soup = BeautifulSoup(
        """
        <div class="data_cont">
          <p>“이틀만에 마감 땅끝해남 반값여행”오는 26일 2차 접수</p>
          <p>여행기간 6월 29일까지, 비용 50~70% 모바일 지역사랑상품권으로 환급</p>
          <p>〔해남군문화관광재단 관광사업팀 ☎061-535-6266〕</p>
          <p>해남군은 여행 경비를 지원하는‘땅끝해남 반값여행’2차 접수를 오는 26일부터 시작한다.</p>
          <p>개인은 5만원 이상 소비할 경우 혜택을 받을 수 있다.</p>
        </div>
        """,
        "html.parser",
    )

    text = _extract_detail_content(soup, {"content": [".data_cont"]})

    assert text.startswith("해남군은 여행 경비를 지원하는")
    assert "관광사업팀" not in text


def test_extract_detail_content_skips_leading_public_notice():
    soup = BeautifulSoup(
        """
        <div id="contents">
          내용 : 보도자료 게시판의 제목, 작성자, 작성일 안내입니다.
          공공누리 적용 저작권법 안내 문구입니다.
          공공저작권 관련 상담센터 1670-0052
          고유가 대응 운수종사자 생활안정자금 신청하세요!
          전라남도에서는 유류비 상승으로 어려움을 겪는 운수업계 지원 대책으로 생활안정자금을 지원한다.
          대상자는 5월 15일까지 신청하면 된다.
        </div>
        """,
        "html.parser",
    )

    text = _extract_detail_content(soup, {"content": ["#contents"]})

    assert text.startswith("고유가 대응 운수종사자")
    assert "공공저작권" not in text


def test_collect_html_board_extracts_images_and_attachments(monkeypatch):
    class FakeResponse:
        status_code = 200

        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            if url.endswith("/list"):
                return FakeResponse(
                    """
                    <ul>
                      <li><a href="/view/1">테스트군 현장 사업 추진</a></li>
                    </ul>
                    """
                )
            return FakeResponse(
                """
                <main>
                  <div class="content">
                    <p>테스트군 현장 사업 추진</p>
                    <p>테스트군은 주민 편의를 높이기 위해 현장 사업을 추진한다고 밝혔다.</p>
                    <p>군은 관계 기관 협의를 거쳐 다음 달부터 사업을 본격화하고 현장 점검을 이어갈 계획이다.</p>
                    <img src="/uploads/field-photo.webp" alt="현장 사진">
                  </div>
                  <div class="file_list">
                    <a href="/download?fileId=3&fileName=%EB%B3%B4%EB%8F%84%EC%9E%90%EB%A3%8C.hwp">보도자료 원문 다운로드</a>
                  </div>
                </main>
                """
            )

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)
    source = Source(
        id="asset-test",
        name="첨부 테스트 군청",
        region="전남",
        type="html_board",
        list_url="https://example.com/list",
        base_url="https://example.com",
        include_url_contains=["/view/"],
        selectors={"link": "a[href]", "content": [".content"]},
    )

    items = collect_html_board(source, limit=1)

    assert len(items) == 1
    assert [asset.asset_type for asset in items[0].assets] == ["image", "file"]
    assert items[0].assets[0].url == "https://example.com/uploads/field-photo.webp"
    assert items[0].assets[0].content_type == "image/webp"
    assert items[0].assets[1].filename == "보도자료.hwp"
    assert items[0].assets[1].content_type == "application/x-hwp"


def test_collect_html_board_skips_homepage_images_outside_press_body(monkeypatch):
    class FakeResponse:
        status_code = 200

        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            if url.endswith("/list"):
                return FakeResponse(
                    """
                    <ul>
                      <li><a href="/view/1">광양시 농업촬영 심화반 교육생 모집</a></li>
                    </ul>
                    """
                )
            return FakeResponse(
                """
                <main>
                  <div class="main_visual">
                    <img src="/images/main-banner.jpg" alt="시정 홍보 배너">
                  </div>
                  <nav>
                    <img src="/images/menu-icon.png" alt="메뉴">
                  </nav>
                  <article class="board_view">
                    <p>광양시는 농산물 온라인 홍보를 돕기 위해 농업촬영 심화반 교육생을 모집한다고 밝혔다.</p>
                    <p>이번 교육은 농업인 크리에이터를 대상으로 촬영 실습과 콘텐츠 제작 역량 강화를 지원한다.</p>
                    <p>참여 희망자는 지정된 기간 안에 신청하면 되며, 시는 교육생을 선발해 운영할 계획이다.</p>
                    <img src="/upload/editor/press-photo.jpg" alt="농업촬영 교육 사진">
                  </article>
                  <div class="file_list">
                    <a href="/download?fileId=3&fileName=press.hwp">보도자료 다운로드</a>
                  </div>
                </main>
                """
            )

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)
    source = Source(
        id="asset-scope-test",
        name="첨부 범위 테스트 시청",
        region="전남",
        type="html_board",
        list_url="https://example.com/list",
        base_url="https://example.com",
        include_url_contains=["/view/"],
        selectors={"link": "a[href]", "content": ["main"]},
    )

    items = collect_html_board(source, limit=1)

    assert len(items) == 1
    assert [asset.url for asset in items[0].assets] == [
        "https://example.com/upload/editor/press-photo.jpg",
        "https://example.com/download?fileId=3&fileName=press.hwp",
    ]
    assert all("main-banner" not in asset.url for asset in items[0].assets)
    assert all("menu-icon" not in asset.url for asset in items[0].assets)


def test_collect_html_board_skips_related_story_images_when_content_selector_is_broad(monkeypatch):
    class FakeResponse:
        status_code = 200

        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            if url.endswith("/list"):
                return FakeResponse(
                    """
                    <ul>
                      <li><a href="/view/1">광양시 농업촬영 심화반 교육생 모집</a></li>
                    </ul>
                    """
                )
            return FakeResponse(
                """
                <main>
                  <article class="board_view">
                    <p>광양시는 농산물 온라인 홍보를 돕기 위해 농업촬영 심화반 교육생을 모집한다고 밝혔다.</p>
                    <p>이번 교육은 농업인 크리에이터를 대상으로 촬영 실습과 콘텐츠 제작 역량 강화를 지원한다.</p>
                    <p>참여 희망자는 지정된 기간 안에 신청하면 되며, 시는 교육생을 선발해 운영할 계획이다.</p>
                    <img src="/upload/editor/press-photo.jpg" alt="농업촬영 교육 사진">
                  </article>
                  <section class="related_story">
                    <h2>함께 보는 소식</h2>
                    <a href="/view/old">
                      <img src="/upload/editor/old-event-photo.jpg" alt="지난 행사 사진">
                      지난 행사 소식
                    </a>
                  </section>
                  <div class="file_list">
                    <a href="/download?fileId=3&fileName=press.hwp">보도자료 다운로드</a>
                  </div>
                </main>
                """
            )

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)
    source = Source(
        id="asset-related-scope-test",
        name="첨부 관련글 테스트 시청",
        region="전남",
        type="html_board",
        list_url="https://example.com/list",
        base_url="https://example.com",
        include_url_contains=["/view/"],
        selectors={"link": "a[href]", "content": ["main"]},
    )

    items = collect_html_board(source, limit=1)

    assert len(items) == 1
    assert [asset.url for asset in items[0].assets] == [
        "https://example.com/upload/editor/press-photo.jpg",
        "https://example.com/download?fileId=3&fileName=press.hwp",
    ]
    assert all("old-event-photo" not in asset.url for asset in items[0].assets)


def test_collect_html_board_extracts_lazy_loaded_press_images(monkeypatch):
    class FakeResponse:
        status_code = 200

        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            if url.endswith("/list"):
                return FakeResponse("<a href='/view/1'>나주시 현장 사진 보도자료</a>")
            return FakeResponse(
                """
                <main>
                  <article class="board_view">
                    <p>나주시는 지역 현장 점검 결과를 보도자료로 배포했다고 밝혔다.</p>
                    <p>시는 주민 의견을 반영해 후속 조치를 마련하고 관계 기관 협의를 이어갈 계획이다.</p>
                    <p>이번 점검은 지역 생활 여건 개선을 위해 추진됐다.</p>
                    <img src="/images/blank.gif" data-src="/upload/press/lazy-photo.jpg" alt="현장 점검 사진">
                    <img data-original="/upload/press/original-photo.png" alt="후속 조치 사진">
                  </article>
                </main>
                """
            )

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)
    source = Source(
        id="lazy-image-test",
        name="지연 이미지 테스트 시청",
        region="전남",
        type="html_board",
        list_url="https://example.com/list",
        base_url="https://example.com",
        include_url_contains=["/view/"],
        selectors={"link": "a[href]", "content": ["main"]},
    )

    items = collect_html_board(source, limit=1)

    assert len(items) == 1
    assert [asset.url for asset in items[0].assets] == [
        "https://example.com/upload/press/lazy-photo.jpg",
        "https://example.com/upload/press/original-photo.png",
    ]
    assert all("blank.gif" not in asset.url for asset in items[0].assets)


def test_collect_html_board_uses_one_srcset_press_image_candidate(monkeypatch):
    class FakeResponse:
        status_code = 200

        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            if url.endswith("/list"):
                return FakeResponse("<a href='/view/1'>화순군 행사 사진 보도자료</a>")
            return FakeResponse(
                """
                <main>
                  <article class="board_view">
                    <p>화순군은 지역 행사를 개최하고 참여 주민을 대상으로 현장 의견을 들었다고 밝혔다.</p>
                    <p>군은 행사 결과를 바탕으로 다음 사업 계획을 보완하고 지원 체계를 정비할 예정이다.</p>
                    <p>이번 행사는 지역 공동체 활성화를 위해 마련됐다.</p>
                    <img src="/images/blank.gif"
                         srcset="/upload/press/event-small.jpg 480w, /upload/press/event-large.jpg 1024w"
                         alt="행사 사진">
                  </article>
                </main>
                """
            )

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)
    source = Source(
        id="srcset-image-test",
        name="srcset 이미지 테스트 군청",
        region="전남",
        type="html_board",
        list_url="https://example.com/list",
        base_url="https://example.com",
        include_url_contains=["/view/"],
        selectors={"link": "a[href]", "content": ["main"]},
    )

    items = collect_html_board(source, limit=1)

    assert len(items) == 1
    assert [asset.url for asset in items[0].assets] == [
        "https://example.com/upload/press/event-large.jpg",
    ]


def test_collect_html_board_extracts_only_jeonnam_gwangju_attached_files(monkeypatch):
    class FakeResponse:
        status_code = 200

        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            if "boardList.do" in url:
                return FakeResponse(
                    """
                    <a href="/boardView.do?pageId=jngj22&amp;boardId=JG_0000000003&amp;seq=78">
                      무등산권 세계지질공원, 스페인 그라나다와 국제협력 다진다
                    </a>
                    """
                )
            return FakeResponse(
                """
                <main>
                  <img src="/home/jngj/images/main/top_slogan.png" alt="압도적 성장 함께 사는 특별시">
                  <section class="card-news">
                    <a href="/imageView/cardnews1">
                      <img src="/imageView/cardnews1" alt="장마철 안전수칙">
                    </a>
                    <img src="/upload/co/1783492266550.jpg" alt="공지 이미지">
                  </section>
                  <article class="board_view">
                    <p>전남광주통합특별시는 스페인 그라나다 세계지질공원 방문단이 무등산권 세계지질공원을 방문한다고 밝혔다.</p>
                    <p>방문단은 무등산권 세계지질공원 운영 현황을 살피고 국제협력 방안을 논의할 예정이다.</p>
                    <p>시는 이번 교류를 계기로 지질공원 보전과 관광 활성화 협력을 이어갈 계획이다.</p>
                    <img src="/imageView/article-preview" alt="본문 미리보기 사진">
                  </article>
                  <div class="file_list">
                    <a href="/fileDownload.do?fileSe=BB&amp;fileKey=JG_0000000003%7C78&amp;fileSn=1&amp;boardId=JG_0000000003&amp;seq=78">무등산권 세계지질공원.hwpx</a>
                    <a href="/filePreView.do?action=H&amp;fileSn=1">미리보기</a>
                    <a href="/fileDownload.do?fileSe=BB&amp;fileKey=JG_0000000003%7C78&amp;fileSn=2&amp;boardId=JG_0000000003&amp;seq=78">스페인 그라나다 세계지질공원 방문단 (1).jpeg</a>
                    <a href="/filePreView.do?action=I&amp;fileSn=2">미리보기</a>
                    <a href="/fileDownload.do?fileSe=BB&amp;fileKey=JG_0000000003%7C78&amp;fileSn=3&amp;boardId=JG_0000000003&amp;seq=78">스페인 그라나다 세계지질공원 방문단 (2).jpeg</a>
                  </div>
                </main>
                """
            )

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)
    source = Source(
        id="jeonnam-gwangju-asset-test",
        name="전남광주통합특별시청 보도자료",
        region="전남광주통합특별시",
        type="html_board",
        list_url="https://www.jeonnam-gwangju.go.kr/boardList.do?pageId=jngj22&boardId=JG_0000000003",
        base_url="https://www.jeonnam-gwangju.go.kr",
        include_url_contains=["boardView.do", "JG_0000000003"],
        selectors={
            "link": "a[href*='boardView.do'][href*='JG_0000000003']",
            "content": ["main"],
        },
    )

    items = collect_html_board(source, limit=1)

    assert len(items) == 1
    assert items[0].url == "https://www.jeonnam-gwangju.go.kr/boardView.do?pageId=jngj22&boardId=JG_0000000003&seq=78"
    assert [asset.filename for asset in items[0].assets] == [
        "무등산권 세계지질공원.hwpx",
        "스페인 그라나다 세계지질공원 방문단 (1).jpeg",
        "스페인 그라나다 세계지질공원 방문단 (2).jpeg",
    ]
    assert [asset.asset_type for asset in items[0].assets] == ["file", "image", "image"]
    assert all("imageView" not in asset.url for asset in items[0].assets)
    assert all("/home/jngj/images/main/" not in asset.url for asset in items[0].assets)
    assert all("/upload/co/" not in asset.url for asset in items[0].assets)


def test_public_press_release_url_rewrites_jeonnam_governor_detail_url():
    old_url = "https://governor.jeonnam.go.kr/boardView.do?pageId=jngj22&boardId=JG_0000000003&seq=78"

    assert public_press_release_url(old_url) == (
        "https://www.jeonnam-gwangju.go.kr/boardView.do?"
        "pageId=jngj22&boardId=JG_0000000003&seq=78"
    )
    assert _canonical_url(old_url) == (
        "https://www.jeonnam-gwangju.go.kr/boardView.do?"
        "pageId=jngj22&boardId=JG_0000000003&seq=78"
    )


def test_collect_json_board_maps_nested_items(monkeypatch):
    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "RSLT_DATA": {
                    "boardContentsList": [
                        {
                            "dataSid": 123,
                            "dataTitle": "13:38 광주시 지역 사업 추진 NEW",
                            "dataContent": (
                                "<p>지역 사업을 추진한다고 밝혔다. 광주시는 시민 편의를 "
                                "높이기 위해 다음 달부터 신청 접수를 시작하고, 관련 기관과 "
                                "현장 점검을 이어갈 계획이라고 설명했다.</p>"
                            ),
                            "registerDate": "2026-05-20",
                        }
                    ]
                }
            }

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url, params=None):
            assert url == "https://example.go.kr/api"
            assert params == {"boardId": "BBS_SAMPLE"}
            return FakeResponse()

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)
    source = Source(
        id="json-sample",
        name="JSON 게시판",
        region="전남",
        type="json_board",
        list_url="https://example.go.kr/api",
        base_url="https://example.go.kr",
        include_url_contains=["/board/detail"],
        selectors={
            "params": {"boardId": "BBS_SAMPLE"},
            "items_path": "RSLT_DATA.boardContentsList",
            "title_field": "dataTitle",
            "content_field": "dataContent",
            "published_at_field": "registerDate",
            "url_template": "/board/detail?dataSid={dataSid}",
        },
    )

    items = collect_json_board(source)

    assert len(items) == 1
    assert items[0].title == "광주시 지역 사업 추진"
    assert items[0].url == "https://example.go.kr/board/detail?dataSid=123"
    assert items[0].content == "지역 사업을 추진한다고 밝혔다. 광주시는 시민 편의를 높이기 위해 다음 달부터 신청 접수를 시작하고, 관련 기관과 현장 점검을 이어갈 계획이라고 설명했다."
    assert items[0].published_at == "2026-05-20"


def test_collect_html_board_retries_list_request(monkeypatch):
    monkeypatch.setattr("news_summary.collectors.time.sleep", lambda seconds: None)

    class FakeResponse:
        def __init__(self, text, status_code=200):
            self.text = text
            self.status_code = status_code

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError("failed", request=None, response=None)

    class FakeClient:
        def __init__(self, **kwargs):
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            self.calls.append(url)
            if len(self.calls) == 1:
                raise httpx.ReadTimeout("temporary timeout")
            if "list" in url:
                return FakeResponse("<a href='https://example.com/view/1'>구례군 새 사업 추진</a>")
            return FakeResponse(
                "<main>구례군은 새 사업을 추진한다고 밝혔다. "
                "구례군은 주민 편의를 높이기 위해 현장 점검과 관계 기관 협의를 이어갈 계획이라고 설명했다. "
                "이번 사업은 지역 주민의 생활 여건을 개선하고 행정 서비스를 안정적으로 제공하기 위해 마련됐다.</main>"
            )

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)
    source = Source(
        id="gurye-test",
        name="구례군청 보도자료",
        region="전남 구례",
        type="html_board",
        list_url="https://example.com/list",
        include_url_contains=["/view/"],
        selectors={"link": "a[href]", "content": ["main"]},
    )

    items = collect_html_board(source, limit=1)

    assert len(items) == 1
    assert items[0].title == "구례군 새 사업 추진"


def test_collect_html_board_limits_connection_setup_retries(monkeypatch):
    monkeypatch.setattr("news_summary.collectors.time.sleep", lambda seconds: None)

    class FakeClient:
        calls = 0

        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            type(self).calls += 1
            raise httpx.ConnectTimeout("TLS 연결 시간 초과")

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)
    source = Source(
        id="timeout-test",
        name="응답 지연 기관",
        region="전남",
        type="html_board",
        list_url="https://example.com/list",
    )

    try:
        collect_html_board(source, limit=1)
    except httpx.ConnectTimeout:
        pass

    assert FakeClient.calls == 2


def test_collect_html_board_skips_failed_detail_and_continues(monkeypatch):
    monkeypatch.setattr("news_summary.collectors.time.sleep", lambda seconds: None)

    class FakeResponse:
        status_code = 200

        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            if "list" in url:
                return FakeResponse(
                    "<a href='https://example.com/view/1'>무안군 첫 사업 추진</a>"
                    "<a href='https://example.com/view/2'>무안군 둘째 사업 추진</a>"
                )
            if url.endswith("/1"):
                raise httpx.RemoteProtocolError("server disconnected")
            return FakeResponse(
                "<main>무안군은 둘째 사업을 추진한다고 밝혔다. "
                "무안군은 주민 편의를 높이기 위해 현장 점검과 관계 기관 협의를 이어갈 계획이라고 설명했다. "
                "이번 사업은 지역 주민의 생활 여건을 개선하고 행정 서비스를 안정적으로 제공하기 위해 마련됐다.</main>"
            )

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)
    source = Source(
        id="muan-test",
        name="무안군청 보도자료",
        region="전남 무안",
        type="html_board",
        list_url="https://example.com/list",
        include_url_contains=["/view/"],
        selectors={"link": "a[href]", "content": ["main"]},
    )

    items = collect_html_board(source, limit=2)

    assert len(items) == 1
    assert items[0].title == "무안군 둘째 사업 추진"


def test_collect_html_board_builds_detail_url_from_onclick(monkeypatch):
    class FakeResponse:
        status_code = 200

        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            if "list" in url:
                return FakeResponse(
                    """
                    <table>
                      <tr>
                        <td><a href="#" onclick="searchDetail('10996')">북구, 음식물 감량 지원</a></td>
                        <td>청소행정과</td>
                        <td>2026-06-08</td>
                      </tr>
                    </table>
                    """
                )
            assert "news_epct_no=10996" in url
            return FakeResponse(
                """
                <table summary="보도자료 상세조회">
                  <tr>
                    <td colspan="4" style="word-break:break-all;">
                      북구는 음식물 쓰레기 배출량을 줄이기 위한 지원금을 지급한다고 밝혔다.
                      북구는 대상 사업장을 선정해 설치비 일부를 지원하고 현장 점검을 이어갈 계획이다.
                      이번 사업은 폐기물 감량과 쾌적한 도시 환경 조성을 위해 마련됐다.
                    </td>
                  </tr>
                </table>
                """
            )

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)
    source = Source(
        id="bukgu-test",
        name="광주 북구청 보도자료",
        region="광주 북구",
        type="html_board",
        list_url="https://example.com/list",
        include_url_contains=["news_epct_no="],
        selectors={
            "item": "tr",
            "link": "a[onclick*='searchDetail']",
            "title": "a[onclick*='searchDetail']",
            "published_at": "td:nth-child(3)",
            "detail_url_template": "/detail?news_epct_no={detail_id}",
            "content": ["table[summary='보도자료 상세조회'] td[colspan='4']"],
        },
    )

    items = collect_html_board(source, limit=1)

    assert len(items) == 1
    assert items[0].url == "https://example.com/detail?news_epct_no=10996"
    assert items[0].published_at == "2026-06-08"


def test_canonical_url_strips_board_session_path_segments():
    url = (
        "https://www.gurye.go.kr/board/view.do;gurye.go.kr=ABC123"
        "?bbsId=BBS_0000000000000300&nttId=78378"
    )

    assert _canonical_url(url) == (
        "https://www.gurye.go.kr/board/view.do"
        "?bbsId=BBS_0000000000000300&nttId=78378"
    )


def test_canonical_url_normalizes_suncheon_press_release_aliases():
    assert (
        _canonical_url("https://www.suncheon.go.kr/kr/news/0006/0001/?mode=view&seq=71413")
        == "https://sc.go.kr/kr/news/0006/0001/?mode=view&seq=71413"
    )
    assert (
        _canonical_url("https://m.suncheon.go.kr/kr/news/0006/0001/?mode=view&seq=71413")
        == "https://sc.go.kr/kr/news/0006/0001/?mode=view&seq=71413"
    )


def test_validated_release_records_original_text_check():
    source = Source(
        id="sample",
        name="광주시청",
        region="광주",
        type="html_board",
    )

    item = _validated_release(
        source=source,
        title="광주시, 지역 돌봄 사업 확대",
        url="https://example.go.kr/board/view.do;jsessionid=ABC?nttId=1",
        content=(
            "광주시는 지역 돌봄 사업을 확대한다고 밝혔다. "
            "시는 동 행정복지센터와 함께 신청 가구를 확인하고, "
            "현장 의견을 반영해 지원 대상을 넓힐 계획이라고 설명했다."
        ),
        published_at="2026-05-20",
    )

    assert item is not None
    assert item.validation_status == "검증 완료"
    assert "제목 핵심어" in item.validation_note
    assert item.url == "https://example.go.kr/board/view.do?nttId=1"


def test_validated_release_rejects_menu_noise():
    source = Source(
        id="sample",
        name="군청",
        region="전남",
        type="html_board",
    )

    item = _validated_release(
        source=source,
        title="장성군, 청년 지원사업 추진",
        url="https://example.go.kr",
        content=(
            "본문 바로가기 주메뉴 통합검색 로그인 회원가입 사이트맵 "
            "전자민원 분야별정보 열린군정 조직도 개인정보처리방침 "
            "대표누리집 바로가기 관광누리집 바로가기 문화관광 바로가기"
        ),
        published_at=None,
    )

    assert item is None


def test_validated_release_rejects_attachment_metadata_only():
    source = Source(
        id="jeonnam",
        name="전라남도청 보도자료",
        region="전남",
        type="html_board",
    )

    item = _validated_release(
        source=source,
        title="전남도, 2027년 국고 건의사업 대응전략 논의",
        url="https://www.jeonnam.go.kr/M7116/boardView.do?seq=1961617",
        content=(
            "전남도, 2027년 국고 건의사업 대응전략 논의 작성일 2026-05-20 "
            "담당부서 예산담당관 전남도, 2027년 국고 건의사업 대응전략 논의.hwp "
            "다운로드 236KB 다운로드 미리보기 바로듣기 국고 건의사업 중앙부처 반영 "
            "중간 보고회1.jpg 다운로드 1.03MB 다운로드 미리보기"
        ),
        published_at="2026-05-20",
    )

    assert item is None


def test_collect_html_board_keeps_body_photo_served_from_preview_endpoint(monkeypatch):
    class FakeResponse:
        status_code = 200

        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            if url.endswith("/list"):
                return FakeResponse('<ul><li><a href="/view/1">해남군 미소 기획전 개최</a></li></ul>')
            return FakeResponse(
                """
                <div class="data_cont">
                  <p>해남군은 지역 농특산물을 널리 알리기 위한 기획전을 다음 달부터 연다고 밝혔다.</p>
                  <p>군은 참여 업체를 모집하고 현장 홍보와 판촉 행사를 함께 이어갈 계획이다.</p>
                  <p>기획전은 지역 농가의 판로를 넓히고 소비자 접점을 늘리기 위해 마련됐다.</p>
                  <img src="https://portal.example.go.kr/jfile/preview.do?fileId=abc123&fileSeq=1" alt="기획전 사진">
                  <img src="/images/btn_preview.png" alt="미리보기">
                </div>
                """
            )

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)
    source = Source(
        id="preview-endpoint-test",
        name="미리보기 주소 테스트 군청",
        region="전남",
        type="html_board",
        list_url="https://example.com/list",
        base_url="https://example.com",
        include_url_contains=["/view/"],
        selectors={"link": "a[href]", "content": [".data_cont"]},
    )

    items = collect_html_board(source, limit=1)

    # preview.do라도 파일 식별자를 받는 주소는 실제 보도사진이므로 수집한다.
    image_urls = [asset.url for asset in items[0].assets if asset.is_image]
    assert image_urls == ["https://portal.example.go.kr/jfile/preview.do?fileId=abc123&fileSeq=1"]
    # 파일 식별자가 없는 미리보기 버튼 이미지는 그대로 걸러진다.
    assert not [url for url in image_urls if "btn_preview" in url]


def test_collect_html_board_builds_download_url_from_go_download_script(monkeypatch):
    class FakeResponse:
        status_code = 200

        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            if url.endswith("/list"):
                return FakeResponse('<ul><li><a href="/view/1">순천시 폭염 예방 물품 지원</a></li></ul>')
            return FakeResponse(
                """
                <form name="form1" method="post" action="http://eminwon.example.go.kr/emwp/jsp/ofr/FileDownNew.jsp">
                  <input type="hidden" name="user_file_nm" value="" />
                  <input type="hidden" name="sys_file_nm" value="" />
                  <input type="hidden" name="file_path" value="" />
                </form>
                <div class="contents">
                  <p>순천시는 폭염에 대비해 외국인 계절근로자에게 예방 물품을 나눠줬다고 밝혔다.</p>
                  <p>시는 농가와 협력해 물품을 배포하고 현장 점검을 이어갈 계획이다.</p>
                  <p>지원 대상과 물품 종류는 수요를 반영해 늘려갈 예정이다.</p>
                  <a href="javascript:goDownLoad('user+tok==','sys+tok==','/path+tok')">기념 촬영.jpg</a>
                </div>
                """
            )

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)
    source = Source(
        id="go-download-test",
        name="스크립트 첨부 테스트 시청",
        region="전남",
        type="html_board",
        list_url="https://example.com/list",
        base_url="https://example.com",
        include_url_contains=["/view/"],
        selectors={"link": "a[href]", "content": [".contents"]},
    )

    items = collect_html_board(source, limit=1)

    assets = items[0].assets
    assert len(assets) == 1
    asset = assets[0]
    # 폼 전송으로만 받던 첨부를 GET 주소로 바꿔 썸네일·다운로드에 그대로 쓴다.
    assert asset.url.startswith("https://eminwon.example.go.kr/emwp/jsp/ofr/FileDownNew.jsp?")
    assert "user_file_nm=user%2Btok%3D%3D" in asset.url
    assert "sys_file_nm=sys%2Btok%3D%3D" in asset.url
    assert "file_path=%2Fpath%2Btok" in asset.url
    assert asset.is_image is True
    assert asset.content_type == "image/jpeg"
    assert asset.filename == "기념 촬영.jpg"


def test_collect_json_board_collects_assets_from_detail_api(monkeypatch):
    class FakeResponse:
        status_code = 200

        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

        def raise_for_status(self):
            return None

    list_payload = {
        "RSLT_DATA": {
            "boardContentsList": [
                {
                    "dataSid": 819033,
                    "dataTitle": "담양군, 상품권 운영 개선",
                    "dataContent": (
                        "<p>담양군은 상품권 이용자의 편의를 높이기 위해 운영 방식을 개선한다고 밝혔다.</p>"
                        "<p>군은 가맹점 등록 절차를 간소화하고 부정유통 관리도 지속해 나갈 계획이다.</p>"
                        "<p>이번 개선으로 이용자가 구매 단계에서 받는 혜택이 한층 늘어날 것으로 기대된다.</p>"
                    ),
                    "registerDate": "2026-07-28",
                }
            ]
        }
    }
    detail_payload = {
        "RSLT_DATA": {
            "boardDetail": {
                "boardContentsFileList": [
                    {"fileNm": "보도자료.hwpx", "fileSid": 213912},
                    {"fileNm": "담양군청(2026.07).jpg", "fileSid": 213913},
                ]
            }
        }
    }

    requested = []

    class FakeClient:
        def __init__(self, **kwargs):
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            self.closed = True
            return False

        def get(self, url, params=None):
            # 실제 httpx.Client처럼 닫힌 뒤 쓰면 실패해야 한다(첨부 조회가 with 밖으로 나가는 회귀 방지).
            if self.closed:
                raise RuntimeError("Cannot send a request, as the client has been closed.")
            requested.append(url)
            if "getBoardDetail" in url:
                return FakeResponse(detail_payload)
            return FakeResponse(list_payload)

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)
    source = Source(
        id="json-detail-asset-test",
        name="상세 API 첨부 테스트 군청",
        region="전남",
        type="json_board",
        list_url="https://example.com/board/getContentsList",
        base_url="https://example.com",
        include_url_contains=["/board/detail"],
        selectors={
            "items_path": "RSLT_DATA.boardContentsList",
            "title_field": "dataTitle",
            "content_field": "dataContent",
            "published_at_field": "registerDate",
            "url_template": "/board/detail?dataSid={dataSid}",
            "detail_api_url_template": "/board/getBoardDetail?dataSid={dataSid}",
            "files_path": "RSLT_DATA.boardDetail.boardContentsFileList",
            "file_url_template": "/board/getFile?fileSid={fileSid}",
            "file_name_field": "fileNm",
        },
    )

    items = collect_json_board(source, limit=1)

    assert len(items) == 1
    assets = items[0].assets
    assert [asset.asset_type for asset in assets] == ["file", "image"]
    assert assets[1].url == "https://example.com/board/getFile?fileSid=213913"
    assert assets[1].content_type == "image/jpeg"
    assert assets[1].title == "담양군청(2026.07).jpg"
    assert any("getBoardDetail" in url for url in requested)


def test_collect_json_board_without_detail_config_skips_asset_lookup(monkeypatch):
    class FakeResponse:
        status_code = 200

        def json(self):
            return {
                "RSLT_DATA": {
                    "boardContentsList": [
                        {
                            "dataSid": 1,
                            "dataTitle": "테스트군 사업 추진",
                            "dataContent": (
                                "<p>테스트군은 주민 편의를 높이기 위해 새로운 사업을 추진한다고 밝혔다.</p>"
                                "<p>군은 관계 기관 협의를 거쳐 다음 달부터 사업을 본격적으로 시작할 계획이다.</p>"
                                "<p>사업 대상과 세부 일정은 주민 의견을 수렴해 확정할 예정이다.</p>"
                            ),
                            "registerDate": "2026-07-28",
                        }
                    ]
                }
            }

        def raise_for_status(self):
            return None

    calls = []

    class FakeClient:
        def __init__(self, **kwargs):
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            self.closed = True
            return False

        def get(self, url, params=None):
            if self.closed:
                raise RuntimeError("Cannot send a request, as the client has been closed.")
            calls.append(url)
            return FakeResponse()

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)
    source = Source(
        id="json-no-detail-test",
        name="상세 설정 없는 테스트 군청",
        region="전남",
        type="json_board",
        list_url="https://example.com/board/getContentsList",
        base_url="https://example.com",
        include_url_contains=["/board/detail"],
        selectors={
            "items_path": "RSLT_DATA.boardContentsList",
            "title_field": "dataTitle",
            "content_field": "dataContent",
            "published_at_field": "registerDate",
            "url_template": "/board/detail?dataSid={dataSid}",
        },
    )

    items = collect_json_board(source, limit=1)

    # 상세 API 설정이 없으면 추가 요청 없이 기존처럼 동작한다.
    assert items[0].assets == []
    assert len(calls) == 1


def test_gurye_config_collects_main_list_only_with_list_dates(monkeypatch):
    # 2026-12-03 구례 목록에 '오늘의 구례' 팝업(지난 글 링크 61개)이 생겼고, 상세 '작성일'은 모든 글이 12-03이다.
    # 본 목록(div.board_photo)만 받고 게시일은 목록 span.date를 써야 지난 글이 새 글로 들어가지 않는다
    # (docs/01-plan/features/gurye-today-popup-fix.plan.md).
    source = next(s for s in load_sources(Path("config/municipalities.yaml")) if s.id == "gurye-county")
    view = "/board/view.do?bbsId=BBS_0000000000000300&pageIndex=1&menuNo=115004006000&nttId="
    list_html = f"""
    <div id="contentArea"><div id="content"><div class="boardGroup"><div class="board_photo"><ul>
      <li><a href="{view}84801"><div class="txt"><span class="tit">구례군, 적극행정 우수공무원 선정</span>
          <span class="date">2026-12-03</span></div></a></li>
      <li><a href="{view}84789"><div class="txt"><span class="tit">구례군, 전기안전토털서비스 실시</span>
          <span class="date">2026-11-27</span></div></a></li>
    </ul></div></div></div></div>
    <div id="todayGurye_view" class="layer_pop"><div class="todayGurye_view_wrap"><div class="con">
      <div class="today_section"><ul>
        <li class="news"><a href="{view}84736"><span class="tag">보도자료</span><em>구례오리협회, 청둥오리훈제 기탁</em></a></li>
        <li class="news"><a href="{view}84728"><span class="tag">보도자료</span><em>구례군, 신규공직자 워크숍 성료</em></a></li>
      </ul></div></div></div></div>
    """
    bodies = {
        "84801": "구례군은 적극행정 우수공무원을 선정했다고 밝혔다. 구례군은 군정 발전에 기여한 공무원을 심사해 "
        "우수공무원으로 선정하고 시상했다. 군은 앞으로도 적극행정 문화를 확산하기 위해 노력할 계획이다.",
        "84789": "구례군은 지난 26일 한국전기안전공사와 협력해 전기안전토털서비스를 실시했다고 밝혔다. 구례군은 "
        "마을 주민의 노후 전기설비를 점검하고 교체했다. 군은 앞으로도 전기안전 서비스를 이어갈 계획이다.",
    }
    requested = []

    class FakeResponse:
        status_code = 200

        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            requested.append(url)
            if "list.do" in url:
                return FakeResponse(list_html)
            ntt_id = url.rsplit("nttId=", 1)[-1]
            body = bodies.get(ntt_id, "구례군은 지난 행사를 마쳤다고 밝혔다. " * 6)
            return FakeResponse(
                "<div class='view_info'>작성자 : 담당과 작성일 : 2026-12-03 조회수 : 271</div>"
                f"<div class='board_view'>{body}</div>"
            )

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)

    items = collect_html_board(source, limit=30)

    assert [(item.url.rsplit("nttId=", 1)[-1], item.published_at[:10]) for item in items] == [
        ("84801", "2026-12-03"),
        ("84789", "2026-11-27"),
    ]
    assert not any(url.endswith(("84736", "84728")) for url in requested)


def test_gurye_photo_inside_popup_slider_is_kept_as_press_photo(monkeypatch):
    # 구례 상세는 보도사진을 본문 안 div.popup > ul.popup_slide(확대 슬라이더)에 넣는다. 조상 클래스 'popup'이
    # 장식 이미지 단서로 잡혀 12/01~07 구례 사진이 0장이었다. 첨부 식별자(atchFileId)로 받는 이미지는 실제 첨부라
    # 조상 클래스로 버리지 않는다. 같은 슬라이더의 고정 버튼 아이콘은 계속 버린다.
    source = next(s for s in load_sources(Path("config/municipalities.yaml")) if s.id == "gurye-county")
    view = "/board/view.do?bbsId=BBS_0000000000000300&pageIndex=1&menuNo=115004006000&nttId="
    list_html = f"""
    <div class="board_photo"><ul>
      <li><a href="{view}84789"><div class="txt"><span class="tit">구례군, 전기안전토털서비스 실시</span>
          <span class="date">2026-11-27</span></div></a></li>
    </ul></div>
    """
    detail_html = (
        "<div class='board_view'><h3>구례군, 전기안전토털서비스 실시</h3>"
        "<ul class='write_info'><li><strong>작성일</strong> : 2026-12-03</li></ul>"
        "<div class='board_con'><div class='popup'><ul class='popup_slide slide_web'>"
        "<img alt='' src='/board/getImage.do;gurye.go.kr=852C175C8D2E?atchFileId=FILE_000000000094266&amp;fileSn=0'>"
        "</ul><div class='popup_btn'><a class='prev' href='#none'>이전</a>"
        "<img src='/images/homepage/www/kr/main/icon_popup_play.png' alt='재생'></div></div>"
        "구례군은 지난 26일 한국전기안전공사와 함께 3개 마을 주민을 대상으로 전기안전토털서비스를 추진했다고 밝혔다. "
        "이번 사업은 전기안전 취약가구의 안전사고 예방을 위해 마련됐으며 직원 등 총 30명이 참여했다.</div></div>"
    )

    class FakeResponse:
        status_code = 200

        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            return FakeResponse(list_html if "list.do" in url else detail_html)

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)

    items = collect_html_board(source, limit=30)

    assert len(items) == 1
    images = [asset for asset in items[0].assets if asset.is_image]
    assert [asset.url for asset in images] == [
        "https://www.gurye.go.kr/board/getImage.do?atchFileId=FILE_000000000094266&fileSn=0"
    ]


class _HtmlResponse:
    status_code = 200

    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        return None


def _fake_board_client(monkeypatch, pages, requested):
    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            requested.append(url)
            for key, text in pages.items():
                if key in url:
                    return _HtmlResponse(text)
            raise AssertionError(f"unexpected request {url}")

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)


def test_jangseong_config_uses_list_dates_and_full_detail_titles(monkeypatch):
    # 장성 목록 제목은 '...'로 잘려 원문 제목이 잘린 채 저장됐다(2026-12-08 운영 13건 중 7건). 게시일은 목록
    # td.list_reg_date가 아니라 본문 첫 날짜에서 읽혀, 본문이 다른 날짜로 시작하면 틀어질 수 있었다.
    source = next(s for s in load_sources(Path("config/municipalities.yaml")) if s.id == "jangseong-county")
    show = "/home/www/news/jangseong/bodo/show/"
    list_html = f"""
    <table><tbody>
      <tr><td class="list_idx">7,462</td><td class="list_title"><img alt="사진파일" src="/images/board/icon_image.gif">
        <a class="" href="{show}87520?page=1&amp;search=&amp;keyword=">장성군, 농어촌기본소득 미선정… 아쉬움 딛고 다시 ...</a></td>
        <td class="list_department">기획실</td><td class="list_reg_date">2026-12-07</td><td class="list_visit">520</td></tr>
    </tbody></table>
    """
    detail_html = (
        "<div id='content'><div class='show_info'><h3 class='title_en'>장성군, 농어촌기본소득 미선정… 아쉬움 딛고 다시 뛴다</h3>"
        "<p>사업계획 전반 재점검</p></div>"
        "<div class='codeView02'>2026년 12월 3일 농림축산식품부가 발표한 농어촌기본소득 시범사업 선정 결과에 장성이 포함되지 않은 데 "
        "대한 입장을 밝혔다. 김한종 장성군수는 군민의 기대에 부응하지 못한 데 대해 송구함과 아쉬움을 전한다고 말했다.</div></div>"
    )
    requested: list[str] = []
    _fake_board_client(monkeypatch, {"bodo/show/87520": detail_html, "/bodo": list_html}, requested)

    items = collect_html_board(source, limit=30)

    assert [(item.title, item.published_at[:10]) for item in items] == [
        ("장성군, 농어촌기본소득 미선정… 아쉬움 딛고 다시 뛴다", "2026-12-07")
    ]


def test_yeosu_config_reads_only_the_board_table_links(monkeypatch):
    # 여수 링크 선택자가 인쇄 도구(?print=true...mode=view)와 하단 배너(/www/support/banner?...mode=view)까지 잡아
    # 회차마다 게시판 밖 링크 4개를 상세 요청했다. 게시판 표(table.board_basic) 안 링크만 받는다.
    source = next(s for s in load_sources(Path("config/municipalities.yaml")) if s.id == "yeosu-city")
    press = "/www/govt/news/release/press"
    list_html = f"""
    <li class="tools_print"><div class="util_box"><ul>
      <li class="print"><a href="?print=true&page=1&mode=view&idx=543614" title="인쇄하기 새 창으로 열림">인쇄</a></li>
      <li class="make_image"><a href="{press}/screen_print.jpg?mode=view&idx=543614" title="이미지 파일 새 창으로 열림">이미지</a></li>
    </ul></div></li>
    <table class="board_basic"><tbody>
      <tr><td class="align_left"><a href="{press}?idx=585698&mode=view" title="여수시, 오동도 관리권 방향 시민 의견 듣는다">여수시, 오동도 관리권 방향 시민 의견 듣는다</a></td><td>2026-12-08</td></tr>
    </tbody></table>
    <div class="banner_list"><div class="swiper-slide"><a href="/www/support/banner?idx=142685&mode=view" title="여성긴급전화">여성긴급..</a></div></div>
    """
    detail_html = (
        "<div class='board_view'><p>작성일 : 2026-12-08</p>여수시는 오동도 관리권 이관 방향에 대해 시민 의견을 듣는 토론회를 연다고 밝혔다. "
        "시는 토론회에서 나온 의견을 정리해 관리 방향을 정하는 데 반영할 계획이다.</div>"
    )
    requested: list[str] = []
    _fake_board_client(monkeypatch, {"idx=585698": detail_html, press: list_html}, requested)

    items = collect_html_board(source, limit=30)

    assert [item.title for item in items] == ["여수시, 오동도 관리권 방향 시민 의견 듣는다"]
    assert requested[1:] == ["https://www.yeosu.go.kr/www/govt/news/release/press?idx=585698&mode=view"]


def _detail_outage_source() -> Source:
    return Source(
        id="haenam-test",
        name="해남군청 보도자료",
        region="전남 해남",
        type="html_board",
        list_url="https://example.com/list",
        include_url_contains=["/view/"],
        selectors={"link": "a[href]", "content": ["main"]},
    )


def _detail_outage_list(count: int) -> str:
    return "".join(f"<a href='https://example.com/view/{n}'>해남군 {n}번째 사업 추진</a>" for n in range(1, count + 1))


def test_collect_html_board_reports_network_failure_when_every_detail_fetch_fails(monkeypatch):
    # 해남(2026-12): 목록은 열렸는데 상세가 전부 접속 실패 → '수집 결과 0건'이 '사이트 구조 변경'으로 잘못 올라갔고
    # 일시 장애 재검증도 타지 않았다. 마지막 네트워크 오류를 그대로 올려 목록 접속 실패와 같은 분류를 탄다.
    monkeypatch.setattr("news_summary.collectors.time.sleep", lambda seconds: None)
    detail_calls: list[str] = []

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            if "list" in url:
                return _HtmlResponse(_detail_outage_list(2))
            detail_calls.append(url)
            raise httpx.ConnectTimeout("TLS 연결 시간 초과")

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)

    with pytest.raises(httpx.ConnectTimeout) as excinfo:
        collect_html_board(_detail_outage_source(), limit=2)

    assert {url.rsplit("/", 1)[-1] for url in detail_calls} == {"1", "2"}
    stage, reason = classify_collection_failure(excinfo.value)
    assert stage == "외부 사이트 응답 지연"
    assert is_transient_site_failure(stage, reason)
    assert _should_retry_transient_collection_failure(stage, reason)


def test_collect_html_board_stops_after_three_straight_detail_failures_with_nothing_fetched(monkeypatch):
    # 상세 서버가 죽었으면 목록 30행을 다 두드리지 않는다(행마다 접속 시간 초과 ×2 → 회차가 수십 분 늘어난다).
    monkeypatch.setattr("news_summary.collectors.time.sleep", lambda seconds: None)
    detail_calls: list[str] = []

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            if "list" in url:
                return _HtmlResponse(_detail_outage_list(6))
            detail_calls.append(url)
            raise httpx.ConnectError("All connection attempts failed")

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)

    with pytest.raises(httpx.ConnectError):
        collect_html_board(_detail_outage_source(), limit=30)

    assert len({url.rsplit("/", 1)[-1] for url in detail_calls}) == 3


def test_collect_html_board_keeps_structure_failure_when_a_fetched_detail_has_no_body(monkeypatch):
    # 경계: 상세를 한 건이라도 받았는데 본문이 없으면 여전히 구조 변경이다.
    monkeypatch.setattr("news_summary.collectors.time.sleep", lambda seconds: None)

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            if "list" in url:
                return _HtmlResponse(_detail_outage_list(2))
            if url.endswith("/1"):
                raise httpx.ConnectTimeout("TLS 연결 시간 초과")
            return _HtmlResponse("<div class='renamed-body'>본문 선택자가 바뀌었다.</div>")

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)

    with pytest.raises(CollectionError) as excinfo:
        collect_html_board(_detail_outage_source(), limit=2)

    assert "수집 결과 0건" in str(excinfo.value)
    assert classify_collection_failure(excinfo.value)[0] == "사이트 구조 변경"


def _empty_list_client(monkeypatch, list_pages, requested):
    # 목록 응답을 차례로 돌려주는 가짜 클라이언트. 상세는 언제나 정상 본문을 준다.
    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url):
            requested.append(url)
            if "list" in url:
                return _HtmlResponse(list_pages[min(len([u for u in requested if "list" in u]), len(list_pages)) - 1])
            return _HtmlResponse(
                "<main>곡성군은 겨울철 한파에 대비해 취약계층 난방비 지원을 확대한다고 밝혔다. "
                "곡성군은 읍면 행정복지센터와 함께 대상 가구를 직접 찾아가 신청을 돕고 지원 일정을 안내할 계획이라고 설명했다.</main>"
            )

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)


def _empty_list_source() -> Source:
    return Source(
        id="gokseong-test",
        name="곡성군청 보도자료",
        region="전남 곡성",
        type="html_board",
        list_url="https://example.com/list",
        include_url_contains=["/view/"],
        selectors={"link": "a[href*='/view/']", "content": ["main"]},
    )


def test_collect_html_board_refetches_list_once_when_it_has_no_candidates(monkeypatch):
    # 서버에만 가끔 링크 없는 200 목록(오류·차단 안내)이 와 '사이트 구조 변경'으로 기록됐다.
    # 같은 설정으로 9분 뒤 재검증은 정상이었다(2026-12-09 곡성 15:02→15:11, 신안 7일 13건). 목록을 한 번 더 받아 본다.
    sleeps: list[float] = []
    monkeypatch.setattr("news_summary.collectors.time.sleep", sleeps.append)
    requested: list[str] = []
    _empty_list_client(
        monkeypatch,
        [
            "<html><head><title>서비스 점검 안내</title></head><body>잠시 후 다시 이용해 주세요.</body></html>",
            "<a href='https://example.com/view/1'>곡성군, 취약계층 난방비 지원 확대</a>",
        ],
        requested,
    )

    items = collect_html_board(_empty_list_source(), limit=5)

    assert [item.title for item in items] == ["곡성군, 취약계층 난방비 지원 확대"]
    assert [url for url in requested if "list" in url] == ["https://example.com/list"] * 2
    assert sleeps and all(0 < seconds <= 5 for seconds in sleeps)


def test_collect_html_board_reports_what_the_empty_list_page_was(monkeypatch):
    # 두 번 다 비면 지금처럼 구조 변경으로 올리되, 다음에 원인을 확정할 수 있게 응답 모양을 메시지에 남긴다.
    monkeypatch.setattr("news_summary.collectors.time.sleep", lambda seconds: None)
    requested: list[str] = []
    blocked = "<html><head><title>접근이 차단되었습니다</title></head><body>요청을 처리할 수 없습니다.</body></html>"
    _empty_list_client(monkeypatch, [blocked, blocked], requested)

    with pytest.raises(CollectionError) as caught:
        collect_html_board(_empty_list_source(), limit=5)

    message = str(caught.value)
    assert "목록에서 보도자료 후보를 찾지 못했습니다. 사이트 구조 변경 가능성" in message
    assert "접근이 차단되었습니다" in message
    assert f"{len(blocked)}자" in message
    assert [url for url in requested if "list" in url] == ["https://example.com/list"] * 2
    assert classify_collection_failure(caught.value)[0] == "사이트 구조 변경"


def test_collect_json_board_retries_a_dropped_list_request(monkeypatch):
    # 담양(json_board)은 7일에 10번 '사이트 접속' 실패가 났고 매번 몇 분 뒤 재검증에서 통과했다. html_board는
    # 목록 요청을 _get_with_retries로 다시 시도하는데 json_board만 한 번 요청하고 끝냈다(2026-12-11).
    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"items": [{"id": 7, "title": "담양군, 새 사업 추진", "content": "담양군은 새 사업을 추진한다고 밝혔다. 군은 주민 편의를 높이기 위해 다음 달부터 신청 접수를 시작하고, 관련 기관과 현장 점검을 이어갈 계획이라고 밝혔다. 군은 읍면 행정복지센터에서도 신청을 받고, 자세한 내용은 군 누리집에 안내한다.", "date": "2026-12-10"}]}

    calls = []

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url, params=None):
            calls.append((url, params))
            if len(calls) == 1:
                raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
            return FakeResponse()

    monkeypatch.setattr("news_summary.collectors.httpx.Client", FakeClient)
    monkeypatch.setattr("news_summary.collectors.time.sleep", lambda seconds: None)
    source = Source(
        id="json-retry",
        name="JSON 게시판",
        region="전남",
        type="json_board",
        list_url="https://example.go.kr/api",
        base_url="https://example.go.kr",
        selectors={
            "params": {"boardId": "BBS_SAMPLE"},
            "items_path": "items",
            "title_field": "title",
            "content_field": "content",
            "published_at_field": "date",
            "url_template": "/board/detail?id={id}",
        },
    )

    items = collect_json_board(source)

    assert len(calls) == 2
    assert calls[1] == ("https://example.go.kr/api", {"boardId": "BBS_SAMPLE"})
    assert [item.title for item in items] == ["담양군, 새 사업 추진"]


def _yeonggwang_like_source(**selectors_override) -> Source:
    selectors = {
        "params": {"bbsSeq": 23, "page": 0},
        "items_path": "data.paginationInfo.content",
        "title_field": "title",
        "content_field": "summary",
        "published_at_field": "insertDt",
        "url_template": "/www/bbs/23/{postSeq}",
        "detail_api_url_template": "/api/bbs/post/{postSeq}?bbsSeq=23&reloadYn=N",
        "detail_content_path": "data.item.content",
    }
    selectors.update(selectors_override)
    return Source(
        id="json-detail",
        name="영광군청 보도자료",
        region="전남",
        type="json_board",
        list_url="https://example.go.kr/api/bbs/post/page",
        base_url="https://example.go.kr",
        include_url_contains=["/www/bbs/23/"],
        selectors=selectors,
    )


FULL_BODY = (
    "<p><span>영광군치매안심센터는 지난 17일 영광모범운전자회와 치매안심택시 송영서비스 업무협약을 체결했다.</span></p>"
    "<p>치매안심택시 송영서비스는 거동이 불편하거나 교통 접근성이 낮은 주민에게 이동 편의를 제공한다. "
    "군은 협약을 계기로 치매환자 이동 문턱을 낮추고 서비스 이용 대상을 넓혀 나갈 계획이다.</p>"
)


def _detail_board_client(detail_status: int = 200, thumbnail: dict | None = None):
    calls = []

    class FakeResponse:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError("error", request=httpx.Request("GET", "https://example.go.kr"), response=None)

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url, params=None):
            calls.append(url)
            if url.endswith("/api/bbs/post/page"):
                return FakeResponse(
                    200,
                    {
                        "data": {
                            "paginationInfo": {
                                "content": [
                                    {
                                        "postSeq": 225617,
                                        "title": "치매환자 이동 문턱 낮춘다!",
                                        "summary": (
                                            "치매환자 이동 문턱 낮춘다! - 영광군치매안심센터는 지난 17일 영광모범운전자회와 "
                                            "치매안심택시 송영서비스 업무협약을 체결했다. 치매안심택시 송영서비스는 거동이 "
                                            "불편하거나 교통 접근성이 낮아 치매안심센터 이용에 어려움을 겪는 주민들에게 이동 편의를 …"
                                        ),
                                        "insertDt": "2026-12-18 13:29:12",
                                    }
                                ]
                            }
                        }
                    },
                )
            item = {"content": FULL_BODY, "fileList": []}
            if thumbnail is not None:
                item["thumbnailFile"] = thumbnail
            return FakeResponse(detail_status, {"data": {"item": item}})

    return FakeClient, calls


def test_collect_json_board_takes_full_body_from_detail_api(monkeypatch):
    # 영광군청은 2026-12-17 누리집을 새로 만들며 목록 API에 잘린 요약(…)만 주고 본문은 상세 API에만 둔다.
    fake_client, calls = _detail_board_client()
    monkeypatch.setattr("news_summary.collectors.httpx.Client", fake_client)

    items = collect_json_board(_yeonggwang_like_source())

    assert [item.url for item in items] == ["https://example.go.kr/www/bbs/23/225617"]
    assert "서비스 이용 대상을 넓혀 나갈 계획이다" in items[0].content
    assert "…" not in items[0].content
    assert items[0].published_at.startswith("2026-12-18")
    assert calls[1] == "https://example.go.kr/api/bbs/post/225617?bbsSeq=23&reloadYn=N"


def test_collect_json_board_skips_item_when_detail_body_fails(monkeypatch):
    # 상세 API가 실패하면 잘린 요약을 원문으로 저장하지 않는다 — 다음 회차가 다시 받는다.
    fake_client, _calls = _detail_board_client(detail_status=500)
    monkeypatch.setattr("news_summary.collectors.httpx.Client", fake_client)

    assert collect_json_board(_yeonggwang_like_source()) == []


YEONGGWANG_PHOTO_SELECTORS = {
    "files_path": "data.item.thumbnailFile",
    "file_url_template": "/api/file/download/{fileSeq}?fileMaskNm={fileMaskNm}&inline=true",
    "file_name_field": "fileNm",
    "file_ext_field": "fileExt",
    "file_skip_name_contains": ["군청전경"],
}


def test_collect_json_board_takes_single_thumbnail_dict_as_photo(monkeypatch):
    # 영광 새 누리집은 사진을 본문·fileList가 아니라 대표 사진 한 장(dict)으로만 준다. 이름에 확장자가 없다.
    fake_client, _calls = _detail_board_client(
        thumbnail={
            "fileSeq": 203550,
            "fileNm": "5.사진(영광군, 성산근린공원 조성사업)",
            "fileMaskNm": "46990d6b063c4515a680134f2481d52a",
            "fileExt": "png",
        }
    )
    monkeypatch.setattr("news_summary.collectors.httpx.Client", fake_client)

    items = collect_json_board(_yeonggwang_like_source(**YEONGGWANG_PHOTO_SELECTORS))

    assert len(items) == 1
    assets = items[0].assets
    assert [asset.url for asset in assets] == [
        "https://example.go.kr/api/file/download/203550?fileMaskNm=46990d6b063c4515a680134f2481d52a&inline=true"
    ]
    assert assets[0].is_image
    assert assets[0].content_type == "image/png"
    assert assets[0].filename == "5.사진(영광군, 성산근린공원 조성사업).png"


def test_collect_json_board_skips_default_county_office_photo(monkeypatch):
    # 사진이 없는 글에는 군청 전경 기본 사진이 대표 사진으로 붙는다 — 보도사진으로 넘기지 않는다(표본 36건 중 15건).
    fake_client, _calls = _detail_board_client(
        thumbnail={
            "fileSeq": 203542,
            "fileNm": "[크기변환]군청전경260824",
            "fileMaskNm": "0f3c2b1a9d8e4f6a8b7c6d5e4f3a2b1c",
            "fileExt": "jpg",
        }
    )
    monkeypatch.setattr("news_summary.collectors.httpx.Client", fake_client)

    items = collect_json_board(_yeonggwang_like_source(**YEONGGWANG_PHOTO_SELECTORS))

    assert len(items) == 1
    assert items[0].assets == []


MUAN_BODY = (
    '<p><img src="/upload/www/bbs/post/file/1798102981.jpg" alt="붙임1 음식문화개선사업 평가 3년연속 우수기관 선정.jpg"></p>'
    "<p>- 안전하고 위생적인 외식환경 조성 및 음식문화 개선 노력 인정 -</p>"
    "<p>전남광주통합특별시 무안군은 전남광주통합특별시가 주관한 2026년 음식문화개선 사업 평가에서 "
    "3년 연속 우수기관으로 선정됐다고 밝혔다. 이번 평가는 위생등급제 지정, 좋은 식단 실천, "
    "음식점 시설 개선 지원 등 음식문화개선 사업 추진 실적을 종합적으로 평가했다.</p>"
)


def _muan_like_source(**selectors_override) -> Source:
    selectors = {
        "params": {"bbsSeq": 170, "bbsClSeq": 14, "page": 0},
        "items_path": "data.paginationInfo.content",
        "title_field": "title",
        "content_field": "content",
        "published_at_field": "insertDt",
        "url_template": "/www/bbs/170/{postSeq}?bbsClSeq=14",
        "detail_api_url_template": "/api/bbs/post/{postSeq}?bbsSeq=170&reloadYn=N",
        "files_path": "data.item.fileList",
        "file_url_template": "/api/file/download/{fileSeq}?fileMaskNm={fileMaskNm}&inline=true",
        "file_name_field": "fileNm",
        "file_ext_field": "fileExt",
        "legacy_url_template": "/www/openmuan/new/report/report?idx={originId}&mode=view",
    }
    selectors.update(selectors_override)
    return Source(
        id="muan-like",
        name="무안군청 보도자료",
        region="전남",
        type="json_board",
        list_url="https://example.go.kr/api/bbs/post/page",
        base_url="https://example.go.kr",
        include_url_contains=["/www/bbs/170/"],
        selectors=selectors,
    )


def _muan_board_client(origin_id: str | None):
    calls = []
    file_entry = {
        "fileSeq": 128768,
        "fileNm": "붙임1 음식문화개선사업 평가 3년연속 우수기관 선정",
        "fileMaskNm": "1798102981.jpg",
        "filePath": "/upload/www/bbs/post/file",
        "fileExt": "jpg",
    }

    class FakeResponse:
        status_code = 200

        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url, params=None):
            calls.append((url, params))
            item = {
                "postSeq": 89682,
                "originId": origin_id,
                "title": "무안군, 음식문화개선 사업 3년 연속 우수기관 선정",
                "content": MUAN_BODY,
                "insertDt": "2026-12-24 18:03:01",
                "fileList": [file_entry],
            }
            if url.endswith("/api/bbs/post/page"):
                return FakeResponse({"data": {"paginationInfo": {"content": [item]}}})
            return FakeResponse({"data": {"item": item}})

    return FakeClient, calls


def test_collect_json_board_takes_muan_list_body_and_file_list_photos(monkeypatch):
    # 무안군청은 2026-12-27 영광과 같은 새 누리집으로 바꿨다. 목록 API가 본문 전체를 주고 사진은 상세 fileList에 있다.
    fake_client, calls = _muan_board_client(origin_id="15208321")
    monkeypatch.setattr("news_summary.collectors.httpx.Client", fake_client)

    items = collect_json_board(_muan_like_source())

    assert [item.url for item in items] == ["https://example.go.kr/www/bbs/170/89682?bbsClSeq=14"]
    assert "3년 연속 우수기관으로 선정됐다" in items[0].content
    assert items[0].published_at.startswith("2026-12-24")
    assert calls[0][1] == {"bbsSeq": 170, "bbsClSeq": 14, "page": 0}
    assert calls[1][0] == "https://example.go.kr/api/bbs/post/89682?bbsSeq=170&reloadYn=N"
    assets = items[0].assets
    assert [asset.url for asset in assets] == [
        "https://example.go.kr/api/file/download/128768?fileMaskNm=1798102981.jpg&inline=true"
    ]
    assert assets[0].is_image
    assert assets[0].filename == "붙임1 음식문화개선사업 평가 3년연속 우수기관 선정.jpg"


def test_collect_json_board_builds_previous_url_from_origin_id(monkeypatch):
    # 새 누리집은 옛 글을 옮겨 오며 originId에 옛 주소의 idx를 남겼다 — 저장된 옛 주소 원문을 찾는 열쇠다.
    fake_client, _calls = _muan_board_client(origin_id="15208321")
    monkeypatch.setattr("news_summary.collectors.httpx.Client", fake_client)

    items = collect_json_board(_muan_like_source())

    assert items[0].previous_url == "https://example.go.kr/www/openmuan/new/report/report?idx=15208321&mode=view"


def test_collect_json_board_leaves_previous_url_empty_without_origin_id(monkeypatch):
    # 새 누리집에서 처음 쓴 글은 originId가 비어 있다 — 옛 주소가 없다.
    fake_client, _calls = _muan_board_client(origin_id=None)
    monkeypatch.setattr("news_summary.collectors.httpx.Client", fake_client)

    items = collect_json_board(_muan_like_source())

    assert len(items) == 1
    assert items[0].previous_url is None
