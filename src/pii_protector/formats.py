"""Обработка поддерживаемых форматов документов: txt, md, csv, json, docx, xlsx.

Каждый обработчик извлекает текстовые сегменты документа, передаёт их одним батчем
в функцию преобразования `transform(list[str]) -> list[str]` (чтобы все ID псевдонимов
были согласованы по всему документу) и аккуратно собирает документ обратно.
"""
from __future__ import annotations

import codecs
import csv
import io
import json
import re
import zipfile
from pathlib import Path
from typing import Any, Callable

from lxml import etree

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
    r"^word/(document|header\d+|footer\d+|footnotes|endnotes|comments)\.xml$",
    re.IGNORECASE,
)


def process_docx(data: bytes, transform: BatchTransform) -> bytes:
    """Обработка .docx: абзацы, таблицы, колонтитулы, сноски, комментарии, надписи."""
    with _open_zip(data) as zin:
        infos = zin.infolist()
        raw_parts = {info.filename: zin.read(info.filename) for info in infos}

    parsed_parts: dict[str, etree._Element] = {}
    # Каждый элемент: (part_name, [text_elements], original_joined_text)
    targets: list[tuple[str, list[etree._Element], str]] = []

    for name, content in raw_parts.items():
        if not _DOCX_TEXT_PART_RE.match(name):
            continue
        try:
            root = _parse_xml(content)
        except etree.XMLSyntaxError:
            continue
        parsed_parts[name] = root

        # 1) Обычные абзацы Word (<w:p>) и надписи DrawingML (<a:p>)
        for el in root.iter():
            ns, local = _split_tag(el.tag)
            if ns in W_NS and local == "p":
                for t_nodes in _text_groups(el, W_NS, "t", stop_tag=(W_NS, "p"), breaks={"tab", "ptab", "br", "cr"}):
                    joined = "".join(n.text or "" for n in t_nodes)
                    if joined.strip():
                        targets.append((name, t_nodes, joined))
            elif ns in A_NS and local == "p":
                for t_nodes in _text_groups(el, A_NS, "t", stop_tag=(A_NS, "p"), breaks={"br"}):
                    joined = "".join(n.text or "" for n in t_nodes)
                    if joined.strip():
                        targets.append((name, t_nodes, joined))

    if not targets:
        return data

    texts = [item[2] for item in targets]
    transformed = transform(texts)
    if len(transformed) != len(texts):
        raise FormatError("Внутренняя ошибка: число абзацев DOCX после обработки не совпало.")

    changed_parts: set[str] = set()
    for (part_name, t_nodes, old_text), new_text in zip(targets, transformed, strict=True):
        if new_text == old_text:
            continue
        _set_xml_text(t_nodes[0], new_text)
        for extra in t_nodes[1:]:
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
) -> list[list[etree._Element]]:
    """Собирает группы текстовых узлов внутри *container*, разделённые табами/переносами.

    Не заходит во вложенные контейнеры того же типа (например, абзацы внутри надписей).
    """
    stop_ns, stop_local = stop_tag
    groups: list[list[etree._Element]] = []
    current: list[etree._Element] = []

    def _flush() -> None:
        nonlocal current
        if current:
            groups.append(current)
            current = []

    def _walk(parent: etree._Element) -> None:
        for child in parent:
            c_ns, c_local = _split_tag(child.tag)
            if c_ns in stop_ns and c_local == stop_local:
                continue
            if c_ns in target_ns and c_local in breaks:
                _flush()
                continue
            if c_ns in target_ns and c_local == target_local:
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


# ------------------------------------------------------------------ dispatch
def process_bytes(path: Path, data: bytes, transform: BatchTransform) -> bytes:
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
    raise FormatError(
        f"Формат «{ext or '(без расширения)'}» не поддерживается. "
        "Поддерживаются: .txt, .md, .csv, .json, .docx, .xlsx."
    )
