"""PDF 보고서 → Block 목록. 일본, 홍콩, 중국, 대만.

PDF 에는 '문단'이나 '표'라는 개념이 없고 글자와 좌표만 있습니다. 그래서
1. 쪽마다 줄(글자, 좌표, 글꼴 크기)을 꺼내고
2. 쪽마다 반복되는 머리글·바닥글을 지우고
3. 표를 찾아 떼어 내고 (선이 있는 표 / 선 없이 숫자만 줄 맞춘 표)
4. 제목을 찾아 깊이를 매기고
5. 남은 줄을 문단으로 이어 붙입니다.

라이브러리
- pymupdf(MuPDF) : PDF 읽기. get_text("dict") 는 글자마다 좌표·글꼴·크기를 주고,
                   find_tables() 는 선으로 그린 표를 찾아 칸별로 글자를 나눠 준다
"""
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass

import pymupdf

import embedding.tools.pdf_fonts as pdf_fonts
from structure import Block, find_unit, is_number, is_numeric_table, make_table, rows_to_text, squash

pymupdf.TOOLS.set_subset_fontnames(True)        # 글꼴 이름의 꼬리표(ABCDEF+)를 남긴다. 글꼴 조각마다 깨짐이 다를 수 있다
pymupdf.TOOLS.mupdf_display_errors(False)       # 살짝 깨진 PDF 의 경고를 화면에 찍지 않는다
if hasattr(pymupdf, "no_recommend_layout"):
    pymupdf.no_recommend_layout()               # 유료 확장 프로그램 안내 문구를 끈다
CJK = r"\u3000-\u30ff\u3400-\u9fff\uf900-\ufaff\uff00-\uffef"
_BULLET = re.compile(r"^(?:[•●■□◆◇▪‧·*※–—-]\s*|[(（]?(?:\d{1,2}|[a-zA-Z]|[ivx]{1,4}|[一二三四五六七八九十]{1,3})[)）.、．]\s*|[①-⑳]\s*)")
_END = re.compile(r"[.。!！?？:：;；」』”\"]$")


@dataclass
class Line:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    size: float
    bold: bool
    block: int          # MuPDF 가 묶은 덩어리 번호. 같은 번호면 대개 같은 문단


# ── 줄 꺼내기 ─────────────────────────────────────────────────


def read_page(page):
    """쪽의 줄을 [(줄 정보, [span, ...])] 로 꺼냅니다. span 은 글꼴·크기가 같은 글자 묶음."""
    # 그림 데이터까지 꺼내면 메모리를 크게 쓰므로 글자만 요청한다
    flags = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES
    out = []
    for n, block in enumerate(page.get_text("dict", flags=flags)["blocks"]):
        for ln in block.get("lines", ()):
            if abs(ln["dir"][1]) <= 0.5:                    # 세로로 돌려 쓴 글(쪽 옆 제목)은 버린다
                out.append(({"bbox": ln["bbox"], "block": n}, ln["spans"]))
    return out


def to_lines(raw):
    lines = []
    for info, spans in raw:
        solid = [s for s in spans if s["text"].strip()]
        if not solid:
            continue
        text = squash("".join(s["text"] for s in spans))
        # 글자 간격이 넓은 글꼴은 한자 사이에 빈칸이 끼어 나온다: 公 司 → 公司
        text = re.sub(rf"(?<=[{CJK}]) (?=[{CJK}])", "", text)
        main = max(solid, key=lambda s: len(s["text"]))
        bold = all(s["flags"] & 16 or re.search(r"bold|heavy|black|semibold", s["font"], re.I) for s in solid)
        if text:
            x0, y0, x1, y1 = info["bbox"]
            lines.append(Line(text, x0, y0, x1, y1, main["size"], bold, info["block"]))
    return lines


def drop_margins(pages, heights):
    """위아래 여백에 있으면서 여러 쪽에 반복되는 줄(머리글·바닥글)과 쪽 번호를 지웁니다."""
    key = lambda l: re.sub(r"\d+", "#", l.text)
    edge = lambda l, h: l.y1 < h * 0.1 or l.y0 > h * 0.9
    count = Counter()
    for lines, h in zip(pages, heights):
        count.update({key(l) for l in lines if edge(l, h)})
    limit = max(4, len(pages) * 0.04)
    page_no = re.compile(r"^[-–—\s]*(?:第\s*)?\d{1,3}\s*(?:[/／]\s*\d{1,3}|頁|页)?[-–—\s]*$")
    return [[l for l in lines if not (edge(l, h) and (count[key(l)] >= limit or page_no.match(l.text)))]
            for lines, h in zip(pages, heights)]


# ── 표 ────────────────────────────────────────────────────────


def split_cells(line):
    """'Revenue 1,234 2,345' 처럼 한 줄에 붙어 나온 행을 칸으로 나눕니다."""
    m = re.match(r"^(.*?)((?:\s+[(（$]?[\d,.]+[)）%]*|\s+[-–—]){2,})$", " " + line.text)
    if m and re.search(r"\d", m[2]):
        return [c for c in [m[1].strip(), *m[2].split()] if c]
    return [line.text]


def to_rows(indexed):
    """[(번호, Line)] 을 같은 높이끼리 묶어 행으로 만듭니다."""
    rows = []
    for i, l in sorted(indexed, key=lambda p: (p[1].y0 + p[1].y1) / 2):
        mid = (l.y0 + l.y1) / 2
        if rows and mid - rows[-1]["mid"] < 0.55 * (l.y1 - l.y0):
            rows[-1]["lines"].append((i, l))
        else:
            rows.append({"mid": mid, "lines": [(i, l)]})
    for r in rows:
        r["lines"].sort(key=lambda p: p[1].x0)
        r["cells"] = [c for _, l in r["lines"] for c in split_cells(l)]
        r["len"] = sum(map(len, r["cells"]))
        cells = r["cells"][1:] if len(r["cells"]) > 1 and re.fullmatch(r"[(（]?\d{1,2}[)）.、]?", r["cells"][0]) else r["cells"]
        # 맨 앞의 '1.' '(2)' 는 목록 번호이므로 숫자로 세지 않는다
        r["numbers"] = sum(is_number(c) and not re.fullmatch(r"(?:19|20)\d\d[年]?|\d{1,2}[.、)）]", c) for c in cells)
    return rows


def aligned_tables(indexed, width):
    """선 없이 숫자를 줄 맞춰 쓴 표를 찾습니다. (홍콩·영문 재무제표에 많음)

    숫자가 든 행에서 시작해, 숫자 없는 짧은 행(항목 이름)이 3줄 넘게 이어지면 표가 끝난 것으로 봅니다.
    반환: [{줄 번호 모음, 행 목록}]
    """
    rows, out, i = to_rows(indexed), [], 0
    label = lambda r: r["len"] <= 110 and not (len(r["cells"]) == 1 and r["lines"][0][1].x1 - r["lines"][0][1].x0 > 0.62 * width)
    while i < len(rows):
        if not rows[i]["numbers"]:
            i += 1
            continue
        end, gap, j, count, multi = i, 0, i, 0, 0
        while j < len(rows) and gap <= 3:
            r = rows[j]
            if r["numbers"] and label(r):
                end, gap, count, multi = j, 0, count + 1, multi + (r["numbers"] >= 2)
            elif not label(r):
                break
            else:
                gap += 1
            j += 1
        if count >= 4 and multi >= 2:
            first = i
            # 표 머리(연도, 단위, 열 이름)까지 위로 넓힌다. 줄 간격이 벌어지거나 긴 글이 나오면 멈춘다
            while first > 0 and i - first < 5 and label(rows[first - 1]) and rows[first]["mid"] - rows[first - 1]["mid"] < 32 and \
                    (len(rows[first - 1]["cells"]) >= 2 or rows[first - 1]["lines"][0][1].x0 > 0.45 * width or
                     find_unit(rows[first - 1]["cells"][0])):
                first -= 1
            part = rows[first:end + 1]
            out.append({"ids": {n for r in part for n, _ in r["lines"]}, "rows": [r["cells"] for r in part]})
            i = end + 1
        else:
            i = max(end, i) + 1
    return out


def cell_text(bbox, spans):
    """칸 안에 가운데가 들어오는 글자 묶음을 위→아래, 왼쪽→오른쪽 순서로 잇습니다."""
    if not bbox:
        return ""
    x0, y0, x1, y1 = bbox
    inside = [(round(b[1]), b[0], t) for b, t in spans if x0 <= (b[0] + b[2]) / 2 <= x1 and y0 <= (b[1] + b[3]) / 2 <= y1]
    return re.sub(rf"(?<=[{CJK}]) (?=[{CJK}])", "", squash(" ".join(t for _, _, t in sorted(inside))))


def page_tables(page, lines, fixed=None):
    """한 쪽의 표를 모두 찾아 [{ids, rows, numeric}] 로 돌려줍니다. ids 는 표에 들어간 줄 번호."""
    out, used = [], set()
    try:
        ruled = page.find_tables().tables
    except Exception:           # 그림이 복잡한 쪽에서 드물게 실패한다. 선 없는 표 찾기로 넘어간다
        ruled = []
    for t in ruled:
        x0, y0, x1, y1 = t.bbox
        ids = {i for i, l in enumerate(lines) if i not in used and x0 - 2 <= (l.x0 + l.x1) / 2 <= x1 + 2 and y0 - 2 <= (l.y0 + l.y1) / 2 <= y1 + 2}
        rows = [[cell_text(c, fixed) for c in row.cells] for row in t.rows] if fixed else \
            [[squash(c or "") for c in row] for row in t.extract()]
        cells = [c for r in rows for c in r if c]
        # 한 칸짜리 테두리나 본문 전체를 감싼 상자는 표가 아니다
        if not ids or len(cells) < 4 or t.col_count < 2 or max(map(len, cells)) > 1500:
            continue
        used |= ids
        out.append({"ids": ids, "rows": rows, "numeric": is_numeric_table(rows)})
    rest = [(i, l) for i, l in enumerate(lines) if i not in used]
    for t in aligned_tables(rest, page.rect.width):
        out.append({**t, "numeric": True})
    return out


# ── 제목 ──────────────────────────────────────────────────────

_HAN = {c: i for i, c in enumerate("零一二三四五六七八九十")} | {c: i + 1 for i, c in enumerate("壹貳參肆伍陸柒捌玖拾")} | \
    {"貮": 2, "贰": 2, "叁": 3, "叄": 3, "陆": 6}


def han_number(text):
    """十二 → 12, 二十一 → 21"""
    values = [_HAN.get(c, 0) for c in text]
    if 10 in values:
        k = values.index(10)
        return (values[k - 1] if k else 1) * 10 + (values[k + 1] if k + 1 < len(values) else 0)
    return values[0] if values else 0


class Numbered:
    """중국·대만 보고서의 법정 번호 제목(第一节 / 壹、 → 一、)을 찾습니다.

    번호가 순서대로 이어질 때만 제목으로 인정합니다. 본문에 나오는 "详见第三节" 같은 언급이나
    문장 속 목록을 제목으로 잘못 보는 일을 막기 위해서입니다.
    """
    def __init__(self, country, toc_lines=()):
        self.top = re.compile(r"^第\s*([一二三四五六七八九十]{1,3})\s*[节節章]\s*(.*)$" if country == "중국" else
                              r"^([壹貳貮贰參叁叄肆伍陸陆柒捌玖拾]{1,2})\s*[、.．:：]\s*(.*)$")
        self.sub = re.compile(r"^([一二三四五六七八九十]{1,3})\s*[、.．]\s*(.+)$")
        self.a = self.b = 0
        self.names = {}                 # 목차 쪽에서 읽은 {장 번호: 제목}. 본문에 번호만 있을 때 쓴다
        for text, following in zip(toc_lines, [*toc_lines[1:], ""]):
            m = self.top.match(text)
            if m:
                name = re.sub(r"[\s.…·‧]*\d*$", "", m[2] or following)
                self.names.setdefault(han_number(m[1]), name)

    def __call__(self, line, following):
        text = line.text
        if len(text) > 60 or re.search(r"[.…·．‧\-–—_─]{4,}|[，。；]", text):
            return None
        m = self.top.match(text)
        if m:
            n = han_number(m[1])
            if self.a < n <= self.a + 2:
                self.a, self.b = n, 0
                if not m[2]:            # 번호와 제목이 두 줄로 나뉜 경우
                    name = self.names.get(n, "")
                    if following is not None and (norm(following.text) == norm(name) or not name and len(following.text) < 40):
                        return 1, f"{text} {following.text}", 2
                    return 1, f"{text} {name}".strip(), 1
                return 1, text, 1
            return None
        m = self.sub.match(text)
        if m and self.a:
            n = han_number(m[1])
            # 1부터 다시 시작하는 경우: 감사보고서가 끝나고 재무제표 주석이 새 번호로 시작할 때
            if n == self.b + 1 or (n == self.b + 2 and self.b) or (n == 1 and self.b >= 2):
                self.b = n
                return 2, text, 1
        return None


def norm(text):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).lower())


def outline_marks(doc):
    """PDF 책갈피 → [(깊이, 제목, 쪽)]. 워드가 자동으로 만든 책갈피(OLE_LINK 등)는 버립니다."""
    marks = [(lv, squash(t), p - 1) for lv, t, p in doc.get_toc()
             if p > 0 and not re.match(r"(?i)OLE_LINK|_GoBack|_Hlk|_Toc|no\d+：|bookmark|低解", t) and len(norm(t)) >= 2]
    return marks if len(marks) >= 5 else []


def toc_page_marks(pages):
    """'목차' 쪽의 '제목 ..... 쪽번호' 줄을 읽어 본문에서 그 제목의 위치를 찾습니다.

    반환: ([(깊이, 제목, 쪽)], 목차 쪽 번호 모음)
    """
    entries, toc = [], set()
    for p, lines in enumerate(pages[:14]):
        found, carry, rows = [], "", to_rows(list(enumerate(lines)))
        for r in rows:
            text = " ".join(l.text for _, l in r["lines"])
            # 긴 제목은 두 줄로 나뉘고 쪽 번호는 둘째 줄에만 있다. 번호로 시작하는 앞줄을 기억했다가 붙인다
            starts = re.match(r"^(?i:chapter\s|section\s|part\s)|^(?:[IVX]+|\d{1,2}|[A-Z])\s*[.、):]|^第.{1,3}[节節章]|^[壹貳參肆伍陸柒捌玖拾一二三四五六七八九十]{1,3}、", text)
            if carry and not starts:
                text = f"{carry} {text}"
                starts = True
            carry = ""
            m = re.match(r"^(.{3,160}?)[\s.…·‧．_\-–—─]*[\s.…·\-—─](\d{1,3})(?:\s*[-–~]\s*\d{1,3})?$", text) or \
                re.match(r"^(?P<n>\d{1,3})(?:\s*[-–]\s*\d{1,3})?\s+(?P<t>[A-Z].{3,100})$", text)
            if m:
                title, no = (m["t"], m["n"]) if "t" in m.re.groupindex else (m[1], m[2])
                if len(norm(title)) >= 4 and not is_number(title):
                    found.append((squash(re.sub(r"[.…·‧．\-–—─_]{3,}.*$", "", title).strip(" .…·")), int(no)))
            elif starts and len(text) < 220:
                carry = text
        titled = any(re.fullmatch(r"(?i)(?:table\s+of\s+)?contents?|index|目\s*[錄录次]", l.text.strip()) for l in lines)
        numbers = [n for _, n in found]
        rising = sum(a <= b for a, b in zip(numbers, numbers[1:])) >= 0.8 * max(1, len(numbers) - 1)
        # '목차'라는 말이 없는 쪽은, 바로 앞쪽이 목차이고 줄 대부분이 '제목 … 쪽번호'일 때만 목차의 연속으로 본다
        follow = p - 1 in toc and len(found) >= 0.5 * len(rows)
        if len(found) >= (4 if titled else 6) and rising and (titled or follow):
            toc.add(p)
            entries += found
    if len(entries) < 4:
        return [], toc
    # 번호 모양의 서열: Chapter 1 > I. > 1. (문서에 나온 가장 큰 모양이 깊이 1)
    styles = [r"(?i)^(?:chapter|section|part|第)\s*", r"^[IVX]+\s*[.、:\s]", r"^\d{1,2}\s*[.、)]\s*(?!\d)|^[A-Z]\s*[.、)]", r"^\d+\.\d|^\("]
    order = [s for s in styles if any(re.match(s, t) for t, _ in entries)]
    depth = lambda title: next((k + 1 for k, s in enumerate(order) if re.match(s, title)), 1)
    # 대부분의 제목에 번호가 있으면, 번호 없는 줄은 앞 제목의 뒷부분이 잘못 떨어져 나온 것이므로 버린다
    numbered = [(t, n) for t, n in entries if any(re.match(s, t) for s in order)]
    if len(numbered) >= 0.6 * len(entries):
        entries = numbered
    marks, start, offset, hits = [], (max(toc) + 1 if toc else 0), None, 0
    for title, no in entries:
        body = norm(re.sub(r"^(?:(?i:chapter|section|part)\s*)?(?:[IVX]+|\d+(?:\.\d+)*|[A-Z])\s*[.、):]\s*", "", title))
        if len(body) < 4:
            continue
        lo = start if offset is None else max(start, no + offset - 2)
        hi = len(pages) if offset is None else min(len(pages), no + offset + 6)
        for p in range(lo, hi):
            texts = [norm(l.text) for l in pages[p]]
            pair = [a + b for a, b in zip(texts, texts[1:] + [""])]     # 제목이 두 줄로 나뉜 경우까지 비교
            if any((t.endswith(body) and len(t) <= len(body) + 12) or t2.endswith(body) and len(t2) <= len(body) + 12
                   for t, t2 in zip(texts, pair)):
                marks.append((depth(title), title, p))
                start, offset, hits = p, p - no if offset is None else offset, hits + 1
                break
        else:
            # 본문에서 글자가 맞는 제목을 못 찾으면 목차에 적힌 쪽 번호를 믿는다 (띄어쓰기·그림 제목 때문에 생김)
            if offset is not None and start <= no + offset < len(pages):
                start = no + offset
                marks.append((depth(title), title, start))
    return (marks if hits >= max(3, 0.25 * len(entries)) else []), toc


# ── 전체 ──────────────────────────────────────────────────────


def parse_pdf(path, country, lang):
    """반환: (Block 목록, 정보 dict). 정보에는 목차를 무엇으로 찾았는지와 글자를 못 읽은 쪽 수가 들어 있습니다."""
    doc = pymupdf.open(str(path))
    try:
        raw = [read_page(p) for p in doc]
        repaired, lost = pdf_fonts.repair(raw)
        pages = [to_lines(x) for x in raw]
        garbled = sum(x > 0.5 for x in lost)
        empty = sum(sum(len(l.text) for l in lines) < 20 for lines in pages) - garbled
        pages = drop_margins(pages, [p.rect.height for p in doc])

        numbered, marks, toc = None, [], set()
        if country in ("중국", "대만") and lang.startswith("zh"):
            _, toc = toc_page_marks(pages)
            numbered, source = Numbered(country, [l.text for p in sorted(toc) for l in pages[p]]), "법정 번호"
        else:
            marks, source = outline_marks(doc), "책갈피"
            page_marks, toc = toc_page_marks(pages)
            if not marks:
                marks, source = page_marks, "목차 쪽"
        # 본문 글자 크기 = 가장 많이 쓰인 크기
        sizes = Counter()
        for lines in pages:
            for l in lines:
                sizes[round(l.size * 2) / 2] += len(l.text)
        body = sizes.most_common(1)[0][0] if sizes else 10
        # 표 찾기 기능은 고치기 전의 글자를 돌려주므로, 글꼴을 고친 문서에서는 고친 글자로 칸을 다시 채운다
        tables_of = {}
        fixed = [[(s["bbox"], s["text"]) for _, spans in x for s in spans if s["text"].strip()] for x in raw] if repaired else None
        del raw
        blocks = assemble(doc, pages, toc, marks, numbered, body, None, tables_of, fixed)
        if numbered and sum(b.kind == "heading" and b.level == 1 for b in blocks) < 3:
            marks, source = toc_page_marks(pages)[0], "목차 쪽"
            blocks = assemble(doc, pages, toc, marks, None, body, None, tables_of, fixed)
        big = 1.35 * body
        if sum(b.kind == "heading" and b.level <= 3 for b in blocks) < 4:
            source = "글자 크기"
            blocks = assemble(doc, pages, toc, [], None, body, big, tables_of, fixed)
        info = {"pages": len(doc), "toc_source": source, "empty_pages": max(0, empty),
                "garbled_pages": garbled, "repaired_fonts": repaired}
        return blocks, info
    finally:
        doc.close()


def assemble(doc, pages, toc, marks, numbered, body, big, tables_of, fixed):
    """쪽을 차례로 훑어 제목·표·소제목·본문을 가려 Block 목록을 만듭니다.

    big       : 이 크기 이상의 글자를 제목으로 본다 (다른 방법으로 목차를 못 찾았을 때만 값이 있음)
    tables_of : {쪽: 표 목록}. 같은 문서를 다시 조립할 때 오래 걸리는 표 찾기를 반복하지 않기 위한 저장소
    """
    by_page = {}
    for level, title, p in marks:
        by_page.setdefault(p, []).append((level, title))
    blocks, open_text = [], None        # open_text: 아직 문장이 끝나지 않은 문단의 마지막 줄
    for p, lines in enumerate(pages):
        if p in toc:
            continue
        if p not in tables_of:
            tables_of[p] = page_tables(doc[p], lines, fixed and fixed[p]) if lines else []
        tables = tables_of[p]
        owner = {i: t for t in tables for i in t["ids"]}
        places = locate(by_page.get(p, []), lines)
        done, i = set(), 0
        while i < len(lines):
            l = lines[i]
            # (1) 제목: 책갈피·목차 쪽에서 얻은 제목이 놓일 줄
            hit, *extra = None, *places.get(i, [])
            for level, title, used in extra:
                if hit or not used:
                    blocks.append(Block("heading", title, level, p + 1))
                    open_text = None
                else:
                    hit = (level, title, used)
            if not hit and numbered and i not in owner:
                hit = numbered(l, lines[i + 1] if i + 1 < len(lines) else None)
            if not hit and big and i not in owner and l.size >= big and 3 < len(l.text) < 100 and not is_number(l.text) and \
                    re.search(rf"[A-Za-z]{{3}}|[{CJK}]{{2}}", l.text):
                hit = (1, l.text, 1)
            if hit:
                blocks.append(Block("heading", hit[1], hit[0], p + 1))
                open_text = None
                i += hit[2]
                continue
            # (2) 표: 표에 속한 첫 줄을 만난 자리에 표를 넣는다
            if i in owner:
                t = owner[i]
                if id(t) not in done:
                    done.add(id(t))
                    before = next((b.text for b in reversed(blocks[-2:]) if b.kind in ("text", "heading")), "")
                    if t["numeric"]:
                        blocks.append(Block("table", page=p + 1, table=make_table(t["rows"], before[-150:], p + 1)))
                    else:
                        blocks += [Block("text", x, page=p + 1) for x in rows_to_text(t["rows"])]
                    open_text = None
                i += 1
                continue
            # (3) 소제목: 짧고 굵은 줄, 또는 (一) 1、 【 】 같은 번호가 붙은 짧은 줄
            short = len(l.text) < 90 and not _END.search(l.text)
            if short and ((l.bold and l.size >= body - 0.5 and (open_text is None or l.block != open_text.block)) or
                          (len(l.text) < 40 and re.match(r"^(?:[（(][一二三四五六七八九十]{1,3}[)）]|\d{1,2}、|【.+】$)", l.text))) and \
                    re.search(rf"[A-Za-z]{{3}}|[{CJK}]{{2}}", l.text):
                blocks.append(Block("heading", l.text, 5, p + 1))
                open_text = None
                i += 1
                continue
            # (4) 본문: 앞줄과 이어지는지 보고 문단으로 합친다
            prev = blocks[-1] if blocks and blocks[-1].kind == "text" else None
            if prev and open_text and continues(open_text, l):
                prev.text = glue(prev.text, l.text)
            else:
                blocks.append(Block("text", l.text, page=p + 1))
            open_text = l
            i += 1
        if not lines:
            blocks += [Block("heading", title, level, p + 1) for level, title in by_page.get(p, [])]
    return blocks


def locate(marks, lines):
    """한 쪽에 놓일 제목들의 줄 위치를 정합니다. {줄 번호: [(깊이, 제목, 제목이 차지하는 줄 수)]}

    글자가 맞는 줄이 없으면(그림으로 된 제목 등) 바로 앞 제목 자리나 쪽 맨 위에 넣고 줄 수를 0 으로 둡니다.
    """
    out, at = {}, 0
    texts = [norm(l.text) for l in lines]
    for level, title in marks:
        want, spot, used = norm(title), at, 0
        for i in range(at, len(lines)):
            t, two = texts[i], texts[i] + (texts[i + 1] if i + 1 < len(texts) else "")
            if len(t) >= 2 and (t == want or (want.endswith(t) and len(t) > 0.6 * len(want)) or
                                (t.endswith(want) and len(t) <= len(want) + 8)):
                spot, used = i, 1
                break
            if len(two) <= len(want) + 6 and two.endswith(want) and len(want) > len(t) >= 1:
                spot, used = i, 2
                break
        out.setdefault(spot, []).append((level, title, used))
        at = min(spot + used, max(0, len(lines) - 1))
    return out


def continues(prev, line):
    """line 이 prev 와 같은 문단인지 판단합니다."""
    if abs(prev.size - line.size) > 1 or _BULLET.match(line.text):
        return False
    if prev.block == line.block:
        # 같은 덩어리 안에서도 앞줄이 짧게 끝나고 문장이 끝났으면 새 문단
        return not (_END.search(prev.text) and line.x0 > prev.x0 + 1.2 * line.size)
    # 덩어리가 달라도 앞줄이 길고 문장이 끝나지 않았으면 이어진 글이다. 한자는 한 글자가 뜻을 더 많이 담아 짧게 잡는다
    return not _END.search(prev.text) and len(prev.text) > (15 if re.search(rf"[{CJK}]", prev.text) else 25)


def glue(a, b):
    """줄을 잇습니다. 한자·가나는 띄어쓰기 없이, 영어는 공백으로, 줄 끝 하이픈은 없애고 잇습니다."""
    if re.search(r"[a-z]-$", a) and b[:1].islower():
        return a[:-1] + b
    if re.search(rf"[{CJK}]$", a) or re.match(rf"[{CJK}]", b):
        return a + b
    return f"{a} {b}"
