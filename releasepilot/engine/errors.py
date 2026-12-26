"""Typed failures with stable codes. Messages may change; codes do not."""


class EngineError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class ConfigError(EngineError):
    """A target profile or scenario contract cannot be trusted as written."""


class PolicyError(EngineError):
    """A destination or operation is outside what the profile permits."""


class Refused(EngineError):
    """A state-changing request was refused. Nothing was written to the target."""


class PreconditionFailed(Refused):
    """The target no longer matches what was approved."""
