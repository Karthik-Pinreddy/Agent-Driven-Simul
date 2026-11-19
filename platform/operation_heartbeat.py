"""Tell the portal that a long model call is still alive."""

import threading

from platform.errors import RunnerError


class OperationHeartbeat:
    """Refresh progress while a model request is blocked on the network.

    The portal marks an analysis interrupted when the project record stays
    quiet for several minutes. One model request is allowed to run almost
    that long, so silence during the request is not the same as a dead worker.
    """

    def __init__(self, notify, message: str, interval: float = 20.0):
        self._notify = notify
        self._message = message
        self._interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "OperationHeartbeat":
        if self._notify is None or self._interval <= 0:
            return self
        self._thread = threading.Thread(target=self._beat, name="model-heartbeat", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        return False

    def _beat(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self._notify(self._message)
            except RunnerError:
                return
