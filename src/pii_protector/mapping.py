"""Работа с файлами маппинга (.mapping) и именованием выходных файлов."""
from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

MAPPING_SUFFIX = ".mapping"
ANONYMIZED_TAG = "_anonymized"
RECOVERED_TAG = "_recovered"

_ANONYMIZED_STEM_RE = re.compile(rf"{re.escape(ANONYMIZED_TAG)}(?: \(\d+\))?$", re.IGNORECASE)
_RECOVERED_STEM_RE = re.compile(rf"{re.escape(RECOVERED_TAG)}(?: \(\d+\))?$", re.IGNORECASE)

IMAGE_EXTENSIONS: tuple[str, ...] = (
    ".png",
    ".jpg",
    ".jpeg",
    ".tif",
    ".tiff",
    ".bmp",
    ".webp",
)

SUPPORTED_EXTENSIONS: tuple[str, ...] = (
    ".txt",
    ".md",
    ".csv",
    ".json",
    ".docx",
    ".xlsx",
    ".pdf",
    *IMAGE_EXTENSIONS,
)

# Форматы, для которых выполняется односторонний экспорт в обезличенный `.md`
# для передачи в LLM (без файла `.mapping` и без обратного восстановления).
EXPORT_TO_MD_EXTENSIONS: frozenset[str] = frozenset({".pdf", *IMAGE_EXTENSIONS})


class MappingError(ValueError):
    """Ошибка чтения или валидации файла .mapping."""


def is_supported_file(path: Path) -> bool:
    """Проверяет, поддерживается ли расширение файла."""
    return path.suffix.lower() in SUPPORTED_EXTENSIONS


def is_image_file(path: Path) -> bool:
    """Возвращает True для поддерживаемых форматов изображений (сканов)."""
    return path.suffix.lower() in IMAGE_EXTENSIONS


def is_export_only_file(path: Path) -> bool:
    """Возвращает True для форматов, которые конвертируются в обезличенный `.md` без `.mapping`."""
    return path.suffix.lower() in EXPORT_TO_MD_EXTENSIONS


def is_anonymized_filename(path: Path) -> bool:
    """Возвращает True, если имя файла имеет суффикс `_anonymized` (или `_anonymized (N)`)."""
    return bool(_ANONYMIZED_STEM_RE.search(path.stem))


def is_recovered_filename(path: Path) -> bool:
    """Возвращает True, если имя файла имеет суффикс `_recovered` (или `_recovered (N)`)."""
    return bool(_RECOVERED_STEM_RE.search(path.stem))


def is_processed_filename(path: Path) -> bool:
    """Возвращает True, если файл уже является результатом обезличивания или восстановления."""
    return is_anonymized_filename(path) or is_recovered_filename(path)


def mapping_path_for(file_path: Path) -> Path:
    """Путь к файлу маппинга для указанного файла: `<имя>.<ext>.mapping`."""
    return file_path.with_name(file_path.name + MAPPING_SUFFIX)


def find_mapping_for(file_path: Path) -> Path | None:
    """Ищет файл маппинга в той же директории, что и выбранный файл."""
    candidate = mapping_path_for(file_path)
    if candidate.is_file():
        return candidate
    return None


def unique_path(path: Path) -> Path:
    """Подбирает свободное имя файла, если *path* уже существует."""
    if not path.exists():
        return path
    for idx in range(2, 10_000):
        candidate = path.with_name(f"{path.stem} ({idx}){path.suffix}")
        if not candidate.exists():
            return candidate
    raise MappingError(f"Не удалось подобрать свободное имя для файла: {path}")


def anonymized_output_path(source: Path) -> Path:
    """Формирует путь для обезличенного файла: `<имя>_anonymized.<ext>`.

    Для форматов одностороннего экспорта (например, `.pdf`) выходной файл
    получает расширение `.md` и создаётся без `.mapping`.
    Для остальных форматов проверяет, что свободны оба имени: и выходной файл, и его `.mapping`.
    """
    export_only = is_export_only_file(source)
    out_suffix = ".md" if export_only else source.suffix
    stem = source.stem
    if not stem.endswith(ANONYMIZED_TAG):
        stem = f"{stem}{ANONYMIZED_TAG}"
    base = source.with_name(f"{stem}{out_suffix}")
    if export_only:
        return unique_path(base)
    if not base.exists() and not mapping_path_for(base).exists():
        return base
    for idx in range(2, 10_000):
        candidate = source.with_name(f"{stem} ({idx}){out_suffix}")
        if not candidate.exists() and not mapping_path_for(candidate).exists():
            return candidate
    raise MappingError(f"Не удалось подобрать свободное имя для файла: {base}")


def recovered_output_path(source: Path) -> Path:
    """Формирует путь для восстановленного файла: `<имя>_recovered.<ext>`.

    Если имя заканчивается на `_anonymized`, суффикс заменяется на `_recovered`,
    чтобы не плодить имена вроде `doc_anonymized_recovered.docx`.
    """
    stem = source.stem
    if stem.endswith(ANONYMIZED_TAG):
        stem = stem[: -len(ANONYMIZED_TAG)]
    if not stem:
        stem = source.stem
    return unique_path(source.with_name(f"{stem}{RECOVERED_TAG}{source.suffix}"))


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".mapping")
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


def save_mapping(
    path: Path,
    mapping: dict[str, str],
    *,
    source_file: str,
    anonymized_file: str,
    ner_enabled: bool,
) -> None:
    """Сохраняет словарь соответствий в JSON-формате атомарно."""
    payload = {
        "version": 1,
        "mode": "pseudonymize",
        "source_file": source_file,
        "anonymized_file": anonymized_file,
        "ner_enabled": ner_enabled,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mapping": dict(mapping),
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_text(path, text)


def load_mapping(path: Path) -> dict[str, str]:
    """Загружает словарь соответствий `{tag: original}` из файла `.mapping`.

    Поддерживает как структурированный формат утилиты (`{"mapping": {...}}`),
    так и плоский JSON-словарь `{tag: original}` напрямую из `pii-guard`.
    """
    if not path.is_file():
        raise MappingError(f"Файл маппинга не найден: {path}")
    try:
        raw = path.read_text(encoding="utf-8-sig")
        data = json.loads(raw)
    except UnicodeDecodeError as exc:
        raise MappingError(f"Файл маппинга не в кодировке UTF-8: {path.name}") from exc
    except json.JSONDecodeError as exc:
        raise MappingError(f"Повреждённый JSON в файле маппинга {path.name}: {exc.msg}") from exc

    if not isinstance(data, dict):
        raise MappingError(f"Ожидался JSON-объект в файле маппинга: {path.name}")

    if "mapping" in data and isinstance(data["mapping"], dict):
        mapping = data["mapping"]
    else:
        mapping = data

    result: dict[str, str] = {}
    for k, v in mapping.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise MappingError(
                f"Некорректная запись в файле маппинга {path.name}: ключи и значения должны быть строками"
            )
        result[k] = v
    return result
