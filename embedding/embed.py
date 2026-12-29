import argparse
import json
import os
import sys
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

import documents
import settings

STUCK_SECONDS = 900         # 이 시간 동안 끝난 문서가 하나도 없으면 멈춘 문서가 있다고 간주

SCHEMA = pa.schema([
    ("chunk_id", pa.string()), ("doc_id", pa.string()),
    # 무슨 문서인가
    ("exchange_ticker", pa.string()), ("company", pa.string()), ("country", pa.string()), ("lang", pa.string()),
    ("doc_type", pa.string()), ("exhibit", pa.string()), ("report_year", pa.int32()), ("source_id", pa.string()),
    ("file_name", pa.string()),
    # 문서의 어디인가
    ("section_index", pa.int32()), ("section_path", pa.list_(pa.string())), ("section_title", pa.string()),
    ("subheadings", pa.list_(pa.string())), ("chunk_index", pa.int32()),
    ("page_start", pa.int32()), ("page_end", pa.int32()),
    # 원문
    ("header", pa.string()), ("text", pa.string()), ("overlap_chars", pa.int32()), ("token_count", pa.int32()),
    ("attached_tables", pa.string()),                       # 임베딩에서 뺀 숫자 표의 원문 (JSON)
    # 벡터
    ("dense", pa.list_(pa.float16(), settings.DENSE_DIM)),  # 의미 벡터. 길이 1로 맞춰져 있음
    ("sparse_ids", pa.list_(pa.int32())), ("sparse_weights", pa.list_(pa.float32())),   # 단어 번호와 가중치
])


# ── 문서 분석 (별도 프로세스에서 실행) ────────────────────────

_chunker = None


def start_worker(chunk_tokens):
    """분석 프로세스가 켜질 때 한 번 실행됩니다. 토크나이저를 문서마다 다시 읽지 않기 위해서입니다."""
    global _chunker
    from chunker import Chunker
    from model import load_tokenizer
    os.environ["TOKENIZERS_PARALLELISM"] = "false"      # 프로세스가 이미 여러 개라 안에서 또 나누면 오히려 느리다
    _chunker = Chunker(load_tokenizer(), chunk_tokens)


def analyze(doc):
    """문서 하나를 읽어 (청크 목록, 정보)를 돌려줍니다."""
    assert _chunker is not None, "start_worker 가 먼저 실행되어야 합니다"
    blocks, info = documents.parse(doc)
    return _chunker(blocks, doc), info


# ── 저장 ──────────────────────────────────────────────────────


def output_path(out, doc):
    return out / doc.folder / f"{doc.path.stem}.parquet"


def save(path, doc, rows, info, dense, sparse, chunk_tokens):
    common = {"exchange_ticker": doc.exchange_ticker, "company": doc.company, "country": doc.country, "lang": doc.lang,
              "doc_type": doc.form, "exhibit": doc.exhibit, "report_year": doc.year, "source_id": doc.source_id,
              "file_name": doc.path.name}
    columns = {}
    for f in SCHEMA:
        if f.name in common:
            columns[f.name] = pa.array([common[f.name]] * len(rows), f.type)
        elif f.name == "attached_tables":
            columns[f.name] = pa.array([json.dumps(r["attached_tables"], ensure_ascii=False) for r in rows], f.type)
        elif f.name == "dense":
            columns[f.name] = pa.FixedSizeListArray.from_arrays(pa.array(dense.reshape(-1), pa.float16()), settings.DENSE_DIM)
        elif f.name.startswith("sparse_"):
            k = f.name == "sparse_weights"
            columns[f.name] = pa.array([s[k] for s in sparse], f.type)
        else:
            columns[f.name] = pa.array([r[f.name] for r in rows], f.type)
    # 파일 자체에도 만든 조건을 적어 둔다. 나중에 섞여도 무엇으로 만들었는지 알 수 있다
    note = {"model": settings.MODEL_NAME, "chunk_tokens": chunk_tokens, "overlap_ratio": settings.OVERLAP_RATIO,
            "doc_id": doc.doc_id, "created_at": datetime.now().isoformat(timespec="seconds"), **info}
    table = pa.table(columns, schema=SCHEMA.with_metadata({"findkg": json.dumps(note, ensure_ascii=False)}))
    path.parent.mkdir(parents=True, exist_ok=True)
    # 임시 이름으로 다 쓴 뒤 이름을 바꾼다. 저장 중에 꺼져도 반쪽짜리 파일이 '완료'로 남지 않는다
    temp = path.with_suffix(".tmp")
    pq.write_table(table, temp, compression="zstd")
    os.replace(temp, path)


def check_config(out, chunk_tokens):
    """같은 폴더에 다른 설정의 결과가 섞이지 않게 막습니다."""
    config = {"model": settings.MODEL_NAME, "chunk_tokens": chunk_tokens, "overlap_ratio": settings.OVERLAP_RATIO}
    file = out / "_config.json"
    if file.exists():
        old = json.loads(file.read_text(encoding="utf-8"))
        if old != config:
            sys.exit(f"{out} 에는 다른 설정({old})으로 만든 결과가 있습니다. --out 으로 다른 폴더를 지정하세요")
    else:
        out.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")


# ── 실행 ──────────────────────────────────────────────────────


class Analyzer:
    """분석 프로세스 묶음. 순서와 관계없이 먼저 끝난 문서부터 내줍니다.

    PDF 라이브러리는 C 로 만들어져, 심하게 깨진 파일을 만나면 오류 대신 프로세스가 통째로 죽을 수 있습니다.
    그러면 묶음 전체를 쓸 수 없게 되므로(BrokenProcessPool), 그때 처리 중이던 문서를 하나씩 따로 돌려
    문제의 문서만 실패로 기록하고 나머지는 계속합니다.
    """
    def __init__(self, workers, chunk_tokens):
        self.workers, self.args = workers, (chunk_tokens,)

    def pool(self, n):
        # max_tasks_per_child: 문서 200개마다 프로세스를 새로 띄워 메모리가 조금씩 늘어나는 것을 막는다
        return ProcessPoolExecutor(n, initializer=start_worker, initargs=self.args, max_tasks_per_child=200)

    def alone(self, doc):
        with self.pool(1) as pool:
            future = pool.submit(analyze, doc)
            try:
                return future.result(timeout=STUCK_SECONDS)
            except TimeoutError:
                kill(pool)
                return RuntimeError(f"{STUCK_SECONDS // 60}분 안에 분석이 끝나지 않음")
            except BrokenProcessPool:
                return RuntimeError("파일을 읽는 도중 프로그램이 비정상 종료됨")
            except Exception as e:
                return e

    def run(self, docs):
        """(문서, 결과 또는 오류)를 하나씩 내줍니다."""
        waiting, pool, running = iter(docs), self.pool(self.workers), {}
        try:
            while True:
                # 미리 너무 많이 읽어 두면 메모리가 차므로, 처리 중인 문서를 프로세스 수의 2배로 제한한다
                while len(running) < self.workers * 2 and (doc := next(waiting, None)) is not None:
                    running[pool.submit(analyze, doc)] = doc
                if not running:
                    return
                done, _ = wait(running, timeout=STUCK_SECONDS, return_when=FIRST_COMPLETED)
                broken = not done
                for f in done:
                    if isinstance(f.exception(), BrokenProcessPool):
                        broken = True
                        continue
                    yield running.pop(f), f.exception() or f.result()
                if broken:
                    kill(pool)
                    suspects, running = list(running.values()), {}
                    for doc in suspects:
                        yield doc, self.alone(doc)
                    pool = self.pool(self.workers)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)


def kill(pool):
    for p in list((pool._processes or {}).values()):
        p.kill()


def main():
    ap = argparse.ArgumentParser(description="보고서 임베딩 (bge-m3)")
    ap.add_argument("folder", type=Path, help="보고서가 들어 있는 폴더")
    ap.add_argument("--out", type=Path, help=f"저장할 폴더 (기본: 문서 폴더 옆의 {settings.OUTPUT_DIRNAME})")
    ap.add_argument("--shard", help="나눠 돌리기. 예: 2/4 = 넷으로 나눈 것 중 둘째")
    ap.add_argument("--limit", type=int, help="앞에서부터 이 개수만 처리")
    ap.add_argument("--chunk", type=int, default=settings.CHUNK_TOKENS, help="청크 최대 토큰")
    ap.add_argument("--workers", type=int, default=max(1, min(8, (os.cpu_count() or 4) // 2)), help="문서 분석 프로세스 수")
    ap.add_argument("--dry-run", action="store_true", help="벡터를 계산·저장하지 않고 청크 통계만 출력")
    args = ap.parse_args()
    if not args.folder.is_dir():
        sys.exit(f"폴더를 찾을 수 없습니다: {args.folder}")
    shard = None
    if args.shard:
        shard = tuple(int(x) for x in args.shard.split("/"))
        if len(shard) != 2 or not 1 <= shard[0] <= shard[1]:
            sys.exit("--shard 는 1/4 처럼 적어 주세요")

    folder = args.folder.resolve()
    out = (args.out or folder.parent / settings.OUTPUT_DIRNAME).resolve()
    print(f"문서를 찾는 중: {folder}", flush=True)
    docs, skipped = documents.discover(folder, shard)
    if not args.dry_run:
        check_config(out, args.chunk)
        finished = sum(output_path(out, d).exists() for d in docs)
        docs = [d for d in docs if not output_path(out, d).exists()]
        print(f"이미 끝난 문서 {finished:,}개는 건너뜁니다")
    docs = docs[:args.limit]
    print(f"처리할 문서 {len(docs):,}개 (보고서가 아니거나 제외 대상인 파일 {skipped:,}개)", flush=True)
    if not docs:
        return

    from model import BGEM3, ensure_model
    ensure_model()                          # 분석 프로세스들이 동시에 내려받지 않도록 먼저 받아 둔다
    model = None if args.dry_run else BGEM3()
    if model and model.device == "cpu":
        print("경고: GPU 를 찾지 못해 CPU 로 계산합니다. 수십 배 느립니다. README 의 PyTorch 설치 방법을 확인하세요")
    failed_file = out / f"_failed{'_' + args.shard.replace('/', 'of') if args.shard else ''}.jsonl"
    start = shown = time.time()
    count, gpu = Counter(), 0.0
    try:
        for n, (doc, result) in enumerate(Analyzer(args.workers, args.chunk).run(docs), 1):
            try:
                if isinstance(result, BaseException):
                    raise result
                rows, info = result
                if model:
                    from chunker import Chunker
                    t = time.time()
                    dense, sparse = model.encode([Chunker.embed_text(r) for r in rows]) if rows else \
                        (np.zeros((0, settings.DENSE_DIM), np.float16), [])
                    gpu += time.time() - t
                    save(output_path(out, doc), doc, rows, info, dense, sparse, args.chunk)
                count["문서"] += 1
                count["빈 문서"] += not rows
                count["청크"] += len(rows)
                count["토큰"] += sum(r["token_count"] for r in rows)
                count["표"] += sum(len(r["attached_tables"]) for r in rows)
                if not rows:
                    print(f"  글자가 없는 문서: {doc.folder}/{doc.path.name}", flush=True)
            except Exception as e:          # 문서 하나의 문제로 며칠짜리 작업이 멈추지 않게 한다
                count["실패"] += 1
                print(f"  실패: {doc.folder}/{doc.path.name} — {e!r}"[:300], flush=True)
                if not args.dry_run:
                    with failed_file.open("a", encoding="utf-8") as f:
                        f.write(json.dumps({"time": datetime.now().isoformat(timespec="seconds"), "file": str(doc.path),
                                            "error": repr(e)[:500]}, ensure_ascii=False) + "\n")
            if time.time() - shown > 30 or n == len(docs):
                shown = time.time()
                spent = shown - start
                left = timedelta(seconds=int(spent / n * (len(docs) - n)))
                print(f"[{n:,}/{len(docs):,}] 청크 {count['청크']:,}  표 {count['표']:,}  실패 {count['실패']}  "
                      f"{count['청크'] / spent:.1f}청크/초  남은 시간 약 {left}", flush=True)
    except KeyboardInterrupt:
        print("\n멈췄습니다. 같은 명령을 다시 실행하면 이어서 합니다")
    spent = time.time() - start
    print(f"\n완료 {dict(count)}  걸린 시간 {timedelta(seconds=int(spent))}  (GPU 계산 {gpu / spent:.0%})")
    if not args.dry_run:
        print(f"결과: {out}")


if __name__ == "__main__":      # 윈도에서는 프로세스를 새로 띄울 때 이 파일을 다시 읽으므로 이 줄이 꼭 필요하다
    main()
