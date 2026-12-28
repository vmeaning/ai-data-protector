from __future__ import annotations

from pathlib import Path

from pii_protector.custom_rules import (
    CustomReplaceConfig,
    CustomReplaceEngine,
    CustomSetStore,
    format_phrases_text,
    parse_phrases_text,
    restore_custom_tags,
)
from pii_protector.engine import AnonymizeStats, PiiGuardEngine
from pii_protector.service import anonymize_file, recover_file


class _FakeBaseEngine:
    ner_enabled = True

    def __init__(self) -> None:
        self.anonymize_calls: list[list[str]] = []
        self.deanonymize_calls: list[list[str]] = []

    def anonymize_batch(self, texts, progress=None):
        self.anonymize_calls.append(list(texts))
        out = []
        mapping = {}
        count = 0
        tag_person = '<PII type="PERSON" gender="male" id="1" />'
        for t in texts:
            if "Иван Петров" in t:
                count += t.count("Иван Петров")
                t = t.replace("Иван Петров", tag_person)
                mapping[tag_person] = "Иван Петров"
            out.append(t)
        if progress:
            progress(1, 1)
        return out, mapping, AnonymizeStats(count, len(mapping), True)

    def deanonymize_batch(self, texts, mapping, progress=None):
        self.deanonymize_calls.append(list(texts))
        out = []
        for t in texts:
            for k, v in mapping.items():
                t = t.replace(k, v)
            out.append(t)
        if progress:
            progress(1, 1)
        return out


def test_parse_and_format_phrases():
    raw = "  ООО «Ромашка»  \r\n\r\nРомашка\nООО «Ромашка»\n  \n"
    phrases = parse_phrases_text(raw)
    assert phrases == ("ООО «Ромашка»", "Ромашка")
    assert format_phrases_text(phrases) == "ООО «Ромашка»\nРомашка"


def test_only_custom_literal_special_chars_longest_first_and_roundtrip():
    cfg = CustomReplaceConfig(
        phrases=("Ромашка", 'ООО "Ромашка"', "Проект (Альфа)+ [v1.0]"),
        only_custom=True,
        whole_words=True,
        case_sensitive=False,
        normalize_quotes=True,
    )
    engine = CustomReplaceEngine(None, cfg)
    src = [
        "Договор с ООО «Ромашка» по Проекту: Проект (Альфа)+ [v1.0].",
        "В шапке: ООО “РОМАШКА”, бренд Ромашка и слово Ромашка-2.",
    ]
    masked, mapping, stats = engine.anonymize_batch(src)

    assert stats.ner_enabled is False
    assert stats.entities_found == 5
    # Более длинная фраза ООО «Ромашка» заменилась целиком, а не только «Ромашка»
    assert "ООО «Ромашка»" not in masked[0]
    assert "ООО “РОМАШКА”" not in masked[1]
    assert "Проект (Альфа)+ [v1.0]" not in masked[0]
    assert '<PII type="CUSTOM" id="1" />' in masked[0]
    # В маппинге сохранены точные оригинальные написания (включая кавычки и регистр)
    assert "ООО «Ромашка»" in mapping.values()
    assert "ООО “РОМАШКА”" in mapping.values()
    assert "Проект (Альфа)+ [v1.0]" in mapping.values()

    # Обратное восстановление возвращает исходный текст 1-в-1 (с исходными кавычками и регистром)
    restored = engine.deanonymize_batch(masked, mapping)
    assert restored == src


def test_whole_words_and_case_and_quote_flags():
    # whole_words=True не трогает «Мир» внутри «Владимир»
    cfg_ww = CustomReplaceConfig(phrases=("Мир",), only_custom=True, whole_words=True)
    masked, mapping, _ = CustomReplaceEngine(None, cfg_ww).anonymize_batch(["Владимир и Мир"])
    assert "Владимир" in masked[0]
    assert '<PII type="CUSTOM" id="1" />' in masked[0]
    assert mapping == {'<PII type="CUSTOM" id="1" />': "Мир"}

    # whole_words=False заменяет и внутри слова
    cfg_sub = CustomReplaceConfig(phrases=("Мир",), only_custom=True, whole_words=False)
    masked2, _, stats2 = CustomReplaceEngine(None, cfg_sub).anonymize_batch(["Владимир и Мир"])
    assert stats2.entities_found == 2
    assert "Владимир" not in masked2[0]

    # case_sensitive=True не трогает другой регистр
    cfg_cs = CustomReplaceConfig(phrases=("Ромашка",), only_custom=True, case_sensitive=True)
    masked3, _, stats3 = CustomReplaceEngine(None, cfg_cs).anonymize_batch(["РОМАШКА и Ромашка"])
    assert stats3.entities_found == 1
    assert "РОМАШКА" in masked3[0]

    # normalize_quotes=False различает «» и ""
    cfg_nq = CustomReplaceConfig(phrases=('"Ромашка"',), only_custom=True, normalize_quotes=False)
    masked4, _, stats4 = CustomReplaceEngine(None, cfg_nq).anonymize_batch(['«Ромашка» и "Ромашка"'])
    assert stats4.entities_found == 1
    assert "«Ромашка»" in masked4[0]


def test_combined_mode_protects_custom_phrase_from_base_engine_and_roundtrips_file(tmp_path: Path):
    base = _FakeBaseEngine()
    cfg = CustomReplaceConfig(
        phrases=('ООО "Иван Петров Групп"',),
        only_custom=False,
        normalize_quotes=True,
    )
    engine = CustomReplaceEngine(base, cfg)

    src_file = tmp_path / "contract.txt"
    original = "Заказчик: ООО «Иван Петров Групп». Подписант: Иван Петров.\n"
    src_file.write_text(original, encoding="utf-8")

    anon_res = anonymize_file(src_file, engine)
    assert anon_res.mapping_path is not None
    masked_text = anon_res.output_path.read_text(encoding="utf-8")

    # Составная фраза с ФИО внутри стала одним CUSTOM-тегом, а отдельный Иван Петров — PERSON
    assert '<PII type="CUSTOM" id="1" />' in masked_text
    assert '<PII type="PERSON" gender="male" id="1" />' in masked_text
    assert "Иван Петров" not in masked_text
    assert anon_res.stats.entities_found == 2
    assert anon_res.stats.ner_enabled is True
    # В базовый движок не передавался ни исходный текст кастомной фразы, ни сам тег <PII type="CUSTOM".../>
    for chunk in base.anonymize_calls[0]:
        assert "Групп" not in chunk
        assert 'type="CUSTOM"' not in chunk

    rec_res = recover_file(anon_res.output_path, anon_res.mapping_path, engine)
    assert rec_res.output_path.read_text(encoding="utf-8") == original


def test_pii_guard_engine_recovers_custom_only_without_loading_pii_guard(monkeypatch):
    engine = PiiGuardEngine(ner=False)

    def _fail_load():
        raise AssertionError("pii-guard не должен загружаться, если в тексте только CUSTOM-теги")

    monkeypatch.setattr(engine, "_ensure_loaded", _fail_load)
    mapping = {'<PII type="CUSTOM" id="1" />': "ООО «Ромашка»"}
    # Даже если в тексте остался посторонний тег <PII .../>, при пустом base_mapping pii-guard не загружается
    restored = engine.deanonymize_batch(
        ['Компания <PII type="CUSTOM" id="1" /> и <PII type="CUSTOM" id="1"/> (пример: <PII type="OTHER" id="9" />).'],
        mapping,
    )
    assert restored == ['Компания ООО «Ромашка» и ООО «Ромашка» (пример: <PII type="OTHER" id="9" />).']
    assert restore_custom_tags(['<PII type="CUSTOM" id="1"/>'], mapping) == ["ООО «Ромашка»"]


def test_compile_custom_pattern_ignores_empty_phrases_and_no_double_restore():
    from pii_protector.custom_rules import compile_custom_pattern

    assert compile_custom_pattern(CustomReplaceConfig(phrases=("",))) is None
    pat = compile_custom_pattern(CustomReplaceConfig(phrases=("", "Ромашка"), whole_words=True))
    assert pat is not None and pat.search("ООО Ромашка") is not None

    # Оригинал тега 1 содержит строку тега 2 — двойное раскрытие не должно происходить
    base = _FakeBaseEngine()
    engine = CustomReplaceEngine(base, CustomReplaceConfig(phrases=("a",)))
    mapping = {
        '<PII type="CUSTOM" id="1" />': 'пример <PII type="CUSTOM" id="2" />',
        '<PII type="CUSTOM" id="2" />': "СЕКРЕТ",
    }
    restored = engine.deanonymize_batch(['<PII type="CUSTOM" id="1" />'], mapping)
    assert restored == ['пример <PII type="CUSTOM" id="2" />']
    assert base.deanonymize_calls == []


def test_custom_set_store_crud_and_persistence(tmp_path: Path):
    store_path = tmp_path / "profile" / "custom_sets.json"
    store = CustomSetStore(store_path)
    assert store.list_names() == []
    assert store.last_config == CustomReplaceConfig()

    cfg1 = CustomReplaceConfig(
        phrases=("ООО «Ромашка»", "Проект Альфа"),
        only_custom=True,
        whole_words=True,
        case_sensitive=False,
        normalize_quotes=True,
    )
    saved = store.save_set("Клиент Ромашка", cfg1)
    assert saved.active_set_name == "Клиент Ромашка"
    assert store.list_names() == ["Клиент Ромашка"]
    # save_set не перезаписывает last_config до явного set_last_config («Применить»)
    assert store.last_config == CustomReplaceConfig()
    store.set_last_config(saved)

    # Перечитываем с диска
    reloaded = CustomSetStore(store_path)
    assert reloaded.list_names() == ["Клиент Ромашка"]
    assert reloaded.get_set("Клиент Ромашка") == saved
    assert reloaded.last_config == saved

    # Перезапись существующего набора
    cfg2 = CustomReplaceConfig(phrases=("ООО «Ромашка»",), only_custom=False)
    reloaded.save_set("Клиент Ромашка", cfg2)
    assert reloaded.get_set("Клиент Ромашка").phrases == ("ООО «Ромашка»",)
    assert reloaded.get_set("Клиент Ромашка").only_custom is False

    # Удаление набора
    assert reloaded.delete_set("Клиент Ромашка") is True
    assert reloaded.list_names() == []
    assert reloaded.last_config.active_set_name is None

    # Повреждённый JSON не роняет загрузку
    store_path.write_text("{broken json", encoding="utf-8")
    broken = CustomSetStore(store_path)
    assert broken.list_names() == []
