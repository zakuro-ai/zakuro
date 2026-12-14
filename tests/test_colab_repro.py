"""Tests for the Colab CLI reproduction script and curated notebooks."""

from __future__ import annotations

import ast
import importlib.util
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
REPRO_SCRIPT = REPO_ROOT / "examples" / "colab_repro.py"
NOTEBOOKS_DIR = REPO_ROOT / "notebooks"


def _load_repro_module():
    spec = importlib.util.spec_from_file_location("zakuro_colab_repro", REPRO_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_colab_repro_script_parses_and_exposes_cli() -> None:
    src = REPRO_SCRIPT.read_text(encoding="utf-8")
    ast.parse(src, filename=str(REPRO_SCRIPT))
    mod = _load_repro_module()
    args = mod.parse_args(["--suite", "quickstart", "--requests", "10", "--concurrency", "2"])
    assert args.suite == "quickstart"
    assert args.requests == 10
    assert args.concurrency == 2


def test_colab_repro_quickstart_suite_passes(tmp_path: Path) -> None:
    mod = _load_repro_module()
    out_json = tmp_path / "zakuro_repro.json"
    rc = mod.main(["--suite", "quickstart", "--output-json", str(out_json)])
    assert rc == 0
    report = json.loads(out_json.read_text(encoding="utf-8"))
    qs = report["quickstart"]
    assert qs["standalone"] is True
    assert qs["square_7"] == 49
    assert qs["counter_values"] == [11, 16]
    assert qs["memory_limit_refused"] is True


def test_curated_notebooks_are_valid_public_nbformat4() -> None:
    assert NOTEBOOKS_DIR.is_dir(), "notebooks/ directory must exist"
    notebooks = sorted(NOTEBOOKS_DIR.glob("*.ipynb"))
    assert [nb.name for nb in notebooks] == [
        "01_quickstart.ipynb",
        "02_workers_and_transports.ipynb",
        "03_quic_resilience.ipynb",
    ]
    for nb_path in notebooks:
        nb = json.loads(nb_path.read_text(encoding="utf-8"))
        assert nb["nbformat"] == 4
        cells = nb["cells"]
        assert cells, f"{nb_path.name} has no cells"
        has_visible_output = False
        for idx, cell in enumerate(cells):
            src = "".join(cell.get("source", []))
            assert "AdaptiveCompute" not in src, (
                f"{nb_path.name} cell {idx} references private AdaptiveCompute"
            )
            assert "zak_core_rs" not in src, (
                f"{nb_path.name} cell {idx} references private zak_core_rs"
            )
            if cell["cell_type"] == "code":
                ast.parse(src, filename=f"{nb_path.name}:cell-{idx}")
                outputs = cell.get("outputs", [])
                if outputs:
                    has_visible_output = True
                for out in outputs:
                    assert out.get("output_type") != "error", (
                        f"{nb_path.name} cell {idx} contains an error output"
                    )
                    text = "".join(out.get("text", []))
                    assert "Traceback (most recent call last):" not in text, (
                        f"{nb_path.name} cell {idx} output contains a traceback"
                    )
        assert has_visible_output, (
            f"{nb_path.name} should retain executed result traces in cell outputs"
        )
