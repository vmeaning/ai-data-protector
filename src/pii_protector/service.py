"""Высокоуровневые операции обезличивания и восстановления файлов."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .engine import AnonymizeStats, PiiEngine
from .formats import process_bytes
from .mapping import (
    anonymized_output_path,
    load_mapping,
    mapping_path_for,
    recovered_output_path,
    save_mapping,
)


@dataclass(frozen=True)
class AnonymizeFileResult:
    source_path: Path
    output_path: Path
    mapping_path: Path
    stats: AnonymizeStats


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
    progress: Callable[[int, int], None] | None = None,
) -> AnonymizeFileResult:
    """Обезличивает файл в режиме `pseudonymize` и сохраняет рядом `.mapping`."""
    source = Path(source_path)
    if not source.is_file():
        raise FileNotFoundError(f"Файл не найден: {source}")

    raw = source.read_bytes()
    collected_mapping: dict[str, str] = {}
    stats_box: list[AnonymizeStats] = []

    def _transform(segments: list[str]) -> list[str]:
        out, mapping, stats = engine.anonymize_batch(segments, progress=progress)
        collected_mapping.update(mapping)
        stats_box.append(stats)
        return out

    result_bytes = process_bytes(source, raw, _transform)
    out_path = anonymized_output_path(source)
    map_path = mapping_path_for(out_path)

    stats = (
        stats_box[0]
        if stats_box
        else AnonymizeStats(entities_found=0, unique_tags=0, ner_enabled=engine.ner_enabled)
    )

    out_path.write_bytes(result_bytes)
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
