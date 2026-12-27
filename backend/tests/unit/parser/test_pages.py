"""Tests for the statement page boundary and its source constraints."""

import ast
import zlib
from dataclasses import FrozenInstanceError
from pathlib import Path

import pikepdf
import pytest
from PIL import Image

from ccas.parser.pages import StatementPages, image_mask_bitmap, open_statement_pages

from .conftest import make_mock_page

BACKEND_ROOT = Path(__file__).resolve().parents[3]

# 6x3 pattern, "#" = ink. Row width is not a multiple of 8 so the decoder must
# honour the per-row byte padding of packed 1-bit samples.
_MASK_PATTERN = ("##..#.", ".#..##", "#....#")


def _packed_rows(ink_bit: int) -> bytes:
    data = bytearray()
    for row in _MASK_PATTERN:
        bits = [ink_bit if cell == "#" else 1 - ink_bit for cell in row]
        bits += [0] * (-len(bits) % 8)
        data.extend(
            int("".join(str(bit) for bit in bits[i : i + 8]), 2)
            for i in range(0, len(bits), 8)
        )
    return bytes(data)


def _pdf_with_image(
    tmp_path: Path,
    image_dict: dict[str, object],
    data: bytes,
    *,
    filename: str = "mask.pdf",
    stream_filter: pikepdf.Name = pikepdf.Name.FlateDecode,
) -> Path:
    pdf = pikepdf.new()
    stream = pikepdf.Stream(pdf, zlib.compress(data))
    for key, value in {"/Type": pikepdf.Name.XObject, **image_dict}.items():
        stream[key] = value
    stream["/Subtype"] = pikepdf.Name.Image
    stream["/Filter"] = stream_filter
    content = pikepdf.Stream(pdf, b"q 60 0 0 30 100 700 cm /Im0 Do Q")
    page = pikepdf.Dictionary(
        Type=pikepdf.Name.Page,
        MediaBox=[0, 0, 595, 842],
        Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=stream)),
        Contents=content,
    )
    pdf.pages.append(pikepdf.Page(page))
    path = tmp_path / filename
    pdf.save(path)
    return path


def _ink_pattern(bitmap: Image.Image) -> tuple[str, ...]:
    assert bitmap.mode == "L"
    width, height = bitmap.size
    pixels = bitmap.tobytes()
    return tuple(
        "".join("#" if pixels[y * width + x] < 128 else "." for x in range(width))
        for y in range(height)
    )


def test_image_mask_bitmap_returns_ink_dark_on_white(tmp_path: Path) -> None:
    cases: list[tuple[str, list[int] | None, int]] = [
        ("default-decode", None, 0),
        ("zero-paints", [0, 1], 0),
        ("one-paints", [1, 0], 1),
    ]
    for label, decode, ink_bit in cases:
        image_dict: dict[str, object] = {
            "/Width": 6,
            "/Height": 3,
            "/ImageMask": True,
            "/BitsPerComponent": 1,
        }
        if decode is not None:
            image_dict["/Decode"] = pikepdf.Array(decode)
        path = _pdf_with_image(
            tmp_path,
            image_dict,
            _packed_rows(ink_bit),
            filename=f"{label}.pdf",
        )

        with open_statement_pages(path) as pages:
            (image,) = pages[0].images
            bitmap = image_mask_bitmap(image)

        assert bitmap is not None, f"case {label!r}: expected decoded bitmap"
        assert _ink_pattern(bitmap) == _MASK_PATTERN, (
            f"case {label!r}: pattern mismatch"
        )
        assert set(bitmap.tobytes()) == {0, 255}, (
            f"case {label!r}: expected 0/255 pixels"
        )


def test_image_mask_bitmap_returns_none_for_invalid_or_unsupported_images(
    tmp_path: Path,
) -> None:
    assert image_mask_bitmap({"x0": 125.0, "width": 40.0, "top": 1.0}) is None

    invalid_cases: list[tuple[str, dict[str, object], bytes, pikepdf.Name]] = [
        (
            "non-mask-grayscale",
            {
                "/Width": 6,
                "/Height": 3,
                "/ColorSpace": pikepdf.Name.DeviceGray,
                "/BitsPerComponent": 8,
            },
            bytes([0, 128, 255] * 6),
            pikepdf.Name.FlateDecode,
        ),
        (
            "jbig2",
            {"/Width": 6, "/Height": 3, "/ImageMask": True, "/BitsPerComponent": 1},
            _packed_rows(0),
            pikepdf.Name.JBIG2Decode,
        ),
        (
            "jpx",
            {"/Width": 6, "/Height": 3, "/ImageMask": True, "/BitsPerComponent": 1},
            _packed_rows(0),
            pikepdf.Name.JPXDecode,
        ),
        (
            "ccitt",
            {"/Width": 6, "/Height": 3, "/ImageMask": True, "/BitsPerComponent": 1},
            _packed_rows(0),
            pikepdf.Name.CCITTFaxDecode,
        ),
        (
            "truncated-data",
            {"/Width": 6, "/Height": 3, "/ImageMask": True, "/BitsPerComponent": 1},
            b"\x00",
            pikepdf.Name.FlateDecode,
        ),
    ]
    for label, image_dict, data, stream_filter in invalid_cases:
        path = _pdf_with_image(
            tmp_path,
            image_dict,
            data,
            filename=f"{label}.pdf",
            stream_filter=stream_filter,
        )
        with open_statement_pages(path) as pages:
            (image,) = pages[0].images
            assert image_mask_bitmap(image) is None, f"case {label!r}: expected None"


def test_pdfplumber_import_is_confined_to_page_adapter() -> None:
    production_root = BACKEND_ROOT / "src" / "ccas"
    allowed_module = production_root / "parser" / "pages.py"
    violations: list[str] = []

    for source_path in production_root.rglob("*.py"):
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            imported_modules: list[str] = []
            if isinstance(node, ast.Import):
                imported_modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                imported_modules.append(node.module)
            imports_pdfplumber = any(
                module == "pdfplumber" or module.startswith("pdfplumber.")
                for module in imported_modules
            )
            if imports_pdfplumber and source_path != allowed_module:
                violations.append(str(source_path.relative_to(production_root)))

    assert violations == []


def test_v1_unit_tests_do_not_patch_pdfplumber_open() -> None:
    parser_tests = BACKEND_ROOT / "tests" / "unit" / "parser"
    violations: list[str] = []

    for source_path in parser_tests.glob("test_*_v1.py"):
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            function_name = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else node.func.attr
                if isinstance(node.func, ast.Attribute)
                else ""
            )
            if (
                function_name == "patch"
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "pdfplumber.open"
            ):
                violations.append(f"{source_path.name}:{node.lineno}")

    assert violations == []


def test_statement_pages_and_mock_page_protocol() -> None:
    pages = StatementPages((), "statement.pdf")

    assert len(pages) == 0
    assert pages.source_name == "statement.pdf"
    with pytest.raises(FrozenInstanceError):
        pages.source_name = "changed.pdf"  # type: ignore[misc]

    page = make_mock_page("fixture text")
    assert page.text() == "fixture text"
    assert not hasattr(page, "extract_text")
    assert not hasattr(page, "extract_tables")
    assert not hasattr(page, "extract_words")
