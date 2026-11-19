"""Errors the operator should see as a plain sentence."""


class RunnerError(Exception):
    """The run stopped because of a problem the operator can act on."""


class ReviewError(RunnerError):
    """Part of a findings document must be corrected. The rest can be kept.

    ``component_ids`` are the only components the model should resubmit.
    ``findings`` is the normalized document, including the components that already passed.
    """

    def __init__(self, message: str, component_ids: set[str], findings: dict | None = None):
        super().__init__(message)
        self.component_ids = set(component_ids)
        self.findings = findings
