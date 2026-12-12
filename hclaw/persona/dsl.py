"""人格 DSL —— 用一份纯文本定义 Agent 的身份、性格、权限、行为准则。

格式刻意做成 YAML 子集（无外部依赖），支持：
    标量      key: value
    列表      - item（可带 key: value 变成映射项）
    嵌套      key: 后换行缩进
    注释      # 开头或行尾
    多行      | 开头（保留换行），> 开头（折叠成空格）

示例见 persona/builtin/alo.persona
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

Scalar = Union[str, int, float, bool, None]


class PersonaSyntaxError(ValueError):
    pass


# --------------------------------------------------------------------------
# 极简 YAML 子集解析
# --------------------------------------------------------------------------
def _cast(value: str) -> Scalar:
    v = value.strip()
    if not v:
        return ""
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        return v[1:-1]
    low = v.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if low in ("null", "none", "~"):
        return None
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    if re.fullmatch(r"-?\d+\.\d+", v):
        return float(v)
    if v.startswith("[") and v.endswith("]"):
        inner = v[1:-1].strip()
        if not inner:
            return []
        return [_cast(x) for x in _split_flow(inner)]
    return v


def _split_flow(text: str) -> List[str]:
    items, buf, quote = [], "", None
    for ch in text:
        if quote:
            buf += ch
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            buf += ch
        elif ch == ",":
            items.append(buf)
            buf = ""
        else:
            buf += ch
    if buf.strip():
        items.append(buf)
    return items


def _strip_comment(line: str) -> str:
    out, quote = "", None
    for ch in line:
        if quote:
            out += ch
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            out += ch
        elif ch == "#":
            break
        else:
            out += ch
    return out.rstrip()


def parse(text: str) -> Dict[str, Any]:
    """解析 YAML 子集，返回嵌套字典。"""
    lines: List[tuple] = []
    raw_lines = text.splitlines()
    i = 0
    while i < len(raw_lines):
        raw = raw_lines[i]
        if not raw.strip() or raw.lstrip().startswith("#"):
            i += 1
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        body = _strip_comment(raw.strip())
        if not body:
            i += 1
            continue
        # 多行块
        m = re.match(r"^(?P<k>[^:]+):\s*[|>][-+]?$", body)
        if m:
            key = m.group("k").strip()
            block: List[str] = []
            i += 1
            while i < len(raw_lines):
                nxt = raw_lines[i]
                if nxt.strip() and (len(nxt) - len(nxt.lstrip(" "))) <= indent:
                    break
                block.append(nxt.strip())
                i += 1
            joined = "\n".join(block).strip() if "|" in body else " ".join(x for x in block if x).strip()
            lines.append((indent, key + ":", joined))
            continue
        lines.append((indent, body, ""))
        i += 1

    root: Dict[str, Any] = {}
    stack: List[tuple] = [(-1, root)]
    for indent, body, block_val in lines:
        while stack and indent <= stack[-1][0]:
            stack.pop()
        if not stack:
            raise PersonaSyntaxError(f"缩进异常：{body!r}")
        parent = stack[-1][1]
        if body.startswith("- "):
            if not isinstance(parent, list):
                raise PersonaSyntaxError(f"列表项必须挂在列表键下：{body!r}")
            item = body[2:].strip()
            if ":" in item and not item.startswith(("'", '"')):
                k, v = item.split(":", 1)
                d: Dict[str, Any] = {}
                if v.strip():
                    d[k.strip()] = _cast(v)
                else:
                    d[k.strip()] = {}
                parent.append(d)
                stack.append((indent, d))
            else:
                parent.append(_cast(item))
        else:
            if ":" not in body:
                raise PersonaSyntaxError(f"缺少冒号：{body!r}")
            key, val = body.split(":", 1)
            key = key.strip()
            val = val.strip()
            if isinstance(parent, dict):
                if val == "" and not block_val:
                    nxt_is_list = _next_is_list(lines, indent, body)
                    node: Union[Dict, List] = [] if nxt_is_list else {}
                    parent[key] = node
                    stack.append((indent, node))
                elif block_val:
                    parent[key] = block_val
                else:
                    parent[key] = _cast(val)
            else:
                raise PersonaSyntaxError(f"映射键不能写在列表项里：{body!r}")
    return root


def _next_is_list(lines: List[tuple], indent: int, body: str) -> bool:
    idx = [i for i, (ind, b, _) in enumerate(lines) if ind == indent and b == body]
    if not idx:
        return False
    for ind, b, _ in lines[idx[0] + 1:]:
        if ind > indent:
            return b.startswith("- ")
        return False
    return False


# --------------------------------------------------------------------------
# 人格模型
# --------------------------------------------------------------------------
@dataclass
class Persona:
    id: str
    name: str
    role: str = "assistant"
    description: str = ""
    traits: List[str] = field(default_factory=list)
    values: List[str] = field(default_factory=list)
    rules: List[str] = field(default_factory=list)
    permissions: List[str] = field(default_factory=list)
    deny: List[str] = field(default_factory=list)
    max_subagents: int = 4
    max_turns: int = 60
    read_roots: List[str] = field(default_factory=list)
    greeting: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def system_prompt(self) -> str:
        parts = [f"你是 {self.name}（{self.role}）。{self.description}".strip()]
        if self.traits:
            parts.append("性格：" + "、".join(self.traits))
        if self.values:
            parts.append("价值观：" + "、".join(self.values))
        if self.rules:
            parts.append("行为准则：\n" + "\n".join(f"- {r}" for r in self.rules))
        parts.append("始终使用简体中文回答，语气克制、结论先行。")
        return "\n".join(parts)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "role": self.role,
            "traits": self.traits, "permissions": self.permissions,
            "max_subagents": self.max_subagents, "max_turns": self.max_turns,
        }

    @classmethod
    def from_dict(cls, raw: Dict[str, Any], fallback_id: str = "alo") -> "Persona":
        ident = str(raw.get("id") or raw.get("name") or fallback_id).strip()
        return cls(
            id=ident,
            name=str(raw.get("name") or ident),
            role=str(raw.get("role") or "assistant"),
            description=str(raw.get("description") or ""),
            traits=list(raw.get("traits") or []),
            values=list(raw.get("values") or []),
            rules=[str(x) for x in (raw.get("rules") or [])],
            permissions=list(raw.get("permissions") or []),
            deny=list(raw.get("deny") or []),
            max_subagents=int(raw.get("max_subagents") or 4),
            max_turns=int(raw.get("max_turns") or 60),
            read_roots=list(raw.get("read_roots") or []),
            greeting=str(raw.get("greeting") or ""),
            raw=raw,
        )

    @classmethod
    def load(cls, path: Union[str, Path]) -> "Persona":
        p = Path(path)
        raw = parse(p.read_text(encoding="utf-8"))
        return cls.from_dict(raw, fallback_id=p.stem)


def _builtin_dir() -> Path:
    from ..paths import resource_path

    return resource_path("hclaw", "persona", "builtin")


def load_builtin(persona_id: str = "alo") -> Persona:
    p = _builtin_dir() / f"{persona_id}.persona"
    if not p.exists():
        return Persona(id="alo", name="阿罗", description="hclaw 默认人格")
    return Persona.load(p)


def list_builtin() -> List[str]:
    return sorted(p.stem for p in _builtin_dir().glob("*.persona"))
