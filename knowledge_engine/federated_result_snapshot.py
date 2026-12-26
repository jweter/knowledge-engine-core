"""Public, JSON-ready snapshot contract for one federated discovery run.

This module joins a live ``FederatedSearchResult`` to the deterministic public
``SearchCoverageReport`` persisted for the same run.  It deliberately does not
serialize internal ledger context, credentials, transport state, or
provider-native raw responses.
"""

from __future__ import annotations

import json
from typing import Any, cast

from knowledge_engine.federated_discovery import FederatedSearchResult, ProviderOutcome
from knowledge_engine.federated_search_ledger import SearchCoverageReport
from knowledge_engine.provider_disagreement import build_provider_disagreement_report


def build_public_federated_result_payload(
    result: FederatedSearchResult,
    coverage: SearchCoverageReport,
) -> dict[str, Any]:
    """Return the programmatic discovery snapshot consumed across repo boundaries.

    The coverage record must describe the supplied result.  Rejecting mismatched
    provenance is safer than attaching a valid search-run ID to the wrong query,
    filters, limit, completeness state, provider summary, or candidate count.
    """

    mismatches: list[str] = []
    if coverage.query_text != result.query.normalized_text:
        mismatches.append("query_text")
    if coverage.year_from != result.query.year_from:
        mismatches.append("year_from")
    if coverage.year_to != result.query.year_to:
        mismatches.append("year_to")
    if coverage.limit_per_provider != result.query.limit_per_provider:
        mismatches.append("limit_per_provider")
    if coverage.completeness != result.completeness.value:
        mismatches.append("completeness")
    expected_raw_observation_count = sum(
        status.result_count for status in result.provider_statuses if status.attempted
    )
    if coverage.raw_observation_count != expected_raw_observation_count:
        mismatches.append("raw_observation_count")
    expected_total_retry_attempts = sum(
        status.retry_attempt_count for status in result.provider_statuses if status.attempted
    )
    if coverage.total_retry_attempts != expected_total_retry_attempts:
        mismatches.append("total_retry_attempts")
    if coverage.candidate_count != len(result.candidates):
        mismatches.append("candidate_count")

    # Match the ledger's canonical provider names and preserve its ordering.
    # Aggregate counts alone cannot distinguish a successful provider from
    # another run's degraded, skipped, or cached provider.
    named_statuses = tuple(
        (status.provider.strip().lower().replace(" ", "_"), status)
        for status in result.provider_statuses
    )
    attempted = tuple((name, status) for name, status in named_statuses if status.attempted)
    successful = {ProviderOutcome.SUCCESS, ProviderOutcome.EMPTY}
    provider_fields = (
        (
            "providers_requested",
            coverage.providers_requested,
            tuple(name for name, _ in named_statuses),
        ),
        ("providers_attempted", coverage.providers_attempted, tuple(name for name, _ in attempted)),
        (
            "providers_completed",
            coverage.providers_completed,
            tuple(name for name, status in attempted if status.outcome in successful),
        ),
        (
            "providers_failed",
            coverage.providers_failed,
            tuple(name for name, status in attempted if status.outcome not in successful),
        ),
        (
            "providers_rate_limited",
            coverage.providers_rate_limited,
            tuple(name for name, status in attempted if status.rate_limited_observed),
        ),
        (
            "providers_cache_hit",
            coverage.providers_cache_hit,
            tuple(name for name, status in attempted if status.cache_hit),
        ),
        (
            "providers_reuse_hit",
            coverage.providers_reuse_hit,
            tuple(name for name, status in attempted if status.reuse_hit),
        ),
    )
    mismatches.extend(
        field for field, observed, expected in provider_fields if observed != expected
    )

    if mismatches:
        joined = ", ".join(mismatches)
        raise ValueError(f"Federated result does not match its coverage record: {joined}.")

    payload = cast(dict[str, Any], json.loads(result.to_json()))
    payload["search_run_id"] = coverage.search_run_id
    payload["coverage"] = coverage.to_dict()
    payload["provider_disagreements"] = build_provider_disagreement_report(result).to_dict()
    return payload
