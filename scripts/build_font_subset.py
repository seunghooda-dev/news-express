# Pretendard 가변 글꼴을 자주 쓰는 글자(common)와 드문 글자(rare) 두 파일로 나누는 빌드 도구
"""한 번 만들어 커밋하는 도구다 — 배포 때 돌지 않는다(2026-12-30).

원본(2MB)은 static/fonts/PretendardVariable.woff2에 그대로 둔다 — 카드뉴스가 Pillow로 직접 읽는다.
  python scripts/build_font_subset.py src/news_summary/static/fonts/PretendardVariable.woff2
fonttools와 brotli가 필요하다. 프로젝트 의존성이 아니라 이 도구를 돌릴 때만 설치한다.

- 굵기 축을 400~930으로 좁힌다. 사이트 CSS에 400보다 가는 굵기가 없어 화면은 같고,
  가는 쪽 변형 데이터가 빠져 파일이 작아진다.
- common: 라틴·문장부호·기호·호환 자모와 KS X 1001 한글 2,350자. 모든 화면이 먼저 받는다(preload).
- rare: 원본에 있던 나머지 글자 전부. app.css의 unicode-range 덕분에 화면에 그런 글자가
  있을 때만 받으므로, 글자가 시스템 글꼴로 바뀌는 일 없이 평소 전송량만 줄어든다.
"""
from __future__ import annotations

import argparse
import io
from pathlib import Path

from fontTools.subset import Options, Subsetter
from fontTools.ttLib import TTFont
from fontTools.varLib import instancer

ROOT = Path(__file__).resolve().parents[1]
FONT_DIR = ROOT / "src" / "news_summary" / "static" / "fonts"
CSS_PATH = ROOT / "src" / "news_summary" / "static" / "app.css"
COMMON_NAME = "PretendardVariable-common.woff2"
RARE_NAME = "PretendardVariable-rare.woff2"
RARE_START = "/* rare-font-face:start"
RARE_END = "/* rare-font-face:end */"

COMMON_RANGES = [
    (0x0020, 0x007E),  # 기본 라틴
    (0x00A0, 0x017F),  # 라틴-1 보충·확장 A(é·ō 같은 외국 이름)
    (0x0370, 0x03FF),  # 그리스 문자(μ·α)
    (0x2000, 0x206F),  # 일반 문장부호(‘’“”…※·•)
    (0x2070, 0x20CF),  # 위·아래 첨자, 통화 기호(₩·€)
    (0x2100, 0x218F),  # 글자 모양 기호·숫자 모양(℃·№·Ⅰ)
    (0x2190, 0x23FF),  # 화살표·수학 연산자·기술 기호(→·∼)
    (0x2460, 0x27BF),  # 원 숫자·상자 그리기·도형·기타 기호·딩뱃(①·□·○·★)
    (0x3000, 0x303F),  # 한중일 기호(「」·『』·〈〉)
    (0x3131, 0x318E),  # 호환 자모(ㄱ·ㆍ)
    (0x3200, 0x33FF),  # 괄호·원 문자와 단위(㈜·㉠·㎡·㎞)
    (0xFEFF, 0xFEFF),  # 폭 없는 공백(BOM) — 수집 원문에 자주 섞여 rare에 두면 늘 내려받는다
    (0xFF01, 0xFFEF),  # 전각 기호(～·％)
]


def is_common_hangul(codepoint: int) -> bool:
    """KS X 1001 완성형 2,350자인지 — EUC-KR로 2바이트에 들어가는 음절만 해당한다."""
    return 0xAC00 <= codepoint <= 0xD7A3 and len(chr(codepoint).encode("euc_kr")) == 2


def common_codepoints() -> set[int]:
    codepoints = {c for c in range(0xAC00, 0xD7A4) if is_common_hangul(c)}
    for start, end in COMMON_RANGES:
        codepoints.update(range(start, end + 1))
    return codepoints


def to_unicode_range(codepoints: set[int]) -> str:
    ranges: list[list[int]] = []
    for codepoint in sorted(codepoints):
        if ranges and ranges[-1][1] == codepoint - 1:
            ranges[-1][1] = codepoint
        else:
            ranges.append([codepoint, codepoint])
    return ", ".join(f"U+{a:X}" if a == b else f"U+{a:X}-{b:X}" for a, b in ranges)


def limited_weight_font(source: Path) -> bytes:
    font = instancer.instantiateVariableFont(TTFont(source), {"wght": (400, 930)})
    # 좁힌 글꼴을 곧바로 서브셋하면 gvar 지연 로딩이 빠진 글리프를 찾다 KeyError가 난다 — 한 번 저장했다 다시 읽는다.
    font.flavor = None
    buffer = io.BytesIO()
    font.save(buffer)
    return buffer.getvalue()


def write_subset(font_bytes: bytes, codepoints: set[int], target: Path) -> None:
    font = TTFont(io.BytesIO(font_bytes))
    options = Options()
    options.flavor = "woff2"
    subsetter = Subsetter(options)
    subsetter.populate(unicodes=codepoints)
    subsetter.subset(font)
    font.flavor = "woff2"
    font.save(target)


def rare_font_face(unicode_range: str, newline: str) -> str:
    lines = [
        f"{RARE_START} — scripts/build_font_subset.py가 만든다. 손으로 고치지 않는다.",
        "   드문 한글(KS X 1001 밖 8,822자)과 외국 문자는 화면에 그런 글자가 있을 때만 내려받는다.",
        "   common보다 뒤에 둬야 겹치는 범위에서 이 규칙을 먼저 본다. */",
        "@font-face {",
        '  font-family: "Pretendard Variable";',
        "  font-weight: 400 920;",
        "  font-style: normal;",
        "  font-display: swap;",
        f'  src: url("fonts/{RARE_NAME}") format("woff2-variations");',
        f"  unicode-range: {unicode_range};",
        "}",
        RARE_END,
    ]
    return newline.join(lines)


def replace_rare_block(css: str, block: str) -> str:
    start = css.index(RARE_START)
    end = css.index(RARE_END, start) + len(RARE_END)
    return css[:start] + block + css[end:]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", type=Path, help="원본 PretendardVariable.woff2")
    args = parser.parse_args()

    available = set(TTFont(args.source).getBestCmap())
    common = available & common_codepoints()
    # 제어 문자는 화면 글자가 아니다 — rare 범위에 들어가면 줄바꿈만 있어도 내려받을 수 있다.
    rare = {c for c in available - common if c >= 0x20 and not 0x7F <= c <= 0x9F}

    font_bytes = limited_weight_font(args.source)
    write_subset(font_bytes, common, FONT_DIR / COMMON_NAME)
    write_subset(font_bytes, rare, FONT_DIR / RARE_NAME)

    raw = CSS_PATH.read_bytes().decode("utf-8")
    newline = "\r\n" if "\r\n" in raw else "\n"
    updated = replace_rare_block(raw, rare_font_face(to_unicode_range(rare), newline))
    CSS_PATH.write_bytes(updated.encode("utf-8"))

    for name in (COMMON_NAME, RARE_NAME):
        print(f"{name}: {(FONT_DIR / name).stat().st_size:,} bytes")
    print(f"common {len(common):,}자, rare {len(rare):,}자")


if __name__ == "__main__":
    main()
