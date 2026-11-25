import shutil
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"
PRIVATE_FIXTURE_NOTE = ("{name} is a real Copilot Studio export that is not committed to the public repository; "
                        "copy it into tests/fixtures/ to run these tests (see tests/fixtures/README.md)")


def _require(name: str) -> Path:
    p = FIXTURES / name
    if not p.exists():
        pytest.skip(PRIVATE_FIXTURE_NOTE.format(name=name))
    return p


@pytest.fixture(scope="session")
def hpe_export() -> Path:
    return _require("hpe_hr_agent.zip")


@pytest.fixture(scope="session")
def it_export() -> Path:
    return _require("it_support_agent.zip")


@pytest.fixture(scope="session")
def hpe_blueprint(hpe_export):
    from copilot_sim.blueprint import load_blueprint
    return load_blueprint(hpe_export)


@pytest.fixture(scope="session")
def it_blueprint(it_export):
    from copilot_sim.blueprint import load_blueprint
    return load_blueprint(it_export)


@pytest.fixture
def hpe_workspace(tmp_path, hpe_export, monkeypatch) -> Path:
    monkeypatch.setenv("SIM_LLM_PROVIDER", "scripted")
    monkeypatch.delenv("SIM_MOCK_BASE_URL", raising=False)
    ws = tmp_path / "hpe"
    ws.mkdir()
    shutil.copy(hpe_export, ws / "export.zip")
    return ws


@pytest.fixture
def it_workspace(tmp_path, it_export, monkeypatch) -> Path:
    monkeypatch.setenv("SIM_LLM_PROVIDER", "scripted")
    monkeypatch.delenv("SIM_MOCK_BASE_URL", raising=False)
    ws = tmp_path / "it"
    ws.mkdir()
    shutil.copy(it_export, ws / "export.zip")
    return ws


@pytest.fixture
def hpe_runtime(hpe_workspace):
    from copilot_sim.runtime.factory import load_runtime
    return load_runtime(hpe_workspace, sleep_in_mocks=False)


@pytest.fixture
def it_runtime(it_workspace):
    from copilot_sim.runtime.factory import load_runtime
    return load_runtime(it_workspace, sleep_in_mocks=False)
