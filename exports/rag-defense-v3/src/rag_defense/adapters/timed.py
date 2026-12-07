"""Adapt one caller-owned policy or judge without choosing any default verdict."""
from ..types import ExecutionMode


class TimedAdapter:
    def __init__(self, method, callback, *, version, mode, token_bound=None,
                 score_kind=None):
        if method not in ("observe", "verify", "check") or not callable(callback) or not version:
            raise ValueError("explicit method, callback and version are required")
        self.mode = ExecutionMode(mode)
        if self.mode not in (ExecutionMode.LOCAL, ExecutionMode.EXTERNAL):
            raise ValueError("TimedAdapter requires a real execution mode")
        self.method = method
        self.callback = callback
        self.configured = True
        self.version = version
        self.token_bound = token_bound
        self.score_kind = score_kind

    def invoke_with_timeout(self, method, *args, timeout_seconds):
        if method != self.method:
            raise ValueError("unexpected adapter operation")
        return self.callback(*args, timeout_seconds=timeout_seconds)
