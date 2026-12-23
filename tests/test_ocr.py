from __future__ import annotations

import io

import pytest
from PIL import Image

from pii_protector.ocr import _assemble_ocr_lines, iter_image_pages, render_pdf_pages


def _box(x0: float, y0: float, x1: float, y1: float) -> list[list[float]]:
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]


def test_assemble_ocr_lines_groups_lines_and_paragraphs():
    boxes = [
        _box(120, 10, 200, 24),
        _box(10, 11, 100, 25),
        _box(10, 30, 150, 44),
        _box(10, 80, 160, 94),
    ]
    txts = ["Петров", "Иван", "ИНН 7707083893", "Второй абзац"]

    result = _assemble_ocr_lines(boxes, txts)
    assert result == "Иван Петров\nИНН 7707083893\n\nВторой абзац"


def test_assemble_ocr_lines_without_boxes():
    assert _assemble_ocr_lines(None, ["  Строка 1  ", "", "Строка 2"]) == "Строка 1\nСтрока 2"
    assert _assemble_ocr_lines([], []) == ""


def test_iter_image_pages_single_and_multipage_tiff():
    buf_png = io.BytesIO()
    Image.new("RGBA", (20, 10), color=(255, 255, 255, 255)).save(buf_png, format="PNG")
    pages = iter_image_pages(buf_png.getvalue())
    assert len(pages) == 1
    assert pages[0].mode == "RGB"
    assert pages[0].size == (20, 10)
    pages[0].close()

    # Многостраничный TIFF
    img1 = Image.new("RGB", (30, 20), color="white")
    img2 = Image.new("L", (40, 25), color=200)
    buf_tiff = io.BytesIO()
    img1.save(buf_tiff, format="TIFF", save_all=True, append_images=[img2])

    tiff_pages = iter_image_pages(buf_tiff.getvalue())
    assert len(tiff_pages) == 2
    assert [p.size for p in tiff_pages] == [(30, 20), (40, 25)]
    assert all(p.mode == "RGB" for p in tiff_pages)
    for p in tiff_pages:
        p.close()


def test_iter_image_pages_corrupted_raises():
    with pytest.raises(ValueError, match="повреждён"):
        iter_image_pages(b"not an image")


def test_render_pdf_pages_with_pypdfium2(make_minimal_pdf):
    pdf_bytes = make_minimal_pdf([b"BT /F1 12 Tf 50 750 Td (Hello) Tj ET", b""])
    rendered = render_pdf_pages(pdf_bytes, [2], dpi=72)
    assert list(rendered.keys()) == [2]
    img = rendered[2]
    assert img.mode == "RGB"
    assert img.size[0] > 0 and img.size[1] > 0
    img.close()


def test_rapid_ocr_engine_converts_rgb_to_bgr():
    from pii_protector.ocr import RapidOcrEngine

    captured = {}

    class _DummyResult:
        boxes = [_box(0, 0, 10, 10)]
        txts = ["OK"]

    def _dummy_ocr(arr):
        captured["pixel"] = tuple(int(v) for v in arr[0, 0])
        return _DummyResult()

    engine = RapidOcrEngine()
    engine._ocr = _dummy_ocr
    img = Image.new("RGB", (4, 4), color=(10, 20, 30))
    assert engine.recognize_image(img) == "OK"
    # RGB (10, 20, 30) -> BGR (30, 20, 10)
    assert captured["pixel"] == (30, 20, 10)
