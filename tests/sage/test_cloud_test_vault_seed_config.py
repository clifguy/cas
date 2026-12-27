"""Validate the hosted validation-vault request and deployment defaults.

The request body declares the vault id used by the validation driver, workflow,
preflight examples, runbooks and request paths. An inventory checks that these
references agree and that each tracked occurrence has a matching check.

The source root has its own consistency check across Bicep, the runtime model
and schema, the maintenance job's environment fallback and operator docs.
"""

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from sage.config import StackDocumentStoreConfig, VaultConfig
from sage.maintenance._cloud_env import config_from_env

_REPO_ROOT = Path(__file__).resolve().parents[2]

SEED_CONFIG_PATH = _REPO_ROOT / "deploy" / "test-vault" / "vault_config.yaml"
VALIDATE_DRIVER_PATH = _REPO_ROOT / "deploy" / "sharepoint_validate.py"
DEPLOYMENT_DOC_PATH = _REPO_ROOT / "docs" / "process" / "azure-deployment.md"
VALIDATE_WORKFLOW_PATH = _REPO_ROOT / ".github" / "workflows" / "sharepoint-validate.yml"
RUNBOOK_PATH = _REPO_ROOT / "docs" / "process" / "sharepoint-vault-source.md"
POSTGRES_BOOTSTRAP_DOC_PATH = _REPO_ROOT / "docs" / "process" / "postgres-entra-bootstrap.md"
PROJECT_POLICY_PATH = _REPO_ROOT / "docs/development/project-policy.md"
COHORT_TEMPLATES_PATH = _REPO_ROOT / "docs/development/operations/references/cohort-templates.md"
SMOKE_PROCEDURE_PATH = _REPO_ROOT / "docs" / "development" / "operations" / "smoke-test.md"
SAGE_MIGRATION_PATH = _REPO_ROOT / "docs" / "sage-skill" / "migration.md"
CORE_CONFIG_SCHEMA_PATH = _REPO_ROOT / "docs" / "fs" / "sage" / "sage_core_config.schema.json"
INFRA_DIR = _REPO_ROOT / "infra"
MAIN_BICEP_PATH = INFRA_DIR / "main.bicep"
BICEPPARAM_EXAMPLE_PATH = INFRA_DIR / "main.bicepparam.example"
BICEPPARAM_PATH = INFRA_DIR / "main.bicepparam"

# A Bicep declaration of vaultSourceRootPath *with* a default. A declaration
# without one (a module that is always handed the value) is not a replica.
_BICEP_ROOT_DEFAULT_RE = re.compile(
    r"^param\s+vaultSourceRootPath\s+string\s*=\s*'([^']*)'\s*$", re.MULTILINE
)

# Match a configuration upload target regardless of the configured source root.
_RUNBOOK_CONFIG_UPLOAD_RE = re.compile(r"""root:/(?:[^/"'`\r\n]+/)+vault_config\.yaml:/content\b""")


# The runbook's backticked `<root>/<vault_id>/` folder mentions, anchored on the
# resolved root default so a backticked repository path (`deploy/test-vault/`)
# is a non-match rather than a misdiagnosed replica. A folder mention under a
# *stale* root is then not captured either, and surfaces as an unanchored
# occurrence of the id in the sweep below -- still a failure, at the right line.
def _runbook_folder_re(root: str) -> re.Pattern[str]:
    return re.compile(rf"`{re.escape(root)}/([^/`<>\s]+)/`")


# The runbook's exported SP_VALIDATE_VAULT_ID, anchored on the export line.
_RUNBOOK_EXPORT_VAULT_RE = re.compile(r"^\s*export\s+SP_VALIDATE_VAULT_ID=(\S+)", re.MULTILINE)

# A prose statement of what the vault-source root defaults to, in the forms the
# docs use: the parameter name (or "root path") followed by "default(s) to/is"
# and a quoted value (Markdown backticks or Bicep-comment single quotes), or
# "the default `<root>` root ... `vaultSourceRootPath`". Every form spans the
# parameter's name, so a *site* (the name within reach of the word "default")
# is either inside a statement's span or unread -- the containment the
# per-document check asserts.
_ROOT_DEFAULT_STATEMENT_RES = (
    re.compile(r"`?<?vaultSourceRootPath>?`?\s+defaults?\s+(?:to|is)\s+[`']([^`'\s]+)[`']"),
    re.compile(r"\bdefault\s+`([^`\s]+)`\s+root\b[^`]{0,40}`vaultSourceRootPath`"),
    re.compile(r"\broot path defaults?\s+to\s+[`']([^`'\s]+)[`']"),
)
_ROOT_DEFAULT_DOCS = (RUNBOOK_PATH, BICEPPARAM_EXAMPLE_PATH, BICEPPARAM_PATH)
# The parameter's name, or the prose "root path". The one spelling excluded is
# the placeholder used as a path segment (`<vaultSourceRootPath>/...`), which
# describes the tree's shape rather than stating a default.
_ROOT_PARAM_NAME_RE = re.compile(r"vaultSourceRootPath(?!>/)|\broot path\b")
_DEFAULT_WORD_RE = re.compile(r"\bdefaults?\b")
# How far, in characters, the word "default" may sit from the parameter's name
# and still be the same statement. Whitespace counts, so a statement reflowed
# across a line break is still within reach.
_ROOT_STATEMENT_REACH = 60

# Bare prose mentions of the vault id, in the phrase forms the docs use:
# "`<id>` vault", "includes `<id>`" (what list_vaults returns), "confirm `<id>`",
# and "exactly `<id>`". Wording is pinned here, narrowly and deliberately: a
# bare mention has no structural anchor, and the alternative is not checking it.
# The completeness controls below keep a mention in an unlisted form from being
# skipped silently.
_MENTION_HOSTED_RE = re.compile(r"\bhosted\s+`([^`\s]+)`")
_MENTION_VAULT_RE = re.compile(r"`([^`\s]+)`\s+vault\b")
_MENTION_INCLUDES_RE = re.compile(r"\bincludes\s+`([^`\s]+)`")
_MENTION_CONFIRM_RE = re.compile(r"\bconfirm\s+`([^`\s]+)`")
_MENTION_EXACTLY_RE = re.compile(r"\bexactly\s+`([^`\s]+)`")
# The hosted deployment row names the grant target, independently of the local row.
_SMOKE_HOSTED_VAULT_RE = re.compile(r"^\| Hosted SAGE[^|]*\| `([^`\s]+)` \|", re.MULTILINE)

# Check the request body's id and the paths under that vault.
_SEED_ID_LINE_RE = re.compile(r"^\s*id:\s*(\S+)\s*$", re.MULTILINE)
_SEED_ROOTS_RE = re.compile(
    r"^\s*(?:storage_root|brain_root):\s*\S*/([^/\s]+)/[^/\s]+\s*$", re.MULTILINE
)

# The single id a documented PREFLIGHT_EXPECTED_VAULTS value carries, in either
# spelling. Used to anchor the occurrence; the value's completeness is asserted
# separately with the wider _PREFLIGHT_EXPECTED_RE below.
_PREFLIGHT_VALUE_RE = re.compile(
    r"PREFLIGHT_EXPECTED_VAULTS(?:\s+--env\s+\"\$ENVIRONMENT\"\s+--body\s+\"|=)([^\"\s\\,]+)"
)

# The startup banner's own "vaults loaded (N): <ids>" line (sage/startup_banner.py),
# quoted by the bootstrap doc as what the operator should see in the logs.
_VAULTS_LOADED_RE = re.compile(r"vaults loaded \(\d+\):\s*([^\s,]+)")

# The CI harness's job-level SP_VALIDATE_VAULT_ID, as a YAML key.
_WORKFLOW_ENV_VAULT_RE = re.compile(r"^\s*SP_VALIDATE_VAULT_ID:\s*(\S+)\s*$", re.MULTILINE)

# The driver's fallback --vault-id, anchored on the environment variable name.
_DRIVER_DEFAULT_VAULT_RE = re.compile(
    r"os\.environ\.get\(\s*\"SP_VALIDATE_VAULT_ID\"\s*,\s*\"([^\"]+)\"\s*\)"
)

# The id quoted inside the --vault-id help string. Anchored on the help text
# itself rather than searched for anywhere in the file: a bare substring check
# would be satisfied by the same id appearing in an unrelated line, which is the
# one thing a help-text-staleness check must not accept.
_DRIVER_HELP_VAULT_RE = re.compile(r"help=\"[^\"]*\$SP_VALIDATE_VAULT_ID or '([^']+)'[^\"]*\"")

# Every documented PREFLIGHT_EXPECTED_VAULTS value, however it is written -- as a
# `gh variable set --body` argument or as an inline environment assignment.
_PREFLIGHT_EXPECTED_RE = re.compile(
    r"PREFLIGHT_EXPECTED_VAULTS(?:\s+--env\s+\"\$ENVIRONMENT\"\s+--body\s+\"([^\"]*)\"|=(\S+))"
)


# The inventory: every tracked file outside tests/ that names the seeded vault,
# with the forms it names the id in as (pattern, capture group). Built per run
# rather than held as a constant because one form (the runbook's folder mention)
# is anchored on the resolved root default. The anchored-occurrence test walks
# each entry; the inventory test holds the key set to what the tree contains.
def _vault_id_anchors(root_default: str) -> dict[Path, tuple[tuple[re.Pattern[str], int], ...]]:
    """The forms each inventoried file names the vault id in, as (pattern,
    capture group), for the given resolved root default."""
    return {
        PROJECT_POLICY_PATH: ((_MENTION_HOSTED_RE, 1),),
        COHORT_TEMPLATES_PATH: ((_MENTION_HOSTED_RE, 1),),
        SMOKE_PROCEDURE_PATH: ((_SMOKE_HOSTED_VAULT_RE, 1),),
        SAGE_MIGRATION_PATH: ((_MENTION_VAULT_RE, 1),),
        SEED_CONFIG_PATH: ((_SEED_ID_LINE_RE, 1), (_SEED_ROOTS_RE, 1)),
        VALIDATE_DRIVER_PATH: ((_DRIVER_DEFAULT_VAULT_RE, 1), (_DRIVER_HELP_VAULT_RE, 1)),
        VALIDATE_WORKFLOW_PATH: ((_WORKFLOW_ENV_VAULT_RE, 1), (_MENTION_VAULT_RE, 1)),
        DEPLOYMENT_DOC_PATH: ((_PREFLIGHT_VALUE_RE, 1), (_MENTION_EXACTLY_RE, 1)),
        RUNBOOK_PATH: (
            (_runbook_folder_re(root_default), 1),
            (_RUNBOOK_EXPORT_VAULT_RE, 1),
            (_MENTION_VAULT_RE, 1),
            (_MENTION_INCLUDES_RE, 1),
            (_MENTION_CONFIRM_RE, 1),
        ),
        POSTGRES_BOOTSTRAP_DOC_PATH: ((_VAULTS_LOADED_RE, 1), (_MENTION_INCLUDES_RE, 1)),
    }


# The inventoried files, derived from the anchor table so the two cannot
# disagree. The root passed here only shapes the runbook's folder pattern, which
# the key set does not depend on.
_VAULT_ID_FILES: tuple[Path, ...] = tuple(_vault_id_anchors(root_default=""))


# Top-level sections VaultConfig declares without a default (sage/config.py).
# Each must be present for a config to validate; the optional sections
# (adapter_defaults, abstraction, retrieval_health, timing) carry defaults and
# are intentionally excluded.
REQUIRED_SECTIONS = (
    "vault",
    "document_types",
    "lifecycle",
    "metadata_extraction",
    "edge_inference",
)


def _load_seed_dict() -> dict:
    return yaml.safe_load(SEED_CONFIG_PATH.read_text())


def _seeded_vault_id() -> str:
    return VaultConfig.model_validate(_load_seed_dict()).vault.id


def _bicep_root_defaults() -> dict[Path, str]:
    """Every Bicep file under ``infra/`` that declares a ``vaultSourceRootPath``
    default, mapped to that default. Walks the whole tree so a module default
    is held to the same value as the entry point's -- a module that diverges is
    inert only for as long as the entry point keeps threading the value in.
    """
    return {
        path: match.group(1)
        for path in sorted(INFRA_DIR.rglob("*.bicep"))
        if (match := _BICEP_ROOT_DEFAULT_RE.search(path.read_text())) is not None
    }


def _root_default_replicas() -> dict[str, str]:
    """Every declared default for the vault-source root, keyed by where it lives:
    each Bicep file declaring one, the engine's config
    model and its JSON-schema mirror, and the maintenance job's environment
    fallback (exercised by building the config with the root unset, so the
    fallback is read as behaviour rather than as source text).
    """

    def rel(path: Path) -> str:
        return path.relative_to(_REPO_ROOT).as_posix()

    replicas = {}
    for path, default in _bicep_root_defaults().items():
        replicas[rel(path)] = default
    replicas["sage.config.StackDocumentStoreConfig.root_path"] = (
        StackDocumentStoreConfig.model_fields["root_path"].default
    )
    schema = json.loads(CORE_CONFIG_SCHEMA_PATH.read_text())
    replicas[f"{rel(CORE_CONFIG_SCHEMA_PATH)}#document_store.root_path"] = schema["properties"][
        "document_store"
    ]["properties"]["root_path"]["default"]
    job_env = {
        "PG_FQDN": "pg.example.invalid",
        "PG_DATABASE": "sage",
        "PG_USER": "sage",
        "SHAREPOINT_SITE_ID": "site",
        "SHAREPOINT_DRIVE_ID": "drive",
    }
    replicas["sage.maintenance._cloud_env.config_from_env (SHAREPOINT_ROOT_PATH unset)"] = (
        config_from_env(job_env).document_store.root_path
    )
    return replicas


def _main_bicep_root_default() -> str:
    """The IaC parameter's default -- the referent every other replica is held to."""
    default = _bicep_root_defaults().get(MAIN_BICEP_PATH)
    assert default is not None, (
        f"{MAIN_BICEP_PATH.relative_to(_REPO_ROOT)} must declare a default for "
        "vaultSourceRootPath (param vaultSourceRootPath string = '<root>')"
    )
    return default


def _root_default_statement_sites(text: str) -> list[re.Match[str]]:
    """Every place ``text`` names the root parameter within reach of the word
    "default" -- the sites a statement of the default must account for."""
    return [
        match
        for match in _ROOT_PARAM_NAME_RE.finditer(text)
        if _DEFAULT_WORD_RE.search(
            text, max(0, match.start() - _ROOT_STATEMENT_REACH), match.end() + _ROOT_STATEMENT_REACH
        )
    ]


def _text_or_none(path: Path) -> str | None:
    """The file's text, or ``None`` for a file that is not UTF-8 text."""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None


def _line_at(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _unanchored_occurrences(text: str, token: str, anchored_starts: set[int]) -> list[int]:
    """Line numbers of every whole-word occurrence of ``token`` in ``text`` that
    no anchored capture starts at."""
    pattern = re.compile(rf"\b{re.escape(token)}\b")
    return [
        _line_at(text, m.start())
        for m in pattern.finditer(text)
        if m.start() not in anchored_starts
    ]


def _tracked_files() -> list[Path]:
    listing = subprocess.run(
        ["git", "-C", str(_REPO_ROOT), "ls-files", "-z"], capture_output=True, check=True
    ).stdout
    return [_REPO_ROOT / entry.decode() for entry in listing.split(b"\0") if entry]


def test_seed_config_is_schema_valid() -> None:
    """The committed seed validates as a vault declaration."""
    cfg = VaultConfig.model_validate(_load_seed_dict())
    assert cfg.vault.id == "cloud_validation"


def test_validate_driver_defaults_to_the_seeded_vault() -> None:
    """The validation driver's fallback --vault-id names the seeded vault.

    The driver mutates whatever vault it is pointed at, so a stale default aims
    a destructive probe at a vault id that no longer exists -- or, worse, at one
    that does and was never meant to receive it.
    """
    driver_text = VALIDATE_DRIVER_PATH.read_text()
    match = _DRIVER_DEFAULT_VAULT_RE.search(driver_text)
    assert match is not None, (
        f"{VALIDATE_DRIVER_PATH.name} must default --vault-id to "
        "$SP_VALIDATE_VAULT_ID with a literal fallback"
    )
    seeded = _seeded_vault_id()
    assert match.group(1) == seeded, (
        f"{VALIDATE_DRIVER_PATH.name} defaults to {match.group(1)!r} but the "
        f"committed seed declares {seeded!r}"
    )
    help_match = _DRIVER_HELP_VAULT_RE.search(driver_text)
    assert help_match is not None, (
        f"{VALIDATE_DRIVER_PATH.name} must document the --vault-id fallback in its help text"
    )
    assert help_match.group(1) == seeded, (
        f"the --vault-id help text names {help_match.group(1)!r} but the default "
        f"applied is {seeded!r}"
    )


def test_documented_preflight_expectation_names_exactly_the_seeded_vault() -> None:
    """Every documented PREFLIGHT_EXPECTED_VAULTS value is exactly the seeded vault.

    The preflight gate asserts that each id in this comma-list came back from
    ``/sage_vaults``, and fails closed on any that did not. Two failures are
    possible and this checks both, which is why it asserts set equality rather
    than membership:

    - *Omitting* the seeded vault leaves the deploy green when that vault failed
      to load for any reason at all -- a creation request that never ran, a config the schema
      rejected, a binding misconfigured for the tenant.
    - *Naming a vault the procedure does not create* is worse, because it fails
      closed forever rather than passing wrongly once. A local-only vault id
      documented here is unsatisfiable on every real tenant, and an operator
      following the runbook literally cannot get a green deploy.

    The runbook is bring-up documentation, and at bring-up the tenant has exactly
    the one vault created through the maintenance surface from the committed file.
    A tenant that later adds vaults
    through the maintenance surface can extend its own live variable; the
    documented example must stay the reproducible minimum.

    That argument is strongest for the ``gh variable set`` line, which an operator
    copies verbatim during bring-up. It is applied to the hand-run preflight
    example too, where the value is illustrative rather than prescriptive: pinning
    both keeps one answer to "what does this repository claim a tenant has", and an
    example naming a vault the reader's tenant lacks teaches the wrong shape even
    where nothing enforces it.
    """
    doc_text = DEPLOYMENT_DOC_PATH.read_text()
    matches = _PREFLIGHT_EXPECTED_RE.findall(doc_text)
    assert matches, f"{DEPLOYMENT_DOC_PATH.name} must document a PREFLIGHT_EXPECTED_VAULTS value"
    # Completeness, not just presence. The loop below can only judge the sites the
    # pattern matched, so a site written in a spelling the pattern does not cover
    # would be skipped silently rather than checked -- an unexamined site and a
    # clean one are indistinguishable in the result otherwise.
    assert len(matches) == doc_text.count("PREFLIGHT_EXPECTED_VAULTS"), (
        f"{DEPLOYMENT_DOC_PATH.name} mentions PREFLIGHT_EXPECTED_VAULTS "
        f"{doc_text.count('PREFLIGHT_EXPECTED_VAULTS')} times but this check parsed "
        f"{len(matches)}; an unparsed site is an unchecked site"
    )
    seeded = _seeded_vault_id()
    for body, inline in matches:
        value = body or inline
        # Split exactly as the consumer does. deploy/cloud-preflight.sh sets
        # `local IFS=','` and iterates unquoted, which skips empty elements but
        # does NOT trim: with IFS holding only a comma, whitespace is not a
        # delimiter, so " cloud_validation" stays a distinct id and the gate's
        # grep for it fails. Trimming here would make this check more permissive
        # than the thing it checks -- it would pass a documented value the deploy
        # then rejects, which is the one outcome a documentation gate must not have.
        ids = {v for v in value.split(",") if v}
        assert ids == {seeded}, (
            f"{DEPLOYMENT_DOC_PATH.name} documents PREFLIGHT_EXPECTED_VAULTS={value!r}; "
            f"the bring-up example must name exactly the seeded vault {seeded!r}, "
            "comma-separated with no surrounding whitespace. "
            f"Missing: {sorted({seeded} - ids)}. "
            f"Not created by the bootstrap, or mis-spaced: {sorted(ids - {seeded})}"
        )


def test_validation_workflow_targets_the_seeded_vault() -> None:
    """The CI harness's ``SP_VALIDATE_VAULT_ID`` names the seeded vault.

    The workflow's own structural gate asserts this value against a literal, which
    answers a different question -- *which* vault the harness may mutate, never
    ``cas``. That check stays green when the seed config's id changes underneath
    it, so on its own the workflow is a fourth uncoupled replica of the id. This
    holds it to the config; the two together mean the harness targets a vault that
    is both disposable and the one actually seeded.
    """
    workflow = yaml.safe_load(VALIDATE_WORKFLOW_PATH.read_text())
    targets = [
        job["env"]["SP_VALIDATE_VAULT_ID"]
        for job in (workflow.get("jobs") or {}).values()
        if isinstance(job, dict) and "SP_VALIDATE_VAULT_ID" in (job.get("env") or {})
    ]
    assert targets, f"{VALIDATE_WORKFLOW_PATH.name} must set SP_VALIDATE_VAULT_ID in a job env"
    seeded = _seeded_vault_id()
    for target in targets:
        assert target == seeded, (
            f"{VALIDATE_WORKFLOW_PATH.name} points the harness at {target!r} but the "
            f"committed seed declares {seeded!r}; the harness would mutate a vault "
            "that is not the one this repository seeds"
        )


def test_every_root_default_is_the_bicep_default() -> None:
    """The storage bindings and maintenance job default to the Bicep source root."""
    replicas = _root_default_replicas()
    referent_key = MAIN_BICEP_PATH.relative_to(_REPO_ROOT).as_posix()
    assert referent_key in replicas, (
        f"{referent_key} must declare a default for vaultSourceRootPath "
        "(param vaultSourceRootPath string = '<root>')"
    )
    referent = replicas[referent_key]
    for where, default in replicas.items():
        assert default == referent, (
            f"{where} defaults the vault-source root to {default!r} but {referent_key} "
            f"defaults vaultSourceRootPath to {referent!r}; a vault seeded under one "
            "root and served under the other is absent rather than split"
        )


def test_documented_root_default_is_the_bicep_default() -> None:
    """Every prose statement of what the vault-source root defaults to -- in the
    runbook, the parameter-set example, and the tenant parameter set -- states
    the Bicep default.

    These are wording, not configuration, and nothing consumes them; but the
    runbook is what an operator reads while deciding whether to override the
    root, and the parameter sets are the files they write the override into. A
    stale "defaults to" teaches the wrong shape at exactly the moment it matters.

    Completeness control: every site where the parameter's name (or "root path")
    sits within reach of the word "default" must lie inside the span of a
    statement this check read, so a statement in a spelling the patterns do not
    cover fails here, at its own line, rather than passing unread. Containment
    by position rather than a count of each: a count can be satisfied by an
    unrelated statement elsewhere in the document standing in for the unread one.
    """
    root_default = _main_bicep_root_default()
    for path in _ROOT_DEFAULT_DOCS:
        text = path.read_text()
        statements = [m for pattern in _ROOT_DEFAULT_STATEMENT_RES for m in pattern.finditer(text)]
        assert statements, f"{path.name} must state what the vault-source root defaults to"
        for site in _root_default_statement_sites(text):
            assert any(s.start() <= site.start() and site.end() <= s.end() for s in statements), (
                f"{path.name}:{_line_at(text, site.start())} names the root parameter beside "
                "the word 'default' in a form this check does not read; an unread statement "
                "is an unchecked one"
            )
        for match in sorted(statements, key=lambda m: m.start()):
            assert match.group(1) == root_default, (
                f"{path.name}:{_line_at(text, match.start())} says the vault-source root "
                f"defaults to {match.group(1)!r} but {MAIN_BICEP_PATH.name} defaults "
                f"vaultSourceRootPath to {root_default!r}"
            )


def test_root_default_statement_inventory_is_complete() -> None:
    """The documents held by the statement check are exactly the tracked files
    that state the root default.

    The per-document check can only read the documents it is told about, so a
    "defaults to" statement written into a document it does not list would pass
    unread. This holds the list to the tree with the same site predicate the
    per-document check counts with: any tracked text file outside ``tests/``
    that names the root parameter within reach of the word "default" must be
    listed, and a listed document that stops stating the default must be
    dropped.
    """
    stating = {
        path.relative_to(_REPO_ROOT).as_posix()
        for path in _tracked_files()
        if path.relative_to(_REPO_ROOT).parts[0] != "tests"
        and path.is_file()
        and (text := _text_or_none(path)) is not None
        and _root_default_statement_sites(text)
    }
    listed = {path.relative_to(_REPO_ROOT).as_posix() for path in _ROOT_DEFAULT_DOCS}
    assert stating == listed, (
        f"Tracked files stating the root default but not held by the check: "
        f"{sorted(stating - listed)}. Held but no longer stating it: {sorted(listed - stating)}"
    )


@pytest.mark.parametrize(
    "path", sorted(_VAULT_ID_FILES), ids=lambda p: p.relative_to(_REPO_ROOT).as_posix()
)
def test_every_occurrence_of_the_vault_id_is_anchored_to_the_seed(path: Path) -> None:
    """Every occurrence of the vault id in an inventoried file sits in a form the
    inventory reads for that file, and every such form names the seeded vault.

    The per-site tests above assert each replica's own stronger property (the
    driver default and its help text, the preflight list's
    exact membership, the harness env). This one is the sweep behind them: it
    reads the same value at every site the inventory lists, so a stale replica
    is reported by file and line, and it refuses an occurrence that no listed
    form covers -- the only way a mention can be written that the sweep does not
    reach is to add a form for it here.

    Anti-coincidental-pass: with the seed's id changed and nothing else, every
    inventoried file fails on its first anchored capture; with one site changed
    alone, only that file fails, naming the line. A mention appended in a form
    the inventory does not list fails the unanchored-occurrence assertion, not
    silently passes it -- which is what makes the induction hold: every
    occurrence was anchored when it was written, so a stale one is always at an
    anchored site.
    """
    text = path.read_text()
    rel = path.relative_to(_REPO_ROOT).as_posix()
    seeded = _seeded_vault_id()
    captures = [
        (match.start(group), match.group(group))
        for pattern, group in _vault_id_anchors(_main_bicep_root_default())[path]
        for match in pattern.finditer(text)
    ]
    assert captures, f"{rel} carries none of the forms the inventory reads for it"
    for start, value in sorted(captures):
        # The phrase forms capture whatever id sits in them, so a deliberate
        # reference to a different vault reads as a stale replica here. That is
        # the accepted cost of not skipping stale mentions; the remedy is named.
        assert value == seeded, (
            f"{rel}:{_line_at(text, start)} names vault {value!r} but "
            f"{SEED_CONFIG_PATH.name} declares vault.id {seeded!r}. If this is a "
            "deliberate reference to another vault, phrase it outside the listed "
            "forms (for example 'the vault `<id>`' rather than '`<id>` vault')"
        )
    stray = _unanchored_occurrences(text, seeded, {start for start, _ in captures})
    assert not stray, (
        f"{rel} names the seeded vault at line(s) {stray} in a form the inventory does "
        "not read for this file; phrase it in a listed form or add an anchor for it"
    )


def test_vault_id_anchor_inventory_is_complete() -> None:
    """The inventory lists exactly the tracked files that name the seeded vault.

    The anchored-occurrence test can only sweep the files it is told about, so a
    replica written into a file the inventory does not list would be unreachable
    -- which is how replicas accumulated unnoticed before the inventory existed.
    This holds the key set to the tree: a new file naming the
    vault must be listed with the forms it uses, and a file that stops naming it
    must be dropped, so the inventory can neither lag the tree nor pad it.

    ``tests/`` is excluded because it is the checking side, not a replica.
    """
    seeded = _seeded_vault_id()
    needle = re.compile(rb"\b" + re.escape(seeded.encode()) + rb"\b")
    naming = {
        path.relative_to(_REPO_ROOT).as_posix()
        for path in _tracked_files()
        if path.relative_to(_REPO_ROOT).parts[0] != "tests"
        and path.is_file()
        and needle.search(path.read_bytes())
    }
    inventory = {path.relative_to(_REPO_ROOT).as_posix() for path in _VAULT_ID_FILES}
    assert naming == inventory, (
        f"Tracked files naming {seeded!r} but missing from the inventory: "
        f"{sorted(naming - inventory)}. Inventoried but no longer naming it: "
        f"{sorted(inventory - naming)}"
    )


@pytest.mark.parametrize("section", REQUIRED_SECTIONS)
def test_seed_config_rejects_missing_required_section(section: str) -> None:
    """Anti-coincidental guard: dropping any required section must fail validation.

    Proves the schema-valid assertion above is genuine -- a config missing a
    required section (which SAGE would refuse to load) does not slip through as
    a coincidental YAML-parses pass.
    """
    data = _load_seed_dict()
    del data[section]
    with pytest.raises(ValidationError):
        VaultConfig.model_validate(data)


def test_runbook_has_no_configuration_upload():
    text = RUNBOOK_PATH.read_text()
    assert not _RUNBOOK_CONFIG_UPLOAD_RE.search(text)
    assert "root:/" not in text


@pytest.mark.parametrize(
    "root", ["", "vaults", "production/vaults"], ids=["empty-root", "default-root", "nested-root"]
)
def test_runbook_configuration_upload_guard_recognizes_supported_root_paths(root: str):
    vault_path = "/".join(part for part in (root, "${SP_VALIDATE_VAULT_ID}") if part)
    upload = 'az rest --method PUT --uri "https://graph.microsoft.com/v1.0/drives/id/root:/'
    target = f"{vault_path}/vault_config.yaml:/content"
    assert _RUNBOOK_CONFIG_UPLOAD_RE.search(f'{upload}{target}"')
    assert not _RUNBOOK_CONFIG_UPLOAD_RE.search(f'{upload}{vault_path}/imports/source.md:/content"')


def test_committed_config_passes_create_checks_under_the_image_vault_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sage import vault_management
    from sage.api.errors import VaultConfigValidationError

    [root] = re.findall(r"^\s*SAGE_VAULT_ROOT=(\S+)", (_REPO_ROOT / "Dockerfile").read_text(), re.M)
    monkeypatch.setattr(vault_management, "bound_vault_root", lambda: Path(root))
    data = _load_seed_dict()
    vault_management._assert_roots_within_bound_root(vault_management._validate_config(data))
    data["vault"]["storage_root"] = str(Path(root).parent / "outside")
    config = vault_management._validate_config(data)
    with pytest.raises(VaultConfigValidationError):
        vault_management._assert_roots_within_bound_root(config)
