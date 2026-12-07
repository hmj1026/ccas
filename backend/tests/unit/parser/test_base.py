"""Base parser input tests."""

from ccas.parser.base import InMemoryPdf


def test_in_memory_pdf_string_representation_is_its_filename() -> None:
    pdf = InMemoryPdf(b"%PDF-1.7\n", "statement.pdf")

    assert repr(pdf) == "statement.pdf"
    assert str(pdf) == "statement.pdf"
