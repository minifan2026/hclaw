"""记忆后端可插拔层。

三层实现，接口完全一致（remember / recall / stats / summary / forget / items / compact）：

    qwenpaw   语义召回：特征哈希向量 + 时间衰减 + 重要度三路打分（默认）
    simple    关键词召回：零向量计算，老机型与"只要记得住"的场景更快
    off       关闭记忆：不写盘、不注入，隐私敏感时可用

为什么做成可切换而不是换库：长期记忆是产品性格的一部分，用户应该能自己选
"更聪明但费点算力"还是"够用且零开销"，而不是被写死。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .memory import MemoryItem, QwenPawMemory, _cosine, _embed, _tokens

BACKENDS = ("qwenpaw", "simple", "off")


class SimpleMemory:
    """关键词召回：子词重叠率 + 时间衰减 + 重要度。不做向量。"""

    name = "simple"

    def __init__(self, path: Optional[Path] = None, half_life_h: float = 72.0,
                 min_score: float = 0.05) -> None:
        self.path = Path(path) if path else None
        self.half_life_h = max(1.0, half_life_h)
        self.min_score = min_score
        self.items: List[MemoryItem] = []
        if self.path and self.path.exists():
            self._load()

    def _load(self) -> None:
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                self.items.append(MemoryItem.from_dict(json.loads(line)))
            except Exception:
                continue

    def _append(self, item: MemoryItem) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(item.to_dict(), ensure_ascii=False) + "\n")

    def compact(self) -> int:
        if not self.path:
            return 0
        lines = [json.dumps(i.to_dict(), ensure_ascii=False) for i in self.items]
        self.path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        return len(lines)

    def remember(self, text: str, namespace: str = "default",
                 tags: Optional[Sequence[str]] = None, importance: float = 0.5,
                 source: str = "user", dedup_threshold: float = 0.95,
                 **meta: Any) -> MemoryItem:
        text = (text or "").strip()
        if not text:
            raise ValueError("记忆内容为空")
        for item in self.items:
            if item.namespace == namespace and item.text == text:
                item.hits += 1
                item.last_hit = time.time()
                return item
        item = MemoryItem(
            id=f"mem_{int(time.time() * 1000)}_{len(self.items)}",
            text=text, namespace=namespace,
            tags=[str(t) for t in (tags or [])],
            importance=max(0.0, min(1.0, float(importance))),
            source=source, meta=meta,
        )
        self.items.append(item)
        self._append(item)
        return item

    def recall(self, query: str, k: int = 5, namespace: Optional[str] = None,
               tags: Optional[Sequence[str]] = None) -> List[MemoryItem]:
        q = set(_tokens(query))
        now = time.time()
        scored = []
        for item in self.items:
            if namespace is not None and item.namespace != namespace:
                continue
            if tags and not (set(tags) & set(item.tags)):
                continue
            toks = set(_tokens(item.text))
            overlap = len(q & toks) / max(1, len(q))
            recency = 0.5 ** (max(0.0, now - item.last_hit) / 3600.0 / self.half_life_h)
            score = 0.7 * overlap + 0.2 * recency + 0.1 * item.importance
            if score >= self.min_score:
                scored.append((score, item))
        scored.sort(key=lambda x: -x[0])
        hits = scored[:k]
        for _, item in hits:
            item.hits += 1
            item.last_hit = now
        return [i for _, i in hits]

    def search_text(self, query: str, k: int = 5) -> List[str]:
        return [i.text for i in self.recall(query, k)]

    def forget(self, memory_id: str) -> bool:
        for i, item in enumerate(self.items):
            if item.id == memory_id:
                del self.items[i]
                self.compact()
                return True
        return False

    def purge(self, namespace: str) -> int:
        removed = len([i for i in self.items if i.namespace == namespace])
        self.items = [i for i in self.items if i.namespace != namespace]
        self.compact()
        return removed

    def decay(self, floor: float = 0.05) -> int:
        return 0

    def items_page(self, limit: int = 50, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        pool = [i for i in self.items if namespace is None or i.namespace == namespace]
        pool.sort(key=lambda i: -i.last_hit)
        return [i.to_dict() for i in pool[:limit]]

    def stats(self) -> Dict[str, Any]:
        return {"backend": "simple", "count": len(self.items),
                "namespaces": sorted({i.namespace for i in self.items}),
                "avg_importance": round(sum(i.importance for i in self.items) / len(self.items), 3)
                if self.items else 0.0,
                "path": str(self.path) if self.path else None}

    def summary(self) -> str:
        if not self.items:
            return "（记忆库为空）"
        top = sorted(self.items, key=lambda i: (-i.importance, -i.last_hit))[:8]
        return "\n".join(f"- [{i.namespace}] {i.text}" for i in top)


class NullMemory:
    """关闭记忆：接口齐全但什么都不做。"""

    name = "off"

    def remember(self, *a: Any, **k: Any) -> MemoryItem:
        raise RuntimeError("记忆后端已关闭（设置 → 记忆 → 关闭后可重新启用）")

    def recall(self, *a: Any, **k: Any) -> List[MemoryItem]:
        return []

    def search_text(self, query: str, k: int = 5) -> List[str]:
        return []

    def forget(self, memory_id: str) -> bool:
        return False

    def purge(self, namespace: str) -> int:
        return 0

    def decay(self, floor: float = 0.05) -> int:
        return 0

    def compact(self) -> int:
        return 0

    def items_page(self, limit: int = 50, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        return []

    def stats(self) -> Dict[str, Any]:
        return {"backend": "off", "count": 0, "namespaces": [], "avg_importance": 0.0, "path": None}

    def summary(self) -> str:
        return "（记忆已关闭）"


def _as_backend(kind: str, path: Optional[Path]):
    if kind == "off":
        return NullMemory()
    if kind == "simple":
        return SimpleMemory(path)
    return QwenPawMemory(path)


class MemoryService:
    """运行时可在三种后端间切换，存储同路径保证切换不丢数据。"""

    def __init__(self, kind: str = "qwenpaw", path: Optional[Path] = None,
                 half_life_h: float = 72.0) -> None:
        self.kind = kind if kind in BACKENDS else "qwenpaw"
        self.path = Path(path) if path else None
        self.half_life_h = half_life_h
        self.impl = _as_backend(self.kind, self.path)

    def switch(self, kind: str) -> str:
        if kind not in BACKENDS:
            raise ValueError(f"未知记忆后端：{kind}（可选 {'/'.join(BACKENDS)}）")
        if kind == self.kind:
            return self.kind
        self.kind = kind
        self.impl = _as_backend(kind, self.path)
        return self.kind

    # ---------------- 代理接口 ----------------
    def remember(self, *a: Any, **k: Any):
        return self.impl.remember(*a, **k)

    def recall(self, *a: Any, **k: Any):
        return self.impl.recall(*a, **k)

    def search_text(self, *a: Any, **k: Any):
        return self.impl.search_text(*a, **k)

    def forget(self, memory_id: str) -> bool:
        return self.impl.forget(memory_id)

    def purge(self, namespace: str) -> int:
        return self.impl.purge(namespace)

    def decay(self, floor: float = 0.05) -> int:
        return self.impl.decay(floor)

    def compact(self) -> int:
        return self.impl.compact()

    def summary(self) -> str:
        return self.impl.summary()

    def items_page(self, limit: int = 50, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        impl = self.impl
        if hasattr(impl, "items_page"):
            return impl.items_page(limit, namespace)
        pool = [i for i in getattr(impl, "items", []) if namespace is None or i.namespace == namespace]
        pool.sort(key=lambda i: -i.last_hit)
        return [i.to_dict() for i in pool[:limit]]

    def stats(self) -> Dict[str, Any]:
        data = dict(self.impl.stats())
        data["backend"] = self.kind
        return data


__all__ = ["MemoryService", "SimpleMemory", "NullMemory", "BACKENDS", "QwenPawMemory"]
