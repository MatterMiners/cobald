import time
import sys
import subprocess
from tempfile import NamedTemporaryFile

import pytest
import yaml

from cobald.daemon.core import main


def test_daemon_cli():
    with NamedTemporaryFile(suffix=".yaml") as config:
        with open(config.name, "w") as write_stream:
            write_stream.write("""
                pipeline:
                    - !LinearController
                        low_utilisation: 0.9
                        high_allocation: 1.1
                    - __type__: 'cobald_tests.mock.pool.MockPool'
                """)
        start_time = time.monotonic()
        subprocess.check_call(
            [sys.executable, "-m", "cobald.daemon", config.name, "--timeout", "0.5"],
            timeout=10.0,  # GH Action may run the process very slowly
        )
        duration = time.monotonic() - start_time
        assert duration >= 0.5, "daemon ran shorter than expected"


@pytest.mark.parametrize(
    "name, content, problem",
    [
        ("bad.yml", "pipeline:\n  - !UnknownPool {}", "!UnknownPool"),
        ("bad.yaml", "pipeline:\n  - }", "expected"),
    ],
)
def test_cli_yaml_error(tmp_path, name, content, problem):
    config = tmp_path / name
    config.write_text(content)
    result = subprocess.run(
        [sys.executable, "-m", "cobald.daemon", str(config), "--log-target", "stdout"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert f"Failed to load {config}" in result.stdout
    assert "line 2, column 5" in result.stdout
    assert problem in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


def test_cli_unrelated_yaml_error(monkeypatch):
    def run(**kwargs):
        yaml.safe_load("other: [")

    monkeypatch.setattr(sys, "argv", ["cobald", "config.yaml"])
    monkeypatch.setattr(main, "run", run)
    with pytest.raises(yaml.YAMLError):
        main.cli_run()
