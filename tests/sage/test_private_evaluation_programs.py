"""Server programs without the vector extension fail on the hosted runner."""

from pathlib import Path

import pytest

from tests.helpers import private_evaluation


@pytest.mark.parametrize("hosted", [True, False])
@pytest.mark.parametrize("absent", ["vector", "pgstattuple", None])
def test_missing_extensions_are_not_skipped_when_hosted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hosted: bool, absent: str | None
) -> None:
    extension = tmp_path / "extension"
    extension.mkdir()
    for name in {"vector", "pgstattuple"} - {absent}:
        (extension / f"{name}.control").touch()
    config = tmp_path / "pg_config"
    config.write_text(f"#!/bin/sh\necho '{tmp_path}'\n")
    config.chmod(0o755)
    monkeypatch.setattr(private_evaluation, "postgres_bin", lambda: tmp_path)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    if hosted:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
    if absent is None:
        assert private_evaluation.vector_postgres_bin() == tmp_path
        return
    # Catch both: an escaping skip would mark this test skipped, not failed.
    with pytest.raises((pytest.fail.Exception, pytest.skip.Exception), match=absent) as caught:
        private_evaluation.vector_postgres_bin()
    assert caught.type is (pytest.fail.Exception if hosted else pytest.skip.Exception)
