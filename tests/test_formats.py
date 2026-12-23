from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

from lxml import etree

from pii_protector.formats import FormatError, process_bytes

TAG_PERSON = '<PII type="PERSON" gender="male" id="1" />'
TAG_INN = '<PII type="INN" id="1" />'


def _fake_mask(texts: list[str]) -> list[str]:
    out = []
    for t in texts:
        t = t.replace("Иван Петров", TAG_PERSON)
        t = t.replace("7707083893", TAG_INN)
        out.append(t)
    return out


def _fake_unmask(texts: list[str]) -> list[str]:
    out = []
    for t in texts:
        t = t.replace(TAG_PERSON, "Иван Петров")
        t = t.replace(TAG_INN, "7707083893")
        out.append(t)
    return out


def _make_minimal_docx(doc_xml: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
    return buf.getvalue()


def _make_minimal_xlsx(shared_xml: str, sheet_xml: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/sharedStrings.xml", shared_xml.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml.encode("utf-8"))
    return buf.getvalue()


def test_txt_and_md_roundtrip():
    src = "Договор с Иван Петров\n\nИНН: 7707083893\n".encode("cp1251")
    masked = process_bytes(Path("note.txt"), src, _fake_mask)
    assert TAG_PERSON in masked.decode("utf-8")
    assert TAG_INN in masked.decode("utf-8")

    restored = process_bytes(Path("note.txt"), masked, _fake_unmask)
    assert restored.decode("utf-8") == "Договор с Иван Петров\n\nИНН: 7707083893\n"

    md = "# Заголовок\n\nКлиент: Иван Петров\n".encode("utf-8")
    md_masked = process_bytes(Path("doc.md"), md, _fake_mask)
    assert md_masked.decode("utf-8") == f"# Заголовок\n\nКлиент: {TAG_PERSON}\n"


def test_csv_preserves_quotes_and_delimiter():
    raw = "ФИО;ИНН\nИван Петров;7707083893\n".encode("utf-8")
    masked = process_bytes(Path("table.csv"), raw, _fake_mask)
    masked_text = masked.decode("utf-8")
    # Кавычки в теге должны быть экранированы по правилам CSV
    assert '""PERSON""' in masked_text

    restored = process_bytes(Path("table.csv"), masked, _fake_unmask)
    assert restored.decode("utf-8") == "ФИО;ИНН\nИван Петров;7707083893\n"


def test_json_valid_after_pseudonymize_and_recover():
    raw = json.dumps(
        {"client": "Иван Петров", "inn": "7707083893", "nested": [{"name": "Иван Петров"}], "count": 5},
        ensure_ascii=False,
    ).encode("utf-8")
    masked = process_bytes(Path("data.json"), raw, _fake_mask)
    # Результат обязан быть валидным JSON несмотря на кавычки в XML-тегах
    parsed_masked = json.loads(masked.decode("utf-8"))
    assert parsed_masked["client"] == TAG_PERSON
    assert parsed_masked["inn"] == TAG_INN
    assert parsed_masked["nested"][0]["name"] == TAG_PERSON
    assert parsed_masked["count"] == 5

    restored = process_bytes(Path("data.json"), masked, _fake_unmask)
    parsed_restored = json.loads(restored.decode("utf-8"))
    assert parsed_restored["client"] == "Иван Петров"
    assert parsed_restored["inn"] == "7707083893"


def test_docx_split_runs_and_tabs_preserved():
    # Слово "Иван Петров" разорвано на два <w:r>, а после него <w:tab/> и ИНН
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p>"
        "<w:r><w:t>Иван </w:t></w:r>"
        "<w:r><w:t>Петров</w:t></w:r>"
        "<w:r><w:tab/></w:r>"
        "<w:r><w:t>7707083893</w:t></w:r>"
        "</w:p></w:body></w:document>"
    )
    data = _make_minimal_docx(xml)
    masked = process_bytes(Path("doc.docx"), data, _fake_mask)

    with zipfile.ZipFile(io.BytesIO(masked), "r") as zf:
        root = etree.fromstring(zf.read("word/document.xml"))
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    texts = [el.text or "" for el in root.xpath("//w:t", namespaces=ns)]
    tabs = root.xpath("//w:tab", namespaces=ns)
    assert len(tabs) == 1
    assert TAG_PERSON in "".join(texts)
    assert TAG_INN in "".join(texts)

    restored = process_bytes(Path("doc.docx"), masked, _fake_unmask)
    with zipfile.ZipFile(io.BytesIO(restored), "r") as zf:
        root2 = etree.fromstring(zf.read("word/document.xml"))
    texts2 = "".join(el.text or "" for el in root2.xpath("//w:t", namespaces=ns))
    assert "Иван Петров" in texts2
    assert "7707083893" in texts2


def test_xlsx_shared_strings_and_numeric_cell():
    shared = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<si><t>Иван Петров</t></si>"
        "</sst>"
    )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData><row r=\"1\">"
        '<c r="A1" t="s"><v>0</v></c>'
        '<c r="B1"><v>7707083893</v></c>'
        "</row></sheetData></worksheet>"
    )
    data = _make_minimal_xlsx(shared, sheet)
    masked = process_bytes(Path("book.xlsx"), data, _fake_mask)

    with zipfile.ZipFile(io.BytesIO(masked), "r") as zf:
        sst_root = etree.fromstring(zf.read("xl/sharedStrings.xml"))
        sh_root = etree.fromstring(zf.read("xl/worksheets/sheet1.xml"))
    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    assert sst_root.xpath("//s:t", namespaces=ns)[0].text == TAG_PERSON
    b1 = sh_root.xpath('//s:c[@r="B1"]', namespaces=ns)[0]
    assert b1.get("t") == "inlineStr"
    assert b1.xpath(".//s:t", namespaces=ns)[0].text == TAG_INN

    restored = process_bytes(Path("book.xlsx"), masked, _fake_unmask)
    with zipfile.ZipFile(io.BytesIO(restored), "r") as zf:
        sst_root2 = etree.fromstring(zf.read("xl/sharedStrings.xml"))
        sh_root2 = etree.fromstring(zf.read("xl/worksheets/sheet1.xml"))
    assert sst_root2.xpath("//s:t", namespaces=ns)[0].text == "Иван Петров"
    assert sh_root2.xpath('//s:c[@r="B1"]//s:t', namespaces=ns)[0].text == "7707083893"


def test_pdf_export_multipage_and_mixed_scan_warning(make_minimal_pdf):
    page1 = b"BT /F1 12 Tf 50 750 Td (Client INN: 7707083893) Tj ET"
    page2 = b""  # страница без текстового слоя (например, скан)
    pdf_bytes = make_minimal_pdf([page1, page2])

    warnings: list[str] = []
    out = process_bytes(Path("secret_ivanov.pdf"), pdf_bytes, _fake_mask, warnings=warnings)
    md = out.decode("utf-8")

    assert "исходный документ был в формате **PDF** (2 стр." in md
    assert "secret_ivanov" not in md  # имя файла не должно утекать в шапку
    assert "## Страница 1" in md
    assert f"Client INN: {TAG_INN}" in md
    assert "## Страница 2" in md
    assert "текстовый слой на странице отсутствует" in md
    assert len(warnings) == 1
    assert "2" in warnings[0]


def test_pdf_export_extracts_markdown_table_without_duplicating_boundary_text(make_minimal_pdf):
    # Сетка 2x2 с текстом в ячейках + текст на границе верхней линии таблицы
    stream = (
        b"BT /F1 12 Tf 50 704 Td (Header line) Tj ET "
        b"1 w "
        b"50 700 m 350 700 l S "
        b"50 670 m 350 670 l S "
        b"50 640 m 350 640 l S "
        b"50 700 m 50 640 l S "
        b"200 700 m 200 640 l S "
        b"350 700 m 350 640 l S "
        b"BT /F1 11 Tf "
        b"60 680 Td (Field) Tj "
        b"150 0 Td (Value) Tj "
        b"-150 -30 Td (INN) Tj "
        b"150 0 Td (7707083893) Tj "
        b"ET "
        b"BT /F1 12 Tf 370 698 Td (Side crossing top) Tj ET "
        b"BT /F1 12 Tf 50 625 Td (Footer line) Tj ET"
    )
    pdf_bytes = make_minimal_pdf([stream])
    out = process_bytes(Path("table.pdf"), pdf_bytes, _fake_mask)
    md = out.decode("utf-8")

    assert "| Field | Value |" in md
    assert "| --- | --- |" in md
    assert f"| INN | {TAG_INN} |" in md
    assert md.count("Side crossing top") == 1
    assert "Header line" in md
    assert "Footer line" in md


def test_pdf_scan_only_encrypted_and_corrupted_raise_format_error(make_minimal_pdf, monkeypatch):
    scan_pdf = make_minimal_pdf([b""])
    try:
        process_bytes(Path("scan.pdf"), scan_pdf, _fake_mask)
        assert False, "Expected FormatError for scan-only PDF"
    except FormatError as exc:
        assert "скан" in str(exc).lower()

    try:
        process_bytes(Path("broken.pdf"), b"not a valid pdf at all", _fake_mask)
        assert False, "Expected FormatError for corrupted PDF"
    except FormatError:
        pass

    import pdfplumber
    from pdfminer.pdfdocument import PDFPasswordIncorrect

    def _raise_pwd(*_args, **_kwargs):
        raise PDFPasswordIncorrect()

    monkeypatch.setattr(pdfplumber, "open", _raise_pwd)
    try:
        process_bytes(Path("locked.pdf"), scan_pdf, _fake_mask)
        assert False, "Expected FormatError for encrypted PDF"
    except FormatError as exc:
        assert "парол" in str(exc).lower() or "шифрован" in str(exc).lower()


def test_pdf_hyphen_and_wrapped_lines_normalization():
    from pii_protector.formats import _clean_pdf_table, _normalize_pdf_text

    raw = "Контактное лицо: Иван Пет-\nров, ИНН\n7707083893.\n\nВторой абзац."
    paragraphs = _normalize_pdf_text(raw)
    assert paragraphs == [
        "Контактное лицо: Иван Петров, ИНН 7707083893.",
        "Второй абзац.",
    ]

    cleaned_tbl = _clean_pdf_table([["ФИО", "Иван Пет-\nров"], ["ИНН", "7707083893"]])
    assert cleaned_tbl == [["ФИО", "Иван Петров"], ["ИНН", "7707083893"]]


class _FakeOcrEngine:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls = 0

    def recognize_image(self, _image) -> str:
        idx = self.calls
        self.calls += 1
        return self._responses[idx] if idx < len(self._responses) else ""


def test_pdf_pure_scan_uses_ocr(make_minimal_pdf):
    scan_pdf = make_minimal_pdf([b"", b""])
    ocr = _FakeOcrEngine(["Договор с Иван Петров", "ИНН 7707083893"])
    statuses: list[str] = []
    meta: dict = {}

    out = process_bytes(
        Path("scan_ivanov.pdf"),
        scan_pdf,
        _fake_mask,
        ocr_engine=ocr,
        status_cb=statuses.append,
        meta=meta,
    )
    md = out.decode("utf-8")

    assert ocr.calls == 2
    assert meta.get("ocr_used") is True
    assert "отсканированным PDF (2 стр.)" in md
    assert "scan_ivanov" not in md
    assert "## Страница 1" in md
    assert f"Договор с {TAG_PERSON}" in md
    assert "## Страница 2" in md
    assert f"ИНН {TAG_INN}" in md
    assert any("Распознавание страницы 1" in s for s in statuses)


def test_pdf_mixed_text_and_scan_page_uses_ocr(make_minimal_pdf):
    page1 = b"BT /F1 12 Tf 50 750 Td (Client INN: 7707083893) Tj ET"
    page2 = b""
    pdf_bytes = make_minimal_pdf([page1, page2])
    ocr = _FakeOcrEngine(["Подписант: Иван Петров"])
    meta: dict = {}
    warnings: list[str] = []

    out = process_bytes(
        Path("mixed.pdf"),
        pdf_bytes,
        _fake_mask,
        ocr_engine=ocr,
        warnings=warnings,
        meta=meta,
    )
    md = out.decode("utf-8")

    assert ocr.calls == 1
    assert meta.get("ocr_used") is True
    assert warnings == []
    assert "текстовый слой + распознавание OCR на 1 стр." in md
    assert "*(страница распознана через OCR)*" in md
    assert f"Client INN: {TAG_INN}" in md
    assert f"Подписант: {TAG_PERSON}" in md


def test_image_single_and_multipage_ocr_export():
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (40, 20), color="white").save(buf, format="PNG")
    ocr = _FakeOcrEngine(["Клиент: Иван Петров\n\nИНН: 7707083893"])
    meta: dict = {}

    out = process_bytes(Path("passport_ivanov.png"), buf.getvalue(), _fake_mask, ocr_engine=ocr, meta=meta)
    md = out.decode("utf-8")

    assert meta.get("ocr_used") is True
    assert "отсканированным изображением, текст получен" in md
    assert "passport_ivanov" not in md
    assert "## Страница 1" not in md
    assert f"Клиент: {TAG_PERSON}" in md
    assert f"ИНН: {TAG_INN}" in md

    # Многостраничный TIFF с одной пустой страницей
    tbuf = io.BytesIO()
    Image.new("RGB", (40, 20), color="white").save(
        tbuf, format="TIFF", save_all=True, append_images=[Image.new("RGB", (40, 20), color="white")]
    )
    ocr2 = _FakeOcrEngine(["Иван Петров", ""])
    warnings: list[str] = []
    out2 = process_bytes(
        Path("multi.tiff"), tbuf.getvalue(), _fake_mask, ocr_engine=ocr2, warnings=warnings
    )
    md2 = out2.decode("utf-8")
    assert "отсканированным изображением (2 стр.)" in md2
    assert "## Страница 1" in md2
    assert "## Страница 2" in md2
    assert "текст на странице не обнаружен" in md2
    assert len(warnings) == 1

    # Пустое изображение (OCR ничего не нашёл) -> FormatError
    try:
        process_bytes(Path("blank.png"), buf.getvalue(), _fake_mask, ocr_engine=_FakeOcrEngine([""]))
        assert False, "Expected FormatError for blank image"
    except FormatError as exc:
        assert "не удалось распознать текст" in str(exc).lower()


def test_unsupported_extension_raises():
    try:
        process_bytes(Path("file.doc"), b"binary", _fake_mask)
        assert False, "Expected FormatError"
    except FormatError:
        pass
