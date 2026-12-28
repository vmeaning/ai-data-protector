"""Пользовательские статичные замены («Свои замены») и хранение наборов на диске."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .engine import AnonymizeStats, PiiEngine

DOUBLE_QUOTES = "\"«»“”„‟"
SINGLE_QUOTES = "'‘’‚‛"

_DOUBLE_QUOTE_CLASS = f"[{re.escape(DOUBLE_QUOTES)}]"
_SINGLE_QUOTE_CLASS = f"[{re.escape(SINGLE_QUOTES)}]"
_CUSTOM_TAG_RE = re.compile(
    r'<\s*PII\s+type\s*=\s*"CUSTOM"\s+id\s*=\s*"(\d+)"\s*/?>',
    re.IGNORECASE,
)


def is_custom_tag(tag: str) -> bool:
    """Возвращает True, если ключ маппинга является тегом «Своих замен»."""
    return bool(_CUSTOM_TAG_RE.fullmatch(tag.strip()))


def parse_phrases_text(raw_text: str) -> tuple[str, ...]:
    """Разбирает многострочный текст (по одной фразе в строке), убирая пустые строки и дубликаты."""
    result: list[str] = []
    seen: set[str] = set()
    for line in raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        cleaned = line.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        result.append(cleaned)
    return tuple(result)


def format_phrases_text(phrases: tuple[str, ...] | list[str]) -> str:
    """Форматирует список фраз обратно в многострочный текст для GUI."""
    return "\n".join(phrases)


@dataclass(frozen=True)
class CustomReplaceConfig:
    """Настройки пользовательских замен («Свои замены»)."""

    phrases: tuple[str, ...] = ()
    only_custom: bool = False
    whole_words: bool = True
    case_sensitive: bool = False
    normalize_quotes: bool = True
    active_set_name: str | None = None

    @property
    def has_phrases(self) -> bool:
        return bool(self.phrases)

    def to_dict(self, *, include_set_name: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "phrases": list(self.phrases),
            "only_custom": bool(self.only_custom),
            "whole_words": bool(self.whole_words),
            "case_sensitive": bool(self.case_sensitive),
            "normalize_quotes": bool(self.normalize_quotes),
        }
        if include_set_name:
            data["active_set_name"] = self.active_set_name
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, set_name: str | None = None) -> CustomReplaceConfig:
        raw_phrases = data.get("phrases")
        phrases_list: list[str] = []
        seen: set[str] = set()
        if isinstance(raw_phrases, list):
            for item in raw_phrases:
                if isinstance(item, str):
                    cleaned = item.strip()
                    if cleaned and cleaned not in seen:
                        seen.add(cleaned)
                        phrases_list.append(cleaned)
        active_name = set_name
        if active_name is None:
            raw_name = data.get("active_set_name")
            if isinstance(raw_name, str) and raw_name.strip():
                active_name = raw_name.strip()
        return cls(
            phrases=tuple(phrases_list),
            only_custom=bool(data.get("only_custom", False)),
            whole_words=bool(data.get("whole_words", True)),
            case_sensitive=bool(data.get("case_sensitive", False)),
            normalize_quotes=bool(data.get("normalize_quotes", True)),
            active_set_name=active_name,
        )


def _phrase_to_regex(phrase: str, *, whole_words: bool, normalize_quotes: bool) -> str:
    """Преобразует буквальную фразу в безопасный regex без спецэффектов от спецсимволов."""
    parts: list[str] = []
    for ch in phrase:
        if normalize_quotes and ch in DOUBLE_QUOTES:
            parts.append(_DOUBLE_QUOTE_CLASS)
        elif normalize_quotes and ch in SINGLE_QUOTES:
            parts.append(_SINGLE_QUOTE_CLASS)
        else:
            parts.append(re.escape(ch))
    body = "".join(parts)
    if whole_words:
        if phrase[0].isalnum() or phrase[0] == "_":
            body = rf"(?<!\w){body}"
        if phrase[-1].isalnum() or phrase[-1] == "_":
            body = rf"{body}(?!\w)"
    return body


def compile_custom_pattern(config: CustomReplaceConfig) -> re.Pattern[str] | None:
    """Компилирует все фразы из *config* в один regex (от длинных к коротким)."""
    phrases = [p for p in config.phrases if p]
    if not phrases:
        return None
    ordered = sorted(phrases, key=len, reverse=True)
    branches = [
        _phrase_to_regex(
            phrase,
            whole_words=config.whole_words,
            normalize_quotes=config.normalize_quotes,
        )
        for phrase in ordered
    ]
    flags = 0 if config.case_sensitive else re.IGNORECASE
    return re.compile("|".join(branches), flags)


def restore_custom_tags(texts: list[str], mapping: dict[str, str]) -> list[str]:
    """Точно восстанавливает все теги `<PII type="CUSTOM" id="..." />` по словарю *mapping*."""
    if not texts or not mapping:
        return list(texts)

    id_to_original: dict[str, str] = {}
    for tag, original in mapping.items():
        m = _CUSTOM_TAG_RE.fullmatch(tag.strip())
        if m:
            id_to_original[m.group(1)] = original
    if not id_to_original:
        return list(texts)

    def _replace(match: re.Match[str]) -> str:
        original = id_to_original.get(match.group(1))
        return original if original is not None else match.group(0)

    return [
        _CUSTOM_TAG_RE.sub(_replace, text) if text else text
        for text in texts
    ]


class CustomReplaceEngine:
    """Обёртка над `PiiEngine`, добавляющая пользовательские статичные замены («Свои замены»).

    - В режиме `only_custom=True` работает полностью автономно, не загружая `pii-guard`.
    - В комбинированном режиме сначала выделяет совпадения пользовательских фраз,
      передаёт в базовый `PiiEngine` только нетронутые фрагменты (чтобы `pii-guard`
      не разрезал пользовательские фразы и не портил теги `<PII type="CUSTOM" ... />`),
      а затем собирает текст обратно и объединяет словари `mapping`.
    """

    def __init__(
        self,
        base_engine: PiiEngine | None,
        config: CustomReplaceConfig,
    ) -> None:
        self._base_engine = base_engine
        self._config = config
        self._pattern = compile_custom_pattern(config)

    @property
    def ner_enabled(self) -> bool:
        if self._config.only_custom or self._base_engine is None:
            return False
        return bool(self._base_engine.ner_enabled)

    def anonymize_batch(
        self,
        texts: list[str],
        progress: Callable[[int, int], None] | None = None,
    ) -> tuple[list[str], dict[str, str], AnonymizeStats]:
        if not texts:
            return [], {}, AnonymizeStats(0, 0, self.ner_enabled)

        # Режим «только свои замены» — без вызова pii-guard
        if self._config.only_custom:
            if self._pattern is None:
                if progress is not None:
                    progress(1, 1)
                return list(texts), {}, AnonymizeStats(0, 0, False)

            value_to_tag: dict[str, str] = {}
            tag_to_value: dict[str, str] = {}
            entities_found = 0
            out: list[str] = []
            total = len(texts)

            def _replace(match: re.Match[str]) -> str:
                nonlocal entities_found
                matched = match.group(0)
                entities_found += 1
                tag = value_to_tag.get(matched)
                if tag is None:
                    tag = f'<PII type="CUSTOM" id="{len(value_to_tag) + 1}" />'
                    value_to_tag[matched] = tag
                    tag_to_value[tag] = matched
                return tag

            step = max(32, total // 100)
            for idx, text in enumerate(texts, start=1):
                out.append(self._pattern.sub(_replace, text) if text else text)
                if progress is not None and (idx % step == 0 or idx == total):
                    progress(idx, total)

            stats = AnonymizeStats(
                entities_found=entities_found,
                unique_tags=len(tag_to_value),
                ner_enabled=False,
            )
            return out, tag_to_value, stats

        # Комбинированный режим: если пользовательских фраз нет, делегируем напрямую
        if self._pattern is None:
            if self._base_engine is None:
                return list(texts), {}, AnonymizeStats(0, 0, False)
            return self._base_engine.anonymize_batch(texts, progress=progress)

        if self._base_engine is None:
            raise RuntimeError("Базовый движок pii-guard не передан для комбинированного режима.")

        # Разбиваем каждый сегмент на части: (is_custom_tag, text_or_tag)
        # Обычные куски собираем в один общий список и отправляем в pii-guard единым батчем.
        value_to_tag: dict[str, str] = {}
        custom_mapping: dict[str, str] = {}
        custom_entities = 0

        segment_tokens: list[list[tuple[bool, str | int]]] = []
        plain_chunks: list[str] = []

        for text in texts:
            if not text:
                segment_tokens.append([])
                continue
            tokens: list[tuple[bool, str | int]] = []
            pos = 0
            for match in self._pattern.finditer(text):
                if match.start() > pos:
                    plain_idx = len(plain_chunks)
                    plain_chunks.append(text[pos : match.start()])
                    tokens.append((False, plain_idx))
                matched = match.group(0)
                custom_entities += 1
                tag = value_to_tag.get(matched)
                if tag is None:
                    tag = f'<PII type="CUSTOM" id="{len(value_to_tag) + 1}" />'
                    value_to_tag[matched] = tag
                    custom_mapping[tag] = matched
                tokens.append((True, tag))
                pos = match.end()
            if pos < len(text):
                plain_idx = len(plain_chunks)
                plain_chunks.append(text[pos:])
                tokens.append((False, plain_idx))
            segment_tokens.append(tokens)

        if plain_chunks:
            base_out, base_mapping, base_stats = self._base_engine.anonymize_batch(
                plain_chunks, progress=progress
            )
        else:
            base_out = []
            base_mapping = {}
            base_stats = AnonymizeStats(0, 0, bool(self._base_engine.ner_enabled))
            if progress is not None:
                progress(1, 1)

        reconstructed: list[str] = []
        for tokens in segment_tokens:
            if not tokens:
                reconstructed.append("")
                continue
            parts = [
                str(val) if is_custom else base_out[int(val)]
                for is_custom, val in tokens
            ]
            reconstructed.append("".join(parts))

        merged_mapping = dict(base_mapping)
        merged_mapping.update(custom_mapping)
        stats = AnonymizeStats(
            entities_found=base_stats.entities_found + custom_entities,
            unique_tags=len(merged_mapping),
            ner_enabled=base_stats.ner_enabled,
        )
        return reconstructed, merged_mapping, stats

    def deanonymize_batch(
        self,
        texts: list[str],
        mapping: dict[str, str],
        progress: Callable[[int, int], None] | None = None,
    ) -> list[str]:
        restored = restore_custom_tags(texts, mapping)
        base_mapping = {k: v for k, v in mapping.items() if not is_custom_tag(k)}
        if self._base_engine is None or not base_mapping:
            if progress is not None:
                progress(1, 1)
            return restored
        return self._base_engine.deanonymize_batch(restored, base_mapping, progress=progress)


# ------------------------------------------------------------------ persistence
def default_sets_path() -> Path:
    """Возвращает путь к JSON-файлу с сохранёнными наборами «Своих замен» в профиле пользователя."""
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "ai-data-protector" / "custom_sets.json"
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    if xdg_config:
        return Path(xdg_config) / "ai-data-protector" / "custom_sets.json"
    return Path.home() / ".config" / "ai-data-protector" / "custom_sets.json"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class CustomSetStore:
    """Хранилище именованных наборов «Своих замен» и последней конфигурации."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_sets_path()
        self._sets: dict[str, CustomReplaceConfig] = {}
        self._last_config: CustomReplaceConfig = CustomReplaceConfig()
        self.load()

    def load(self) -> None:
        self._sets = {}
        self._last_config = CustomReplaceConfig()
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return

        raw_sets = raw.get("sets")
        if isinstance(raw_sets, dict):
            for name, entry in raw_sets.items():
                if isinstance(name, str) and name.strip() and isinstance(entry, dict):
                    clean_name = name.strip()
                    self._sets[clean_name] = CustomReplaceConfig.from_dict(entry, set_name=clean_name)

        raw_last = raw.get("last_config")
        if isinstance(raw_last, dict):
            self._last_config = CustomReplaceConfig.from_dict(raw_last)

    def _persist(self) -> None:
        payload = {
            "version": 1,
            "sets": {
                name: cfg.to_dict(include_set_name=False)
                for name, cfg in sorted(self._sets.items(), key=lambda kv: kv[0].lower())
            },
            "last_config": self._last_config.to_dict(include_set_name=True),
        }
        _atomic_write_json(self.path, payload)

    def list_names(self) -> list[str]:
        return sorted(self._sets.keys(), key=str.lower)

    def get_set(self, name: str) -> CustomReplaceConfig | None:
        return self._sets.get(name)

    def save_set(self, name: str, config: CustomReplaceConfig) -> CustomReplaceConfig:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Имя набора не может быть пустым.")
        saved = CustomReplaceConfig(
            phrases=config.phrases,
            only_custom=config.only_custom,
            whole_words=config.whole_words,
            case_sensitive=config.case_sensitive,
            normalize_quotes=config.normalize_quotes,
            active_set_name=clean_name,
        )
        self._sets[clean_name] = saved
        self._persist()
        return saved

    def delete_set(self, name: str) -> bool:
        if name not in self._sets:
            return False
        del self._sets[name]
        if self._last_config.active_set_name == name:
            self._last_config = CustomReplaceConfig(
                phrases=self._last_config.phrases,
                only_custom=self._last_config.only_custom,
                whole_words=self._last_config.whole_words,
                case_sensitive=self._last_config.case_sensitive,
                normalize_quotes=self._last_config.normalize_quotes,
                active_set_name=None,
            )
        self._persist()
        return True

    @property
    def last_config(self) -> CustomReplaceConfig:
        return self._last_config

    def set_last_config(self, config: CustomReplaceConfig) -> None:
        self._last_config = config
        self._persist()
