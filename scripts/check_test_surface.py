#!/usr/bin/env python3
"""Compare the set of tests that actually run, before and after a change.

A change can shrink the regression surface without producing a single failing
signal. The suite stays green precisely because the lost tests no longer run,
and a line-coverage floor does not observe them either: the lines they
exercised are usually still touched by something else. Two shapes have been
observed in this repository, and they fail differently.

**A test stops being collected.** A module-level ``def`` at column 0 lands
inside a class body; every method written after it dedents out of the class,
reparents into a nested function, and pytest silently stops collecting it. The
file still parses and still imports. ``tests/test_collection_integrity.py`` is
the deterministic gate against that specific mechanism, walking the AST for a
``test_*`` function nested inside another function. It does not generalize: it
cannot see a deleted module, a class renamed off the ``Test*`` prefix, a
shrunken ``parametrize`` set, or the second shape below.

**A test stops being selected.** A class gains an opt-in ``skipif`` gate. The
tests remain perfectly collectable -- a local run with the opt-in set collects
and runs them normally -- but they stop running in the environment that had
been running them. Comparing collected counts is blind to this, because the
count does not move.

The measurement that unifies both is the set of tests that would *actually
execute in a given environment*: the first shape removes ids from collection,
the second moves ids from active to skipped, and both drop out of that set.
This check emits that set for one tree and compares two of them.

Three properties keep it usable rather than merely correct:

* **Sets, not counts.** A change that adds one test while silently losing
  another leaves the count flat. The observed instance of the first shape did
  exactly that -- it added two stub functions in the same edit that disabled
  fourteen methods.
* **A relocated test is not a lost test.** Before reporting a loss, the leaf
  key (everything after the last ``.py::``) is counted across the new active
  set. Without this escape, every file rename reads as a mass contraction,
  which is how a gate like this gets switched off in a week. It has to be a
  count rather than a presence check: method names repeat across parallel
  modules, so a rule asking only whether the name survives somewhere lets a
  deleted module hide behind its namesakes.
* **An empty measurement fails.** A base side that collected nothing is a
  broken comparison, not a clean one, and is reported as such rather than
  passing.

Deliberate removals are declared in ``KNOWN_TEST_REMOVALS`` below, which puts
them in the diff where a reviewer sees them.

The comparison is only as good as the environment it runs in: a check run
where the opt-in variables differ from the suite whose coverage is at stake
measures the wrong thing, which is the second shape recurring one level up.
Both sides must be emitted under the same environment as that suite.

Usage::

    python -m scripts.check_test_surface --emit --out head.json
    python -m scripts.check_test_surface --emit --target tests/sage --out part.json
    python -m scripts.check_test_surface --compare base.json head.json
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Final, TypedDict

# Evaluating a ``skipif`` mark without running the test is what separates this
# check from a collected-count comparison, and pytest exposes it only on a
# private module. The dependency is deliberate and pinned by the lockfile, so
# an upgrade that moves it is always a deliberate act; the accompanying test
# named for this import turns that move into a pointed failure rather than a
# silent degradation to collection-only.
try:
    from _pytest.skipping import evaluate_skip_marks
except ImportError as exc:  # pragma: no cover - exercised by the named guard test
    raise ImportError(
        "cannot import evaluate_skip_marks from _pytest.skipping; without it this "
        "check degrades to a collected-count comparison, which cannot see a test "
        "that stopped running in this environment while remaining collectable"
    ) from exc

# Minimum active tests the base side must carry for the comparison to mean
# anything. A base that measured nothing reports no contraction, which is the
# worst shape of false green: the gate goes quiet exactly when it broke. The
# floor is an order of magnitude below the observed size of this suite (~7,000
# collected), so it catches a failed or misdirected measurement without
# tracking the suite's real growth.
MIN_BASE_ACTIVE: Final[int] = 500

# Maximum number of entries to enumerate in a single report section.
_MAX_REPORTED: Final[int] = 30


class Surface(TypedDict):
    """One revision's measurement, as it crosses the boundary between the two
    steps that produce and consume it.

    Written as JSON by ``--emit`` and read back by ``--compare``, in the
    general case from a different checkout, so this is a file format rather
    than an in-process structure and is named accordingly.
    """

    target: str
    exit_code: int
    collected: list[str]
    active: list[str]


# ---------------------------------------------------------------------------
# Declared removals
#
# node id (exact) or prefix ending in ``::`` or ``.py`` -> one-line reason for
# the tests no longer running. Empty by default: a shrinking regression
# surface is almost always accidental, and the few deliberate cases should be
# visible in the diff that causes them.
#
# Entries go inert on their own. Once the removal lands on the default branch
# it is absent from the base side too, so the entry never matches again;
# pruning a landed entry is housekeeping, not correctness.
#
# Reasons describe what changed in the product, not which piece of work
# changed it -- this is a durable code surface, where CAS-ADR-NNN is the only
# sanctioned anchor.
# ---------------------------------------------------------------------------

# The Core API interfaces the frontend type conformance gate enrolled when its ids
# carried no specification, for the declaration below.
_CONFORMANCE_INTERFACES: Final[str] = (
    "AdapterInfo BatchDocumentsCreated BatchIngestFileError BatchIngestFileMetadata "
    "BatchIngestUploadMetadata BatchProgressEvent BatchSummaryEvent BulkLifecycleItem "
    "BulkLifecycleItemResult BulkLifecycleRequest BulkLifecycleResponse BulkLinkItem "
    "BulkLinkItemResult BulkLinkRequest BulkLinkResponse BulkMetadataItem BulkMetadataItemResult "
    "BulkMetadataRequest BulkMetadataResponse ChainEntry ChainResponse CreateVaultRequest "
    "DiscoverHit DiscoverRequest DiscoverResponse DocTypeEntry DocTypeRequirements Document "
    "DocumentDownloadUrlResponse DocumentSummary Edge EdgeWarning ExtractedField FieldChange "
    "HealthIndicators IngestPreview LastOptimizeSummary LifecycleState LinkRequest ListFieldPatch "
    "OpenDocumentResponse OptimizeContentStoreReport PendingMetadata ReabstractProgressEvent "
    "ReabstractReport ReabstractReportEntry ReabstractRequest ReabstractStartedResponse "
    "ReabstractSummaryEvent ReadMeta RelocationPointer ResolutionPathEntry RetrievalFilters "
    "StagingEdge StagingEdgeConfirmResponse StagingEdgeDismissResponse Tier3Patch TraversalNode "
    "TraverseRequest TraverseResponse UpdateConfigResponse UpdateMetadataRequest "
    "UpdateVaultConfigRequest VaultConfigPreview VaultStats VaultSummary"
)
_CONFORMANCE_REQUESTS: Final[str] = (
    "BatchIngestFileMetadata BatchIngestUploadMetadata BulkLifecycleItem BulkLifecycleRequest "
    "BulkLinkItem BulkLinkRequest BulkMetadataItem BulkMetadataRequest CreateVaultRequest "
    "DiscoverRequest LinkRequest ListFieldPatch ReabstractRequest RelocationPointer "
    "RetrievalFilters Tier3Patch TraverseRequest UpdateMetadataRequest UpdateVaultConfigRequest"
)
_CONFORMANCE_STREAMS: Final[str] = (
    "BatchDocumentsCreated BatchIngestFileError BatchProgressEvent BatchSummaryEvent "
    "DocTypeRequirements EdgeWarning IngestPreview ReabstractProgressEvent ReabstractReportEntry "
    "ReabstractSummaryEvent"
)

KNOWN_TEST_REMOVALS: Final[dict[str, str]] = {
    "tests/infra/test_job_start_overrides.py::test_cli_and_argv_starts_carry_no_override"
    "[docs/process/postgres-entra-bootstrap.md-start 1-flags6]": (
        "Renumbered, not removed: starts in an earlier-sorting guide moved it to flags8"
    ),
    "tests/sage/test_vault_source_binding_bytes.py::"
    "test_vsbb_008_source_size_matches_byte_length": (
        "A source is sized by opening it now; "
        "test_vsbb_008_open_source_states_the_size_it_yields holds it"
    ),
    "tests/sage/test_vault_source_document_store.py::test_vsb_ds_034_source_size_is_a_cheap_stat": (
        "Item metadata no longer sizes a source; "
        "test_vsb_ds_034_open_source_does_not_ask_for_metadata holds that"
    ),
    **{
        "tests/sage/test_source_store_failures.py::"
        f"test_an_item_without_a_size_is_retryable[item{item}]": (
            "No size is read from item metadata; "
            "test_a_reply_that_does_not_say_its_size_is_counted_first covers a reply without one"
        )
        for item in range(4)
    },
    **{
        f"tests/sage/{case}": (
            "source_size left the port for open_source, which the same test covers as a case"
        )
        for case in (
            "test_vault_source_store_seam.py::test_vss_t5_binding_signature_matches_port"
            "[source_size-DocumentStoreVaultSourceStore]",
            "test_vault_source_store_seam.py::test_vss_t5_binding_signature_matches_port"
            "[source_size-FilesystemVaultSourceStore]",
            "test_vault_source_store_seam.py::test_vss_t5_binding_signature_matches_port"
            "[source_size-_TranslatingVaultSourceStore]",
            "test_vault_source_store_translation.py::"
            "test_vsst_001_every_source_byte_call_is_typed[source_size]",
            "test_vault_source_store_translation.py::"
            "test_vsst_002_a_transient_refusal_picks_the_other_code[source_size]",
        )
    },
    "tests/sage/test_document_delivery_store_refusal.py::"
    "test_download_recipe_hash_refusal_is_typed": (
        "The recipe takes its digest and size from one read; "
        "test_a_recipe_takes_its_digest_and_size_from_one_read and "
        "test_download_recipe_content_refusal_is_typed hold it"
    ),
    "tests/sage/test_vault_source_binding_bytes.py::"
    "test_vsbb_029_retain_consumes_the_supplied_digest_rather_than_recomputing": (
        "A wrong digest is refused now instead of naming the copy; "
        "test_vsbb_029_retain_holds_the_copy_to_the_supplied_digest holds it"
    ),
    "tests/sage/test_cancelled_streams.py::"
    "test_a_disconnected_batch_upload_finishes_its_file_and_starts_no_other": (
        "Runs as [read] and [write] now, for a client lost in either"
    ),
    "tests/sage/test_cancelled_streams.py::"
    "test_a_disconnected_deferred_run_finishes_its_document_and_starts_no_other": (
        "Runs as [read] and [write] now, for a client lost in either"
    ),
    "tests/app/test_batch_ingest_service.py::TestPerFileIngestion::"
    "test_bis_011_abstract_tracking": (
        "Each document counts by its own status now, not by the configuration; "
        "test_bis_011_outcome_tracking holds it"
    ),
    "tests/sage/test_maintenance_beside_running_work.py::"
    "test_a_migration_started_while_the_target_is_resolved_refuses_the_restore": (
        "The migration is the one refused now; "
        "test_a_migration_is_refused_while_a_restore_resolves_its_target holds it"
    ),
    "tests/sage/maintenance/test_internal.py::"
    "test_content_failure_after_graph_success_is_traceable": (
        "The content goes first now; test_content_failure_leaves_the_document_to_find holds it"
    ),
    "tests/sage/test_adapters.py::TestDocxUntitledHeadings::"
    "test_ad_156_a_numbered_heading_without_text_keeps_its_number[empty]": (
        "The outcome changed; test_ad_156_a_numbered_heading_without_text_is_not_a_heading holds it"
    ),
    "tests/sage/test_adapters.py::TestDocxUntitledHeadings::"
    "test_ad_156_a_numbered_heading_without_text_keeps_its_number[spaces]": (
        "The outcome changed; test_ad_156_a_numbered_heading_without_text_is_not_a_heading holds it"
    ),
    "tests/sage/test_adapters.py::TestDocxUntitledHeadings::"
    "test_ad_156_a_numbered_heading_without_text_keeps_its_number[tab]": (
        "The outcome changed; test_ad_156_a_numbered_heading_without_text_is_not_a_heading holds it"
    ),
    "tests/sage/test_openapi_conformance.py::test_live_openapi_matches_yaml_error_envelope"
    "[POST /sage_vaults/{vault_id}/metadata -> 409]": (
        "The operation never returned that status and no longer declares it; "
        "test_update_metadata_declares_no_conflict_status holds it"
    ),
    "tests/sage/test_writer_reuse.py::test_cancelled_reuse_leaves_a_recoverable_document": (
        "The document now finishes without a second call; "
        "test_a_cancelled_reuse_finishes_its_document holds it"
    ),
    "tests/sage/test_batch_version_tie.py::"
    "test_a_failed_file_in_a_plain_chain_is_handled_as_before": (
        "The outcome changed; test_a_failed_file_in_a_plain_chain_takes_no_part_in_it holds it"
    ),
    "tests/sage/test_batch_version_tie.py::"
    "test_stale_chain_is_withheld_before_any_replacement[123-12-2]": (
        "That plan now lands; "
        "test_a_plan_still_lands_when_the_second_batch_could_not_place_its_file holds it"
    ),
    "tests/app/test_batch_ingest_service.py::TestEdgeExecution::"
    "test_bis_013_edges_dropped_for_failed_files": (
        "Split into test_bis_013_a_failed_file_takes_no_part_in_inference and "
        "test_bis_013_both_delivery_legs_carry_the_same_edge_warning"
    ),
    "tests/sage/test_batch_ingest_endpoint.py::"
    "test_b16_edge_warning_names_the_upload_by_the_callers_own_filename": (
        "No warning names the upload now; "
        "test_b16_a_failed_upload_is_named_by_the_callers_own_filename keeps the rest"
    ),
    "tests/sage/test_content_store_seam.py::"
    "test_cs5_binding_signature_matches_port[authorize_embedding_scope-PostgresContentStore]": (
        "The port method is authorize_reprocessing now, held by the same test"
    ),
    "tests/sage/test_content_store_seam.py::"
    "test_cs5_binding_signature_matches_port[authorize_embedding_scope-StubContentStore]": (
        "The port method is authorize_reprocessing now, held by the same test"
    ),
    "tests/sage/test_rest_unknown_parameter.py::"
    "test_empty_object_body_on_bodyless_operation_accepted[recompute_abstract]": (
        "It declares a body now; test_optional_reprocessing_body_names_its_one_field covers it"
    ),
    "tests/sage/test_rest_unknown_parameter.py::"
    "test_empty_object_body_on_bodyless_operation_accepted[recompute_pipeline]": (
        "It declares a body now; test_optional_reprocessing_body_names_its_one_field covers it"
    ),
    "tests/sage/test_rest_unknown_parameter.py::"
    "test_json_field_on_bodyless_operation_refused[recompute_abstract]": (
        "It declares a body now; test_optional_reprocessing_body_names_its_one_field covers it"
    ),
    "tests/sage/test_rest_unknown_parameter.py::"
    "test_json_field_on_bodyless_operation_refused[recompute_pipeline]": (
        "It declares a body now; test_optional_reprocessing_body_names_its_one_field covers it"
    ),
    "tests/sage/test_ingestion.py::test_reabstract_succeeds_again_after_prior_reabstract_failed": (
        "A spent allowance is now refused, in "
        "test_reabstract_is_released_after_prior_reabstract_failed"
    ),
    "tests/sage/test_ingestion.py::test_a_refused_force_reingest_keeps_the_stored_adapter_config": (
        "A changed config now continues, in test_force_reingest_replaces_the_stored_adapter_config"
    ),
    "tests/sage/test_processing_allowance.py::"
    "test_a_forced_config_only_abstracts_are_scoped_to_is_refused": (
        "It now continues, in test_a_changed_config_continues_and_can_be_changed_back"
    ),
    "tests/sage/test_writer_edge_order.py::"
    "test_purge_rolls_back_whole_when_a_reference_lands_first": (
        "A purge now takes the reference with it, in test_purge_takes_a_reference_that_lands_first"
    ),
    "tests/sage/test_vault_config_postgres.py::"
    "test_count_failure_preserves_competing_creators_roots": (
        "Same-id creates now wait, covered by test_count_failure_lets_a_waiting_creator_succeed"
    ),
    "tests/sage/test_staging_confirmation.py::"
    "test_confirmed_supersedes_has_policy_none_and_leaves_lifecycles": (
        "Confirmation now refused in test_staged_supersedes_is_refused_and_kept"
    ),
    "tests/sage/test_vault_edge_inference.py::"
    "test_confirming_a_staged_supersedes_leaves_the_predecessor_lifecycle_unchanged": (
        "Replaced by test_staged_supersedes_confirmation_leaves_chain_and_lifecycle_untouched"
    ),
    "tests/sage/test_selective_embedding.py::"
    "test_cancellation_retains_content_and_debit_without_replaying_uncertain_inference": (
        "The next run now sends it, in "
        "test_cancellation_retains_content_and_debit_and_the_next_run_sends_again"
    ),
    **{
        "tests/sage/test_selective_embedding.py::"
        f"test_trial_worker_interruption_keeps_fresh_source_debits_and_consumed_medium[{n}]": (
            "Resending is now allowed, in "
            "test_trial_worker_interruption_keeps_fresh_source_debits_and_sends_them_again"
        )
        for n in (1, 8)
    },
    **{
        "tests/sage/test_processing_execution.py::"
        f"test_metadata_during_active_processing_settles_the_owned_attempt[{stage}-patch{n}]": (
            "The job now resumes, in "
            "test_metadata_during_active_processing_resumes_the_owned_attempt"
        )
        for stage in ("initial_index", "replacement_index", "abstract")
        for n in (0, 1)
    },
    **{
        "tests/sage/test_processing_execution.py::"
        "test_inline_invalidation_returns_interruption_without_obsolete_failure_stamp"
        f"[{error}]": (
            "The call now resumes, in "
            "test_inline_invalidation_resumes_without_obsolete_failure_stamp"
        )
        for error in (False, True)
    },
    "tests/sage/test_processing_execution.py::"
    "test_interruption_report_does_not_infer_provider_failure_from_supersession": (
        "Covered by test_a_sweep_reports_an_interruption_only_once_nothing_resumes_it"
    ),
    **{
        "tests/sage/test_graph_store_seam.py::"
        + name: "Only the vault storage provisioner counts edge type uses, outside the graph port"
        for name in (
            "test_concrete_signature_matches_port[count_edge_type_uses]",
            "test_stub_signature_matches_port[count_edge_type_uses]",
        )
    },
    "tests/sage/test_tier3_unique_activation.py::"
    "test_create_vault_retries_a_build_that_failed_at_load": (
        "Unique indexes are built once inside the creation transaction (CAS-ADR-064)"
    ),
    **{
        "tests/infra/test_job_poll_budgets.py::"
        + name: "The infrastructure workflow no longer polls conversion (CAS-ADR-064)"
        for name in (
            "test_budget_is_derived_from_the_replica_settings[infra.yml:deploy:convert]",
            "test_declared_replica_timeout_matches_the_module[infra.yml:deploy:convert]",
            "test_job_timeout_outlasts_budget_and_diagnostics[infra.yml:deploy:convert]",
            "test_poll_budget_covers_a_retried_execution[infra.yml:deploy:convert]",
            "test_poll_budget_is_wall_clock_not_iteration_count[infra.yml:deploy:convert]",
            "test_workflow_retry_limit_not_below_the_deployed_default[infra.yml:deploy:convert]",
        )
    },
    **{
        "tests/app/test_edge_inference_identifier_mention.py::"
        + name: "The workstation-only comparison read a retired configuration file (CAS-ADR-064)"
        for name in ("test_cas_vault_config_matches_canonical_patterns",)
    },
    **{
        "tests/infra/test_federated_signin_renewal.py::"
        + name: "The one-time vault conversion was removed (CAS-ADR-064)"
        for name in ("test_landing_conversion_poll_loop_renews_the_sign_in",)
    },
    **{
        "tests/infra/test_job_start_overrides.py::"
        + name: "The infrastructure workflow no longer starts a conversion job (CAS-ADR-064)"
        for name in (
            (
                "test_cli_and_argv_starts_carry_no_override[.github/workflows/infra.yml-"
                "start 2-flags7]"
            ),
        )
    },
    **{
        "tests/infra/test_landing_conversion.py::"
        + name: "The one-time vault conversion was removed (CAS-ADR-064)"
        for name in (
            "test_conversion_report_step_cannot_fail_the_deploy",
            "test_conversion_step_gates_the_update_and_deploy[deadline]",
            "test_conversion_step_gates_the_update_and_deploy[empty]",
            "test_conversion_step_gates_the_update_and_deploy[failed]",
            "test_conversion_step_gates_the_update_and_deploy[listing-error]",
            "test_conversion_step_gates_the_update_and_deploy[old]",
            "test_conversion_step_gates_the_update_and_deploy[succeeded]",
            "test_conversion_step_renews_sign_in_then_guards_then_updates_then_starts",
            "test_conversion_step_sits_between_bootstrap_and_convergence",
            "test_convert_input_is_an_optional_boolean_defaulting_to_false",
            "test_convert_input_reaches_the_step_through_the_environment_only",
            "test_convert_vault_report_prints_the_latest_nonempty_ordered_response[False]",
            "test_convert_vault_report_prints_the_latest_nonempty_ordered_response[True]",
            "test_convert_vault_report_script_always_exits_zero[args0]",
            "test_convert_vault_report_script_always_exits_zero[args1]",
            "test_convert_vault_report_script_always_exits_zero[args2]",
            "test_convert_vault_report_script_always_exits_zero[args3]",
            "test_deploy_job_timeout_covers_both_poll_budgets",
            "test_every_conversion_dispatch_writes_the_whole_request_family",
            "test_first_vaults_input_is_an_optional_string_defaulting_to_empty",
        )
    },
    (
        "tests/infra/test_landing_conversion.py::"
        "test_maintenance_convert_vault_prints_the_console_excerpt"
    ): "Conversion reporting was removed; maintenance failure coverage is retained",
    **{
        "tests/infra/test_recovery_images.py::"
        + name: "Recovery dispatch dropped conversion parameters (CAS-ADR-064)"
        for name in (
            "test_dispatch_mode[--False-False--False--False-forward]",
            "test_dispatch_mode[15--False-False--False--False-None]",
            "test_dispatch_mode[15-0-False-False--False--False-None]",
            "test_dispatch_mode[15-2-False-False--False--False-rollback]",
            "test_dispatch_mode[15-2-False-False--False--True-None]",
            "test_dispatch_mode[15-2-False-False--True--False-None]",
            "test_dispatch_mode[15-2-True-False--False--True-prepare]",
        )
    },
    **{
        "tests/infra/test_recovery_images.py::"
        + name: "The one-time vault conversion was removed (CAS-ADR-064)"
        for name in (
            "test_dispatch_mode[--False-True-a,b-False--False-None]",
            "test_dispatch_mode[15-2-False-False-a-False--False-None]",
            "test_dispatch_mode[15-2-False-True--True-38-1-False-None]",
            "test_dispatch_mode[15-2-False-True-a,b-False--False-None]",
            "test_dispatch_mode[15-2-False-True-a,b-False-38-1-False-landing]",
            "test_dispatch_mode[15-2-True-True--False-38-1-False-None]",
            (
                "test_selected_mode_controls_eligibility_and_apply_inputs[failed-"
                "eligibility-expected5]"
            ),
            "test_selected_mode_controls_eligibility_and_apply_inputs[landing-expected4]",
        )
    },
    **{
        "tests/infra/test_recovery_images.py::"
        + name: "Recovery matrix case reindexed after landing removal (CAS-ADR-064)"
        for name in (
            "test_selected_mode_controls_eligibility_and_apply_inputs[bad-attempt-expected7]",
            "test_selected_mode_controls_eligibility_and_apply_inputs[branch-expected8]",
            (
                "test_selected_mode_controls_eligibility_and_apply_inputs[stale-preparation-"
                "expected6]"
            ),
        )
    },
    **{
        "tests/infra/test_recovery_workflow.py::"
        + name: "The one-time vault conversion was removed (CAS-ADR-064)"
        for name in (
            "test_prepared_pair_in_preview_apply_and_jobs[landing-ok]",
            (
                "test_recovery_workflow_refuses_before_apply[landing-scan-failed-"
                "Select deployment images and verify recovery eligibility]"
            ),
            (
                "test_recovery_workflow_refuses_before_apply[landing-skipped-smoke-"
                "Select deployment images and verify recovery eligibility]"
            ),
            (
                "test_recovery_workflow_refuses_before_apply[landing-wrong-ci-"
                "Select deployment images and verify recovery eligibility]"
            ),
        )
    },
    **{
        "tests/sage/maintenance/test_cloud_job.py::"
        + name: "The one-time vault conversion was removed (CAS-ADR-064)"
        for name in ("test_routes_convert_vault_to_the_configuration_import_entrypoint",)
    },
    **{
        "tests/sage/test_cloud_test_vault_seed_config.py::"
        + name: "Tenant bootstrap and its runbook no longer upload configuration (CAS-ADR-064)"
        for name in (
            (
                "test_every_occurrenc"
                "e_of_the_vault_id_is_anchored_to_the_seed[deploy/bootstrap/seed-vault-source.sh]"
            ),
            "test_runbook_commands_address_the_seeded_vault_under_the_default_root",
            "test_seed_script_uploads_to_the_folder_the_seed_config_declares",
        )
    },
    **{
        "tests/sage/test_convert_all.py::"
        + name: "The one-time vault conversion was removed (CAS-ADR-064)"
        for name in (
            "test_convert_all_changes_nothing_when_any_vault_is_refused",
            "test_convert_all_converts_the_first_named_vaults_first",
            "test_convert_all_covers_legacy_configs_and_classified_schemas",
            "test_convert_all_fails_when_no_legacy_declaration_is_listed",
            "test_convert_all_is_not_refused_by_a_legacy_edge_type_registry_section",
            "test_convert_all_labels_a_failure_after_the_commit[False]",
            "test_convert_all_labels_a_failure_after_the_commit[True]",
            "test_convert_all_leaves_every_legacy_config_in_place",
            "test_convert_all_refuses_config_with_no_schema",
            "test_convert_all_refuses_define",
            "test_convert_all_refuses_first_naming_a_skipped_schema",
            "test_convert_all_refuses_unknown_first",
            "test_convert_all_refuses_unreadable_unmigrated_schema_by_name",
            "test_convert_all_reports_and_skips_a_converted_vault",
            "test_convert_all_skips_a_schema_without_configuration",
            "test_convert_all_stops_at_the_first_failure[transaction]",
            "test_convert_all_stops_at_the_first_failure[traversal]",
            "test_convert_all_without_apply_changes_nothing",
            "test_convert_vault_ignores_a_legacy_edge_type_registry_section[5-False]",
            "test_convert_vault_ignores_a_legacy_edge_type_registry_section[5-True]",
            "test_convert_vault_ignores_a_legacy_edge_type_registry_section[section0-False]",
            "test_convert_vault_ignores_a_legacy_edge_type_registry_section[section0-True]",
            "test_convert_vault_ignores_a_legacy_edge_type_registry_section[section1-False]",
            "test_convert_vault_ignores_a_legacy_edge_type_registry_section[section1-True]",
            "test_convert_vault_preserves_binding_specific_legacy_encoding",
            "test_hosted_convert_all_maps_the_request_family",
            (
                "test_hosted_convert_refuses_a_contradictory_request[SAGE_CONVERT_CONFIRM--"
                "SAGE_CONVERT_CONFIRM]"
            ),
            (
                "test_hosted_convert_refuses_a_contradictory_request[SAGE_CONVERT_DEFINE-"
                "covers-SAGE_CONVERT_DEFINE]"
            ),
            (
                "test_hosted_convert_refuses_a_contradictory_request[SAGE_CONVERT_VAULT_ID-"
                "h1_a-SAGE_CONVERT_VAULT_ID]"
            ),
            "test_hosted_listing_follows_every_continuation_page[failed-page]",
            "test_hosted_listing_follows_every_continuation_page[first-page]",
            "test_hosted_listing_follows_every_continuation_page[foreign-link]",
            "test_hosted_listing_follows_every_continuation_page[later-page]",
            "test_hosted_listing_follows_every_continuation_page[missing-collection]",
            "test_hosted_listing_follows_every_continuation_page[redirected-page]",
            "test_hosted_listing_follows_every_continuation_page[repeated-link]",
            "test_local_cli_threads_all_first_and_apply",
            "test_single_vault_without_configuration_is_refused",
        )
    },
    **{
        "tests/sage/test_edge_type_conversion.py::"
        + name: "The one-time vault conversion was removed (CAS-ADR-063)"
        for name in (
            "test_conversion_locks_schema_and_edge_tables_before_ddl",
            "test_legacy_auxiliary_retraction_applies_only_after_policy_is_stamped",
            "test_migrated_schema_equals_fresh_schema",
            "test_migration_defines_only_optional_names_in_use[False]",
            "test_migration_defines_only_optional_names_in_use[True]",
            "test_migration_defines_only_optional_names_in_use[stored_edge]",
            "test_migration_defines_only_optional_names_in_use[tier_assignment]",
            "test_migration_dry_run_changes_nothing",
            "test_migration_refuses_each_listed_condition[R1]",
            "test_migration_refuses_each_listed_condition[R2]",
            "test_migration_refuses_each_listed_condition[R4]",
            "test_migration_refuses_each_listed_condition[R5]",
            "test_migration_refuses_policy_disagreement",
            "test_migration_report_lists_counts_and_retractions_taking_effect[none]",
            "test_migration_report_lists_counts_and_retractions_taking_effect[truncated]",
            "test_migration_report_lists_counts_and_retractions_taking_effect[unexpected]",
            (
                "test_migration_report_lists_counts_and_retractions_taking_effect[unknown-"
                "and-reserved]"
            ),
            "test_migration_rolls_back_whole_on_failure",
            "test_migration_stamps_endpoint_anchors",
            "test_migration_twice_reports_no_change",
        )
    },
    **{
        "tests/sage/test_vault_config_postgres.py::"
        + name: "The one-time vault conversion was removed (CAS-ADR-064)"
        for name in (
            "test_config_import_dry_run_changes_nothing",
            (
                "test_config_import_r"
                "efuses_a_document_that_does_not_round_trip[different_fingerprint]"
            ),
            "test_config_import_refuses_a_document_that_does_not_round_trip[different_id]",
            "test_config_import_stores_a_config_with_the_same_fingerprint",
            "test_convert_vault_leaves_the_legacy_config_in_place",
            "test_convert_vault_never_opens_the_vault_trees",
            "test_convert_vault_repeat_run_ignores_the_legacy_config",
            "test_hosted_config_import_reads_the_config_item_and_leaves_it",
        )
    },
    **{
        "tests/sage/test_vault_source_document_store.py::"
        + name: "Graph vault discovery was removed with the legacy reader (CAS-ADR-064)"
        for name in ("test_vsb_ds_005_list_vault_ids_skips_folders_without_config",)
    },
    (
        "tests/sage/test_mcp_self_documentation.py::test_link_edge_type_per_item_field_is_enum"
    ): "The replacement checks that create_edges accepts a vault-defined string",
    (
        "tests/sage/test_mcp_self_documentation.py::"
        "test_edge_walking_tools_publish_the_edge_type_vocabulary[chain]"
    ): "The replacement checks that the parameter points to live vault discovery",
    (
        "tests/sage/test_mcp_self_documentation.py::"
        "test_edge_walking_tools_publish_the_edge_type_vocabulary[traverse]"
    ): "The replacement checks that the parameter points to live vault discovery",
    (
        "tests/app/test_sage_api_additions.py::TestStagingEdges::test_refused_confirmation_kee"
        "ps_candidate_on_both_surfaces_and_dismissal_works[authoritative_for-400-tbd_policy_ed"
        "ge]"
    ): "The reserved candidate is now refused at the staging insert and has its own refusal test",
    (
        "tests/sage/test_traverse_anchors.py::test_legacy_references_edge_surfaces_without_anchors"
    ): "Stored edges require a policy and the legacy traversal path was removed",
    (
        "tests/sage/test_traverse_anchors.py::test_legacy_covers_edge_surfaces_without_anchors"
    ): "Stored edges require a policy and the legacy traversal path was removed",
    (
        "tests/sage/test_traverse_anchors.py::test_legacy_and_anchored_edges_coexist_in_traverse"
    ): "Stored edges require a policy and the legacy traversal path was removed",
    (
        "tests/sage/maintenance/test_open_vault_stores.py::test_loaded_config_id_confirms_the_match"
    ): "The database constraint now refuses a stored configuration with a mismatched vault id",
    (
        "tests/sage/maintenance/test_open_vault_stores.py::"
        "test_resolves_under_pathless_document_store_binding"
    ): "Maintenance no longer resolves configuration through the source store",
    (
        "tests/sage/test_mcp_server.py::test_reload_vault_picks_up_yaml_edits"
    ): "The replacement verifies that reload reads the row rather than the file",
    (
        "tests/sage/test_update_vault_config_dry_run.py::"
        "test_dry_run_returns_preview_without_writing_yaml"
    ): "The replacement tests the persisted row and generation rather than YAML",
    (
        "tests/sage/test_vault_config_api.py::"
        "test_create_vault_rolls_back_yaml_on_initialize_failure"
    ): "Create failure now asserts that no config row is stored",
    (
        "tests/sage/test_vault_config_api.py::"
        "test_update_config_happy_path_writes_new_yaml_and_swaps_registry"
    ): "Successful updates now assert row commit and registry swap",
    (
        "tests/sage/test_vault_config_api.py::"
        "test_update_config_rollback_failure_does_not_mask_original_exception"
    ): "There is no configuration-file rollback after a build failure",
    (
        "tests/sage/test_vault_config_api.py::test_update_config_rolls_back_yaml_on_reload_failure"
    ): "Build failure now asserts the stored row remains unchanged",
    (
        "tests/sage/test_vault_config_api.py::"
        "test_update_config_rolls_back_yaml_when_inner_initialize_raises_late"
    ): "Late allocator failure now asserts the stored row remains unchanged",
    **{
        node_id: "The configuration row replaces the local config path"
        for node_id in (
            "tests/sage/test_vault_config_write_root_binding.py::"
            "test_config_path_falls_back_to_default_root_when_unbound",
            "tests/sage/test_vault_config_write_root_binding.py::"
            "test_config_path_falls_back_to_literal_when_unbound_and_unset",
            "tests/sage/test_vault_config_write_root_binding.py::"
            "test_config_path_resolves_under_bound_root",
            "tests/sage/test_vault_config_write_root_binding.py::"
            "test_create_vault_writes_config_under_bound_root",
            "tests/sage/test_vault_config_write_root_binding.py::"
            "test_update_config_writes_under_bound_root",
        )
    },
    **{
        node_id: "The server no longer discovers configurations through the vault-source binding"
        for node_id in (
            "tests/sage/test_vault_discovery.py::test_discovers_vaults_under_root",
            "tests/sage/test_vault_discovery.py::test_discovery_order_is_deterministic",
            "tests/sage/test_vault_discovery.py::test_empty_root_returns_empty_list",
            "tests/sage/test_vault_discovery.py::test_hidden_directories_are_skipped",
            "tests/sage/test_vault_discovery.py::"
            "test_lifespan_discovers_document_store_vault_without_local_tree",
            "tests/sage/test_vault_discovery.py::test_loose_file_at_root_is_ignored",
            "tests/sage/test_vault_discovery.py::test_missing_root_returns_empty_list",
            "tests/sage/test_vault_discovery.py::test_subdirectory_without_config_is_skipped",
        )
    },
    **{
        node_id: "The row replaces filesystem and document-store reload"
        for node_id in (
            "tests/sage/test_vault_registry.py::"
            "test_reload_rereads_a_declaration_from_a_store_with_no_local_tree",
            "tests/sage/test_vault_registry.py::"
            "test_reload_vault_reads_the_declaration_through_the_vault_source_store",
            "tests/sage/test_vault_registry.py::"
            "test_reload_vault_refuses_a_declaration_it_cannot_use[fails_to_parse]",
            "tests/sage/test_vault_registry.py::"
            "test_reload_vault_refuses_an_unusable_pathless_declaration",
            "tests/sage/test_vault_registry.py::"
            "test_reload_vault_rereads_a_pathless_declaration_through_the_store",
        )
    },
    **{
        node_id: "Filesystem discovery and configuration methods moved out of the source port"
        for node_id in (
            "tests/sage/test_vault_source_binding.py::"
            "test_vsb_003_filesystem_store_discovers_and_loads",
            "tests/sage/test_vault_source_binding.py::"
            "test_vsb_004_filesystem_store_write_load_delete_round_trip",
            "tests/sage/test_vault_source_binding.py::"
            "test_vsb_005_filesystem_store_rejects_pathless_discovered_vault",
        )
    },
    **{
        node_id: "The document-store configuration port operations were removed"
        for node_id in (
            "tests/sage/test_vault_source_document_store.py::"
            "test_vsb_ds_001_write_discover_load_round_trip",
            "tests/sage/test_vault_source_document_store.py::"
            "test_vsb_ds_002_config_locator_returns_none",
            "tests/sage/test_vault_source_document_store.py::"
            "test_vsb_ds_003_delete_removes_and_is_idempotent",
            "tests/sage/test_vault_source_document_store.py::"
            "test_vsb_ds_004_load_config_requires_vault_id",
            "tests/sage/test_vault_source_document_store.py::"
            "test_vsb_ds_004b_load_config_missing_item_fails_loud",
        )
    },
    **{
        node_id: "The runtime legacy parsing path was removed"
        for node_id in (
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_b1_load_config_warns_on_retired_section[document_store-access_control_defaults]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_b1_load_config_warns_on_retired_section[document_store-source_adapters]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_b1_load_config_warns_on_retired_section[document_store-vault.members]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_b1_load_config_warns_on_retired_section[filesystem-access_control_defaults]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_b1_load_config_warns_on_retired_section[filesystem-source_adapters]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_b1_load_config_warns_on_retired_section[filesystem-vault.members]",
        )
    },
    **{
        node_id: "There is no configuration read through the source store"
        for node_id in (
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_b2_load_config_loads_refused_adapter_defaults_with_a_warning[document_store]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_b2_load_config_loads_refused_adapter_defaults_with_a_warning[filesystem]",
        )
    },
    **{
        node_id: "Configuration method removed from the vault-source port"
        for node_id in (
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_t5_binding_signature_matches_port[config_locator-DocumentStoreVaultSourceStore]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_t5_binding_signature_matches_port[config_locator-FilesystemVaultSourceStore]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_t5_binding_signature_matches_port[config_locator-_TranslatingVaultSourceStore]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_t5_binding_signature_matches_port[delete_config-DocumentStoreVaultSourceStore]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_t5_binding_signature_matches_port[delete_config-FilesystemVaultSourceStore]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_t5_binding_signature_matches_port[delete_config-_TranslatingVaultSourceStore]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_t5_binding_signature_matches_port[discover-DocumentStoreVaultSourceStore]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_t5_binding_signature_matches_port[discover-FilesystemVaultSourceStore]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_t5_binding_signature_matches_port[discover-_TranslatingVaultSourceStore]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_t5_binding_signature_matches_port[load_config-DocumentStoreVaultSourceStore]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_t5_binding_signature_matches_port[load_config-FilesystemVaultSourceStore]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_t5_binding_signature_matches_port[load_config-_TranslatingVaultSourceStore]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_t5_binding_signature_matches_port[write_config-DocumentStoreVaultSourceStore]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_t5_binding_signature_matches_port[write_config-FilesystemVaultSourceStore]",
            "tests/sage/test_vault_source_store_seam.py::"
            "test_vss_t5_binding_signature_matches_port[write_config-_TranslatingVaultSourceStore]",
        )
    },
    (
        "tests/sage/test_vault_source_store_translation.py::"
        "test_vsst_004_config_call_table_covers_every_config_method"
    ): "The source store has no configuration methods",
    **{
        node_id: "The configuration operation was removed from the source store"
        for node_id in (
            "tests/sage/test_vault_source_store_translation.py::"
            "test_vsst_005_the_config_half_is_not_typed[config_locator]",
            "tests/sage/test_vault_source_store_translation.py::"
            "test_vsst_005_the_config_half_is_not_typed[delete_config]",
            "tests/sage/test_vault_source_store_translation.py::"
            "test_vsst_005_the_config_half_is_not_typed[discover]",
            "tests/sage/test_vault_source_store_translation.py::"
            "test_vsst_005_the_config_half_is_not_typed[load_config]",
            "tests/sage/test_vault_source_store_translation.py::"
            "test_vsst_005_the_config_half_is_not_typed[write_config]",
        )
    },
    **{
        "tests/sage/test_probe_filter_construction.py::"
        f"test_a_scripts_retrieval_filter_call_names_only_real_fields[{site}]": (
            "Config loader consolidation moved the line-identified case for the same probe"
        )
        for site in (
            "scripts/probe_catalog_index_latency.py-151-doc_type",
            "scripts/probe_catalog_index_latency.py-166-doc_type-lifecycle_status",
            "scripts/probe_catalog_index_latency.py-180-doc_type-tier3_metadata",
            "scripts/probe_semantic_tier3_latency.py-145-doc_type-tier3_metadata",
            "scripts/probe_tag_filter_latency.py-91-tags",
        )
    },
    **{
        "tests/sage/test_probe_filter_construction.py::"
        f"test_a_scripts_retrieval_filter_call_names_only_real_fields[{site}]": (
            "A stack-binding call moved the line-identified case for the same probe"
        )
        for site in (
            "scripts/probe_catalog_index_latency.py-148-doc_type",
            "scripts/probe_catalog_index_latency.py-163-doc_type-lifecycle_status",
            "scripts/probe_catalog_index_latency.py-177-doc_type-tier3_metadata",
            "scripts/probe_semantic_tier3_latency.py-142-doc_type-tier3_metadata",
            "scripts/probe_tag_filter_latency.py-88-tags",
        )
    },
    (
        "tests/app/test_mcp_vault_management.py::"
        "TestSageCreateVault::test_create_vault_populates_config_path_on_services"
    ): ("Verify create followed by reload through the stored declaration"),
    (
        "tests/sage/maintenance/test_delete_vault.py::"
        "test_delete_source_tree_called_when_config_locator_returns_none"
    ): ("The source tree predicate is independent of config locator"),
    (
        "tests/sage/test_vault_discovery.py::"
        "test_f10_reload_round_trips_on_disk_yaml_edit_through_lifespan"
    ): ("The bound-root reload characterization names the behavior it verifies"),
    (
        "tests/sage/test_vault_discovery.py::"
        "test_lifespan_forwards_config_path_to_initialize_services"
    ): ("Pin declaration provenance carried from discovery"),
    (
        "tests/sage/test_vault_discovery.py::"
        "test_lifespan_in_memory_config_branches_omit_config_path"
    ): ("Pin in-memory configuration provenance"),
    (
        "tests/sage/test_vault_registry.py::"
        "test_reload_vault_rereads_the_declaration_and_threads_its_path"
    ): ("Keep the reread assertion after removing the transported path"),
    ("tests/sage/test_dependency_pins.py::test_transformers_upper_bound_pinned"): (
        "The native NomicBert loader no longer needs the legacy Transformers ceiling"
    ),
    (
        "tests/sage/test_embedding_nomic_pins.py::"
        "test_every_remote_code_resolution_uses_the_pinned_code_revision"
    ): ("Native NomicBert has no downloaded Python code to pin, hash or import"),
    ("tests/sage/test_embedding_nomic_pins.py::test_loaded_modeling_code_is_the_pinned_commit"): (
        "Native NomicBert has no downloaded Python code to pin, hash or import"
    ),
    ("tests/sage/test_embedding_nomic_pins.py::test_missing_code_file_refuses_before_import"): (
        "Native NomicBert has no downloaded Python code to pin, hash or import"
    ),
    (
        "tests/sage/test_embedding_nomic_pins.py::"
        "test_post_load_check_refuses_a_pinned_file_name_with_other_bytes"
    ): ("Native NomicBert has no downloaded Python code to pin, hash or import"),
    (
        "tests/sage/test_embedding_nomic_pins.py::"
        "test_post_load_check_refuses_an_unpinned_file_under_the_pinned_commit"
    ): ("Native NomicBert has no downloaded Python code to pin, hash or import"),
    (
        "tests/sage/test_embedding_nomic_pins.py::"
        "test_post_load_check_refuses_genuine_code_imported_under_another_commit"
    ): ("Native NomicBert has no downloaded Python code to pin, hash or import"),
    ("tests/sage/test_embedding_nomic_pins.py::test_tampered_code_digest_refuses_before_import"): (
        "Native NomicBert has no downloaded Python code to pin, hash or import"
    ),
    (
        "tests/sage/test_embedding_nomic_pins.py::test_tampered_imported_copy_refuses_before_import"
    ): ("Native NomicBert has no downloaded Python code to pin, hash or import"),
    ("tests/sage/test_embedding_nomic_pins.py::test_unavailable_code_revision_refuses_the_load"): (
        "Native NomicBert has no downloaded Python code to pin, hash or import"
    ),
    ("tests/sage/test_embedding_nomic_log_filter.py::test_filter_swallows_keys_matched_warning"): (
        "Native NomicBert no longer emits the remote-code weight-load log warning"
    ),
    (
        "tests/sage/test_embedding_nomic_log_filter.py::"
        "test_filter_passes_scaled_dot_product_warning"
    ): ("Native NomicBert no longer emits the remote-code weight-load log warning"),
    ("tests/sage/test_embedding_nomic_log_filter.py::test_filter_passes_partial_match"): (
        "Native NomicBert no longer emits the remote-code weight-load log warning"
    ),
    ("tests/sage/test_embedding_nomic_log_filter.py::test_filter_passes_non_warning_records"): (
        "Native NomicBert no longer emits the remote-code weight-load log warning"
    ),
    (
        "tests/sage/test_embedding_nomic_log_filter.py::"
        "test_install_suppresses_named_child_logger_at_root_handler"
    ): ("Native NomicBert no longer emits the remote-code weight-load log warning"),
    ("tests/sage/test_embedding_nomic_log_filter.py::test_install_is_idempotent"): (
        "Native NomicBert no longer emits the remote-code weight-load log warning"
    ),
    (
        "tests/sage/test_embedding_nomic_log_filter.py::test_install_falls_back_to_lastResort_when_root_unconfigured"
    ): ("Native NomicBert no longer emits the remote-code weight-load log warning"),
    (
        "tests/sage/test_hub_offline_launch.py::"
        "test_any_pinned_snapshot_missing_stays_online[remote-code]"
    ): ("The embedding cache no longer requires a remote-code snapshot"),
    ("tests/infra/test_security_lockfile_regeneration.py::test_compile_failure_is_not_a_pass"): (
        "renamed test_resolve_failure_is_not_a_pass: the security-tool locks are uv "
        "projects checked by `uv lock --check`, so the failure is a resolve, not a "
        "compile"
    ),
    (
        "tests/infra/test_security_lockfile_regeneration.py::"
        "test_nonuniversal_lock_fails_with_file_and_regeneration_command"
    ): (
        "replaced by test_pin_edited_without_relock_fails_with_project_and_command and "
        "test_lock_keeps_marker_dependencies: a uv.lock is universal by construction, so "
        "the remaining drift is a pin moved without a relock"
    ),
    (
        "tests/infra/test_security_lockfile_regeneration.py::"
        "test_python_version_is_read_from_manifest"
    ): (
        "replaced by tests/infra/test_shared_version_parity.py::test_security_tool_python"
        "_matches_the_manifest: each tool project's requires-python now carries the "
        "Python version"
    ),
    (
        "tests/infra/test_security_lockfile_regeneration.py::"
        "test_unpaired_file_is_refused[scanner.in]"
    ): (
        "replaced by test_project_without_lock_is_refused and "
        "test_entry_outside_a_tool_project_is_refused: there are no .in/.txt pairs, only "
        "projects that must carry a lock"
    ),
    (
        "tests/infra/test_security_lockfile_regeneration.py::"
        "test_unpaired_file_is_refused[scanner.txt]"
    ): (
        "replaced by test_project_without_lock_is_refused and "
        "test_entry_outside_a_tool_project_is_refused: there are no .in/.txt pairs, only "
        "projects that must carry a lock"
    ),
    ("tests/infra/test_security_tool_pins.py::test_control_unhashed_requirement_is_found"): (
        "renamed test_control_unhashed_distribution_is_found: the hash check reads "
        "uv.lock artifacts instead of requirements continuation lines"
    ),
    ("tests/infra/test_security_tool_pins.py::test_dependabot_tracks_the_tool_requirements"): (
        "renamed test_dependabot_tracks_the_tool_projects: the update source is a uv "
        "block over the tool project directories"
    ),
    (
        "tests/infra/test_security_tool_pins.py::"
        "test_each_tool_has_a_fully_hashed_requirements_file"
    ): (
        "replaced by test_each_tool_is_an_exactly_pinned_non_package_project, "
        "test_each_tool_lock_hashes_every_distribution and "
        "test_each_lock_resolves_the_pinned_version"
    ),
    ("tests/infra/test_security_tool_pins.py::test_lock_python_matches_the_declared_version"): (
        "replaced by tests/infra/test_shared_version_parity.py::test_security_tool_python"
        "_matches_the_manifest, which holds each tool project's requires-python to "
        "versions.json"
    ),
    ("tests/infra/test_security_tool_pins.py::test_workflow_installs_tools_with_required_hashes"): (
        "renamed test_workflow_installs_tools_from_their_locks_with_required_hashes: "
        "installs export each tool's lock and keep --require-hashes"
    ),
    (
        "tests/sage/test_processing_recovery.py::"
        "test_explicit_reabstract_uses_legacy_passages_without_reprojecting_source"
    ): (
        "replaced by test_explicit_reabstract_refuses_unverified_legacy_passages: "
        "bounded abstraction cannot reconstruct all legacy passages as trusted source evidence; "
        "the replacement asserts failure, no provider call, unknown scope and preserved passages"
    ),
    ("tests/sage/test_deprecation_warnings.py::test_the_shipped_registry_is_valid_and_empty"): (
        "renamed test_the_shipped_registry_is_valid_and_holds_the_timestamp_token_forms: "
        "the registry now ships the deprecated timestamp form of both concurrency tokens"
    ),
    (
        "tests/sage/test_deprecation_warnings.py::"
        "test_the_shipped_registry_is_valid_and_holds_the_timestamp_token_forms"
    ): (
        "renamed test_the_shipped_registry_is_valid_and_holds_its_declared_forms: "
        "the registry now also ships a deprecated response field"
    ),
    ("tests/infra/test_environment_drift.py::test_missing_reviewer_rule_is_a_violation"): (
        "replaced by test_reviewer_rule_is_optional: deployment environments no longer "
        "require a reviewer, only the main-only branch policy and no admin bypass"
    ),
    (
        "tests/infra/test_environment_drift.py::test_reviewer_rule_with_no_reviewers_is_a_violation"
    ): (
        "replaced by test_reviewer_rule_is_optional[empty-reviewer-rule]: an empty "
        "reviewer rule is now as acceptable as none"
    ),
    ("tests/sage/test_mcp_logging.py::test_call_tool_logs_failure_and_reraises"): (
        "inverted and renamed test_call_tool_logs_failure_and_returns_generic_envelope: "
        "an unexpected exception now reaches the caller as a generic internal_error "
        "envelope, with its text in the server log only"
    ),
    (
        "tests/sage/test_fastmcp_strict_args.py::"
        "test_t6_non_validation_error_tool_failure_still_propagates"
    ): (
        "renamed test_t6_non_validation_error_tool_failure_is_not_a_validation_envelope: "
        "a tool-body failure now returns internal_error rather than propagating, and "
        "the guard against translating it as a validation refusal is unchanged"
    ),
    (
        "tests/sage/test_postgres_schema.py::"
        "test_bootstrap_adds_a_new_column_to_an_already_provisioned_schema"
    ): (
        "parametrized over each additive documents column, so the case runs under "
        "its [stored_content_hash-text] and [adapter_config-jsonb] ids"
    ),
    (
        "tests/sage/test_reindex_chunks_script.py::"
        "test_reindex_skips_documents_already_at_current_version"
    ): (
        "inverted and renamed test_reindex_selects_documents_by_chunks_not_version: "
        "the script no longer stamps adapter_version, so the version no longer "
        "selects what it re-embeds"
    ),
    (
        "tests/sage/test_reindex_chunks_script.py::"
        "test_reindex_handles_source_type_with_no_adapter_registered"
    ): (
        "inverted and renamed test_reindex_reembeds_whatever_the_source_type: "
        "re-embedding reads stored passages, never a source, so no adapter is needed"
    ),
    (
        "tests/deploy/test_stub_server.py::"
        "test_stub_modules_import_the_shared_helper[test_cloud_preflight.py]"
    ): (
        "the preflight gate was split by theme and its stub server moved to "
        "_preflight_harness.py, so the import guard runs under that module's id"
    ),
    (
        "tests/deploy/test_cloud_preflight.py::"
        "test_sweep_marker_resolves_against_its_response_schema[/staging-edges-^[[:space:]]*\\\\[]"
    ): (
        "the staging-edges response became an object carrying read markers, so the "
        "sweep's marker is the required `items` field and the case runs under that id"
    ),
    (
        "tests/sage/test_mcp_docstring_disclosure_parity.py::"
        "test_unenrolled_pins_are_not_stale[sage_core-restore_vault_source_file]"
    ): (
        "the pair came clean and was enrolled, so it is now held by the enrolled-pair "
        "claim and identifier tests instead of a pin"
    ),
    (
        "tests/sage/test_mcp_docstring_disclosure_parity.py::"
        "test_unenrolled_pins_are_not_stale[sage_core-update_vault_config]"
    ): "the config update descriptions agree and their pair is held by the enrolled parity tests",
    "tests/sage/test_mcp_tool_description_budget.py::test_known_unconverted_is_not_stale": (
        "retired with the list it guarded: every registered tool now satisfies the "
        "description budget, so the budget gate holds each one unconditionally and "
        "there is no exemption list left to go stale"
    ),
    "tests/sage/test_mcp_server.py::test_docstring_documents_doc_id_alias[chain]": (
        "renamed test_published_tool_documents_doc_id_alias when the alias pin moved "
        "from the Python docstring to the text a client publishes, which is the "
        "description plus the parameter descriptions"
    ),
    "tests/sage/test_mcp_server.py::test_docstring_documents_doc_id_alias[get_document]": (
        "renamed test_published_tool_documents_doc_id_alias when the alias pin moved "
        "from the Python docstring to the text a client publishes, which is the "
        "description plus the parameter descriptions"
    ),
    "tests/sage/test_mcp_server.py::test_docstring_documents_doc_id_alias[list_headings]": (
        "renamed test_published_tool_documents_doc_id_alias when the alias pin moved "
        "from the Python docstring to the text a client publishes, which is the "
        "description plus the parameter descriptions"
    ),
    "tests/sage/test_mcp_server.py::test_docstring_documents_doc_id_alias[read_projection]": (
        "renamed test_published_tool_documents_doc_id_alias when the alias pin moved "
        "from the Python docstring to the text a client publishes, which is the "
        "description plus the parameter descriptions"
    ),
    "tests/sage/test_mcp_server.py::test_docstring_documents_doc_id_alias[read_section]": (
        "renamed test_published_tool_documents_doc_id_alias when the alias pin moved "
        "from the Python docstring to the text a client publishes, which is the "
        "description plus the parameter descriptions"
    ),
    "tests/deploy/test_cloud_preflight.py::test_sweep_marker_resolves_against_its_response_schema"
    "[/pending-metadata-^[[:space:]]*\\\\[]": (
        're-parametrized as [/pending-metadata-"total_available"] when the pending-metadata '
        "response became an object and the sweep's marker became a field name"
    ),
    "tests/app/test_app_unknown_parameter.py::"
    "test_undeclared_file_entry_field_is_a_nested_invalid_parameter": (
        "renamed test_undeclared_file_entry_field_names_the_entry_models_fields when a "
        "nested undeclared key became undeclared_key carrying the refusing model's "
        "field set"
    ),
    "tests/app/test_app_unknown_parameter.py::"
    "test_undeclared_parsed_metadata_key_is_a_nested_invalid_parameter": (
        "renamed test_undeclared_parsed_metadata_key_names_the_metadata_models_fields "
        "for the same reason"
    ),
    "tests/app/test_mcp_app_tools.py::TestAppBatchIngest::"
    "test_undeclared_file_entry_key_is_refused": (
        "renamed test_undeclared_file_entry_key_names_the_accepted_set when the refusal "
        "gained the entry's field set"
    ),
    "tests/app/test_mcp_app_tools.py::TestAppBatchIngest::"
    "test_undeclared_parsed_metadata_key_is_refused": (
        "renamed test_undeclared_parsed_metadata_key_names_the_accepted_set for the same reason"
    ),
    "tests/app/test_mcp_app_tools.py::TestAppBatchIngest::"
    "test_wrong_typed_parsed_metadata_is_refused[undeclared-key-wins]": (
        "split out as test_an_undeclared_name_wins_over_a_bad_value_in_the_same_object "
        "when the undeclared key stopped sharing a code with the wrong-typed values the "
        "remaining arms cover"
    ),
    "tests/sage/test_batch_ingest_endpoint.py::"
    "test_b26_undeclared_file_entry_key_is_invalid_parameter": (
        "renamed test_b26_undeclared_file_entry_key_names_the_accepted_set when the "
        "refusal moved to undeclared_key and gained the upload entry's field set"
    ),
    "tests/sage/test_validation_envelope_parity.py::"
    "test_unknown_item_field_parity_between_surfaces": (
        "renamed test_undeclared_item_field_parity_between_surfaces when both surfaces "
        "began answering with the item model's field set at the same location"
    ),
    "tests/test_development_policy_proposal.py::test_proposal_does_not_install_governing_pointer": (
        "Activation candidate intentionally selects the guide/profile; replaced by "
        "test_candidate_selection_is_explicit_and_live_activation_fails_closed and "
        "test_policy_conformance_accepts_both_activation_states."
    ),
    "tests/test_development_policy_proposal.py::"
    "test_candidate_selection_is_explicit_and_live_activation_fails_closed": (
        "renamed test_candidate_selection_is_explicit_and_needs_no_activation_receipt "
        "when the activation-receipt binding was retired and the test began asserting "
        "its absence"
    ),
    "tests/test_specialized_source_package.py::"
    "test_declared_local_references_survive_source_and_target_layouts": (
        "Canonical repository procedures no longer ship through the historical overlay; "
        "test_canonical_repository_references_remain_resolvable preserves source and "
        "applicable target-link checks."
    ),
    "tests/test_specialized_runtime.py::test_procedures_enter_actual_host_selector[batch]": (
        "batch procedure retired; the [cohort] case checks its replacement"
    ),
    "tests/test_specialized_runtime.py::"
    "test_distribution_entrypoints_require_actual_host_selection[batch]": (
        "batch entry point retired; the [cohort] case checks its replacement"
    ),
    "tests/test_specialized_runtime.py::"
    "test_batch_contract_preserves_writer_and_completion_boundaries": (
        "renamed test_cohort_contract_preserves_writer_and_completion_boundaries when the "
        "batch procedure was replaced by the cohort procedure"
    ),
    **{
        "tests/sage/test_adapters.py::TestMarkdownDialect::"
        f"test_ad_172_every_repository_markdown_document_projects_as_it_did[{path}]": (
            "the batch procedure document was deleted when the cohort procedure replaced it"
        )
        for path in (
            "docs/development/distribution/skills/batch/SKILL.md",
            "docs/development/operations/batch.md",
            "docs/development/operations/references/batch-history.md",
            "docs/development/proposed/specialized-skills/batch/SKILL.md",
        )
    },
    "tests/test_specialized_source_package.py::"
    "test_installable_composition_uses_one_shared_smoke_and_unversioned_batch": (
        "renamed test_installable_composition_uses_one_shared_smoke_and_versioned_cohort "
        "when the unversioned batch component was replaced by the versioned cohort component"
    ),
    **{
        f"tests/sage/test_adapter_config_refusal.py::"
        f"test_ad_185_a_malformed_source_keeps_its_reporting_{surface}": (
            f"renamed test_ad_185_a_malformed_source_is_not_a_config_refusal_{surface} "
            "when an unreadable source gained its own typed refusal, which the "
            "retargeted assertion now pins"
        )
        for surface in ("in_a_batch", "on_ingest_document")
    },
    "tests/sage/test_mcp_server.py::test_error_response_vault_not_found_returns_unknown_vault": (
        "renamed test_error_response_vault_not_found_carries_the_typed_envelope when an "
        "unregistered vault became the vault_not_found refusal on both surfaces"
    ),
    "tests/sage/test_graph_store_seam.py::test_stub_hash_lookup_signature_matches_port": (
        "single-method stub signature check absorbed by the stub arm of the graph-store "
        "signature gate, which covers every port method"
    ),
    **{
        f"tests/sage/test_retrieval.py::"
        f"test_semantic_and_keyword_responses_are_not_degraded[{mode}]": (
            "pinned scored modes carrying no budget element; replaced by "
            "test_scored_responses_reach_a_budget_outcome_but_never_the_catalog_degrade, "
            "which requires one now that scored responses are excerpted over budget"
        )
        for mode in ("semantic", "keyword")
    },
    "tests/test_pipeline_poll_discipline.py::test_no_fixture_yields_an_unsettled_document": (
        "renamed test_no_fixture_hands_off_an_unsettled_document when the unwaited-fixture "
        "arm began anchoring on return and completion as well as yield"
    ),
    "tests/app/test_frontend_type_conformance.py::test_reader_refuses_a_heritage_clause": (
        "replaced by test_reader_resolves_a_heritage_clause when the reader began resolving "
        "bare-name heritage; the forms it still refuses are pinned by "
        "test_reader_refuses_heritage_it_does_not_model"
    ),
    **{
        f"tests/app/test_bff_cloud_ingest.py::test_app_{old}_{rest}": (
            f"renamed test_app_{new}_{rest}: its APP number duplicated one in "
            "test_bff_standalone_app.py, which shares the APP-NNN sequence"
        )
        for old, new, rest in (
            ("009", "025", "cloud_ingest_route_stays_co_located_only"),
            ("010", "026", "cloud_batch_upload_via_proxy_requires_session"),
        )
    },
    "tests/sage/test_passage_replace_if_unchanged.py": (
        "the content-store compare-and-replace and per-document passage write lock it pinned "
        "are removed; migrate_vault now excludes pipeline work at the vault level"
    ),
    **{
        f"tests/sage/test_content_store_seam.py::"
        f"test_cs5_binding_signature_matches_port[replace_chunks_if_unchanged-{binding}]": (
            "signature arm for a port method removed from the port and every binding"
        )
        for binding in ("PostgresContentStore", "StubContentStore")
    },
    **{
        f"tests/sage/test_passage_bound_migration.py::{name}": (
            "pinned the division deferring a document to a later migration run, which the "
            "vault-level migration exclusion replaces; covered by "
            "test_migration_pipeline_exclusion.py"
        )
        for name in (
            "test_a_document_with_pipeline_work_in_flight_is_left_for_a_later_run",
            "test_passages_rewritten_while_the_division_embeds_are_not_overwritten",
            "test_a_document_left_for_a_later_run_is_logged_with_its_reason",
        )
    },
    **{
        f"tests/sage/test_passage_bound_migration.py::"
        f"test_a_document_mid_pipeline_is_left_for_a_later_run[{status}]": (
            "inverted and renamed test_a_document_at_a_non_terminal_status_is_divided now that "
            "the division no longer skips a non-terminal document"
        )
        for status in ("indexing_in_progress", "abstraction_in_progress")
    },
    "tests/sage/test_passage_bound_migration.py::"
    "test_the_division_holds_the_document_while_it_embeds": (
        "renamed test_the_division_holds_the_document_from_its_read_to_its_write when it began "
        "observing the per-document lock at the read as well as the embed"
    ),
    "tests/sage/test_list_headings.py::test_list_headings_returns_only_authored_headings": (
        "renamed test_list_headings_leaks_no_internal_marker: the listing may now carry the "
        "empty path, so the name states the property the unchanged assertion checks"
    ),
    **{
        f"tests/app/test_frontend_type_conformance.py::{gate}[{interface}]": (
            "the frontend type conformance gate began reading a second specification and its "
            "per-interface ids were keyed by specification; the same pair runs as core-<name>"
        )
        for gate, interfaces in (
            ("test_schema_properties_are_declared_on_the_interface", _CONFORMANCE_INTERFACES),
            ("test_interface_declares_no_property_absent_from_the_schema", _CONFORMANCE_INTERFACES),
            (
                "test_member_names_the_interface_of_each_enrolled_component_it_references",
                _CONFORMANCE_INTERFACES,
            ),
            (
                "test_required_request_properties_are_not_optional_on_the_interface",
                _CONFORMANCE_REQUESTS,
            ),
            ("test_stream_member_optionality_matches_the_required_list", _CONFORMANCE_STREAMS),
        )
        for interface in interfaces.split()
    },
    "tests/app/test_frontend_type_conformance.py::"
    "test_stream_enrollment_matches_the_event_stream_contract": (
        "parametrized by specification when the gate began reading a second one; the same "
        "check runs as [core]"
    ),
    **{
        f"tests/sage/test_mcp_heavy_parameter_descriptions.py::{test_id}": (
            "superseded by the per-tool presented-size ceiling in "
            "test_mcp_presented_size_budget, which bounds each parameter's text as part of "
            "its tool's whole presented size"
        )
        for test_id in (
            "test_heavy_parameter_ceilings_name_published_parameters",
            *(
                f"test_heavy_parameter_description_within_ceiling[{key}]"
                for key in (
                    "bulk_ingest_document.files",
                    "bulk_ingest_document.infer_edges",
                    "create_edges.items",
                    "ingest_document.dry_run",
                    "search.query",
                    "search.response_mode",
                    "update_lifecycles.items",
                    "update_metadata.items",
                )
            ),
        )
    },
    **{
        (
            "tests/sage/test_content_store_seam.py::"
            f"test_cs5_binding_signature_matches_port[passage_vector_ranks_indexed_structure-{binding}]"
        ): (
            "the port method became passage_vector_is_current once the vector's "
            "currency covered more than its structure, so the case runs under that id"
        )
        for binding in ("PostgresContentStore", "StubContentStore")
    },
    **{
        f"tests/sage/test_rest_unknown_parameter.py::{test}[confirm_staging_edge]": (
            "confirm_staging_edge declares an optional body carrying agent, so it "
            "is no longer a bodyless operation; its body refusals and its empty-object "
            "acceptance are asserted in tests/sage/test_write_provenance.py"
        )
        for test in (
            "test_json_field_on_bodyless_operation_refused",
            "test_empty_object_body_on_bodyless_operation_accepted",
        )
    },
    "tests/sage/test_access_control.py": (
        "the per-vault user registry is removed, so owner bootstrap and register_user have "
        "nothing to test"
    ),
    "tests/sage/test_alias_invariants.py::test_invalid_inputs_rejected[UserIdStr-empty_string]": (
        "UserIdStr and the invalid_user_id code are removed with the per-vault user registry"
    ),
    "tests/sage/test_alias_invariants.py::test_invalid_inputs_rejected[UserIdStr-extended_uuid]": (
        "UserIdStr and the invalid_user_id code are removed with the per-vault user registry"
    ),
    "tests/sage/test_alias_invariants.py::test_invalid_inputs_rejected[UserIdStr-non_hex_chars]": (
        "UserIdStr and the invalid_user_id code are removed with the per-vault user registry"
    ),
    "tests/sage/test_alias_invariants.py::test_invalid_inputs_rejected[UserIdStr-random_text]": (
        "UserIdStr and the invalid_user_id code are removed with the per-vault user registry"
    ),
    "tests/sage/test_alias_invariants.py::test_invalid_inputs_rejected[UserIdStr-truncated_uuid]": (
        "UserIdStr and the invalid_user_id code are removed with the per-vault user registry"
    ),
    (
        "tests/sage/test_alias_invariants.py::"
        "test_invalid_inputs_rejected[UserIdStr-wrong_separator]"
    ): ("UserIdStr and the invalid_user_id code are removed with the per-vault user registry"),
    (
        "tests/sage/test_alias_invariants.py::"
        "test_user_id_non_canonical_inputs_normalized_to_canonical[brace_wrapped]"
    ): ("UserIdStr and the invalid_user_id code are removed with the per-vault user registry"),
    (
        "tests/sage/test_alias_invariants.py::"
        "test_user_id_non_canonical_inputs_normalized_to_canonical[mixed_case]"
    ): ("UserIdStr and the invalid_user_id code are removed with the per-vault user registry"),
    (
        "tests/sage/test_alias_invariants.py::"
        "test_user_id_non_canonical_inputs_normalized_to_canonical[no_hyphens_hex]"
    ): ("UserIdStr and the invalid_user_id code are removed with the per-vault user registry"),
    (
        "tests/sage/test_alias_invariants.py::"
        "test_user_id_non_canonical_inputs_normalized_to_canonical[urn_prefixed]"
    ): ("UserIdStr and the invalid_user_id code are removed with the per-vault user registry"),
    "tests/sage/test_alias_invariants.py::test_uuid_format_is_what_the_alias_emits[UserIdStr]": (
        "UserIdStr and the invalid_user_id code are removed with the per-vault user registry"
    ),
    "tests/sage/test_alias_invariants.py::test_valid_inputs_accepted[UserIdStr]": (
        "UserIdStr and the invalid_user_id code are removed with the per-vault user registry"
    ),
    "tests/sage/test_api_integration.py::test_register_user_201": (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    "tests/sage/test_graph_store_seam.py::test_concrete_signature_matches_port[get_user]": (
        "the graph-store port no longer stores users; the per-vault user registry is removed"
    ),
    (
        "tests/sage/test_graph_store_seam.py::"
        "test_concrete_signature_matches_port[get_user_by_display_name]"
    ): ("the graph-store port no longer stores users; the per-vault user registry is removed"),
    "tests/sage/test_graph_store_seam.py::test_concrete_signature_matches_port[insert_user]": (
        "the graph-store port no longer stores users; the per-vault user registry is removed"
    ),
    "tests/sage/test_graph_store_seam.py::test_concrete_signature_matches_port[list_users]": (
        "the graph-store port no longer stores users; the per-vault user registry is removed"
    ),
    "tests/sage/test_graph_store_seam.py::test_stub_signature_matches_port[get_user]": (
        "the graph-store port no longer stores users; the per-vault user registry is removed"
    ),
    (
        "tests/sage/test_graph_store_seam.py::"
        "test_stub_signature_matches_port[get_user_by_display_name]"
    ): ("the graph-store port no longer stores users; the per-vault user registry is removed"),
    "tests/sage/test_graph_store_seam.py::test_stub_signature_matches_port[insert_user]": (
        "the graph-store port no longer stores users; the per-vault user registry is removed"
    ),
    "tests/sage/test_graph_store_seam.py::test_stub_signature_matches_port[list_users]": (
        "the graph-store port no longer stores users; the per-vault user registry is removed"
    ),
    "tests/sage/test_mcp_server.py::test_error_response_maps_typed_alias_family[invalid_user_id]": (
        "UserIdStr and the invalid_user_id code are removed with the per-vault user registry"
    ),
    (
        "tests/sage/test_mcp_server.py::"
        "test_translate_validation_error_maps_typed_alias_family[invalid_user_id]"
    ): ("UserIdStr and the invalid_user_id code are removed with the per-vault user registry"),
    (
        "tests/sage/test_mcp_tool_conformance.py::"
        "test_openapi_operation_has_mcp_tool[sage_core-get_editors]"
    ): (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    (
        "tests/sage/test_mcp_tool_conformance.py::"
        "test_openapi_operation_has_mcp_tool[sage_core-register_user]"
    ): (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    (
        "tests/sage/test_mcp_tool_conformance.py::"
        "test_openapi_operation_has_mcp_tool[sage_core-set_editors]"
    ): (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    (
        "tests/sage/test_openapi_conformance.py::"
        "test_alias_typed_params_declare_their_400[POST /sage_vaults/{vault_id}/users -> inva"
        "lid_vault_id]"
    ): (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    (
        "tests/sage/test_openapi_conformance.py::"
        "test_live_openapi_matches_yaml_error_envelope[POST /sage_vaults/{vault_id}/users -> "
        "400]"
    ): (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    (
        "tests/sage/test_openapi_conformance.py::"
        "test_live_openapi_matches_yaml_error_envelope[POST /sage_vaults/{vault_id}/users -> "
        "404]"
    ): (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    (
        "tests/sage/test_openapi_conformance.py::"
        "test_live_openapi_matches_yaml_error_envelope[POST /sage_vaults/{vault_id}/users -> "
        "422]"
    ): (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    "tests/sage/test_postgres_graph_store.py::test_pg_row_to_user_populates_every_field": (
        "the graph-store port no longer stores users; the per-vault user registry is removed"
    ),
    (
        "tests/sage/test_published_shape_parity.py::"
        "test_alias_publishes_its_declared_shape[UserIdStr-serialization]"
    ): ("UserIdStr and the invalid_user_id code are removed with the per-vault user registry"),
    (
        "tests/sage/test_published_shape_parity.py::"
        "test_alias_publishes_its_declared_shape[UserIdStr-validation]"
    ): ("UserIdStr and the invalid_user_id code are removed with the per-vault user registry"),
    (
        "tests/sage/test_published_shape_parity.py::"
        "test_refusal_code_is_the_validators_own[UserIdStr]"
    ): ("UserIdStr and the invalid_user_id code are removed with the per-vault user registry"),
    "tests/sage/test_rest_unknown_parameter.py::test_declared_body_not_refused[register_user]": (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    "tests/sage/test_rest_unknown_parameter.py::test_unknown_body_field_refused[register_user]": (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    "tests/sage/test_router_conformance.py::test_route_models_are_pydantic[sage-users]": (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    "tests/sage/test_router_conformance.py::test_router_conformance[sage-users]": (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    (
        "tests/sage/test_typed_alias_coverage.py::"
        "test_fastapi_route_param_coverage[sage.api.dependencies.get_user_service.vault_id]"
    ): ("the graph-store port no longer stores users; the per-vault user registry is removed"),
    (
        "tests/sage/test_typed_alias_coverage.py::"
        "test_fastapi_route_param_coverage[sage.api.routers.users.register_user.vault_id]"
    ): (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    "tests/sage/test_typed_alias_coverage.py::test_typed_alias_coverage[EditorList.document_id]": (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    (
        "tests/sage/test_typed_alias_coverage.py::"
        "test_typed_alias_coverage[SetEditorsRequest.user_ids]"
    ): ("UserIdStr and the invalid_user_id code are removed with the per-vault user registry"),
    "tests/sage/test_typed_alias_coverage.py::test_typed_alias_coverage[User.id]": (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    (
        "tests/sage/test_typed_alias_coverage.py::"
        "test_typed_alias_validator_raises_structured_custom_error[invalid_user_id]"
    ): ("UserIdStr and the invalid_user_id code are removed with the per-vault user registry"),
    (
        "tests/sage/test_vault_config_api.py::"
        "test_create_vault_rolls_back_when_bootstrap_owner_fails_post_register"
    ): (
        "folded into test_create_vault_rolls_back_yaml_on_initialize_failure: owner "
        "bootstrap is removed, so nothing can fail once the services are registered"
    ),
    (
        "tests/sage/test_vault_not_found_refusal_parity.py::"
        "test_vault_scoped_operations_declare_vault_not_found[sage_core-get_editors]"
    ): (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    (
        "tests/sage/test_vault_not_found_refusal_parity.py::"
        "test_vault_scoped_operations_declare_vault_not_found[sage_core-register_user]"
    ): (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    (
        "tests/sage/test_vault_not_found_refusal_parity.py::"
        "test_vault_scoped_operations_declare_vault_not_found[sage_core-set_editors]"
    ): (
        "the per-vault user registry and its editor contract are removed; nothing registers a"
        " user or accepts a user id"
    ),
    "tests/sage/test_write_attribution.py::test_u1_principal_actor_derivation[delegated-oid]": (
        "re-parametrized for the stable key: the cases run under their delegated-tenant-* and"
        " delegated-issuer-* ids"
    ),
    "tests/sage/test_write_attribution.py::test_u1_principal_actor_derivation[delegated-sub]": (
        "re-parametrized for the stable key: the cases run under their delegated-tenant-* and"
        " delegated-issuer-* ids"
    ),
    "tests/sage/test_write_attribution.py::test_u1_principal_actor_derivation[delegated-upn]": (
        "re-parametrized for the stable key: the cases run under their delegated-tenant-* and"
        " delegated-issuer-* ids"
    ),
    (
        "tests/app/test_mcp_vault_management.py::TestSageUpdateVaultConfig::"
        "test_update_rewrite_drops_an_ignored_legacy_section"
    ): (
        "parametrized over every retired section, so the case runs under its "
        "[source_adapters], [access_control_defaults] and [vault.members] ids"
    ),
    (
        "tests/sage/test_mcp_self_documentation.py::"
        "test_maintenance_parameters_publish_their_request_field"
        "[update_vault_config-access_control_defaults]"
    ): "the update_vault_config access_control_defaults parameter is retired",
    (
        "tests/sage/test_vault_source_store_seam.py::"
        "test_vss_b1_load_config_warns_on_retired_section[document_store]"
    ): (
        "parametrized over every retired section, so each binding runs under its "
        "<binding>-<section> ids"
    ),
    (
        "tests/sage/test_vault_source_store_seam.py::"
        "test_vss_b1_load_config_warns_on_retired_section[filesystem]"
    ): (
        "parametrized over every retired section, so each binding runs under its "
        "<binding>-<section> ids"
    ),
    (
        "tests/infra/test_build_images_reusable.py::"
        "test_the_layer_cache_is_read_everywhere_and_written_only_where_it_is_read"
    ): (
        "renamed test_the_layer_cache_is_read_everywhere_and_written_only_on_request: "
        "the cache is now written by the deploy arm and an explicit write_cache caller "
        "rather than by every default-branch push"
    ),
    ("tests/sage/test_version_token.py::test_an_updated_at_token_still_works_and_is_warned"): (
        "replaced by test_an_updated_at_token_is_refused_as_stale_read: the deprecated "
        "timestamp form of the concurrency tokens is withdrawn (CAS-ADR-008 clause 8)"
    ),
    (
        "tests/sage/test_version_token.py::test_a_stale_updated_at_token_is_refused_in_its_own_form"
    ): (
        "replaced by test_an_updated_at_token_is_refused_as_stale_read: a timestamp no "
        "longer has a form of its own; refusals carry the version_token"
    ),
    (
        "tests/sage/test_version_token.py::"
        "test_an_updated_at_head_token_still_supersedes_and_is_warned"
    ): (
        "replaced by test_an_updated_at_head_token_is_refused_as_stale_chain_head: the "
        "deprecated timestamp form of expected_head_version is withdrawn"
    ),
    (
        "tests/sage/test_expected_head_version.py::"
        "test_race_loser_reports_head_version_in_timestamp_form"
    ): (
        "removed with the timestamp token form: a timestamp no longer reaches the race; "
        "test_t4_parallel_same_version_one_wins_one_stale covers the version_token report, "
        "its race fixture advancing the head so the head's and successor's tokens differ"
    ),
    **{
        node: (
            "the multipart bulk-ingest operation is renamed bulk_ingest_document_upload, "
            "so the case runs under that id"
        )
        for node in (
            "tests/sage/test_mcp_tool_conformance.py::"
            "test_delivery_form_options_reach_the_named_counterpart"
            "[REST_ONLY_OPERATIONS-sage_core-batch_ingest_documents]",
            "tests/sage/test_mcp_tool_conformance.py::"
            "test_named_counterpart_exists_on_the_other_surface"
            "[REST_ONLY_OPERATIONS-sage_core-batch_ingest_documents]",
            "tests/sage/test_mcp_tool_conformance.py::"
            "test_openapi_operation_has_mcp_tool[sage_core-batch_ingest_documents]",
            "tests/sage/test_rest_unknown_parameter.py::"
            "test_declared_query_not_refused[batch_ingest_documents]",
            "tests/sage/test_rest_unknown_parameter.py::"
            "test_unknown_query_parameter_refused[batch_ingest_documents]",
            "tests/sage/test_typed_alias_coverage.py::test_fastapi_route_param_coverage"
            "[sage.api.routers.ingestion.batch_ingest_documents.vault_id]",
            "tests/sage/test_vault_not_found_refusal_parity.py::"
            "test_vault_scoped_operations_declare_vault_not_found"
            "[sage_core-batch_ingest_documents]",
        )
    },
    (
        "tests/sage/test_mcp_tool_conformance.py::"
        "test_named_counterpart_exists_on_the_other_surface"
        "[MCP_ONLY_TOOLS-sage_core-update_staging_edge]"
    ): (
        "update_staging_edge gained a same-named REST operation, so it is no longer "
        "an MCP-only tool; the pair is held by the paired-operation conformance tests"
    ),
    "tests/app/test_bff_auth.py::test_g1_obo_client_attaches_delegated_bearer": (
        "renamed test_g1_sage_client_attaches_delegated_bearer when the client class "
        "was renamed DelegatedSageClient: it performs no on-behalf-of exchange"
    ),
    "tests/app/test_bff_auth.py::test_g2_obo_client_never_calls_sage_without_a_token": (
        "renamed test_g2_sage_client_never_calls_sage_without_a_token for the same reason"
    ),
    "tests/app/test_bff_standalone_app.py::test_app_006_proxy_forwards_with_obo_token": (
        "renamed test_app_006_proxy_forwards_with_delegated_token for the same reason"
    ),
    "tests/app/test_bff_transport.py::test_tx_008_obo_client_builds_an_explicit_generous_timeout": (
        "renamed test_tx_008_sage_client_builds_an_explicit_generous_timeout for the same reason"
    ),
}


# ---------------------------------------------------------------------------
# Measurement
# ---------------------------------------------------------------------------


class _SurfacePlugin:
    """Record every collected item and whether it would actually run.

    ``pytest_collection_modifyitems`` is the last hook that sees the whole
    collected set, and it runs under ``--collect-only``, so the walk costs one
    collection pass rather than a suite run. ``evaluate_skip_marks`` returns a
    ``Skip`` for an item a ``skip`` or ``skipif`` mark takes out of the run,
    and ``None`` for one that survives to execution.

    Skips raised at run time -- from inside a fixture or a test body -- are
    invisible here, because nothing has run. That is a known limit: this
    measures the statically determined active set, which is where both
    observed contractions lived.
    """

    def __init__(self) -> None:
        self.collected: list[str] = []
        self.active: list[str] = []

    def pytest_collection_modifyitems(self, items: list[Any]) -> None:
        for item in items:
            self.collected.append(item.nodeid)
            if evaluate_skip_marks(item) is None:
                self.active.append(item.nodeid)


def measure(target: str) -> Surface:
    """Collect ``target`` and return its collected and active node id sets.

    ``-n 0`` keeps collection on one process: the parallel default would both
    distribute the walk and, through the worker-sizing hook, open a database
    connection this measurement has no use for. ``-p no:cacheprovider`` keeps
    the run from writing a cache directory into the tree being measured, which
    matters when that tree is a throwaway checkout of another revision.
    """
    import pytest

    plugin = _SurfacePlugin()
    outcome = pytest.main(
        ["--collect-only", "-q", "-p", "no:cacheprovider", "-n", "0", target],
        plugins=[plugin],
    )
    return {
        "target": target,
        "exit_code": int(outcome),
        "collected": sorted(plugin.collected),
        "active": sorted(plugin.active),
    }


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------


def leaf_key(node_id: str) -> str:
    """The part of a node id that survives moving the test to another module.

    ``tests/sage/test_x.py::TestThing::test_case[a]`` yields
    ``TestThing::test_case[a]``. A node id with no module separator is its own
    leaf key.
    """
    marker = ".py::"
    index = node_id.rfind(marker)
    return node_id if index == -1 else node_id[index + len(marker) :]


def is_declared(node_id: str, removals: dict[str, str]) -> bool:
    """True when ``node_id`` is covered by a declared-removal entry.

    An entry matches exactly, or as a prefix when it ends in ``::`` (a class or
    module boundary) or ``.py`` (a whole module). Bare substring matching is
    deliberately not offered: it would let a short entry silently cover tests
    nobody meant to waive.
    """
    if node_id in removals:
        return True
    return any(
        node_id.startswith(entry)
        for entry in removals
        if entry.endswith("::") or entry.endswith(".py")
    )


def classify(
    base: Surface,
    head: Surface,
    removals: dict[str, str] | None = None,
) -> dict[str, list[str]]:
    """Partition the base-to-head change in the active set.

    ``lost`` is the only failing category. ``deactivated`` is the subset of it
    that head still collects -- the test is still there and still parses, it
    just no longer runs -- because that distinction points at a different fix
    from a deletion.

    The relocation escape compares leaf-key *populations*, not membership.
    Method names repeat heavily across parallel modules in a suite of any size,
    so asking only whether the leaf key still exists somewhere cannot separate
    "this test moved" from "a namesake in another module survived and this one
    is gone" -- and under that weaker rule, deleting a whole module whose names
    recur elsewhere reports every one of its tests as relocated and exits
    clean. Requiring the head's count for a leaf key to hold at the base's
    keeps a true move (the count is unchanged) and reports a deletion beside a
    namesake (the count drops).
    """
    entries = KNOWN_TEST_REMOVALS if removals is None else removals
    base_active = set(base["active"])
    head_active = set(head["active"])
    head_collected = set(head["collected"])
    base_leaves = Counter(leaf_key(node_id) for node_id in base_active)
    head_leaves = Counter(leaf_key(node_id) for node_id in head_active)

    lost: list[str] = []
    moved: list[str] = []
    declared: list[str] = []
    for node_id in sorted(base_active - head_active):
        leaf = leaf_key(node_id)
        if is_declared(node_id, entries):
            declared.append(node_id)
        elif head_leaves[leaf] >= base_leaves[leaf]:
            moved.append(node_id)
        else:
            lost.append(node_id)

    return {
        "lost": lost,
        "deactivated": [node_id for node_id in lost if node_id in head_collected],
        "moved": moved,
        "declared": declared,
        "added": sorted(head_active - base_active),
    }


def _section(title: str, entries: list[str]) -> str:
    head = entries[:_MAX_REPORTED]
    body = "\n".join(f"  {entry}" for entry in head)
    overflow = len(entries) - len(head)
    tail = f"\n  ... and {overflow} more" if overflow > 0 else ""
    return f"{title} ({len(entries)}):\n{body}{tail}"


def format_report(
    base: Surface,
    head: Surface,
    verdict: dict[str, list[str]],
) -> str:
    """Render the comparison, failing sections first."""
    lines = [
        f"tests active: {len(base['active'])} before, {len(head['active'])} after "
        f"({len(base['collected'])} and {len(head['collected'])} collected)",
    ]
    if verdict["lost"]:
        lines.append("")
        lines.append(_section("Tests that no longer run", verdict["lost"]))
        if verdict["deactivated"]:
            lines.append("")
            lines.append(
                _section(
                    "  of which are still collected, so they were gated rather than removed",
                    verdict["deactivated"],
                )
            )
        lines.append("")
        lines.append(
            "Each of these ran before this change and does not run now. If that is "
            "deliberate, add the node id (or a '::' / '.py' prefix) to "
            "KNOWN_TEST_REMOVALS in scripts/check_test_surface.py with a one-line "
            "reason, so the removal is visible in the diff."
        )
    for title, key in (
        ("Tests moved to another module", "moved"),
        ("Declared removals", "declared"),
    ):
        if verdict[key]:
            lines.append("")
            lines.append(_section(title, verdict[key]))
    if verdict["added"]:
        lines.append("")
        lines.append(f"newly running: {len(verdict['added'])}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _load(path: str) -> Surface:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _run_compare(base_path: str, head_path: str) -> int:
    base = _load(base_path)
    head = _load(head_path)

    if len(base["active"]) < MIN_BASE_ACTIVE:
        print(
            f"the earlier measurement carries {len(base['active'])} active tests, "
            f"below the floor of {MIN_BASE_ACTIVE}; refusing to report a comparison "
            "against a measurement that appears to have examined nothing",
            file=sys.stderr,
        )
        return 1

    verdict = classify(base, head)
    print(format_report(base, head, verdict))
    return 1 if verdict["lost"] else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare the set of tests that actually run, before and after a change."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--emit",
        action="store_true",
        help="measure this tree and write the collected and active node id sets.",
    )
    mode.add_argument(
        "--compare",
        nargs=2,
        metavar=("EARLIER", "LATER"),
        help="compare two measurements and fail if any test stopped running.",
    )
    parser.add_argument(
        "--target",
        default="tests",
        help="path to collect when emitting (default: tests).",
    )
    parser.add_argument(
        "--out",
        help="write the measurement here instead of standard output.",
    )
    args = parser.parse_args(argv)

    if args.compare:
        return _run_compare(*args.compare)

    surface = measure(args.target)
    if surface["exit_code"] not in (0, 5):
        print(
            f"collection of {args.target!r} failed with pytest exit code "
            f"{surface['exit_code']}; the measurement is unusable",
            file=sys.stderr,
        )
        return 1

    payload = json.dumps(surface, indent=2)
    if args.out:
        Path(args.out).write_text(payload + "\n", encoding="utf-8")
        print(
            f"{len(surface['active'])} of {len(surface['collected'])} collected tests "
            f"would run; wrote {args.out}"
        )
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
