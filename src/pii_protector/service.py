"""Высокоуровневые операции обезличивания и восстановления файлов."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .engine import AnonymizeStats, PiiEngine
from .formats import FormatError, process_bytes
from .mapping import (
    anonymized_output_path,
    is_export_only_file,
    load_mapping,
    mapping_path_for,
    recovered_output_path,
    save_mapping,
)
from .ocr import OcrEngine


@dataclass(frozen=True)
class AnonymizeFileResult:
    source_path: Path
    output_path: Path
    mapping_path: Path | None
    stats: AnonymizeStats
    warnings: tuple[str, ...] = ()
    ocr_used: bool = False


@dataclass(frozen=True)
class RecoverFileResult:
    source_path: Path
    mapping_path: Path
    output_path: Path
    mapping_entries: int


def anonymize_file(
    source_path: Path,
    engine: PiiEngine,
    *,
    ocr_engine: OcrEngine | None = None,
    progress: Callable[[int, int], None] | None = None,
    status_cb: Callable[[str], None] | None = None,
) -> AnonymizeFileResult:
    """Обезличивает файл в режиме `pseudonymize`.

    Для обычных форматов сохраняет рядом `.mapping`.
    Для форматов одностороннего экспорта (`.pdf`, изображения-сканы) сохраняет
    обезличенный `.md` для передачи в LLM без файла `.mapping`.
    """
    source = Path(source_path)
    if not source.is_file():
        raise FileNotFoundError(f"Файл не найден: {source}")

    raw = source.read_bytes()
    collected_mapping: dict[str, str] = {}
    stats_box: list[AnonymizeStats] = []
    warnings: list[str] = []
    meta: dict[str, Any] = {}

    def _transform(segments: list[str]) -> list[str]:
        out, mapping, stats = engine.anonymize_batch(segments, progress=progress)
        collected_mapping.update(mapping)
        stats_box.append(stats)
        return out

    result_bytes = process_bytes(
        source,
        raw,
        _transform,
        ocr_engine=ocr_engine,
        status_cb=status_cb,
        warnings=warnings,
        meta=meta,
    )
    out_path = anonymized_output_path(source)
    export_only = is_export_only_file(source)
    map_path = None if export_only else mapping_path_for(out_path)

    stats = (
        stats_box[0]
        if stats_box
        else AnonymizeStats(entities_found=0, unique_tags=0, ner_enabled=engine.ner_enabled)
    )

    out_path.write_bytes(result_bytes)
    if map_path is not None:
        save_mapping(
            map_path,
            collected_mapping,
            source_file=source.name,
            anonymized_file=out_path.name,
            ner_enabled=stats.ner_enabled,
        )

    return AnonymizeFileResult(
        source_path=source,
        output_path=out_path,
        mapping_path=map_path,
        stats=stats,
        warnings=tuple(warnings),
        ocr_used=bool(meta.get("ocr_used", False)),
    )


def recover_file(
    source_path: Path,
    mapping_path: Path,
    engine: PiiEngine,
    *,
    progress: Callable[[int, int], None] | None = None,
) -> RecoverFileResult:
    """Восстанавливает файл по указанному `.mapping` и сохраняет с суффиксом `_recovered`."""
    source = Path(source_path)
    if not source.is_file():
        raise FileNotFoundError(f"Файл не найден: {source}")
    if is_export_only_file(source):
        raise FormatError(
            f"Восстановление файлов {source.suffix.upper()} не поддерживается. "
            "Для PDF и изображений доступен только экспорт в обезличенный .md для работы с LLM."
        )

    mapping = load_mapping(Path(mapping_path))
    raw = source.read_bytes()

    def _transform(segments: list[str]) -> list[str]:
        return engine.deanonymize_batch(segments, mapping, progress=progress)

    result_bytes = process_bytes(source, raw, _transform)
    out_path = recovered_output_path(source)
    out_path.write_bytes(result_bytes)

    return RecoverFileResult(
        source_path=source,
        mapping_path=Path(mapping_path),
        output_path=out_path,
        mapping_entries=len(mapping),
    )
