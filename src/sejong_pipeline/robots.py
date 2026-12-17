"""robots.txt 해석 (RFC 9309 + `*`/`$` 와일드카드, `Crawl-delay`).

표준 라이브러리 `urllib.robotparser`는 `/*mode=download` 같은 와일드카드를 처리하지 못해 직접
구현한다. 규칙 선택: 가장 구체적인(긴) User-agent 그룹, 그 안에서 가장 긴 패턴, 같으면 Allow.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


def _pattern_regex(pattern: str) -> re.Pattern[str]:
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    regex = ".*".join(re.escape(part) for part in body.split("*"))
    return re.compile(regex + ("$" if anchored else ""))


@dataclass
class _Group:
    agents: list[str] = field(default_factory=list)
    rules: list[tuple[bool, str]] = field(default_factory=list)  # (allow, pattern)
    crawl_delay: float | None = None


@dataclass
class RobotsRules:
    rules: list[tuple[bool, str]]
    crawl_delay: float | None = None

    @classmethod
    def allow_all(cls) -> RobotsRules:
        return cls(rules=[])

    @classmethod
    def disallow_all(cls) -> RobotsRules:
        return cls(rules=[(False, "/")])

    @classmethod
    def parse(cls, text: str, user_agent: str) -> RobotsRules:
        groups: list[_Group] = []
        current: _Group | None = None
        last_was_agent = False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, value = (s.strip() for s in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                if current is None or not last_was_agent:
                    current = _Group()
                    groups.append(current)
                current.agents.append(value.lower())
                last_was_agent = True
                continue
            last_was_agent = False
            if current is None:
                continue
            if key in ("allow", "disallow") and value:
                current.rules.append((key == "allow", value))
            elif key == "crawl-delay":
                try:
                    current.crawl_delay = float(value)
                except ValueError:
                    pass

        token = user_agent.split("/", 1)[0].strip().lower()
        best: _Group | None = None
        best_len = -1
        for g in groups:
            for a in g.agents:
                if a == "*":
                    score = 0
                elif a and a in token:
                    score = len(a)
                else:
                    continue
                if score > best_len:
                    best, best_len = g, score
        if best is None:
            return cls.allow_all()
        # 같은 이름의 그룹이 여러 개면 규칙을 합친다
        name = "*" if best_len == 0 else next(a for a in best.agents if a and a in token)
        merged = [r for g in groups if name in g.agents for r in g.rules]
        return cls(rules=merged, crawl_delay=best.crawl_delay)

    def can_fetch(self, path_and_query: str) -> bool:
        if not path_and_query.startswith("/"):
            path_and_query = "/" + path_and_query
        verdict: tuple[int, bool] | None = None
        for allow, pattern in self.rules:
            if _pattern_regex(pattern).match(path_and_query):
                cand = (len(pattern), allow)
                if verdict is None or cand > verdict:
                    verdict = cand
        return True if verdict is None else verdict[1]
