"""Structural gate for the SAGE infra-server container image (root ``Dockerfile``).

Fast text assertions over the committed root ``Dockerfile`` -- the always-on guard
that runs in the default suite with no Docker daemon. The heavyweight build/boot
checks (including that ``pg_dump`` actually resolves on ``PATH``) live in the
opt-in ``test_container_smoke`` module.

The runtime image carries the Postgres client (``pg_dump``) because the in-VNet
maintenance job runs this image and its whole-vault teardown takes a
``pg_dump`` schema snapshot before destroying anything. The client major must
track the Flexible Server major: an older client refuses to dump a newer server,
which would fail the snapshot and abort the teardown.
``test_pg_client_major_matches_flexible_server`` binds the image to the major
declared in ``versions.json``, so a future server-version bump that forgets the
image is caught here. The template's own agreement with that declaration is a
separate check, in ``tests/infra/test_shared_version_parity.py``.
"""

from pathlib import Path

from scripts.dockerfile_image_refs import (
    digest_without_readable_tag,
    external_image_refs,
    image_names,
    unpinned,
)
from tests.helpers.versions import postgres_client_major

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DOCKERFILE = _REPO_ROOT / "Dockerfile"


def _dockerfile_text() -> str:
    return _DOCKERFILE.read_text()


def _runtime_stage_text() -> str:
    """The Dockerfile text from the runtime ``FROM ... AS runtime`` onward.

    The runtime image copies only the venv, model cache, and source from the
    builder -- never the builder's apt-installed system binaries -- so a package
    the runtime job needs must be installed in this segment, not the builder.
    """
    text = _dockerfile_text()
    marker = "AS runtime"
    idx = text.find(marker)
    assert idx != -1, "no `AS runtime` stage in the Dockerfile"
    return text[idx:]


def test_dockerfile_sage_exists() -> None:
    assert _DOCKERFILE.is_file(), "Dockerfile is missing at the repository root"


def test_installs_postgresql_client() -> None:
    text = _dockerfile_text()
    assert "apt-get install" in text, "no apt package install layer (pg_dump would be absent)"
    assert "postgresql-client-" in text, "the Postgres client (pg_dump) is not installed"


def test_pg_client_major_matches_flexible_server() -> None:
    # Anti-drift: the client major must equal the Flexible Server major so pg_dump
    # never refuses a newer-server dump. A future server bump that forgets the
    # image, or a client pinned to the older Debian stock major, reds this gate.
    #
    # Read from the runtime stage, not the whole file. Pairing a whole-file
    # version check with the sibling gate's unversioned runtime-stage check
    # leaves a gap between them: a matching major installed in the builder and a
    # stale one in the runtime stage satisfies both, and the shipped image is the
    # runtime stage.
    major = postgres_client_major()
    assert f"postgresql-client-{major}" in _runtime_stage_text(), (
        f"the runtime stage must install postgresql-client-{major} to match the Flexible "
        f"Server major {major} (versions.json postgres.deploy_major)"
    )


def test_pg_client_installed_in_runtime_stage() -> None:
    # A builder-only install would never reach the shipped image: the runtime
    # stage copies the venv and source but not the builder's apt binaries.
    assert "postgresql-client-" in _runtime_stage_text(), (
        "the Postgres client must be installed in the runtime stage, not only the builder"
    )


def test_installs_ocr_extra() -> None:
    # The scanned-PDF OCR pre-pass needs the ocrmypdf Python package, which lives
    # in the optional [ocr] extra. A base-only sync ships an image that raises on
    # the lazy `import ocrmypdf` and surfaces a generic internal_error.
    text = _dockerfile_text()
    assert "--extra ocr" in text, (
        "the runtime image must `uv sync` the [ocr] extra so ocrmypdf is present"
    )


def test_installs_ocr_binaries_in_runtime_stage() -> None:
    # ocrmypdf shells out to tesseract (OCR engine + English data) and ghostscript
    # (gs). They must be apt-installed in the RUNTIME stage: a builder-only install
    # never reaches the shipped image (the runtime copies the venv/source, not the
    # builder's apt binaries), exactly like the postgresql-client gate above.
    runtime = _runtime_stage_text()
    for pkg in ("tesseract-ocr", "tesseract-ocr-eng", "ghostscript"):
        assert pkg in runtime, (
            f"{pkg} is not installed in the runtime stage; scanned-PDF OCR would fail on cloud"
        )


def test_runtime_apt_layer_consumes_a_refresh_key() -> None:
    # The apt layer resolves from moving Debian indexes, but its build-cache key
    # is only the base digest and the RUN text, so a warm layer cache would serve
    # the same packages indefinitely and hold back published security fixes.
    # A refresh build arg consumed by that RUN bounds how stale it can get. The
    # ARG must sit in the runtime stage ahead of the RUN: declared anywhere else,
    # the value never reaches the layer and the cache key never moves.
    runtime = _runtime_stage_text()
    arg = runtime.find("ARG APT_REFRESH")
    assert arg != -1, "the runtime stage declares no APT_REFRESH build arg"
    install = runtime.find("apt-get install")
    assert install != -1, "no apt package install layer in the runtime stage"
    run = runtime.rfind("\nRUN ", 0, install)
    assert run != -1, "the apt install is not inside a RUN instruction"
    assert arg < run, "APT_REFRESH is declared after the apt RUN, so it cannot key it"
    end = runtime.find("\n\n", install)
    assert "${APT_REFRESH" in runtime[run : end if end != -1 else None], (
        "the apt RUN does not reference APT_REFRESH"
    )


def test_runtime_nonroot_user() -> None:
    text = _dockerfile_text()
    assert "useradd" in text, "no non-root user is created"
    user_directives = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("USER ")]
    # A forgotten USER directive, or a trailing escalation back to root, defeats
    # the non-root guarantee -- and would silently let the apt layer's root
    # context persist into the running process.
    assert user_directives, "no USER directive"
    assert user_directives[-1] == "USER sage", f"last USER directive is not sage: {user_directives}"


def test_entrypoint_is_sage() -> None:
    assert '"sage"' in _dockerfile_text(), "entrypoint is not python -m sage"


# The docs/fs files the running process reads. Each must be COPYed into the
# runtime stage AND re-included in the build context: .dockerignore excludes
# docs/ wholesale. The two halves fail differently -- a missing re-include
# breaks the build, a missing COPY breaks startup -- so both are asserted.
_RUNTIME_DOCS_FS_FILES = (
    "docs/fs/sage/sage_core_config.schema.json",
    "docs/fs/sage/sage_core_api.openapi.yaml",
    "docs/fs/cas_app_api.openapi.yaml",
)


def test_runtime_docs_fs_files_are_copied() -> None:
    """Every docs/fs file the process reads is COPYed to the path it reads
    from: <repo-root>/docs/fs/..., which is /opt/sage in the image.
    """
    runtime = _runtime_stage_text()
    for relative in _RUNTIME_DOCS_FS_FILES:
        assert f"COPY {relative} /opt/sage/{relative}" in runtime, (
            f"{relative} is not COPYed into the runtime stage; the process reads it at startup"
        )


def test_runtime_docs_fs_files_survive_the_dockerignore() -> None:
    """Each COPYed docs/fs file has a matching re-include in .dockerignore.

    A drift guard, not a correctness proof: this asserts the two source files
    agree, so a pattern that is wrong in both stays green. Whether the build
    context actually admits the file is decided by Docker's own ignore matcher
    at build time -- the gate of record is the image build (a COPY of an
    excluded path fails it outright), with SMK-007 proving the file resolves
    inside the built image.
    """
    ignore_lines = [ln.strip() for ln in (_REPO_ROOT / ".dockerignore").read_text().splitlines()]
    for relative in _RUNTIME_DOCS_FS_FILES:
        assert f"!{relative}" in ignore_lines, (
            f"{relative} is COPYed but not re-included in .dockerignore; the build would fail"
        )


def test_base_images_are_digest_pinned() -> None:
    """Every external image this Dockerfile resolves is pinned to a digest.

    A floating tag lets two builds of the same commit start from different
    bases. That matters here beyond ordinary reproducibility: the deploy
    pipeline no longer smokes the image it pushes, resting instead on the CI run
    for that commit having built from the same bases and the same locked
    dependency sets.

    The pins do not deliver byte-equality and this gate does not claim it -- the
    apt layer floats, and is shared between the two builds only while the
    layer cache serves it, which is at most the same UTC day. What a moving
    base would break is the weaker guarantee the skip actually rests on, and it
    would break it silently.
    """
    refs = external_image_refs(_dockerfile_text())

    # Non-vacuity. A scan that quietly matched nothing would satisfy every
    # assertion below, so pin the images this file is known to resolve. Named
    # without their digests, which move on every routine base bump.
    assert image_names(refs) == {"python", "ghcr.io/astral-sh/uv"} and len(refs) == 2, (
        "the image-reference scan lost a known site; this Dockerfile resolves a\n"
        "Python base and the uv binary, so a scan finding anything else has\n"
        f"stopped reaching them: {sorted(refs)}"
    )

    floating = unpinned(refs)
    assert not floating, (
        f"these image references float and must carry an @sha256: digest: {floating}"
    )

    untagged = digest_without_readable_tag(refs)
    assert not untagged, (
        "a digest pin must keep its readable tag (`name:tag@sha256:...`) so the "
        f"version stays legible to a reader and to the version gates: {untagged}"
    )


def test_image_ref_scan_collects_bare_untagged_references() -> None:
    """A reference with no tag and no registry host is still external.

    ``FROM debian`` resolves to ``debian:latest`` -- the hardest-floating shape
    there is -- while carrying neither the ``:`` nor the ``/`` an earlier
    recognizer keyed on. It was dropped before the pin check ever saw it, so the
    gate reported clean on the one form it most needed to catch.
    """
    text = (
        "ARG PYTHON_IMAGE=python:3.14-slim@sha256:aa\n"
        "FROM ${PYTHON_IMAGE} AS builder\n"
        "FROM debian AS extras\n"
        "COPY --from=alpine /bin/sh /sh\n"
    )
    refs = external_image_refs(text)
    assert refs.get("FROM debian") == "debian"
    assert refs.get("COPY --from=alpine") == "alpine"
    assert set(unpinned(refs)) == {"FROM debian", "COPY --from=alpine"}


def test_image_ref_scan_folds_instruction_keyword_case() -> None:
    """A lowercase instruction keyword is still an instruction.

    Dockerfile keywords are case-insensitive and Dependabot's parser reads them
    that way, so a case-sensitive scan drops a lowercase pin from *both* gates at
    once: the pinning check never sees it float, and the visibility check never
    sees it at all. The per-file reference counts do not cover the gap either --
    they notice a known site being converted, not an unknown-cased site being
    added alongside them.
    """
    text = (
        "from python:3.14-slim@sha256:aa AS builder\n"
        "copy --from=ghcr.io/astral-sh/uv:0.12.10 /uv /usr/local/bin/uv\n"
    )

    refs = external_image_refs(text)

    assert refs.get("FROM python:3.14-slim@sha256:aa") == "python:3.14-slim@sha256:aa"
    assert refs.get("COPY --from=ghcr.io/astral-sh/uv:0.12.10") == "ghcr.io/astral-sh/uv:0.12.10"


def test_image_ref_scan_excludes_stages_args_and_scratch() -> None:
    """The three things that are not registry references stay excluded.

    The inverted discriminator over-collects rather than under-collects, so
    these are the cases that keep it from flagging every multi-stage build.
    """
    text = (
        "ARG PYTHON_IMAGE=python:3.14-slim@sha256:aa\n"
        "FROM ${PYTHON_IMAGE} AS Builder\n"
        "FROM scratch AS empty\n"
        "COPY --from=builder /opt /opt\n"
        "COPY --from=empty /x /x\n"
    )
    assert set(external_image_refs(text)) == {"ARG PYTHON_IMAGE"}
