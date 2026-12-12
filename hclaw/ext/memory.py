"""qwenpaw 语义长期记忆（本地实现）。

设计取舍：
- 不引入 numpy / 向量数据库，避免 AVX 与体积问题；用 hashed bag-of-tokens
  向量 + 余弦相似度做"够用的语义召回"，并把打分拆成三路可解释权重：
      sim      词汇/子词相似（中文按 1/2-gram 切）
      recency  时间衰减
      importance 写入时标注的重要度
- 存储是 append-only JSONL，任何时刻可被检查点快照完整囊括。
- 明确不做：把用户隐私条目写入长期库（由调用方过滤），以及跨库合并。

后端可替换：search() 的向量打分只是 scoring 策略之一，接入真正的
embedding 服务时替换 _embed() 即可，接口不变。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

_STOP = set("的 了 是 在 我 你 他 就 和 与 也 都 而 及 a an the of to and is are in on for it".split())


def _tokens(text: str) -> List[str]:
    """中英混切：英文按词，中文按 1-gram + 2-gram。"""
    text = text.lower()
    out: List[str] = []
    for w in re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]+", text):
        if re.match(r"[a-z0-9_]+", w):
            if w not in _STOP and len(w) > 1:
                out.append(w)
        else:
            chars = list(w)
            out += [c for c in chars if c not in _STOP]
            out += [chars[i] + chars[i + 1] for i in range(len(chars) - 1)]
    return out


def _embed(text: str, dim: int = 512) -> Dict[int, float]:
    """特征哈希向量（L2 归一化前的稀疏表示）。"""
    vec: Dict[int, float] = {}
    toks = _tokens(text)
    for t in toks:
        h = int(hashlib.blake2b(t.encode("utf-8"), digest_size=8).hexdigest(), 16)
        idx = h % dim
        sign = 1.0 if (h >> 63) & 1 else -1.0
        vec[idx] = vec.get(idx, 0.0) + sign
    norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
    return {k: v / norm for k, v in vec.items()}


def _cosine(a: Dict[int, float], b: Dict[int, float]) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(v * b.get(k, 0.0) for k, v in a.items())


@dataclass
class MemoryItem:
    id: str
    text: str
    namespace: str = "default"
    tags: List[str] = field(default_factory=list)
    importance: float = 0.5
    created_at: float = field(default_factory=time.time)
    last_hit: float = field(default_factory=time.time)
    hits: int = 0
    source: str = "user"
    meta: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "MemoryItem":
        known = {k: raw[k] for k in raw if k in cls.__dataclass_fields__}
        return cls(**known)


class QwenPawMemory:
    """本地语义长期记忆，接口对齐 qwenpaw 的 remember/recall/forget。"""

    def __init__(self, path: Optional[Path] = None, half_life_h: float = 72.0,
                 min_score: float = 0.12) -> None:
        self.path = Path(path) if path else None
        self.half_life_h = max(1.0, half_life_h)
        self.min_score = min_score
        self.items: List[MemoryItem] = []
        self._vec: Dict[str, Dict[int, float]] = {}
        if self.path and self.path.exists():
            self._load()

    # ---------------- 持久化 ----------------
    def _load(self) -> None:
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = MemoryItem.from_dict(json.loads(line))
            except Exception:
                continue
            self.items.append(item)
            self._vec[item.id] = _embed(item.text)

    def _append(self, item: MemoryItem) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(item.to_dict(), ensure_ascii=False) + "\n")

    def compact(self) -> int:
        """把 JSONL 重写为当前有效条目，回收已遗忘记录占用的空间。"""
        if not self.path:
            return 0
        lines = [json.dumps(i.to_dict(), ensure_ascii=False) for i in self.items]
        self.path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        return len(lines)

    # ---------------- 写入 ----------------
    def remember(self, text: str, namespace: str = "default",
                 tags: Optional[Sequence[str]] = None, importance: float = 0.5,
                 source: str = "user", dedup_threshold: float = 0.95,
                 **meta: Any) -> MemoryItem:
        text = (text or "").strip()
        if not text:
            raise ValueError("记忆内容为空")
        vec = _embed(text)
        # 近重复抑制：避免同一事实反复入库造成"记忆通胀"
        for item in self.items:
            if item.namespace == namespace and _cosine(vec, self._vec.get(item.id, {})) >= dedup_threshold:
                item.hits += 1
                item.last_hit = time.time()
                return item
        item = MemoryItem(
            id=f"mem_{uuid.uuid4().hex[:10]}",
            text=text,
            namespace=namespace,
            tags=[str(t) for t in (tags or [])],
            importance=max(0.0, min(1.0, float(importance))),
            source=source,
            meta=meta,
        )
        self.items.append(item)
        self._vec[item.id] = vec
        self._append(item)
        return item

    # ---------------- 读取 ----------------
    def _score(self, query_vec: Dict[int, float], item: MemoryItem, now: float) -> float:
        sim = _cosine(query_vec, self._vec.get(item.id, {}))
        age_h = max(0.0, (now - item.last_hit) / 3600.0)
        recency = 0.5 ** (age_h / self.half_life_h)
        return 0.62 * sim + 0.23 * recency + 0.15 * item.importance

    def recall(self, query: str, k: int = 5, namespace: Optional[str] = None,
               tags: Optional[Sequence[str]] = None) -> List[MemoryItem]:
        now = time.time()
        qv = _embed(query)
        pool = [i for i in self.items
                if (namespace is None or i.namespace == namespace)
                and (not tags or set(tags) & set(i.tags))]
        scored = [(self._score(qv, i, now), i) for i in pool]
        scored = [(s, i) for s, i in scored if s >= self.min_score]
        scored.sort(key=lambda x: -x[0])
        hits = scored[:k]
        for _, item in hits:
            item.hits += 1
            item.last_hit = now
        return [i for _, i in hits]

    def search_text(self, query: str, k: int = 5) -> List[str]:
        return [i.text for i in self.recall(query, k)]

    def items_page(self, limit: int = 50, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        """按最近命中时间分页返回，供控制台记忆页展示。"""
        pool = [i for i in self.items if namespace is None or i.namespace == namespace]
        pool.sort(key=lambda i: -i.last_hit)
        return [i.to_dict() for i in pool[:max(1, int(limit))]]

    # ---------------- 维护 ----------------
    def forget(self, memory_id: str) -> bool:
        for i, item in enumerate(self.items):
            if item.id == memory_id:
                del self.items[i]
                self._vec.pop(memory_id, None)
                self.compact()
                return True
        return False

    def purge(self, namespace: str) -> int:
        removed = [i for i in self.items if i.namespace == namespace]
        self.items = [i for i in self.items if i.namespace != namespace]
        for i in removed:
            self._vec.pop(i.id, None)
        self.compact()
        return len(removed)

    def decay(self, floor: float = 0.05) -> int:
        """长期未被召回的低重要度条目降权并淘汰。"""
        now = time.time()
        keep: List[MemoryItem] = []
        dropped = 0
        for item in self.items:
            age_h = (now - item.last_hit) / 3600.0
            if item.importance >= 0.8:
                keep.append(item)
                continue
            score = 0.5 ** (age_h / self.half_life_h) * item.importance
            if score < floor:
                dropped += 1
                self._vec.pop(item.id, None)
            else:
                item.importance = round(max(score, 0.01), 4)
                keep.append(item)
        self.items = keep
        self.compact()
        return dropped

    def stats(self) -> Dict[str, Any]:
        return {
            "count": len(self.items),
            "namespaces": sorted({i.namespace for i in self.items}),
            "avg_importance": round(sum(i.importance for i in self.items) / len(self.items), 3)
            if self.items else 0.0,
            "path": str(self.path) if self.path else None,
        }

    def summary(self) -> str:
        """给模型看的一小段记忆摘要（限定条数，防止上下文膨胀）。"""
        if not self.items:
            return "（记忆库为空）"
        top = sorted(self.items, key=lambda i: (-i.importance, -i.last_hit))[:8]
        return "\n".join(f"- [{i.namespace}] {i.text}" for i in top)
