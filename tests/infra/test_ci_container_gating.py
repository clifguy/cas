"""Every file an image contains reaches pull-request coverage.

On a pull request, CI builds the container images only when the image recipe
changes. That recipe filter is checked here against the Dockerfiles themselves:
every single file they copy must trip it, so adding a ``COPY`` of a new file
cannot silently take that file out of pull-request coverage. The directories
copied whole (application source) are the deliberate exception and are named
below.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Final

import yaml

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR: Final[Path] = REPO_ROOT / ".github" / "workflows"
CI_WORKFLOW: Final[Path] = WORKFLOWS_DIR / "ci.yml"
DOCKERFILES: Final[tuple[Path, ...]] = (REPO_ROOT / "Dockerfile", REPO_ROOT / "Dockerfile.bff")
# Directories the Dockerfiles copy whole. Application source changes on almost
# every pull request; building for each of them is the cost this gating removes,
# and the default-branch push covers them before any deploy.
_CODE_DIRECTORIES: Final[frozenset[str]] = frozenset(
    {
        "sage/",
        "app/",
        "app/backend/",
        "scripts/private_evaluation/",
        "scripts/retrieval_evaluation/",
    }
)

# Recipe files that are not COPY sources but decide what the image contains.
_RECIPE_FILES: Final[tuple[str, ...]] = (
    "Dockerfile",
    "Dockerfile.bff",
    ".dockerignore",
    "Dockerfile.bff.dockerignore",
    "pyproject.toml",
    "uv.lock",
    ".github/workflows/build-images.yml",
)


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a paths-filter glob: ``**`` spans directories, ``*`` does not."""
    out: list[str] = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            out.append(".*")
            index += 2
        elif pattern[index] == "*":
            out.append("[^/]*")
            index += 1
        else:
            out.append(re.escape(pattern[index]))
            index += 1
    return re.compile("".join(out))


def _filters() -> dict[str, list[str]]:
    jobs = _load(CI_WORKFLOW).get("jobs") or {}
    steps = (jobs.get("paths-filter") or {}).get("steps") or []
    for step in steps:
        if "dorny/paths-filter" in str(step.get("uses") or ""):
            return yaml.safe_load(step["with"]["filters"]) or {}
    raise AssertionError("the paths-filter job has no dorny/paths-filter step")


def _covered(path: str, globs: list[str]) -> bool:
    return any(_glob_to_regex(glob).fullmatch(path) for glob in globs)


def _copy_sources(dockerfile: Path) -> list[str]:
    """The build-context sources of every ``COPY`` or ``ADD`` that is not ``--from``.

    Continuation lines are joined first, so a multi-line instruction is read
    whole. The JSON (exec) form is refused rather than half-parsed: a source the
    parser cannot read is a source the filter coverage check cannot see.
    """
    text = re.sub(r"\\\n", " ", dockerfile.read_text(encoding="utf-8"))
    sources: list[str] = []
    for line in text.splitlines():
        tokens = line.split()
        if not tokens or tokens[0].upper() not in ("COPY", "ADD"):
            continue
        flags = [token for token in tokens[1:] if token.startswith("--")]
        args = [token for token in tokens[1:] if not token.startswith("--")]
        if any(flag.startswith("--from") for flag in flags):
            continue
        assert args and not args[0].startswith("["), (
            f"{dockerfile.name}: cannot read the sources of {line.strip()!r}"
        )
        sources.extend(args[:-1])
    return sources


def test_every_copied_file_and_recipe_input_trips_the_image_filter() -> None:
    """A file the image contains, or is built from, reaches pull-request coverage."""
    globs = _filters().get("image") or []
    assert globs, "the paths-filter step declares no `image` filter"

    uncovered: list[str] = []
    seen_directories: set[str] = set()
    for dockerfile in DOCKERFILES:
        for source in _copy_sources(dockerfile):
            if source.endswith("/"):
                assert source in _CODE_DIRECTORIES, (
                    f"{dockerfile.name} copies the directory {source}, which is neither "
                    "covered by the image filter nor named as application source"
                )
                seen_directories.add(source)
                continue
            if not _covered(source, globs):
                uncovered.append(f"{dockerfile.name}: {source}")
    for recipe in _RECIPE_FILES:
        if not _covered(recipe, globs):
            uncovered.append(recipe)

    assert not uncovered, f"these image inputs never trip the image filter: {uncovered}"
    assert seen_directories == _CODE_DIRECTORIES, (
        f"the directory exemption names {sorted(_CODE_DIRECTORIES - seen_directories)}, "
        "which no Dockerfile copies any longer; drop it rather than leave a stale exemption"
    )


# ---------------------------------------------------------------------------
# Controls for the helpers above
# ---------------------------------------------------------------------------


def test_glob_translation_control() -> None:
    assert _covered("docs/fs/sage/a.json", ["docs/fs/**"])
    assert _covered("Dockerfile.bff", ["Dockerfile*"])
    assert not _covered("deploy/x/Dockerfile", ["Dockerfile*"])
    assert not _covered("sage/x.py", ["sage/*.json"])


def test_copy_source_parser_control(tmp_path: Path) -> None:
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "FROM x AS a\n"
        "COPY --from=uv /uv /bin/uv\n"
        "COPY --chown=a:a pyproject.toml uv.lock ./\n"
        "COPY sage/ ./sage/\n"
        "COPY deploy/a.yaml \\\n"
        "     deploy/b.yaml /opt/\n"
        "ADD docs/x.json /opt/x.json\n",
        encoding="utf-8",
    )
    assert _copy_sources(dockerfile) == [
        "pyproject.toml",
        "uv.lock",
        "sage/",
        "deploy/a.yaml",
        "deploy/b.yaml",
        "docs/x.json",
    ]


def test_copy_source_parser_refuses_the_exec_form(tmp_path: Path) -> None:
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text('COPY ["a.json", "/opt/a.json"]\n', encoding="utf-8")
    try:
        _copy_sources(dockerfile)
    except AssertionError:
        return
    raise AssertionError("the parser half-read an exec-form COPY instead of refusing it")
