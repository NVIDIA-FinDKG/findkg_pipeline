from pathlib import Path

HERE = Path(__file__).resolve().parent

# ── 모델 ──────────────────────────────────────────────────────
MODEL_NAME = "BAAI/bge-m3"
MODEL_DIR = HERE / "models" / "bge-m3"
DENSE_DIM = 1024                         # Embedding Dimension
VOCAB_SIZE = 250002                      # Sparse Vector

# ── 청크 ──────────────────────────────────────────────────────
CHUNK_TOKENS = 512        
OVERLAP_RATIO = 0.1        # 같은 목차 안에서 청크가 꽉 차서 나뉠 때, 앞 청크의 뒤 10%의 문장을 포함
HARD_LEVEL = 3             # 깊이 1~3의 제목이 등장 => 새 챙크 시작
SOFT_BREAK_RATIO = 0.5     # 깊이 4 이상의 제목 & 청크가 절반 이상 찼음 => 새 청크 시작

# ── 표 ────────────────────────────────────────────────────────
NUMERIC_CELL_RATIO = 0.35  # 내용이 있는 칸 중 숫자 칸이 이 비율 이상이면 '숫자 표'로 보고 임베딩에서 제외
NUMERIC_CELL_MIN = 3       # 숫자 칸이 이보다 적으면 숫자 표로 보지 않음

# ── 문서 ──────────────────────────────────────────────────────
INCLUDE_KR_AUDIT = False # 한국 사업보고서의 첨부 감사보고서는 본문 III장(재무제표·주석)과 내용이 겹쳐 기본으로 제외
COMPANIES_CSV = HERE / "companies.csv"   # 폴더명 → 기업명·국가 (make_companies.py 가 만듦)

# ── 실행 ──────────────────────────────────────────────────────
BATCH_TOKENS = 16384       # GPU 에 한 번에 올리는 토큰 수 (512*32)
OUTPUT_DIRNAME = "embeddings"