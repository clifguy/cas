"""The container-image cooldown check enforces the Dependabot cooldown itself.

Dependabot's docker ecosystem applies ``cooldown.default-days`` only where the
registry gives it a publication date, and some registries do not. These tests
drive ``scripts.check_image_cooldown`` against a stubbed registry, so no test
reaches the network: every HTTP request goes through the fake below, which
records it. A URL the fake holds no document for is answered 404, the
registry's own answer for an unknown manifest; tests that expect a verdict
other than "unavailable" fail on that answer.
"""

from __future__ import annotations

import json
import subprocess
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

import pytest

from scripts import check_image_cooldown as cooldown

_UV_DIGEST: Final = "sha256:" + "a" * 64
_UV_AMD64_DIGEST: Final = "sha256:" + "b" * 64
_UV_CONFIG_DIGEST: Final = "sha256:" + "c" * 64
_UV_REF: Final = f"ghcr.io/astral-sh/uv:0.13.13@{_UV_DIGEST}"
# The same release by tag: what setup-uv installs on the runners.
_UV_RUNNER_REF: Final = "ghcr.io/astral-sh/uv:0.13.13"
_PY_DIGEST: Final = "sha256:" + "d" * 64
_PY_REF: Final = f"python:3.15-slim@{_PY_DIGEST}"

_INDEX_TYPE: Final = "application/vnd.oci.image.index.v1+json"
_MANIFEST_TYPE: Final = "application/vnd.oci.image.manifest.v1+json"
_CREATED: Final = "org.opencontainers.image.created"

_PUBLISHED: Final = datetime(2026, 12, 4, 14, 39, 25, tzinfo=UTC)

_DEPENDABOT_TEMPLATE: Final = """\
version: 2
updates:
  - package-ecosystem: "github-actions"
    directory: "/"
    schedule:
      interval: "weekly"
    cooldown:
      default-days: 30
  - package-ecosystem: "docker"
    directory: "/"
    schedule:
      interval: "weekly"
    cooldown:
      default-days: {days}
"""


class FakeRegistry:
    """Answers registry requests from a table, and 404 for anything else.

    A request without the bearer token for its repository is answered ``401``
    with a challenge, as ghcr.io and Docker Hub both do, so the token exchange
    is exercised rather than assumed. Tokens are scoped to one repository, as
    the registries scope them: a token issued for one repository is refused for
    another, even on the same host.
    """

    def __init__(self, token_field: str = "token") -> None:  # noqa: S107 -- a JSON key name
        self.documents: dict[str, bytes] = {}
        self.calls: list[str] = []
        self.token_field = token_field

    def add_json(self, url: str, body: dict) -> None:
        self.documents[url] = json.dumps(body).encode()

    def __call__(self, url: str, headers: dict[str, str]) -> cooldown.Response:
        self.calls.append(url)
        if "/token?" in url:
            scope = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["scope"][0]
            body = {self.token_field: f"tok-{scope}"}
            return cooldown.Response(200, {}, json.dumps(body).encode())
        host = url.split("/")[2]
        repository = url.split("/v2/", 1)[1].rsplit("/", 2)[0]
        if headers.get("Authorization") != f"Bearer tok-repository:{repository}:pull":
            realm = f"https://{host}/token"
            challenge = f'Bearer realm="{realm}",service="{host}",scope="repository:x:pull"'
            return cooldown.Response(401, {"www-authenticate": challenge}, b"")
        if url not in self.documents:
            return cooldown.Response(404, {}, b'{"errors":[{"code":"MANIFEST_UNKNOWN"}]}')
        return cooldown.Response(200, {}, self.documents[url])


def _manifest_url(host: str, repo: str, ref: str) -> str:
    return f"https://{host}/v2/{repo}/manifests/{ref}"


def _index(annotations: dict[str, str] | None, amd64_digest: str) -> dict:
    body: dict = {
        "mediaType": _INDEX_TYPE,
        "manifests": [
            {
                "mediaType": _MANIFEST_TYPE,
                "digest": "sha256:" + "e" * 64,
                "platform": {"architecture": "unknown", "os": "unknown"},
            },
            {
                "mediaType": _MANIFEST_TYPE,
                "digest": amd64_digest,
                "platform": {"architecture": "amd64", "os": "linux"},
            },
        ],
    }
    if annotations is not None:
        body["annotations"] = annotations
    return body


def _platform_manifest(annotations: dict[str, str] | None, config_digest: str) -> dict:
    body: dict = {
        "mediaType": _MANIFEST_TYPE,
        "config": {
            "mediaType": "application/vnd.oci.image.config.v1+json",
            "digest": config_digest,
        },
        "layers": [],
    }
    if annotations is not None:
        body["annotations"] = annotations
    return body


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _uv_registry(published: datetime = _PUBLISHED) -> FakeRegistry:
    registry = FakeRegistry()
    for reference in (_UV_DIGEST, "0.13.13"):
        registry.add_json(
            _manifest_url("ghcr.io", "astral-sh/uv", reference),
            _index({_CREATED: _iso(published)}, _UV_AMD64_DIGEST),
        )
    return registry


def _dependabot(tmp_path: Path, days: int = 7) -> Path:
    path = tmp_path / "dependabot.yml"
    path.write_text(_DEPENDABOT_TEMPLATE.format(days=days))
    return path


def _evaluate(
    registry: FakeRegistry, refs: list[str], *, days: int, as_of: datetime
) -> list[cooldown.Verdict]:
    client = cooldown.RegistryClient(registry)
    return cooldown.evaluate(refs, days, as_of, client.publication_time)


# --------------------------------------------------------------------------
# Verdicts
# --------------------------------------------------------------------------


def test_reference_younger_than_cooldown_fails_naming_image_time_and_eligibility() -> None:
    as_of = _PUBLISHED + timedelta(days=3)
    [verdict] = _evaluate(_uv_registry(), [_UV_REF], days=7, as_of=as_of)

    assert not verdict.ok
    assert _UV_REF in verdict.message
    assert "2026-12-04T14:39:25Z" in verdict.message
    assert "2026-12-11T14:39:25Z" in verdict.message


def test_reference_older_than_cooldown_passes() -> None:
    as_of = _PUBLISHED + timedelta(days=8)
    [verdict] = _evaluate(_uv_registry(), [_UV_REF], days=7, as_of=as_of)

    assert verdict.ok
    assert _UV_REF in verdict.message


def test_reference_exactly_at_eligibility_passes() -> None:
    as_of = _PUBLISHED + timedelta(days=7)
    [verdict] = _evaluate(_uv_registry(), [_UV_REF], days=7, as_of=as_of)

    assert verdict.ok


def test_reference_one_second_before_eligibility_fails() -> None:
    as_of = _PUBLISHED + timedelta(days=7) - timedelta(seconds=1)
    [verdict] = _evaluate(_uv_registry(), [_UV_REF], days=7, as_of=as_of)

    assert not verdict.ok


def test_unknown_manifest_fails_as_unavailable() -> None:
    [verdict] = _evaluate(FakeRegistry(), [_UV_REF], days=7, as_of=_PUBLISHED)

    assert not verdict.ok
    assert "publication time unavailable" in verdict.message
    assert _UV_REF in verdict.message


def test_no_annotation_and_no_config_created_fails_as_unavailable() -> None:
    registry = FakeRegistry()
    registry.add_json(
        _manifest_url("ghcr.io", "astral-sh/uv", _UV_DIGEST), _index(None, _UV_AMD64_DIGEST)
    )
    registry.add_json(
        _manifest_url("ghcr.io", "astral-sh/uv", _UV_AMD64_DIGEST),
        _platform_manifest(None, _UV_CONFIG_DIGEST),
    )
    registry.add_json(
        f"https://ghcr.io/v2/astral-sh/uv/blobs/{_UV_CONFIG_DIGEST}", {"architecture": "amd64"}
    )
    [verdict] = _evaluate(registry, [_UV_REF], days=7, as_of=_PUBLISHED)

    assert not verdict.ok
    assert "publication time unavailable" in verdict.message


def test_unparseable_timestamp_fails_as_unavailable() -> None:
    registry = FakeRegistry()
    registry.add_json(
        _manifest_url("ghcr.io", "astral-sh/uv", _UV_DIGEST),
        _index({_CREATED: "last Tuesday"}, _UV_AMD64_DIGEST),
    )
    [verdict] = _evaluate(registry, [_UV_REF], days=7, as_of=_PUBLISHED)

    assert not verdict.ok
    assert "publication time unavailable" in verdict.message


def test_one_failing_reference_fails_the_run_but_others_still_report() -> None:
    registry = _uv_registry()
    verdicts = _evaluate(registry, [_UV_REF, _PY_REF], days=7, as_of=_PUBLISHED)

    assert [v.ok for v in verdicts] == [False, False]
    assert "publication time unavailable" in verdicts[1].message


# --------------------------------------------------------------------------
# Publication-time sources, in precedence order
# --------------------------------------------------------------------------


def test_index_annotation_is_preferred_over_platform_sources() -> None:
    registry = _uv_registry()
    registry.add_json(
        _manifest_url("ghcr.io", "astral-sh/uv", _UV_AMD64_DIGEST),
        _platform_manifest({_CREATED: "2020-01-01T00:00:00Z"}, _UV_CONFIG_DIGEST),
    )
    client = cooldown.RegistryClient(registry)

    assert client.publication_time(_UV_REF) == _PUBLISHED


def test_index_without_annotation_uses_platform_manifest_annotation() -> None:
    registry = FakeRegistry()
    registry.add_json(
        _manifest_url("registry-1.docker.io", "library/python", _PY_DIGEST),
        _index(None, _UV_AMD64_DIGEST),
    )
    registry.add_json(
        _manifest_url("registry-1.docker.io", "library/python", _UV_AMD64_DIGEST),
        _platform_manifest({_CREATED: "2026-12-08T22:08:27Z"}, _UV_CONFIG_DIGEST),
    )
    registry.add_json(
        f"https://registry-1.docker.io/v2/library/python/blobs/{_UV_CONFIG_DIGEST}",
        {"created": "2020-01-01T00:00:00Z"},
    )
    client = cooldown.RegistryClient(registry)

    assert client.publication_time(_PY_REF) == datetime(2026, 12, 8, 22, 8, 27, tzinfo=UTC)


def test_config_created_is_the_last_resort_and_accepts_nanoseconds() -> None:
    registry = FakeRegistry()
    registry.add_json(
        _manifest_url("registry-1.docker.io", "library/python", _PY_DIGEST),
        _index(None, _UV_AMD64_DIGEST),
    )
    registry.add_json(
        _manifest_url("registry-1.docker.io", "library/python", _UV_AMD64_DIGEST),
        _platform_manifest(None, _UV_CONFIG_DIGEST),
    )
    registry.add_json(
        f"https://registry-1.docker.io/v2/library/python/blobs/{_UV_CONFIG_DIGEST}",
        {"created": "2026-12-08T22:15:23.290103168Z"},
    )
    client = cooldown.RegistryClient(registry)

    assert client.publication_time(_PY_REF) == datetime(2026, 12, 8, 22, 15, 23, 290103, tzinfo=UTC)


def test_single_platform_manifest_uses_its_own_annotation() -> None:
    registry = FakeRegistry()
    registry.add_json(
        _manifest_url("ghcr.io", "astral-sh/uv", _UV_DIGEST),
        _platform_manifest({_CREATED: _iso(_PUBLISHED)}, _UV_CONFIG_DIGEST),
    )
    client = cooldown.RegistryClient(registry)

    assert client.publication_time(_UV_REF) == _PUBLISHED


# --------------------------------------------------------------------------
# Reference parsing and registry addressing
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        (_UV_REF, ("ghcr.io", "astral-sh/uv", _UV_DIGEST)),
        (_PY_REF, ("registry-1.docker.io", "library/python", _PY_DIGEST)),
        ("node:26-slim", ("registry-1.docker.io", "library/node", "26-slim")),
        ("debian", ("registry-1.docker.io", "library/debian", "latest")),
        ("docker.io/owner/app:1", ("registry-1.docker.io", "owner/app", "1")),
        ("owner/app:1", ("registry-1.docker.io", "owner/app", "1")),
        ("localhost:5000/app:2", ("localhost:5000", "app", "2")),
    ],
)
def test_reference_parsing(ref: str, expected: tuple[str, str, str]) -> None:
    parsed = cooldown.parse_reference(ref)

    assert (parsed.registry, parsed.repository, parsed.reference) == expected


def test_token_exchange_requests_a_pull_scope_for_the_repository() -> None:
    registry = _uv_registry()
    cooldown.RegistryClient(registry).publication_time(_UV_REF)

    token_calls = [call for call in registry.calls if "/token?" in call]
    assert token_calls
    assert "scope=repository%3Aastral-sh%2Fuv%3Apull" in token_calls[0]
    assert "service=ghcr.io" in token_calls[0]


# --------------------------------------------------------------------------
# Cooldown length comes from dependabot.yml
# --------------------------------------------------------------------------


def test_cooldown_days_are_read_from_the_docker_block(tmp_path: Path) -> None:
    assert cooldown.read_cooldown_days(_dependabot(tmp_path, days=7)) == 7
    assert cooldown.read_cooldown_days(_dependabot(tmp_path, days=2)) == 2


def test_configured_days_decide_the_verdict(tmp_path: Path) -> None:
    as_of = _PUBLISHED + timedelta(days=3)
    for days, expected in ((7, False), (2, True)):
        configured = cooldown.read_cooldown_days(_dependabot(tmp_path, days=days))
        [verdict] = _evaluate(_uv_registry(), [_UV_REF], days=configured, as_of=as_of)
        assert verdict.ok is expected


def test_missing_docker_cooldown_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "dependabot.yml"
    path.write_text('version: 2\nupdates:\n  - package-ecosystem: "docker"\n    directory: "/"\n')

    with pytest.raises(cooldown.ConfigurationError):
        cooldown.read_cooldown_days(path)


def test_missing_docker_block_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "dependabot.yml"
    path.write_text('version: 2\nupdates:\n  - package-ecosystem: "npm"\n    directory: "/"\n')

    with pytest.raises(cooldown.ConfigurationError):
        cooldown.read_cooldown_days(path)


def test_repository_dependabot_config_is_readable() -> None:
    repo_root = Path(__file__).resolve().parents[2]

    assert cooldown.read_cooldown_days(repo_root / ".github" / "dependabot.yml") > 0


# --------------------------------------------------------------------------
# Only references a change introduces are checked
# --------------------------------------------------------------------------


def _dockerfile(*refs: str) -> str:
    lines = [f"FROM {ref} AS stage{i}" for i, ref in enumerate(refs)]
    return "\n".join([*lines, "FROM stage0 AS runtime", ""])


def test_changed_refs_are_those_absent_from_the_base() -> None:
    old_uv = "ghcr.io/astral-sh/uv:0.13.12@sha256:" + "f" * 64
    base = {"Dockerfile": _dockerfile(_PY_REF, old_uv)}
    head = {"Dockerfile": _dockerfile(_PY_REF, _UV_REF)}

    assert cooldown.changed_image_refs(base, head) == [_UV_REF]


def test_unchanged_dockerfiles_yield_no_refs() -> None:
    files = {"Dockerfile": _dockerfile(_PY_REF, _UV_REF)}

    assert cooldown.changed_image_refs(files, dict(files)) == []


def test_a_ref_moved_between_files_is_not_a_change() -> None:
    base = {"Dockerfile": _dockerfile(_UV_REF), "Dockerfile.bff": _dockerfile(_PY_REF)}
    head = {"Dockerfile": _dockerfile(_PY_REF), "Dockerfile.bff": _dockerfile(_UV_REF)}

    assert cooldown.changed_image_refs(base, head) == []


def test_a_new_dockerfile_contributes_all_its_refs() -> None:
    head = {"Dockerfile.new": _dockerfile(_UV_REF)}

    assert cooldown.changed_image_refs({}, head) == [_UV_REF]


# --------------------------------------------------------------------------
# End to end through git and main()
# --------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, files: dict[str, str]) -> str:
    for name, text in files.items():
        (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "c")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / ".github").mkdir()
    (root / ".github" / "dependabot.yml").write_text(_DEPENDABOT_TEMPLATE.format(days=7))
    return root


def test_dockerfiles_at_revision_reads_root_dockerfiles_only(repo: Path) -> None:
    (repo / "sub").mkdir()
    rev = _commit(
        repo,
        {"Dockerfile": "FROM a\n", "Dockerfile.bff": "FROM b\n", "sub/Dockerfile": "FROM c\n"},
    )

    assert cooldown.dockerfiles_at(repo, rev) == {
        "Dockerfile": "FROM a\n",
        "Dockerfile.bff": "FROM b\n",
    }
    assert cooldown.dockerfiles_at(repo, None) == cooldown.dockerfiles_at(repo, rev)


def _run_main(repo: Path, registry: FakeRegistry, *args: str) -> int:
    return cooldown.main(
        ["--repo", str(repo), "--dependabot", str(repo / ".github" / "dependabot.yml"), *args],
        fetch=registry,
    )


def test_main_fails_a_young_pin_change(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old_uv = "ghcr.io/astral-sh/uv:0.13.12@sha256:" + "f" * 64
    base = _commit(repo, {"Dockerfile": _dockerfile(old_uv)})
    head = _commit(repo, {"Dockerfile": _dockerfile(_UV_REF)})
    as_of = _iso(_PUBLISHED + timedelta(days=3))

    status = _run_main(repo, _uv_registry(), "--base", base, "--head", head, "--as-of", as_of)

    assert status == 1
    out = capsys.readouterr().out
    assert "2026-12-11T14:39:25Z" in out
    assert "7 days" in out


def test_main_passes_an_old_enough_pin_change(repo: Path) -> None:
    old_uv = "ghcr.io/astral-sh/uv:0.13.12@sha256:" + "f" * 64
    base = _commit(repo, {"Dockerfile": _dockerfile(old_uv)})
    head = _commit(repo, {"Dockerfile": _dockerfile(_UV_REF)})
    as_of = _iso(_PUBLISHED + timedelta(days=10))

    assert _run_main(repo, _uv_registry(), "--base", base, "--head", head, "--as-of", as_of) == 0


def test_main_passes_without_registry_traffic_when_no_pin_changed(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _commit(repo, {"Dockerfile": _dockerfile(_UV_REF)})
    head = _commit(repo, {"Dockerfile": _dockerfile(_UV_REF), "README": "x\n"})
    registry = FakeRegistry()

    assert _run_main(repo, registry, "--base", base, "--head", head) == 0
    assert registry.calls == []
    assert "no image pin changed" in capsys.readouterr().out


def test_main_reports_configuration_error(repo: Path) -> None:
    (repo / ".github" / "dependabot.yml").write_text("version: 2\nupdates: []\n")
    base = _commit(repo, {"Dockerfile": _dockerfile(_UV_REF)})

    assert _run_main(repo, FakeRegistry(), "--base", base, "--head", base) == 2


def test_default_transport_refuses_non_https_urls() -> None:
    with pytest.raises(cooldown.PublicationTimeUnavailable, match="non-https"):
        cooldown._urllib_fetch("http://ghcr.io/v2/", {})


def test_index_without_linux_amd64_fails_as_unavailable() -> None:
    registry = FakeRegistry()
    index = _index(None, _UV_AMD64_DIGEST)
    index["manifests"][1]["platform"] = {"architecture": "arm64", "os": "linux"}
    registry.add_json(_manifest_url("ghcr.io", "astral-sh/uv", _UV_DIGEST), index)
    [verdict] = _evaluate(registry, [_UV_REF], days=7, as_of=_PUBLISHED)

    assert not verdict.ok
    assert "no linux/amd64 manifest" in verdict.message


def test_tag_only_reference_is_resolved_by_tag() -> None:
    registry = FakeRegistry()
    registry.add_json(
        _manifest_url("ghcr.io", "astral-sh/uv", "0.13.13"),
        _index({_CREATED: _iso(_PUBLISHED)}, _UV_AMD64_DIGEST),
    )

    assert cooldown.RegistryClient(registry).publication_time("ghcr.io/astral-sh/uv:0.13.13") == (
        _PUBLISHED
    )


@pytest.mark.parametrize(
    "docker_blocks",
    [
        "    cooldown:\n      default-days: true\n",
        "    cooldown:\n      default-days: -1\n",
        "    cooldown:\n      default-days: 7\n"
        '  - package-ecosystem: "docker"\n    directory: "/sub"\n'
        "    cooldown:\n      default-days: 3\n",
    ],
    ids=["boolean", "negative", "blocks-disagree"],
)
def test_unusable_or_conflicting_cooldown_is_an_error(tmp_path: Path, docker_blocks: str) -> None:
    path = tmp_path / "dependabot.yml"
    path.write_text(
        'version: 2\nupdates:\n  - package-ecosystem: "docker"\n    directory: "/"\n'
        + docker_blocks
    )

    with pytest.raises(cooldown.ConfigurationError):
        cooldown.read_cooldown_days(path)


def test_option_shaped_revision_is_refused_before_any_other_git_command(repo: Path) -> None:
    # Every later command would also fail on this value, so the assertion is on
    # which command refused it: only the guarded resolution may see it.
    _commit(repo, {"Dockerfile": "FROM a\n"})

    with pytest.raises(
        cooldown.ConfigurationError, match="^git rev-parse --verify --end-of-options"
    ):
        cooldown.dockerfiles_at(repo, "--output=/dev/null")


# --------------------------------------------------------------------------
# Change shapes the job meets in practice
# --------------------------------------------------------------------------

_UV_REF_NEW_DIGEST: Final = f"ghcr.io/astral-sh/uv:0.13.13@sha256:{'9' * 64}"


def test_a_new_digest_under_an_unchanged_tag_is_a_change() -> None:
    base = {"Dockerfile": _dockerfile(_PY_REF, _UV_REF)}
    head = {"Dockerfile": _dockerfile(_PY_REF, _UV_REF_NEW_DIGEST)}

    assert cooldown.changed_image_refs(base, head) == [_UV_REF_NEW_DIGEST]


def test_a_reference_introduced_in_two_files_is_checked_once() -> None:
    old_uv = "ghcr.io/astral-sh/uv:0.13.12@sha256:" + "f" * 64
    base = {"Dockerfile": _dockerfile(old_uv), "Dockerfile.bff": _dockerfile(old_uv)}
    head = {"Dockerfile": _dockerfile(_UV_REF), "Dockerfile.bff": _dockerfile(_UV_REF)}
    registry = _uv_registry()

    refs = cooldown.changed_image_refs(base, head)
    _evaluate(registry, refs, days=7, as_of=_PUBLISHED)

    assert refs == [_UV_REF]
    assert sum("/manifests/" in call for call in registry.calls) == 2  # 401, then 200


def test_platform_flag_does_not_hide_the_image() -> None:
    def platform_file(ref: str) -> str:
        return f"FROM --platform=$BUILDPLATFORM {ref} AS builder\nFROM builder\n"

    base = {"Dockerfile": platform_file(_UV_REF)}
    head = {"Dockerfile": platform_file(_UV_REF_NEW_DIGEST)}

    assert cooldown.changed_image_refs(base, head) == [_UV_REF_NEW_DIGEST]


def test_containerfile_and_lowercase_dockerfile_names_are_read(repo: Path) -> None:
    rev = _commit(
        repo,
        {"Containerfile": "FROM a\n", "api.dockerfile": "FROM b\n", "README": "x\n"},
    )

    assert set(cooldown.dockerfiles_at(repo, rev)) == {"Containerfile", "api.dockerfile"}


def test_docker_block_for_another_directory_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "dependabot.yml"
    path.write_text(
        'version: 2\nupdates:\n  - package-ecosystem: "docker"\n    directory: "/sub"\n'
        "    cooldown:\n      default-days: 7\n"
    )

    with pytest.raises(cooldown.ConfigurationError, match="only the repository root"):
        cooldown.read_cooldown_days(path)


def test_main_without_head_reads_the_working_tree(repo: Path) -> None:
    old_uv = "ghcr.io/astral-sh/uv:0.13.12@sha256:" + "f" * 64
    base = _commit(repo, {"Dockerfile": _dockerfile(old_uv)})
    (repo / "Dockerfile").write_text(_dockerfile(_UV_REF))
    as_of = _iso(_PUBLISHED + timedelta(days=3))

    assert _run_main(repo, _uv_registry(), "--base", base, "--as-of", as_of) == 1


def test_invalid_as_of_is_a_usage_error(repo: Path) -> None:
    base = _commit(repo, {"Dockerfile": _dockerfile(_UV_REF)})

    status = _run_main(repo, FakeRegistry(), "--base", base, "--as-of", "2026-13-45T25:61:61Z")

    assert status == 2


# --------------------------------------------------------------------------
# Tokens and transport
# --------------------------------------------------------------------------


def test_tokens_are_kept_per_repository() -> None:
    other = f"ghcr.io/astral-sh/other:1@{_PY_DIGEST}"
    registry = _uv_registry()
    registry.add_json(
        _manifest_url("ghcr.io", "astral-sh/other", _PY_DIGEST),
        _index({_CREATED: _iso(_PUBLISHED)}, _UV_AMD64_DIGEST),
    )
    client = cooldown.RegistryClient(registry)

    assert client.publication_time(_UV_REF) == _PUBLISHED
    assert client.publication_time(other) == _PUBLISHED


def test_access_token_field_is_accepted() -> None:
    registry = FakeRegistry(token_field="access_token")
    registry.add_json(
        _manifest_url("ghcr.io", "astral-sh/uv", _UV_DIGEST),
        _index({_CREATED: _iso(_PUBLISHED)}, _UV_AMD64_DIGEST),
    )

    assert cooldown.RegistryClient(registry).publication_time(_UV_REF) == _PUBLISHED


def test_non_bearer_challenge_is_unavailable() -> None:
    def basic_only(url: str, headers: dict[str, str]) -> cooldown.Response:
        return cooldown.Response(401, {"www-authenticate": 'Basic realm="ghcr.io"'}, b"")

    with pytest.raises(cooldown.PublicationTimeUnavailable, match="unsupported registry challenge"):
        cooldown.RegistryClient(basic_only).publication_time(_UV_REF)


def test_default_transport_keeps_the_token_off_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[object] = []

    class _Reply:
        status = 200
        headers: dict[str, str] = {}

        def read(self) -> bytes:
            return b"{}"

        def __enter__(self) -> "_Reply":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    def fake_urlopen(request: object, timeout: float) -> _Reply:
        seen.append(request)
        return _Reply()

    monkeypatch.setattr(cooldown.urllib.request, "urlopen", fake_urlopen)
    cooldown._urllib_fetch(
        "https://ghcr.io/v2/x/blobs/y", {"Authorization": "Bearer z", "Accept": "a/b"}
    )

    [request] = seen
    assert request.unredirected_hdrs == {"Authorization": "Bearer z"}
    assert request.headers == {"Accept": "a/b"}


# --------------------------------------------------------------------------
# Malformed registry answers are an unknown time, not a crash
# --------------------------------------------------------------------------


def _malformed_index_registry(index: dict) -> FakeRegistry:
    registry = FakeRegistry()
    registry.add_json(_manifest_url("ghcr.io", "astral-sh/uv", _UV_DIGEST), index)
    return registry


@pytest.mark.parametrize(
    "build",
    [
        lambda: _malformed_index_registry(
            _index({_CREATED: "2026-13-01T00:00:00Z"}, _UV_AMD64_DIGEST)
        ),
        lambda: _malformed_index_registry({"mediaType": _INDEX_TYPE, "manifests": ["x"]}),
        lambda: _malformed_index_registry(
            {
                "mediaType": _INDEX_TYPE,
                "manifests": [{"platform": {"os": "linux", "architecture": "amd64"}}],
            }
        ),
        lambda: _malformed_index_registry({"mediaType": _MANIFEST_TYPE, "config": "x"}),
    ],
    ids=["invalid-calendar-date", "non-object-entry", "entry-without-digest", "string-config"],
)
def test_malformed_answer_is_unavailable_and_later_refs_still_report(build: object) -> None:
    registry = build()
    registry.add_json(
        _manifest_url("registry-1.docker.io", "library/python", _PY_DIGEST),
        _index({_CREATED: _iso(_PUBLISHED)}, _UV_AMD64_DIGEST),
    )
    as_of = _PUBLISHED + timedelta(days=8)

    first, second = _evaluate(registry, [_UV_REF, _PY_REF], days=7, as_of=as_of)

    assert not first.ok
    assert "publication time unavailable" in first.message
    assert second.ok


# --------------------------------------------------------------------------
# Owner-granted exception
# --------------------------------------------------------------------------

_GRANT_LINE: Final = cooldown.EXCEPTION_GRANTED_LINE


def _young_pin_change(repo: Path) -> tuple[str, str, str]:
    old_uv = "ghcr.io/astral-sh/uv:0.13.12@sha256:" + "f" * 64
    base = _commit(repo, {"Dockerfile": _dockerfile(old_uv)})
    head = _commit(repo, {"Dockerfile": _dockerfile(_UV_REF)})
    return base, head, _iso(_PUBLISHED + timedelta(days=3))


def test_exception_passes_a_young_pin_naming_image_times_and_the_grant(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, as_of = _young_pin_change(repo)

    status = _run_main(
        repo,
        _uv_registry(),
        "--base",
        base,
        "--head",
        head,
        "--as-of",
        as_of,
        "--exception-granted",
    )

    assert status == 0
    out = capsys.readouterr().out
    [line] = [line for line in out.splitlines() if _UV_REF in line]
    assert line.startswith("EXEMPT")
    assert "2026-12-04T14:39:25Z" in line
    assert "2026-12-11T14:39:25Z" in line
    assert out.rstrip().splitlines()[-1] == _GRANT_LINE


def test_exception_does_not_cover_an_unavailable_publication_time(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, as_of = _young_pin_change(repo)

    status = _run_main(
        repo,
        FakeRegistry(),
        "--base",
        base,
        "--head",
        head,
        "--as-of",
        as_of,
        "--exception-granted",
    )

    assert status == 1
    out = capsys.readouterr().out
    assert f"FAIL {_UV_REF}: publication time unavailable" in out
    assert _GRANT_LINE not in out


def test_exception_verdicts_mark_young_passing_and_unavailable_failing() -> None:
    registry = _uv_registry()
    as_of = _PUBLISHED + timedelta(days=3)

    young, unknown = cooldown.evaluate(
        [_UV_REF, _PY_REF],
        7,
        as_of,
        cooldown.RegistryClient(registry).publication_time,
        exception_granted=True,
    )

    assert young.ok
    assert young.state == "young"
    assert not unknown.ok
    assert unknown.state == "unavailable"


def _two_pin_change(repo: Path) -> tuple[str, str]:
    old_uv = "ghcr.io/astral-sh/uv:0.13.12@sha256:" + "f" * 64
    old_py = "python:3.15-slim@sha256:" + "9" * 64
    base = _commit(repo, {"Dockerfile": _dockerfile(old_uv, old_py)})
    head = _commit(repo, {"Dockerfile": _dockerfile(_UV_REF, _PY_REF)})
    return base, head


def test_exception_beside_an_unavailable_reference_fails_the_run(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head = _two_pin_change(repo)
    as_of = _iso(_PUBLISHED + timedelta(days=3))

    status = _run_main(
        repo,
        _uv_registry(),
        "--base",
        base,
        "--head",
        head,
        "--as-of",
        as_of,
        "--exception-granted",
    )

    assert status == 1
    out = capsys.readouterr().out
    assert f"EXEMPT {_UV_REF}" in out
    assert f"FAIL {_PY_REF}: publication time unavailable" in out
    assert _GRANT_LINE not in out


def test_exception_passes_every_young_reference_and_reports_the_grant_once(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head = _two_pin_change(repo)
    registry = _uv_registry()
    registry.add_json(
        _manifest_url("registry-1.docker.io", "library/python", _PY_DIGEST),
        _index({_CREATED: _iso(_PUBLISHED)}, _UV_AMD64_DIGEST),
    )
    as_of = _iso(_PUBLISHED + timedelta(days=3))

    status = _run_main(
        repo, registry, "--base", base, "--head", head, "--as-of", as_of, "--exception-granted"
    )

    assert status == 0
    out = capsys.readouterr().out
    assert f"EXEMPT {_UV_REF}" in out
    assert f"EXEMPT {_PY_REF}" in out
    assert out.count(_GRANT_LINE) == 1


def test_without_the_exception_a_young_pin_still_fails_unchanged(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, as_of = _young_pin_change(repo)

    assert _run_main(repo, _uv_registry(), "--base", base, "--head", head, "--as-of", as_of) == 1
    out = capsys.readouterr().out
    assert f"FAIL {_UV_REF}: published 2026-12-04T14:39:25Z, inside the 7-day cooldown" in out
    assert "EXEMPT" not in out
    assert _GRANT_LINE not in out


def test_exception_on_an_eligible_pin_reports_no_grant(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, _ = _young_pin_change(repo)
    as_of = _iso(_PUBLISHED + timedelta(days=10))

    status = _run_main(
        repo,
        _uv_registry(),
        "--base",
        base,
        "--head",
        head,
        "--as-of",
        as_of,
        "--exception-granted",
    )

    assert status == 0
    out = capsys.readouterr().out
    assert f"ok   {_UV_REF}" in out
    assert _GRANT_LINE not in out


# --------------------------------------------------------------------------
# Printed eligibility is an instant at which the check passes
# --------------------------------------------------------------------------

_FRACTIONAL_PUBLISHED: Final = "2026-12-10T14:14:53.988123Z"


def _fractional_registry() -> FakeRegistry:
    registry = FakeRegistry()
    for reference in (_UV_DIGEST, "0.13.13"):
        registry.add_json(
            _manifest_url("ghcr.io", "astral-sh/uv", reference),
            _index({_CREATED: _FRACTIONAL_PUBLISHED}, _UV_AMD64_DIGEST),
        )
    return registry


def _printed_eligibility(message: str) -> str:
    return message.rsplit("eligible from ", 1)[1].strip()


def test_printed_eligibility_of_a_fractional_time_passes_exactly_then() -> None:
    published = cooldown.parse_timestamp(_FRACTIONAL_PUBLISHED)
    [young] = _evaluate(
        _fractional_registry(), [_UV_REF], days=7, as_of=published + timedelta(days=3)
    )
    printed = cooldown.parse_timestamp(_printed_eligibility(young.message))

    [at_printed] = _evaluate(_fractional_registry(), [_UV_REF], days=7, as_of=printed)
    [just_before] = _evaluate(
        _fractional_registry(),
        [_UV_REF],
        days=7,
        as_of=published + timedelta(days=7) - timedelta(microseconds=1),
    )

    assert at_printed.ok
    assert not just_before.ok


def test_printed_eligibility_reproduces_a_pass_through_as_of(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old_uv = "ghcr.io/astral-sh/uv:0.13.12@sha256:" + "f" * 64
    base = _commit(repo, {"Dockerfile": _dockerfile(old_uv)})
    head = _commit(repo, {"Dockerfile": _dockerfile(_UV_REF)})
    early = "2026-12-12T00:00:00Z"

    assert (
        _run_main(repo, _fractional_registry(), "--base", base, "--head", head, "--as-of", early)
        == 1
    )
    [line] = [line for line in capsys.readouterr().out.splitlines() if _UV_REF in line]
    printed = _printed_eligibility(line)

    assert (
        _run_main(repo, _fractional_registry(), "--base", base, "--head", head, "--as-of", printed)
        == 0
    )


def test_whole_second_times_print_as_before() -> None:
    [verdict] = _evaluate(_uv_registry(), [_UV_REF], days=7, as_of=_PUBLISHED + timedelta(days=3))

    assert verdict.message.endswith("eligible from 2026-12-11T14:39:25Z")


# --------------------------------------------------------------------------
# The uv release the runners install
#
# The workflows install the version named by the tag on Dockerfile's uv line,
# while the image is resolved by the digest beside it. The two can disagree.
# --------------------------------------------------------------------------

_OLD_DIGEST: Final = "sha256:" + "f" * 64
_OLD_UV_REF: Final = f"ghcr.io/astral-sh/uv:0.13.12@{_OLD_DIGEST}"


def _retagged_change(repo: Path) -> tuple[str, str, FakeRegistry]:
    """A hand edit that moves the tag and keeps the old, eligible digest."""
    base = _commit(repo, {"Dockerfile": _dockerfile(_OLD_UV_REF)})
    head = _commit(repo, {"Dockerfile": _dockerfile(f"ghcr.io/astral-sh/uv:0.13.13@{_OLD_DIGEST}")})
    registry = _uv_registry()
    registry.add_json(
        _manifest_url("ghcr.io", "astral-sh/uv", _OLD_DIGEST),
        _index({_CREATED: _iso(_PUBLISHED - timedelta(days=30))}, _UV_AMD64_DIGEST),
    )
    return base, head, registry


def _lines(out: str, ref: str) -> list[str]:
    """The verdict lines for exactly ``ref``, not for a longer reference it begins."""
    return [line for line in out.splitlines() if f" {ref}: " in line]


@pytest.mark.parametrize(("days", "status", "mark"), [(3, 1, "FAIL"), (10, 0, "ok")])
def test_a_young_runner_release_fails_behind_an_old_digest(
    repo: Path, capsys: pytest.CaptureFixture[str], days: int, status: int, mark: str
) -> None:
    base, head, registry = _retagged_change(repo)
    as_of = _iso(_PUBLISHED + timedelta(days=days))

    assert _run_main(repo, registry, "--base", base, "--head", head, "--as-of", as_of) == status
    out = capsys.readouterr().out
    [image] = _lines(out, f"ghcr.io/astral-sh/uv:0.13.13@{_OLD_DIGEST}")
    [runner] = _lines(out, _UV_RUNNER_REF)
    assert image.startswith("ok ")
    assert runner.startswith(f"{mark} ")
    assert "published 2026-12-04T14:39:25Z" in runner


@pytest.mark.parametrize(("granted", "mark"), [(False, "FAIL"), (True, "EXEMPT")])
def test_a_young_bump_reports_the_image_and_the_runner_release(
    repo: Path, capsys: pytest.CaptureFixture[str], granted: bool, mark: str
) -> None:
    base, head, as_of = _young_pin_change(repo)
    args = ["--base", base, "--head", head, "--as-of", as_of]

    status = _run_main(repo, _uv_registry(), *args, *(["--exception-granted"] if granted else []))

    assert status == (0 if granted else 1)
    out = capsys.readouterr().out
    for ref in (_UV_REF, _UV_RUNNER_REF):
        [line] = _lines(out, ref)
        assert line.startswith(f"{mark} ")


def test_the_exception_does_not_cover_an_unknown_runner_release(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, as_of = _young_pin_change(repo)
    registry = _uv_registry()
    del registry.documents[_manifest_url("ghcr.io", "astral-sh/uv", "0.13.13")]

    status = _run_main(
        repo, registry, "--base", base, "--head", head, "--as-of", as_of, "--exception-granted"
    )

    assert status == 1
    [line] = _lines(capsys.readouterr().out, _UV_RUNNER_REF)
    assert line.startswith("FAIL ")
    assert "publication time unavailable" in line


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param([f"{_UV_RUNNER_REF}@{_OLD_DIGEST}"], [_UV_REF], id="digest-refresh"),
        pytest.param([_UV_REF], [_UV_REF, _PY_REF], id="another-image"),
    ],
)
def test_an_unchanged_runner_release_is_not_checked(
    repo: Path, before: list[str], after: list[str]
) -> None:
    base = _commit(repo, {"Dockerfile": _dockerfile(*before)})
    head = _commit(repo, {"Dockerfile": _dockerfile(*after)})
    registry = _uv_registry()

    _run_main(repo, registry, "--base", base, "--head", head)

    assert registry.calls, "the changed image itself is still checked"
    assert _manifest_url("ghcr.io", "astral-sh/uv", "0.13.13") not in registry.calls


def test_a_first_runner_release_is_checked(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A base that declares no uv release has nothing to compare, so the new one is checked."""
    base = _commit(repo, {"Dockerfile": _dockerfile(_PY_REF)})
    head = _commit(repo, {"Dockerfile": _dockerfile(_PY_REF, _UV_REF)})
    as_of = _iso(_PUBLISHED + timedelta(days=3))

    status = _run_main(repo, _uv_registry(), "--base", base, "--head", head, "--as-of", as_of)

    assert status == 1
    out = capsys.readouterr().out
    assert f"the workflow runners would install {_UV_RUNNER_REF}\n" in out
    [line] = _lines(out, _UV_RUNNER_REF)
    assert line.startswith("FAIL ")


def test_a_removed_runner_release_is_not_checked(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """With no uv line at the head there is no release to judge."""
    base = _commit(repo, {"Dockerfile": _dockerfile(_PY_REF, _UV_REF)})
    head = _commit(repo, {"Dockerfile": _dockerfile(_PY_REF)})
    registry = _uv_registry()

    assert _run_main(repo, registry, "--base", base, "--head", head) == 0
    assert "the workflow runners would install" not in capsys.readouterr().out
    assert not registry.calls


def test_only_the_declaring_dockerfile_sets_the_runner_release() -> None:
    """A uv tag in another Dockerfile is an image pin, not what the runners install."""
    assert cooldown.runner_uv_ref({"Dockerfile": _dockerfile(_PY_REF, _UV_REF)}) == _UV_RUNNER_REF
    assert cooldown.runner_uv_ref({"Dockerfile.bff": _dockerfile(_UV_REF)}) is None
    assert cooldown.runner_uv_ref({"Dockerfile": _dockerfile(_PY_REF)}) is None
