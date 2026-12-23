"""Лёгкий GUI на встроенном tkinter для обезличивания и восстановления документов."""
from __future__ import annotations

import importlib.util
import os
import string
import subprocess
import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .engine import EngineUnavailableError, PiiGuardEngine
from .formats import FormatError
from .mapping import (
    IMAGE_EXTENSIONS,
    MAPPING_SUFFIX,
    SUPPORTED_EXTENSIONS,
    MappingError,
    find_mapping_for,
    is_export_only_file,
    is_image_file,
    is_supported_file,
)
from .ocr import OcrUnavailableError, RapidOcrEngine
from .service import AnonymizeFileResult, RecoverFileResult, anonymize_file, recover_file

APP_TITLE = "AI Data Protector — pii-guard (pseudonymize)"

_FILETYPES = [
    ("Поддерживаемые документы", " ".join(f"*{ext}" for ext in SUPPORTED_EXTENSIONS)),
    ("PDF (.pdf — экспорт в .md для LLM)", "*.pdf"),
    ("Сканы и изображения (OCR → .md)", " ".join(f"*{ext}" for ext in IMAGE_EXTENSIONS)),
    ("Word (.docx)", "*.docx"),
    ("Excel (.xlsx)", "*.xlsx"),
    ("Текст и Markdown (.txt, .md)", "*.txt *.md"),
    ("Таблицы CSV (.csv)", "*.csv"),
    ("JSON (.json)", "*.json"),
    ("Все файлы", "*.*"),
]


def _list_drives() -> list[str]:
    """Возвращает список доступных дисков (Windows) или корень `/` (POSIX)."""
    if sys.platform == "win32":
        try:
            import ctypes

            bitmask = ctypes.windll.kernel32.GetLogicalDrives()
            drives = [
                f"{letter}:\\"
                for idx, letter in enumerate(string.ascii_uppercase)
                if bitmask & (1 << idx)
            ]
            if drives:
                return drives
        except (OSError, AttributeError):
            pass
        return [f"{c}:\\" for c in string.ascii_uppercase if os.path.exists(f"{c}:\\")] or ["C:\\"]
    return ["/"]


def _format_size(size: int) -> str:
    if size < 1024:
        return f"{size} Б"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} КБ"
    return f"{size / (1024 * 1024):.1f} МБ"


class _ActionDialog(tk.Toplevel):
    """Модальный диалог выбора действия для выбранного файла."""

    def __init__(self, parent: tk.Misc, file_path: Path, auto_mapping: Path | None) -> None:
        super().__init__(parent)
        self.title("Выберите действие")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self.choice: str | None = None

        frame = ttk.Frame(self, padding=16)
        frame.pack(fill="both", expand=True)

        ttk.Label(frame, text=f"Файл: {file_path.name}", font=("", 10, "bold")).pack(anchor="w")
        ttk.Label(frame, text=f"Папка: {file_path.parent}", foreground="#555").pack(anchor="w", pady=(2, 10))

        if is_image_file(file_path):
            msg = (
                "Текст будет распознан с изображения (OCR), обезличен и сохранён\n"
                "в новый файл «.md» для передачи в LLM (без файла .mapping).\n\n"
                "Восстановление обратно в изображение не поддерживается.\n"
                "Перед отправкой в LLM рекомендуется бегло проверить .md на опечатки OCR."
            )
            ttk.Label(frame, text=msg, justify="left", wraplength=440).pack(anchor="w", pady=(0, 14))
            btns = ttk.Frame(frame)
            btns.pack(fill="x")
            btn_export = ttk.Button(
                btns, text="Распознать и подготовить .md", command=lambda: self._pick("anonymize")
            )
            btn_export.pack(side="left", padx=(0, 8))
            ttk.Button(btns, text="Отмена", command=lambda: self._pick(None)).pack(side="right")
            btn_export.focus_set()
            self.bind("<Return>", lambda _e: self._pick("anonymize"))
        elif is_export_only_file(file_path):
            msg = (
                "Текст и таблицы будут извлечены из PDF, обезличены и сохранены\n"
                "в новый файл «.md» для передачи в LLM (без файла .mapping).\n\n"
                "Страницы без текстового слоя (сканы) будут автоматически распознаны через OCR.\n"
                "Восстановление обратно в PDF не поддерживается."
            )
            ttk.Label(frame, text=msg, justify="left", wraplength=440).pack(anchor="w", pady=(0, 14))
            btns = ttk.Frame(frame)
            btns.pack(fill="x")
            btn_export = ttk.Button(
                btns, text="Подготовить .md для LLM", command=lambda: self._pick("anonymize")
            )
            btn_export.pack(side="left", padx=(0, 8))
            ttk.Button(btns, text="Отмена", command=lambda: self._pick(None)).pack(side="right")
            btn_export.focus_set()
            self.bind("<Return>", lambda _e: self._pick("anonymize"))
        elif auto_mapping is not None:
            msg = (
                f"Найден файл маппинга:\n{auto_mapping.name}\n\n"
                "Восстановить исходные данные в новый файл с суффиксом «_recovered»?"
            )
            ttk.Label(frame, text=msg, justify="left", wraplength=440).pack(anchor="w", pady=(0, 14))
            btns = ttk.Frame(frame)
            btns.pack(fill="x")
            btn_recover = ttk.Button(btns, text="Восстановить", command=lambda: self._pick("recover_auto"))
            btn_recover.pack(side="left", padx=(0, 6))
            ttk.Button(btns, text="Другой mapping…", command=lambda: self._pick("recover_manual")).pack(
                side="left", padx=(0, 6)
            )
            ttk.Button(btns, text="Обезличить", command=lambda: self._pick("anonymize")).pack(
                side="left", padx=(0, 6)
            )
            ttk.Button(btns, text="Отмена", command=lambda: self._pick(None)).pack(side="right")
            btn_recover.focus_set()
            self.bind("<Return>", lambda _e: self._pick("recover_auto"))
        else:
            msg = (
                "Файл маппинга рядом не найден.\n\n"
                "Обезличить файл (режим pseudonymize) или восстановить его, выбрав .mapping вручную?"
            )
            ttk.Label(frame, text=msg, justify="left", wraplength=440).pack(anchor="w", pady=(0, 14))
            btns = ttk.Frame(frame)
            btns.pack(fill="x")
            btn_anon = ttk.Button(btns, text="Обезличить", command=lambda: self._pick("anonymize"))
            btn_anon.pack(side="left", padx=(0, 8))
            ttk.Button(btns, text="Восстановить", command=lambda: self._pick("recover_manual")).pack(
                side="left", padx=(0, 8)
            )
            ttk.Button(btns, text="Отмена", command=lambda: self._pick(None)).pack(side="right")
            btn_anon.focus_set()
            self.bind("<Return>", lambda _e: self._pick("anonymize"))

        self.bind("<Escape>", lambda _e: self._pick(None))
        self.protocol("WM_DELETE_WINDOW", lambda: self._pick(None))
        self._center_over(parent)

    def _center_over(self, parent: tk.Misc) -> None:
        self.update_idletasks()
        pw = parent.winfo_width()
        ph = parent.winfo_height()
        px = parent.winfo_rootx()
        py = parent.winfo_rooty()
        w = self.winfo_width()
        h = self.winfo_height()
        x = max(0, px + (pw - w) // 2)
        y = max(0, py + (ph - h) // 2)
        self.geometry(f"+{x}+{y}")

    def _pick(self, value: str | None) -> None:
        self.choice = value
        self.destroy()


class PiiProtectorApp(tk.Tk):
    def __init__(self, initial_path: Path | None = None) -> None:
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("760x560")
        self.minsize(640, 460)

        initial_file: Path | None = None
        if initial_path is not None and initial_path.is_file():
            initial_file = initial_path.resolve()
            initial_dir: Path | None = initial_file.parent
        else:
            initial_dir = initial_path

        self._current_dir = self._resolve_initial_dir(initial_dir)
        self._busy = False
        self._engine: PiiGuardEngine | None = None
        self._engine_ner_setting: bool | None = None
        self._recover_engine: PiiGuardEngine | None = None
        self._ocr_engine: RapidOcrEngine | None = None
        self._item_paths: dict[str, Path] = {}

        has_ner_deps = (
            importlib.util.find_spec("torch") is not None
            and importlib.util.find_spec("transformers") is not None
        )
        self._use_ner_var = tk.BooleanVar(value=has_ner_deps)
        self._drive_var = tk.StringVar()
        self._dir_var = tk.StringVar(value=str(self._current_dir))
        self._status_var = tk.StringVar(value="Выберите файл (двойной клик или кнопка «Выбрать файл…»)")

        self._build_ui()
        self._sync_drive_selector()
        self._refresh_listing()

        if not has_ner_deps:
            self._log_message(
                "NER-зависимости (torch/transformers) не найдены — активен режим «только правила». "
                "Для поиска ФИО/адресов/телефонов запустите `python install.py`."
            )

        if initial_file is not None:
            self.after(150, lambda p=initial_file: self._handle_selected_file(p))

    @staticmethod
    def _resolve_initial_dir(initial_dir: Path | None) -> Path:
        if initial_dir and initial_dir.is_dir():
            return initial_dir.resolve()
        docs = Path.home() / "Documents"
        if docs.is_dir():
            return docs.resolve()
        return Path.cwd().resolve()

    # ------------------------------------------------------------------ UI layout
    def _build_ui(self) -> None:
        root = ttk.Frame(self, padding=10)
        root.pack(fill="both", expand=True)

        # Строка навигации: диск + путь + кнопки
        nav = ttk.Frame(root)
        nav.pack(fill="x", pady=(0, 8))

        drives = _list_drives()
        if sys.platform == "win32":
            ttk.Label(nav, text="Диск:").pack(side="left", padx=(0, 4))
            self._drive_combo = ttk.Combobox(
                nav, textvariable=self._drive_var, values=drives, width=5, state="readonly"
            )
            self._drive_combo.pack(side="left", padx=(0, 8))
            self._drive_combo.bind("<<ComboboxSelected>>", self._on_drive_selected)
        else:
            self._drive_combo = None

        ttk.Label(nav, text="Папка:").pack(side="left", padx=(0, 4))
        self._dir_entry = ttk.Entry(nav, textvariable=self._dir_var)
        self._dir_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self._dir_entry.bind("<Return>", self._on_dir_entry_submit)

        self._btn_up = ttk.Button(nav, text="↑ Вверх", width=8, command=self._go_up)
        self._btn_up.pack(side="left", padx=(0, 4))

        self._btn_dir = ttk.Button(nav, text="Папка…", command=self._choose_directory)
        self._btn_dir.pack(side="left", padx=(0, 4))

        self._btn_file = ttk.Button(nav, text="Выбрать файл…", command=self._choose_file_dialog)
        self._btn_file.pack(side="left")

        # Список файлов в текущей папке
        list_frame = ttk.Frame(root)
        list_frame.pack(fill="both", expand=True)

        columns = ("name", "status", "size")
        self._tree = ttk.Treeview(list_frame, columns=columns, show="headings", selectmode="browse")
        self._tree.heading("name", text="Имя файла / папки")
        self._tree.heading("status", text="Статус")
        self._tree.heading("size", text="Размер")
        self._tree.column("name", width=400, anchor="w")
        self._tree.column("status", width=210, anchor="w")
        self._tree.column("size", width=90, anchor="e")

        yscroll = ttk.Scrollbar(list_frame, orient="vertical", command=self._tree.yview)
        self._tree.configure(yscrollcommand=yscroll.set)
        self._tree.pack(side="left", fill="both", expand=True)
        yscroll.pack(side="right", fill="y")

        self._tree.bind("<Double-1>", self._on_tree_activate)
        self._tree.bind("<Return>", self._on_tree_activate)

        # Панель действий и настроек
        controls = ttk.Frame(root)
        controls.pack(fill="x", pady=(8, 6))

        self._btn_process = ttk.Button(controls, text="Обработать выбранный", command=self._process_selected)
        self._btn_process.pack(side="left", padx=(0, 6))

        self._btn_refresh = ttk.Button(controls, text="Обновить", command=self._refresh_listing)
        self._btn_refresh.pack(side="left", padx=(0, 6))

        self._btn_open_dir = ttk.Button(controls, text="Открыть папку", command=self._open_current_dir)
        self._btn_open_dir.pack(side="left")

        self._chk_ner = ttk.Checkbutton(
            controls,
            text="NER-модель (ФИО, адреса, телефоны, URL)",
            variable=self._use_ner_var,
        )
        self._chk_ner.pack(side="right")

        # Прогресс и статус
        status_row = ttk.Frame(root)
        status_row.pack(fill="x", pady=(2, 6))

        ttk.Label(status_row, textvariable=self._status_var).pack(side="left", fill="x", expand=True)
        self._progress = ttk.Progressbar(status_row, mode="determinate", length=180)
        self._progress.pack(side="right")

        # Журнал операций
        log_frame = ttk.LabelFrame(root, text="Журнал", padding=4)
        log_frame.pack(fill="both", expand=False)

        self._log = tk.Text(log_frame, height=7, state="disabled", wrap="word", font=("Consolas", 9))
        log_scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self._log.yview)
        self._log.configure(yscrollcommand=log_scroll.set)
        self._log.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="right", fill="y")

    # ------------------------------------------------------------------ navigation
    def _sync_drive_selector(self) -> None:
        if self._drive_combo is None:
            return
        drive = os.path.splitdrive(str(self._current_dir))[0]
        if drive:
            self._drive_var.set(drive.upper() + "\\")

    def _set_dir(self, path: Path) -> None:
        try:
            resolved = path.resolve()
        except OSError as exc:
            messagebox.showerror("Ошибка доступа", f"Не удалось открыть папку:\n{exc}", parent=self)
            return
        if not resolved.is_dir():
            messagebox.showwarning("Папка не найдена", f"Директория не существует:\n{resolved}", parent=self)
            return
        self._current_dir = resolved
        self._dir_var.set(str(resolved))
        self._sync_drive_selector()
        self._refresh_listing()

    def _on_drive_selected(self, _event=None) -> None:
        drive = self._drive_var.get()
        if drive:
            self._set_dir(Path(drive))

    def _on_dir_entry_submit(self, _event=None) -> None:
        raw = self._dir_var.get().strip()
        if raw:
            self._set_dir(Path(raw))

    def _go_up(self) -> None:
        parent = self._current_dir.parent
        if parent != self._current_dir:
            self._set_dir(parent)

    def _choose_directory(self) -> None:
        chosen = filedialog.askdirectory(
            parent=self,
            initialdir=str(self._current_dir),
            title="Выберите директорию",
        )
        if chosen:
            self._set_dir(Path(chosen))

    def _choose_file_dialog(self) -> None:
        if self._busy:
            return
        chosen = filedialog.askopenfilename(
            parent=self,
            initialdir=str(self._current_dir),
            title="Выберите файл для обезличивания или восстановления",
            filetypes=_FILETYPES,
        )
        if not chosen:
            return
        file_path = Path(chosen)
        if file_path.parent.is_dir() and file_path.parent.resolve() != self._current_dir:
            self._set_dir(file_path.parent)
        self._handle_selected_file(file_path)

    def _open_current_dir(self) -> None:
        try:
            if sys.platform == "win32":
                os.startfile(str(self._current_dir))  # noqa: S606
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(self._current_dir)])  # noqa: S603, S607
            else:
                subprocess.Popen(["xdg-open", str(self._current_dir)])  # noqa: S603, S607
        except OSError as exc:
            messagebox.showerror("Ошибка", f"Не удалось открыть папку: {exc}", parent=self)

    def _refresh_listing(self) -> None:
        self._tree.delete(*self._tree.get_children())
        self._item_paths.clear()

        if self._current_dir.parent != self._current_dir:
            iid = self._tree.insert("", "end", values=("📁 ..", "Папка выше", ""))
            self._item_paths[iid] = self._current_dir.parent

        try:
            entries = list(self._current_dir.iterdir())
        except OSError as exc:
            self._log_message(f"Не удалось прочитать папку {self._current_dir}: {exc}")
            return

        dirs = sorted((e for e in entries if e.is_dir()), key=lambda p: p.name.lower())
        files = sorted(
            (e for e in entries if e.is_file() and is_supported_file(e)),
            key=lambda p: p.name.lower(),
        )

        for d in dirs:
            iid = self._tree.insert("", "end", values=(f"📁 {d.name}", "Папка", ""))
            self._item_paths[iid] = d

        for f in files:
            if is_image_file(f):
                status = "Скан (OCR) → .md для LLM"
            elif is_export_only_file(f):
                status = "PDF → .md для LLM"
            else:
                has_map = find_mapping_for(f) is not None
                status = "Найден .mapping → восстановление" if has_map else "Можно обезличить"
            try:
                size_str = _format_size(f.stat().st_size)
            except OSError:
                size_str = ""
            iid = self._tree.insert("", "end", values=(f"📄 {f.name}", status, size_str))
            self._item_paths[iid] = f

    def _on_tree_activate(self, _event=None) -> None:
        if self._busy:
            return
        self._process_selected()

    def _process_selected(self) -> None:
        if self._busy:
            return
        sel = self._tree.selection()
        if not sel:
            messagebox.showinfo("Файл не выбран", "Выберите файл в списке или нажмите «Выбрать файл…».", parent=self)
            return
        target = self._item_paths.get(sel[0])
        if target is None:
            return
        if target.is_dir():
            self._set_dir(target)
            return
        self._handle_selected_file(target)

    # ------------------------------------------------------------------ workflow
    def _handle_selected_file(self, file_path: Path) -> None:
        if not is_supported_file(file_path):
            exts = ", ".join(SUPPORTED_EXTENSIONS)
            messagebox.showwarning(
                "Неподдерживаемый формат",
                f"Файл «{file_path.name}» не поддерживается.\nПоддерживаемые форматы: {exts}",
                parent=self,
            )
            return

        auto_mapping = None if is_export_only_file(file_path) else find_mapping_for(file_path)
        dialog = _ActionDialog(self, file_path, auto_mapping)
        self.wait_window(dialog)
        choice = dialog.choice

        if choice is None:
            return
        if choice == "anonymize":
            self._run_anonymize(file_path)
        elif choice == "recover_auto" and auto_mapping is not None:
            self._run_recover(file_path, auto_mapping)
        elif choice == "recover_manual":
            chosen_map = filedialog.askopenfilename(
                parent=self,
                initialdir=str(file_path.parent),
                title="Выберите файл маппинга (.mapping)",
                filetypes=[
                    ("Файлы маппинга (*.mapping)", f"*{MAPPING_SUFFIX}"),
                    ("JSON (*.json)", "*.json"),
                    ("Все файлы", "*.*"),
                ],
            )
            if chosen_map:
                self._run_recover(file_path, Path(chosen_map))

    def _get_engine(self) -> PiiGuardEngine:
        want_ner = bool(self._use_ner_var.get())
        if self._engine is None or self._engine_ner_setting != want_ner:
            self._engine = PiiGuardEngine(ner=want_ner)
            self._engine_ner_setting = want_ner
        return self._engine

    def _get_recover_engine(self) -> PiiGuardEngine:
        """Для восстановления NER-модель не нужна: используем уже загруженный движок или лёгкий без NER."""
        if self._engine is not None and self._engine.is_loaded:
            return self._engine
        if self._recover_engine is None:
            self._recover_engine = PiiGuardEngine(ner=False)
        return self._recover_engine

    def _safe_after(self, callback) -> None:
        try:
            self.after(0, callback)
        except tk.TclError:
            pass

    def _set_busy(self, busy: bool, status_text: str = "") -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        for widget in (
            self._btn_up,
            self._btn_dir,
            self._btn_file,
            self._btn_process,
            self._btn_refresh,
            self._chk_ner,
            self._dir_entry,
        ):
            widget.configure(state=state)
        if self._drive_combo is not None:
            self._drive_combo.configure(state="disabled" if busy else "readonly")
        if status_text:
            self._status_var.set(status_text)
        if busy:
            self._progress.configure(mode="indeterminate")
            self._progress.start(12)
        else:
            self._progress.stop()
            self._progress.configure(mode="determinate", value=0)

    def _update_progress(self, done: int, total: int) -> None:
        def _apply() -> None:
            if not self._busy:
                return
            self._progress.stop()
            self._progress.configure(mode="determinate", maximum=max(1, total), value=done)
            self._status_var.set(f"Обработка фрагментов: {done}/{total}…")

        self._safe_after(_apply)

    def _log_message(self, text: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self._log.configure(state="normal")
        self._log.insert("end", f"[{ts}] {text}\n")
        self._log.see("end")
        self._log.configure(state="disabled")

    def _get_ocr_engine(self) -> RapidOcrEngine:
        if self._ocr_engine is None:
            self._ocr_engine = RapidOcrEngine()
        return self._ocr_engine

    def _update_status_text(self, text: str) -> None:
        def _apply() -> None:
            if self._busy:
                self._status_var.set(text)

        self._safe_after(_apply)

    def _run_anonymize(self, file_path: Path) -> None:
        engine = self._get_engine()
        ocr_engine = self._get_ocr_engine() if is_export_only_file(file_path) else None
        load_note = "" if engine.is_loaded else " (первый запуск может занять 5–20 сек на загрузку модели)"
        action_label = "Распознавание и обезличивание" if is_image_file(file_path) else "Обезличивание"
        self._set_busy(True, f"{action_label} {file_path.name}…{load_note}")
        self._log_message(f"Старт: {file_path.name}")

        def _worker() -> None:
            try:
                result = anonymize_file(
                    file_path,
                    engine,
                    ocr_engine=ocr_engine,
                    progress=self._update_progress,
                    status_cb=self._update_status_text,
                )
            except (EngineUnavailableError, OcrUnavailableError, FormatError, MappingError, OSError) as exc:
                self._safe_after(lambda e=exc: self._on_error("Ошибка обезличивания", e))
                return
            except Exception as exc:  # noqa: BLE001
                self._safe_after(lambda e=exc: self._on_error("Непредвиденная ошибка", e))
                return
            self._safe_after(lambda r=result: self._on_anonymize_done(r))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_anonymize_done(self, result: AnonymizeFileResult) -> None:
        self._set_busy(False, f"Готово: {result.output_path.name}")
        mode_str = "NER + правила" if result.stats.ner_enabled else "только правила"
        for warn in result.warnings:
            self._log_message(f"ВНИМАНИЕ: {warn}")

        if result.mapping_path is None:
            ocr_tag = ", OCR" if result.ocr_used else ""
            self._log_message(
                f"Подготовлен .md для LLM ({mode_str}{ocr_tag}): {result.output_path.name} | "
                f"найдено сущностей: {result.stats.entities_found}, уникальных тегов: {result.stats.unique_tags}"
            )
            self._refresh_listing()
            ocr_note = (
                "\n\nИспользовано распознавание текста (OCR): перед отправкой в LLM "
                "рекомендуется бегло проверить .md на возможные опечатки в ПДн."
                if result.ocr_used
                else ""
            )
            warn_block = ("\n\nВнимание:\n" + "\n".join(f"• {w}" for w in result.warnings)) if result.warnings else ""
            messagebox.showinfo(
                "Документ подготовлен для LLM",
                f"Обезличенный Markdown сохранён:\n{result.output_path.name}\n\n"
                f"Режим: {mode_str}{ocr_tag}\n"
                f"Найдено ПДн: {result.stats.entities_found} (уникальных тегов: {result.stats.unique_tags})\n\n"
                "Файл готов к передаче в LLM (исходный файл не изменён)."
                + ocr_note
                + warn_block,
                parent=self,
            )
            return

        self._log_message(
            f"Обезличено ({mode_str}): {result.output_path.name} | "
            f"найдено сущностей: {result.stats.entities_found}, уникальных тегов: {result.stats.unique_tags}"
        )
        self._log_message(f"Маппинг сохранён: {result.mapping_path.name}")
        self._refresh_listing()
        messagebox.showinfo(
            "Обезличивание завершено",
            f"Файл сохранён:\n{result.output_path.name}\n\n"
            f"Словарь соответствий:\n{result.mapping_path.name}\n\n"
            f"Режим: {mode_str}\n"
            f"Найдено ПДн: {result.stats.entities_found} (уникальных тегов: {result.stats.unique_tags})",
            parent=self,
        )

    def _run_recover(self, file_path: Path, mapping_path: Path) -> None:
        engine = self._get_recover_engine()
        load_note = "" if engine.is_loaded else " (инициализация pii-guard…)"
        self._set_busy(True, f"Восстановление {file_path.name}…{load_note}")
        self._log_message(f"Старт восстановления: {file_path.name} (маппинг: {mapping_path.name})")

        def _worker() -> None:
            try:
                result = recover_file(file_path, mapping_path, engine, progress=self._update_progress)
            except (EngineUnavailableError, FormatError, MappingError, OSError) as exc:
                self._safe_after(lambda e=exc: self._on_error("Ошибка восстановления", e))
                return
            except Exception as exc:  # noqa: BLE001
                self._safe_after(lambda e=exc: self._on_error("Непредвиденная ошибка", e))
                return
            self._safe_after(lambda r=result: self._on_recover_done(r))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_recover_done(self, result: RecoverFileResult) -> None:
        self._set_busy(False, f"Восстановлено: {result.output_path.name}")
        self._log_message(
            f"Восстановлен файл: {result.output_path.name} (записей в маппинге: {result.mapping_entries})"
        )
        self._refresh_listing()
        messagebox.showinfo(
            "Восстановление завершено",
            f"Восстановленный файл сохранён:\n{result.output_path.name}\n\n"
            f"Использован маппинг:\n{result.mapping_path.name}",
            parent=self,
        )

    def _on_error(self, title: str, exc: Exception) -> None:
        self._set_busy(False, f"Ошибка: {type(exc).__name__}")
        self._log_message(f"ОШИБКА: {exc}")
        messagebox.showerror(title, str(exc), parent=self)


def main() -> int:
    initial = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    app = PiiProtectorApp(initial_path=initial)
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
