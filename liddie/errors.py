"""Error type raised by the Liddie client."""

from __future__ import annotations

from typing import Any


class LiddieError(Exception):
    """An API, network or validation error.

    Attributes:
        status: HTTP status, when the API answered.
        code: Machine-readable error code, when the API sent one.
        body: Parsed response body, when there was one.
    """

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None, body: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.body = body
