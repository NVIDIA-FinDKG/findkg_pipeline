"""
bge-m3 로 의미 벡터(dense)와 단어 가중치(sparse)를 한 번에 계산합니다.
"""
import json

import numpy as np

import settings

NEEDED = ["config.json", "pytorch_model.bin", "sparse_linear.pt", "tokenizer.json", "tokenizer_config.json",
          "special_tokens_map.json"]


def ensure_model():
    """모델이 없으면 내려받고 폴더 경로를 반환"""
    if not all((settings.MODEL_DIR / f).exists() for f in NEEDED):
        from huggingface_hub import snapshot_download
        print(f"모델이 없어 내려받습니다: {settings.MODEL_NAME} → {settings.MODEL_DIR}", flush=True)
        snapshot_download(settings.MODEL_NAME, local_dir=settings.MODEL_DIR, allow_patterns=NEEDED)
    return settings.MODEL_DIR


def load_tokenizer():
    from tokenizers import Tokenizer
    tokenizer = Tokenizer.from_file(str(ensure_model() / "tokenizer.json"))
    tokenizer.no_truncation()
    tokenizer.no_padding()
    return tokenizer


class BGEM3:
    '''모델 초기화 GPU 적재'''
    def __init__(self, batch_tokens=settings.BATCH_TOKENS):
        import torch
        from transformers import AutoConfig, AutoModel
        self.torch, self.batch_tokens = torch, batch_tokens
        path = ensure_model()
        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        self.dtype = torch.float16 if self.device == "cuda" else torch.float32
        self.model = AutoModel.from_config(AutoConfig.from_pretrained(path), attn_implementation="sdpa",
                                           add_pooling_layer=False)
        weights = torch.load(path / "pytorch_model.bin", map_location="cpu", mmap=True, weights_only=True)
        missing, _ = self.model.load_state_dict(weights, strict=False)
        if [k for k in missing if "position_ids" not in k and "token_type_ids" not in k]:
            raise RuntimeError(f"모델 가중치가 빠졌습니다: {missing[:5]}")
        del weights
        self.model.to(self.device, self.dtype).eval()
        # 단어 가중치
        self.sparse_linear = torch.nn.Linear(self.model.config.hidden_size, 1)
        self.sparse_linear.load_state_dict(torch.load(path / "sparse_linear.pt", map_location="cpu", weights_only=True))
        self.sparse_linear.to(self.device, self.dtype).eval()
        self.tokenizer = load_tokenizer()
        special = json.loads((path / "special_tokens_map.json").read_text(encoding="utf-8"))

        def token_id(key) -> int:
            v = special[key]
            token = v["content"] if isinstance(v, dict) else v
            found = self.tokenizer.token_to_id(token)
            if found is None:
                raise RuntimeError(f"토크나이저에 특수 토큰이 없습니다: {key}={token}")
            return found

        self.pad = token_id("pad_token")
        self.special = [token_id(k) for k in ("cls_token", "eos_token", "pad_token", "unk_token")]

    def encode(self, texts):
        """글 목록 → (dense: float16 배열 [n, 1024], sparse: [(토큰번호 배열, 가중치 배열), ...])"""
        ids = [e.ids for e in self.tokenizer.encode_batch(texts)]
        order = sorted(range(len(ids)), key=lambda i: -len(ids[i]))
        dense, sparse = np.zeros((len(ids), settings.DENSE_DIM), np.float16), [None] * len(ids)
        start = 0
        while start < len(order):
            # 이 묶음에서 가장 긴 글 × 개수가 batch_tokens 를 넘지 않게 자른다
            size = max(1, self.batch_tokens // len(ids[order[start]]))
            part = order[start:start + size]
            try:
                d, s = self._forward([ids[i] for i in part])
            except self.torch.cuda.OutOfMemoryError: # GPU 메모리 부족 예외 처리
                if size == 1:
                    raise
                self.torch.cuda.empty_cache()
                self.batch_tokens = max(1024, self.batch_tokens // 2)
                print(f"GPU 메모리가 부족 - 배치 {self.batch_tokens} 토큰으로 조정", flush=True)
                continue
            for row, i in enumerate(part):
                dense[i], sparse[i] = d[row], s[row]
            start += len(part)
        return dense, sparse

    def _forward(self, batch):
        torch = self.torch
        # 배치 중 가장 긴 청크 길이로 맞추기 (self.pad = 1 사용)
        width = max(map(len, batch))
        ids = torch.full((len(batch), width), self.pad, dtype=torch.long)
        for row, x in enumerate(batch):
            ids[row, :len(x)] = torch.tensor(x)
        ids = ids.to(self.device) # GPU로 적재
        mask = (ids != self.pad).long()                 # 마스크 생성

        # 임베딩
        with torch.inference_mode():                    # 계산용 모델 (학습용 기록을 하지 않아 빠르고 메모리 절감)
            hidden = self.model(input_ids=ids, attention_mask=mask).last_hidden_state
            dense = torch.nn.functional.normalize(hidden[:, 0].float(), dim=-1)
            weight = torch.relu(self.sparse_linear(hidden)).squeeze(-1).float()
        dense, weight, ids = dense.cpu().numpy(), weight.cpu().numpy(), ids.cpu().numpy()
        if not np.isfinite(dense).all():
            raise FloatingPointError("벡터에 NaN 이 나왔습니다")
        sparse = []
        for row, x in enumerate(batch):
            token, w = ids[row, :len(x)], weight[row, :len(x)]
            use = (w > 0) & ~np.isin(token, self.special)   # 점수가 0보다 크고, 특수 토큰이 아닌지 필터링
            unique, where = np.unique(token[use], return_inverse=True)
            best = np.zeros(len(unique), np.float32)
            np.maximum.at(best, where, w[use])          # 단어별 최댓값
            sparse.append((unique.astype(np.int32), best))
        return dense.astype(np.float16), sparse
