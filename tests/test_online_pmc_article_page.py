"""Open-access articles with a PMC ID are retrieved as readable PMC pages, not PDFs."""

from __future__ import annotations

import pytest

from knowledge_engine.federated_discovery import ProviderObservation
from knowledge_engine.online_retrieval import PMC_ARTICLE_URL, candidate_url

PDF = "https://pmc-oa-opendata.s3.amazonaws.com/PMC6585360.1/PMC6585360.1.pdf?md5=2e6f50d2"


def _observation(**fields: str | None) -> ProviderObservation:
    return ProviderObservation("pubmed", "p1", "A title", **fields)  # type: ignore[arg-type]


def test_a_pdf_full_text_link_is_replaced_by_the_pmc_article_page() -> None:
    url = candidate_url(_observation(pmcid="PMC6585360", full_text_url=PDF))
    assert url == "https://pmc.ncbi.nlm.nih.gov/articles/PMC6585360/"
    assert url == PMC_ARTICLE_URL.format(pmcid="PMC6585360")


def test_a_pmc_id_without_any_link_still_has_a_page_to_retrieve() -> None:
    assert candidate_url(_observation(pmcid=" pmc42 ")) == (
        "https://pmc.ncbi.nlm.nih.gov/articles/PMC42/"
    )


def test_a_readable_full_text_link_is_kept() -> None:
    html = "https://example.org/articles/12/full"
    assert candidate_url(_observation(pmcid="PMC1", full_text_url=html)) == html


def test_without_a_pmc_id_nothing_changes() -> None:
    assert candidate_url(_observation(full_text_url=PDF)) == PDF
    landing = "https://example.org/landing"
    assert candidate_url(_observation(landing_url=landing)) == landing
    assert candidate_url(_observation(full_text_url="  ", landing_url=landing)) == landing
    assert candidate_url(_observation()) is None


@pytest.mark.parametrize(
    "pmcid", ["", "6585360", "PMC", "PMC12x", "PMC1/../../x", "https://evil.example/PMC1", "PMC 1"]
)
def test_a_malformed_pmc_id_never_builds_a_url(pmcid: str) -> None:
    landing = "https://example.org/landing"
    assert candidate_url(_observation(pmcid=pmcid, landing_url=landing)) == landing


def test_the_retrieval_attempts_try_the_pmc_page_before_the_pdf_and_the_landing_page() -> None:
    from knowledge_engine.federated_discovery import FederatedCandidate
    from knowledge_engine.online_retrieval import _retrievable_attempts

    observation = _observation(
        pmcid="PMC6585360", full_text_url=PDF, landing_url="https://example.org/landing"
    )
    candidate = FederatedCandidate(
        canonical_id="c1", title="A title", observations=(observation,), doi=None
    )
    assert [url for _obs, url in _retrievable_attempts(candidate)] == [
        "https://pmc.ncbi.nlm.nih.gov/articles/PMC6585360/",
        PDF,
        "https://example.org/landing",
    ]
