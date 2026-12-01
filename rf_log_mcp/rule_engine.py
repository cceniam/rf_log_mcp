"""Declarative and deterministic diagnostic-rule loading."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import Any

from rf_log_mcp.errors import InvalidRuleConfigError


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
        self._catalog: dict[str, Any] = {
            "versions": list(self.versions),
            "rule_count": len(self.rules),
            "rules": [rule.to_dict() for rule in self.rules],
        }
        self.signature = hashlib.sha1(
            json.dumps(self._catalog, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:12]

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
            "versions": list(self._catalog["versions"]),
            "rule_count": self._catalog["rule_count"],
            "rules": [dict(rule) for rule in self._catalog["rules"]],
        }


def _parse_rules_payload(raw: Any, *, source: str) -> tuple[str, list[DiagnosticRule]]:
    if not isinstance(raw, dict):
        raise InvalidRuleConfigError(f"Rule file '{source}' must contain a JSON object.")
    raw_rules = raw.get("rules", [])
    if not isinstance(raw_rules, list):
        raise InvalidRuleConfigError(f"Rule file '{source}' must declare 'rules' as a list.")
    rules: list[DiagnosticRule] = []
    for index, item in enumerate(raw_rules):
        if not isinstance(item, dict):
            raise InvalidRuleConfigError(
                f"Rule entry #{index} in '{source}' must be a JSON object."
            )
        if "id" not in item or "classification" not in item:
            raise InvalidRuleConfigError(
                f"Rule entry #{index} in '{source}' requires 'id' and 'classification'."
            )
        raw_patterns = item.get("patterns", [])
        if not isinstance(raw_patterns, list):
            raise InvalidRuleConfigError(
                f"Rule '{item['id']}' in '{source}' must declare 'patterns' as a list."
            )
        compiled: list[re.Pattern[str]] = []
        for pattern in raw_patterns:
            try:
                compiled.append(re.compile(str(pattern), re.IGNORECASE))
            except re.error as exc:
                raise InvalidRuleConfigError(
                    f"Rule '{item['id']}' in '{source}' has invalid regex '{pattern}': {exc}"
                ) from exc
        if not compiled:
            continue
        try:
            priority = int(item.get("priority", 0))
            confidence = float(item.get("confidence", 0.75))
        except (TypeError, ValueError) as exc:
            raise InvalidRuleConfigError(
                f"Rule '{item['id']}' in '{source}' has invalid numeric metadata: {exc}"
            ) from exc
        rules.append(
            DiagnosticRule(
                rule_id=str(item["id"]),
                priority=priority,
                patterns=tuple(compiled),
                match_mode=str(item.get("match", "any")).casefold(),
                classification=str(item["classification"]),
                family=str(item.get("family") or item["classification"]),
                title=str(item.get("title") or item["classification"]),
                confidence=confidence,
                source=source,
            )
        )
    return str(raw.get("version", "unknown")), rules


def _load_rule_file(path: Path, *, source: str) -> tuple[str, list[DiagnosticRule]]:
    try:
        content = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise InvalidRuleConfigError(
            f"Unable to read rule file '{source}' as UTF-8: {exc}"
        ) from exc
    try:
        raw = json.loads(content)
    except json.JSONDecodeError as exc:
        raise InvalidRuleConfigError(f"Invalid JSON in rule file '{source}': {exc}") from exc
    return _parse_rules_payload(raw, source=source)


@lru_cache(maxsize=8)
def _load_rule_engine_cached(
    file_entries: tuple[tuple[str, int, int], ...],
) -> RuleEngine:
    bundled_text = (
        files("rf_log_mcp.rules").joinpath("default.json").read_text(encoding="utf-8-sig")
    )
    version, rules = _parse_rules_payload(json.loads(bundled_text), source="bundled")
    versions = [f"bundled:{version}"]
    for path_str, _mtime_ns, _size in file_entries:
        path = Path(path_str)
        external_version, external_rules = _load_rule_file(path, source=str(path))
        versions.append(f"{path.name}:{external_version}")
        rules.extend(external_rules)
    return RuleEngine(rules, versions)


def load_rule_engine(external_paths: str | None = None) -> RuleEngine:
    configured = os.getenv("RF_LOG_MCP_RULES", "") if external_paths is None else external_paths
    entries: list[tuple[str, int, int]] = []
    for raw_path in filter(None, (value.strip() for value in configured.split(os.pathsep))):
        path = Path(raw_path).expanduser().resolve()
        try:
            stat = path.stat()
        except OSError as exc:
            raise InvalidRuleConfigError(
                f"Rule file '{path}' does not exist or is unreadable."
            ) from exc
        entries.append((str(path), stat.st_mtime_ns, stat.st_size))
    return _load_rule_engine_cached(tuple(entries))
