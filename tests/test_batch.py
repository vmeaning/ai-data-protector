from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable

import pytest

from pii_protector.engine import AnonymizeStats
from pii_protector.mapping import is_anonymized_filename, is_processed_filename, is_recovered_filename
from pii_protector.service import (
    anonymize_batch_files,
    collect_folder_files,
    filter_batch_files,
    recover_batch_files,
)

TAG = '<PII type="PERSON" gender="male" id="1" />'


class FakeEngine:
    ner_enabled = True

    def anonymize_batch(
        self,
        texts: list[str],
        progress: Callable[[int, int], None] | None = None,
    ):
        mapping: dict[str, str] = {}
        found = 0
        out = []
        for t in texts:
            if "Иван Петров" in t:
                found += t.count("Иван Петров")
                mapping[TAG] = "Иван Петров"
                t = t.replace("Иван Петров", TAG)
            out.append(t)
        if progress:
            progress(1, 1)
        return out, mapping, AnonymizeStats(entities_found=found, unique_tags=len(mapping), ner_enabled=True)

    def deanonymize_batch(
        self,
        texts: list[str],
        mapping: dict[str, str],
        progress: Callable[[int, int], None] | None = None,
    ):
        out = []
        for t in texts:
            for k, v in mapping.items():
                t = t.replace(k, v)
            out.append(t)
        if progress:
            progress(1, 1)
        return out


def test_processed_filename_detection():
    assert is_anonymized_filename(Path("doc_anonymized.docx"))
    assert is_anonymized_filename(Path("doc_anonymized (2).md"))
    assert is_anonymized_filename(Path("DOC_ANONYMIZED.TXT"))
    assert not is_anonymized_filename(Path("doc_anonymized_draft.txt"))

    assert is_recovered_filename(Path("doc_recovered.docx"))
    assert is_recovered_filename(Path("doc_recovered (15).txt"))
    assert not is_recovered_filename(Path("doc.txt"))

    assert is_processed_filename(Path("a_anonymized.txt"))
    assert is_processed_filename(Path("a_recovered (3).xlsx"))
    assert not is_processed_filename(Path("contract.docx"))


def test_collect_folder_files_recursion_and_depth(tmp_path: Path):
    # depth 0
    (tmp_path / "root.txt").write_text("root", encoding="utf-8")
    (tmp_path / "ignore.exe").write_bytes(b"bin")
    # depth 1
    d1 = tmp_path / "sub1"
    d1.mkdir()
    (d1 / "level1.md").write_text("l1", encoding="utf-8")
    # depth 2
    d2 = d1 / "sub2"
    d2.mkdir()
    (d2 / "level2.txt").write_text("l2", encoding="utf-8")
    # depth 3
    d3 = d2 / "sub3"
    d3.mkdir()
    (d3 / "level3.txt").write_text("l3", encoding="utf-8")

    non_rec = collect_folder_files(tmp_path, recursive=False, max_depth=5)
    assert [p.name for p in non_rec] == ["root.txt"]

    depth1 = collect_folder_files(tmp_path, recursive=True, max_depth=1)
    assert [p.name for p in depth1] == ["root.txt", "level1.md"]

    depth2 = collect_folder_files(tmp_path, recursive=True, max_depth=2)
    assert [p.name for p in depth2] == ["root.txt", "level1.md", "level2.txt"]

    with pytest.raises(ValueError):
        collect_folder_files(tmp_path, recursive=True, max_depth=-1)


def test_filter_batch_files_anonymize_and_recover(tmp_path: Path):
    f_raw = tmp_path / "doc.txt"
    f_raw.write_text("hello", encoding="utf-8")
    f_anon = tmp_path / "doc_anonymized.txt"
    f_anon.write_text("anon", encoding="utf-8")
    (tmp_path / "doc_anonymized.txt.mapping").write_text("{}", encoding="utf-8")
    f_rec = tmp_path / "doc_recovered.txt"
    f_rec.write_text("rec", encoding="utf-8")
    f_pdf = tmp_path / "scan.pdf"
    f_pdf.write_bytes(b"%PDF-1.4")
    f_bad = tmp_path / "archive.zip"
    f_bad.write_bytes(b"PK")

    all_files = [f_raw, f_anon, f_rec, f_pdf, f_bad, f_raw]

    anon_ready, anon_skipped = filter_batch_files(all_files, action="anonymize")
    assert anon_ready == [f_raw, f_pdf]
    assert {p.name for p, _ in anon_skipped} == {"doc_anonymized.txt", "doc_recovered.txt", "archive.zip"}

    rec_ready, rec_skipped = filter_batch_files(all_files, action="recover")
    assert rec_ready == [f_anon]
    assert {p.name for p, _ in rec_skipped} == {"doc.txt", "doc_recovered.txt", "scan.pdf", "archive.zip"}


def test_batch_anonymize_and_recover_cycle_with_error_and_cancel(tmp_path: Path):
    f1 = tmp_path / "a.txt"
    f1.write_text("Привет, Иван Петров!", encoding="utf-8")
    f2 = tmp_path / "b.json"
    f2.write_text("{broken json", encoding="utf-8")  # вызовет FormatError
    f3 = tmp_path / "c.txt"
    f3.write_text("Второй документ Иван Петров", encoding="utf-8")

    engine = FakeEngine()
    progress_calls: list[tuple[int, int, str]] = []

    res = anonymize_batch_files(
        [f1, f2, f3],
        engine,
        file_progress=lambda i, n, p: progress_calls.append((i, n, p.name)),
    )
    assert not res.cancelled
    assert len(res.succeeded) == 2
    assert len(res.errors) == 1
    assert res.errors[0][0] == f2
    assert progress_calls == [(1, 3, "a.txt"), (2, 3, "b.json"), (3, 3, "c.txt")]

    # Повторный запуск на папке должен пропустить уже обезличенные файлы
    folder_files = collect_folder_files(tmp_path)
    rec_res = recover_batch_files(folder_files, engine)
    assert len(rec_res.succeeded) == 2
    assert not rec_res.errors
    assert (tmp_path / "a_recovered.txt").read_text(encoding="utf-8") == "Привет, Иван Петров!"
    assert (tmp_path / "c_recovered.txt").read_text(encoding="utf-8") == "Второй документ Иван Петров"

    # Проверка отмены
    cancel = threading.Event()
    d1 = tmp_path / "d1.txt"
    d2 = tmp_path / "d2.txt"
    d1.write_text("Иван Петров 1", encoding="utf-8")
    d2.write_text("Иван Петров 2", encoding="utf-8")

    def _cancel_after_first(_res):
        cancel.set()

    cancel_res = anonymize_batch_files(
        [d1, d2],
        engine,
        cancel_event=cancel,
        on_item_done=_cancel_after_first,
    )
    assert cancel_res.cancelled
    assert len(cancel_res.succeeded) == 1
    assert not (tmp_path / "d2_anonymized.txt").exists()
