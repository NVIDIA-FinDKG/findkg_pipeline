# 보고서 임베딩 코드 구조

기업 보고서(HTML·PDF)를 목차별 청크로 나누고, bge-m3 모델로 벡터를 계산해 Parquet 파일로 저장하는 코드입니다.

## 전체 흐름

`embed.py` 가 전체를 지휘하며 필요할 때마다 다른 파일의 함수를 부릅니다. 직접 실행하는 것은 `python embed.py` 하나입니다.

```
embed.py main()
 ├─ documents.discover()         처리할 문서 목록 만들기
 ├─ 분석 프로세스 여러 개 (CPU)    문서마다 analyze() 실행
 │    ├─ documents.parse()       파서 선택 → Block 목록
 │    │    ├─ parse_html.py      미국·한국·독일
 │    │    └─ parse_pdf.py       일본·홍콩·중국·대만 (깨진 글자는 pdf_fonts.py 가 복구)
 │    └─ chunker.py              structure.py 로 목차별로 묶은 뒤 청크로 자르기
 ├─ model.encode()               벡터 계산 (GPU)
 └─ save()                       문서 하나당 Parquet 하나 저장

load_postgres.py                 (따로 실행) Parquet → PostgreSQL
```

- 문서 하나 단위로 분석 → 벡터 계산 → 저장이 이어집니다. 먼저 분석이 끝난 문서부터 처리합니다.
- 중간에 멈춰도 같은 명령을 다시 실행하면 저장된 문서는 건너뛰고 이어서 합니다.

## 파일별 역할

### 파이프라인 (9개)

| 파일            | 역할                                        | 먼저 볼 곳                                      |
| --------------- | ------------------------------------------- | ----------------------------------------------- |
| `embed.py`      | 실행 시작점, 전체 지휘, 저장                | `analyze()`, `main()`                           |
| `settings.py`   | 청크 크기, 표 판정 기준 등 설정값           | 전체                                            |
| `documents.py`  | 파일명으로 나라·양식·연도 판별, 파서 선택   | `_RULES`, `identify()`, `parse()`               |
| `structure.py`  | 공통 자료구조, 숫자 표 처리, 목차별 묶기    | `Block`, `build_sections()`, `absorb_numbers()` |
| `chunker.py`    | 목차별 구간을 토큰 수에 맞춰 청크로 나누기  | `__call__()`, `units()`, `pack()`               |
| `model.py`      | 의미 벡터(dense)와 단어 가중치(sparse) 계산 | `encode()`, `_forward()`                        |
| `parse_html.py` | HTML 보고서 → Block 목록                    | `linearize()`, `to_blocks()`, `parse_dart()`    |
| `parse_pdf.py`  | PDF 보고서 → Block 목록                     | `parse_pdf()`, `assemble()`                     |
| `pdf_fonts.py`  | 글자가 깨져 나오는 PDF 복구                 | `repair()`, `choose()`                          |

## 핵심 자료구조

데이터는 다음 순서로 모양이 바뀝니다.

```
파일 → Block 목록 → Section 목록 → 청크(dict) 목록 → Parquet
```

- **Block**: 문서의 한 조각. 제목(`heading`), 문단(`text`), 숫자 표(`table`) 중 하나입니다. 모든 파서가 같은 Block 목록을 내놓으므로 그 뒤 단계는 원본이 HTML 인지 PDF 인지 몰라도 됩니다.
- **Section**: 목차 한 항목과 그 아래 내용. 깊이 3까지의 제목이 경계가 되고, 청크는 이 경계를 넘지 않습니다.
- **청크**: 벡터를 계산하는 단위. 머리말(기업명·문서·목차 위치)과 본문을 합쳐 최대 512토큰입니다.

숫자 표는 임베딩하지 않습니다. 본문에는 `[표 N: 제목]` 표시만 남기고, 원문은 청크의 `attached_tables` 에 보관합니다.

## 코드 읽는 순서

| 순서 | 파일            | 읽는 방법                                                                       |
| ---- | --------------- | ------------------------------------------------------------------------------- |
| 1    | `settings.py`   | 어떤 값을 조절할 수 있는지 훑어보기                                             |
| 2    | `embed.py`      | 맨 위 설명, `analyze()`, `main()` 의 for 문만. `Analyzer` 는 나중에             |
| 3    | `structure.py`  | `Block`, `Table`, `Section` → `build_sections()` → `absorb_numbers()`           |
| 4    | `documents.py`  | `_RULES` → `identify()` → `parse()`                                             |
| 5    | `chunker.py`    | `__call__()` → `units()` → `pack()`                                             |
| 6    | `model.py`      | `encode()` → `_forward()`                                                       |
| 7    | `parse_html.py` | `linearize()` → `to_blocks()` → `parse_dart()` → `parse_sec()` → `parse_esef()` |
| 8    | `parse_pdf.py`  | `parse_pdf()` → `assemble()`. 나머지 함수는 필요할 때                           |
| 9    | `pdf_fonts.py`  | `repair()` → `choose()`                                                         |

5번까지 읽으면 전체 구조가 잡힙니다. 7~9번은 해당 형식의 문서를 고칠 일이 있을 때 읽어도 됩니다.

## 실행 방법

```
python embed.py <문서 폴더>                      전체 처리
python embed.py <문서 폴더> --limit 20           20개만 시험
python embed.py <문서 폴더> --shard 1/4          넷으로 나눈 것 중 첫째 몫만
python embed.py <문서 폴더> --dry-run            벡터 계산 없이 청크 통계만 확인

python check.py <문서 폴더> <결과 폴더>          결과 점검
python check.py --show <파일.parquet>            문서 하나의 목차와 예시 청크 보기

python load_postgres.py <결과 폴더>              DB 적재 (환경 변수 DATABASE_URL 필요)
```

`--out` 을 쓰지 않으면 결과는 문서 폴더 옆의 `embeddings` 폴더에 저장됩니다. 모델이 없으면 첫 실행 때 약 2.3GB 를 내려받습니다.

## 결과 폴더

```
embeddings/
 ├─ NYSE_JPM/2024_10-K_0000019617-25-000270.parquet    문서 하나당 파일 하나
 ├─ _config.json      만들 때 쓴 설정. 다른 설정의 결과가 섞이는 것을 막음
 ├─ _failed.jsonl     실패한 문서와 이유 (--shard 를 쓰면 _failed_1of4.jsonl)
 └─ _check.csv        check.py 가 찾은 문제 문서
```

## 무엇을 고치려면 어디를 보나

| 하고 싶은 일              | 볼 곳                                                                     |
| ------------------------- | ------------------------------------------------------------------------- |
| 청크 크기·겹침 바꾸기     | `settings.py` (바꾸면 전체를 다시 계산해야 함)                            |
| 청크가 나뉘는 방식 바꾸기 | `chunker.py` 의 `pack()`                                                  |
| 숫자 표 판정 기준 바꾸기  | `settings.py` 의 `NUMERIC_CELL_*`, `structure.py` 의 `is_numeric_table()` |
| 새 나라·양식 추가         | `documents.py` 의 `_RULES`, `identify()`, `parse()` 와 해당 파서          |
| 목차를 잘못 잡는 HTML     | `parse_html.py` 의 `parse_sec()`, `parse_dart()`, `parse_esef()`          |
| 목차를 잘못 잡는 PDF      | `parse_pdf.py` 의 `Numbered`, `outline_marks()`, `toc_page_marks()`       |
| PDF 표가 깨짐             | `parse_pdf.py` 의 `page_tables()`, `aligned_tables()`                     |
| PDF 글자가 깨짐           | `pdf_fonts.py` 의 `choose()`                                              |
| DB 테이블 바꾸기          | `load_postgres.py` 의 `DDL` 과 열 목록                                    |
