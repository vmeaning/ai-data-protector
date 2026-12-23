# AGENTS.md

## О проекте

`ai-data-protector` (`pii_protector`) — локальная GUI-утилита на встроенном `tkinter` для обратимого обезличивания и восстановления документов (`.txt`, `.md`, `.csv`, `.json`, `.docx`, `.xlsx`) и подготовки незащищённых текстовых `.pdf` в обезличенный `.md` для LLM на базе библиотеки [redmadrobot-rnd/pii-guard](https://github.com/redmadrobot-rnd/pii-guard) в режиме `pseudonymize`.

## Архитектура

- `install.py` — stdlib-инсталлятор: проверяет окружение (Python 3.10–3.12, `git`, `uv`, `.venv`, `tkinter`, `lxml`, `pdfplumber`, `pii-guard`, `ru_core_news_sm`, `torch`/`transformers`), предлагает создать `.venv` и доустановить зависимости; на Windows опционально создаёт `start.bat`.
- `run.py` — единая кроссплатформенная точка входа GUI (Windows/macOS/Linux); автоматически перезапускается внутри `.venv`, если окружение создано.
- `src/pii_protector/`:
  - `mapping.py` — формат `.mapping` (`<filename>.<ext>.mapping`), поиск маппинга рядом с файлом, генерация неконфликтующих имён (`_anonymized`, `_recovered`, `.pdf` → `_anonymized.md`), атомарная запись JSON.
  - `engine.py` — ленивая обёртка над `pii_guard.Anonymizer` (`mode="pseudonymize"`), разбиение длинных текстов, батчинг с общим `state` и быстрый пропуск фрагментов без `<PII .../>` при восстановлении.
  - `formats.py` — извлечение/подстановка текстовых сегментов для `.txt`, `.md`, `.csv`, `.json`, `.docx` (OOXML через `lxml`, сохранение `<w:tab/>`/`<w:br/>` и склейка разорванных `<w:r>`), `.xlsx` (`sharedStrings`, `inlineStr`, строковые ячейки, длинные числовые ячейки, комментарии) и односторонний экспорт текстовых `.pdf` → `.md` через `pdfplumber` (постранично, с таблицами и детектом сканов/шифрования).
  - `service.py` — высокоуровневые функции `anonymize_file` и `recover_file`.
  - `gui.py` — лёгкий GUI на `tkinter` (выбор диска/папки/файла, автоопределение `.mapping`, модальный выбор действий, в т.ч. `Подготовить .md для LLM` для `.pdf`, фоновая обработка в потоке).
- `tests/` — автотесты (`pytest`).

## Проверка изменений

```bash
python -m pytest -q
python install.py --check
```
