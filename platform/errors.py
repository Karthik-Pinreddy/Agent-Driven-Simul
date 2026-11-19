"""Errors the operator should see as a plain sentence."""


class RunnerError(Exception):
    """The run stopped because of a problem the operator can act on."""


class SandboxError(RunnerError):
    """Docker could not complete a sandbox step."""
