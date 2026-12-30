"""A spawned worker imports the caller's own modules."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import zakuro as zk
from zakuro.worker import cli, runner

_SCRIPT = """
import zakuro as zk
from mymodule import double

with zk.Worker.spawn() as worker:
    print(zk.fn(double).to(worker.compute(verify=False))(21))
"""


def test_spawned_worker_imports_module_beside_the_script(tmp_path: Path) -> None:
    code = tmp_path / "code"
    elsewhere = tmp_path / "elsewhere"
    code.mkdir()
    elsewhere.mkdir()
    (code / "mymodule.py").write_text("def double(x):\n    return x * 2\n")
    (code / "main.py").write_text(_SCRIPT)
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}

    done = subprocess.run(
        [sys.executable, str(code / "main.py")],
        cwd=elsewhere,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().endswith("42")


def test_interactive_caller_passes_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", ["", *sys.path[1:]])

    assert runner._worker_env()[cli.IMPORT_PATH_ENV] == os.getcwd()


def test_spawn_import_path_is_appended(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setenv(cli.IMPORT_PATH_ENV, str(tmp_path))

    cli._add_spawn_import_path()

    assert sys.path[-1] == str(tmp_path)


def test_missing_adaptive_compute_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(vars(zk), "AdaptiveCompute", raising=False)

    with pytest.raises(AttributeError, match="not part of the public"):
        zk.AdaptiveCompute  # noqa: B018
