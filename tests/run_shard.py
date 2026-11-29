"""Run regression tests with optional CI enforcement of the required UI checks."""

import argparse
import os
from collections import Counter
from pathlib import Path
import unittest
from time import perf_counter


WINDOWS_SHARDS = ("conversation-editor", "remaining", "chromium")
CONVERSATION_EDITOR_MODULES = {
    "tests.editor.test_dashboard_editor",
    "tests.editor.test_editor_semantic_project",
    "tests.junie.test_junie_conversation",
    "tests.junie.test_junie_steering",
    "tests.runs.test_parallel_dashboard",
    "tests.migration.test_reference_refresh",
}

REQUIRED_UI = {
    "tests.browser.test_browser_run.BrowserRunnerTests.test_rule_draft_waits_and_diagnostics",
    "tests.browser.test_settings_browser.SettingsBrowserTests.test_settings_round_trip_in_chromium",
    "tests.browser.test_editor_run_isolation.EditorRunIsolationTests.test_same_file_in_multiple_runs_with_delayed_responses",
    "tests.browser.test_parallel_demo.ParallelDemoTests.test_five_workers_fifo_resume_and_cancellation",
}


REQUIRED_RUN_MODELS = {
    "tests.runs.test_run_state_contract_models.CurrentRunContractsTests.test_edits_require_a_fresh_check_only_for_the_reviewed_target",
    "tests.runs.test_run_state_contract_models.CurrentRunContractsTests.test_models_finish_and_witness_positive_paths",
    "tests.runs.test_run_state_contract_models.CurrentRunContractsTests.test_mutant_shortest_paths",
    "tests.runs.test_run_state_contract_traces.QueueContractTraceTests.test_restore_preserves_fifo_and_original_operation_ids",
    "tests.runs.test_run_state_contract_traces.QueueContractTraceTests.test_null_settings_are_explicit_and_invalid_saved_jobs_are_never_repaired",
    *("tests.runs.test_run_state_queue_settings_model.QueueSettingsModelTests." + name for name in (
        "test_model_finishes_with_settings_and_lifecycle_witnesses",
        "test_submitted_values_launch_after_changes_and_restarts",
        "test_mutants_have_named_shortest_counterexamples",
    )),
    *("tests.runs.test_run_state_contract_traces.QueueSettingsTraceTests." + name for name in (
        "test_launch_matches_snapshot_after_setting_changes_and_restarts",
        "test_refusal_retains_invalid_records_and_never_launches",
    )),
    *("tests.runs.test_run_state_contract_traces.ContractTraceTests." + name for name in (
        "test_edited_target_rejects_old_finding_without_writing",
        "test_approval_is_local_but_completion_needs_both_current_targets",
        "test_saved_evidence_is_not_inferred_or_rewritten",
        "test_editor_reopens_and_replays_only_the_same_request_and_version",
        "test_completion_gates_and_wrong_trace_projection",
    )),
    "tests.quality.test_workflow_mutations.WorkflowMutationTests.test_current_run_contract_mutations_are_detected",
    "tests.runs.test_run_state_model_traces.RunStateModelTraceTests.test_apply_plan_survives_interruption_and_rejects_manual_edit",
    "tests.runs.test_run_state_live_traces.RunQueueTraceTests.test_stopped_unconfirmed_run_stays_fenced_when_waiting_run_restarts",
    "tests.runs.test_run_state_live_traces.VerificationTraceTests.test_rebuild_disqualifies_old_revision_and_requires_checker_or_approval",
    "tests.runs.test_run_state_live_traces.HookTraceTests.test_unknown_hook_is_not_replayed_until_explicit_verified_retry",
    *("tests.runs.test_run_state_models.RunStateModelsTests." + name for name in (
        "test_run_slot_safety_and_recovery",
        "test_verification_evidence_for_required_and_optional_checker",
        "test_partial_adoption_and_hook_recovery",
        "test_shortest_counterexample_for_duplicate_start",
        "test_shortest_counterexample_for_fenced_adoption",
        "test_shortest_counterexample_for_missing_exit_fence",
        "test_shortest_counterexample_for_stale_success",
        "test_restart_cannot_discard_an_unfinalized_hook_attempt",
        "test_incomplete_search_is_a_failure",
    )),
    *("tests.runs.test_run_state_extended_models.ExtendedRunStateModelsTests." + name for name in (
        "test_two_slots_are_fifo_and_other_runs_are_isolated",
        "test_async_build_cannot_save_an_old_version_or_publish_before_save",
        "test_second_check_on_same_build_rejects_late_results_and_needs_valid_approval",
        "test_reference_adoption_does_not_replace_a_newer_version",
        "test_lock_order_allows_progress_but_rejects_a_reverse_acquire",
        "test_circular_wait_with_two_workers_is_detected",
    )),
}


REQUIRED_WINDOWS_RECOVERY = {
    "tests.quality.test_workflow_mutations.WorkflowMutationTests.test_stale_mapping_is_detected",
    "tests.quality.test_workflow_mutations.WorkflowMutationTests.test_only_the_expected_assertion_counts_as_detection",
    *("tests.runs.test_windows_recovery_faults.WindowsRecoveryFaultTests." + name for name in (
        "test_atomic_json_survives_termination_before_and_after_replace",
        "test_real_windows_sharing_violation_retries_or_leaves_old_record",
        "test_two_target_adoption_restarts_at_each_durable_cut",
        "test_queue_restart_only_launches_waiting_operations",
    )),
    "tests.runs.test_windows_recovery_faults.WindowsHookCrashTests.test_unknown_once_hook_survives_process_death_without_implicit_replay",
}


REQUIRED_SAVED_STATE = {
    "tests.runs.test_saved_run_schema.SavedRunSchemaTests.test_current_single_target_reopens_and_legacy_target_shapes_are_preserved_on_rejection",
    "tests.runs.test_saved_run_schema.SavedRunSchemaTests.test_malformed_records_fail_closed_before_resume_and_keep_original",
    "tests.runs.test_saved_run_schema.SavedEditorSchemaTests.test_broken_history_or_pending_journal_keeps_both_versions",
    "tests.runs.test_saved_run_schema.SavedRunSchemaTests.test_comparison_keeps_valid_v1_bytes_and_refuses_a_different_version_or_run",
    "tests.runs.test_saved_queue_capsule.SavedDashboardQueueValidationTests.test_corrupt_queue_is_rejected_before_restore_without_writing_or_retaining_lock",
    "tests.runs.test_saved_queue_capsule.CapsuleManifestValidationTests.test_current_capsule_reopens_and_798136e_is_rejected_without_rewriting",
    "tests.runs.test_target_snapshot_compatibility.TargetSnapshotCompatibilityTests.test_numbered_files_follow_writer_manifest_not_reserialized_run_order",
    "tests.verification.test_build_receipt.BuildReceiptCompatibilityTests.test_unusable_receipts_never_scan_the_build_project",
}


REQUIRED_ARCHITECTURE = {
    "tests.quality.test_architecture.ArchitectureTests.test_product_dependencies_match_contract",
    "tests.quality.test_architecture.ArchitectureTests.test_import_resolution_distinguishes_package_members_local_and_type_only",
    "tests.quality.test_architecture.ArchitectureTests.test_rebound_type_guard_does_not_hide_a_runtime_cycle",
    "tests.quality.test_architecture.ArchitectureTests.test_rejects_reversed_layers_test_imports_unresolved_imports_and_extra_distributions",
    "tests.quality.test_architecture.ArchitectureTests.test_reports_local_cycle_through_package_reexport_but_not_type_only_back_import",
    "tests.quality.test_architecture.ArchitectureTests.test_local_worker_exception_allows_only_reviewed_symbols_and_reciprocal_cycle",
}


class RegressionResult(unittest.TextTestResult):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.passed = set()
        self.timings = []

    def startTest(self, test):
        """unittestのセットアップ前にテストの計測を始める。"""
        self.started = perf_counter()
        super().startTest(test)

    def stopTest(self, test):
        self.timings.append((test.id(), perf_counter() - self.started))
        super().stopTest(test)

    def addSuccess(self, test):
        """必須テストの成功を、発見や起動と区別して記録する。"""
        super().addSuccess(test)
        self.passed.add(test.id())


def test_cases(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from test_cases(test)
        else:
            yield test


def shard_for(test_id):
    module = test_id.rsplit(".", 2)[0]
    if module == "tests.browser.test_settings_browser":
        return "chromium"
    return "conversation-editor" if module in CONVERSATION_EDITOR_MODULES else "remaining"


def required_ui_for(shard):
    return {
        test_id for test_id in REQUIRED_UI
        if shard == "full" or shard_for(test_id) == shard
    }


def windows_shards(tests):
    """全テストを発見順に分け、重複、欠落、空の分割を拒否する。"""
    groups = {name: [] for name in WINDOWS_SHARDS}
    for test in tests:
        groups[shard_for(test.id())].append(test)
    discovered = Counter(test.id() for test in tests)
    scheduled = Counter(test.id() for group in groups.values() for test in group)
    if scheduled != discovered or any(count != 1 for count in scheduled.values()) or not all(groups.values()):
        raise ValueError("Windows test shards must cover each discovered test exactly once and be nonempty")
    return groups


def main():
    """回帰テストを発見・配分して実行し、CIで必要な成功を確認する。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("shard", choices=("full", *WINDOWS_SHARDS))
    parser.add_argument("--require-ui", action="store_true")
    parser.add_argument("--timings", action="store_true", help="Print test durations and IDs")
    args = parser.parse_args()
    loader = unittest.TestLoader()
    tests_root = Path(__file__).resolve().parent
    tests = list(test_cases(loader.discover(str(tests_root), top_level_dir=str(tests_root.parent))))
    if loader.errors:
        parser.exit(1, "\n".join(loader.errors) + "\n")
    try:
        groups = windows_shards(tests)
    except ValueError as error:
        parser.error(str(error))
    selected = unittest.TestSuite(tests if args.shard == "full" else groups[args.shard])
    if args.require_ui:
        os.environ["HARNESS_REQUIRE_UI"] = "1"
    discovered = selected.countTestCases()
    result = unittest.TextTestRunner(verbosity=2, resultclass=RegressionResult).run(selected)
    if args.timings:
        for name, seconds in result.timings:
            print(f"TEST_TIME {seconds:.3f} {name}")
    print(f"Discovered: {discovered}; ran: {result.testsRun}; passed: {len(result.passed)}; "
          f"failed: {len(result.failures)}; errors: {len(result.errors)}; skipped: {len(result.skipped)}")
    missing_ui = required_ui_for(args.shard) - result.passed if args.require_ui else set()
    if missing_ui:
        print("Required UI tests did not pass: " + ", ".join(sorted(missing_ui)))
    missing_models = REQUIRED_RUN_MODELS - result.passed if args.shard in {"full", "remaining"} else set()
    if missing_models:
        print("Required Run state checks did not pass: " + ", ".join(sorted(missing_models)))
    missing_recovery = REQUIRED_WINDOWS_RECOVERY - result.passed if args.shard in {"full", "remaining"} else set()
    if missing_recovery:
        print("Required Windows recovery checks did not pass: " + ", ".join(sorted(missing_recovery)))
    missing_saved_state = REQUIRED_SAVED_STATE - result.passed if args.shard in {"full", "remaining"} else set()
    if missing_saved_state:
        print("Required saved state checks did not pass: " + ", ".join(sorted(missing_saved_state)))
    missing_architecture = REQUIRED_ARCHITECTURE - result.passed if args.shard in {"full", "remaining"} else set()
    if missing_architecture:
        print("Required architecture checks did not pass: " + ", ".join(sorted(missing_architecture)))
    missing_required = missing_ui or missing_models or missing_recovery or missing_saved_state or missing_architecture
    return 0 if result.wasSuccessful() and not missing_required else 1


if __name__ == "__main__":
    raise SystemExit(main())
