#!/usr/bin/env python3
"""Hold changed container-image pins, and the runners' uv, to the Dependabot cooldown.

``.github/dependabot.yml`` gives the ``docker`` ecosystem a cooldown: a release
is not proposed until it has been public for ``cooldown.default-days`` days, so
a compromised or broken image has time to be reported and pulled upstream
before it reaches a pull request here. Dependabot can apply that only where the
registry tells it when a tag was published. Docker Hub does; ghcr.io does not,
and for an image hosted there Dependabot says in the pull request body that the
cooldown could not be applied and proposes the newest tag at once. The
configuration still reads as enforced, and the workflow lint that audits it
checks only that the setting is present.

This check enforces the cooldown itself, for every image reference a change
introduces in a Dockerfile the docker block covers, whatever proposed the
change:

1. The day count is read from the ``docker`` block of ``dependabot.yml`` in
   the tree under check. It is never restated here. Dependabot reads the same
   setting from the default branch, so the two can differ only on a change
   that edits the setting itself; the run prints the count it applied. A
   missing or malformed setting is an error, not a default, and so is a docker
   block for any directory other than the repository root, which is the only
   one scanned.
2. The root files Dependabot's docker ecosystem reads -- any whose name
   contains ``dockerfile`` or ``containerfile``, case-insensitively -- are read
   at the base and head revisions. A reference present at the head and absent
   from every base file is a change, including a new digest under an unchanged
   tag; a reference moved between files is not, and one introduced in two
   files is checked once. A change that introduces no reference passes without
   contacting a registry.
3. Each introduced reference's publication time is read from its registry,
   anonymously, using the first of these that the registry provides:

   a. the ``org.opencontainers.image.created`` annotation on the manifest the
      reference names -- for a multi-platform image, its index;
   b. for an index without it, the same annotation on the ``linux/amd64``
      manifest -- the platform the image builds here target, so for a tag
      that is re-pushed per platform the time reported is that platform's;
   c. the ``created`` field of that manifest's image configuration.

   The annotation is the publisher's own statement of when the image was
   built for release, and is what the build tooling behind ghcr.io-hosted
   images such as uv sets. The configuration's ``created`` is present on
   essentially every image but is a build timestamp, so it comes last. No
   source outside the registry (an upstream release page, say) is consulted:
   the registry answers for both registries this repository pins from, and a
   per-image fallback would be a second definition of "published" to keep in
   step with the first.

4. A reference published less than the cooldown before the check runs fails,
   naming the reference, its publication time and the moment it becomes
   eligible. A reference whose publication time cannot be read fails as well,
   saying so: an unknown age is not evidence of a sufficient one. A failed run
   passes when re-run at or after the printed eligibility time, with nothing
   else changed: a time is printed to the microsecond whenever it has a
   fractional second, so the printed instant is never earlier than the one the
   verdict compares against.

5. ``--exception-granted`` records an owner's decision that a change should
   land inside the cooldown, typically a security fix the newest image carries.
   Each reference inside the cooldown is still listed, marked ``EXEMPT``, with
   its publication time and eligibility time, and the run ends by saying the
   exception was granted; it then passes. The exception covers only a known
   age: a reference whose publication time cannot be read still fails. In the
   workflow the flag is set from the ``cooldown-exception`` label, read from
   the pull request event's payload rather than from the checked-out tree, so
   the label's value is held by whoever may label pull requests (triage or
   write access). The workflow and this script still run from the pull
   request's merge commit, as the day count is read from it, so a change that
   edits them is judged by its own version of the check: that is a matter for
   review of such a change, not something this check can hold. A re-run of an
   earlier job reuses that event's labels; adding or removing the label starts
   a new run, which reads the current ones.

6. The root ``Dockerfile`` also declares the uv release the workflow runners
   install: each workflow reads the version from the tag on its uv ``FROM``
   line. When that version changes, the release is checked as well, by its tag.
   The image is resolved by digest, so a tag moved ahead of its digest would
   put the runners on a release the image check never saw. uv publishes its
   image as part of each release, so the registry answers for both. The image
   is built shortly before the release is published, so its time leads the
   release's by the length of that build.

Usage::

    python -m scripts.check_image_cooldown --base origin/main
    python -m scripts.check_image_cooldown --base <sha> --head <sha>
    python -m scripts.check_image_cooldown --base <sha> --head <sha> --as-of 2026-12-07T11:29:23Z
    python -m scripts.check_image_cooldown --base origin/main --exception-granted

``--head`` defaults to the working tree. ``--as-of`` evaluates the cooldown at
a given moment instead of now, to reproduce an earlier verdict -- with the day
count the tree under check holds, which matches the earlier one only while that
setting is unchanged.

Exit status is 0 when every reference checked is eligible (or there is
none), or is inside the cooldown with the exception granted; 1 when any other
reference is not eligible; and 2 when the configuration or the revisions
cannot be read.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple

import yaml

from scripts.dockerfile_image_refs import external_image_refs

CREATED_ANNOTATION: Final = "org.opencontainers.image.created"
EXCEPTION_GRANTED_LINE: Final = "cooldown exception granted: references inside the cooldown pass"

_ACCEPT_MANIFESTS: Final = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)
_DOCKER_HUB: Final = "registry-1.docker.io"
_HTTP_TIMEOUT_SECONDS: Final = 30

# RFC 3339 with an optional fractional part of any length. Registries emit
# nanoseconds (``.290103168Z``) and a datetime holds microseconds, so the
# fraction is cut to six digits here rather than left to the parser. The
# pattern checks shape only; calendar validity is ``fromisoformat``'s check.
_TIMESTAMP_RE: Final = re.compile(
    r"^(?P<base>\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2})"
    r"(?:\.(?P<fraction>\d+))?"
    r"(?P<zone>[Zz]|[+-]\d{2}:\d{2})$"
)
# The uv line of the file that declares the runners' version, in the form the
# workflows' versions preludes accept; they fail on any other.
_RUNNER_UV_DOCKERFILE: Final = "Dockerfile"
_RUNNER_UV_RE: Final = re.compile(
    r"^FROM (ghcr\.io/astral-sh/uv:[0-9]+\.[0-9]+\.[0-9]+)@sha256:", re.MULTILINE
)
_CHALLENGE_PARAM_RE: Final = re.compile(r'(\w+)="([^"]*)"')
# The names Dependabot's docker ecosystem fetches from its directory.
_DOCKERFILE_NAME_RE: Final = re.compile(r"dockerfile|containerfile", re.IGNORECASE)


class ConfigurationError(Exception):
    """The cooldown setting or a revision could not be read."""


class PublicationTimeUnavailable(Exception):
    """The registry did not yield a usable publication time for a reference."""


class Response(NamedTuple):
    """One HTTP response: status, lowercased header names, body bytes."""

    status: int
    headers: dict[str, str]
    body: bytes


Fetch = Callable[[str, dict[str, str]], Response]


@dataclass(frozen=True)
class ImageReference:
    """Where a reference lives: registry host, repository path, tag or digest."""

    registry: str
    repository: str
    reference: str


VerdictState = Literal["eligible", "young", "unavailable"]


@dataclass(frozen=True)
class Verdict:
    """The outcome for one reference, with the line that reports it.

    ``state`` is what was found; ``ok`` is whether it passes, which for a
    ``young`` reference depends on whether the exception was granted.
    """

    ref: str
    ok: bool
    message: str
    state: VerdictState


# --------------------------------------------------------------------------
# Configuration and revisions
# --------------------------------------------------------------------------


def read_cooldown_days(path: Path) -> int:
    """The docker ecosystem's ``cooldown.default-days`` from ``dependabot.yml``."""
    try:
        config = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigurationError(f"cannot read {path}: {exc}") from exc
    updates = config.get("updates") if isinstance(config, dict) else None
    blocks = [
        block
        for block in (updates if isinstance(updates, list) else [])
        if isinstance(block, dict) and block.get("package-ecosystem") == "docker"
    ]
    if not blocks:
        raise ConfigurationError(f"{path} has no docker package-ecosystem block")
    for block in blocks:
        directories = block.get("directories") or [block.get("directory")]
        if directories != ["/"]:
            raise ConfigurationError(
                f"{path}: a docker block covers {directories!r}; only the repository root "
                "is scanned"
            )
    days: set[int] = set()
    for block in blocks:
        cooldown = block.get("cooldown")
        value = cooldown.get("default-days") if isinstance(cooldown, dict) else None
        # bool is an int subclass; `default-days: true` is not a day count.
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ConfigurationError(
                f"{path}: docker block has no usable cooldown.default-days ({value!r})"
            )
        days.add(value)
    if len(days) != 1:
        raise ConfigurationError(f"{path}: docker blocks disagree on cooldown days {sorted(days)}")
    return days.pop()


def _git(repo: Path, *args: str) -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise ConfigurationError(f"git {' '.join(args)} failed: {exc.stderr.strip()}") from exc


def dockerfiles_at(repo: Path, rev: str | None) -> dict[str, str]:
    """The root Dockerfiles at ``rev``, or in the working tree if ``None``."""
    if rev is None:
        return {
            path.name: path.read_text()
            for path in sorted(repo.iterdir())
            if _DOCKERFILE_NAME_RE.search(path.name) and path.is_file()
        }
    # Resolve the revision to a commit id first, so a value that begins with
    # "-" is read as a revision rather than as an option of a later command.
    commit = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").strip()
    names = _git(repo, "ls-tree", "--name-only", commit).splitlines()
    return {
        name: _git(repo, "show", f"{commit}:{name}")
        for name in sorted(names)
        if _DOCKERFILE_NAME_RE.search(name)
    }


def changed_image_refs(base: dict[str, str], head: dict[str, str]) -> list[str]:
    """References in ``head``'s Dockerfiles that no ``base`` Dockerfile carries."""
    known = {ref for text in base.values() for ref in external_image_refs(text).values()}
    introduced: list[str] = []
    for name in sorted(head):
        for ref in external_image_refs(head[name]).values():
            if ref not in known and ref not in introduced:
                introduced.append(ref)
    return introduced


def runner_uv_ref(dockerfiles: dict[str, str]) -> str | None:
    """The uv release the workflows install, as a tag-only image reference."""
    match = _RUNNER_UV_RE.search(dockerfiles.get(_RUNNER_UV_DOCKERFILE, ""))
    return match[1] if match else None


# --------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------


def parse_reference(ref: str) -> ImageReference:
    """Split an image reference into registry, repository and tag-or-digest."""
    name, _, digest = ref.partition("@")
    first, slash, rest = name.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost"):
        registry, path = first, rest
    else:
        registry, path = _DOCKER_HUB, name
    if registry == "docker.io":
        registry = _DOCKER_HUB
    prefix, _, last = path.rpartition("/")
    last, _, tag = last.partition(":")
    repository = f"{prefix}/{last}" if prefix else last
    if registry == _DOCKER_HUB and "/" not in repository:
        repository = f"library/{repository}"
    return ImageReference(registry, repository, digest or tag or "latest")


def parse_timestamp(value: object) -> datetime:
    """An RFC 3339 timestamp as an aware UTC datetime; anything else is unavailable."""
    match = _TIMESTAMP_RE.match(value) if isinstance(value, str) else None
    if match is None:
        raise PublicationTimeUnavailable(f"unparseable timestamp {value!r}")
    fraction = (match["fraction"] or "")[:6].ljust(6, "0")
    zone = "+00:00" if match["zone"] in ("Z", "z") else match["zone"]
    text = f"{match['base'].replace('t', 'T').replace(' ', 'T')}.{fraction}{zone}"
    try:
        return datetime.fromisoformat(text).astimezone(UTC)
    except ValueError as exc:
        raise PublicationTimeUnavailable(f"invalid timestamp {value!r}: {exc}") from exc


def _urllib_fetch(url: str, headers: dict[str, str]) -> Response:
    # Registry and token URLs, including a token realm the registry names, are
    # only ever fetched over https; no other scheme reaches urlopen.
    if not url.startswith("https://"):
        raise PublicationTimeUnavailable(f"refusing a non-https URL {url!r}")
    request = urllib.request.Request(url)  # noqa: S310 -- scheme checked above
    for key, value in headers.items():
        # The bearer token is for the registry alone. Blob requests redirect to
        # a storage host that refuses (or must not see) it, and urllib carries
        # ordinary headers across a redirect but not unredirected ones.
        if key == "Authorization":
            request.add_unredirected_header(key, value)
        else:
            request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT_SECONDS) as reply:  # noqa: S310
            return Response(
                reply.status, {k.lower(): v for k, v in reply.headers.items()}, reply.read()
            )
    except urllib.error.HTTPError as exc:
        return Response(exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read())
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise PublicationTimeUnavailable(f"cannot reach {url}: {exc}") from exc


class RegistryClient:
    """Reads manifests and image configurations anonymously over the registry API."""

    def __init__(self, fetch: Fetch = _urllib_fetch) -> None:
        self._fetch = fetch
        self._tokens: dict[tuple[str, str], str] = {}

    def _token(self, image: ImageReference, challenge: str) -> str:
        scheme, _, params_text = challenge.partition(" ")
        params = dict(_CHALLENGE_PARAM_RE.findall(params_text))
        if scheme.lower() != "bearer" or "realm" not in params:
            raise PublicationTimeUnavailable(f"unsupported registry challenge {challenge!r}")
        query = {"scope": f"repository:{image.repository}:pull"}
        if "service" in params:
            query["service"] = params["service"]
        url = f"{params['realm']}?{urllib.parse.urlencode(query)}"
        reply = self._fetch(url, {})
        if reply.status != 200:
            raise PublicationTimeUnavailable(f"token request answered HTTP {reply.status}")
        body = _json(reply.body, url)
        token = body.get("token") or body.get("access_token")
        if not isinstance(token, str) or not token:
            raise PublicationTimeUnavailable(
                f"token request to {params['realm']} returned no token"
            )
        return token

    def _get_json(self, image: ImageReference, url: str, accept: str | None) -> dict[str, Any]:
        key = (image.registry, image.repository)
        for _attempt in range(2):
            headers = {"Accept": accept} if accept else {}
            if key in self._tokens:
                headers["Authorization"] = f"Bearer {self._tokens[key]}"
            reply = self._fetch(url, headers)
            challenge = reply.headers.get("www-authenticate")
            if reply.status == 401 and challenge and key not in self._tokens:
                self._tokens[key] = self._token(image, challenge)
                continue
            if reply.status != 200:
                raise PublicationTimeUnavailable(f"registry answered HTTP {reply.status} for {url}")
            return _json(reply.body, url)
        raise PublicationTimeUnavailable(f"registry refused the token for {url}")

    def _manifest(self, image: ImageReference, reference: str) -> dict[str, Any]:
        url = f"https://{image.registry}/v2/{image.repository}/manifests/{reference}"
        return self._get_json(image, url, _ACCEPT_MANIFESTS)

    def publication_time(self, ref: str) -> datetime:
        """When ``ref`` was published, by the source order in the module docstring."""
        try:
            return self._publication_time(ref)
        except (KeyError, TypeError, AttributeError) as exc:
            # A registry answer of an unexpected shape is an unknown time, the
            # same verdict as a missing one, not a crash of the whole run.
            raise PublicationTimeUnavailable(
                f"malformed registry answer ({type(exc).__name__}: {exc})"
            ) from exc

    def _publication_time(self, ref: str) -> datetime:
        image = parse_reference(ref)
        manifest = self._manifest(image, image.reference)
        created = _annotation(manifest)
        if created is not None:
            return parse_timestamp(created)
        if "manifests" in manifest:
            manifest = self._manifest(image, _platform_digest(manifest))
            created = _annotation(manifest)
            if created is not None:
                return parse_timestamp(created)
        config_digest = (manifest.get("config") or {}).get("digest")
        if not isinstance(config_digest, str):
            raise PublicationTimeUnavailable("manifest names no image configuration")
        url = f"https://{image.registry}/v2/{image.repository}/blobs/{config_digest}"
        config = self._get_json(image, url, None)
        if "created" not in config:
            raise PublicationTimeUnavailable(
                f"no {CREATED_ANNOTATION} annotation and no configuration created time"
            )
        return parse_timestamp(config["created"])


def _json(body: bytes, url: str) -> dict[str, Any]:
    try:
        parsed = json.loads(body)
    except ValueError as exc:
        raise PublicationTimeUnavailable(f"{url} did not return JSON") from exc
    if not isinstance(parsed, dict):
        raise PublicationTimeUnavailable(f"{url} did not return a JSON object")
    return parsed


def _annotation(manifest: dict[str, Any]) -> object | None:
    annotations = manifest.get("annotations")
    return annotations.get(CREATED_ANNOTATION) if isinstance(annotations, dict) else None


def _platform_digest(index: dict[str, Any]) -> str:
    for entry in index.get("manifests") or []:
        platform = entry.get("platform") or {}
        if platform.get("os") == "linux" and platform.get("architecture") == "amd64":
            return str(entry["digest"])
    raise PublicationTimeUnavailable("index has no linux/amd64 manifest")


# --------------------------------------------------------------------------
# Verdicts and entry point
# --------------------------------------------------------------------------


def _fmt(moment: datetime) -> str:
    # Never truncate: a time cut to the whole second can be earlier than the
    # one the verdict compares, and a re-run at it would still fail.
    moment = moment.astimezone(UTC)
    pattern = "%Y-%m-%dT%H:%M:%S.%fZ" if moment.microsecond else "%Y-%m-%dT%H:%M:%SZ"
    return moment.strftime(pattern)


def evaluate(
    refs: Iterable[str],
    days: int,
    as_of: datetime,
    resolve: Callable[[str], datetime],
    *,
    exception_granted: bool = False,
) -> list[Verdict]:
    """One verdict per reference: eligible once ``days`` have passed since publication.

    With ``exception_granted`` a reference inside the cooldown passes, marked
    ``EXEMPT``; one whose publication time is unavailable still fails.
    """
    verdicts: list[Verdict] = []
    for ref in refs:
        try:
            published = resolve(ref)
        except PublicationTimeUnavailable as exc:
            message = f"FAIL {ref}: publication time unavailable: {exc}"
            verdicts.append(Verdict(ref, False, message, "unavailable"))
            continue
        eligible = published + timedelta(days=days)
        if eligible > as_of:
            mark = "EXEMPT" if exception_granted else "FAIL"
            message = (
                f"{mark} {ref}: published {_fmt(published)}, inside the {days}-day cooldown; "
                f"eligible from {_fmt(eligible)}"
            )
            verdicts.append(Verdict(ref, exception_granted, message, "young"))
        else:
            message = f"ok   {ref}: published {_fmt(published)}, eligible since {_fmt(eligible)}"
            verdicts.append(Verdict(ref, True, message, "eligible"))
    return verdicts


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base", required=True, help="revision the change is compared with")
    parser.add_argument("--head", default=None, help="revision under check (default: working tree)")
    parser.add_argument("--as-of", default=None, help="RFC 3339 time to evaluate at (default: now)")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="repository root")
    parser.add_argument("--dependabot", type=Path, default=None, help="dependabot.yml path")
    parser.add_argument(
        "--exception-granted",
        action="store_true",
        help="pass references inside the cooldown; an unknown publication time still fails",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, *, fetch: Fetch | None = None) -> int:
    """Run the check; see the module docstring for exit statuses."""
    args = _parse_args(argv)
    config = args.dependabot or args.repo / ".github" / "dependabot.yml"
    try:
        days = read_cooldown_days(config)
        as_of = parse_timestamp(args.as_of) if args.as_of else datetime.now(UTC)
        base = dockerfiles_at(args.repo, args.base)
        head = dockerfiles_at(args.repo, args.head)
    except (ConfigurationError, PublicationTimeUnavailable) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    refs = changed_image_refs(base, head)
    runner_uv = runner_uv_ref(head)
    if runner_uv is not None and runner_uv != runner_uv_ref(base):
        print(f"the workflow runners would install {runner_uv}")
        if runner_uv not in refs:
            refs.append(runner_uv)
    print(f"cooldown: {days} days (docker block of {config}); evaluated at {_fmt(as_of)}")
    if not refs:
        print("no image pin changed; nothing to check")
        return 0
    client = RegistryClient(fetch) if fetch is not None else RegistryClient()
    verdicts = evaluate(
        refs, days, as_of, client.publication_time, exception_granted=args.exception_granted
    )
    for verdict in verdicts:
        print(verdict.message)
    passed = all(verdict.ok for verdict in verdicts)
    if passed and any(verdict.state == "young" for verdict in verdicts):
        print(EXCEPTION_GRANTED_LINE)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
