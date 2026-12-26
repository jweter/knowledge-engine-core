from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from knowledge_engine.federated_discovery import (
    DiscoveryQuery,
    FederatedCandidate,
    FederatedSearchResult,
    ProviderObservation,
    ProviderOutcome,
    ProviderStatus,
)
from knowledge_engine.federated_result_snapshot import build_public_federated_result_payload
from knowledge_engine.federated_search_ledger import (
    FederatedSearchLedger,
    SearchCoverageReport,
    build_search_coverage_report,
)


def _result() -> FederatedSearchResult:
    observation = ProviderObservation(
        provider="PubMed",
        provider_id="12345",
        title="A protein folding study",
        pmid="12345",
    )
    return FederatedSearchResult(
        query=DiscoveryQuery(
            text="  protein   folding  ",
            year_from=2020,
            year_to=2026,
            limit_per_provider=25,
        ),
        provider_statuses=(
            ProviderStatus(
                provider="PubMed",
                outcome=ProviderOutcome.SUCCESS,
                attempted=True,
                result_count=1,
            ),
        ),
        candidates=(
            FederatedCandidate(
                canonical_id="pubmed:12345",
                title=observation.title,
                observations=(observation,),
            ),
        ),
    )


def _result_with_title_disagreement() -> FederatedSearchResult:
    result = _result()
    candidate = result.candidates[0]
    second_observation = ProviderObservation(
        provider="OpenAlex",
        provider_id="W123",
        title="A different protein folding study",
    )
    return replace(
        result,
        candidates=(
            replace(
                candidate,
                observations=candidate.observations + (second_observation,),
            ),
        ),
    )


def _coverage() -> SearchCoverageReport:
    return SearchCoverageReport(
        search_run_id="11111111-2222-3333-4444-555555555555",
        created_at="2026-08-18T16:00:00+00:00",
        query_text="protein folding",
        year_from=2020,
        year_to=2026,
        limit_per_provider=25,
        completeness="complete",
        raw_observation_count=1,
        total_retry_attempts=0,
        candidate_count=1,
        providers_requested=("pubmed",),
        providers_attempted=("pubmed",),
        providers_completed=("pubmed",),
        providers_failed=(),
        providers_rate_limited=(),
    )


def _mismatched_coverage(field: str) -> SearchCoverageReport:
    coverage = _coverage()
    if field == "query_text":
        return replace(coverage, query_text="different query")
    if field == "year_from":
        return replace(coverage, year_from=2019)
    if field == "year_to":
        return replace(coverage, year_to=2025)
    if field == "limit_per_provider":
        return replace(coverage, limit_per_provider=10)
    if field == "completeness":
        return replace(coverage, completeness="partial")
    if field == "candidate_count":
        return replace(coverage, candidate_count=0)
    if field == "raw_observation_count":
        return replace(coverage, raw_observation_count=0)
    if field == "total_retry_attempts":
        return replace(coverage, total_retry_attempts=5)
    if field == "providers_requested":
        return replace(coverage, providers_requested=("openalex",))
    if field == "providers_attempted":
        return replace(coverage, providers_attempted=())
    if field == "providers_completed":
        return replace(coverage, providers_completed=("openalex",))
    if field == "providers_failed":
        return replace(coverage, providers_failed=("openalex",))
    if field == "providers_rate_limited":
        return replace(coverage, providers_rate_limited=("pubmed",))
    if field == "providers_cache_hit":
        return replace(coverage, providers_cache_hit=("pubmed",))
    if field == "providers_reuse_hit":
        return replace(coverage, providers_reuse_hit=("pubmed",))
    raise AssertionError(f"Unhandled mismatch field: {field}")


def test_public_snapshot_includes_safe_coverage_and_result_contract() -> None:
    payload = build_public_federated_result_payload(_result(), _coverage())

    assert payload["search_run_id"] == "11111111-2222-3333-4444-555555555555"
    assert payload["query"]["text"] == "protein folding"
    assert payload["completeness"] == "complete"
    assert payload["candidates"][0]["title"] == "A protein folding study"
    assert payload["coverage"] == {
        "search_run_id": "11111111-2222-3333-4444-555555555555",
        "created_at": "2026-08-18T16:00:00+00:00",
        "query_text": "protein folding",
        "year_from": 2020,
        "year_to": 2026,
        "limit_per_provider": 25,
        "completeness": "complete",
        "raw_observation_count": 1,
        "total_retry_attempts": 0,
        "candidate_count": 1,
        "providers_requested": ["pubmed"],
        "providers_attempted": ["pubmed"],
        "providers_completed": ["pubmed"],
        "providers_failed": [],
        "providers_rate_limited": [],
        "providers_cache_hit": [],
        "providers_reuse_hit": [],
    }
    assert payload["provider_disagreements"] == {
        "candidates": (),
        "disagreement_count": 0,
    }
    assert "initiated_by" not in payload["coverage"]
    assert "project_id" not in payload["coverage"]
    assert "research_question_id" not in payload["coverage"]


def test_public_snapshot_exposes_provider_disagreement_without_picking_a_winner() -> None:
    payload = build_public_federated_result_payload(_result_with_title_disagreement(), _coverage())

    assert payload["provider_disagreements"] == {
        "candidates": (
            {
                "canonical_id": "pubmed:12345",
                "disagreements": (
                    {
                        "field": "title",
                        "assertions": (
                            {
                                "provider": "pubmed",
                                "provider_id": "12345",
                                "value": "A protein folding study",
                            },
                            {
                                "provider": "openalex",
                                "provider_id": "W123",
                                "value": "A different protein folding study",
                            },
                        ),
                    },
                ),
            },
        ),
        "disagreement_count": 1,
    }


@pytest.mark.parametrize(
    "field",
    [
        "query_text",
        "year_from",
        "year_to",
        "limit_per_provider",
        "completeness",
        "raw_observation_count",
        "total_retry_attempts",
        "candidate_count",
        "providers_requested",
        "providers_attempted",
        "providers_completed",
        "providers_failed",
        "providers_rate_limited",
        "providers_cache_hit",
        "providers_reuse_hit",
    ],
)
def test_public_snapshot_rejects_mismatched_provenance(field: str) -> None:
    coverage = _mismatched_coverage(field)

    with pytest.raises(ValueError, match=field):
        build_public_federated_result_payload(_result(), coverage)


def test_public_snapshot_binds_coverage_to_the_correct_provider_run(tmp_path: Path) -> None:
    result = replace(
        _result(),
        provider_statuses=(
            ProviderStatus(
                provider=" PubMed ",
                outcome=ProviderOutcome.SUCCESS,
                attempted=True,
                result_count=1,
                cache_hit=True,
                reuse_hit=True,
            ),
            ProviderStatus(
                provider="Open Alex",
                outcome=ProviderOutcome.RATE_LIMITED,
                attempted=True,
                retry_attempt_count=1,
            ),
            ProviderStatus(provider="Crossref", outcome=ProviderOutcome.SKIPPED, attempted=False),
        ),
    )
    ledger = FederatedSearchLedger(tmp_path)
    coverage = build_search_coverage_report(ledger.record(result))
    assert build_public_federated_result_payload(result, coverage)["coverage"] == coverage.to_dict()

    # The other run has exactly the same query, completeness, counts and
    # total retries, but a different provider made the successful attempt.
    other = replace(
        result,
        provider_statuses=(
            replace(result.provider_statuses[1], provider=" PubMed "),
            replace(result.provider_statuses[0], provider="Open Alex"),
            result.provider_statuses[2],
        ),
    )
    other_coverage = build_search_coverage_report(ledger.record(other))
    with pytest.raises(ValueError, match="providers_completed"):
        build_public_federated_result_payload(result, other_coverage)
