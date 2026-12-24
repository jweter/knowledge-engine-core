from __future__ import annotations

from knowledge_engine.federated_candidate_deduplication import (
    deduplicate_candidates_by_exact_doi,
)
from knowledge_engine.federated_discovery import FederatedCandidate, ProviderObservation


def _candidate(
    provider: str,
    provider_id: str,
    *,
    title: str,
    doi: str | None = None,
    observation_doi: str | None = None,
    publication_year: int | None = None,
) -> FederatedCandidate:
    return FederatedCandidate(
        canonical_id=f"{provider}:{provider_id}",
        title=title,
        doi=doi,
        publication_year=publication_year,
        observations=(
            ProviderObservation(
                provider=provider,
                provider_id=provider_id,
                title=title,
                doi=observation_doi,
                publication_year=publication_year,
            ),
        ),
    )


def test_exact_normalized_doi_collapses_candidates_and_preserves_observations() -> None:
    pubmed = _candidate(
        "pubmed",
        "123",
        title="First provider title",
        doi="10.1000/ABC",
        observation_doi="10.1000/ABC",
        publication_year=2024,
    )
    crossref = _candidate(
        "crossref",
        "10.1000/abc",
        title="Second provider title",
        doi="https://doi.org/10.1000/abc",
        observation_doi="10.1000/abc",
        publication_year=2025,
    )

    result = deduplicate_candidates_by_exact_doi((pubmed, crossref))

    assert len(result) == 1
    candidate = result[0]
    assert candidate.canonical_id == "doi:10.1000/abc"
    assert candidate.doi == "10.1000/abc"
    assert candidate.title == "First provider title"
    assert candidate.publication_year == 2024
    assert candidate.providers == ("pubmed", "crossref")
    assert tuple(observation.title for observation in candidate.observations) == (
        "First provider title",
        "Second provider title",
    )


def test_observation_only_doi_establishes_canonical_identity() -> None:
    candidate = _candidate(
        "openalex",
        "W1",
        title="Observation DOI",
        observation_doi="doi:10.2000/example",
    )

    result = deduplicate_candidates_by_exact_doi((candidate,))

    assert result[0].canonical_id == "doi:10.2000/example"
    assert result[0].doi == "10.2000/example"


def test_candidates_without_doi_are_not_weakly_merged() -> None:
    first = _candidate("pubmed", "1", title="Same title")
    second = _candidate("openalex", "W2", title="Same title")

    result = deduplicate_candidates_by_exact_doi((first, second))

    assert result == (first, second)


def test_distinct_dois_are_not_merged() -> None:
    first = _candidate("pubmed", "1", title="Paper", doi="10.1/one")
    second = _candidate("crossref", "2", title="Paper", doi="10.1/two")

    result = deduplicate_candidates_by_exact_doi((first, second))

    assert len(result) == 2
    assert result[0].canonical_id == "doi:10.1/one"
    assert result[1].canonical_id == "doi:10.1/two"


def test_internally_conflicting_doi_assertions_are_not_merged() -> None:
    conflicting = _candidate(
        "openalex",
        "W3",
        title="Conflict",
        doi="10.3/one",
        observation_doi="10.3/two",
    )
    matching_other = _candidate(
        "crossref",
        "10.3/one",
        title="Other",
        doi="10.3/one",
    )

    result = deduplicate_candidates_by_exact_doi((conflicting, matching_other))

    assert result[0] is conflicting
    assert result[1].canonical_id == "doi:10.3/one"
    assert len(result) == 2


def test_related_journal_doi_does_not_silently_merge_preprint_with_journal_article() -> None:
    preprint = FederatedCandidate(
        canonical_id="arxiv:2408.12345v2",
        title="Preprint version",
        observations=(
            ProviderObservation(
                provider="arxiv",
                provider_id="2408.12345v2",
                title="Preprint version",
                arxiv_id="2408.12345",
                preprint=True,
                preprint_version=2,
                related_journal_doi="10.4/journal",
            ),
        ),
    )
    journal = _candidate(
        "crossref",
        "10.4/journal",
        title="Journal version",
        doi="10.4/journal",
        observation_doi="10.4/journal",
    )

    result = deduplicate_candidates_by_exact_doi((preprint, journal))

    assert len(result) == 2
    assert result[0].canonical_id == "arxiv:2408.12345v2"
    assert result[0].doi is None
    assert result[1].canonical_id == "doi:10.4/journal"


def test_interleaved_duplicate_batches_preserve_every_provider_in_order() -> None:
    batch = tuple(
        _candidate("pubmed", str(i), title=str(i), doi=f"10.1000/{i % 2}") for i in range(1000)
    )
    result = deduplicate_candidates_by_exact_doi(batch)
    assert len(result) == 2
    for index, item in enumerate(result):
        assert item.title == str(index)
        assert item.observations == tuple(c.observations[0] for c in batch[index::2])


def test_conflicting_canonical_doi_cannot_reassign_provider_evidence() -> None:
    from dataclasses import replace

    first = _candidate("pubmed", "1", title="First", doi="10.1000/a")
    disputed = replace(
        _candidate("crossref", "2", title="Second", observation_doi="10.1000/a"),
        canonical_id="doi:10.1000/b",
    )
    assert deduplicate_candidates_by_exact_doi((first, disputed)) == (
        replace(first, canonical_id="doi:10.1000/a"),
        disputed,
    )


def test_canonical_key_alone_is_not_provider_evidence() -> None:
    from dataclasses import replace

    shell = replace(_candidate("pubmed", "1", title="First"), canonical_id="doi:10.1000/a")
    other = _candidate("crossref", "2", title="Second", doi="10.1000/a")
    for pair in ((shell, other), (other, shell)):
        result = deduplicate_candidates_by_exact_doi(pair)
        assert tuple(item.observations for item in result) == tuple(
            item.observations for item in pair
        )


def test_legacy_resolver_links_preserve_provider_evidence() -> None:
    first = _candidate("pubmed", "1", title="First", doi="10.1000/a")
    for prefix in ("http://doi.org/", "https://dx.doi.org/", "http://dx.doi.org/"):
        second = _candidate("crossref", "2", title="Second", doi=prefix + "10.1000/A")
        result = deduplicate_candidates_by_exact_doi((first, second))
        assert len(result) == 1
        assert result[0].observations == first.observations + second.observations


def test_shared_placeholders_do_not_merge_unrelated_evidence() -> None:
    for value in ("N/A", "unknown", "10.1234/", "10.1234/a b"):
        first = _candidate("pubmed", "1", title="First", doi=value)
        second = _candidate("crossref", "2", title="Second", doi=value)
        pair = (first, second)
        assert deduplicate_candidates_by_exact_doi(pair) == pair
