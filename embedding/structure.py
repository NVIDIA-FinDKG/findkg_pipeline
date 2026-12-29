"""
모든 문서 형식이 함께 쓰는 자료구조와 표 처리.
파서(HTML, PDF)는 문서를 Block 목록으로 바꾸고, build_sections 가 제목 깊이를 보고 목차별로 묶습니다.
"""
import re
import unicodedata
from dataclasses import asdict, dataclass, field

from settings import HARD_LEVEL, NUMERIC_CELL_MIN, NUMERIC_CELL_RATIO


@dataclass # 클래스 선언은 유지하면서, 초기화 생략
class Table:
    """임베딩하지 않고 원문 그대로 붙여 두는 숫자 표."""
    title: str          # 표 바로 앞의 제목 (없으면 빈 문자열)
    unit: str           # 단위: 백만원, in millions 등 (찾지 못하면 빈 문자열)
    text: str           # 표 원문. 행은 줄바꿈, 칸은 탭으로 구분 (엑셀에 그대로 붙여 넣을 수 있음)
    rows: int
    cols: int
    page: int | None = None     # PDF 쪽 번호 (HTML 은 없음)


@dataclass
class Block:
    """문서를 위에서 아래로 읽을 때의 한 조각 (<p>, <div>, <li>, <h2> 같은 블록 태그를 통해 구분)"""
    kind: str                   # "heading" 제목 | "text" 문단 | "table" 숫자 표
    text: str = ""
    level: int = 0              
    page: int | None = None
    table: Table | None = None


@dataclass
class Section:
    """목차 한 항목과 그 아래 내용."""
    path: list                  
    blocks: list = field(default_factory=list) # Block 객체를 포함


def squash(text):
    """줄바꿈·연속 공백·깨진 제어문자를 공백 하나로 줄입니다."""
    # \u200b(폭 없는 공백)와 \xad(숨은 하이픈)는 비가시성으로 검색과 토큰에 비효율적
    text = re.sub(r"[\u200b\u200c\u200d\ufeff\xad\x00-\x08\x0b-\x1f\x7f]", "", text.replace("\t", " ").replace("\n", " ")
                  .replace("\r", " "))
    return re.sub(r"[\s\u3000\xa0]+", " ", text).strip()


# ── 표 ────────────────────────────────────────────────────────

# 통화 기호, 괄호(음수), △▲(한국·일본의 음수), %, 배수(x) 만 섞인 숫자.  예: $1,234  (5.2)%  △300  12.5x
_NUMBER = re.compile(r"^[\s$€£¥₩￥(\[\-–—−△▲+*NTHKRMBUS$]*\d[\d,.\s'’]*[)\]%xX*†‡]*(?:\(\w{1,2}\))?$")
_DASH = re.compile(r"^[\s$€£¥₩￥()\-–—−%]*[\-–—−][\s$)%]*$|^(?:nil|n/?a|nm)$", re.I)     # 값이 없다는 표시
_YEAR = re.compile(r"^(?:19|20)\d\d$")
_UNIT = re.compile(
    r"[(（\[]?\s*(?:단위|単位|单位|單位|Einheit|Unit)\s*[:：]\s*[^)）\]\n]{1,30}[)）\]]?"
    r"|\(?(?:amounts?\s+|dollars?\s+|expressed\s+)?(?:are\s+)?in\s+(?:\w+\s+){0,3}(?:thousands|millions|billions)[^)\n]{0,40}\)?"
    r"|(?:RMB|HK\$|US\$|NT\$|CNY|TEUR|EUR|USD)\s*[’'‘]?\s*(?:000|million|Mio\.?)"
    r"|[（(](?:百万円|千円|億円|億元|万元|千元|千円、％|百万円、％)[^)）]{0,10}[)）]|\bin\s+(?:TEUR|Mio\.?\s*EUR|T€|Mio\.?\s*€)", re.I)


def is_number(cell):
    return bool(_NUMBER.match(unicodedata.normalize("NFKC", cell)))


def is_numeric_table(rows):
    """숫자 중심 표인지 판단합니다. rows 는 [[칸, 칸, ...], ...].

    글로 된 표(임원 약력, 위험 설명 등)는 False 가 되어 본문처럼 임베딩됩니다.
    연도만 있는 칸(2024)은 제목 줄이나 연혁표에 흔하므로 숫자로 세지 않습니다.
    """
    cells = [c for row in rows for c in row if c]
    numbers = [c for c in cells if is_number(c) and not _YEAR.match(c)]
    dashes = [c for c in cells if _DASH.match(c)]
    if len(numbers) < NUMERIC_CELL_MIN:
        return False
    # 숫자 칸이 많아도 글이 훨씬 길면(번호가 붙은 설명표) 글로 본다
    words = sum(len(c) for c in cells if not is_number(c) and not _DASH.match(c))
    if words > 60 * len(numbers):
        return False
    return (len(numbers) + len(dashes)) / len(cells) >= NUMERIC_CELL_RATIO


def find_unit(*texts):
    """제목이나 표 첫 줄에서 단위 표기를 찾습니다."""
    for text in texts:
        m = _UNIT.search(text or "")
        if m:
            return re.sub(r"^(?:단위|単位|单位|單位|Einheit|Unit)\s*[:：]\s*", "", squash(m[0]).strip("()（）[] "))
    return ""


def make_table(rows, before="", page=None):
    """숫자 표를 Table 로 만듭니다. before 는 표 바로 앞 문단(제목 후보)."""
    rows = [row for row in rows if any(row)]
    # 모든 행에서 비어 있는 열은 화면 여백용이므로 지운다
    width = max(map(len, rows))
    rows = [row + [""] * (width - len(row)) for row in rows]
    keep = [i for i in range(width) if any(row[i] for row in rows)]
    rows = [[row[i] for i in keep] for row in rows]
    head = " ".join(c for row in rows[:3] for c in row if c)
    title = before if 0 < len(before) <= 150 else ""
    if not title and len([c for c in rows[0] if c]) == 1 and not is_number(max(rows[0], key=len)):
        title = max(rows[0], key=len)[:150]             # 첫 행이 표 제목 한 칸뿐인 경우
    return Table(title, find_unit(before, head), "\n".join("\t".join(row).rstrip("\t") for row in rows),
                 len(rows), len(keep), page)


def rows_to_text(rows):
    """글로 된 표를 문단 목록으로 바꿉니다. 한 행이 한 문단이고 칸은 ' | ' 로 잇습니다."""
    out = []
    for row in rows:
        cells = [c for c in row if c]
        # 병합된 칸은 같은 글이 반복되어 나오므로 바로 앞과 같으면 버린다
        cells = [c for i, c in enumerate(cells) if i == 0 or c != cells[i - 1]]
        if cells:
            # 글머리표 하나만 든 첫 칸("•", "(1)")은 구분선 없이 붙인다
            out.append(" ".join(cells) if len(cells[0]) <= 4 and len(cells) == 2 else " | ".join(cells))
    return out


def table_dict(table, number):
    """메타데이터(attached_tables)에 넣을 모양. table_no 는 본문의 [표 N] 표시와 짝이 됩니다."""
    return {"table_no": number, **asdict(table)}


# 표의 제목이 될 수 없는 글을 가려내는 데 쓴다
_DATE = re.compile(r"\b(?:19|20)\d\d\b|(?:19|20)\d\d(?=\s*[年년./-])|\d{1,2}\s*[月월日일]|[年년月월日일]|기준일?|현재|"
                   r"\b(?:january|february|march|april|may|june|july|august|september|october|november|december|years?|"
                   r"months?|ended|ending|as|of|at|and|the|for|continued)\b", re.I)
_FIGURE = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d+|\d{5,}")
_FOOTNOTE = re.compile(r"\s*(?:[(（\[]?\s*(?:주|註|注|Notes?)\s*\d*\s*[)）\]:：]|[※*＊†]|\(\w\)\s+(?:Includes?|Represents?|Excludes?)\b)", re.I)


def clean_title(text):
    """글이 표 제목으로 쓸 만하면 다듬어 돌려주고, 아니면 빈 문자열을 돌려줍니다.

    단위('(단위: 원)'), 날짜, 각주, 앞 표에서 넘어온 숫자 행은 제목이 아니다. 특히 숫자 행이 제목이 되면
    본문의 [표 N: 제목] 표시를 통해 숫자가 임베딩에 섞이므로 꼭 걸러야 한다.
    """
    # √适用 □不适用 : 중국 보고서의 해당/비해당 표시
    text = squash(re.sub(r"[√□☑✓]\s*(?:不?适用|是|否)", " ", _UNIT.sub(" ", text.replace("\n", " "))))
    cells = [p for p in text.split(" | ") if any(c.isalpha() for c in p)]
    if len(cells) >= 3 or len(_FIGURE.findall(text)) >= 2 and len(text) <= 150:
        return ""                                       # 칸이 여럿이면 제목이 아니라 글로 된 표의 한 행이다
    text = squash(" | ".join(cells))
    if len(text) > 150:                                 # 긴 문단이면 표를 소개하는 마지막 문장만
        text = re.split(r"(?<=[.!?])\s+|(?<=[。！？])(?=.)", text)[-1]
    figures = _FIGURE.findall(text)
    if len(text) > 150 or _FOOTNOTE.match(text) or len(figures) >= 2 or sum(map(len, figures)) > 0.3 * len(text):
        return ""
    if sum(c.isalpha() for c in _DATE.sub("", text)) < 2:
        return ""
    return text.strip(" |:：")


def best_title(blocks, i):
    """blocks[i] 표의 제목을 바로 앞 글부터 거슬러 올라가며 찾습니다. 없으면 가장 가까운 목차 제목을 씁니다."""
    for b in reversed(blocks[max(0, i - 4):i]):
        if b.kind == "table":                           # 앞 표보다 더 앞의 글은 그 표의 제목이다
            break
        if title := clean_title(b.text):
            return title
    if title := clean_title(blocks[i].table.title):     # 표의 첫 행이 제목인 경우
        return title
    return next((clean_title(b.text) for b in reversed(blocks[:i]) if b.kind == "heading"), "")


def absorb_numbers(blocks):
    """본문에 남은 숫자 줄을 모아 표로 옮깁니다. 모든 표의 제목도 여기서 확정합니다.

    숫자를 임베딩하지 않되 원문은 잃지 않기 위한 마지막 거름망입니다. 두 가지가 걸립니다.
    - 표로 인식되지 못한 숫자 줄      : '1,234 5,678 (90)'
    - 글로 된 표에 섞인 숫자 위주 행  : '합계 | 7,864 | 1,709 | 3,367'
    """
    out, run = [], []

    def figures(b):
        """숫자가 절반 이상인 줄이면 True."""
        row = " | " in b.text
        words = b.text.split(" | ") if row else b.text.split()
        numbers = [w for w in words if is_number(w) and not _YEAR.match(w)]
        return len(numbers) >= (2 if row else 1) and len(numbers) >= 0.5 * len(words)

    def close():
        if not run:
            return
        last = out[-1] if out else None
        rows = [b.text.split(" | ") for b in run]
        if last and last.kind == "table":               # 표 바로 뒤에 흩어진 숫자는 그 표에서 떨어져 나온 칸이다
            last.table.text += "\n" + "\n".join("\t".join(r) for r in rows)
            last.table.rows += len(rows)
        elif sum(len(b.text.split()) for b in run) >= 2:
            before = last.text[-150:] if last else ""
            if len(rows[0]) > 1 and last and last.text.count(" | ") >= 1:
                rows.insert(0, last.text.split(" | "))  # 바로 앞 행은 열 이름일 때가 많아 표에도 함께 적어 둔다
            out.append(Block("table", page=run[0].page, table=make_table(rows, before, run[0].page)))
        else:
            out.extend(run)                             # 숫자 하나뿐이면 그대로 둔다
        run.clear()

    for b in blocks:
        if b.kind == "text" and figures(b):
            run.append(b)
        else:
            close()
            out.append(b)
    close()
    for i, b in enumerate(out):
        if b.kind == "table":
            b.table.title = best_title(out, i)
    return out


# ── 목차별로 묶기 ─────────────────────────────────────────────


def build_sections(blocks):
    """Block 목록을 목차(HARD_LEVEL 까지의 제목)별 Section 으로 묶습니다.

    stack 에는 지금 위치의 상위 제목들이 들어 있습니다. 새 제목이 나오면 같거나 더 깊은 제목을
    걷어내고 새 제목을 올립니다. 예) [PART I, Item 1] 에서 Item 2(깊이 2) → [PART I, Item 2]
    """
    stack, sections = [], [Section([])]
    for b in blocks:
        if b.kind == "heading" and b.level <= HARD_LEVEL:
            stack = [h for h in stack if h[0] < b.level] + [(b.level, b.text)]
            sections.append(Section([t for _, t in stack]))
        else:
            sections[-1].blocks.append(b)
    return [s for s in sections if s.blocks]        # 제목만 있고 내용이 없는 항목은 버린다
