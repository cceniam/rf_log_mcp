"""Dataclass-based normalized domain model."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class RunMetadata:
    source_path: str
    source_name: str
    source_format: str
    generator: str
    generated: str | None
    generation_time: str | None
    rpa: bool | None
    schemaversion: int | None
    input_profile: str


@dataclass(slots=True)
class NodeRecord:
    id: str
    parent_id: str | None
    owner_test_id: str | None
    kind: str
    name: str
    longname: str | None
    status: str | None
    message: str | None
    keyword_type: str | None
    libname: str | None
    start_time: str | None
    end_time: str | None
    elapsed_ms: float | None
    tags: list[str] = field(default_factory=list)
    sequence: int = 0
    ref_uri: str = ""
    args: list[str] = field(default_factory=list)
    assign: list[str] = field(default_factory=list)
    flavor: str | None = None
    variables: list[str] = field(default_factory=list)
    values: list[str] = field(default_factory=list)
    phase: str = "SUITE"
    condition: str | None = None
    patterns: list[str] = field(default_factory=list)
    pattern_type: str | None = None
    variable_name: str | None = None
    variable_value: list[str] = field(default_factory=list)
    scope: str | None = None
    separator: str | None = None
    handled_failure: bool = False
    source: str | None = None
    line: int | None = None


@dataclass(slots=True)
class MessageRecord:
    id: str
    parent_id: str | None
    owner_test_id: str | None
    level: str
    message: str
    timestamp: str | None
    html: bool
    sequence: int
    ref_uri: str


@dataclass(slots=True)
class ErrorRecord:
    id: str
    level: str
    message: str
    timestamp: str | None
    ref_uri: str
    parent_id: str | None = "run"
    sequence: int = 0


@dataclass(slots=True)
class NormalizedRun:
    run_id: int | None
    content_hash: str
    metadata: RunMetadata
    statistics: dict[str, Any]
    nodes: list[NodeRecord]
    messages: list[MessageRecord]
    errors: list[ErrorRecord]

    @property
    def test_nodes(self) -> list[NodeRecord]:
        return [node for node in self.nodes if node.kind == "TEST"]

    @property
    def failed_tests(self) -> list[NodeRecord]:
        return [node for node in self.test_nodes if (node.status or "").upper() == "FAIL"]
