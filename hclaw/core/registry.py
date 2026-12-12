"""注册表：Agent 规格 + 技能库。

技能库刻意做"分层 + 分层淘汰"，因为技能通胀（越装越卡）的根因是：
全部技能一次性塞进上下文。这里用三级分层控制注入面：

    core     常驻注入（≤ 12 个）
    domain   按关键词/意图检索命中才注入
    archive  仅按显式调用（/skill <name>）加载

SKILL.md 采用 front matter：
    ---
    name: 文件整理
    description: 按规则重命名与归档下载目录
    tier: domain
    tags: [文件, 归档]
    permissions: [fs.read, fs.write]
    ---
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

from ..persona.dsl import parse


@dataclass
class Skill:
    name: str
    description: str = ""
    tier: str = "domain"          # core | domain | archive
    tags: List[str] = field(default_factory=list)
    permissions: List[str] = field(default_factory=list)
    path: Optional[Path] = None
    body: str = ""

    @property
    def slug(self) -> str:
        return re.sub(r"\s+", "-", self.name.strip())

    def to_dict(self) -> Dict:
        return {"name": self.name, "tier": self.tier, "tags": self.tags,
                "description": self.description,
                "path": str(self.path) if self.path else None}


_FM = re.compile(r"^\ufeff?---\s*\n(.*?)\n---\s*\n?(.*)$", re.S)


def parse_skill_md(text: str, path: Optional[Path] = None, fallback: str = "untitled") -> Skill:
    m = _FM.match(text)
    if not m:
        return Skill(name=fallback, body=text.strip(), path=path, tier="archive")
    meta = parse(m.group(1))
    body = m.group(2).strip()
    return Skill(
        name=str(meta.get("name") or fallback),
        description=str(meta.get("description") or ""),
        tier=str(meta.get("tier") or "domain"),
        tags=[str(t) for t in (meta.get("tags") or [])],
        permissions=[str(p) for p in (meta.get("permissions") or [])],
        path=path,
        body=body,
    )


class SkillRegistry:
    def __init__(self, root: Optional[Path] = None) -> None:
        self.root = Path(root) if root else None
        self.skills: Dict[str, Skill] = {}

    def scan(self, root: Optional[Path] = None) -> int:
        root = Path(root) if root else self.root
        if not root or not root.exists():
            return 0
        count = 0
        for md in sorted(root.rglob("SKILL.md")):
            try:
                skill = parse_skill_md(md.read_text(encoding="utf-8"), md, md.parent.name)
            except Exception:
                continue
            self.skills[skill.name] = skill
            count += 1
        return count

    def add(self, skill: Skill) -> None:
        self.skills[skill.name] = skill

    def get(self, name: str) -> Optional[Skill]:
        return self.skills.get(name)

    def by_tier(self, tier: str) -> List[Skill]:
        return [s for s in self.skills.values() if s.tier == tier]

    def match(self, query: str, limit: int = 5) -> List[Skill]:
        """轻量意图匹配：标签/名称/描述的关键词命中打分。"""
        q = query.lower()
        hits: List[tuple] = []
        for s in self.skills.values():
            score = 0
            if s.name.lower() in q:
                score += 5
            for tag in s.tags:
                if tag.lower() in q:
                    score += 3
            for tok in re.split(r"\s+|[，,。:：]", s.description.lower()):
                if len(tok) >= 2 and tok in q:
                    score += 1
            if score:
                hits.append((score, s))
        hits.sort(key=lambda x: -x[0])
        return [s for _, s in hits[:limit]]

    def prompt_index(self, budget: int = 12) -> str:
        """分层注入：core 全量 + domain 名称清单。"""
        core = self.by_tier("core")
        domain = self.by_tier("domain")
        lines = ["【常驻技能】"]
        lines += [f"- {s.name}：{s.description}" for s in core[:budget]]
        if domain:
            lines.append("【按需技能（命中关键词后加载全文）】")
            lines.append("、".join(s.name for s in domain[:budget]))
        return "\n".join(lines)


@dataclass
class AgentSpec:
    id: str
    persona: str
    runtime: str = "local"
    parent: Optional[str] = None


class AgentRegistry:
    """运行期 Agent 名册（含父子关系，配额与回收都靠它）。"""

    def __init__(self, skills: Optional[SkillRegistry] = None) -> None:
        self.agents: Dict[str, AgentSpec] = {}
        self.skills = skills or SkillRegistry()

    def register(self, spec: AgentSpec) -> None:
        self.agents[spec.id] = spec

    def unregister(self, agent_id: str) -> None:
        self.agents.pop(agent_id, None)

    def children_of(self, agent_id: str) -> List[AgentSpec]:
        return [a for a in self.agents.values() if a.parent == agent_id]

    def count(self, parent: Optional[str] = None) -> int:
        if parent is None:
            return len(self.agents)
        return len(self.children_of(parent))
