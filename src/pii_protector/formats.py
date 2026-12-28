"""Обработка поддерживаемых форматов документов: txt, md, csv, json, docx, xlsx, pdf, изображения (OCR).

Каждый обработчик извлекает текстовые сегменты документа, передаёт их одним батчем
в функцию преобразования `transform(list[str]) -> list[str]` (чтобы все ID псевдонимов
были согласованы по всему документу) и аккуратно собирает документ обратно.
"""
from __future__ import annotations

import codecs
import csv
import io
import json
import posixpath
import re
from urllib.parse import unquote
import zipfile
from pathlib import Path
from typing import Any, Callable

from lxml import etree

from .mapping import IMAGE_EXTENSIONS
from .ocr import OcrEngine, OcrUnavailableError, RapidOcrEngine, iter_image_pages, iter_rendered_pdf_pages

BatchTransform = Callable[[list[str]], list[str]]

W_NS = {
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://purl.oclc.org/ooxml/wordprocessingml/main",
}
A_NS = {
    "http://schemas.openxmlformats.org/drawingml/2006/main",
    "http://purl.oclc.org/ooxml/drawingml/main",
}
S_NS = {
    "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "http://purl.oclc.org/ooxml/spreadsheetml/main",
}
V_NS = {
    "urn:schemas-microsoft-com:vml",
}
MC_NS = {
    "http://schemas.openxmlformats.org/markup-compatibility/2006",
}
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

_PARAGRAPH_SPLIT_RE = re.compile(r"(\r?\n\r?\n+)")


class FormatError(ValueError):
    """Неподдерживаемый или повреждённый формат файла."""


# ------------------------------------------------------------------ text / md
def _decode_text(data: bytes) -> tuple[str, str]:
    if data.startswith(codecs.BOM_UTF8):
        return data[3:].decode("utf-8"), "utf-8-sig"
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16"), "utf-16"
    if b"\x00" in data[:4096]:
        raise FormatError("Файл похож на двоичный, а не на текстовый.")
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        try:
            return data.decode("cp1251"), "cp1251"
        except UnicodeDecodeError as exc:
            raise FormatError("Не удалось определить кодировку текстового файла (поддерживаются UTF-8, UTF-16, CP1251).") from exc


def _encode_text(text: str, encoding: str, *, prefer_bom_for_cp1251: bool = False) -> bytes:
    if encoding == "utf-16":
        return text.encode("utf-16")
    if encoding == "utf-8-sig" or (prefer_bom_for_cp1251 and encoding == "cp1251"):
        return codecs.BOM_UTF8 + text.encode("utf-8")
    return text.encode("utf-8")


def process_plain_text(data: bytes, transform: BatchTransform) -> bytes:
    """Обработка .txt и .md с сохранением структуры абзацев."""
    text, enc = _decode_text(data)
    parts = _PARAGRAPH_SPLIT_RE.split(text)
    # Чётные элементы — абзацы, нечётные — разделители (\n\n)
    paragraphs = parts[0::2]
    transformed = transform(paragraphs)
    if len(transformed) != len(paragraphs):
        raise FormatError("Внутренняя ошибка: число абзацев после обработки не совпало.")
    out_parts = list(parts)
    out_parts[0::2] = transformed
    return _encode_text("".join(out_parts), enc)


# ------------------------------------------------------------------ csv
def _detect_csv_delimiter(sample: str) -> str:
    try:
        dialect = csv.Sniffer().sniff(sample[:8192], delimiters=",;\t|")
        return dialect.delimiter
    except csv.Error:
        # Простая эвристика для русских выгрузок Excel с точкой с запятой
        first_line = sample.splitlines()[0] if sample else ""
        if first_line.count(";") > first_line.count(","):
            return ";"
        return ","


def process_csv(data: bytes, transform: BatchTransform) -> bytes:
    """Обработка .csv с корректным экранированием кавычек в тегах <PII .../>."""
    text, enc = _decode_text(data)
    if not text:
        return data

    delimiter = _detect_csv_delimiter(text)
    rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter))
    if not rows:
        return data

    coords: list[tuple[int, int]] = []
    cells: list[str] = []
    for r_idx, row in enumerate(rows):
        for c_idx, val in enumerate(row):
            if val and val.strip():
                coords.append((r_idx, c_idx))
                cells.append(val)

    if cells:
        transformed = transform(cells)
        if len(transformed) != len(cells):
            raise FormatError("Внутренняя ошибка: число ячеек CSV после обработки не совпало.")
        for (r_idx, c_idx), new_val in zip(coords, transformed, strict=True):
            rows[r_idx][c_idx] = new_val

    buf = io.StringIO(newline="")
    writer = csv.writer(buf, delimiter=delimiter, lineterminator="\n")
    writer.writerows(rows)
    return _encode_text(buf.getvalue(), enc, prefer_bom_for_cp1251=True)


# ------------------------------------------------------------------ json
def process_json(data: bytes, transform: BatchTransform) -> bytes:
    """Обработка .json: преобразует все строковые значения, не ломая JSON-синтаксис."""
    text, enc = _decode_text(data)
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        raise FormatError(f"Некорректный JSON-файл: {exc.msg} (строка {exc.lineno})") from exc

    values: list[str] = []

    def _collect(node: Any) -> None:
        if isinstance(node, str):
            values.append(node)
        elif isinstance(node, list):
            for item in node:
                _collect(item)
        elif isinstance(node, dict):
            for val in node.values():
                _collect(val)

    _collect(obj)
    if not values:
        return data

    transformed = transform(values)
    if len(transformed) != len(values):
        raise FormatError("Внутренняя ошибка: число строк JSON после обработки не совпало.")
    it = iter(transformed)

    def _rebuild(node: Any) -> Any:
        if isinstance(node, str):
            return next(it)
        if isinstance(node, list):
            return [_rebuild(item) for item in node]
        if isinstance(node, dict):
            return {k: _rebuild(v) for k, v in node.items()}
        return node

    rebuilt = _rebuild(obj)
    out = json.dumps(rebuilt, ensure_ascii=False, indent=2) + "\n"
    return _encode_text(out, enc)


# ------------------------------------------------------------------ OOXML helpers
def _split_tag(tag: Any) -> tuple[str, str]:
    if not isinstance(tag, str):
        return "", ""
    if tag.startswith("{"):
        ns, _, local = tag[1:].partition("}")
        return ns, local
    return "", tag


def _set_xml_text(el: etree._Element, text: str) -> None:
    el.text = text
    if text and (text[0].isspace() or text[-1].isspace()):
        el.set(XML_SPACE, "preserve")
    elif XML_SPACE in el.attrib:
        del el.attrib[XML_SPACE]


def _parse_xml(raw: bytes) -> etree._Element:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=False)
    return etree.fromstring(raw, parser=parser)


def _serialize_xml(root: etree._Element) -> bytes:
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def _open_zip(data: bytes) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(io.BytesIO(data), "r")
    except zipfile.BadZipFile as exc:
        raise FormatError("Файл повреждён или не является корректным документом Office (OOXML).") from exc


# ------------------------------------------------------------------ docx
_DOCX_TEXT_PART_RE = re.compile(
    r"^word/(?:document\d*|header[^/]*|footer[^/]*|footnotes\d*|endnotes\d*|comments\d*)\.xml$",
    re.IGNORECASE,
)

_DOCX_REL_TYPES = (
    "/officedocument",
    "/header",
    "/footer",
    "/footnotes",
    "/endnotes",
    "/comments",
)

_DOCX_CONTENT_TYPES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.endnotes+xml",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml",
}

_DOCX_CORE_PROP_TAGS = {
    "title",
    "subject",
    "creator",
    "description",
    "keywords",
    "lastModifiedBy",
    "category",
}

_DOCX_APP_PROP_TAGS = {
    "Company",
    "Manager",
    "HyperlinkBase",
}

_DOCX_CUSTOM_PROP_VTYPES = {
    "lpwstr",
    "lpstr",
    "bstr",
}

_COVER_PAGE_PROPS_NS = "http://schemas.microsoft.com/office/2006/coverPageProps"

_DOCX_INLINE_BOUNDARIES: tuple[tuple[set[str], str], ...] = (
    (W_NS, "sdt"),
    (W_NS, "fldSimple"),
    (W_NS, "hyperlink"),
    (W_NS, "del"),
    (MC_NS, "AlternateContent"),
    (MC_NS, "Choice"),
    (MC_NS, "Fallback"),
)

_DOCX_INSTR_PII_HINT_RE = re.compile(r"\bHYPERLINK\b|mailto:|tel:", re.IGNORECASE)
_CUSTOM_XML_TYPED_SKIP_RE = re.compile(
    r"^(?:"
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?"
    r"|\{?[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\}?"
    r"|true|false"
    r")$",
    re.IGNORECASE,
)


def _has_element_children(el: etree._Element) -> bool:
    return any(isinstance(ch.tag, str) for ch in el)


def _norm_zip_path(path: str) -> str:
    cleaned = path.replace("\\", "/").lstrip("/")
    if not cleaned:
        return ""
    norm = posixpath.normpath(cleaned)
    return "" if norm == "." else norm


def _resolve_rel_target(owner_part: str, target: str) -> str:
    cleaned = target.replace("\\", "/")
    if cleaned.startswith("/"):
        return _norm_zip_path(cleaned)
    owner_dir = posixpath.dirname(_norm_zip_path(owner_part)) if owner_part else ""
    joined = posixpath.join(owner_dir, cleaned) if owner_dir else cleaned
    return _norm_zip_path(joined)


def _lookup_part(norm_to_orig: dict[str, str], norm_path: str) -> str | None:
    orig = norm_to_orig.get(norm_path.lower())
    if orig is not None:
        return orig
    unquoted = _norm_zip_path(unquote(norm_path))
    if unquoted != norm_path:
        return norm_to_orig.get(unquoted.lower())
    return None


def _rels_path_for(part_path: str) -> str:
    norm = _norm_zip_path(part_path)
    if not norm:
        return "_rels/.rels"
    dirname = posixpath.dirname(norm)
    basename = posixpath.basename(norm)
    return f"{dirname}/_rels/{basename}.rels" if dirname else f"_rels/{basename}.rels"


def _iter_rels(raw_xml: bytes) -> list[tuple[str, str]]:
    """Возвращает пары (type_lower, target) из .rels-файла (без внешних ссылок)."""
    try:
        root = _parse_xml(raw_xml)
    except etree.XMLSyntaxError:
        return []
    result: list[tuple[str, str]] = []
    for el in root.iter():
        if _split_tag(el.tag)[1] != "Relationship":
            continue
        if (el.get("TargetMode") or "").strip().lower() == "external":
            continue
        rel_type = (el.get("Type") or "").strip().lower()
        target = (el.get("Target") or "").strip()
        if rel_type and target:
            result.append((rel_type, target))
    return result


def _discover_docx_text_parts(
    infos: list[zipfile.ZipInfo],
    raw_parts: dict[str, bytes],
    norm_to_orig: dict[str, str],
) -> list[str]:
    """Находит все текстовые части .docx (документ, колонтитулы, сноски, комментарии).

    Комбинирует разбор .rels, [Content_Types].xml и резервную маску имён, чтобы
    не пропускать нестандартные имена колонтитулов (header.xml, header_first.xml,
    подпапки и т.д.).
    """
    found: set[str] = set()
    main_parts: list[str] = []

    def _add_by_norm(norm_path: str, *, is_main: bool = False) -> None:
        orig = _lookup_part(norm_to_orig, norm_path)
        if orig is not None:
            found.add(orig)
            orig_norm = _norm_zip_path(orig)
            if is_main and orig_norm not in main_parts:
                main_parts.append(orig_norm)

    # 1) Корневые связи (_rels/.rels) -> основной документ
    root_rels = _lookup_part(norm_to_orig, "_rels/.rels")
    if root_rels is not None:
        for rel_type, target in _iter_rels(raw_parts[root_rels]):
            if any(rel_type.endswith(suffix) for suffix in _DOCX_REL_TYPES):
                resolved = _resolve_rel_target("", target)
                _add_by_norm(resolved, is_main=rel_type.endswith("/officedocument"))

    if not main_parts and "word/document.xml" in norm_to_orig:
        main_parts.append("word/document.xml")

    # 2) Связи основного документа (word/_rels/document.xml.rels) -> header/footer/notes/comments
    for main_norm in main_parts:
        rels_orig = _lookup_part(norm_to_orig, _rels_path_for(main_norm))
        if rels_orig is None:
            continue
        for rel_type, target in _iter_rels(raw_parts[rels_orig]):
            if any(rel_type.endswith(suffix) for suffix in _DOCX_REL_TYPES):
                resolved = _resolve_rel_target(main_norm, target)
                _add_by_norm(resolved)

    # 3) [Content_Types].xml -> Override с типами document/header/footer/notes/comments
    ct_orig = _lookup_part(norm_to_orig, "[Content_Types].xml")
    if ct_orig is not None:
        try:
            ct_root = _parse_xml(raw_parts[ct_orig])
        except etree.XMLSyntaxError:
            ct_root = None
        if ct_root is not None:
            for el in ct_root.iter():
                if _split_tag(el.tag)[1] != "Override":
                    continue
                ctype = (el.get("ContentType") or "").strip().lower()
                part_name = (el.get("PartName") or "").strip()
                if ctype in _DOCX_CONTENT_TYPES and part_name:
                    _add_by_norm(_norm_zip_path(part_name))

    # 4) Резервная маска имён (для минимальных архивов без .rels / [Content_Types].xml)
    for info in infos:
        norm = _norm_zip_path(info.filename)
        if _DOCX_TEXT_PART_RE.match(norm):
            found.add(info.filename)

    return [info.filename for info in infos if info.filename in found]


def _discover_docx_bound_custom_xml_parts(
    infos: list[zipfile.ZipInfo],
    raw_parts: dict[str, bytes],
    norm_to_orig: dict[str, str],
    bound_store_ids: set[str],
    parsed_parts: dict[str, etree._Element],
) -> list[str]:
    """Находит части customXml/*.xml, привязанные через <w:dataBinding> или coverPageProps."""
    selected: set[str] = set()

    for info in infos:
        norm = _norm_zip_path(info.filename)
        lower = norm.lower()
        if not lower.startswith("customxml/") or not lower.endswith(".xml"):
            continue
        if "/_rels/" in lower or posixpath.basename(lower).startswith("itemprops"):
            continue

        matched = False
        if bound_store_ids:
            rels_orig = _lookup_part(norm_to_orig, _rels_path_for(norm))
            if rels_orig is not None:
                for rel_type, target in _iter_rels(raw_parts[rels_orig]):
                    if not rel_type.endswith("/customxmlprops"):
                        continue
                    props_norm = _resolve_rel_target(norm, target)
                    props_orig = _lookup_part(norm_to_orig, props_norm)
                    if props_orig is None:
                        continue
                    try:
                        props_root = _parse_xml(raw_parts[props_orig])
                    except etree.XMLSyntaxError:
                        continue
                    for k, v in props_root.attrib.items():
                        if _split_tag(k)[1] == "itemID" and v and v.strip().lower() in bound_store_ids:
                            matched = True
                            break
                    if matched:
                        break

        if not matched:
            try:
                root = _parse_xml(raw_parts[info.filename])
            except etree.XMLSyntaxError:
                continue
            if _split_tag(root.tag)[0] == _COVER_PAGE_PROPS_NS:
                parsed_parts[info.filename] = root
                matched = True

        if matched:
            selected.add(info.filename)

    return [info.filename for info in infos if info.filename in selected]


def _find_w_attr(el: etree._Element, local_name: str) -> tuple[str, str] | None:
    for k, v in el.attrib.items():
        a_ns, a_local = _split_tag(k)
        if a_local == local_name and (a_ns in W_NS or not a_ns) and v and v.strip():
            return k, v
    return None


def process_docx(data: bytes, transform: BatchTransform) -> bytes:
    """Обработка .docx: абзацы, таблицы, колонтитулы, водяные знаки, сноски, комментарии, надписи, ссылки и свойства."""
    with _open_zip(data) as zin:
        infos = zin.infolist()
        raw_parts = {info.filename: zin.read(info.filename) for info in infos}

    norm_to_orig = {_norm_zip_path(info.filename).lower(): info.filename for info in infos}
    text_part_names = _discover_docx_text_parts(infos, raw_parts, norm_to_orig)

    parsed_parts: dict[str, etree._Element] = {}
    # Каждый элемент: (part_name, kind, nodes, attr_name, original_text)
    targets: list[tuple[str, str, list[etree._Element], str | None, str]] = []
    bound_store_ids: set[str] = set()

    for name in text_part_names:
        try:
            root = _parse_xml(raw_parts[name])
        except etree.XMLSyntaxError:
            continue
        parsed_parts[name] = root

        # 1) Обычные абзацы Word (<w:p>), удалённый текст (<w:del>), надписи DrawingML (<a:p>),
        #    водяные знаки/WordArt VML (<v:textpath>), гиперссылки, поля и привязки (<w:dataBinding>)
        for el in root.iter():
            ns, local = _split_tag(el.tag)
            if ns in W_NS and local == "p":
                for nodes in _text_groups(
                    el,
                    W_NS,
                    "t",
                    stop_tag=(W_NS, "p"),
                    breaks={"tab", "ptab", "br", "cr", "fldChar"},
                    inline_tags={"noBreakHyphen"},
                    boundary_tags=_DOCX_INLINE_BOUNDARIES,
                ):
                    if not any(_split_tag(n.tag)[1] == "t" for n in nodes):
                        continue
                    joined = "".join(
                        "-" if _split_tag(n.tag)[1] == "noBreakHyphen" else (n.text or "")
                        for n in nodes
                    )
                    if joined.strip():
                        targets.append((name, "w_group", nodes, None, joined))
            elif ns in W_NS and local == "del":
                for nodes in _text_groups(
                    el,
                    W_NS,
                    "delText",
                    stop_tag=(W_NS, "p"),
                    breaks={"tab", "ptab", "br", "cr", "fldChar"},
                    inline_tags={"noBreakHyphen"},
                    boundary_tags=_DOCX_INLINE_BOUNDARIES,
                ):
                    if not any(_split_tag(n.tag)[1] == "delText" for n in nodes):
                        continue
                    joined = "".join(
                        "-" if _split_tag(n.tag)[1] == "noBreakHyphen" else (n.text or "")
                        for n in nodes
                    )
                    if joined.strip():
                        targets.append((name, "w_group", nodes, None, joined))
                author = _find_w_attr(el, "author")
                if author is not None:
                    targets.append((name, "attr", [el], author[0], author[1]))
            elif ns in W_NS and local in {"ins", "comment"}:
                author = _find_w_attr(el, "author")
                if author is not None:
                    targets.append((name, "attr", [el], author[0], author[1]))
            elif ns in W_NS and local == "hyperlink":
                tooltip = _find_w_attr(el, "tooltip")
                if tooltip is not None:
                    targets.append((name, "attr", [el], tooltip[0], tooltip[1]))
            elif ns in W_NS and local == "fldSimple":
                instr = _find_w_attr(el, "instr")
                if instr is not None and _DOCX_INSTR_PII_HINT_RE.search(instr[1]):
                    targets.append((name, "attr", [el], instr[0], instr[1]))
            elif ns in W_NS and local == "instrText":
                if el.text and el.text.strip() and _DOCX_INSTR_PII_HINT_RE.search(el.text):
                    targets.append((name, "w_group", [el], None, el.text))
            elif ns in A_NS and local == "p":
                for t_nodes in _text_groups(el, A_NS, "t", stop_tag=(A_NS, "p"), breaks={"br"}):
                    joined = "".join(n.text or "" for n in t_nodes)
                    if joined.strip():
                        targets.append((name, "a_group", t_nodes, None, joined))
            elif ns in V_NS and local == "textpath":
                val = el.get("string")
                if val and val.strip():
                    targets.append((name, "attr", [el], "string", val))
            elif ns in W_NS and local == "dataBinding":
                for k, v in el.attrib.items():
                    if _split_tag(k)[1] == "storeItemID" and v and v.strip():
                        bound_store_ids.add(v.strip().lower())

        # 1б) Внешние гиперссылки (mailto:, tel:, URL) в .rels соответствующей части (вкл. колонтитулы)
        rels_orig = _lookup_part(norm_to_orig, _rels_path_for(name))
        if rels_orig is not None and rels_orig not in parsed_parts:
            try:
                rels_root = _parse_xml(raw_parts[rels_orig])
            except etree.XMLSyntaxError:
                rels_root = None
            if rels_root is not None:
                parsed_parts[rels_orig] = rels_root
                for rel_el in rels_root.iter():
                    if _split_tag(rel_el.tag)[1] != "Relationship":
                        continue
                    if (rel_el.get("TargetMode") or "").strip().lower() != "external":
                        continue
                    rel_type = (rel_el.get("Type") or "").strip().lower()
                    target_val = rel_el.get("Target") or ""
                    if rel_type.endswith("/hyperlink") and target_val.strip():
                        targets.append((rels_orig, "attr", [rel_el], "Target", target_val))

    # 2) Свойства документа (docProps/*) — используются в полях и элементах управления колонтитулов
    prop_specs = (
        ("docprops/core.xml", _DOCX_CORE_PROP_TAGS),
        ("docprops/app.xml", _DOCX_APP_PROP_TAGS),
        ("docprops/custom.xml", _DOCX_CUSTOM_PROP_VTYPES),
    )
    for norm_prop, allowed_tags in prop_specs:
        orig = _lookup_part(norm_to_orig, norm_prop)
        if orig is None:
            continue
        try:
            root = _parse_xml(raw_parts[orig])
        except etree.XMLSyntaxError:
            continue
        parsed_parts[orig] = root
        for el in root.iter():
            if not _has_element_children(el) and _split_tag(el.tag)[1] in allowed_tags and el.text and el.text.strip():
                targets.append((orig, "plain", [el], None, el.text))

    # 3) Привязанные customXml-хранилища (<w:dataBinding> и coverPageProps)
    for orig in _discover_docx_bound_custom_xml_parts(
        infos, raw_parts, norm_to_orig, bound_store_ids, parsed_parts
    ):
        root = parsed_parts.get(orig)
        if root is None:
            try:
                root = _parse_xml(raw_parts[orig])
            except etree.XMLSyntaxError:
                continue
            parsed_parts[orig] = root
        for el in root.iter():
            if not _has_element_children(el) and el.text and el.text.strip():
                if _CUSTOM_XML_TYPED_SKIP_RE.match(el.text.strip()):
                    continue
                targets.append((orig, "plain", [el], None, el.text))

    if not targets:
        return data

    texts = [item[4] for item in targets]
    transformed = transform(texts)
    if len(transformed) != len(texts):
        raise FormatError("Внутренняя ошибка: число абзацев DOCX после обработки не совпало.")

    changed_parts: set[str] = set()
    for (part_name, kind, nodes, attr_name, old_text), new_text in zip(targets, transformed, strict=True):
        if new_text == old_text:
            continue
        if kind == "attr" and attr_name is not None:
            nodes[0].set(attr_name, new_text)
        elif kind == "plain":
            nodes[0].text = new_text
        elif kind == "w_group":
            t_nodes = [n for n in nodes if _split_tag(n.tag)[1] in {"t", "delText", "instrText"}]
            _set_xml_text(t_nodes[0], new_text)
            for extra in t_nodes[1:]:
                _set_xml_text(extra, "")
            for node in nodes:
                if _split_tag(node.tag)[1] == "noBreakHyphen":
                    parent = node.getparent()
                    if parent is not None:
                        parent.remove(node)
        else:
            _set_xml_text(nodes[0], new_text)
            for extra in nodes[1:]:
                _set_xml_text(extra, "")
        changed_parts.add(part_name)

    return _rewrite_zip(data, infos, raw_parts, parsed_parts, changed_parts)


def _text_groups(
    container: etree._Element,
    target_ns: set[str],
    target_local: str,
    *,
    stop_tag: tuple[set[str], str],
    breaks: set[str],
    inline_tags: set[str] | None = None,
    boundary_tags: tuple[tuple[set[str], str], ...] = (),
) -> list[list[etree._Element]]:
    """Собирает группы текстовых узлов внутри *container*, разделённые табами/переносами/полями.

    Не заходит во вложенные контейнеры того же типа (например, абзацы внутри надписей),
    а на границах inline-контейнеров (`w:sdt`, `w:fldSimple`, `w:hyperlink`, `mc:AlternateContent`)
    разделяет группы без потери их содержимого.
    """
    stop_ns, stop_local = stop_tag
    inline = inline_tags or set()
    groups: list[list[etree._Element]] = []
    current: list[etree._Element] = []

    def _flush() -> None:
        nonlocal current
        if current:
            groups.append(current)
            current = []

    def _is_boundary(ns: str, local: str) -> bool:
        return any(ns in b_ns and local == b_local for b_ns, b_local in boundary_tags)

    def _walk(parent: etree._Element) -> None:
        for child in parent:
            c_ns, c_local = _split_tag(child.tag)
            if c_ns in stop_ns and c_local == stop_local:
                continue
            if c_ns in target_ns and c_local in breaks:
                _flush()
                continue
            if _is_boundary(c_ns, c_local):
                _flush()
                _walk(child)
                _flush()
                continue
            if c_ns in target_ns and (c_local == target_local or c_local in inline):
                current.append(child)
            else:
                _walk(child)

    _walk(container)
    _flush()
    return groups


def _direct_text_nodes(
    container: etree._Element,
    target_ns: set[str],
    target_local: str,
    *,
    stop_tag: tuple[set[str], str],
) -> list[etree._Element]:
    """Собирает текстовые узлы внутри *container*, не заходя в исключённые поддеревья."""
    groups = _text_groups(container, target_ns, target_local, stop_tag=stop_tag, breaks=set())
    return groups[0] if groups else []


# ------------------------------------------------------------------ xlsx
_XLSX_SHEET_RE = re.compile(r"^xl/worksheets/sheet\d+\.xml$", re.IGNORECASE)
_XLSX_COMMENT_RE = re.compile(r"^xl/comments\d*\.xml$", re.IGNORECASE)


def process_xlsx(data: bytes, transform: BatchTransform) -> bytes:
    """Обработка .xlsx: sharedStrings, inlineStr, строковые ячейки и комментарии."""
    with _open_zip(data) as zin:
        infos = zin.infolist()
        raw_parts = {info.filename: zin.read(info.filename) for info in infos}

    parsed_parts: dict[str, etree._Element] = {}
    # Каждый элемент: (part_name, kind, owner_el, t_nodes, original_text)
    targets: list[tuple[str, str, etree._Element, list[etree._Element], str]] = []

    for name, content in raw_parts.items():
        lower = name.lower()
        is_shared = lower == "xl/sharedstrings.xml"
        is_sheet = bool(_XLSX_SHEET_RE.match(name))
        is_comment = bool(_XLSX_COMMENT_RE.match(name))
        if not (is_shared or is_sheet or is_comment):
            continue
        try:
            root = _parse_xml(content)
        except etree.XMLSyntaxError:
            continue
        parsed_parts[name] = root

        if is_shared:
            for si in root.iter():
                ns, local = _split_tag(si.tag)
                if ns in S_NS and local == "si":
                    t_nodes = _direct_text_nodes(si, S_NS, "t", stop_tag=(S_NS, "rPh"))
                    if t_nodes:
                        joined = "".join(n.text or "" for n in t_nodes)
                        if joined.strip():
                            targets.append((name, "rich", si, t_nodes, joined))
        elif is_sheet:
            for c in root.iter():
                ns, local = _split_tag(c.tag)
                if ns not in S_NS or local != "c":
                    continue
                cell_type = c.get("t")
                if cell_type == "inlineStr":
                    is_el = c.find(f"{{{ns}}}is")
                    if is_el is not None:
                        t_nodes = _direct_text_nodes(is_el, S_NS, "t", stop_tag=(S_NS, "rPh"))
                        if t_nodes:
                            joined = "".join(n.text or "" for n in t_nodes)
                            if joined.strip():
                                targets.append((name, "rich", is_el, t_nodes, joined))
                elif cell_type == "str":
                    # Не трогаем кэш формул (<f>), только явные строковые значения без формулы
                    if c.find(f"{{{ns}}}f") is not None:
                        continue
                    v_el = c.find(f"{{{ns}}}v")
                    if v_el is not None and v_el.text and v_el.text.strip():
                        targets.append((name, "plain", v_el, [v_el], v_el.text))
                elif cell_type in (None, "n"):
                    # Длинные числа без формулы (ИНН, СНИЛС, телефон, карта)
                    if c.find(f"{{{ns}}}f") is not None:
                        continue
                    v_el = c.find(f"{{{ns}}}v")
                    if v_el is not None and v_el.text and v_el.text.strip().isdigit() and len(v_el.text.strip()) >= 8:
                        targets.append((name, "num_cell", c, [v_el], v_el.text.strip()))
        elif is_comment:
            for txt_el in root.iter():
                ns, local = _split_tag(txt_el.tag)
                if ns in S_NS and local == "text":
                    t_nodes = _direct_text_nodes(txt_el, S_NS, "t", stop_tag=(S_NS, "rPh"))
                    if t_nodes:
                        joined = "".join(n.text or "" for n in t_nodes)
                        if joined.strip():
                            targets.append((name, "rich", txt_el, t_nodes, joined))

    if not targets:
        return data

    texts = [item[4] for item in targets]
    transformed = transform(texts)
    if len(transformed) != len(texts):
        raise FormatError("Внутренняя ошибка: число ячеек XLSX после обработки не совпало.")

    changed_parts: set[str] = set()
    for (part_name, kind, owner_el, t_nodes, old_text), new_text in zip(targets, transformed, strict=True):
        if new_text == old_text:
            continue
        if kind == "num_cell":
            # Числовая ячейка стала строкой с тегом <PII .../> -> переводим в inlineStr
            ns, _ = _split_tag(owner_el.tag)
            owner_el.set("t", "inlineStr")
            for v in list(owner_el.findall(f"{{{ns}}}v")):
                owner_el.remove(v)
            is_el = etree.SubElement(owner_el, f"{{{ns}}}is")
            t_el = etree.SubElement(is_el, f"{{{ns}}}t")
            _set_xml_text(t_el, new_text)
        elif kind == "plain":
            _set_xml_text(t_nodes[0], new_text)
        else:
            _set_xml_text(t_nodes[0], new_text)
            for extra in t_nodes[1:]:
                _set_xml_text(extra, "")
        changed_parts.add(part_name)

    return _rewrite_zip(data, infos, raw_parts, parsed_parts, changed_parts)


def _rewrite_zip(
    original_data: bytes,
    infos: list[zipfile.ZipInfo],
    raw_parts: dict[str, bytes],
    parsed_parts: dict[str, etree._Element],
    changed_parts: set[str],
) -> bytes:
    if not changed_parts:
        return original_data

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zout:
        for info in infos:
            name = info.filename
            if name in changed_parts:
                payload = _serialize_xml(parsed_parts[name])
                # Копируем метаданные записи, сбрасывая старый CRC/размер
                new_info = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
                new_info.compress_type = info.compress_type
                zout.writestr(new_info, payload)
            else:
                zout.writestr(info, raw_parts[name])
    return buf.getvalue()


# ------------------------------------------------------------------ pdf (export -> .md)
_PDF_HYPHEN_RE = re.compile(r"([А-Яа-яЁёA-Za-z])-\s*\n\s*([а-яёa-z])")
_PDF_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*•–—]|\d+[.)])\s+")


def _normalize_pdf_text(raw_text: str) -> list[str]:
    """Очищает текст со страницы PDF и возвращает список абзацев.

    Склеивает переносы слов и разорванные строки внутри абзаца, чтобы ФИО/ИНН/адреса
    на границе строки не пропускались движком обезличивания.
    """
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    text = _PDF_HYPHEN_RE.sub(r"\1\2", text)

    paragraphs: list[str] = []
    for block in re.split(r"\n\s*\n+", text):
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        if not lines:
            continue
        merged: list[str] = [lines[0]]
        for line in lines[1:]:
            prev = merged[-1]
            is_list = bool(_PDF_LIST_ITEM_RE.match(line))
            prev_is_list = bool(_PDF_LIST_ITEM_RE.match(prev))
            starts_continuation = line[0].islower() or line[0] in ",.;:)]"
            prev_ends_sentence = prev[-1] in ".!?:;"
            if not is_list and (starts_continuation or (not prev_ends_sentence and not prev_is_list)):
                merged[-1] = f"{prev} {line}"
            else:
                merged.append(line)
        para = "\n".join(merged).strip()
        if para:
            paragraphs.append(para)
    return paragraphs


def _clean_pdf_table(raw_rows: list[list[Any]]) -> list[list[str]] | None:
    """Нормализует извлечённую таблицу и отсеивает вырожденные рамки."""
    cleaned: list[list[str]] = []
    for row in raw_rows:
        if not row:
            continue
        cells: list[str] = []
        for cell in row:
            if cell is None:
                cells.append("")
                continue
            cell_text = str(cell).replace("\r\n", "\n").replace("\r", "\n")
            cell_text = _PDF_HYPHEN_RE.sub(r"\1\2", cell_text)
            cells.append(re.sub(r"\s+", " ", cell_text).strip())
        if any(cells):
            cleaned.append(cells)
    if not cleaned:
        return None
    max_cols = max(len(r) for r in cleaned)
    if max_cols < 2 and len(cleaned) < 2:
        return None
    return [r + [""] * (max_cols - len(r)) for r in cleaned]


def _format_markdown_table(rows: list[list[str]]) -> str:
    """Форматирует таблицу в Markdown-таблицу."""
    if not rows:
        return ""
    max_cols = max(len(r) for r in rows)

    def _esc(val: str) -> str:
        return re.sub(r"\s+", " ", val).strip().replace("|", "\\|")

    normalized = [[_esc(c) for c in (r + [""] * (max_cols - len(r)))] for r in rows]
    header = "| " + " | ".join(normalized[0]) + " |"
    sep = "| " + " | ".join(["---"] * max_cols) + " |"
    body = ["| " + " | ".join(r) + " |" for r in normalized[1:]]
    return "\n".join([header, sep, *body])


def _extract_pdf_page_blocks(page: Any) -> list[tuple[str, Any]]:
    """Извлекает со страницы PDF упорядоченные блоки текста и таблиц."""
    valid_tables: list[tuple[tuple[float, float, float, float], list[list[str]]]] = []
    try:
        found = page.find_tables() or []
    except Exception:  # noqa: BLE001
        found = []

    for tbl in found:
        try:
            raw_rows = tbl.extract() or []
        except Exception:  # noqa: BLE001
            continue
        cleaned = _clean_pdf_table(raw_rows)
        if cleaned is not None and getattr(tbl, "bbox", None):
            valid_tables.append((tuple(tbl.bbox), cleaned))

    if not valid_tables:
        raw_text = page.extract_text() or ""
        return [("text", p) for p in _normalize_pdf_text(raw_text)]

    valid_tables.sort(key=lambda item: (item[0][1], item[0][0]))
    table_bboxes = [bbox for bbox, _ in valid_tables]

    def _outside_tables(obj: dict[str, Any]) -> bool:
        if "x0" not in obj or "top" not in obj:
            return True
        cx = (float(obj["x0"]) + float(obj.get("x1", obj["x0"]))) / 2.0
        cy = (float(obj["top"]) + float(obj.get("bottom", obj["top"]))) / 2.0
        for x0, top, x1, bottom in table_bboxes:
            if x0 <= cx <= x1 and top <= cy <= bottom:
                return False
        return True

    filtered_page = page.filter(_outside_tables)
    page_h = float(page.height)
    blocks: list[tuple[str, Any]] = []
    cursor_y = 0.0

    def _append_band(y0: float, y1: float, *, include_end: bool = False) -> None:
        y0_c = max(0.0, min(page_h, y0))
        y1_c = max(0.0, min(page_h, y1))
        if y1_c - y0_c <= 0.5:
            return

        def _in_band(obj: dict[str, Any]) -> bool:
            if "top" not in obj:
                return False
            cy = (float(obj["top"]) + float(obj.get("bottom", obj["top"]))) / 2.0
            if include_end:
                return y0_c <= cy <= y1_c
            return y0_c <= cy < y1_c

        try:
            band_text = filtered_page.filter(_in_band).extract_text() or ""
        except Exception:  # noqa: BLE001
            band_text = ""
        for para in _normalize_pdf_text(band_text):
            blocks.append(("text", para))

    for bbox, rows in valid_tables:
        t_top, t_bottom = float(bbox[1]), float(bbox[3])
        if t_top > cursor_y:
            _append_band(cursor_y, t_top)
        # Текст сбоку от таблицы (если есть) не теряется
        band_start = max(cursor_y, t_top)
        if t_bottom > band_start:
            _append_band(band_start, t_bottom)
        blocks.append(("table", rows))
        cursor_y = max(cursor_y, t_bottom)

    if cursor_y < page_h:
        _append_band(cursor_y, page_h, include_end=True)

    return blocks


def process_pdf(
    data: bytes,
    transform: BatchTransform,
    *,
    ocr_engine: OcrEngine | None = None,
    status_cb: Callable[[str], None] | None = None,
    warnings: list[str] | None = None,
    meta: dict[str, Any] | None = None,
) -> bytes:
    """Извлекает текст и таблицы из незащищённого PDF (с OCR для сканов) и собирает Markdown."""
    try:
        import pdfplumber
        from pdfminer.pdfdocument import PDFEncryptionError, PDFPasswordIncorrect
        from pdfminer.pdfparser import PDFSyntaxError
        from pdfminer.psparser import PSEOF
    except ImportError as exc:
        raise FormatError(
            "Для обработки PDF требуется библиотека pdfplumber. "
            "Запустите `python install.py` для установки зависимостей."
        ) from exc

    try:
        pdf_ctx = pdfplumber.open(io.BytesIO(data))
    except (PDFPasswordIncorrect, PDFEncryptionError) as exc:
        raise FormatError(
            "PDF защищён паролем или шифрованием. "
            "Поддерживаются только незащищённые PDF."
        ) from exc
    except (PDFSyntaxError, PSEOF, ValueError, TypeError) as exc:
        raise FormatError("Файл повреждён или не является корректным PDF-документом.") from exc
    except Exception as exc:  # noqa: BLE001
        if "password" in str(exc).lower() or "encrypt" in str(exc).lower():
            raise FormatError(
                "PDF защищён паролем или шифрованием. "
                "Поддерживаются только незащищённые PDF."
            ) from exc
        raise FormatError(f"Не удалось открыть PDF-документ: {exc}") from exc

    with pdf_ctx as pdf:
        if not getattr(pdf.doc, "is_extractable", True):
            raise FormatError(
                "PDF защищён от извлечения текста. "
                "Поддерживаются только незащищённые PDF."
            )

        total_pages = len(pdf.pages)
        if total_pages == 0:
            raise FormatError("PDF-документ не содержит страниц.")

        pages_blocks: list[list[tuple[str, Any]]] = []
        empty_pages: list[int] = []
        text_layer_pages: set[int] = set()

        for page_idx, page in enumerate(pdf.pages, start=1):
            blocks = _extract_pdf_page_blocks(page)
            page_has_text = any(
                (kind == "text" and bool(payload))
                or (kind == "table" and any(cell for row in payload for cell in row))
                for kind, payload in blocks
            )
            if page_has_text:
                text_layer_pages.add(page_idx)
            else:
                empty_pages.append(page_idx)
            pages_blocks.append(blocks)

    # Если есть страницы без текстового слоя (чистый скан или смешанный PDF) — пробуем OCR
    ocr_pages: set[int] = set()
    still_empty_pages: list[int] = []
    ocr_unavailable_msg: str | None = None

    if empty_pages:
        engine = ocr_engine if ocr_engine is not None else RapidOcrEngine()
        processed_ocr_pages: set[int] = set()
        try:
            if status_cb is not None:
                status_cb(f"Подготовка страниц к распознаванию (OCR: {len(empty_pages)} стр.)…")
            for idx_in_batch, (page_idx, img) in enumerate(
                iter_rendered_pdf_pages(data, empty_pages), start=1
            ):
                processed_ocr_pages.add(page_idx)
                if status_cb is not None:
                    status_cb(
                        f"Распознавание страницы {page_idx} из {total_pages} "
                        f"(OCR {idx_in_batch}/{len(empty_pages)})…"
                    )
                try:
                    raw_ocr = engine.recognize_image(img)
                finally:
                    if hasattr(img, "close"):
                        img.close()
                ocr_paras = _normalize_pdf_text(raw_ocr)
                if ocr_paras:
                    pages_blocks[page_idx - 1] = [("text", p) for p in ocr_paras]
                    ocr_pages.add(page_idx)
                else:
                    still_empty_pages.append(page_idx)
            for page_idx in empty_pages:
                if page_idx not in processed_ocr_pages:
                    still_empty_pages.append(page_idx)
        except OcrUnavailableError as exc:
            ocr_unavailable_msg = str(exc)
            still_empty_pages = [p for p in empty_pages if p not in ocr_pages]
        except ValueError as exc:
            ocr_unavailable_msg = str(exc)
            still_empty_pages = [p for p in empty_pages if p not in ocr_pages]

    # Собираем все сегменты документа в единый батч для согласованных ID тегов <PII .../>
    segments: list[str] = []
    for blocks in pages_blocks:
        for kind, payload in blocks:
            if kind == "text":
                segments.append(payload)
            elif kind == "table":
                for row in payload:
                    for cell in row:
                        if cell:
                            segments.append(cell)

    if not segments:
        if ocr_unavailable_msg:
            raise FormatError(
                "В PDF не найден текстовый слой — похоже, это скан. "
                f"{ocr_unavailable_msg}"
            )
        raise FormatError(
            "В PDF не найден текстовый слой и не удалось распознать текст на страницах (OCR)."
        )

    if ocr_pages and meta is not None:
        meta["ocr_used"] = True

    if ocr_pages and status_cb is not None:
        status_cb("Поиск и обезличивание ПДн…")

    transformed = transform(segments)
    if len(transformed) != len(segments):
        raise FormatError("Внутренняя ошибка: число текстовых фрагментов PDF после обработки не совпало.")

    it = iter(transformed)
    is_pure_scan = bool(ocr_pages) and not text_layer_pages
    is_mixed_ocr = bool(ocr_pages) and bool(text_layer_pages)

    if is_pure_scan:
        header_note = (
            f"> **Примечание:** исходный документ был отсканированным PDF ({total_pages} стр.), "
            "текст получен с помощью оптического распознавания (OCR) и может содержать незначительные опечатки распознавания.\n"
            "> Персональные данные заменены на теги `<PII ... />` с помощью AI Data Protector."
        )
    elif is_mixed_ocr:
        header_note = (
            f"> **Примечание:** исходный документ был в формате **PDF** ({total_pages} стр., "
            f"текстовый слой + распознавание OCR на {len(ocr_pages)} стр.; распознанные фрагменты могут содержать незначительные опечатки).\n"
            "> Персональные данные заменены на теги `<PII ... />` с помощью AI Data Protector."
        )
    else:
        header_note = (
            f"> **Примечание:** исходный документ был в формате **PDF** ({total_pages} стр., извлечён текстовый слой).\n"
            "> Персональные данные заменены на теги `<PII ... />` с помощью AI Data Protector."
        )

    md_parts: list[str] = [header_note]
    still_empty_set = set(still_empty_pages)

    for page_idx, blocks in enumerate(pages_blocks, start=1):
        page_lines: list[str] = [f"## Страница {page_idx}"]
        if page_idx in still_empty_set:
            if ocr_unavailable_msg:
                page_lines.append(
                    "*(текстовый слой на странице отсутствует — возможно, скан; OCR не установлен)*"
                )
            else:
                page_lines.append("*(текст на странице не обнаружен)*")
        else:
            if is_mixed_ocr and page_idx in ocr_pages:
                page_lines.append("*(страница распознана через OCR)*")
            for kind, payload in blocks:
                if kind == "text":
                    page_lines.append(next(it))
                elif kind == "table":
                    new_rows: list[list[str]] = []
                    for row in payload:
                        new_rows.append([next(it) if cell else "" for cell in row])
                    md_tbl = _format_markdown_table(new_rows)
                    if md_tbl:
                        page_lines.append(md_tbl)
        md_parts.append("\n\n".join(page_lines))

    if still_empty_pages and warnings is not None:
        pages_str = ", ".join(str(p) for p in still_empty_pages)
        if ocr_unavailable_msg:
            warnings.append(
                f"На стр. {pages_str} отсутствует текстовый слой, а OCR недоступен (запустите `python install.py`)."
            )
        else:
            warnings.append(
                f"На стр. {pages_str} не удалось обнаружить текст (возможно, пустые страницы или рисунки)."
            )

    return ("\n\n".join(md_parts) + "\n").encode("utf-8")


# ------------------------------------------------------------------ images (OCR -> .md)
def process_image(
    data: bytes,
    transform: BatchTransform,
    *,
    ocr_engine: OcrEngine | None = None,
    status_cb: Callable[[str], None] | None = None,
    warnings: list[str] | None = None,
    meta: dict[str, Any] | None = None,
) -> bytes:
    """Распознаёт текст с изображения/скана (включая многостраничный TIFF) и собирает обезличенный Markdown."""
    try:
        pages = iter_image_pages(data)
    except ValueError as exc:
        raise FormatError(str(exc)) from exc

    if not pages:
        raise FormatError("Изображение не содержит кадров.")

    engine = ocr_engine if ocr_engine is not None else RapidOcrEngine()
    total_pages = len(pages)
    pages_paragraphs: list[list[str]] = []
    empty_pages: list[int] = []
    segments: list[str] = []

    try:
        for page_idx, img in enumerate(pages, start=1):
            if status_cb is not None:
                if total_pages > 1:
                    status_cb(f"Распознавание страницы {page_idx} из {total_pages} (OCR)…")
                else:
                    status_cb("Распознавание текста на изображении (OCR)…")
            raw_text = engine.recognize_image(img)
            paras = _normalize_pdf_text(raw_text)
            if paras:
                segments.extend(paras)
            else:
                empty_pages.append(page_idx)
            pages_paragraphs.append(paras)
    finally:
        for img in pages:
            if hasattr(img, "close"):
                img.close()

    if not segments:
        raise FormatError(
            "На изображении не удалось распознать текст. "
            "Проверьте качество скана/фотографии и читаемость текста."
        )

    if meta is not None:
        meta["ocr_used"] = True

    if status_cb is not None:
        status_cb("Поиск и обезличивание ПДн…")

    transformed = transform(segments)
    if len(transformed) != len(segments):
        raise FormatError("Внутренняя ошибка: число текстовых фрагментов изображения после обработки не совпало.")

    it = iter(transformed)
    if total_pages == 1:
        header_note = (
            "> **Примечание:** исходный документ был отсканированным изображением, "
            "текст получен с помощью оптического распознавания (OCR) и может содержать незначительные опечатки распознавания.\n"
            "> Персональные данные заменены на теги `<PII ... />` с помощью AI Data Protector."
        )
        body = "\n\n".join(next(it) for _ in pages_paragraphs[0])
        return f"{header_note}\n\n{body}\n".encode("utf-8")

    header_note = (
        f"> **Примечание:** исходный документ был отсканированным изображением ({total_pages} стр.), "
        "текст получен с помощью оптического распознавания (OCR) и может содержать незначительные опечатки распознавания.\n"
        "> Персональные данные заменены на теги `<PII ... />` с помощью AI Data Protector."
    )
    md_parts: list[str] = [header_note]
    empty_set = set(empty_pages)
    for page_idx, paras in enumerate(pages_paragraphs, start=1):
        page_lines = [f"## Страница {page_idx}"]
        if page_idx in empty_set:
            page_lines.append("*(текст на странице не обнаружен)*")
        else:
            page_lines.extend(next(it) for _ in paras)
        md_parts.append("\n\n".join(page_lines))

    if empty_pages and warnings is not None:
        pages_str = ", ".join(str(p) for p in empty_pages)
        warnings.append(f"На стр. {pages_str} изображения не удалось обнаружить текст.")

    return ("\n\n".join(md_parts) + "\n").encode("utf-8")


# ------------------------------------------------------------------ dispatch
def process_bytes(
    path: Path,
    data: bytes,
    transform: BatchTransform,
    *,
    ocr_engine: OcrEngine | None = None,
    status_cb: Callable[[str], None] | None = None,
    warnings: list[str] | None = None,
    meta: dict[str, Any] | None = None,
) -> bytes:
    """Выбирает обработчик по расширению файла."""
    ext = path.suffix.lower()
    if ext in (".txt", ".md"):
        return process_plain_text(data, transform)
    if ext == ".csv":
        return process_csv(data, transform)
    if ext == ".json":
        return process_json(data, transform)
    if ext == ".docx":
        return process_docx(data, transform)
    if ext == ".xlsx":
        return process_xlsx(data, transform)
    if ext == ".pdf":
        return process_pdf(
            data,
            transform,
            ocr_engine=ocr_engine,
            status_cb=status_cb,
            warnings=warnings,
            meta=meta,
        )
    if ext in IMAGE_EXTENSIONS:
        return process_image(
            data,
            transform,
            ocr_engine=ocr_engine,
            status_cb=status_cb,
            warnings=warnings,
            meta=meta,
        )
    raise FormatError(
        f"Формат «{ext or '(без расширения)'}» не поддерживается. "
        "Поддерживаются: .txt, .md, .csv, .json, .docx, .xlsx, .pdf и изображения (.png, .jpg, .tiff, .bmp, .webp)."
    )
