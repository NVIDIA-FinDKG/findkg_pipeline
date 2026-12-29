"""HTML 보고서 → Block 목록. SEC(10-K, 20-F, 40-F, S-1, F-1, 첨부), 한국 DART, 독일 ESEF.

읽는 순서
1. linearize  : HTML 트리를 위에서 아래로 훑어 '문단'과 '표'가 번갈아 나오는 목록으로 편다
2. 양식별 함수 : 그 목록에서 제목을 찾아 깊이(level)를 매긴다

라이브러리
- lxml.html : 깨진 HTML 도 읽어 내는 빠른 파서. xpath() 로 조건에 맞는 태그를 찾는다
"""
import re
import sys
from collections import Counter
from dataclasses import dataclass, field

from lxml import html

from structure import Block, is_number, is_numeric_table, make_table, rows_to_text, squash

# SEC 문서는 <font> 가 닫히지 않은 채 수천 겹 쌓이기도 한다. 파이썬 기본 재귀 한도(1000)로는 부족하다
sys.setrecursionlimit(20000)

BLOCK_TAGS = {"p", "div", "li", "ul", "ol", "dl", "dt", "dd", "h1", "h2", "h3", "h4", "h5", "h6", "table", "tr", "td",
              "th", "tbody", "thead", "tfoot", "section", "article", "header", "footer", "blockquote", "center", "hr",
              "pre", "body", "main", "address", "form", "title"}
SKIP_TAGS = {"script", "style", "head", "title", "header"}
_BOLD_ON = re.compile(r"font-weight\s*:\s*(?:bold|[6-9]00)", re.I)
_BOLD_OFF = re.compile(r"font-weight\s*:\s*(?:normal|[1-5]00)", re.I)


@dataclass
class Item:
    """linearize 결과 한 줄. rows 가 있으면 표, 없으면 문단."""
    text: str = ""
    bold: bool = False                  # 글자 전체가 굵은가 (소제목 판별용)
    tag: str = ""                       # 문단을 감싼 태그 (h2 등)
    rows: list | None = None
    anchors: list = field(default_factory=list)     # 이 위치를 가리키는 목차 링크의 id


def load(path):
    """파일을 읽어 HTML 트리로 만들고, 화면에 보이지 않는 부분을 지웁니다."""
    # huge_tree=True: 수십 MB 문서의 크기 제한 해제. encoding 을 주지 않으면 한글·독일어가 깨질 수 있다
    parser = html.HTMLParser(encoding="utf-8", huge_tree=True, remove_comments=True, remove_pis=True)
    root = html.parse(str(path), parser).getroot()
    if root is None:
        return None
    for el in list(root.iter()):
        if not isinstance(el.tag, str):
            continue
        # ix:header 는 화면에 안 보이는 XBRL 숫자 모음, display:none 은 숨긴 글
        hidden = el.tag.endswith(":header") or re.search(r"display\s*:\s*none", el.get("style") or "", re.I)
        if hidden and el.getparent() is not None:
            el.drop_tree()              # 태그와 내용을 함께 삭제 (뒤에 오는 글은 남김)
    return root


# ── 1. 펼치기 ─────────────────────────────────────────────────


def linearize(root, targets=(), toc=()):
    """HTML 트리를 Item 목록으로 폅니다.

    targets : 목차 링크가 가리키는 id 모음. 그 위치에 있는 Item.anchors 에 기록한다
    toc     : 목차 자체인 태그 모음. 본문이 아니므로 건너뛴다
    """
    # '안쪽에 블록 태그가 있는 태그'를 미리 표시한다. 매번 자손을 뒤지면 큰 문서에서 매우 느려진다
    has_block = set()
    for el in root.iter(*BLOCK_TAGS):
        up = el.getparent()
        while up is not None and up not in has_block:
            has_block.add(up)
            up = up.getparent()

    items, pending = [], []

    def note(el):
        for key in (el.get("id"), el.get("name")):
            if key in targets:
                pending.append(key)

    def is_bold(el, inherited):
        style = el.get("style") or ""
        if _BOLD_ON.search(style) or el.tag in ("b", "strong", "h1", "h2", "h3", "h4", "h5", "h6"):
            return True
        return False if _BOLD_OFF.search(style) else inherited

    def inline(el, bold, out):
        """문단 안쪽 글자를 (글자, 굵은지) 조각으로 모읍니다. <br> 은 줄바꿈으로 바꿉니다."""
        note(el)
        if el.tag == "br":
            out.append(("\n", bold))
        elif el.tag not in SKIP_TAGS:
            inner = is_bold(el, bold)
            if el.text:
                out.append((el.text, inner))
            for child in el:
                inline(child, inner, out)
                if child.tail:
                    out.append((child.tail, inner))

    def flush(buf, tag):
        """모은 조각을 문단으로 내보냅니다. 빈 줄(<br><br>)에서는 문단을 나눕니다."""
        if not buf:
            return
        parts, current = [], []
        for text, bold in buf:
            pieces = re.split(r"\n\s*\n", text.replace("\xa0", " ")) if text.strip() or "\n" not in text else [text]
            for i, piece in enumerate(pieces):
                if i:
                    parts.append(current)
                    current = []
                # 연속된 <br> 두 개는 "\n" 조각이 두 번 이어진 모양으로 들어온다
                if piece == "\n" and current and current[-1][0] == "\n":
                    parts.append(current)
                    current = []
                else:
                    current.append((piece, bold))
        parts.append(current)
        for part in parts:
            text = squash("".join(t for t, _ in part))
            if text:
                bold = all(b for t, b in part if t.strip())
                items.append(Item(text, bold, tag, None, pending[:]))
                pending.clear()
        buf.clear()

    def table_rows(table):
        rows = []
        for tr in table.xpath("./tr|./thead/tr|./tbody/tr|./tfoot/tr"):
            note(tr)
            row = []
            for cell in tr.xpath("./td|./th"):
                for el in cell.iter():
                    note(el)
                note(cell)
                out = []
                for t in cell.itertext():
                    out.append(t)
                row.append(squash(" ".join(out) if len(cell) > 1 else "".join(out)))
            rows.append(merge_symbols(row))
        return rows

    def walk(el, bold):
        note(el)
        if el in toc or el.tag in SKIP_TAGS:
            return
        if el.tag == "table":
            cells = el.xpath("./tr/*|./*/tr/*")
            # 화면 배치용 표(안에 표가 또 있거나 칸 하나에 긴 글이 통째로 든 표)는 칸을 차례로 본문처럼 읽는다
            if el.xpath("boolean(.//table)") or any(len(c.text_content()) > 3000 for c in cells):
                for c in cells:
                    walk(c, bold)
                return
            rows = table_rows(el)
            if any(any(r) for r in rows):
                items.append(Item(rows=rows, anchors=pending[:], bold=bool(el.xpath("boolean(.//b|.//strong)"))
                                  or bool(_BOLD_ON.search(str(html.tostring(el, encoding="unicode"))[:4000]))))
                pending.clear()
            return
        bold = is_bold(el, bold)
        buf = []
        if el.text:
            buf.append((el.text, bold))
        for child in el:
            if child.tag in BLOCK_TAGS or child in has_block:
                flush(buf, el.tag)
                walk(child, bold)
            else:
                inline(child, bold, buf)
            if child.tail:
                buf.append((child.tail, bold))
        flush(buf, el.tag)

    body = root.find("body")
    walk(body if body is not None else root, False)
    return items


def merge_symbols(row):
    """SEC 표는 '$', '1,234', ')' 를 서로 다른 칸에 넣습니다. 숫자 한 칸으로 합칩니다."""
    out = []
    for cell in row:
        if out and re.fullmatch(r"[)%]+|\)\s*%", cell):
            out[-1] += cell                             # 닫는 괄호와 % 는 앞 칸에 붙인다
        elif out and re.fullmatch(r"\(?[$€£¥]\s*\(?|(?:US|HK|C|A)\$|RMB|\(", out[-1]) and cell:
            out[-1] += cell                             # 앞 칸이 통화 기호뿐이면 이번 숫자를 붙인다
        else:
            out.append(cell)
    return out


def drop_running_heads(items):
    """쪽마다 반복되는 머리글·바닥글('Table of Contents', 회사명, 쪽 번호)을 지웁니다."""
    key = lambda t: re.sub(r"\d+", "#", t.lower())
    count = Counter(key(i.text) for i in items if i.rows is None and len(i.text) < 100)
    out = []
    for i in items:
        if i.rows is None and len(i.text) < 100 and not i.anchors:
            if count[key(i.text)] >= 12 or re.fullmatch(r"[-–—\s]*(?:F-|S-|II-|A-)?\d{1,3}[-–—\s]*|table of contents", i.text, re.I):
                continue
        out.append(i)
    return out


def to_blocks(items, heading):
    """Item 목록 → Block 목록. heading(items, i) 가 (깊이, 제목, 소비한 Item 수)를 주면 제목으로 바꿉니다."""
    blocks, before, i = [], "", 0
    while i < len(items):
        item = items[i]
        found = heading(items, i)
        if found:
            level, title, used = found
            blocks.append(Block("heading", title, level))
            before = title
            i += used
            if used:
                continue
            item = items[i]
        if item.rows is None:
            blocks.append(Block("text", item.text))
            before = item.text
        elif is_numeric_table(item.rows):
            blocks.append(Block("table", table=make_table(item.rows, before)))
            before = ""
        else:
            for line in rows_to_text(item.rows):
                blocks.append(Block("text", line))
                before = line
        i += 1
    return blocks


# ── 2-1. SEC ──────────────────────────────────────────────────

# 'Item 1A.', 'Item 1.A.', 'ITEM 1 (A)', 'Part II, Item 7' 를 모두 받는다. m[1]=번호, m[2]=알파벳
_ITEM = re.compile(r"^(?:part\s+[iv]+\s*[,.\-–—:|]?\s*)?items?\s*(\d{1,2})(?:[.\s]?\s?\(?([a-k])\)?(?=\s*[.:\-–—|)]|\s|$))?(?=[.:\-–—|\s(]|$)", re.I)
_PART = re.compile(r"^part\s+([iv]+)\b\s*[.:\-–—|]?\s*(.{0,60})$", re.I)
# "Item 1A of this report" 처럼 본문에서 다른 항목을 가리키는 문장은 제목이 아니다
_REFERENCE = re.compile(r"\b(?:of (?:this|our|the)|in (?:this|our|part)|see|refer|above|below|herein|incorporated)\b", re.I)
_PAGE_NO = re.compile(r"^(?:[A-Z]{1,3}-)?\d{1,3}$|^[ivxl]+$|^n/?a$", re.I)


def _norm(text):
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def find_toc(root):
    """목차를 찾아 ({링크 id: 제목}, 목차 태그 모음) 을 돌려줍니다.

    SEC 전자문서의 목차는 본문 위치로 가는 내부 링크(<a href="#...">)로 되어 있어, 링크를 따라가면
    제목의 모양이 회사마다 달라도 구간이 시작되는 정확한 위치를 알 수 있습니다.
    """
    titles, tags = {}, set()
    for table in root.xpath("//table[not(.//table)]"):
        links = [a for a in table.xpath(".//a[starts-with(@href,'#')]") if len(a.get("href")) > 1]
        if len({a.get("href") for a in links}) < 5:
            continue
        tags.add(table)
        for tr in table.iter("tr"):
            cells = [squash(" ".join(c.itertext())) for c in tr.xpath("./td|./th")]
            row_title = " ".join(c for c in cells if c and not _PAGE_NO.match(c))
            hrefs = list(dict.fromkeys(a.get("href")[1:] for a in tr.xpath(".//a[starts-with(@href,'#')]")))
            for href in hrefs:
                own = " ".join(dict.fromkeys(squash(a.text_content()) for a in tr.xpath(".//a") if a.get("href") == "#" + href
                                             and not _PAGE_NO.match(squash(a.text_content()))))
                title = row_title if len(hrefs) == 1 else own
                if 2 < len(title) < 250:
                    titles.setdefault(href, title)
    if not titles:
        # 표가 아니라 문단으로 된 목차: 문서 앞부분에 모여 있는 내부 링크를 쓴다
        everything = {el: n for n, el in enumerate(root.iter())}
        links = [a for a in root.xpath("//a[starts-with(@href,'#')]") if everything[a] < len(everything) * 0.2]
        good = [(a, squash(a.text_content())) for a in links]
        good = [(a, t) for a, t in good if 3 < len(t) < 200 and not re.search(r"(?i)table of contents|back to|^note", t)]
        if len({a.get("href") for a, _ in good}) >= 8:
            for a, t in good:
                titles.setdefault(a.get("href")[1:], t)
                parent = a.getparent()
                if parent is not None and len(parent.text_content()) < 250:
                    tags.add(parent)
    return titles, tags


def parse_sec(path, form):
    """10-K·20-F 는 PART > Item, S-1·F-1 과 첨부는 목차 제목별로 나눕니다."""
    root = load(path)
    if root is None:
        return []
    titles, toc = find_toc(root)
    items = drop_running_heads(linearize(root, titles, toc))
    by_item = form.startswith(("10-K", "20-F", "40-F"))
    max_item = 19 if form == "20-F" else 16
    state = {"item": None, "part": None}

    def classify(title):
        """제목의 (깊이, 고유 이름). Item 이 아닌 제목의 깊이는 양식에 따라 다르다."""
        m = _PART.match(title)
        if m and not _ITEM.match(title):
            return 1, "part" + m[1].lower()
        m = _ITEM.match(title)
        if m and int(m[1]) <= (max_item if by_item else 17):
            return 2, "item" + m[1] + (m[2] or "").lower()
        return (4 if by_item and state["item"] else 1), None

    def accept(level, key, title, used):
        if key and key.startswith("part"):
            if state["part"] == key:
                return None                 # 쪽마다 반복되는 PART 머리글
            state.update(part=key, item=None)
        elif key:
            if state["item"] == key:
                return None                 # "Item 7. (continued)"
            state["item"] = key
        return level, title, used

    def heading(items, i):
        item = items[i]
        text = item.text if item.rows is None else ""
        if item.rows is not None and len(item.rows) <= 2:
            text = " ".join(c for r in item.rows for c in r if c)       # 'Item 1.' | 'Business' 두 칸짜리 표
        # (1) 목차 링크가 가리키는 위치
        for anchor in item.anchors:
            title = titles[anchor]
            level, key = classify(title)
            used = 0
            want = _norm(title)
            have = _norm(text)
            if have and len(text) < 250 and (have in want or want in have or want[:18] == have[:18]):
                used = 1
                # 제목이 'Item 1.' 과 'Business' 두 문단으로 나뉘어 있으면 둘 다 제목으로 쓴다
                if len(have) < 9 and i + 1 < len(items) and items[i + 1].rows is None and _norm(items[i + 1].text) in want:
                    used = 2
            found = accept(level, key, title, used)
            if found:
                return found
        if not text or len(text) > 200:
            return None
        # (2) 링크가 없는 문서: 'Item 1A. Risk Factors' 모양의 짧은 제목
        level, key = classify(text)
        if key and not _REFERENCE.search(text) and not text.rstrip().endswith((",", ";")):
            strong = item.bold or text.isupper() or item.tag.startswith("h")
            if not (strong or len(text) < 80):
                return None
            used = 1
            if len(_norm(text)) < 9 and i + 1 < len(items) and items[i + 1].rows is None and \
                    len(items[i + 1].text) < 150 and not _ITEM.match(items[i + 1].text):
                text, used = f"{text} {items[i + 1].text}", 2
            found = accept(level, key, text, used)
            return found if found else None
        # (3) 목차도 Item 도 없는 첨부 문서: 굵은 대문자 제목을 큰 제목으로 쓴다
        if not titles and not state["item"] and item.rows is None and text.isupper() and 4 < len(text) < 100 and \
                (item.bold or item.tag.startswith("h")) and re.search(r"[A-Z]{4}", text):
            return 1, text, 1
        # (4) 굵은 짧은 문단은 소제목 (청크를 나누기 좋은 자리로만 쓴다)
        if item.rows is None and (item.bold or item.tag.startswith("h")) and 3 < len(text) and re.search(r"[A-Za-z]{3}", text):
            return 5, text, 1
        return None

    return to_blocks(items, heading)


# ── 2-2. 한국 DART ────────────────────────────────────────────


def parse_dart(path):
    """dart_html.py 가 만든 HTML. 원문의 목차 태그가 h2(장), h3(절), h4 이하로 들어 있습니다."""
    root = load(path)
    if root is None:
        return []
    items = drop_running_heads(linearize(root))
    skip = {"on": False}
    kept = []
    for it in items:
        if it.tag == "h2":
            skip["on"] = re.sub(r"\s", "", it.text) == "목차"        # 목차 쪽은 본문이 아니다
        if not skip["on"]:
            kept.append(it)

    def heading(items, i):
        it = items[i]
        if it.rows is None and re.fullmatch(r"h[2-6]", it.tag):
            return {"h2": 1, "h3": 2, "h4": 3}.get(it.tag, 4), it.text, 1
        # "가. 업계의 현황", "(1) 산업의 특성" 처럼 번호가 붙은 짧은 줄은 소제목
        if it.rows is None and len(it.text) < 60 and re.match(r"(?:[가-하]\.|\(\d{1,2}\)|\d{1,2}\)|[①-⑮]|[■□▶●○◆])\s*\S", it.text) \
                and not re.search(r"(?:다|음|임|함)\.?$", it.text):
            return 5, it.text, 1
        return None

    return to_blocks(kept, heading)


# ── 2-3. 독일 ESEF ────────────────────────────────────────────

_GERMAN = re.compile(
    r"^(?:[A-Z\d]{1,3}[.)]?\s+)*(?:zusammengefasster\s+)?(?:(?:konzern)?lagebericht|(?:konzern-?)?(?:bilanz|anhang|"
    r"gewinn-?\s*und\s*verlustrechnung|gesamtergebnisrechnung|kapitalflussrechnung|eigenkapitalveränderungsrechnung)|"
    r"wirtschaftsbericht|prognosebericht|risiko-?\s*(?:und\s*chancen)?bericht|chancen-?\s*und\s*risikobericht|"
    r"prognose-?,\s*(?:chancen|risiko)[\w\s,-]*bericht|vergütungsbericht|grundlagen\s+des\s+konzerns|nachtragsbericht|"
    r"bericht\s+des\s+aufsichtsrats?|erklärung\s+zur\s+unternehmensführung|versicherung\s+der\s+gesetzlichen\s+vertreter|"
    r"bestätigungsvermerk[\w\s]*|combined management report|consolidated financial statements|notes to the[\w\s]*)\b[^„“\",;]{0,40}$", re.I)


_POSITION = re.compile(r"left:\s*(-?[\d.]+)em;\s*top:\s*(-?[\d.]+)em")
_SPACING = re.compile(r"word-spacing:\s*([\d.]+)em")


def column_lines(root):
    """좌표(left, top)가 적힌 줄을 단(column) 순서대로 다시 늘어놓습니다. 해당 형식이 아니면 None.

    이 형식은 2단·4단 편집에서 옆 단의 글을 같은 줄에 붙여 놓고, 그 사이를 폭이 넓은 빈칸으로만 구분합니다.
    그대로 읽으면 왼쪽 단과 오른쪽 단의 문장이 한 줄씩 번갈아 섞이므로, 넓은 빈칸에서 잘라 단별로 모읍니다.
    """
    pages = {}
    for div in root.iter("div"):
        m = _POSITION.search(div.get("style") or "")
        if not m:
            continue
        pieces = [""]
        for part in div.iter():                         # div.iter(): 안쪽 태그를 글 순서대로 모두 방문
            text = part.text or ""
            space = _SPACING.search(part.get("style") or "")
            if part is not div and not squash(text) and space and float(space[1]) >= 0.8:
                pieces.append("")                       # 넓은 빈칸 = 단 또는 칸의 경계
            else:
                pieces[-1] += text
            if part is not div:
                pieces[-1] += part.tail or ""
        pieces = [x for x in map(squash, pieces) if x]
        if pieces:
            pages.setdefault(div.getparent(), []).append((float(m[1]), float(m[2]), pieces))
    if sum(map(len, pages.values())) < 100:
        return None
    out = []
    for lines in pages.values():
        # 단의 시작 위치 = 여러 줄이 똑같이 시작하는 x 좌표. 8em 안쪽은 들여쓰기로 본다
        count = Counter(round(x, 1) for x, _, _ in lines)
        starts = []
        for x in sorted(count):
            if count[x] >= 4 and (not starts or x - starts[-1] >= 8):
                starts.append(x)
        starts = starts or [0]
        columns = [[] for _ in range(len(starts) + 8)]
        for x, y, pieces in lines:
            at = max((i for i, s in enumerate(starts) if s <= x + 0.6), default=0)
            if len(pieces) > 1 and sum(is_number(p) for p in pieces[1:]) >= 0.5 * (len(pieces) - 1):
                columns[at].append((y, "\t".join(pieces)))              # 숫자 칸이 이어지면 표의 한 행
            else:
                for k, piece in enumerate(pieces):
                    columns[min(at + k, len(columns) - 1)].append((y, piece))
        for column in columns:
            out += [text for _, text in sorted(column, key=lambda c: c[0])]
    return out


def parse_esef(path):
    """PDF 를 그대로 옮긴 HTML 이라 표·문단 태그가 없고 화면의 한 줄이 태그 하나입니다.

    그래서 '숫자가 대부분인 줄'이 이어지면 표로 묶고, 나머지 줄은 문장 끝이 나올 때까지 이어 붙입니다.
    제목은 독일 상법(HGB)이 정한 보고서 이름(Lagebericht, Anhang 등)으로 찾습니다.
    """
    root = load(path)
    if root is None:
        return []
    lines = column_lines(root)
    if lines is None:
        lines = []
        for it in drop_running_heads(linearize(root)):
            lines += [it.text] if it.rows is None else ["\t".join(r) for r in it.rows]
    else:       # 쪽마다 되풀이되는 머리글: 숫자를 가리고 똑같은 짧은 줄이 10번 넘게 나오면 버린다. 제목 후보는 남긴다
        key = lambda x: re.sub(r"\d+", "#", x)
        seen = Counter(key(x) for x in lines if len(x) < 90)
        lines = [x for x in lines if seen[key(x)] <= 10 or _GERMAN.match(x) or is_number(x) or "\t" in x]
    return lines_to_blocks(lines, _GERMAN)


def lines_to_blocks(lines, heading_re):
    """위치 정보 없이 줄만 있는 문서용. PDF 는 parse_pdf.py 가 좌표로 더 정확히 처리합니다."""

    def numeric(line):
        words = line.split("\t") if "\t" in line else line.split()
        return len(words) > 0 and sum(is_number(w) for w in words) >= max(1, 0.5 * len(words))

    blocks, i, last = [], 0, None
    while i < len(lines):
        line = lines[i]
        # 쪽 머리글은 'Zusammengefasster Konzernlagebericht Wirtschaftsbericht' 처럼 상위 제목이 함께 붙는다
        title = re.sub(r"(?i)^zusammengefasster\s+(?:konzern)?lagebericht\s+(?=\w)", "", line)
        sentence = re.match(r"(?:In|Im|Die|Der|Das|Den|Dem|Zur|Zum|Auf|Für)\s", line) or re.search(r"(?<!\d)[.,;]$", line)
        if heading_re.match(line) and line[:1].isupper() and len(line.split()) <= 8 and not numeric(line) and not sentence:
            key = re.sub(r"\W+", "", title.lower())[:14]
            if key != last and heading_re.match(title):
                blocks.append(Block("heading", title, 1))
                last = key
            i += 1
            continue
        # 숫자 줄에서 시작해, 숫자가 아닌 짧은 줄(항목 이름)이 4줄 넘게 이어지기 전까지를 표로 본다
        if numeric(line):
            end, gap, j, count = i, 0, i, 0
            while j < len(lines) and gap <= 4 and not heading_re.match(lines[j]):
                if numeric(lines[j]):
                    end, gap, count = j, 0, count + 1
                elif len(lines[j]) > 90:
                    break
                else:
                    gap += 1
                j += 1
            if count >= 3:
                before = blocks[-1].text if blocks and blocks[-1].kind != "table" else ""
                blocks.append(Block("table", table=make_table([x.split("\t") for x in lines[i:end + 1]], before[-150:])))
                i = end + 1
                continue
        prev = blocks[-1] if blocks and blocks[-1].kind == "text" else None
        if prev and not re.search(r"[.!?:]$", prev.text):
            prev.text = prev.text[:-1] + line if prev.text.endswith("-") and line[:1].islower() else f"{prev.text} {line}"
        else:
            blocks.append(Block("text", line))
        i += 1
    return blocks
