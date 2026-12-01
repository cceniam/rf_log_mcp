"""Application errors with stable codes."""

from __future__ import annotations


class RfLogMcpError(Exception):
    """Base error with a stable code for MCP responses."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class InvalidFileTypeError(RfLogMcpError):
    def __init__(self, message: str = "Only .xml files are supported.") -> None:
        super().__init__("INVALID_FILE_TYPE", message)


class InvalidXmlError(RfLogMcpError):
    def __init__(
        self,
        message: str = "Input file is not a valid Robot Framework XML result.",
    ) -> None:
        super().__init__("INVALID_XML", message)


class InvalidJsonError(RfLogMcpError):
    def __init__(
        self,
        message: str = "Input file is not a valid Robot Framework JSON result.",
    ) -> None:
        super().__init__("INVALID_JSON", message)


class IncompleteResultError(RfLogMcpError):
    def __init__(
        self,
        message: str = "Input result is incomplete or is still being written.",
    ) -> None:
        super().__init__("INCOMPLETE_RESULT", message)


class IncompatibleDatabaseError(RfLogMcpError):
    def __init__(self) -> None:
        super().__init__(
            "INCOMPATIBLE_DATABASE",
            "Database uses an obsolete rf-log-mcp schema. Move it aside and rebuild the index.",
        )


class UnsupportedInputVersionError(RfLogMcpError):
    def __init__(self, message: str) -> None:
        super().__init__("UNSUPPORTED_INPUT_VERSION", message)


class RunNotFoundError(RfLogMcpError):
    def __init__(self, run_id: str) -> None:
        super().__init__("RUN_NOT_FOUND", f"Run '{run_id}' does not exist.")


class InvalidViewError(RfLogMcpError):
    def __init__(self, view: str) -> None:
        super().__init__("INVALID_VIEW", f"View '{view}' is not supported.")


class InvalidCursorError(RfLogMcpError):
    def __init__(self, message: str = "Cursor is invalid.") -> None:
        super().__init__("INVALID_CURSOR", message)


class TestNotFoundError(RfLogMcpError):
    def __init__(self, test_id: str) -> None:
        super().__init__("TEST_NOT_FOUND", f"Test '{test_id}' does not exist.")


class NodeNotFoundError(RfLogMcpError):
    def __init__(self, node_id: str) -> None:
        super().__init__("NODE_NOT_FOUND", f"Node '{node_id}' does not exist.")


class MissingSelectorError(RfLogMcpError):
    def __init__(self) -> None:
        super().__init__("MISSING_SELECTOR", "This view requires a selector.")


class NodeOutsideTestError(RfLogMcpError):
    def __init__(self, node_id: str) -> None:
        super().__init__(
            "NODE_OUTSIDE_TEST",
            f"Node '{node_id}' does not belong to a test and cannot be used for this view.",
        )


class InvalidProjectionError(RfLogMcpError):
    def __init__(self, projection: str) -> None:
        super().__init__("INVALID_PROJECTION", f"Projection '{projection}' is not supported.")


class InvalidQueryError(RfLogMcpError):
    def __init__(self, message: str = "Query must not be empty.") -> None:
        super().__init__("INVALID_QUERY", message)


class ExperienceNotFoundError(RfLogMcpError):
    def __init__(self, experience_id: str) -> None:
        super().__init__(
            "EXPERIENCE_NOT_FOUND",
            f"Experience '{experience_id}' does not exist.",
        )


class IncidentNotFoundError(RfLogMcpError):
    def __init__(self, incident_id: str) -> None:
        super().__init__(
            "INCIDENT_NOT_FOUND",
            f"Incident '{incident_id}' does not exist.",
        )


class FailureGroupNotFoundError(RfLogMcpError):
    def __init__(self, group_id: str) -> None:
        super().__init__(
            "FAILURE_GROUP_NOT_FOUND",
            f"Failure group '{group_id}' does not exist.",
        )


class InvalidRuleConfigError(RfLogMcpError):
    def __init__(self, message: str) -> None:
        super().__init__("INVALID_RULE_CONFIG", message)
