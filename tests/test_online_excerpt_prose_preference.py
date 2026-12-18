"""Excerpt selection quotes running prose, not titles, bylines or page furniture."""

from __future__ import annotations

import pytest

from knowledge_engine import online_retrieval as retrieval
from knowledge_engine.online_retrieval import MIN_PROSE_WORDS, select_excerpts

TITLE = "Retrieval-Augmented Generation and Hallucination in Large Language Models"
ARXIV_PAGE = (
    "Skip to main content\n\n"
    f"Title:{TITLE}\n\n"
    "Authors:A. Writer, B. Author\n\n"
    f"View a PDF of the paper titled {TITLE}, by A. Writer\n\n"
    "Abstract:We test whether retrieval augmented generation reduces hallucination in large "
    "language models and find that grounding answers in retrieved passages lowers the "
    "rate of unsupported statements.\n\n"
    "Key Words : retrieval, generation, hallucination, language, models"
)
TERMS = retrieval.question_terms(
    "Does retrieval augmented generation reduce hallucination in large language models?"
)


def _texts(page: str, limit: int = 3) -> list[str]:
    return [e.text for e in select_excerpts("arxiv:1", page, TERMS, limit=limit, max_chars=600)]


def test_the_abstract_is_quoted_instead_of_the_title_and_page_furniture() -> None:
    texts = _texts(ARXIV_PAGE)
    assert len(texts) == 1 and texts[0].startswith("Abstract:We test whether retrieval")
    assert not any(t.startswith(("Title:", "View a PDF", "Key Words")) for t in texts)


def test_excerpts_stay_exact_offset_slices_of_the_page() -> None:
    for excerpt in select_excerpts("arxiv:1", ARXIV_PAGE, TERMS, limit=3, max_chars=600):
        assert excerpt.char_start is not None and excerpt.char_end is not None
        assert ARXIV_PAGE[excerpt.char_start : excerpt.char_end] == excerpt.text


def test_a_page_with_no_matching_prose_still_yields_its_best_lines() -> None:
    page = f"Title:{TITLE}\n\nKey Words : retrieval, generation, hallucination"
    texts = _texts(page)
    assert texts and texts[0].startswith("Title:")


def test_prose_that_merely_begins_with_a_furniture_word_is_kept() -> None:
    page = (
        "Authors of earlier retrieval augmented generation studies reported that hallucination "
        "in large language models fell sharply."
    )
    assert _texts(page) == [page]


@pytest.mark.parametrize(
    "line",
    [
        "Title:A short title",
        "Authors: A. Writer, B. Author, C. Person, D. Name, E. Other, F. Last, G. One, H. Two.",
        "View a PDF of the paper titled Something Long Enough To Pass The Word Count Test.",
        "Submitted on 27 Nov 2024 by someone to the repository of preprints for review now.",
        "Too short.",
        "A long list of words without any sentence ending punctuation at all here",
    ],
)
def test_furniture_and_non_sentences_are_not_prose(line: str) -> None:
    assert not retrieval._is_prose(line)


def test_a_real_sentence_is_prose() -> None:
    assert MIN_PROSE_WORDS == 8
    assert retrieval._is_prose("Retrieval reduced hallucination rates across all tested models.")
