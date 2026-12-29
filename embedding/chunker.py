"""
목차별 구간(Section)을 토큰 수에 맞춰 청크로 나눕니다.

원칙
- 청크는 목차 경계를 넘지 않는다.
- 문단 단위로 채우고, 문단이 너무 길면 문장, 문장도 길면 토큰 위치로 자른다.
- 숫자 표는 본문에서 빼고 [표 N: 제목] 표시만 남긴다. 원문은 그 표시가 든 청크의 attached_tables 에 붙인다.
"""
import re
import uuid
from collections import deque
from dataclasses import dataclass, field

import settings
from documents import NAMESPACE
from structure import absorb_numbers, build_sections, table_dict

# 문장 끝: 영어 등은 '마침표+공백', 한자·가나는 '。' 바로 뒤.  (?<=...) 는 '앞에 이것이 있는 자리'라는 뜻
_SENTENCE = re.compile(r"(?<=[.!?;])\s+(?=[\"'“(A-Z가-힣0-9ÄÖÜ])|(?<=[。！？；])")


@dataclass
class Unit: # Block => Unit => Chunk
    """청크에 넣는 가장 작은 단위 (문단, 문장 묶음, 소제목, 표 표시)."""
    text: str
    tokens: int
    heading: bool = False
    table: dict | None = None
    page: int | None = None     # PDF 쪽 번호 (HTML 은 없음)


@dataclass
class Draft:
    """만들고 있는 청크."""
    units: list = field(default_factory=list)
    tokens: int = 0
    overlap: str = ""           # 앞 청크와 겹치는 글

    def add(self, unit):
        self.units.append(unit)
        self.tokens += unit.tokens


class Chunker:
    # settings.py 설정 값
    def __init__(self, tokenizer, max_tokens=settings.CHUNK_TOKENS, overlap_ratio=settings.OVERLAP_RATIO):
        self.tk, self.max, self.overlap = tokenizer, max_tokens, int(max_tokens * overlap_ratio)

    # 토큰 수
    def count(self, texts):
        return [len(e.ids) for e in self.tk.encode_batch(texts, add_special_tokens=False)] if texts else []

    # ── 단위 만들기 (512 사이즈 보존, 주제 혼합 금지, 문맥 보존) ── 
    def split_long(self, text, limit):
        """limit 토큰을 넘는 문단을 문장 단위로 묶어 나눕니다."""
        pieces, current, used = [], "", 0
        sentences = [s for s in _SENTENCE.split(text) if s and s.strip()]
        for s, n in zip(sentences, self.count(sentences)):
            if n > limit:                       # 마침표 없는 아주 긴 나열: 토큰 위치에서 자른다
                if current:
                    pieces.append((current, used))
                offsets, i = self.tk.encode(s, add_special_tokens=False).offsets, 0
                while i < len(offsets):
                    end = min(i + limit, len(offsets))
                    # ㈜ 처럼 한 글자가 토큰 여러 개가 되기도 한다. 그 가운데를 자르면 글자가 양쪽에 겹치므로 앞으로 당긴다
                    while end < len(offsets) and end > i + 1 and offsets[end][0] < offsets[end - 1][1]:
                        end -= 1
                    pieces.append((s[offsets[i][0]:offsets[end - 1][1]].strip(), end - i))
                    i = end
                current, used = "", 0
            elif used + n > limit:
                pieces.append((current, used))
                current, used = s, n
            else:
                space = "" if not current or re.search(r"[。！？；]$", current) else " "
                current, used = current + space + s, used + n
        if current:
            pieces.append((current, used))
        return pieces

    def units(self, section, limit, tables):
        """구간의 Block 을 Unit 목록으로 바꿉니다. tables 는 문서 전체의 표 번호를 이어 세기 위한 목록."""
        texts, meta = [], []
        for b in section.blocks:
            if b.kind == "table":
                tables.append(b.table)
                n, title = len(tables), b.table.title
                # 표 제목이 바로 앞 글에 이미 있으면 표시에 되풀이하지 않는다
                before = " ".join(" ".join(texts[-4:] or section.path).split())
                texts.append(f"[표 {n}]" if not title or title in before else f"[표 {n}: {title}]")
                meta.append((False, table_dict(b.table, n), b.page))
            else:
                texts.append(b.text)
                meta.append((b.kind == "heading", None, b.page))
        out = []
        for text, n, (heading, table, page) in zip(texts, self.count(texts), meta):
            if n <= limit:
                out.append(Unit(text, n, heading, table, page))
            else:
                out += [Unit(t, k, page=page) for t, k in self.split_long(text, limit)]
        return out

    def tail(self, draft):
        """다음 청크 앞에 겹쳐 넣을 끝부분 문장을 고릅니다."""
        last = next((u for u in reversed(draft.units) if not u.table and not u.heading), None)
        if not last or not self.overlap:
            return "", 0
        sentences = [s for s in _SENTENCE.split(last.text) if s and s.strip()]
        picked, used = [], 0
        for s, n in reversed(list(zip(sentences, self.count(sentences)))):
            if used + n > self.overlap:
                break
            picked.insert(0, s)
            used += n
        return ("" if re.search(r"[。！？]$", picked[0]) else " ").join(picked) if picked else "", used


    def pack(self, units, limit):
        """Unit 을 차례로 담아 Draft 목록을 만듭니다."""
        drafts, now = [], Draft()

        def close(full):
            nonlocal now
            # 소제목이 청크 맨 끝에 홀로 남지 않도록 다음 청크로 넘긴다
            carry = []
            while len(now.units) > 1 and now.units[-1].heading:
                carry.insert(0, now.units.pop())
                now.tokens -= carry[0].tokens
            drafts.append(now)
            text, n = self.tail(now) if full and not carry else ("", 0)
            now = Draft(overlap=text, tokens=n)
            for u in carry:
                now.add(u)

        waiting = deque(units)                          # deque: 앞에서 꺼내고 앞에 다시 넣기가 빠른 목록
        while waiting:
            u = waiting.popleft()
            if now.units and now.tokens + u.tokens > limit:
                close(full=True)
                if now.tokens + u.tokens > limit:       # 겹침까지 넣으면 넘칠 때는 겹침을 포기한다
                    now.tokens -= self.count([now.overlap])[0] if now.overlap else 0
                    now.overlap = ""
                room = limit - now.tokens
                if now.units and u.tokens > room >= limit // 2 and not u.heading and not u.table:
                    # 넘어온 소제목과 꽉 찬 문단이 한 청크에 들어가지 않으면, 문단을 남은 자리에 맞춰 나눠 다시 담는다
                    waiting.extendleft(Unit(t, k, page=u.page) for t, k in reversed(self.split_long(u.text, room)))
                    continue
            elif u.heading and now.tokens >= settings.SOFT_BREAK_RATIO * limit:
                close(full=False)                       # 절반 넘게 찼으면 소제목에서 끊는 편이 주제가 덜 섞인다
            now.add(u)
        if now.units:
            drafts.append(now)
        return drafts

    def __call__(self, blocks, doc):
        """문서 하나 → 청크 dict 목록."""
        sections, tables, rows = build_sections(absorb_numbers(blocks)), [], []
        for s_no, section in enumerate(sections):
            # 모든 청크마다 머리말, 오버랩, 본문 포함
            # 머리말 + 겹치는 부분 + 새 본문 + 3  ≤  512 (청크)
            header = " | ".join(x for x in (doc.company, f"{doc.label} {doc.year}", " > ".join(section.path)) if x)
            size = self.count([header])[0]
            if size > 128:
                header = header[:self.tk.encode(header, add_special_tokens=False).offsets[127][1]]
                size = 128
            limit = self.max - size - 3 
            # Section => Unit
            for d in self.pack(self.units(section, limit, tables), limit):
                pages = [u.page for u in d.units if u.page]
                text = "\n".join(([d.overlap] if d.overlap else []) + [u.text for u in d.units])
                rows.append({
                    "chunk_id": str(uuid.uuid5(NAMESPACE, f"{doc.doc_id}/{self.max}/{len(rows)}")),
                    "doc_id": doc.doc_id, "chunk_index": len(rows),
                    "section_index": s_no, "section_path": section.path,
                    "section_title": section.path[-1] if section.path else "",
                    "subheadings": [u.text for u in d.units if u.heading],
                    "page_start": min(pages) if pages else None, "page_end": max(pages) if pages else None,
                    "header": header, "text": text, "overlap_chars": len(d.overlap),
                    "attached_tables": [u.table for u in d.units if u.table]})
        # 각 청크마다 실제 토큰 수
        for row, n in zip(rows, self.count([self.embed_text(r) for r in rows])):
            row["token_count"] = n + 2
        return rows

    @staticmethod
    def embed_text(row):
        """실제로 벡터를 계산하는 글 = 머리말 + 본문. (테이블 미포함)"""
        return f"{row['header']}\n{row['text']}"
