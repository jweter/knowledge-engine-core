"""Deterministic high-confidence deduplication for federated discovery candidates."""

from __future__ import annotations

import re
from dataclasses import replace

from knowledge_engine.federated_discovery import FederatedCandidate, ProviderObservation
from knowledge_engine.utils import normalize_doi


def deduplicate_candidates_by_exact_doi(
    candidates: tuple[FederatedCandidate, ...],
) -> tuple[FederatedCandidate, ...]:
    """Collapse candidates only when they share one unambiguous normalized DOI.

    Candidate order is stable. The first candidate carrying a DOI becomes the
    canonical shell, while all provider observations are retained in encounter
    order. Candidates with no DOI or internally conflicting DOI assertions are
    never merged by this rule.
    """

    merged: list[FederatedCandidate] = []
    grouped: dict[int, list[ProviderObservation]] = {}
    doi_indexes: dict[str, int] = {}

    for candidate in candidates:
        doi = _unambiguous_candidate_doi(candidate)
        if doi is None:
            merged.append(candidate)
            continue

        existing_index = doi_indexes.get(doi)
        if existing_index is None:
            doi_indexes[doi] = len(merged)
            merged.append(_with_normalized_doi_identity(candidate, doi))
            continue

        if existing_index not in grouped:
            grouped[existing_index] = list(merged[existing_index].observations)
        grouped[existing_index].extend(candidate.observations)

    for index, observations in grouped.items():
        merged[index] = replace(merged[index], observations=tuple(observations))

    return tuple(merged)


def _unambiguous_candidate_doi(candidate: FederatedCandidate) -> str | None:
    # Normalization strips vertical whitespace, record separators and NEL before validation.
    values = (candidate.doi, *(item.doi for item in candidate.observations))
    if any(re.search(r"[\x0b\x0c\x1c-\x1f\x85]", value) for value in values if value):
        return None
    asserted = {
        normalized for value in values if value is not None and (normalized := normalize_doi(value))
    }
    if len(asserted) != 1:
        return None
    doi = next(iter(asserted))
    # Shared placeholders are not evidence of a common publication.
    if not re.fullmatch(r"10\.[0-9]+(?:\.[0-9]+)*/[^\s\x00-\x1f\x7f-\x9f]+", doi):
        return None
    # A prior DOI identity can veto reassignment, never establish a match.
    namespace, _, key = candidate.canonical_id.strip().partition(":")
    if namespace.casefold() == "doi" and (
        re.search(r"[\x0b\x0c\x1c-\x1f\x85]", candidate.canonical_id) or normalize_doi(key) != doi
    ):
        return None
    return doi


def _with_normalized_doi_identity(candidate: FederatedCandidate, doi: str) -> FederatedCandidate:
    canonical_id = f"doi:{doi}"
    if candidate.canonical_id == canonical_id and candidate.doi == doi:
        return candidate
    return replace(candidate, canonical_id=canonical_id, doi=doi)
