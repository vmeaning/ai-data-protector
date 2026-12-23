#!/usr/bin/env python3
"""Запуск GUI-утилиты AI Data Protector.

Если рядом есть виртуальное окружение `.venv`, автоматически перезапускается
в нём, чтобы не требовать ручной активации окружения.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent


def _venv_python() -> Path:
    if sys.platform == "win32":
        scripts = _ROOT / ".venv" / "Scripts"
        if Path(sys.executable).stem.lower() == "pythonw" and (scripts / "pythonw.exe").is_file():
            return scripts / "pythonw.exe"
        return scripts / "python.exe"
    return _ROOT / ".venv" / "bin" / "python"


def _maybe_reexec_in_venv() -> None:
    if os.environ.get("AI_DATA_PROTECTOR_NO_REEXEC") == "1":
        return
    vpy = _venv_python()
    if not vpy.is_file():
        return
    try:
        in_venv = Path(sys.executable).resolve().is_relative_to((_ROOT / ".venv").resolve())
    except OSError:
        in_venv = False
    if in_venv:
        return
    env = {**os.environ, "AI_DATA_PROTECTOR_NO_REEXEC": "1"}
    raise SystemExit(subprocess.call([str(vpy), str(Path(__file__).resolve()), *sys.argv[1:]], env=env))


if __name__ == "__main__":
    _maybe_reexec_in_venv()
    _src = _ROOT / "src"
    if _src.is_dir() and str(_src) not in sys.path:
        sys.path.insert(0, str(_src))
    from pii_protector.gui import main

    raise SystemExit(main())
