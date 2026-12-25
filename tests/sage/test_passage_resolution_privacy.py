"""Exercise the public command boundary with invented evidence only."""

import errno
import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import evaluate_passage_resolution as ev


def command(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "scripts.evaluate_passage_resolution", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_synthetic_needs_no_connection_or_model() -> None:
    result = command("synthetic")
    assert result.returncode == 0
    scores = json.loads(result.stdout)
    assert [scores[a]["all"]["mrr"] for a in ev.ARMS] == pytest.approx(
        [0.3185144331, 0.3502528336, 0.3183684371]
    )
    assert set(scores) == set(ev.ARMS)
    assert not result.stderr


def test_failed_command_is_opaque(tmp_path: Path) -> None:
    marker = "invented-sensitive-token"
    bad = command("private", str(tmp_path / marker), str(tmp_path))
    assert bad.returncode != 0
    assert marker not in bad.stdout + bad.stderr
    assert not bad.stdout


def test_approval_is_immutable(tmp_path: Path) -> None:
    output = tmp_path / "approval"
    output.write_text("first")
    with pytest.raises(FileExistsError):
        ev.approve_queries(ev.FIXTURE, output, "second")
    assert output.read_text() == "first"


def test_no_free_form_report(tmp_path: Path) -> None:
    source = tmp_path / "secret"
    source.write_text("[]")
    assert source.is_file()
    output = tmp_path / "public"
    result = command("report", str(source), "--out", str(output))
    assert result.returncode == 2 and "Expected synthetic" in result.stderr and not output.exists()
    assert str(source) not in result.stderr


def test_public_method_requires_review_and_has_fixed_vocabulary() -> None:
    assert command("export-method").returncode
    permitted = command("export-method", "--owner-reviewed")
    assert json.loads(permitted.stdout) == {
        "arms": ["baseline", "small", "two_level"],
        "metrics": ["mrr", "top1", "recall10"],
    }
    assert not permitted.stderr
    assert command("export-method", "--owner-reviewed", "invented-sensitive-token").returncode


@pytest.mark.parametrize(
    "kind",
    [
        "checkout",
        "linked",
        "redirect",
        "occupied",
        "shared",
        "same",
        "nested",
        "bare",
        "input-link",
    ],
)
def test_private_roots(tmp_path: Path, kind: str) -> None:
    from scripts.passage_resolution_private import roots

    base = tmp_path.resolve()
    source = base / "source"
    parent = base / "parent"
    out = parent / "out"
    source.mkdir(mode=0o700)
    parent.mkdir(mode=0o700)
    out.mkdir(mode=0o700)
    assert roots(source, out) == (source, out)
    if kind == "checkout":
        (parent / ".git").mkdir()
    elif kind == "linked":
        (parent / ".git").write_text("gitdir: elsewhere")
    elif kind == "bare":
        (parent / "HEAD").touch()
        (parent / "objects").mkdir()
        (parent / "refs").mkdir()
    elif kind == "redirect":
        (base / "via").symlink_to(parent)
        out = base / "via" / "out"
    elif kind == "occupied":
        (out / "cache").symlink_to(source / "missing")
    elif kind == "shared":
        out.chmod(0o755)
    elif kind == "same":
        out = source
    elif kind == "nested":
        out = source / "out"
        out.mkdir(mode=0o700)
    elif kind == "input-link":
        (base / "via").symlink_to(source)
        source = base / "via"
    with pytest.raises(ValueError):
        roots(source, out)


def test_bad_settings_are_private(tmp_path: Path) -> None:
    source = tmp_path.resolve() / "in"
    output = tmp_path.resolve() / "out"
    source.mkdir(mode=0o700)
    output.mkdir(mode=0o700)
    marker = "invented-sensitive-token"
    (source / "settings.json").write_text(json.dumps({"scratch_dsn": marker}))
    result = command("private", str(source), str(output))
    assert result.returncode == 1 and result.stderr == ""
    assert not result.stdout and marker not in result.stderr
    assert not (output / "run" / "results.json").exists()
    assert "unexpected settings" in (output / "run" / "diagnostics.log").read_text()


@pytest.mark.parametrize(
    "invalid",
    [
        "missing",
        "changed",
        "mixed",
        "linked",
        "duplicate",
        "states",
        "scratch",
        "implicit",
        "service",
        "mixed-id",
        "negative",
        "invalid-split",
        "time",
        "naive",
        "offset",
        "reviewer",
    ],
)
def test_reject_before_opening_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: str
) -> None:
    from scripts.passage_resolution_private import prepare

    src = tmp_path / "in"
    src.mkdir()
    settings = {
        "owner": "example",
        "deployment": "local-test",
        "source_dsn": "host=unused.invalid port=5432 dbname=fixture user=reader",
        "vault": "sample_source",
        "states": ["current"],
    }
    queries = src / "queries.yaml"
    rows = [
        dict(id=split, split=split, type="detail", query="sentinel", target="x")
        for split in ("tuning", "held_out")
    ]

    def write() -> None:
        queries.write_text(json.dumps({"corpus": settings["vault"], "queries": rows}))

    write()
    if invalid == "duplicate":
        rows[0]["id"] = rows[1]["id"]
        write()
    if invalid == "mixed-id":
        rows[0]["id"] = 1
        rows[1]["id"] = "1"
        write()
    if invalid == "negative":
        rows[0]["paragraphs"] = [-1]
        write()
    if invalid == "invalid-split":
        rows[0]["split"] = False
        write()
    if invalid == "implicit":
        settings["source_dsn"] = "postgresql:///"
    if invalid == "service":
        settings["source_dsn"] += " service=implicit"
    approval = src / "approval.json"
    if invalid != "missing":
        ev.approve_queries(queries, approval, "reviewer")
    if invalid in ("time", "reviewer", "naive", "offset"):
        record = json.loads(approval.read_text())
        if invalid in ("naive", "offset"):
            record["approved_at"] = "2026-01-01T12:00:00" + (
                "+01:00" if invalid == "offset" else ""
            )
        elif invalid == "time":
            record["approved_at"] = "not a timestamp"
        else:
            del record["approved_by"]
        approval.write_text(json.dumps(record))
    if invalid == "changed":
        queries.write_text(queries.read_text() + "\n")
    if invalid == "mixed":
        settings["vault"] = "another"
    if invalid == "linked":
        queries.rename(src / "moved")
        queries.symlink_to(src / "moved")
    if invalid == "states":
        settings["states"] = []
    if invalid == "scratch":
        settings["scratch_dsn"] = settings["source_dsn"]
    (src / "settings.json").write_text(json.dumps(settings))
    monkeypatch.chdir(tmp_path)
    if invalid in ("time", "reviewer", "naive", "offset"):
        with pytest.raises(ValueError, match="approval"):
            prepare(src)
    elif invalid in ("implicit", "service"):
        with pytest.raises(ValueError, match="source connection"):
            prepare(src)
    elif invalid in ("mixed-id", "negative", "invalid-split"):
        with pytest.raises(ValueError, match="invalid query"):
            prepare(src)
    elif invalid in ("missing", "linked"):
        with pytest.raises(OSError) as error:
            prepare(src)
        assert error.value.errno == (errno.ENOENT if invalid == "missing" else errno.ELOOP)
        assert Path(error.value.filename) == (approval if invalid == "missing" else queries)
    elif invalid == "changed":
        with pytest.raises(ev.ApprovalError, match="changed after"):
            prepare(src)
    else:
        reason = {"scratch": "unexpected settings", "states": "lifecycle population"}.get(
            invalid, "one population"
        )
        with pytest.raises(ValueError, match=reason):
            prepare(src)


def test_failed_run_cannot_be_reused(tmp_path: Path) -> None:
    source = tmp_path.resolve() / "source"
    out = tmp_path.resolve() / "output"
    source.mkdir(mode=0o700)
    out.mkdir(mode=0o700)
    options = ("private", str(source), str(out))
    first = command(*options)
    run = out / "run"
    assert first.returncode == 1 and not first.stdout and not first.stderr
    log = run / "diagnostics.log"
    original = log.read_bytes()
    assert b"settings.json" in original and not (run / "complete").exists()
    second = command(*options)
    assert second.returncode == 1 and second.stderr == "Private evaluation failed.\n"
    assert log.read_bytes() == original and not (run / "complete").exists()


def test_synthetic_leaves_no_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(Path(ev.__file__).resolve().parents[1]))
    result = command("synthetic")
    assert result.returncode == 0 and json.loads(result.stdout)["baseline"]["all"]["n"] == 36
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("matches", [True, False])
def test_enable_vector_only_on_the_new_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, matches: bool
) -> None:
    from unittest.mock import MagicMock

    from scripts import passage_resolution_private as private

    folder = tmp_path / "run"
    folder.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(private.tempfile, "mkdtemp", lambda **kwargs: "run")
    monkeypatch.setattr(private.subprocess, "run", MagicMock())
    server = MagicMock()
    server.poll.side_effect = [None, None, 0]
    monkeypatch.setattr(private.subprocess, "Popen", MagicMock(return_value=server))
    connect = MagicMock()
    monkeypatch.setattr(private.psycopg, "connect", connect)
    conn = connect.return_value.__enter__.return_value
    conn.execute.return_value.fetchone.return_value = ("run/data" if matches else "other",)
    if matches:
        with private.scratch() as dsn:
            assert connect.call_args.args == (dsn,)
            assert [c.args[0] for c in conn.execute.call_args_list] == [
                "SHOW data_directory",
                "CREATE EXTENSION IF NOT EXISTS vector",
            ]
    else:
        with pytest.raises(RuntimeError, match="wrong server"), private.scratch():
            pytest.fail("unexpected database")
        conn.execute.assert_called_once_with("SHOW data_directory")
    server.wait.assert_called_once_with(timeout=30)
    assert not folder.exists()
