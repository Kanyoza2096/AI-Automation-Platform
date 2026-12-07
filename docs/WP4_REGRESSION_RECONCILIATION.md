# WP4 — Regression Testing and Reconciliation

Status: local WP4 test/fixture/documentation work only. No push, PR, merge,
deploy, migration, secret/config/feature-flag change, or worker activation was
performed.

## Branch and base

- Branch: `feat/wp4-regression-reconciliation`
- Base: `c565db8bd3d869af7b815dc53cdeff7f7f7b3de2` (WP3 HEAD)
- WP1/WP2/WP3 branches were not amended.

## Scope

WP4 adds a repeatable certification layer for the WP1-WP3 governance stack:

- WP1: Director orchestration authority and inline DecisionGate binding.
- WP2: durable Action Outbox ownership, claim/lease/finalize fencing, bounded
  concurrency, graceful shutdown, and retry resilience.
- WP3: canonical mission execution authority and execution-time DecisionGate
  revalidation for durable governed actions.

WP4 does not attempt broad hardening. The following remain in the defect
register for a later coordinated hardening phase:

- DecisionGate cache-first revocation/consumption freshness.
- Post-side-effect receipt replay trade-off.
- Gmail raw provider HTTP boundary-audit failure.
- Approval-metadata documentation mismatch.

## Repeatable command

```bash
scripts/run_wp4_regression.sh
```

Equivalent explicit command:

```bash
python -m pytest -q \
  tests/reliability/test_wp1_wp3_cross_phase_certification.py \
  tests/reliability/test_wp3_durable_outbox_decision_authorization.py \
  tests/reliability/test_wp2_action_outbox_drainer.py \
  tests/reliability/test_wp2_outbox_correctness.py \
  tests/test_action_kernel_inline_decision_gate.py \
  tests/test_action_execution_kernel.py \
  tests/test_ipc05_governance_approval_convergence.py \
  tests/test_wp3_mission_execution_authority.py \
  tests/test_director_execution_governance.py \
  tests/architecture/test_brand_schedule_action_kernel.py \
  tests/engineering_vertical/test_governed_actions.py \
  tests/test_governed_contract_decision_metadata.py
```

## New cross-phase certification suite

`tests/reliability/test_wp1_wp3_cross_phase_certification.py` adds local-fake
coverage for:

- forged, blank, expired, revoked, wrong-action, and wrong-workspace decisions
  never reaching an inline handler;
- the same decision-denial matrix never reaching a durable handler;
- valid inline execution with terminal replay and no second handler call;
- valid durable worker execution with terminal replay and no second handler
  call;
- forged durable decisions producing a lease-fenced approval hold;
- stale-lease decision denial returning `uncertain` without handler execution;
- mission admission and Action Kernel decision authorization both being
  required before execution.

The suite uses a deterministic fake outbox/lease/DecisionGate persistence layer.
It does not use a production database or real provider.

## Phase failure attribution

Broad-suite failure sets were compared at each phase boundary. The comparison
uses the same two intentionally excluded collection-broken files:

- `tests/test_legacy_devotional_source.py` (`SyntaxError`)
- `tests/test_trend_smart_sensor.py` (`ImportError`)

| Phase | Commit | Failed | Passed | Skipped | Change vs previous phase |
|---|---:|---:|---:|---:|---|
| Pre-WP1 | `a96b639` | 106 | 4890 | 40 | baseline |
| WP1 | `bb3b80d` | 104 | 4917 | 40 | fixed 2, introduced 0 |
| WP2 | `56451b5` | 104 | 4933 | 40 | fixed 0, introduced 0 |
| WP3 | `c565db8` | 103 | 4982 | 40 | fixed 1, introduced 0 |
| WP4 | branch HEAD on `c565db8` | 103 | 5000 | 40 | fixed 0, introduced 0; +18 tests |

Fixed by WP1:

```text
tests/architecture/test_brand_schedule_action_kernel.py::test_brand_schedule_action_rejects_cross_workspace_brand
tests/architecture/test_brand_schedule_action_kernel.py::test_brand_schedule_change_executes_through_kernel_with_domain_receipt
```

Fixed by WP3:

```text
tests/test_ipc05_governance_approval_convergence.py::test_authoritative_approval_releases_worker
```

No failure was introduced by WP1, WP2, or WP3. The remaining 103 failures are
pre-WP1 inherited baseline failures. They are not caused by the governance or
execution-authority changes in this stack.

Inherited-failure categories:

| Category | Count |
|---|---:|
| Architecture / vertical execution | 26 |
| Publishing / content | 22 |
| Other inherited contracts | 19 |
| Certification / readiness / route contracts | 12 |
| AI / metrics / readiness | 9 |
| Worker selection | 7 |
| Engineering vertical | 4 |
| Publish pipeline | 4 |
| **Total** | **103** |

## WP3 baseline failure list (103)

```text
tests/architecture/test_commerce_order_notification_execution.py::test_order_notification_execution_is_uncertain_until_delivery_reconciliation
tests/architecture/test_commerce_order_notification_execution.py::test_order_notification_missing_customer_phone_fails_closed
tests/architecture/test_crm_message_execution.py::test_crm_message_execution_is_uncertain_until_twilio_delivery_reconciliation
tests/architecture/test_education_parent_message_execution.py::test_education_parent_message_execution_is_uncertain_until_delivery_reconciliation
tests/architecture/test_education_parent_message_execution.py::test_education_parent_message_missing_guardian_phone_fails_closed
tests/architecture/test_energy_crew_dispatch_canonical_gate.py::test_energy_crew_dispatch_is_uncertain_until_reconciled
tests/architecture/test_energy_crew_dispatch_canonical_gate.py::test_energy_crew_reconciliation_never_dispatches_again
tests/architecture/test_energy_crew_dispatch_canonical_gate.py::test_missing_energy_crew_binding_fails_closed_before_provider_mutation
tests/architecture/test_finance_payment_execution.py::test_finance_payment_execution_is_uncertain_until_reconciled
tests/architecture/test_finance_statement_canonical_gate.py::test_statement_execution_is_uncertain_until_authoritative_delivery
tests/architecture/test_government_applicant_notification.py::test_government_notification_execution_is_uncertain_until_delivery_verification
tests/architecture/test_government_field_service_canonical_gate.py::test_field_service_reconciliation_never_dispatches_again
tests/architecture/test_government_field_service_canonical_gate.py::test_government_field_service_execution_is_uncertain_until_reconciled
tests/architecture/test_government_field_service_canonical_gate.py::test_missing_field_service_binding_fails_closed_before_provider_mutation
tests/architecture/test_healthcare_patient_message_execution.py::test_patient_message_execution_is_uncertain_until_provider_delivery_reconciliation
tests/architecture/test_it_deployment_execution_bridge.py::test_it_request_deployment_is_dependency_injected_and_uncertain_until_reconciled
tests/architecture/test_it_deployment_execution_bridge.py::test_it_request_deployment_requires_explicit_provider_identity_and_version_reference
tests/architecture/test_it_service_remediation.py::test_reconciliation_preserves_ambiguity_when_multiple_runs_match
tests/architecture/test_it_service_remediation.py::test_reconciliation_requires_unique_authoritative_run_and_never_dispatches_again
tests/architecture/test_it_service_remediation.py::test_remediation_dispatch_is_uncertain_until_workflow_reconciles
tests/architecture/test_manufacturing_maintenance_canonical_gate.py::test_action_kernel_maintenance_request_is_uncertain_until_jira_verification
tests/architecture/test_marketing_schedule_canonical_gate.py::test_marketing_schedule_content_executes_as_durable_domain_write
tests/architecture/test_phase5_business_onboarding_boundary.py::test_route_is_transport_adapter_not_onboarding_kernel_owner
tests/architecture/test_sector_action_contract_registry.py::test_registry_preserves_explicit_governed_action_mapping_and_code_backed_execution_evidence
tests/architecture/test_vnext_connector_fabric_read_model.py::test_ai_providers_are_tracked_separately_from_external_execution_connectors
tests/architecture/test_vnext_connector_fabric_read_model.py::test_route_is_read_only_and_workspace_scoped_from_backend_context
tests/engineering_vertical/test_agent_team.py::test_planned_assignments_fail_closed_when_specialist_missing_or_dependency_fails
tests/engineering_vertical/test_daytona_provider_host.py::test_remote_worker_mode_fails_composition_when_sdk_distribution_is_missing
tests/engineering_vertical/test_daytona_provider_host.py::test_remote_worker_mode_rejects_non_digest_pinned_runtime_image
tests/engineering_vertical/test_trusted_worker_host.py::test_trusted_host_injects_provider_only_for_explicit_remote_mode
tests/pipeline/test_publish_end_to_end_contract.py::test_connector_receives_brand_for_tenant_specific_facebook_credentials
tests/pipeline/test_publish_end_to_end_contract.py::test_director_automated_content_crosses_action_kernel_before_publish
tests/pipeline/test_publish_end_to_end_contract.py::test_director_automated_content_fails_closed_without_workspace
tests/pipeline/test_publish_end_to_end_contract.py::test_publish_step_creates_bounded_decision_for_scheduled_trigger
tests/test_action_boundary_audit.py::test_provider_transports_are_explicit_execution_boundary_adapters
tests/test_ai_business_understanding.py::test_ai_result_is_bounded_and_evidence_checked
tests/test_ai_chat_engine_context.py::test_guardian_adapter_labels_aggregate_coverage_not_raw_findings
tests/test_architecture_contracts.py::test_docker_ci_builds_canonical_root_dockerfile
tests/test_autonomous_knowledge_evidence_reviewer.py::test_knowledge_ingestion_uses_lightweight_checks_not_case_management
tests/test_brand_scheduler_event_bus_dispatch.py::test_emit_schedules_without_blocking_when_called_on_owner_loop
tests/test_brand_scheduler_queued_jobs.py::test_global_publish_lock_released_before_optional_notifications
tests/test_brand_scheduler_queued_jobs.py::test_workflow_is_not_executed_when_job_transition_to_running_fails
tests/test_business_automation_catalog.py::test_website_lead_provider_is_fixed_to_lead_created
tests/test_c10_2_sales_vertical_certification.py::test_sales_vertical_certification_has_no_blockers
tests/test_c10_business_vertical_certification.py::test_c10_repository_vertical_convergence
tests/test_c9_production_readiness_gate.py::test_c95_accepts_only_machine_readable_external_evidence_manifest
tests/test_c9_production_readiness_gate.py::test_c95_blocks_when_external_evidence_is_missing
tests/test_c9_production_readiness_gate.py::test_c95_does_not_treat_boolean_environment_flags_as_certification
tests/test_council_runtime_convergence.py::test_condition_engine_uses_canonical_council_integration
tests/test_council_runtime_convergence.py::test_director_uses_canonical_council_integration
tests/test_council_runtime_convergence.py::test_legacy_plugin_is_not_runtime_imported_by_production_services
tests/test_cross_platform_publishing_contract.py::test_canonical_path_prefers_brand_bound_social_account_when_available
tests/test_distributed_lock.py::test_distributed_lock_reports_contention_separately_from_unavailable
tests/test_engine_fitness_contracts.py::test_content_engine_uses_single_ai_gateway_boundary
tests/test_engine_fitness_contracts.py::test_director_is_fenced_and_publish_binding_uses_canonical_path
tests/test_engine_fitness_contracts.py::test_meta_engine_recovery_verifies_health_after_recovery
tests/test_event_recorder_lifecycle.py::test_partial_subscription_failure_rolls_back_prior_subscriptions
tests/test_ipc17_sql_recovery_lineage.py::test_ipc17_migration_has_durable_objective_lineage
tests/test_ipc17_sql_recovery_lineage.py::test_ipc17_release_function_fails_closed_on_lineage_mismatch
tests/test_ipc17_sql_recovery_lineage.py::test_ipc17_release_remains_service_role_only
tests/test_llm_gateway_truncation_fallback.py::StructuredOutputFallbackTests::test_all_truncated_routes_fail_closed
tests/test_llm_gateway_truncation_fallback.py::StructuredOutputFallbackTests::test_non_structured_truncation_is_not_reclassified_here
tests/test_llm_gateway_truncation_fallback.py::StructuredOutputFallbackTests::test_truncated_primary_falls_through_to_next_provider
tests/test_meta_engine_readiness_visibility.py::test_lifecycle_records_governed_executor_binding_outcome
tests/test_metrics_truth_contract.py::test_metrics_query_rejects_general_promql
tests/test_metrics_truth_contract.py::test_supported_counter_returns_observed_numeric_value
tests/test_metrics_truth_contract.py::test_supported_counter_without_backend_value_is_unavailable
tests/test_phase47_publish_path.py::test_content_publish_surface_has_no_direct_provider_publish_bypass
tests/test_phase47_publish_path.py::test_empty_generation_fails_without_content_review_checkers
tests/test_phase47_publish_path.py::test_media_generation_failure_remains_a_technical_block
tests/test_phase47_publish_path.py::test_public_post_and_workflow_enter_governed_publish_boundary
tests/test_phase47_publish_path.py::test_trend_publish_bridge_admits_publish_only_through_governed_kernel
tests/test_phase47_publish_path.py::test_trend_publish_bridge_uses_action_kernel_instead_of_direct_publish_outbox
tests/test_phase59_single_execution_plane.py::test_canonical_pipeline_has_a_kernel_managed_provider_path
tests/test_phase7_18_reputation_aware_worker_selection.py::test_phase718_reputation_cannot_create_eligibility
tests/test_phase7_18_reputation_aware_worker_selection.py::test_phase718_reputation_is_advisory_and_bounded
tests/test_phase7_19_worker_selection_explainability.py::test_phase719_binding_constraints_are_visible
tests/test_phase7_19_worker_selection_explainability.py::test_phase719_duplicate_selection_evidence_rejected
tests/test_phase7_19_worker_selection_explainability.py::test_phase719_explainability_is_durable_and_authority_free
tests/test_phase7_19_worker_selection_explainability.py::test_phase719_tamper_and_workspace_fence
tests/test_phase7_20_worker_selection_policy.py::test_phase720_policy_is_consumed_by_reputation_selection
tests/test_phase94_command_center_truth.py::test_command_center_critical_source_uses_canonical_system_health_key
tests/test_phase94_command_center_truth.py::test_event_api_wrapper_source_contains_summary_field
tests/test_post_workflow_compliance_repair.py::test_caller_supplied_scheduled_caption_is_never_rewritten
tests/test_post_workflow_compliance_repair.py::test_caption_quality_gate_rejects_first_person_contractions_and_generic_openers[As a developer, this pattern deserves attention in every review.]
tests/test_post_workflow_compliance_repair.py::test_caption_quality_gate_rejects_first_person_contractions_and_generic_openers[I've tested this approach and the results are clear.]
tests/test_post_workflow_compliance_repair.py::test_caption_quality_gate_rejects_first_person_contractions_and_generic_openers[We're building a system that solves this problem for every team.]
tests/test_post_workflow_compliance_repair.py::test_caption_quality_gate_rejects_first_person_contractions_and_generic_openers[We've seen this pattern in production and it changes the outcome.]
tests/test_post_workflow_compliance_repair.py::test_second_semantic_rejection_still_blocks_after_one_repair
tests/test_post_workflow_compliance_repair.py::test_semantic_rejection_triggers_exactly_one_repair_and_rechecks
tests/test_post_workflow_compliance_repair.py::test_semantic_repair_cannot_reintroduce_prohibited_first_person_caption
tests/test_post_workflow_review_disabled.py::test_validate_content_step_fails_closed_when_reviewer_is_missing
tests/test_production_certification_gate.py::test_production_requirements_cover_preflight_dependencies
tests/test_professional_post_closure.py::test_validate_content_blocks_question_ending_before_other_review
tests/test_route_contract_audit.py::test_mutation_auth_exceptions_are_explicitly_bounded
tests/test_route_contract_audit.py::test_route_contract_inventory_is_structurally_clean
tests/test_species_auth_workspace_owner_precedence.py::test_non_owner_keeps_authoritative_membership_role
tests/test_species_auth_workspace_owner_precedence.py::test_workspace_owner_is_not_downgraded_by_viewer_membership
tests/test_staging_e2e_publish.py::test_trend_bridge_fails_closed_without_workspace
tests/test_v68_12_event_delivery_fencing.py::test_durable_delivery_completion_requires_claim_fence
tests/test_v71_50_workforce_integrity_certification.py::test_end_to_end_integrity_certification_is_architecture_certified
tests/test_v71_50_workforce_integrity_certification.py::test_required_chain_has_no_direct_provider_authority
tests/test_v72_4_business_truth_adapters.py::test_builds_durable_business_truth_without_authority
```

## Residual defect register disposition

These items remain open and are not closed by WP4:

1. DecisionGate cache-first revocation/consumption freshness.
2. Post-side-effect receipt replay trade-off.
3. Gmail raw provider HTTP boundary-audit failure.
4. Approval metadata is not cleared on decision-denial holds, contrary to the
   current authority/defect-register documentation.
5. Decision consumption/single-use semantics are not enforced by the Action
   Kernel.
6. Staging/production deployment, migration, two-worker, and receipt
   reconciliation evidence remains unavailable in this workspace.

## WP4 acceptance verdict

**PASS for the WP4 regression/reconciliation scope.**

Evidence:

- New cross-phase certification suite passes.
- Existing WP1/WP2/WP3 focused suites remain green.
- Broad-suite failure set remains exactly the 103 inherited baseline failures;
  WP4 introduces zero new failures.
- No production code, API, or schema change was required.
- No security assertion was removed or weakened.

This is not a CI-green claim and not a production acceptance. No push or CI run
was authorized.
