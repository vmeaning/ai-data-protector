from __future__ import annotations

import json
from pathlib import Path

import pytest

from pii_protector.mapping import (
    MappingError,
    anonymized_output_path,
    find_mapping_for,
    is_export_only_file,
    is_image_file,
    is_supported_file,
    load_mapping,
    mapping_path_for,
    recovered_output_path,
    save_mapping,
)


def test_supported_extensions():
    for ext in (
        ".txt",
        ".md",
        ".csv",
        ".json",
        ".docx",
        ".xlsx",
        ".pdf",
        ".png",
        ".jpg",
        ".jpeg",
        ".tif",
        ".tiff",
        ".bmp",
        ".webp",
        ".DOCX",
        ".TxT",
        ".PDF",
        ".PNG",
        ".JpG",
    ):
        assert is_supported_file(Path(f"file{ext}"))
    for ext in (".doc", ".xls", ".mapping", ".gif", ".svg", ""):
        assert not is_supported_file(Path(f"file{ext}"))


def test_export_only_pdf_and_image_output_path(tmp_path: Path):
    pdf = tmp_path / "report.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    assert is_export_only_file(pdf)
    assert not is_image_file(pdf)
    assert not is_export_only_file(tmp_path / "report.docx")

    out1 = anonymized_output_path(pdf)
    assert out1.name == "report_anonymized.md"

    out1.write_text("md", encoding="utf-8")
    out2 = anonymized_output_path(pdf)
    assert out2.name == "report_anonymized (2).md"

    img = tmp_path / "scan.jpg"
    img.write_bytes(b"\xff\xd8\xff")
    assert is_image_file(img)
    assert is_export_only_file(img)
    assert anonymized_output_path(img).name == "scan_anonymized.md"


def test_mapping_path_and_discovery(tmp_path: Path):
    doc = tmp_path / "contract.docx"
    doc.write_text("x", encoding="utf-8")
    assert find_mapping_for(doc) is None

    mp = mapping_path_for(doc)
    assert mp.name == "contract.docx.mapping"
    mp.write_text("{}", encoding="utf-8")
    assert find_mapping_for(doc) == mp


def test_anonymized_output_path_avoids_file_and_mapping_collision(tmp_path: Path):
    src = tmp_path / "report.docx"
    src.write_bytes(b"orig")

    out1 = anonymized_output_path(src)
    assert out1.name == "report_anonymized.docx"

    # Если остался только .mapping без файла — всё равно не затираем его
    mapping_path_for(out1).write_text("{}", encoding="utf-8")
    out2 = anonymized_output_path(src)
    assert out2.name == "report_anonymized (2).docx"


def test_recovered_output_path_strips_anonymized_suffix(tmp_path: Path):
    p1 = tmp_path / "report_anonymized.docx"
    assert recovered_output_path(p1).name == "report_recovered.docx"

    p2 = tmp_path / "llm_answer.md"
    assert recovered_output_path(p2).name == "llm_answer_recovered.md"

    # Повторное восстановление не затирает предыдущий результат
    (tmp_path / "report_recovered.docx").write_bytes(b"1")
    assert recovered_output_path(p1).name == "report_recovered (2).docx"


def test_save_and_load_structured_and_flat_mapping(tmp_path: Path):
    mp = tmp_path / "a.txt.mapping"
    original = {
        '<PII type="PERSON" gender="male" id="1" />': "Иван Петров",
        '<PII type="INN" id="1" />': "7707083893",
    }
    save_mapping(
        mp,
        original,
        source_file="a.txt",
        anonymized_file="a_anonymized.txt",
        ner_enabled=True,
    )
    loaded = load_mapping(mp)
    assert loaded == original

    # Плоский формат (прямой экспорт из pii-guard)
    flat_mp = tmp_path / "flat.mapping"
    flat_mp.write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")
    assert load_mapping(flat_mp) == original


def test_load_mapping_errors(tmp_path: Path):
    with pytest.raises(MappingError):
        load_mapping(tmp_path / "missing.mapping")

    bad_json = tmp_path / "bad.mapping"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(MappingError):
        load_mapping(bad_json)

    bad_types = tmp_path / "types.mapping"
    bad_types.write_text(json.dumps({"mapping": {"a": 123}}), encoding="utf-8")
    with pytest.raises(MappingError):
        load_mapping(bad_types)
