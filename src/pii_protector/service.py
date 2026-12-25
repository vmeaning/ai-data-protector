"""Высокоуровневые операции обезличивания и восстановления файлов."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import threading
from typing import Any, Callable, Literal, Sequence

from .engine import AnonymizeStats, EngineUnavailableError, PiiEngine
from .formats import FormatError, process_bytes
from .mapping import (
    MappingError,
    anonymized_output_path,
    find_mapping_for,
    is_export_only_file,
    is_processed_filename,
    is_recovered_filename,
    is_supported_file,
    load_mapping,
    mapping_path_for,
    recovered_output_path,
    save_mapping,
)
from .ocr import OcrEngine, OcrUnavailableError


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


BatchAction = Literal["anonymize", "recover"]


@dataclass
class BatchResult:
    """Сводный результат пакетной обработки файлов."""

    action: BatchAction
    succeeded: list[AnonymizeFileResult | RecoverFileResult] = field(default_factory=list)
    skipped: list[tuple[Path, str]] = field(default_factory=list)
    errors: list[tuple[Path, str]] = field(default_factory=list)
    cancelled: bool = False


def collect_folder_files(
    folder: Path,
    *,
    recursive: bool = False,
    max_depth: int = 1,
) -> list[Path]:
    """Собирает поддерживаемые файлы из папки *folder*.

    При ``recursive=False`` сканируется только сама папка (глубина 0).
    При ``recursive=True`` дополнительно обходятся подпапки вплоть до ``max_depth``
    уровней вложенности (например, ``max_depth=1`` — сама папка и её прямые подпапки).
    Симлинки на директории не обходятся во избежание циклов.
    """
    root = Path(folder)
    if not root.is_dir():
        raise NotADirectoryError(f"Папка не найдена: {root}")
    if max_depth < 0:
        raise ValueError("Максимальная глубина не может быть отрицательной")

    depth_limit = max_depth if recursive else 0
    found: list[Path] = []

    def _walk(current: Path, depth: int) -> None:
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        subdirs: list[Path] = []
        for entry in entries:
            try:
                if entry.is_dir():
                    if depth < depth_limit and not entry.is_symlink():
                        subdirs.append(entry)
                elif entry.is_file() and is_supported_file(entry):
                    found.append(entry)
            except OSError:
                continue
        for sub in subdirs:
            _walk(sub, depth + 1)

    _walk(root, 0)
    return found


def filter_batch_files(
    files: Sequence[Path],
    *,
    action: BatchAction,
) -> tuple[list[Path], list[tuple[Path, str]]]:
    """Разделяет список файлов на готовые к обработке и пропущенные с причиной.

    - Несуществующие файлы и неподдерживаемые форматы всегда пропускаются.
    - При ``action="anonymize"`` пропускаются уже обработанные файлы (`_anonymized`, `_recovered`).
    - При ``action="recover"`` пропускаются форматы одностороннего экспорта (PDF, изображения),
      уже восстановленные файлы (`_recovered`) и файлы без `.mapping` рядом.
    """
    ready: list[Path] = []
    skipped: list[tuple[Path, str]] = []
    seen: set[Path] = set()

    for raw_path in files:
        path = Path(raw_path)
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key in seen:
            continue
        seen.add(key)

        if not path.is_file():
            skipped.append((path, "файл не найден"))
            continue
        if not is_supported_file(path):
            skipped.append((path, "неподдерживаемый формат"))
            continue

        if action == "anonymize":
            if is_processed_filename(path):
                skipped.append((path, "уже обработанный файл"))
                continue
            ready.append(path)
        else:
            if is_export_only_file(path):
                skipped.append((path, "восстановление для этого формата не поддерживается"))
                continue
            if is_recovered_filename(path):
                skipped.append((path, "уже восстановленный файл"))
                continue
            if find_mapping_for(path) is None:
                skipped.append((path, "не найден файл .mapping"))
                continue
            ready.append(path)

    return ready, skipped


def anonymize_batch_files(
    files: Sequence[Path],
    engine: PiiEngine,
    *,
    ocr_engine: OcrEngine | None = None,
    cancel_event: threading.Event | None = None,
    file_progress: Callable[[int, int, Path], None] | None = None,
    item_progress: Callable[[int, int], None] | None = None,
    status_cb: Callable[[str], None] | None = None,
    on_item_done: Callable[[AnonymizeFileResult], None] | None = None,
    on_item_error: Callable[[Path, Exception], None] | None = None,
) -> BatchResult:
    """Последовательно обезличивает пачку файлов, пропуская уже обработанные и неподдерживаемые."""
    ready, skipped = filter_batch_files(files, action="anonymize")
    result = BatchResult(action="anonymize", skipped=list(skipped))
    total = len(ready)

    for idx, file_path in enumerate(ready, start=1):
        if cancel_event is not None and cancel_event.is_set():
            result.cancelled = True
            break
        if file_progress is not None:
            file_progress(idx, total, file_path)
        try:
            item_res = anonymize_file(
                file_path,
                engine,
                ocr_engine=ocr_engine if is_export_only_file(file_path) else None,
                progress=item_progress,
                status_cb=status_cb,
            )
        except (EngineUnavailableError, OcrUnavailableError, FormatError, MappingError, OSError) as exc:
            result.errors.append((file_path, str(exc)))
            if on_item_error is not None:
                on_item_error(file_path, exc)
            continue
        except Exception as exc:  # noqa: BLE001
            result.errors.append((file_path, str(exc)))
            if on_item_error is not None:
                on_item_error(file_path, exc)
            continue
        result.succeeded.append(item_res)
        if on_item_done is not None:
            on_item_done(item_res)

    return result


def recover_batch_files(
    files: Sequence[Path],
    engine: PiiEngine,
    *,
    cancel_event: threading.Event | None = None,
    file_progress: Callable[[int, int, Path], None] | None = None,
    item_progress: Callable[[int, int], None] | None = None,
    on_item_done: Callable[[RecoverFileResult], None] | None = None,
    on_item_error: Callable[[Path, Exception], None] | None = None,
) -> BatchResult:
    """Последовательно восстанавливает пачку файлов, у которых рядом есть `.mapping`."""
    ready, skipped = filter_batch_files(files, action="recover")
    result = BatchResult(action="recover", skipped=list(skipped))
    total = len(ready)

    for idx, file_path in enumerate(ready, start=1):
        if cancel_event is not None and cancel_event.is_set():
            result.cancelled = True
            break
        if file_progress is not None:
            file_progress(idx, total, file_path)
        mapping_path = find_mapping_for(file_path)
        if mapping_path is None:
            result.skipped.append((file_path, "не найден файл .mapping"))
            continue
        try:
            item_res = recover_file(
                file_path,
                mapping_path,
                engine,
                progress=item_progress,
            )
        except (EngineUnavailableError, FormatError, MappingError, OSError) as exc:
            result.errors.append((file_path, str(exc)))
            if on_item_error is not None:
                on_item_error(file_path, exc)
            continue
        except Exception as exc:  # noqa: BLE001
            result.errors.append((file_path, str(exc)))
            if on_item_error is not None:
                on_item_error(file_path, exc)
            continue
        result.succeeded.append(item_res)
        if on_item_done is not None:
            on_item_done(item_res)

    return result
