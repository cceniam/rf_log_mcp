"""Declarative and deterministic diagnostic-rule loading."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class DiagnosticRule:
    rule_id: str
    priority: int
    patterns: tuple[re.Pattern[str], ...]
    match_mode: str
    classification: str
    family: str
    title: str
    confidence: float
    source: str

    def matches(self, text: str) -> bool:
        matches = [pattern.search(text) is not None for pattern in self.patterns]
        return all(matches) if self.match_mode == "all" else any(matches)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "priority": self.priority,
            "patterns": [pattern.pattern for pattern in self.patterns],
            "match": self.match_mode,
            "classification": self.classification,
            "family": self.family,
            "title": self.title,
            "confidence": self.confidence,
            "source": self.source,
        }


class RuleEngine:
    def __init__(self, rules: list[DiagnosticRule], versions: list[str]) -> None:
        self.rules = sorted(rules, key=lambda item: (-item.priority, item.rule_id))
        self.versions = versions

    def classify(self, text: str) -> dict[str, Any] | None:
        normalized = text.casefold()
        for rule in self.rules:
            if rule.matches(normalized):
                return {
                    "rule_id": rule.rule_id,
                    "classification": rule.classification,
                    "family": rule.family,
                    "title": rule.title,
                    "confidence": rule.confidence,
                    "source": rule.source,
                }
        return None

    def catalog(self) -> dict[str, Any]:
        return {
            "versions": self.versions,
            "rule_count": len(self.rules),
            "rules": [rule.to_dict() for rule in self.rules],
        }


def _load_rule_file(path: Path, *, source: str) -> tuple[str, list[DiagnosticRule]]:
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    rules: list[DiagnosticRule] = []
    for item in raw.get("rules", []):
        patterns = tuple(
            re.compile(pattern, re.IGNORECASE)
            for pattern in item.get("patterns", [])
        )
        if not patterns:
            continue
        rules.append(
            DiagnosticRule(
                rule_id=str(item["id"]),
                priority=int(item.get("priority", 0)),
                patterns=patterns,
                match_mode=str(item.get("match", "any")).casefold(),
                classification=str(item["classification"]),
                family=str(item.get("family") or item["classification"]),
                title=str(item.get("title") or item["classification"]),
                confidence=float(item.get("confidence", 0.75)),
                source=source,
            )
        )
    return str(raw.get("version", "unknown")), rules


@lru_cache(maxsize=8)
def load_rule_engine(external_paths: str | None = None) -> RuleEngine:
    bundled = Path(str(files("rf_log_mcp.rules").joinpath("default.json")))
    version, rules = _load_rule_file(bundled, source="bundled")
    versions = [f"bundled:{version}"]
    configured = external_paths
    if configured is None:
        configured = os.getenv("RF_LOG_MCP_RULES", "")
    for raw_path in filter(None, (value.strip() for value in configured.split(os.pathsep))):
        path = Path(raw_path).expanduser().resolve()
        external_version, external_rules = _load_rule_file(
            path,
            source=str(path),
        )
        versions.append(f"{path.name}:{external_version}")
        rules.extend(external_rules)
    return RuleEngine(rules, versions)
