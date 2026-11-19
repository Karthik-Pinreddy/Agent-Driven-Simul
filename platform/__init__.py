"""Temporary environments for human testing."""

import importlib.util
import sys
import sysconfig
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

__version__ = "0.2.0"

_stdlib_spec = importlib.util.spec_from_file_location(
	"_sandbox_stdlib_platform", Path(sysconfig.get_path("stdlib")) / "platform.py"
)
if _stdlib_spec is None or _stdlib_spec.loader is None:
	raise ImportError("The Python standard platform module could not be located.")
_stdlib_platform = importlib.util.module_from_spec(_stdlib_spec)
sys.modules[_stdlib_spec.name] = _stdlib_platform
_stdlib_spec.loader.exec_module(_stdlib_platform)


def __getattr__(name: str):
	return getattr(_stdlib_platform, name)
