"""Обёртка над библиотекой redmadrobot-rnd/pii-guard (режим pseudonymize)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Protocol

# Ограничение на один чанк текста, чтобы не упираться в лимиты pii-guard
# (PII_GUARD_MAX_TEXT_CHARS) и не тормозить на сверхдлинных абзацах.
DEFAULT_MAX_CHUNK_CHARS = 6000
DEFAULT_BATCH_SIZE = 32

_PII_TAG_HINT_RE = re.compile(r"<\s*pii\b", re.IGNORECASE)


class EngineUnavailableError(RuntimeError):
    """Библиотека pii-guard или её модели не установлены."""


@dataclass(frozen=True)
class AnonymizeStats:
    entities_found: int
    unique_tags: int
    ner_enabled: bool


class PiiEngine(Protocol):
    """Интерфейс движка обезличивания/восстановления (удобен для тестов)."""

    @property
    def ner_enabled(self) -> bool: ...

    def anonymize_batch(
        self,
        texts: list[str],
        progress: Callable[[int, int], None] | None = None,
    ) -> tuple[list[str], dict[str, str], AnonymizeStats]: ...

    def deanonymize_batch(
        self,
        texts: list[str],
        mapping: dict[str, str],
        progress: Callable[[int, int], None] | None = None,
    ) -> list[str]: ...


def _split_long_text(text: str, max_chars: int) -> list[str]:
    """Разбивает слишком длинный текст на куски по границам строк/пробелов."""
    if len(text) <= max_chars:
        return [text]

    chunks: list[str] = []
    start = 0
    length = len(text)
    while start < length:
        end = min(start + max_chars, length)
        if end < length:
            split_at = text.rfind("\n", start, end)
            if split_at <= start:
                split_at = text.rfind(" ", start, end)
            if split_at > start:
                end = split_at + 1
        chunks.append(text[start:end])
        start = end
    return chunks


class PiiGuardEngine:
    """Ленивая обёртка над `pii_guard.Anonymizer` в режиме `pseudonymize`."""

    def __init__(
        self,
        *,
        ner: bool | None = None,
        max_chunk_chars: int = DEFAULT_MAX_CHUNK_CHARS,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> None:
        self._ner_requested = ner
        self._max_chunk_chars = max_chunk_chars
        self._batch_size = max(1, batch_size)
        self._anonymizer = None

    def _ensure_loaded(self):
        if self._anonymizer is not None:
            return self._anonymizer
        try:
            from pii_guard import Anonymizer
        except ImportError as exc:
            raise EngineUnavailableError(
                "Библиотека pii-guard не установлена в текущем окружении. "
                "Запустите `python install.py` для настройки окружения."
            ) from exc

        try:
            self._anonymizer = Anonymizer(ner=self._ner_requested)
        except ImportError as exc:
            raise EngineUnavailableError(
                f"Не хватает зависимостей для выбранного режима pii-guard ({exc}). "
                "Если не установлен PyTorch/transformers, снимите галочку NER-модели "
                "или выполните `python install.py`."
            ) from exc
        except OSError as exc:
            # Часто это отсутствие spaCy-модели ru_core_news_sm
            raise EngineUnavailableError(
                f"Не удалось инициализировать pii-guard ({exc}). "
                "Проверьте, установлена ли модель spaCy `ru_core_news_sm` через `python install.py`."
            ) from exc
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ == "ModelUnavailableError":
                raise EngineUnavailableError(
                    f"Не удалось загрузить NER-модель pii-guard ({exc}). "
                    "Проверьте доступ к HuggingFace или переключитесь на режим «Только правила»."
                ) from exc
            raise EngineUnavailableError(
                f"Ошибка инициализации pii-guard: {exc}"
            ) from exc
        return self._anonymizer

    @property
    def is_loaded(self) -> bool:
        return self._anonymizer is not None

    @property
    def ner_enabled(self) -> bool:
        if self._anonymizer is None:
            return False
        return bool(self._anonymizer.ner_enabled)

    def anonymize_batch(
        self,
        texts: list[str],
        progress: Callable[[int, int], None] | None = None,
    ) -> tuple[list[str], dict[str, str], AnonymizeStats]:
        anon = self._ensure_loaded()
        if not texts:
            return [], {}, AnonymizeStats(0, 0, bool(anon.ner_enabled))

        # Раскладываем непустые тексты на чанки, сохраняя привязку к исходным индексам
        flat_chunks: list[str] = []
        segment_slices: list[tuple[int, int] | None] = []
        for text in texts:
            if not text or not text.strip():
                segment_slices.append(None)
                continue
            parts = _split_long_text(text, self._max_chunk_chars)
            start_idx = len(flat_chunks)
            flat_chunks.extend(parts)
            segment_slices.append((start_idx, len(flat_chunks)))

        if not flat_chunks:
            return list(texts), {}, AnonymizeStats(0, 0, bool(anon.ner_enabled))

        out_chunks: list[str] = []
        merged_mapping: dict[str, str] = {}
        entities_found = 0
        state = None
        total = len(flat_chunks)

        for offset in range(0, total, self._batch_size):
            batch = flat_chunks[offset : offset + self._batch_size]
            res = anon.anonymize(batch, mode="pseudonymize", state=state)
            out_chunks.extend(res.texts)
            merged_mapping.update(res.mapping)
            entities_found += sum(len(e) for e in res.entities)
            state = res.state
            if progress is not None:
                progress(min(offset + len(batch), total), total)

        reconstructed: list[str] = []
        for orig, sl in zip(texts, segment_slices, strict=True):
            if sl is None:
                reconstructed.append(orig)
            else:
                reconstructed.append("".join(out_chunks[sl[0] : sl[1]]))

        stats = AnonymizeStats(
            entities_found=entities_found,
            unique_tags=len(merged_mapping),
            ner_enabled=bool(anon.ner_enabled),
        )
        return reconstructed, merged_mapping, stats

    def deanonymize_batch(
        self,
        texts: list[str],
        mapping: dict[str, str],
        progress: Callable[[int, int], None] | None = None,
    ) -> list[str]:
        if not texts:
            return []

        from .custom_rules import is_custom_tag, restore_custom_tags

        # Сначала точно восстанавливаем теги «Своих замен» (<PII type="CUSTOM" ... />).
        # Если после этого тегов <PII .../> не осталось, pii-guard вообще не загружается.
        result = restore_custom_tags(texts, mapping)

        base_mapping = {k: v for k, v in mapping.items() if not is_custom_tag(k)}
        if not base_mapping:
            if progress is not None:
                progress(1, 1)
            return result

        # Пропускаем фрагменты, в которых точно нет оставшихся тегов <PII .../>
        target_indices: list[int] = [
            i for i, t in enumerate(result) if t and _PII_TAG_HINT_RE.search(t)
        ]
        if not target_indices:
            if progress is not None:
                progress(1, 1)
            return result

        anon = self._ensure_loaded()
        total = len(target_indices)
        for offset in range(0, total, self._batch_size):
            batch_indices = target_indices[offset : offset + self._batch_size]
            batch_texts = [result[i] for i in batch_indices]
            restored = anon.deanonymize(batch_texts, base_mapping)
            for idx, new_text in zip(batch_indices, restored, strict=True):
                result[idx] = new_text
            if progress is not None:
                progress(min(offset + len(batch_indices), total), total)

        return result
