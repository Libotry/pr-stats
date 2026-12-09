"""Typed, safe-to-display failures; remote response bodies must never be messages."""
from __future__ import annotations


class StatsError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 3, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.retryable = retryable

    def issue(self, stage: str, **target: object) -> dict:
        return {"code": self.code, "message": str(self), "stage": stage,
                "retryable": self.retryable, **target}
