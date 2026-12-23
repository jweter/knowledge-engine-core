from knowledge_engine.utils import normalize_doi


def test_doi_label_spacing_preserves_evidence_key() -> None:
    key = "10.1234/a(b)"
    for label in ("DOI: ", "doi:\t", "doi:", "https://doi.org/", ""):
        assert normalize_doi(label + "10.1234/A(B)") == key
