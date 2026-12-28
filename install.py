#!/usr/bin/env python3
"""Инсталлятор и диагностика окружения для AI Data Protector (на базе redmadrobot-rnd/pii-guard).

Запуск:
    python install.py              # интерактивная проверка и установка
    python install.py --check      # только проверить окружение
    python install.py --yes        # установить без вопросов (полный режим с NER)
    python install.py --rules-only # установить без NER (только правила, без torch)
    python install.py --uninstall  # удалить окружение (.venv), pii-guard и веса NER-модели
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
VENV_DIR = HERE / ".venv"
PII_GUARD_REPO = "git+https://github.com/redmadrobot-rnd/pii-guard.git"
HF_MODEL_DIRNAME = "models--redmadrobot-rnd--rubert-base-pii-ner"
APP_PROFILE_DIRNAME = "ai-data-protector"
RECOMMENDED_PYTHON = "3.12"
MIN_PY = (3, 10)
MAX_PY = (3, 12)


@dataclass
class VenvStatus:
    exists: bool
    python_path: Path | None = None
    python_version: tuple[int, int, int] | None = None
    has_tkinter: bool = False
    has_lxml: bool = False
    has_pdfplumber: bool = False
    has_ocr_deps: bool = False
    has_pii_guard: bool = False
    has_spacy_ru: bool = False
    has_ner_deps: bool = False
    has_app: bool = False


def venv_python_path(venv_dir: Path = VENV_DIR) -> Path:
    if sys.platform == "win32":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def venv_pythonw_path(venv_dir: Path = VENV_DIR) -> Path:
    if sys.platform == "win32":
        return venv_dir / "Scripts" / "pythonw.exe"
    return venv_dir / "bin" / "python"


def is_supported_python(ver: tuple[int, int] | tuple[int, int, int]) -> bool:
    major, minor = ver[0], ver[1]
    return MIN_PY <= (major, minor) <= MAX_PY


def probe_venv(venv_dir: Path = VENV_DIR) -> VenvStatus:
    """Проверяет состояние виртуального окружения и установленных библиотек."""
    py = venv_python_path(venv_dir)
    if not py.is_file():
        return VenvStatus(exists=False)

    probe_code = (
        "import importlib.util, json, sys\n"
        "def has(mod): return importlib.util.find_spec(mod) is not None\n"
        "out = {\n"
        "  'version': list(sys.version_info[:3]),\n"
        "  'tkinter': has('tkinter'),\n"
        "  'lxml': has('lxml'),\n"
        "  'pdfplumber': has('pdfplumber'),\n"
        "  'ocr_deps': has('rapidocr') and has('onnxruntime') and has('pypdfium2') and has('PIL'),\n"
        "  'pii_guard': has('pii_guard'),\n"
        "  'spacy_ru': has('ru_core_news_sm'),\n"
        "  'ner_deps': has('torch') and has('transformers'),\n"
        "  'app': has('pii_protector'),\n"
        "}\n"
        "print(json.dumps(out))\n"
    )
    try:
        proc = subprocess.run(
            [str(py), "-c", probe_code],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except OSError:
        return VenvStatus(exists=True, python_path=py)

    if proc.returncode != 0:
        return VenvStatus(exists=True, python_path=py)

    try:
        data = json.loads(proc.stdout.strip())
    except json.JSONDecodeError:
        return VenvStatus(exists=True, python_path=py)

    ver = tuple(data.get("version", (0, 0, 0)))
    return VenvStatus(
        exists=True,
        python_path=py,
        python_version=ver if len(ver) == 3 else None,
        has_tkinter=bool(data.get("tkinter")),
        has_lxml=bool(data.get("lxml")),
        has_pdfplumber=bool(data.get("pdfplumber")),
        has_ocr_deps=bool(data.get("ocr_deps")),
        has_pii_guard=bool(data.get("pii_guard")),
        has_spacy_ru=bool(data.get("spacy_ru")),
        has_ner_deps=bool(data.get("ner_deps")),
        has_app=bool(data.get("app")),
    )


def find_compatible_system_python() -> list[str] | None:
    """Ищет в системе Python 3.12 / 3.11 / 3.10."""
    if is_supported_python(sys.version_info[:2]):
        return [sys.executable]

    if sys.platform == "win32" and shutil.which("py"):
        for ver in ("3.12", "3.11", "3.10"):
            proc = subprocess.run(
                ["py", f"-{ver}", "-c", "import sys; print(sys.executable)"],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return [proc.stdout.strip()]

    for name in ("python3.12", "python3.11", "python3.10"):
        found = shutil.which(name)
        if found:
            return [found]
    return None


def _ask_yes_no(prompt: str, *, default: bool = True, auto_yes: bool = False) -> bool:
    if auto_yes:
        print(f"{prompt} -> {'Да' if default else 'Нет'} (--yes)")
        return default
    suffix = "[Д/н]" if default else "[д/Н]"
    while True:
        try:
            ans = input(f"{prompt} {suffix}: ").strip().lower()
        except EOFError:
            return default
        if not ans:
            return default
        if ans in ("д", "да", "y", "yes"):
            return True
        if ans in ("н", "нет", "n", "no"):
            return False
        print("Ответьте «д» (да) или «н» (нет).")


def _run(cmd: list[str], *, desc: str) -> None:
    print(f"\n>>> {desc}")
    print("    " + " ".join(cmd))
    subprocess.check_call(cmd)


def print_diagnostics(status: VenvStatus) -> tuple[bool, bool, bool]:
    """Печатает отчёт о состоянии окружения. Возвращает (has_git, has_uv, is_ready)."""
    host_ver = sys.version_info[:3]
    has_git = shutil.which("git") is not None
    has_uv = shutil.which("uv") is not None

    print("=== Проверка окружения AI Data Protector ===")
    host_ok = is_supported_python(host_ver)
    host_mark = "[OK]" if host_ok else "[!]"
    print(
        f"  {host_mark} Системный Python: {host_ver[0]}.{host_ver[1]}.{host_ver[2]}"
        + ("" if host_ok else f" (для pii-guard рекомендуется Python {MIN_PY[0]}.{MIN_PY[1]}–{MAX_PY[0]}.{MAX_PY[1]})")
    )
    print(f"  {'[OK]' if has_git else '[X]'} git: {'найден' if has_git else 'НЕ найден (нужен для установки pii-guard с GitHub)'}")
    print(f"  {'[OK]' if has_uv else '[-]'} uv: {'найден (ускорит установку и подтянет Python 3.12)' if has_uv else 'не установлен (будет использован стандартный venv/pip)'}")

    if not status.exists:
        print(f"  [X] Виртуальное окружение .venv: не создано ({VENV_DIR})")
        return has_git, has_uv, False

    v_str = (
        f"{status.python_version[0]}.{status.python_version[1]}.{status.python_version[2]}"
        if status.python_version
        else "неизвестно"
    )
    v_ok = status.python_version is not None and is_supported_python(status.python_version)
    print(f"  {'[OK]' if v_ok else '[!]'} Виртуальное окружение .venv: Python {v_str}")
    print(f"  {'[OK]' if status.has_tkinter else '[X]'} tkinter (GUI): {'есть' if status.has_tkinter else 'нет'}")
    print(f"  {'[OK]' if status.has_lxml else '[X]'} lxml (docx/xlsx): {'есть' if status.has_lxml else 'нет'}")
    print(f"  {'[OK]' if status.has_pdfplumber else '[X]'} pdfplumber (pdf → md): {'есть' if status.has_pdfplumber else 'нет'}")
    print(f"  {'[OK]' if status.has_ocr_deps else '[X]'} OCR (rapidocr + onnxruntime + pypdfium2 + Pillow): {'установлен' if status.has_ocr_deps else 'не установлен'}")
    print(f"  {'[OK]' if status.has_pii_guard else '[X]'} pii-guard: {'установлен' if status.has_pii_guard else 'не установлен'}")
    print(f"  {'[OK]' if status.has_spacy_ru else '[X]'} spaCy модель ru_core_news_sm: {'установлена' if status.has_spacy_ru else 'не установлена'}")
    print(f"  {'[OK]' if status.has_ner_deps else '[-]'} NER (torch + transformers): {'установлены' if status.has_ner_deps else 'не установлены (доступен только режим правил)'}")
    print(f"  {'[OK]' if status.has_app else '[X]'} пакет ai-data-protector: {'установлен' if status.has_app else 'не установлен'}")

    ready = all(
        [
            status.exists,
            status.has_tkinter,
            status.has_lxml,
            status.has_pdfplumber,
            status.has_ocr_deps,
            status.has_pii_guard,
            status.has_spacy_ru,
            status.has_app,
        ]
    )
    return has_git, has_uv, ready


def create_launcher(venv_dir: Path = VENV_DIR) -> Path | None:
    """Создаёт `start.bat` на Windows для запуска GUI двойным кликом."""
    if sys.platform != "win32":
        return None
    bat = HERE / "start.bat"
    rel_venv = venv_dir.name if venv_dir.parent == HERE else str(venv_dir)
    content = (
        "@echo off\r\n"
        "setlocal\r\n"
        'set "ROOT=%~dp0"\r\n'
        f'if exist "%ROOT%{rel_venv}\\Scripts\\pythonw.exe" (\r\n'
        f'    start "" "%ROOT%{rel_venv}\\Scripts\\pythonw.exe" "%ROOT%run.py" %*\r\n'
        ") else (\r\n"
        f'    "%ROOT%{rel_venv}\\Scripts\\python.exe" "%ROOT%run.py" %*\r\n'
        ")\r\n"
    )
    bat.write_text(content, encoding="utf-8")
    return bat


def _ensure_venv(status: VenvStatus, *, has_uv: bool, auto_yes: bool) -> Path:
    recreate = False
    if status.exists and status.python_version and not is_supported_python(status.python_version):
        print(
            f"\n[!] В .venv используется Python {status.python_version[0]}.{status.python_version[1]}, "
            f"но pii-guard требует Python {MIN_PY[0]}.{MIN_PY[1]}–{MAX_PY[0]}.{MAX_PY[1]}."
        )
        recreate = _ask_yes_no("Пересоздать .venv на совместимой версии Python?", default=True, auto_yes=auto_yes)

    if status.exists and not recreate:
        return venv_python_path(VENV_DIR)

    if recreate and VENV_DIR.exists():
        shutil.rmtree(VENV_DIR)

    if has_uv:
        _run(
            ["uv", "venv", "--seed", "--python", RECOMMENDED_PYTHON, str(VENV_DIR)],
            desc=f"Создание .venv с Python {RECOMMENDED_PYTHON} через uv",
        )
        return venv_python_path(VENV_DIR)

    compat = find_compatible_system_python()
    if compat is not None:
        _run([*compat, "-m", "venv", str(VENV_DIR)], desc="Создание виртуального окружения .venv")
        return venv_python_path(VENV_DIR)

    print(
        f"\n[!] Не найден совместимый Python {MIN_PY[0]}.{MIN_PY[1]}–{MAX_PY[0]}.{MAX_PY[1]} и не установлен `uv`.\n"
        "Рекомендуется установить `uv` (https://docs.astral.sh/uv/) или Python 3.12 (https://www.python.org/downloads/),\n"
        "после чего повторно запустить `python install.py`."
    )
    if not _ask_yes_no("Всё равно попробовать создать .venv на текущем Python?", default=False, auto_yes=auto_yes):
        raise SystemExit(1)
    _run([sys.executable, "-m", "venv", str(VENV_DIR)], desc="Создание .venv на текущем Python")
    return venv_python_path(VENV_DIR)


def _pip_install(venv_py: Path, packages: list[str], *, has_uv: bool, desc: str) -> None:
    if has_uv:
        _run(["uv", "pip", "install", "--python", str(venv_py), *packages], desc=desc)
    else:
        _run([str(venv_py), "-m", "pip", "install", "--upgrade", *packages], desc=desc)


def _ensure_posix_executable() -> None:
    if os.name != "posix":
        return
    for script in (HERE / "run.py", HERE / "install.py"):
        if script.is_file():
            try:
                mode = script.stat().st_mode
                script.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            except OSError:
                pass


def hf_model_cache_dirs(env: dict[str, str] | None = None, home: Path | None = None) -> list[Path]:
    """Возвращает существующие папки кэша весов `redmadrobot-rnd/rubert-base-pii-ner`."""
    env_map = os.environ if env is None else env
    home_dir = Path.home() if home is None else home

    hub_candidates: list[Path] = []
    if env_map.get("HF_HUB_CACHE"):
        hub_candidates.append(Path(env_map["HF_HUB_CACHE"]))
    if env_map.get("HUGGINGFACE_HUB_CACHE"):
        hub_candidates.append(Path(env_map["HUGGINGFACE_HUB_CACHE"]))
    if env_map.get("HF_HOME"):
        hub_candidates.append(Path(env_map["HF_HOME"]) / "hub")
    if env_map.get("XDG_CACHE_HOME"):
        hub_candidates.append(Path(env_map["XDG_CACHE_HOME"]) / "huggingface" / "hub")
    hub_candidates.append(home_dir / ".cache" / "huggingface" / "hub")

    found: list[Path] = []
    seen: set[Path] = set()
    for hub in hub_candidates:
        model_dir = hub / HF_MODEL_DIRNAME
        if not model_dir.exists():
            continue
        try:
            key = model_dir.resolve()
        except OSError:
            key = model_dir
        if key not in seen:
            seen.add(key)
            found.append(model_dir)
    return found


def _path_size_bytes(path: Path) -> int:
    """Подсчитывает размер файла или директории без перехода по симлинкам."""
    try:
        if path.is_symlink() or path.is_file():
            return path.lstat().st_size
        total = 0
        for root, _dirs, files in os.walk(path, followlinks=False):
            for name in files:
                fp = Path(root) / name
                try:
                    if not fp.is_symlink():
                        total += fp.lstat().st_size
                except OSError:
                    pass
        return total
    except OSError:
        return 0


def _fmt_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} Б"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} КБ"
    if size < 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} МБ"
    return f"{size / (1024 * 1024 * 1024):.2f} ГБ"


def _remove_path(path: Path) -> None:
    """Кроссплатформенно удаляет файл или каталог (включая read-only файлы на Windows)."""
    if path.is_symlink() or path.is_file():
        try:
            path.chmod(stat.S_IWUSR | stat.S_IRUSR)
        except OSError:
            pass
        path.unlink()
        return

    def _handle_readonly(func, p, _exc_info):
        try:
            os.chmod(p, stat.S_IWUSR | stat.S_IRUSR | stat.S_IXUSR)
        except OSError:
            pass
        func(p)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_handle_readonly)
    else:
        shutil.rmtree(path, onerror=_handle_readonly)


def user_profile_dirs(
    env: dict[str, str] | None = None,
    home: Path | None = None,
) -> list[Path]:
    """Возвращает существующие каталоги с настройками/наборами «Своих замен» в профиле пользователя."""
    environ = os.environ if env is None else env
    user_home = Path.home() if home is None else home

    candidates: list[Path] = []
    if environ.get("APPDATA"):
        candidates.append(Path(environ["APPDATA"]) / APP_PROFILE_DIRNAME)
    if environ.get("XDG_CONFIG_HOME"):
        candidates.append(Path(environ["XDG_CONFIG_HOME"]) / APP_PROFILE_DIRNAME)
    candidates.append(user_home / ".config" / APP_PROFILE_DIRNAME)

    found: list[Path] = []
    seen: set[Path] = set()
    for profile_dir in candidates:
        if not profile_dir.exists():
            continue
        try:
            key = profile_dir.resolve()
        except OSError:
            key = profile_dir
        if key not in seen:
            seen.add(key)
            found.append(profile_dir)
    return found


def find_uninstall_targets(
    project_dir: Path = HERE,
    venv_dir: Path | None = None,
    *,
    env: dict[str, str] | None = None,
    home: Path | None = None,
) -> list[tuple[str, Path]]:
    """Собирает список существующих артефактов установки для удаления."""
    vdir = (project_dir / ".venv") if venv_dir is None else venv_dir
    targets: list[tuple[str, Path]] = []

    if vdir.exists():
        targets.append(("Виртуальное окружение .venv (pii-guard, PyTorch, spaCy и др.)", vdir))
    for model_dir in hf_model_cache_dirs(env=env, home=home):
        targets.append(("Веса NER-модели ruBERT (кэш HuggingFace)", model_dir))

    bat = project_dir / "start.bat"
    if bat.is_file():
        targets.append(("Лаунчер Windows (start.bat)", bat))

    egg_info = project_dir / "src" / "ai_data_protector.egg-info"
    if egg_info.exists():
        targets.append(("Метаданные пакета (egg-info)", egg_info))

    return targets


def _running_from_venv(venv_dir: Path) -> bool:
    if not venv_dir.exists():
        return False
    try:
        vroot = venv_dir.resolve()
        for candidate in (Path(sys.prefix).resolve(), Path(sys.executable).absolute(), Path(sys.executable).resolve()):
            if candidate == vroot or candidate.is_relative_to(vroot):
                return True
    except OSError:
        return False
    return False


def uninstall(
    *,
    auto_yes: bool = False,
    remove_sets: bool = False,
    project_dir: Path = HERE,
    venv_dir: Path | None = None,
    env: dict[str, str] | None = None,
    home: Path | None = None,
) -> int:
    """Удаляет .venv, веса NER-модели ruBERT, start.bat, egg-info и опционально наборы «Своих замен»."""
    vdir = (project_dir / ".venv") if venv_dir is None else venv_dir
    if _running_from_venv(vdir):
        py_cmd = "python install.py --uninstall" if sys.platform == "win32" else "python3 install.py --uninstall"
        print(
            "Ошибка: скрипт запущен из Python внутри .venv — его нельзя удалить, пока он работает.\n"
            f"Закройте утилиту и запустите системным Python:\n  {py_cmd}",
            file=sys.stderr,
        )
        return 2

    targets = find_uninstall_targets(project_dir, vdir, env=env, home=home)
    profile_dirs = user_profile_dirs(env=env, home=home)
    print("=== Удаление окружения и модели AI Data Protector ===")
    if not targets and not profile_dirs:
        print("Удалять нечего: .venv, веса NER-модели, лаунчер и наборы «Своих замен» не найдены.")
        return 0

    errors = 0
    removed_env = False
    removed_anything = False

    if targets:
        total_size = 0
        print("\nБудут удалены:")
        for label, path in targets:
            sz = _path_size_bytes(path)
            total_size += sz
            print(f"  • {label} ({_fmt_bytes(sz)})\n    {path}")
        print(f"\nВсего освободится примерно: {_fmt_bytes(total_size)}")
        print("Исходные файлы утилиты (run.py, install.py, src/) и ваши документы не затрагиваются.")

        confirmed = auto_yes or _ask_yes_no("\nУдалить перечисленные файлы и папки?", default=False, auto_yes=False)
        if not confirmed:
            print("Удаление окружения отменено.")
        else:
            for _label, path in targets:
                try:
                    _remove_path(path)
                    removed_env = True
                    removed_anything = True
                    print(f"  [OK] Удалено: {path}")
                except OSError as exc:
                    errors += 1
                    print(f"  [X] Не удалось удалить {path}: {exc}", file=sys.stderr)
                    if path == vdir:
                        print(
                            "      Убедитесь, что окно утилиты AI Data Protector закрыто, и повторите команду.",
                            file=sys.stderr,
                        )

    if profile_dirs:
        print("\nНайдены сохранённые наборы «Своих замен» в профиле пользователя:")
        for pdir in profile_dirs:
            sz = _path_size_bytes(pdir)
            print(f"  • Настройки и наборы «Своих замен» ({_fmt_bytes(sz)})\n    {pdir}")

        if remove_sets:
            remove_profile = auto_yes or _ask_yes_no(
                "Удалить сохранённые наборы «Своих замен» из профиля пользователя?",
                default=True,
                auto_yes=False,
            )
        elif auto_yes:
            remove_profile = False
            print(
                "Сохранённые наборы «Своих замен» сохранены "
                "(чтобы удалить их в автоматическом режиме, добавьте флаг --remove-sets)."
            )
        else:
            question = (
                "Удалить также сохранённые наборы «Своих замен» из профиля пользователя?"
                if targets
                else "Удалить сохранённые наборы «Своих замен» из профиля пользователя?"
            )
            remove_profile = _ask_yes_no(
                question,
                default=False,
                auto_yes=False,
            )

        if remove_profile:
            for pdir in profile_dirs:
                try:
                    _remove_path(pdir)
                    removed_anything = True
                    print(f"  [OK] Удалено: {pdir}")
                except OSError as exc:
                    errors += 1
                    print(f"  [X] Не удалось удалить {pdir}: {exc}", file=sys.stderr)

    custom_model = (os.environ if env is None else env).get("PII_GUARD_NER_MODEL")
    if custom_model:
        print(f"\nПримечание: задана переменная PII_GUARD_NER_MODEL={custom_model} — её файлы не удалялись.")

    if errors:
        print(f"\nУдаление завершено с ошибками ({errors}).", file=sys.stderr)
        return 1

    if not removed_anything:
        return 0

    print("\n=== Удаление завершено ===")
    if removed_env:
        print("Дополнительно при желании можно очистить общий кэш загруженных пакетов:")
        if shutil.which("uv"):
            print("  uv cache clean")
        print("  pip cache purge")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    parser = argparse.ArgumentParser(description="Проверка окружения и установка AI Data Protector")
    parser.add_argument("--check", action="store_true", help="только проверить окружение без установки")
    parser.add_argument("--yes", "-y", action="store_true", help="не задавать вопросов (установка или удаление)")
    parser.add_argument("--rules-only", action="store_true", help="ставить pii-guard без NER (без torch/ruBERT)")
    parser.add_argument("--create-launcher", action="store_true", help="создать start.bat (только Windows)")
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="удалить окружение (.venv), pii-guard, веса NER-модели и start.bat",
    )
    parser.add_argument(
        "--remove-sets",
        action="store_true",
        help="при --uninstall также удалить сохранённые наборы «Своих замен» из профиля пользователя",
    )
    args = parser.parse_args(argv)

    if args.uninstall:
        return uninstall(auto_yes=args.yes, remove_sets=args.remove_sets)

    status = probe_venv(VENV_DIR)
    has_git, has_uv, ready = print_diagnostics(status)

    if args.check:
        if ready:
            print("\nОкружение готово к работе.")
            return 0
        print("\nОкружение требует настройки. Запустите `python install.py`.")
        return 1

    if ready and (args.rules_only or status.has_ner_deps):
        print("\nВсе необходимые компоненты уже установлены.")
        if not _ask_yes_no("Обновить зависимости?", default=False, auto_yes=args.yes):
            if sys.platform == "win32" and (
                args.create_launcher
                or _ask_yes_no("Создать start.bat для запуска двойным кликом?", default=False, auto_yes=args.yes)
            ):
                bat = create_launcher(VENV_DIR)
                if bat:
                    print(f"Лаунчер готов: {bat}")
            return 0

    if not has_git:
        print(
            "\nОшибка: для установки `pii-guard` из репозитория GitHub требуется `git`.\n"
            "Установите Git (https://git-scm.com/downloads) и перезапустите терминал."
        )
        return 2

    if not _ask_yes_no("\nУстановить / донастроить окружение в папке .venv?", default=True, auto_yes=args.yes):
        print("Установка отменена.")
        return 0

    install_ner = not args.rules_only
    if not args.rules_only and not args.yes:
        print(
            "\nРежимы установки pii-guard:\n"
            "  • Полный режим с NER-моделью (рекомендуется):\n"
            "    Находит ФИО, адреса, телефоны, URL + все документы с контрольными суммами.\n"
            "    Требует ~2–3 ГБ на диске (PyTorch + модель ruBERT).\n"
            "  • Простой режим (только правила):\n"
            "    ВАЖНО: ФИО, адреса, телефоны и URL в этом режиме НЕ определяются — это ключевое отличие.\n"
            "    Ищутся только ИНН, СНИЛС, паспорт, карты, счета, email, даты и т.п. Без PyTorch, ставится за секунды."
        )
        install_ner = _ask_yes_no("Установить полный режим с NER-моделью?", default=True, auto_yes=False)

    try:
        venv_py = _ensure_venv(status, has_uv=has_uv, auto_yes=args.yes)

        pii_spec = f"pii-guard[ner] @ {PII_GUARD_REPO}" if install_ner else f"pii-guard @ {PII_GUARD_REPO}"
        _pip_install(
            venv_py,
            [pii_spec],
            has_uv=has_uv,
            desc="Установка redmadrobot-rnd/pii-guard" + (" [ner]" if install_ner else " (только правила)"),
        )
        _pip_install(
            venv_py,
            ["-e", str(HERE)],
            has_uv=has_uv,
            desc="Установка AI Data Protector, lxml, pdfplumber и OCR (rapidocr/onnxruntime/pypdfium2/Pillow)",
        )
        if not probe_venv(VENV_DIR).has_spacy_ru:
            _run(
                [str(venv_py), "-m", "spacy", "download", "ru_core_news_sm"],
                desc="Загрузка русской модели spaCy (ru_core_news_sm)",
            )

        if install_ner and _ask_yes_no(
            "\nСкачать веса NER-модели (~700 МБ) прямо сейчас, чтобы первый запуск GUI был быстрым?",
            default=False,
            auto_yes=args.yes,
        ):
            _run(
                [
                    str(venv_py),
                    "-c",
                    "from pii_guard import Anonymizer; a = Anonymizer(ner=True); print('NER готов:', a.ner_enabled)",
                ],
                desc="Предзагрузка весов redmadrobot-rnd/rubert-base-pii-ner",
            )

        _ensure_posix_executable()
        bat = None
        if sys.platform == "win32" and (
            args.create_launcher
            or _ask_yes_no("\nСоздать start.bat для запуска двойным кликом на Windows?", default=False, auto_yes=args.yes)
        ):
            bat = create_launcher(VENV_DIR)

        print("\n=== Установка завершена ===")
        final_status = probe_venv(VENV_DIR)
        print_diagnostics(final_status)
        py_cmd = "python run.py" if sys.platform == "win32" else "python3 run.py  (или ./run.py)"
        print("\nЗапуск утилиты:")
        print(f"  • {py_cmd}  (автоматически использует .venv)")
        if bat:
            print(f"  • Или двойной клик по {bat.name}")
        return 0
    except subprocess.CalledProcessError as exc:
        print(f"\nОшибка при выполнении команды (код {exc.returncode}).", file=sys.stderr)
        return exc.returncode or 1


if __name__ == "__main__":
    raise SystemExit(main())
