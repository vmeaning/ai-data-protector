from __future__ import annotations

from pathlib import Path
from typing import Callable

from pii_protector.engine import AnonymizeStats
from pii_protector.mapping import find_mapping_for
from pii_protector.service import anonymize_file, recover_file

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


def test_full_anonymize_and_auto_recover_cycle(tmp_path: Path):
    src = tmp_path / "letter.txt"
    src.write_text("Уважаемый Иван Петров, добрый день!", encoding="utf-8")

    engine = FakeEngine()
    res = anonymize_file(src, engine)

    assert res.output_path.name == "letter_anonymized.txt"
    assert res.mapping_path.name == "letter_anonymized.txt.mapping"
    assert res.output_path.read_text(encoding="utf-8") == f"Уважаемый {TAG}, добрый день!"
    assert res.stats.entities_found == 1
    assert res.stats.unique_tags == 1

    # Автопоиск mapping для обезличенного файла
    found_map = find_mapping_for(res.output_path)
    assert found_map == res.mapping_path

    # Восстановление
    rec = recover_file(res.output_path, found_map, engine)
    assert rec.output_path.name == "letter_recovered.txt"
    assert rec.output_path.read_text(encoding="utf-8") == "Уважаемый Иван Петров, добрый день!"


def test_recover_renamed_llm_file_with_manual_mapping(tmp_path: Path):
    src = tmp_path / "draft.md"
    src.write_text("Автор: Иван Петров", encoding="utf-8")

    engine = FakeEngine()
    res = anonymize_file(src, engine)

    # Пользователь сохранил ответ LLM под новым именем
    llm_file = tmp_path / "draft_from_llm.md"
    llm_file.write_text(f"Ответ для {TAG}: всё готово.", encoding="utf-8")
    assert find_mapping_for(llm_file) is None

    # Пользователь выбрал «Восстановить» и указал mapping вручную
    rec = recover_file(llm_file, res.mapping_path, engine)
    assert rec.output_path.name == "draft_from_llm_recovered.md"
    assert rec.output_path.read_text(encoding="utf-8") == "Ответ для Иван Петров: всё готово."
