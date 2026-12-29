"""
문서 폴더에서 보고서를 찾아 '무슨 문서인지' 알아냅니다.
폴더·파일 이름 규칙 (수집 코드 참고 /source)
    NYSE_JPM/2024_10-K_0000019617-25-000270.xhtml
    KOSE_A005930/2024_사업보고서_20250311001085.html
"""
import csv
import re
import uuid
import zlib
from dataclasses import dataclass
from pathlib import Path

import settings

# (파일명 모양, 문서 종류 이름, 나라). 괄호로 잡은 이름: form 양식, id 접수번호, ex 첨부, lang 언어
_RULES = [
    (re.compile(r"^(?P<year>\d{4})_(?P<form>10-KT?|20-F|40-F|S-1A?|F-1A?)_(?P<id>[\d-]+)(?:_(?P<ex>EX-[\d.]+)_.*)?$"), None, "미국"),
    (re.compile(r"^(?P<year>\d{4})_사업보고서_(?P<id>\d+)(?:_(?P<ex>.*감사보고서).*)?$"), "사업보고서", "한국"),
    (re.compile(r"^(?P<year>\d{4})_有価証券報告書_(?P<id>\w+)$"), "有価証券報告書", "일본"),
    (re.compile(r"^(?P<year>\d{4})_AnnualReport_(?P<lang>EN|ZH)_(?P<id>\d+)$"), "Annual Report", "홍콩"),
    (re.compile(r"^(?P<year>\d{4})_年度报告_(?P<lang>EN|ZH)_(?P<id>\d+)$"), "年度报告", "중국"),
    (re.compile(r"^(?P<year>\d{4})_股東會年報_(?P<lang>EN|ZH)_(?P<id>.+)$"), "股東會年報", "대만"),
    (re.compile(r"^(?P<year>\d{4})_ESEF_(?P<id>.+)$"), "ESEF Jahresfinanzbericht", "독일"),
]
_SUFFIX = {".html", ".htm", ".xhtml", ".pdf"}
# 문서 번호를 만드는 고정 값. 어느 노트북에서 돌려도 같은 파일은 같은 번호가 되어 합칠 때 겹치지 않는다
NAMESPACE = uuid.UUID("6f1d8a52-3c1b-5e0e-9d55-0f1adc9a0b11")


@dataclass
class Doc:
    path: Path
    folder: str             # NYSE_JPM
    exchange_ticker: str    # NYSE:JPM
    company: str
    country: str            # 문서를 제출한 나라 (파일명 기준)
    form: str               # 10-K, 사업보고서 ...
    exhibit: str            # EX-13 등. (미국용)
    year: int               # 결산 연도 (S-1/F-1 은 제출 연도)
    source_id: str          # 접수번호 등 원본 공시의 번호
    lang: str               # en, ko, ja, zh-Hans, zh-Hant, de
    doc_id: str

    @property
    def label(self):
        return f"{self.form} {self.exhibit}".strip()


def load_companies():
    """companies.csv → {폴더명: 행}. 파일이 없으면 기업명 없이 진행합니다."""
    if not settings.COMPANIES_CSV.exists():
        print(f"참고: {settings.COMPANIES_CSV.name} 이 없어 기업명 대신 종목코드를 씁니다")
        return {}
    with settings.COMPANIES_CSV.open(encoding="utf-8-sig", newline="") as f:
        return {row["folder"]: row for row in csv.DictReader(f)}


def identify(path, companies):
    """파일 하나의 정보를 만듭니다. 규칙에 맞지 않으면 None."""
    if path.suffix.lower() not in _SUFFIX:
        return None
    for pattern, form, country in _RULES:
        m = pattern.match(path.stem)
        if m:
            break
    else:
        return None
    g = m.groupdict()
    folder = path.parent.name
    row = companies.get(folder, {})
    key = row.get("exchange_ticker") or folder.replace("_", ":", 1)
    code = g.get("lang")
    lang = {"미국": "en", "한국": "ko", "일본": "ja", "독일": "de"}.get(country) or \
        ("en" if code == "EN" else "zh-Hans" if country == "중국" else "zh-Hant")
    return Doc(path, folder, key, row.get("name") or key, country, form or g["form"], g.get("ex") or "", int(g["year"]),
               g["id"], lang, str(uuid.uuid5(NAMESPACE, f"{folder}/{path.name}")))


def discover(root, shard=None):
    """처리할 보고서 목록 생성"""
    companies, docs, skipped = load_companies(), [], 0
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file() or path.name.startswith("_"):
            continue
        doc = identify(path, companies)
        if doc is None or (doc.country == "한국" and doc.exhibit and not settings.INCLUDE_KR_AUDIT):
            skipped += 1
        # crc32: 글자를 고정된 숫자로 바꾸는 함수 (파이썬 기본 hash 는 실행할 때마다 값이 달라 쓸 수 없다)
        elif shard is None or zlib.crc32(doc.folder.encode()) % shard[1] == shard[0] - 1: # 분산 임베딩을 위한 코드
            docs.append(doc)
    return docs, skipped


def parse(doc):
    """문서 종류에 맞는 파서를 골라 Block 목록과 정보를 돌려줍니다."""
    if doc.path.suffix.lower() == ".pdf":
        import embedding.tools.parse_pdf as parse_pdf
        return parse_pdf.parse_pdf(doc.path, doc.country, doc.lang)
    import embedding.tools.parse_html as parse_html
    if doc.country == "한국":
        return parse_html.parse_dart(doc.path), {"toc_source": "제목 태그"}
    if doc.country == "독일":
        return parse_html.parse_esef(doc.path), {"toc_source": "법정 보고서 이름"}
    return parse_html.parse_sec(doc.path, "EX" if doc.exhibit else doc.form), {"toc_source": "목차 링크·Item"}
