"""Guard against reintroducing retired Zakuro hub hostnames (zakuro#262).

Production lives at ``hub.zakuro-ai.com`` and staging at
``stg.hub.zakuro-ai.com`` / ``stg.api.zakuro-ai.com``; local defaults use
``localhost``. The retired legacy hosts are NXDOMAIN and must not reappear in
source code or documentation.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Built from parts so a repository-wide grep for the retired hostnames stays
# empty outside CHANGELOG.md history.
_RETIRED_PROD = "".join(("my", ".zakuro-ai.com"))
_RETIRED_STAGING = "".join(("stg", "-my", ".zakuro-ai.com"))
_RETIRED_HOST_RE = re.compile(
    "|".join(
        (
            "".join(("my", r"\.zakuro-ai")),
            "".join(("stg", "-my")),
        )
    ),
    re.IGNORECASE,
)

_SKIP_PARTS = frozenset({"__pycache__", ".git", ".venv"})
_SKIP_SUFFIXES = frozenset({".pyc", ".pyo", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".whl"})


def _iter_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    files: list[Path] = []
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        if any(part in _SKIP_PARTS for part in path.parts):
            continue
        if path.suffix.lower() in _SKIP_SUFFIXES:
            continue
        files.append(path)
    return files


def _scan_files(paths: list[Path]) -> list[str]:
    hits: list[str] = []
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if _RETIRED_HOST_RE.search(line):
                rel = path.relative_to(REPO_ROOT)
                hits.append(f"{rel}:{lineno}: {line.strip()}")
    return hits


def test_retired_host_pattern_catches_retired_hosts_and_allows_live_hosts() -> None:
    assert _RETIRED_HOST_RE.search(f"https://{_RETIRED_PROD}")
    assert _RETIRED_HOST_RE.search(f"https://{_RETIRED_STAGING}")
    for live in (
        "https://hub.zakuro-ai.com",
        "https://stg.hub.zakuro-ai.com",
        "https://stg.api.zakuro-ai.com",
        "http://localhost:9000",
    ):
        assert not _RETIRED_HOST_RE.search(live), f"false positive on live host {live!r}"


def test_no_retired_hosts_in_package_source() -> None:
    files = _iter_files(REPO_ROOT / "zakuro")
    assert files, f"no source files found under {REPO_ROOT / 'zakuro'}"
    hits = _scan_files(files)
    assert not hits, "retired host reference(s) in zakuro/:\n" + "\n".join(hits)


def test_no_retired_hosts_in_docs() -> None:
    docs_dir = REPO_ROOT / "docs"
    files = _iter_files(docs_dir)
    readme = REPO_ROOT / "README.md"
    if readme.is_file():
        files.append(readme)
    hits = _scan_files(files)
    assert not hits, "retired host reference(s) in docs/:\n" + "\n".join(hits)
