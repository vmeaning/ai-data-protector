# AGENTS.md

## О проекте

`ai-data-protector` (`pii_protector`) — локальная GUI-утилита на встроенном `tkinter` для обратимого обезличивания и восстановления документов (`.txt`, `.md`, `.csv`, `.json`, `.docx`, `.xlsx`) и подготовки незащищённых `.pdf` и изображений-сканов (`.png`, `.jpg`, `.jpeg`, `.tif`, `.tiff`, `.bmp`, `.webp`) в обезличенный `.md` для LLM на базе [redmadrobot-rnd/pii-guard](https://github.com/redmadrobot-rnd/pii-guard) (режим `pseudonymize`) и локального OCR (`RapidOCR` + `ONNX Runtime`).

## Архитектура

- `install.py` — stdlib-инсталлятор: проверяет окружение (Python 3.10–3.12, `git`, `uv`, `.venv`, `tkinter`, `lxml`, `pdfplumber`, OCR-зависимости `rapidocr`/`onnxruntime`/`pypdfium2`/`Pillow`, `pii-guard`, `ru_core_news_sm`, `torch`/`transformers`), предлагает создать `.venv` и доустановить зависимости; на Windows опционально создаёт `start.bat`.
- `run.py` — единая кроссплатформенная точка входа GUI (Windows/macOS/Linux); автоматически перезапускается внутри `.venv`, если окружение создано.
- `src/pii_protector/`:
  - `mapping.py` — формат `.mapping` (`<filename>.<ext>.mapping`), поиск маппинга рядом с файлом, генерация неконфликтующих имён (`_anonymized`, `_recovered`, `.pdf` и изображения → `_anonymized.md`), атомарная запись JSON.
  - `engine.py` — ленивая обёртка над `pii_guard.Anonymizer` (`mode="pseudonymize"`), разбиение длинных текстов, батчинг с общим `state` и быстрый пропуск фрагментов без `<PII .../>` при восстановлении.
  - `ocr.py` — ленивая обёртка над `RapidOCR` (ONNX Runtime, кириллическая модель), сборка строк/абзацев по координатам `boxes`, загрузка изображений/многостраничных TIFF с учётом EXIF (`Pillow`) и рендеринг страниц PDF в изображения (`pypdfium2`).
  - `formats.py` — извлечение/подстановка текстовых сегментов для `.txt`, `.md`, `.csv`, `.json`, `.docx` (основной текст, таблицы, колонтитулы с поиском по `.rels` и `[Content_Types].xml`, надписи, водяные знаки VML `<v:textpath>`, сноски, комментарии, `docProps/*` и привязанные `customXml/*`), `.xlsx`, односторонний экспорт `.pdf` → `.md` (текстовый слой + таблицы + автоматический OCR для сканов и пустых страниц) и изображений → `.md` через OCR.
  - `service.py` — высокоуровневые функции `anonymize_file`, `recover_file`, а также пакетная обработка (`collect_folder_files` с рекурсией и `max_depth`, `filter_batch_files`, `anonymize_batch_files`, `recover_batch_files`).
  - `custom_rules.py` — пользовательские статичные замены («Свои замены»): `CustomReplaceConfig`, `CustomReplaceEngine` (режим «только свои» и комбинированный с `pii-guard`, теги `<PII type="CUSTOM" id="N" />`, нормализация кавычек `« = "`, границы слов, регистр), точное восстановление `restore_custom_tags` и хранение именованных наборов `CustomSetStore` в профиле пользователя (`%APPDATA%\ai-data-protector\custom_sets.json` / `~/.config/ai-data-protector/custom_sets.json`).
  - `gui.py` — лёгкий GUI на `tkinter` (выбор диска/папки/файла, мультивыбор файлов и обработка папок с рекурсией и ограничением глубины, автоопределение `.mapping`, настройки `⚙ Свои замены` и управление наборами, модальный выбор действий для одиночных файлов и пачек, прогрессбар с отменой, кеширование OCR-движка, фоновая обработка в потоке).
- `tests/` — автотесты (`pytest`).

## Проверка изменений

```bash
python -m pytest -q
python install.py --check
```
