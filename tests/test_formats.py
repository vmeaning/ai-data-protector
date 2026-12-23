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


def test_unsupported_extension_raises():
    try:
        process_bytes(Path("file.pdf"), b"%PDF-1.4", _fake_mask)
        assert False, "Expected FormatError"
    except FormatError:
        pass
