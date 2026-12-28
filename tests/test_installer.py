from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_INSTALL_PATH = Path(__file__).resolve().parent.parent / "install.py"
_SPEC = importlib.util.spec_from_file_location("install_script", _INSTALL_PATH)
assert _SPEC and _SPEC.loader
install = importlib.util.module_from_spec(_SPEC)
sys.modules["install_script"] = install
_SPEC.loader.exec_module(install)


def test_supported_python_versions():
    assert install.is_supported_python((3, 10, 0))
    assert install.is_supported_python((3, 11, 9))
    assert install.is_supported_python((3, 12, 7))
    assert not install.is_supported_python((3, 9, 18))
    assert not install.is_supported_python((3, 13, 0))
    assert not install.is_supported_python((3, 14, 3))


def test_probe_missing_venv(tmp_path: Path):
    status = install.probe_venv(tmp_path / ".venv")
    assert status.exists is False
    assert status.has_pii_guard is False
    assert status.has_pdfplumber is False
    assert status.has_ocr_deps is False


def test_diagnostics_reports_pdfplumber_and_ocr_when_venv_exists(capsys):
    status = install.VenvStatus(
        exists=True,
        python_version=(3, 12, 7),
        has_tkinter=True,
        has_lxml=True,
        has_pdfplumber=False,
        has_ocr_deps=False,
        has_pii_guard=True,
        has_spacy_ru=True,
        has_app=True,
    )
    _git, _uv, ready = install.print_diagnostics(status)
    assert ready is False
    out = capsys.readouterr().out
    assert "pdfplumber" in out
    assert "OCR" in out


def test_diagnostics_reports_not_ready_without_venv(tmp_path: Path, capsys):
    status = install.probe_venv(tmp_path / ".venv")
    _git, _uv, ready = install.print_diagnostics(status)
    assert ready is False
    out = capsys.readouterr().out
    assert "Проверка окружения" in out
    assert ".venv: не создано" in out


def test_hf_model_cache_dirs_supports_env_and_default(tmp_path: Path):
    home = tmp_path / "home"
    default_model = home / ".cache" / "huggingface" / "hub" / install.HF_MODEL_DIRNAME
    default_model.mkdir(parents=True)

    custom_hf = tmp_path / "custom_hf"
    custom_model = custom_hf / "hub" / install.HF_MODEL_DIRNAME
    custom_model.mkdir(parents=True)

    xdg = tmp_path / "xdg"
    xdg_model = xdg / "huggingface" / "hub" / install.HF_MODEL_DIRNAME
    xdg_model.mkdir(parents=True)

    found = install.hf_model_cache_dirs(
        env={"HF_HOME": str(custom_hf), "XDG_CACHE_HOME": str(xdg)},
        home=home,
    )
    assert {p.resolve() for p in found} == {
        default_model.resolve(),
        custom_model.resolve(),
        xdg_model.resolve(),
    }


def test_uninstall_removes_venv_model_launcher_and_keeps_sources(tmp_path: Path, capsys):
    proj = tmp_path / "proj"
    (proj / ".venv" / "Scripts").mkdir(parents=True)
    (proj / ".venv" / "Scripts" / "dummy.txt").write_text("x", encoding="utf-8")
    (proj / "src" / "ai_data_protector.egg-info").mkdir(parents=True)
    (proj / "src" / "ai_data_protector.egg-info" / "PKG-INFO").write_text("meta", encoding="utf-8")
    (proj / "run.py").write_text("print('keep')", encoding="utf-8")
    (proj / "start.bat").write_text("@echo off", encoding="utf-8")

    home = tmp_path / "home"
    model_dir = home / ".cache" / "huggingface" / "hub" / install.HF_MODEL_DIRNAME
    model_dir.mkdir(parents=True)
    (model_dir / "model.safetensors").write_bytes(b"0" * 1024)

    rc = install.uninstall(auto_yes=True, project_dir=proj, env={}, home=home)
    assert rc == 0
    assert not (proj / ".venv").exists()
    assert not (proj / "start.bat").exists()
    assert not (proj / "src" / "ai_data_protector.egg-info").exists()
    assert not model_dir.exists()
    assert (proj / "run.py").is_file()

    # Повторный запуск на чистой папке тоже возвращает 0
    rc2 = install.uninstall(auto_yes=True, project_dir=proj, env={}, home=home)
    assert rc2 == 0
    assert "Удалять нечего" in capsys.readouterr().out


def test_uninstall_user_profile_sets_optional_and_flag(tmp_path: Path, capsys, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    home = tmp_path / "home"
    appdata = tmp_path / "appdata"
    sets_dir = appdata / install.APP_PROFILE_DIRNAME
    sets_dir.mkdir(parents=True)
    (sets_dir / "custom_sets.json").write_text('{"version": 1, "sets": {}}', encoding="utf-8")

    env = {"APPDATA": str(appdata)}
    found = install.user_profile_dirs(env=env, home=home)
    assert [p.resolve() for p in found] == [sets_dir.resolve()]

    # По умолчанию с --yes пользовательские наборы сохраняются
    rc_keep = install.uninstall(auto_yes=True, remove_sets=False, project_dir=proj, env=env, home=home)
    assert rc_keep == 0
    assert sets_dir.exists()
    assert "--remove-sets" in capsys.readouterr().out

    # В интерактивном режиме можно подтвердить удаление наборов (даже если .venv уже нет)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "д")
    rc_interactive = install.uninstall(auto_yes=False, remove_sets=False, project_dir=proj, env=env, home=home)
    assert rc_interactive == 0
    assert not sets_dir.exists()

    # С флагом --remove-sets и --yes удаляется без вопросов
    sets_dir.mkdir(parents=True)
    (sets_dir / "custom_sets.json").write_text('{"version": 1, "sets": {}}', encoding="utf-8")
    rc_flag = install.uninstall(auto_yes=True, remove_sets=True, project_dir=proj, env=env, home=home)
    assert rc_flag == 0
    assert not sets_dir.exists()
