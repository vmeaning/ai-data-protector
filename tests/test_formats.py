from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

from lxml import etree

from pii_protector.formats import FormatError, process_bytes

TAG_PERSON = '<PII type="PERSON" gender="male" id="1" />'
TAG_INN = '<PII type="INN" id="1" />'
TAG_PHONE = '<PII type="PHONE_NUMBER" id="1" />'
TAG_EMAIL = '<PII type="EMAIL_ADDRESS" id="1" />'


def _fake_mask(texts: list[str]) -> list[str]:
    out = []
    for t in texts:
        t = t.replace("Иван Петров", TAG_PERSON)
        t = t.replace("7707083893", TAG_INN)
        t = t.replace("+7 (495) 123-45-67", TAG_PHONE)
        t = t.replace("ivan@company.ru", TAG_EMAIL)
        out.append(t)
    return out


def _fake_unmask(texts: list[str]) -> list[str]:
    out = []
    for t in texts:
        t = t.replace(TAG_PERSON, "Иван Петров")
        t = t.replace(TAG_INN, "7707083893")
        t = t.replace(TAG_PHONE, "+7 (495) 123-45-67")
        t = t.replace(TAG_EMAIL, "ivan@company.ru")
        out.append(t)
    return out


def _make_docx_parts(parts: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in parts.items():
            zf.writestr(name, content.encode("utf-8") if isinstance(content, str) else content)
    return buf.getvalue()


def _make_minimal_docx(doc_xml: str) -> bytes:
    return _make_docx_parts(
        {
            "[Content_Types].xml": '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
            "word/document.xml": doc_xml,
        }
    )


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


def test_docx_headers_footers_watermarks_fields_and_nobrk_hyphen():
    # Колонтитул с нестандартным именем (через .rels), таблицей, надписью, водяным знаком VML
    # и телефоном с неразрывными дефисами; нижний колонтитул с полем PAGE рядом с телефоном.
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>Основной текст: Иван Петров</w:t></w:r></w:p></w:body></w:document>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="headers/company_hdr.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" Target="footer_first.xml"/>'
        "</Relationships>"
    )
    header_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        ' xmlns:v="urn:schemas-microsoft-com:vml"'
        ' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        "<w:tbl><w:tr><w:tc><w:p>"
        "<w:r><w:t>Тел.: +7 (495) 123</w:t></w:r>"
        "<w:r><w:noBreakHyphen/></w:r>"
        "<w:r><w:t>45</w:t></w:r>"
        "<w:r><w:noBreakHyphen/></w:r>"
        "<w:r><w:t>67</w:t></w:r>"
        "</w:p></w:tc></w:tr></w:tbl>"
        "<w:p><w:r><w:pict><v:shape id=\"wm\">"
        '<v:textpath string="Конфиденциально — Иван Петров"/>'
        "</v:shape></w:pict></w:r></w:p>"
        "<a:p><a:r><a:t>ИНН 7707083893</a:t></a:r></a:p>"
        "</w:hdr>"
    )
    footer_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:p>"
        "<w:r><w:t>+7 (495) 123-45-67</w:t></w:r>"
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:instrText xml:space="preserve"> PAGE </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        "<w:r><w:t>1</w:t></w:r>"
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        "</w:p>"
        "</w:ftr>"
    )
    data = _make_docx_parts(
        {
            "[Content_Types].xml": '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
            "word/document.xml": doc_xml,
            "word/_rels/document.xml.rels": rels_xml,
            "word/headers/company_hdr.xml": header_xml,
            "word/footer_first.xml": footer_xml,
        }
    )

    masked = process_bytes(Path("letterhead.docx"), data, _fake_mask)
    ns = {
        "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
        "v": "urn:schemas-microsoft-com:vml",
        "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    }
    with zipfile.ZipFile(io.BytesIO(masked), "r") as zf:
        hdr_root = etree.fromstring(zf.read("word/headers/company_hdr.xml"))
        ftr_root = etree.fromstring(zf.read("word/footer_first.xml"))

    hdr_text = "".join(el.text or "" for el in hdr_root.xpath("//w:t", namespaces=ns))
    assert f"Тел.: {TAG_PHONE}" in hdr_text
    assert "+7 (495) 123" not in hdr_text
    # Поглощённые неразрывные дефисы удалены, чтобы не оставалось лишних "--" после тега
    assert hdr_root.xpath("//w:noBreakHyphen", namespaces=ns) == []
    assert hdr_root.xpath("//v:textpath/@string", namespaces=ns) == [f"Конфиденциально — {TAG_PERSON}"]
    assert "".join(el.text or "" for el in hdr_root.xpath("//a:t", namespaces=ns)) == f"ИНН {TAG_INN}"

    # В нижнем колонтитуле номер страницы не склеился с телефоном и остался на месте
    ftr_texts = [el.text or "" for el in ftr_root.xpath("//w:t", namespaces=ns)]
    assert TAG_PHONE in ftr_texts
    assert "1" in ftr_texts

    # Обратное восстановление
    restored = process_bytes(Path("letterhead.docx"), masked, _fake_unmask)
    with zipfile.ZipFile(io.BytesIO(restored), "r") as zf:
        hdr_root2 = etree.fromstring(zf.read("word/headers/company_hdr.xml"))
        ftr_root2 = etree.fromstring(zf.read("word/footer_first.xml"))

    assert "+7 (495) 123-45-67" in "".join(el.text or "" for el in hdr_root2.xpath("//w:t", namespaces=ns))
    assert hdr_root2.xpath("//v:textpath/@string", namespaces=ns) == ["Конфиденциально — Иван Петров"]
    assert "".join(el.text or "" for el in hdr_root2.xpath("//a:t", namespaces=ns)) == "ИНН 7707083893"
    assert "+7 (495) 123-45-67" in [el.text or "" for el in ftr_root2.xpath("//w:t", namespaces=ns)]
    assert "1" in [el.text or "" for el in ftr_root2.xpath("//w:t", namespaces=ns)]


def test_docx_bound_content_controls_docprops_and_custom_xml():
    # Колонтитул с <w:sdt><w:dataBinding>, привязанным к customXml/item1.xml и item2.xml,
    # а также метаданные docProps/core.xml, app.xml, custom.xml.
    store_id = "{11111111-2222-3333-4444-555555555555}"
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>Договор</w:t></w:r></w:p></w:body></w:document>"
    )
    header_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:sdt>"
        f'<w:sdtPr><w:dataBinding w:xpath="/root/phone" w:storeItemID="{store_id}"/></w:sdtPr>'
        "<w:sdtContent><w:p><w:r><w:t>+7 (495) 123-45-67</w:t></w:r></w:p></w:sdtContent>"
        "</w:sdt>"
        "</w:hdr>"
    )
    core_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"'
        ' xmlns:dc="http://purl.org/dc/elements/1.1/"'
        ' xmlns:dcterms="http://purl.org/dc/terms/">'
        "<dc:creator>Иван Петров</dc:creator>"
        "<dcterms:created>2026-01-01T10:00:00Z</dcterms:created>"
        "</cp:coreProperties>"
    )
    app_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        "<Company>ИНН 7707083893</Company>"
        "<Manager>Иван Петров</Manager>"
        "</Properties>"
    )
    custom_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties"'
        ' xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
        '<property fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="2" name="Phone">'
        "<vt:lpwstr>+7 (495) 123-45-67</vt:lpwstr>"
        "</property>"
        "</Properties>"
    )
    bound_item = '<?xml version="1.0" encoding="UTF-8"?><root><phone>+7 (495) 123-45-67</phone></root>'
    bound_item_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/customXmlProps" Target="itemProps1.xml"/>'
        "</Relationships>"
    )
    bound_item_props = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<ds:datastoreItem ds:itemID="{store_id}" xmlns:ds="http://schemas.openxmlformats.org/officeDocument/2006/customXml"/>'
    )
    cover_props = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<CoverPageProperties xmlns="http://schemas.microsoft.com/office/2006/coverPageProps">'
        "<CompanyPhone>+7 (495) 123-45-67</CompanyPhone>"
        "</CoverPageProperties>"
    )

    data = _make_docx_parts(
        {
            "[Content_Types].xml": '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
            "word/document.xml": doc_xml,
            "word/header.xml": header_xml,
            "docProps/core.xml": core_xml,
            "docProps/app.xml": app_xml,
            "docProps/custom.xml": custom_xml,
            "customXml/item1.xml": bound_item,
            "customXml/_rels/item1.xml.rels": bound_item_rels,
            "customXml/itemProps1.xml": bound_item_props,
            "customXml/item2.xml": cover_props,
        }
    )

    masked = process_bytes(Path("template.docx"), data, _fake_mask)
    with zipfile.ZipFile(io.BytesIO(masked), "r") as zf:
        hdr_text = zf.read("word/header.xml").decode("utf-8")
        core_text = zf.read("docProps/core.xml").decode("utf-8")
        app_text = zf.read("docProps/app.xml").decode("utf-8")
        custom_text = zf.read("docProps/custom.xml").decode("utf-8")
        item1_text = zf.read("customXml/item1.xml").decode("utf-8")
        item2_text = zf.read("customXml/item2.xml").decode("utf-8")
        props1_text = zf.read("customXml/itemProps1.xml").decode("utf-8")

    assert "+7 (495) 123-45-67" not in hdr_text
    assert "Иван Петров" not in core_text
    assert "2026-01-01T10:00:00Z" in core_text
    assert "7707083893" not in app_text
    assert "Иван Петров" not in app_text
    assert "+7 (495) 123-45-67" not in custom_text
    assert "+7 (495) 123-45-67" not in item1_text
    assert "+7 (495) 123-45-67" not in item2_text
    assert store_id in props1_text

    # Обратное восстановление
    restored = process_bytes(Path("template.docx"), masked, _fake_unmask)
    with zipfile.ZipFile(io.BytesIO(restored), "r") as zf:
        assert "+7 (495) 123-45-67" in zf.read("word/header.xml").decode("utf-8")
        assert "Иван Петров" in zf.read("docProps/core.xml").decode("utf-8")
        assert "7707083893" in zf.read("docProps/app.xml").decode("utf-8")
        assert "+7 (495) 123-45-67" in zf.read("docProps/custom.xml").decode("utf-8")
        assert "+7 (495) 123-45-67" in zf.read("customXml/item1.xml").decode("utf-8")
        assert "+7 (495) 123-45-67" in zf.read("customXml/item2.xml").decode("utf-8")


def test_docx_inline_containers_hyperlinks_track_changes_and_url_encoded_parts():
    # Проверяем:
    # 1) URL-кодированный путь колонтитула в .rels (headers/company%20hdr.xml) и [Content_Types].xml
    # 2) Внешние гиперссылки mailto: в word/headers/_rels/company hdr.xml.rels + w:tooltip + HYPERLINK instrText
    # 3) Границы inline-контейнеров: inline <w:sdt>, <w:fldSimple>, <mc:AlternateContent>, <w:hyperlink>
    # 4) Track Changes: <w:del><w:r><w:delText> и w:author
    # 5) Типизированные значения (ISO-дата, GUID) в customXml не портятся
    store_id = "{AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE}"
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>Текст</w:t></w:r></w:p></w:body></w:document>"
    )
    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="headers/company%20hdr.xml"/>'
        "</Relationships>"
    )
    hdr_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
        ' xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
        # Inline SDT внутри абзаца — не должен склеиваться с текстом до него
        "<w:p>"
        "<w:r><w:t>Тел.: </w:t></w:r>"
        "<w:sdt>"
        f'<w:sdtPr><w:dataBinding w:xpath="/r/phone" w:storeItemID="{store_id}"/></w:sdtPr>'
        "<w:sdtContent><w:r><w:t>+7 (495) 123-45-67</w:t></w:r></w:sdtContent>"
        "</w:sdt>"
        '<w:fldSimple w:instr=" PAGE "><w:r><w:t>1</w:t></w:r></w:fldSimple>'
        "</w:p>"
        # Гиперссылка с tooltip + HYPERLINK instrText
        "<w:p>"
        '<w:hyperlink r:id="rId9" w:tooltip="Почта ivan@company.ru">'
        "<w:r><w:t>ivan@company.ru</w:t></w:r>"
        "</w:hyperlink>"
        '<w:r><w:instrText xml:space="preserve"> HYPERLINK "mailto:ivan@company.ru" </w:instrText></w:r>'
        "</w:p>"
        # Inline mc:AlternateContent на уровне w:r
        "<w:p>"
        "<mc:AlternateContent>"
        '<mc:Choice Requires="wps"><w:r><w:t>Иван Петров</w:t></w:r></mc:Choice>'
        "<mc:Fallback><w:r><w:t>Иван Петров</w:t></w:r></mc:Fallback>"
        "</mc:AlternateContent>"
        "</w:p>"
        # Track Changes: удалённый текст и автор
        "<w:p>"
        '<w:del w:id="1" w:author="Иван Петров"><w:r><w:delText>ИНН 7707083893</w:delText></w:r></w:del>'
        "</w:p>"
        "</w:hdr>"
    )
    hdr_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId9" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="mailto:ivan@company.ru" TargetMode="External"/>'
        "</Relationships>"
    )
    custom_item = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<r>"
        "<phone>+7 (495) 123-45-67</phone>"
        "<modified>2026-01-01T10:00:00Z</modified>"
        f"<guid>{store_id}</guid>"
        "<flag>true</flag>"
        "</r>"
    )
    custom_item_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/customXmlProps" Target="itemProps1.xml"/>'
        "</Relationships>"
    )
    custom_item_props = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<ds:datastoreItem ds:itemID="{store_id}" xmlns:ds="http://schemas.openxmlformats.org/officeDocument/2006/customXml"/>'
    )

    # Маскируем также дату, чтобы убедиться, что типизированная ISO-дата в customXml пропущена
    def _mask_with_date(texts: list[str]) -> list[str]:
        return [t.replace("2026-01-01T10:00:00Z", '<PII type="DATE_TIME" id="1" />') for t in _fake_mask(texts)]

    data = _make_docx_parts(
        {
            "[Content_Types].xml": '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
            "word/document.xml": doc_xml,
            "word/_rels/document.xml.rels": doc_rels,
            "word/headers/company hdr.xml": hdr_xml,
            "word/headers/_rels/company hdr.xml.rels": hdr_rels,
            "customXml/item1.xml": custom_item,
            "customXml/_rels/item1.xml.rels": custom_item_rels,
            "customXml/itemProps1.xml": custom_item_props,
        }
    )

    masked = process_bytes(Path("complex.docx"), data, _mask_with_date)
    ns = {
        "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
        "mc": "http://schemas.openxmlformats.org/markup-compatibility/2006",
    }
    with zipfile.ZipFile(io.BytesIO(masked), "r") as zf:
        hdr_root = etree.fromstring(zf.read("word/headers/company hdr.xml"))
        hdr_rels_raw = zf.read("word/headers/_rels/company hdr.xml.rels").decode("utf-8")
        item1_raw = zf.read("customXml/item1.xml").decode("utf-8")

    # Inline SDT: текст внутри sdtContent заменён, а внешний "Тел.: " остался на месте
    assert hdr_root.xpath("//w:sdtContent//w:t/text()", namespaces=ns) == [TAG_PHONE]
    assert hdr_root.xpath("//w:fldSimple//w:t/text()", namespaces=ns) == ["1"]
    # Гиперссылка: текст, tooltip, instrText и внешний Target в .rels обезличены
    assert hdr_root.xpath("//w:hyperlink//w:t/text()", namespaces=ns) == [TAG_EMAIL]
    assert hdr_root.xpath("//w:hyperlink/@w:tooltip", namespaces=ns) == [f"Почта {TAG_EMAIL}"]
    assert TAG_EMAIL in "".join(hdr_root.xpath("//w:instrText/text()", namespaces=ns))
    assert "ivan@company.ru" not in hdr_rels_raw
    # mc:Choice и mc:Fallback обработаны независимо (без дублирования текста)
    assert hdr_root.xpath("//mc:Choice//w:t/text()", namespaces=ns) == [TAG_PERSON]
    assert hdr_root.xpath("//mc:Fallback//w:t/text()", namespaces=ns) == [TAG_PERSON]
    # Track Changes: delText и author обезличены
    assert hdr_root.xpath("//w:delText/text()", namespaces=ns) == [f"ИНН {TAG_INN}"]
    assert hdr_root.xpath("//w:del/@w:author", namespaces=ns) == [TAG_PERSON]
    # В customXml телефон обезличен, а ISO-дата / GUID / boolean не тронуты
    assert "+7 (495) 123-45-67" not in item1_raw
    assert "2026-01-01T10:00:00Z" in item1_raw
    assert store_id in item1_raw
    assert "<flag>true</flag>" in item1_raw

    # Обратное восстановление
    restored = process_bytes(Path("complex.docx"), masked, _fake_unmask)
    with zipfile.ZipFile(io.BytesIO(restored), "r") as zf:
        hdr_root2 = etree.fromstring(zf.read("word/headers/company hdr.xml"))
        hdr_rels_raw2 = zf.read("word/headers/_rels/company hdr.xml.rels").decode("utf-8")
        item1_raw2 = zf.read("customXml/item1.xml").decode("utf-8")

    assert hdr_root2.xpath("//w:sdtContent//w:t/text()", namespaces=ns) == ["+7 (495) 123-45-67"]
    assert hdr_root2.xpath("//w:hyperlink//w:t/text()", namespaces=ns) == ["ivan@company.ru"]
    assert hdr_root2.xpath("//w:hyperlink/@w:tooltip", namespaces=ns) == ["Почта ivan@company.ru"]
    assert "mailto:ivan@company.ru" in hdr_rels_raw2
    assert hdr_root2.xpath("//mc:Choice//w:t/text()", namespaces=ns) == ["Иван Петров"]
    assert hdr_root2.xpath("//mc:Fallback//w:t/text()", namespaces=ns) == ["Иван Петров"]
    assert hdr_root2.xpath("//w:delText/text()", namespaces=ns) == ["ИНН 7707083893"]
    assert hdr_root2.xpath("//w:del/@w:author", namespaces=ns) == ["Иван Петров"]
    assert "+7 (495) 123-45-67" in item1_raw2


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
