"""Utility services: export_projection, eval_retrieval, refresh_views.

Covers behavioral tests BH-038 through BH-048.

export_projection: Write stored projection text to a Markdown file.
  - Path containment: output_path must resolve within storage_root (BH-038, BH-040).
  - Relative paths within storage_root are permitted (BH-039).

eval_retrieval: Run retrieval health assertions against the vault.
  - Assertions loaded from a separate YAML file (BH-041), read through the
    vault-source store under either binding (BH-041a).
  - Missing, malformed, or out-of-root file produces clear errors (BH-042,
    BH-042a).

refresh_views: Regenerate symlink-based browsable folder views.
  - Both by_doc_type/ and by_lifecycle/ views always generated (BH-043).
  - Symlinks target original source files via relative paths (BH-044).
  - Full regeneration on each call (BH-045).
  - Failed-pipeline documents included (BH-046).
  - Empty categories produce no directory (BH-047).
  - Null doc_type excluded from by_doc_type/ view (BH-048).
"""

import logging
import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import yaml

from sage.adapters.interfaces import (
    HEADING_PATH_SEPARATOR,
    LEGACY_DOCUMENT_HEADER_HEADING_PATH,
    ContentStore,
    EmbeddingProvider,
    GraphStore,
)
from sage.api.errors import (
    AssertionsFileInvalidError,
    AssertionsFileNotFoundError,
    AssertionsNotConfiguredError,
    DeliveryParameterConflictError,
    DocumentNotFoundError,
    NoProjectionError,
    OutputPathInvalidError,
    PathTraversalDeniedError,
    WritePathExistsError,
    WritePathInvalidError,
)
from sage.config import VaultConfig
from sage.models.enums import RetrievalMode
from sage.models.schemas import (
    AssertionFailure,
    DiscoverRequest,
    Document,
    DownloadRecipe,
    EvalRetrievalResult,
    ExportProjectionResponse,
    ListHeadingsResponse,
    ReadMeta,
    ReadProjectionResponse,
    ReadSectionResponse,
    RefreshViewsResponse,
)
from sage.services.caller_paths import (
    validate_caller_write_path_shape,
    validate_write_to_path,
)
from sage.services.deprecations import with_coverage_warnings
from sage.services.passage_split import group_sections, join_passages
from sage.services.read_diagnostics import build_not_found_detail
from sage.services.source_io import run_source_work

if TYPE_CHECKING:
    from sage.vault_source_binding import VaultSourceStore

logger = logging.getLogger(__name__)


_MAX_CANDIDATE_MATCHES = 10

# Bounds on a retrieval-health assertion's ``top_k``, and the multiple
# used for the wider lookup that reports a missed document's actual rank.
# Both run through ``DiscoverRequest``, whose ``limit`` is bounded at both
# ends, so a value outside them would raise a validation error from inside
# the health check instead of reporting the failure it exists to report.
_EVAL_MIN_LIMIT = 1
_EVAL_MAX_LIMIT = 100
_EVAL_DIAGNOSTIC_FACTOR = 5

# Inline-vs-spill delivery selector for content read tools.
#   - "inline": force the body into the response.
#   - "spill":  force write-to-path delivery (requires write_to_path).
#   - "auto":   preserve the implicit heuristic (spill iff write_to_path given).
Delivery = Literal["inline", "spill", "auto"]


def _rank_candidate_matches(
    query: str,
    available: list[str] | None,
) -> list[str]:
    """Rank ``available`` heading paths by how directly they match ``query``.

    Returns at most ``_MAX_CANDIDATE_MATCHES`` paths sorted from best to
    worst fit. Used to populate ``candidate_matches`` in heading_not_found
    errors so callers can quickly pick the correct stored path. The
    ranking favors matches in the leaf segment over matches buried in
    parent segments, and shorter paths over longer ones — both heuristics
    point toward navigation targets and away from content paragraphs that
    happen to mention the query word.

    Tier 0: leaf segment equals query (case-insensitive, whitespace-trimmed)
    Tier 1: leaf segment starts with query (case-insensitive)
    Tier 2: leaf segment contains query as substring
    Tier 3: query appears in some parent segment but not the leaf
    No tier: query not found anywhere → not a candidate

    Within a tier, paths are ordered by ``len(heading_path)`` ascending.
    """
    if not available:
        return []
    needle = query.casefold().strip()
    if not needle:
        return []

    scored: list[tuple[int, int, str]] = []  # (tier, length, heading_path)
    for hp in available:
        segments = hp.split(HEADING_PATH_SEPARATOR)
        leaf = segments[-1].casefold()
        leaf_stripped = leaf.strip()
        if leaf_stripped == needle:
            tier = 0
        elif leaf.startswith(needle) or leaf_stripped.startswith(needle):
            tier = 1
        elif needle in leaf:
            tier = 2
        elif any(needle in seg.casefold() for seg in segments[:-1]):
            tier = 3
        else:
            continue
        scored.append((tier, len(hp), hp))

    scored.sort(key=lambda t: (t[0], t[1]))
    return [hp for _, _, hp in scored[:_MAX_CANDIDATE_MATCHES]]


class UtilitiesService:
    def __init__(
        self,
        graph_store: GraphStore,
        content_store: ContentStore,
        embedding_provider: EmbeddingProvider,
        config: VaultConfig,
    ) -> None:
        self._graph = graph_store
        self._content = content_store
        if content_store is not None:
            content_store.bind_processing_store(graph_store)
        self._embedding = embedding_provider
        self._config = config

    def _vault_source_store(self) -> "VaultSourceStore":
        """The active profile's vault-source store, resolved at call time."""
        from sage.mcp_init import get_stack_config, resolve_stack_vault_source_store

        return resolve_stack_vault_source_store(get_stack_config())

    # ------------------------------------------------------------------
    # Shared projection retrieval
    # ------------------------------------------------------------------

    async def _get_projection_text(self, document_id: str) -> tuple[Document, str]:
        """Validate document exists and reconstruct projection text from chunks.

        Returns:
            (document, projection_text) tuple.

        Raises:
            DocumentNotFoundError: Document does not exist.
            NoProjectionError: Document has no stored projection chunks.
        """
        doc = await self._graph.get_document(document_id)
        if doc is None:
            raise DocumentNotFoundError(
                document_id, await build_not_found_detail(self._graph, document_id)
            )

        coverage, chunks = await self._content.read_processing_snapshot(document_id)
        doc = doc.model_copy(update={"processing_coverage": coverage})
        if not chunks:
            raise NoProjectionError(document_id)

        # No exclusion is needed: the passage surface holds authored
        # passages only, so reconstructed projection text is exactly the body
        # content the source adapter produced (CAS-ADR-049). A section divided
        # to fit the embedder rejoins as the one section it was.
        projection_text = join_passages(chunks)
        return doc, projection_text

    # ------------------------------------------------------------------
    # export_projection (BH-038, BH-039, BH-040)
    # ------------------------------------------------------------------

    async def export_projection(
        self, document_id: str, output_path: str
    ) -> ExportProjectionResponse:
        """Export a document's projection to a Markdown file.

        Args:
            document_id: Document to export.
            output_path: File path (relative to storage_root or absolute).

        Returns:
            ExportProjectionResponse with the absolute output path.

        The destination is a path in the server's own vault tree, which a caller
        can read back only when it shares that filesystem. Where it does not --
        the cloud profile, whose vault roots are inert container paths the
        vault-source store ignores -- the export is refused before any read,
        rather than writing a file nobody can reach.

        Raises:
            CallerFilesystemUnavailableError: The caller cannot see the server's
                filesystem under the active profile.
            DocumentNotFoundError: Document does not exist.
            NoProjectionError: Document has no stored projection chunks.
            OutputPathInvalidError: output_path names an existing directory, or
                a file sits where one of its parent directories is needed.
            PathTraversalDeniedError: output_path resolves outside storage_root,
                or to storage_root itself.
        """
        from sage.mcp_init import require_caller_local_filesystem

        require_caller_local_filesystem(
            "export_projection",
            "read the projection through read_projection, which delivers it to the caller",
        )

        # Resolve and validate output path (BH-038, BH-039, BH-040). A malformed
        # argument is settled before the read, so the same call is not answered
        # differently depending on whether the document happens to exist.
        storage_root = Path(self._config.vault.storage_root).expanduser().resolve()
        target = (storage_root / output_path).resolve()

        # Path containment check: a strict descendant of the root. The root
        # itself is a directory, never a file an export can write.
        if not str(target).startswith(str(storage_root) + "/"):
            raise PathTraversalDeniedError(output_path)
        if target.is_dir():
            raise OutputPathInvalidError(output_path, "a directory sits at the target")
        for ancestor in target.parents:
            if ancestor == storage_root:
                break
            if ancestor.exists() and not ancestor.is_dir():
                raise OutputPathInvalidError(
                    output_path, "a file sits where a parent directory is needed"
                )

        doc, projection_text = await self._get_projection_text(document_id)

        # Write the file
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(projection_text, encoding="utf-8")

        built = ExportProjectionResponse(
            processing_coverage=doc.processing_coverage,
            document_id=document_id,
            output_path=str(target),
        )
        return with_coverage_warnings("export_projection", built)

    # ------------------------------------------------------------------
    # read_projection
    # ------------------------------------------------------------------

    async def read_projection(
        self,
        document_id: str,
        write_to_path: str | None = None,
        delivery: Delivery = "auto",
    ) -> ReadProjectionResponse | DownloadRecipe:
        """Read a document's lossy text projection with metadata.

        Two delivery modes:
        - inline (default): return the complete projection inline in
          ``projection_text``. It is derived text, not the source document.
        - write-to-disk: SAGE writes the projection text bytes to an
          absolute path. The response carries ``written_to`` and
          ``content_size``; ``projection_text`` is null.

        ``delivery`` pins which of those two shapes the caller gets:
        - ``auto`` (default): spill to disk iff ``write_to_path`` is given,
          inline otherwise — the implicit heuristic, unchanged.
        - ``inline``: force the inline body; combining it with
          ``write_to_path`` is a contradiction and is refused.
        - ``spill``: force write-to-disk delivery; it requires
          ``write_to_path`` and is refused without one.

        The write-to-disk mode is delivered like
        ``DocumentsService.get_document_with_content``, but it writes projection
        text, not source bytes, to a path the caller names in its own environment.
        Writing into the vault's storage root is a separate operation,
        ``export_projection``.

        Args:
            document_id: Document to read.
            write_to_path: Optional absolute filesystem path to write
                the projection text to. Must not already exist; parent
                directory must exist and be writable.
            delivery: Inline-vs-spill selector (``inline | spill | auto``);
                ``auto`` preserves the write_to_path-driven heuristic.

        Returns:
            ReadProjectionResponse with metadata and either inline
            projection text or write-delivery metadata.

        Raises:
            DocumentNotFoundError: Document does not exist.
            NoProjectionError: Document has no stored projection chunks.
            DeliveryParameterConflictError: delivery contradicts
                write_to_path (inline+path, or spill without a path).
            WritePathInvalidError: write_to_path is not absolute or its
                parent does not exist / is not writable, or the exclusive
                open fails after validation.
            WritePathExistsError: write_to_path target already exists.
        """
        # Resolve delivery + write_to_path into a single spill decision before
        # any read, refusing contradictions rather than guessing past them.
        if delivery == "inline" and write_to_path is not None:
            raise DeliveryParameterConflictError(
                delivery, "inline delivery returns the body in the response; drop write_to_path"
            )
        if delivery == "spill" and write_to_path is None:
            raise DeliveryParameterConflictError(
                delivery, "spill delivery writes to disk; supply write_to_path"
            )
        spill_to_disk = write_to_path is not None  # holds for both auto and spill

        # write_to_path names a path on the *caller's* machine. When the
        # server cannot see it, return a download recipe rather than writing
        # the projection to the container's own tree: the projection text is
        # spooled at mint time, so the recipe's size and digest describe the
        # exact bytes the caller's environment fetches from the transfer
        # endpoint.
        if spill_to_disk:
            from sage.mcp_init import caller_local_filesystem_reachable

            # A malformed write_to_path is an argument error, so it is settled
            # before any read: validating after the fetch would answer the same
            # call differently depending on whether the projection happened to
            # exist yet, reporting no_projection where the argument was the
            # problem. Each arm validates what it can answer for, and the two
            # arms do not answer for the same machine -- so the shape check
            # differs between them rather than merely being a prefix of the
            # local one.
            if not caller_local_filesystem_reachable():
                from sage.services.transfer import mint_download_recipe_for_projection

                validate_caller_write_path_shape(write_to_path)
                doc, projection_text = await self._get_projection_text(document_id)
                built = mint_download_recipe_for_projection(
                    self._config.vault.id,
                    document_id=doc.id,
                    text=projection_text,
                    write_to_path=write_to_path,
                    processing_coverage=doc.processing_coverage,
                )
                return with_coverage_warnings("read_projection", built)

            validate_write_to_path(write_to_path)

        doc, projection_text = await self._get_projection_text(document_id)

        if not spill_to_disk:
            response = ReadProjectionResponse.from_document(doc, projection_text=projection_text)
            response.read_meta = response.read_meta.stamped(self._config.fingerprint())
            return with_coverage_warnings("read_projection", response)

        # write-to-disk delivery: the path was validated above, before the read.
        # The exclusive-create mode is what actually enforces the
        # target-must-not-exist contract: the awaited fetch now sits between
        # that check and this write, and a plain "wb" would silently truncate a
        # file that appeared in the window. The earlier check stays as the fast
        # refusal, so a caller naming an occupied path still pays no read.
        data = projection_text.encode("utf-8")
        # Open outside cleanup: a file this delivery did not create is not ours to remove.
        try:
            out = open(write_to_path, "xb")
        except FileExistsError:
            raise WritePathExistsError(write_to_path) from None
        except OSError as exc:
            raise WritePathInvalidError(write_to_path, str(exc)) from None
        try:
            with out:
                out.write(data)
        except BaseException:
            # Remove this delivery's partial target so a retry can reuse the path.
            Path(write_to_path).unlink(missing_ok=True)
            raise

        response = ReadProjectionResponse.from_document(doc, projection_text=projection_text)
        response.projection_text = None
        response.written_to = write_to_path
        response.content_size = len(data)
        # Body was delivered to disk, not inline: no inline body present and
        # body_length is null for write-to-path delivery (CAS-ADR-039). The
        # projection-freshness signal is independent of delivery mode -- a
        # projection written to disk can still be stale -- so it is carried
        # forward from the factory rather than dropped.
        response.read_meta = ReadMeta(
            success=True,
            body_present=False,
            projection_status=response.read_meta.projection_status,
            projection_recovery=response.read_meta.projection_recovery,
        ).stamped(self._config.fingerprint())
        return with_coverage_warnings("read_projection", response)

    # ------------------------------------------------------------------
    # read_section
    # ------------------------------------------------------------------

    async def read_section(self, document_id: str, heading_path: str) -> ReadSectionResponse:
        """Read a section's text by heading path with minimal metadata.

        Returns the joined text of all chunks matching the heading prefix,
        providing clean readable output for a document subsection without
        loading the full projection.

        Args:
            document_id: Document to read from.
            heading_path: Heading path prefix
                (e.g. "Technical Description > Composite Claim Binding").
                The empty string addresses the text under no heading.

        Returns:
            ReadSectionResponse with section text and metadata.

        Raises:
            DocumentNotFoundError: Document does not exist.
            NoProjectionError: Document has no stored projection chunks.
            HeadingNotFoundError: No chunks match the heading path.
        """
        from sage.api.errors import HeadingNotFoundError

        doc, _ = await self._get_projection_text(document_id)

        coverage, served = await self._content.read_processing_snapshot(document_id)
        doc = doc.model_copy(update={"processing_coverage": coverage})
        chunks = [
            c
            for c in served
            if c.heading_path == heading_path
            or c.heading_path.startswith(heading_path + HEADING_PATH_SEPARATOR)
        ]
        if not chunks:
            available = await self._content.get_heading_paths(document_id)
            candidates = _rank_candidate_matches(heading_path, available)
            raise HeadingNotFoundError(
                heading_path,
                document_id,
                available_headings=available,
                candidate_matches=candidates if candidates else None,
            )

        # Counted in sections, so the answer does not depend on how the index
        # divided a long one.
        section_text = join_passages(chunks)

        response = ReadSectionResponse.from_document(
            doc,
            heading_path=heading_path,
            chunk_count=len(group_sections(chunks)),
            section_text=section_text,
        )
        response.read_meta = response.read_meta.stamped(self._config.fingerprint())
        return with_coverage_warnings("read_section", response)

    # ------------------------------------------------------------------
    # list_headings
    # ------------------------------------------------------------------

    async def list_headings(self, document_id: str) -> ListHeadingsResponse:
        """Return the distinct heading paths of a document in document order.

        The heading list and its coverage are read from one publication
        snapshot. Replaces harvesting available_headings from a
        deliberately-wrong read_section call.

        Args:
            document_id: Document to enumerate headings for.

        Returns:
            ListHeadingsResponse with the heading paths in document order.
            The synthetic header chunk is excluded so the returned paths
            are exactly those a caller may pass to read_section.

        Raises:
            DocumentNotFoundError: Document does not exist.
            NoProjectionError: Document has no stored projection chunks.
        """
        doc = await self._graph.get_document(document_id)
        if doc is None:
            raise DocumentNotFoundError(
                document_id, await build_not_found_detail(self._graph, document_id)
            )
        coverage, chunks = await self._content.read_processing_snapshot(document_id)
        if not chunks:
            raise NoProjectionError(document_id)
        doc = doc.model_copy(update={"processing_coverage": coverage})
        headings = list(
            dict.fromkeys(
                c.heading_path
                for c in chunks
                if c.heading_path != LEGACY_DOCUMENT_HEADER_HEADING_PATH
            )
        )

        response = ListHeadingsResponse.from_document(doc, headings=headings)
        response.read_meta = response.read_meta.stamped(self._config.fingerprint())
        return with_coverage_warnings("list_headings", response)

    # ------------------------------------------------------------------
    # eval_retrieval (BH-041, BH-042)
    # ------------------------------------------------------------------

    async def _eval_ranked_document_ids(self, query: str, limit: int) -> list[str]:
        """Document ids a caller's own query would return, best first.

        Runs the assertion through the discover path rather than through one
        arm of it, so a health check reports on the retrieval a caller gets:
        the vector and keyword arms fused, with the metadata and abstract
        boosts and the salience rerank applied. Measured on the vector arm
        alone the check stays green through any keyword-side regression, which
        is most of what it exists to catch.
        """
        from sage.services.retrieval import RetrievalService

        service = RetrievalService(
            graph_store=self._graph,
            content_store=self._content,
            embedding_provider=self._embedding,
            config=self._config,
        )
        response = await service.discover(
            DiscoverRequest(
                mode=RetrievalMode.SEMANTIC,
                query=query,
                limit=limit,
                use_hybrid=True,
            )
        )
        return [hit.document.id for hit in response.results]

    async def eval_retrieval(self) -> EvalRetrievalResult:
        """Run retrieval health assertions against the vault.

        Loads assertions from the YAML file referenced in vault config, runs
        each through the discover path a caller uses, and returns a pass/fail
        report.

        The file is named by a storage-root-relative path and read through the
        active vault-source store, addressed as a document's ``source_path``
        is (CAS-ADR-043): from the local tree under the filesystem binding, and
        from the vault's folder in the document store under the document-store
        binding. Both request surfaces share this one read, so the operation
        behaves alike under either deployment profile (CAS-ADR-052).

        Raises:
            AssertionsNotConfiguredError: No assertions_file in vault config.
            AssertionsFileNotFoundError: Referenced file does not exist.
            AssertionsFileInvalidError: File is malformed YAML or wrong structure,
                or its path leaves the vault's storage root.
            VaultSourceStoreRefusedError: The store declined the read.
            VaultSourceStoreUnavailableError: The store could not serve it now.
        """
        # Check config
        rh_config = self._config.retrieval_health
        if rh_config is None or not rh_config.assertions_file:
            raise AssertionsNotConfiguredError()

        assertions_path = rh_config.assertions_file
        store = self._vault_source_store()
        vault_id = self._config.vault.id
        storage_root = Path(self._config.vault.storage_root).expanduser().resolve()

        def read() -> bytes:
            # Containment is asked before presence, so a path that names somewhere
            # outside the vault is refused without the store being consulted.
            if store.source_is_out_of_root(vault_id, storage_root, assertions_path):
                raise AssertionsFileInvalidError(
                    assertions_path, "the path leaves the vault's storage root"
                )
            # A missing key read directly is a store refusal on some bindings; the
            # existence check keeps an absent file the 404 it is.
            if not store.source_exists(vault_id, storage_root, assertions_path):
                raise AssertionsFileNotFoundError(assertions_path)
            return store.read_source(vault_id, storage_root, assertions_path)

        # Load and parse assertions
        data = await run_source_work(read)
        try:
            raw = yaml.safe_load(data)
        except yaml.YAMLError as exc:
            raise AssertionsFileInvalidError(assertions_path, str(exc))

        if not isinstance(raw, dict) or "assertions" not in raw:
            raise AssertionsFileInvalidError(assertions_path, "Expected top-level 'assertions' key")

        assertions = raw["assertions"]
        if not isinstance(assertions, list):
            raise AssertionsFileInvalidError(assertions_path, "'assertions' must be a list")

        # Validate the whole file before running any of it, so a malformed
        # assertion is reported as a file error naming what is wrong rather
        # than surfacing part-way through a run that has already reported
        # results for the assertions ahead of it.
        for assertion in assertions:
            if not assertion.get("query") or not assertion.get("expected_document_id"):
                raise AssertionsFileInvalidError(
                    assertions_path,
                    "Each assertion requires 'query' and 'expected_document_id'",
                )
            top_k = assertion.get("top_k", 10)
            if not isinstance(top_k, int) or isinstance(top_k, bool):
                raise AssertionsFileInvalidError(
                    assertions_path, f"'top_k' must be an integer; got {top_k!r}"
                )
            if not _EVAL_MIN_LIMIT <= top_k <= _EVAL_MAX_LIMIT:
                raise AssertionsFileInvalidError(
                    assertions_path,
                    f"'top_k' must be between {_EVAL_MIN_LIMIT} and {_EVAL_MAX_LIMIT}; got {top_k}",
                )

        # Run each assertion against the retrieval a caller actually gets.
        failures: list[AssertionFailure] = []
        for assertion in assertions:
            query = assertion["query"]
            expected_id = assertion["expected_document_id"]
            top_k = assertion.get("top_k", 10)

            document_ids = await self._eval_ranked_document_ids(query, top_k)

            # Check if expected document is in results
            found = False
            actual_rank = None
            for rank, document_id in enumerate(document_ids):
                if document_id == expected_id:
                    found = True
                    actual_rank = rank + 1
                    break

            if not found:
                # Check beyond top_k for diagnostic rank
                extended = await self._eval_ranked_document_ids(
                    query, min(top_k * _EVAL_DIAGNOSTIC_FACTOR, _EVAL_MAX_LIMIT)
                )
                for rank, document_id in enumerate(extended):
                    if document_id == expected_id:
                        actual_rank = rank + 1
                        break

                failures.append(
                    AssertionFailure(
                        query=query,
                        expected_document_id=expected_id,
                        top_k_checked=top_k,
                        found=False,
                        actual_rank=actual_rank,
                    )
                )

        return EvalRetrievalResult(
            vault_id=self._config.vault.id,
            passed=len(failures) == 0,
            assertion_count=len(assertions),
            failure_count=len(failures),
            failures=failures,
        )

    # ------------------------------------------------------------------
    # refresh_views (BH-043 through BH-048)
    # ------------------------------------------------------------------

    async def refresh_views(self) -> RefreshViewsResponse:
        """Regenerate symlink-based browsable folder views.

        Creates two view dimensions under {storage_root}/views/:
          - by_doc_type/{doc_type}/ -- one directory per distinct doc_type
          - by_lifecycle/{lifecycle_status}/ -- one directory per distinct status

        Symlinks target the original source files via relative paths (BH-044).
        Full regeneration: the views/ directory is wiped and rebuilt (BH-045).
        Failed-pipeline documents are included (BH-046).
        Empty categories produce no directory (BH-047).
        Documents with null doc_type are excluded from by_doc_type/ (BH-048).

        The views live in the server's own vault tree, which a caller can browse
        only when it shares that filesystem. Where it does not -- the cloud
        profile, whose vault roots are inert container paths the vault-source
        store ignores -- the regeneration is refused before the existing views
        are touched, rather than reporting views nobody can reach (CAS-ADR-052).

        Raises:
            CallerFilesystemUnavailableError: The caller cannot see the server's
                filesystem under the active profile.
        """
        from sage.mcp_init import require_caller_local_filesystem

        require_caller_local_filesystem(
            "recompute_views",
            "enumerate documents by doc_type or lifecycle_status through search in catalog mode",
        )

        storage_root = Path(self._config.vault.storage_root).expanduser().resolve()
        views_root = storage_root / "views"

        # Full regeneration: wipe existing views (BH-045)
        if views_root.exists():
            shutil.rmtree(views_root)

        # Fetch all documents from graph store
        documents = await self._graph.list_all_documents()

        # Build view buckets
        by_doc_type: dict[str, list] = {}
        by_lifecycle: dict[str, list] = {}

        for doc in documents:
            # by_doc_type: skip null doc_type (BH-048)
            if doc.doc_type is not None:
                by_doc_type.setdefault(doc.doc_type, []).append(doc)

            # by_lifecycle: always has a value
            by_lifecycle.setdefault(doc.lifecycle_status, []).append(doc)

        views_generated = 0

        # Generate by_doc_type/ directories (BH-047: only non-empty)
        for doc_type, docs in by_doc_type.items():
            type_dir = views_root / "by_doc_type" / doc_type
            type_dir.mkdir(parents=True, exist_ok=True)
            for doc in docs:
                self._create_source_symlink(storage_root, type_dir, doc.source_path)
            views_generated += 1

        # Generate by_lifecycle/ directories (BH-047: only non-empty)
        for status, docs in by_lifecycle.items():
            status_dir = views_root / "by_lifecycle" / status
            status_dir.mkdir(parents=True, exist_ok=True)
            for doc in docs:
                self._create_source_symlink(storage_root, status_dir, doc.source_path)
            views_generated += 1

        return RefreshViewsResponse(
            vault_id=self._config.vault.id,
            views_generated=views_generated,
        )

    @staticmethod
    def _create_source_symlink(storage_root: Path, link_dir: Path, source_path: str) -> None:
        """Create a relative symlink from link_dir to the source file.

        Symlink name is the original filename. If a name collision occurs
        (two documents with the same filename), append a numeric suffix.
        """
        source_abs = storage_root / source_path
        filename = source_abs.name

        link_path = link_dir / filename
        if link_path.exists() or link_path.is_symlink():
            # Name collision: append numeric suffix
            stem = source_abs.stem
            suffix = source_abs.suffix
            counter = 2
            while link_path.exists() or link_path.is_symlink():
                link_path = link_dir / f"{stem}_{counter}{suffix}"
                counter += 1

        # Compute relative path from link_dir to source file (BH-044)
        rel_target = os.path.relpath(source_abs, link_dir)
        link_path.symlink_to(rel_target)
