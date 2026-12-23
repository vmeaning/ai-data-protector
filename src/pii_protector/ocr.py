"""Локальное оптическое распознавание текста (OCR) для сканов и изображений.

Использует RapidOCR (ONNX Runtime, кириллическая модель PP-OCR), Pillow и pypdfium2.
Все зависимости имеют пермиссивные лицензии (Apache-2.0 / MIT / BSD) и не требуют
установки внешних системных программ (Tesseract, Poppler).
"""
from __future__ import annotations

import importlib.util
import io
from collections.abc import Iterator
from typing import Any, Protocol


class OcrUnavailableError(RuntimeError):
    """Библиотеки OCR (rapidocr, onnxruntime, pillow, pypdfium2) не установлены или недоступны."""


class OcrEngine(Protocol):
    """Интерфейс OCR-движка (удобен для подмены в автотестах)."""

    def recognize_image(self, image: Any) -> str:
        """Распознаёт текст на изображении (PIL.Image) и возвращает его в виде строк/абзацев."""
        ...


def is_ocr_available() -> bool:
    """Проверяет, установлены ли базовые пакеты для OCR (rapidocr + onnxruntime + pillow)."""
    return all(
        importlib.util.find_spec(mod) is not None
        for mod in ("rapidocr", "onnxruntime", "PIL")
    )


def _assemble_ocr_lines(boxes: Any, txts: Any) -> str:
    """Собирает фрагменты OCR в читаемый текст, группируя слова по строкам и абзацам."""
    if txts is None or len(txts) == 0:
        return ""
    texts = [str(t).strip() for t in txts]
    if boxes is None or len(boxes) != len(texts):
        return "\n".join(t for t in texts if t)

    items: list[tuple[float, float, float, float, str]] = []
    for box, txt in zip(boxes, texts):
        if not txt:
            continue
        try:
            xs = [float(pt[0]) for pt in box]
            ys = [float(pt[1]) for pt in box]
        except (TypeError, ValueError, IndexError):
            continue
        if not xs or not ys:
            continue
        y_top, y_bottom = min(ys), max(ys)
        x_left = min(xs)
        y_center = (y_top + y_bottom) / 2.0
        items.append((y_top, y_bottom, y_center, x_left, txt))

    if not items:
        return ""

    # Сортируем сверху вниз, затем слева направо
    items.sort(key=lambda it: (it[2], it[3]))

    # Группируем в визуальные строки по перекрытию по вертикали
    lines: list[dict[str, Any]] = []
    for y_top, y_bottom, y_center, x_left, txt in items:
        h = max(1.0, y_bottom - y_top)
        placed = False
        for line in reversed(lines[-5:]):
            tol = 0.6 * min(h, line["avg_h"])
            if abs(y_center - line["y_center"]) <= tol:
                line["parts"].append((x_left, txt))
                line["y_top"] = min(line["y_top"], y_top)
                line["y_bottom"] = max(line["y_bottom"], y_bottom)
                n = len(line["parts"])
                line["y_center"] = (line["y_center"] * (n - 1) + y_center) / n
                line["avg_h"] = (line["avg_h"] * (n - 1) + h) / n
                placed = True
                break
        if not placed:
            lines.append(
                {
                    "y_top": y_top,
                    "y_bottom": y_bottom,
                    "y_center": y_center,
                    "avg_h": h,
                    "parts": [(x_left, txt)],
                }
            )

    lines.sort(key=lambda ln: ln["y_top"])

    out_chunks: list[str] = []
    prev_bottom: float | None = None
    prev_h: float = 12.0
    for line in lines:
        line["parts"].sort(key=lambda p: p[0])
        line_str = " ".join(p[1] for p in line["parts"]).strip()
        if not line_str:
            continue
        if prev_bottom is not None:
            gap = line["y_top"] - prev_bottom
            if gap > 0.85 * max(prev_h, line["avg_h"]):
                out_chunks.append("")  # пустая строка -> разделитель абзацев
        out_chunks.append(line_str)
        prev_bottom = line["y_bottom"]
        prev_h = line["avg_h"]

    return "\n".join(out_chunks)


class RapidOcrEngine:
    """Ленивая обёртка над `rapidocr.RapidOCR` с кириллической моделью на ONNX Runtime."""

    def __init__(self) -> None:
        self._ocr: Any = None

    @property
    def is_loaded(self) -> bool:
        return self._ocr is not None

    def _ensure_loaded(self) -> Any:
        if self._ocr is not None:
            return self._ocr
        try:
            import onnxruntime  # noqa: F401
            from rapidocr import EngineType, LangRec, ModelType, OCRVersion, RapidOCR
        except ImportError as exc:
            raise OcrUnavailableError(
                "Для распознавания сканов (OCR) требуются пакеты rapidocr и onnxruntime. "
                "Запустите `python install.py` для установки зависимостей."
            ) from exc

        # Пробуем кириллическую модель (PP-OCRv4 -> PP-OCRv3 -> дефолтные параметры)
        last_exc: Exception | None = None
        param_variants = [
            {
                "Rec.engine_type": EngineType.ONNXRUNTIME,
                "Rec.lang_type": LangRec.CYRILLIC,
                "Rec.model_type": ModelType.MOBILE,
                "Rec.ocr_version": OCRVersion.PPOCRV4,
            },
            {
                "Rec.engine_type": EngineType.ONNXRUNTIME,
                "Rec.lang_type": LangRec.CYRILLIC,
                "Rec.model_type": ModelType.MOBILE,
                "Rec.ocr_version": OCRVersion.PPOCRV3,
            },
            {
                "Rec.lang_type": LangRec.CYRILLIC,
            },
        ]
        for params in param_variants:
            try:
                self._ocr = RapidOCR(params=params)
                return self._ocr
            except Exception as exc:  # noqa: BLE001
                last_exc = exc

        raise OcrUnavailableError(
            f"Не удалось инициализировать OCR-движок RapidOCR: {last_exc}"
        ) from last_exc

    def recognize_image(self, image: Any) -> str:
        ocr = self._ensure_loaded()
        try:
            import numpy as np
        except ImportError as exc:
            raise OcrUnavailableError(
                "Для OCR требуется numpy (обычно ставится вместе с rapidocr)."
            ) from exc

        img = image
        converted = None
        if hasattr(img, "mode") and img.mode != "RGB":
            converted = img.convert("RGB")
            img = converted
        try:
            # RapidOCR ожидает numpy-массив в формате BGR (как OpenCV)
            rgb_arr = np.asarray(img)
            bgr_arr = np.ascontiguousarray(rgb_arr[:, :, ::-1]) if rgb_arr.ndim == 3 and rgb_arr.shape[2] >= 3 else rgb_arr
        finally:
            if converted is not None:
                converted.close()

        result = ocr(bgr_arr)
        if result is None:
            return ""
        txts = getattr(result, "txts", None)
        boxes = getattr(result, "boxes", None)
        if txts is None and isinstance(result, tuple) and result:
            # Совместимость со старым кортежным форматом (list[(box, text, score)], elapse)
            items = result[0] or []
            boxes = [it[0] for it in items]
            txts = [it[1] for it in items]
        return _assemble_ocr_lines(boxes, txts)


def iter_image_pages(data: bytes) -> list[Any]:
    """Открывает изображение (включая многостраничный TIFF) и возвращает список RGB `PIL.Image`."""
    try:
        from PIL import Image, ImageOps, ImageSequence, UnidentifiedImageError
    except ImportError as exc:
        raise OcrUnavailableError(
            "Для обработки изображений требуется библиотека Pillow. "
            "Запустите `python install.py` для установки зависимостей."
        ) from exc

    try:
        img = Image.open(io.BytesIO(data))
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError("Файл повреждён или не является поддерживаемым изображением.") from exc

    pages: list[Any] = []
    try:
        with img:
            for frame in ImageSequence.Iterator(img):
                # Учитываем EXIF-ориентацию (важно для фото документов со смартфона)
                oriented = ImageOps.exif_transpose(frame)
                try:
                    if oriented.mode != "RGB":
                        rgb = oriented.convert("RGB")
                    else:
                        rgb = oriented.copy()
                finally:
                    if oriented is not frame and hasattr(oriented, "close"):
                        oriented.close()
                pages.append(rgb)
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        for p in pages:
            if hasattr(p, "close"):
                p.close()
        raise ValueError("Файл повреждён или не является поддерживаемым изображением.") from exc
    return pages


def iter_rendered_pdf_pages(
    data: bytes,
    page_numbers: list[int],
    *,
    dpi: int = 200,
) -> Iterator[tuple[int, Any]]:
    """Поочерёдно рендерит указанные 1-based страницы PDF в RGB `PIL.Image` через `pypdfium2`.

    Ленивая генерация удерживает в памяти только одну отрендеренную страницу за раз.
    """
    try:
        import pypdfium2 as pdfium
    except ImportError as exc:
        raise OcrUnavailableError(
            "Для распознавания PDF-сканов требуется библиотека pypdfium2. "
            "Запустите `python install.py` для установки зависимостей."
        ) from exc

    scale = dpi / 72.0
    try:
        doc = pdfium.PdfDocument(data)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"Не удалось отрендерить PDF для OCR: {exc}") from exc

    try:
        total = len(doc)
        for page_num in page_numbers:
            idx = page_num - 1
            if idx < 0 or idx >= total:
                continue
            page = doc[idx]
            try:
                bitmap = page.render(scale=scale)
                try:
                    pil_img = bitmap.to_pil()
                    if pil_img.mode != "RGB":
                        rgb_img = pil_img.convert("RGB")
                        pil_img.close()
                    else:
                        rgb_img = pil_img.copy()
                        pil_img.close()
                finally:
                    if hasattr(bitmap, "close"):
                        bitmap.close()
            finally:
                page.close()
            yield page_num, rgb_img
    finally:
        doc.close()


def render_pdf_pages(data: bytes, page_numbers: list[int], *, dpi: int = 200) -> dict[int, Any]:
    """Рендерит указанные 1-based страницы PDF в словарь `{page_num: PIL.Image}`."""
    return dict(iter_rendered_pdf_pages(data, page_numbers, dpi=dpi))
