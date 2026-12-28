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
from tkinter import filedialog, messagebox, simpledialog, ttk

from .custom_rules import (
    CustomReplaceConfig,
    CustomReplaceEngine,
    CustomSetStore,
    format_phrases_text,
    parse_phrases_text,
)
from .engine import EngineUnavailableError, PiiEngine, PiiGuardEngine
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
from .service import (
    AnonymizeFileResult,
    BatchResult,
    RecoverFileResult,
    anonymize_batch_files,
    anonymize_file,
    collect_folder_files,
    filter_batch_files,
    recover_batch_files,
    recover_file,
)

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

    def __init__(
        self,
        parent: tk.Misc,
        file_path: Path,
        auto_mapping: Path | None,
        *,
        mode_summary: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.title("Выберите действие")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self.choice: str | None = None

        frame = ttk.Frame(self, padding=16)
        frame.pack(fill="both", expand=True)

        ttk.Label(frame, text=f"Файл: {file_path.name}", font=("", 10, "bold")).pack(anchor="w")
        ttk.Label(frame, text=f"Папка: {file_path.parent}", foreground="#555").pack(anchor="w", pady=(2, 6))
        if mode_summary:
            ttk.Label(frame, text=mode_summary, foreground="#2b5b84", justify="left", wraplength=440).pack(
                anchor="w", pady=(0, 8)
            )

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


class _BatchActionDialog(tk.Toplevel):
    """Модальный диалог выбора действия для пачки файлов или папки."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        files: list[Path] | None = None,
        folder: Path | None = None,
        mode_summary: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.title("Массовая обработка")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self._folder = folder
        self._fixed_files = list(files) if files is not None else None
        self.choice: str | None = None
        self.selected_files: list[Path] = []

        self._recursive_var = tk.BooleanVar(value=False)
        self._max_depth_var = tk.IntVar(value=1)
        self._summary_var = tk.StringVar()

        frame = ttk.Frame(self, padding=16)
        frame.pack(fill="both", expand=True)

        if folder is not None:
            ttk.Label(frame, text=f"Папка: {folder.name}", font=("", 10, "bold")).pack(anchor="w")
            ttk.Label(frame, text=str(folder), foreground="#555").pack(anchor="w", pady=(2, 8))

            opts = ttk.Frame(frame)
            opts.pack(fill="x", pady=(0, 8))

            self._chk_recursive = ttk.Checkbutton(
                opts,
                text="Включая подпапки",
                variable=self._recursive_var,
                command=self._on_options_changed,
            )
            self._chk_recursive.pack(side="left")

            ttk.Label(opts, text="Макс. глубина:").pack(side="left", padx=(14, 4))
            self._spin_depth = ttk.Spinbox(
                opts,
                from_=1,
                to=20,
                width=4,
                textvariable=self._max_depth_var,
                state="disabled",
                command=self._on_options_changed,
            )
            self._spin_depth.pack(side="left")
            self._spin_depth.bind("<Return>", lambda _e: self._on_options_changed())
            self._spin_depth.bind("<FocusOut>", lambda _e: self._on_options_changed())
        else:
            count = len(self._fixed_files or [])
            ttk.Label(frame, text=f"Выбрано файлов: {count}", font=("", 10, "bold")).pack(anchor="w")
            if self._fixed_files:
                parents = {p.parent for p in self._fixed_files}
                if len(parents) == 1:
                    ttk.Label(frame, text=f"Папка: {next(iter(parents))}", foreground="#555").pack(
                        anchor="w", pady=(2, 8)
                    )
                else:
                    ttk.Label(frame, text=f"Папок: {len(parents)}", foreground="#555").pack(
                        anchor="w", pady=(2, 8)
                    )

        if mode_summary:
            ttk.Label(frame, text=mode_summary, foreground="#2b5b84", justify="left", wraplength=460).pack(
                anchor="w", pady=(0, 8)
            )

        ttk.Label(frame, textvariable=self._summary_var, justify="left", wraplength=460).pack(
            anchor="w", pady=(0, 14)
        )

        btns = ttk.Frame(frame)
        btns.pack(fill="x")

        self._btn_anonymize = ttk.Button(
            btns, text="Обезличить", command=lambda: self._pick("anonymize")
        )
        self._btn_anonymize.pack(side="left", padx=(0, 8))

        self._btn_recover = ttk.Button(
            btns, text="Восстановить", command=lambda: self._pick("recover")
        )
        self._btn_recover.pack(side="left", padx=(0, 8))

        ttk.Button(btns, text="Отмена", command=lambda: self._pick(None)).pack(side="right")

        self.bind("<Escape>", lambda _e: self._pick(None))
        self.protocol("WM_DELETE_WINDOW", lambda: self._pick(None))

        self._recalculate()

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

    def _get_max_depth(self) -> int:
        try:
            val = int(self._max_depth_var.get())
        except (tk.TclError, ValueError):
            val = 1
        val = max(1, min(20, val))
        self._max_depth_var.set(val)
        return val

    def _on_options_changed(self) -> None:
        if self._folder is not None:
            recursive = bool(self._recursive_var.get())
            self._spin_depth.configure(state="normal" if recursive else "disabled")
        self._recalculate()

    def _recalculate(self) -> None:
        if self._folder is not None:
            recursive = bool(self._recursive_var.get())
            depth = self._get_max_depth() if recursive else 0
            try:
                files = collect_folder_files(self._folder, recursive=recursive, max_depth=depth)
            except OSError as exc:
                self.selected_files = []
                self._summary_var.set(f"Не удалось прочитать папку: {exc}")
                self._btn_anonymize.configure(state="disabled", text="Обезличить (0)")
                self._btn_recover.configure(state="disabled", text="Восстановить (0)")
                return
        else:
            files = list(self._fixed_files or [])

        self.selected_files = files
        anon_ready, anon_skipped = filter_batch_files(files, action="anonymize")
        rec_ready, _rec_skipped = filter_batch_files(files, action="recover")
        export_only_count = sum(1 for p in anon_ready if is_export_only_file(p))

        lines = [
            f"Всего поддерживаемых файлов: {len(files)}",
            f"• К обезличиванию: {len(anon_ready)}"
            + (f" (пропущено уже обработанных/неподходящих: {len(anon_skipped)})" if anon_skipped else ""),
            f"• К восстановлению (найден .mapping): {len(rec_ready)}",
        ]
        if export_only_count:
            lines.append(
                f"\nИз них PDF/изображений: {export_only_count} — при обезличивании "
                "будут экспортированы в .md без .mapping (при восстановлении пропускаются)."
            )
        if not anon_ready and not rec_ready:
            lines.append("\nНет файлов, подходящих для обработки.")

        self._summary_var.set("\n".join(lines))
        self._btn_anonymize.configure(
            text=f"Обезличить ({len(anon_ready)})",
            state="normal" if anon_ready else "disabled",
        )
        self._btn_recover.configure(
            text=f"Восстановить ({len(rec_ready)})",
            state="normal" if rec_ready else "disabled",
        )

    def _pick(self, value: str | None) -> None:
        self.choice = value
        self.destroy()


class _CustomRulesDialog(tk.Toplevel):
    """Модальный диалог настройки «Своих замен» и управления сохранёнными наборами."""

    _NO_SET_LABEL = "— не выбран —"

    def __init__(
        self,
        parent: tk.Misc,
        store: CustomSetStore,
        current_config: CustomReplaceConfig,
    ) -> None:
        super().__init__(parent)
        self.title("Свои замены")
        self.minsize(520, 460)
        self.geometry("560x500")
        self.transient(parent)
        self.grab_set()

        self._store = store
        self.result: CustomReplaceConfig | None = None

        self._set_var = tk.StringVar()
        self._count_var = tk.StringVar()
        self._short_warn_var = tk.StringVar()
        self._only_custom_var = tk.BooleanVar(value=current_config.only_custom)
        self._whole_words_var = tk.BooleanVar(value=current_config.whole_words)
        self._case_sensitive_var = tk.BooleanVar(value=current_config.case_sensitive)
        self._normalize_quotes_var = tk.BooleanVar(value=current_config.normalize_quotes)

        frame = ttk.Frame(self, padding=14)
        frame.pack(fill="both", expand=True)

        # Строка управления сохранёнными наборами
        set_row = ttk.Frame(frame)
        set_row.pack(fill="x", pady=(0, 10))

        ttk.Label(set_row, text="Набор:").pack(side="left", padx=(0, 6))
        self._set_combo = ttk.Combobox(set_row, textvariable=self._set_var, state="readonly", width=24)
        self._set_combo.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self._set_combo.bind("<<ComboboxSelected>>", self._on_set_selected)

        self._btn_save = ttk.Button(set_row, text="Сохранить", command=self._save_current_set)
        self._btn_save.pack(side="left", padx=(0, 4))

        self._btn_save_as = ttk.Button(set_row, text="Сохранить как…", command=self._save_set_as)
        self._btn_save_as.pack(side="left", padx=(0, 4))

        self._btn_delete = ttk.Button(set_row, text="Удалить", command=self._delete_selected_set)
        self._btn_delete.pack(side="left")

        # Поле ввода слов и фраз
        hdr_row = ttk.Frame(frame)
        hdr_row.pack(fill="x", pady=(0, 4))
        ttk.Label(
            hdr_row,
            text="Слова и фразы для замены (по одной в строке, ищутся буквально):",
        ).pack(side="left")
        ttk.Label(hdr_row, textvariable=self._count_var, foreground="#555").pack(side="right")

        text_frame = ttk.Frame(frame)
        text_frame.pack(fill="both", expand=True)

        self._text = tk.Text(text_frame, height=10, wrap="word", font=("Consolas", 10))
        yscroll = ttk.Scrollbar(text_frame, orient="vertical", command=self._text.yview)
        self._text.configure(yscrollcommand=yscroll.set)
        self._text.pack(side="left", fill="both", expand=True)
        yscroll.pack(side="right", fill="y")
        self._text.bind("<KeyRelease>", self._on_text_changed)

        ttk.Label(frame, textvariable=self._short_warn_var, foreground="#9a6700").pack(
            anchor="w", pady=(4, 6)
        )

        # Параметры поиска
        opts = ttk.LabelFrame(frame, text="Параметры", padding=10)
        opts.pack(fill="x", pady=(0, 12))

        ttk.Checkbutton(
            opts,
            text="Заменять только эти фразы (отключить pii-guard)",
            variable=self._only_custom_var,
        ).pack(anchor="w", pady=(0, 4))
        ttk.Checkbutton(
            opts,
            text="Искать только целые слова",
            variable=self._whole_words_var,
        ).pack(anchor="w", pady=(0, 4))
        ttk.Checkbutton(
            opts,
            text="Учитывать регистр",
            variable=self._case_sensitive_var,
        ).pack(anchor="w", pady=(0, 4))
        ttk.Checkbutton(
            opts,
            text='Не различать разные типы кавычек (« = ")',
            variable=self._normalize_quotes_var,
        ).pack(anchor="w")

        # Нижние кнопки
        btns = ttk.Frame(frame)
        btns.pack(fill="x")

        ttk.Button(btns, text="Применить", command=self._apply).pack(side="left", padx=(0, 8))
        ttk.Button(btns, text="Очистить", command=self._clear_all).pack(side="left")
        ttk.Button(btns, text="Отмена", command=self._cancel).pack(side="right")

        self._text.insert("1.0", format_phrases_text(current_config.phrases))
        self._refresh_sets_combo(select_name=current_config.active_set_name)
        self._on_text_changed()

        self.bind("<Escape>", lambda _e: self._cancel())
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self._center_over(parent)
        self._text.focus_set()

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

    def _selected_set_name(self) -> str | None:
        val = self._set_var.get().strip()
        if not val or val == self._NO_SET_LABEL:
            return None
        return val

    def _refresh_sets_combo(self, *, select_name: str | None = None) -> None:
        names = self._store.list_names()
        self._set_combo.configure(values=[self._NO_SET_LABEL, *names])
        if select_name and select_name in names:
            self._set_var.set(select_name)
        else:
            self._set_var.set(self._NO_SET_LABEL)
        has_sel = self._selected_set_name() is not None
        self._btn_delete.configure(state="normal" if has_sel else "disabled")

    def _read_config(self) -> CustomReplaceConfig:
        raw = self._text.get("1.0", "end-1c")
        phrases = parse_phrases_text(raw)
        return CustomReplaceConfig(
            phrases=phrases,
            only_custom=bool(self._only_custom_var.get()),
            whole_words=bool(self._whole_words_var.get()),
            case_sensitive=bool(self._case_sensitive_var.get()),
            normalize_quotes=bool(self._normalize_quotes_var.get()),
            active_set_name=self._selected_set_name(),
        )

    def _on_text_changed(self, _event=None) -> None:
        phrases = parse_phrases_text(self._text.get("1.0", "end-1c"))
        self._count_var.set(f"Фраз: {len(phrases)}")
        short = [p for p in phrases if len(p) <= 2]
        if short:
            self._short_warn_var.set(
                "Внимание: короткие фразы (1–2 символа) могут давать лишние срабатывания."
            )
        else:
            self._short_warn_var.set("")

    def _on_set_selected(self, _event=None) -> None:
        name = self._selected_set_name()
        self._btn_delete.configure(state="normal" if name is not None else "disabled")
        if name is None:
            return
        cfg = self._store.get_set(name)
        if cfg is None:
            return
        self._text.delete("1.0", "end")
        self._text.insert("1.0", format_phrases_text(cfg.phrases))
        self._only_custom_var.set(cfg.only_custom)
        self._whole_words_var.set(cfg.whole_words)
        self._case_sensitive_var.set(cfg.case_sensitive)
        self._normalize_quotes_var.set(cfg.normalize_quotes)
        self._on_text_changed()

    def _save_current_set(self) -> None:
        name = self._selected_set_name()
        if name is None:
            self._save_set_as()
            return
        cfg = self._read_config()
        try:
            self._store.save_set(name, cfg)
        except (OSError, ValueError) as exc:
            messagebox.showerror("Ошибка сохранения", str(exc), parent=self)
            return
        self._refresh_sets_combo(select_name=name)
        messagebox.showinfo("Набор сохранён", f"Набор «{name}» обновлён.", parent=self)

    def _save_set_as(self) -> None:
        initial = self._selected_set_name() or ""
        name = simpledialog.askstring(
            "Сохранить набор",
            "Введите название набора «Своих замен»:",
            initialvalue=initial,
            parent=self,
        )
        if name is None:
            return
        clean = name.strip()
        if not clean or clean == self._NO_SET_LABEL:
            messagebox.showwarning("Некорректное название", "Введите другое название набора.", parent=self)
            return
        if self._store.get_set(clean) is not None and clean != initial:
            if not messagebox.askyesno(
                "Перезаписать набор?",
                f"Набор «{clean}» уже существует. Перезаписать его?",
                parent=self,
            ):
                return
        cfg = self._read_config()
        try:
            self._store.save_set(clean, cfg)
        except (OSError, ValueError) as exc:
            messagebox.showerror("Ошибка сохранения", str(exc), parent=self)
            return
        self._refresh_sets_combo(select_name=clean)

    def _delete_selected_set(self) -> None:
        name = self._selected_set_name()
        if name is None:
            return
        if not messagebox.askyesno(
            "Удалить набор?",
            f"Удалить сохранённый набор «{name}»?",
            parent=self,
        ):
            return
        try:
            self._store.delete_set(name)
        except OSError as exc:
            messagebox.showerror("Ошибка удаления", str(exc), parent=self)
            return
        self._refresh_sets_combo(select_name=None)

    def _clear_all(self) -> None:
        self._text.delete("1.0", "end")
        self._only_custom_var.set(False)
        self._refresh_sets_combo(select_name=None)
        self._on_text_changed()

    def _apply(self) -> None:
        cfg = self._read_config()
        if cfg.only_custom and not cfg.has_phrases:
            messagebox.showwarning(
                "Список фраз пуст",
                "Включена настройка «Заменять только эти фразы», но список фраз пуст.\n"
                "Добавьте хотя бы одну фразу или снимите галочку.",
                parent=self,
            )
            return
        try:
            self._store.set_last_config(cfg)
        except OSError:
            pass
        self.result = cfg
        self.destroy()

    def _cancel(self) -> None:
        self.result = None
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
        self._parent_item_id: str | None = None
        self._cancel_event: threading.Event | None = None
        self._batch_index = 0
        self._batch_total = 0
        self._batch_current_name = ""

        self._custom_store = CustomSetStore()
        self._custom_config = self._custom_store.last_config

        has_ner_deps = (
            importlib.util.find_spec("torch") is not None
            and importlib.util.find_spec("transformers") is not None
        )
        self._use_ner_var = tk.BooleanVar(value=has_ner_deps)
        self._drive_var = tk.StringVar()
        self._dir_var = tk.StringVar(value=str(self._current_dir))
        self._status_var = tk.StringVar(
            value="Выберите файл(ы) (Ctrl/Shift для нескольких) или папку для обработки"
        )

        self._build_ui()
        self._sync_custom_controls()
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

        self._btn_file = ttk.Button(nav, text="Выбрать файлы…", command=self._choose_file_dialog)
        self._btn_file.pack(side="left")

        # Список файлов в текущей папке
        list_frame = ttk.Frame(root)
        list_frame.pack(fill="both", expand=True)

        columns = ("name", "status", "size")
        self._tree = ttk.Treeview(list_frame, columns=columns, show="headings", selectmode="extended")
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
        self._tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        # Панель действий
        controls = ttk.Frame(root)
        controls.pack(fill="x", pady=(8, 4))

        self._btn_process = ttk.Button(
            controls, text="Обработать файлы", command=self._process_selected, state="disabled"
        )
        self._btn_process.pack(side="left", padx=(0, 6))

        self._btn_process_folder = ttk.Button(
            controls, text="Обработать папку", command=self._process_selected_folder, state="disabled"
        )
        self._btn_process_folder.pack(side="left", padx=(0, 6))

        self._btn_cancel = ttk.Button(
            controls, text="Отмена", command=self._cancel_batch, state="disabled"
        )
        self._btn_cancel.pack(side="left", padx=(0, 6))

        self._btn_refresh = ttk.Button(controls, text="Обновить", command=self._refresh_listing)
        self._btn_refresh.pack(side="left", padx=(0, 6))

        self._btn_open_dir = ttk.Button(controls, text="Открыть папку", command=self._open_current_dir)
        self._btn_open_dir.pack(side="left")

        # Панель настроек обезличивания
        settings_row = ttk.Frame(root)
        settings_row.pack(fill="x", pady=(0, 6))

        self._chk_ner = ttk.Checkbutton(
            settings_row,
            text="NER-модель (ФИО, адреса, телефоны, URL)",
            variable=self._use_ner_var,
        )
        self._chk_ner.pack(side="left")

        self._btn_custom = ttk.Button(
            settings_row, text="⚙ Свои замены", command=self._open_custom_rules
        )
        self._btn_custom.pack(side="right")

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
        chosen = filedialog.askopenfilenames(
            parent=self,
            initialdir=str(self._current_dir),
            title="Выберите один или несколько файлов для обработки",
            filetypes=_FILETYPES,
        )
        if not chosen:
            return
        paths = [Path(p) for p in chosen]
        if len(paths) == 1:
            file_path = paths[0]
            if file_path.parent.is_dir() and file_path.parent.resolve() != self._current_dir:
                self._set_dir(file_path.parent)
            self._handle_selected_file(file_path)
            return
        if paths[0].parent.is_dir() and paths[0].parent.resolve() != self._current_dir:
            self._set_dir(paths[0].parent)
        self._handle_selected_files(paths)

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
        self._parent_item_id = None

        if self._current_dir.parent != self._current_dir:
            iid = self._tree.insert("", "end", values=("📁 ..", "Папка выше", ""))
            self._item_paths[iid] = self._current_dir.parent
            self._parent_item_id = iid

        try:
            entries = list(self._current_dir.iterdir())
        except OSError as exc:
            self._log_message(f"Не удалось прочитать папку {self._current_dir}: {exc}")
            self._update_action_buttons()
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

        self._update_action_buttons()

    def _get_selected_files_and_dirs(self) -> tuple[list[Path], list[Path]]:
        files: list[Path] = []
        dirs: list[Path] = []
        for iid in self._tree.selection():
            if iid == self._parent_item_id:
                continue
            target = self._item_paths.get(iid)
            if target is None:
                continue
            if target.is_dir():
                dirs.append(target)
            elif target.is_file():
                files.append(target)
        return files, dirs

    def _on_tree_select(self, _event=None) -> None:
        self._update_action_buttons()

    def _update_action_buttons(self) -> None:
        if self._busy:
            self._btn_process.configure(state="disabled")
            self._btn_process_folder.configure(state="disabled")
            return
        files, dirs = self._get_selected_files_and_dirs()
        if len(files) == 1:
            self._btn_process.configure(text="Обработать файл", state="normal")
        elif len(files) > 1:
            self._btn_process.configure(text=f"Обработать файлы ({len(files)})", state="normal")
        else:
            self._btn_process.configure(text="Обработать файлы", state="disabled")

        if len(dirs) == 1 and not files:
            self._btn_process_folder.configure(state="normal")
        else:
            self._btn_process_folder.configure(state="disabled")

    def _on_tree_activate(self, _event=None) -> None:
        if self._busy:
            return
        sel = self._tree.selection()
        if not sel:
            return
        if len(sel) == 1:
            target = self._item_paths.get(sel[0])
            if target is not None and target.is_dir():
                self._set_dir(target)
                return
        self._process_selected()

    def _process_selected(self) -> None:
        if self._busy:
            return
        files, _dirs = self._get_selected_files_and_dirs()
        if not files:
            return
        if len(files) == 1:
            self._handle_selected_file(files[0])
        else:
            self._handle_selected_files(files)

    def _process_selected_folder(self) -> None:
        if self._busy:
            return
        files, dirs = self._get_selected_files_and_dirs()
        if len(dirs) != 1 or files:
            return
        self._handle_selected_folder(dirs[0])

    def _open_custom_rules(self) -> None:
        if self._busy:
            return
        dialog = _CustomRulesDialog(self, self._custom_store, self._custom_config)
        self.wait_window(dialog)
        if dialog.result is not None:
            self._custom_config = dialog.result
            self._sync_custom_controls()
            self._log_message(self._current_mode_summary() or "Свои замены очищены (используется только pii-guard).")
        elif (
            self._custom_config.active_set_name
            and self._custom_store.get_set(self._custom_config.active_set_name) is None
        ):
            self._custom_config = CustomReplaceConfig(
                phrases=self._custom_config.phrases,
                only_custom=self._custom_config.only_custom,
                whole_words=self._custom_config.whole_words,
                case_sensitive=self._custom_config.case_sensitive,
                normalize_quotes=self._custom_config.normalize_quotes,
                active_set_name=None,
            )
            self._sync_custom_controls()

    def _sync_custom_controls(self) -> None:
        cfg = self._custom_config
        if cfg.only_custom:
            label = f"⚙ Свои замены ({len(cfg.phrases)}) · только они"
        elif cfg.has_phrases:
            label = f"⚙ Свои замены ({len(cfg.phrases)})"
        else:
            label = "⚙ Свои замены"
        self._btn_custom.configure(text=label)
        self._chk_ner.configure(state="disabled" if (self._busy or cfg.only_custom) else "normal")

    def _current_mode_summary(self) -> str | None:
        cfg = self._custom_config
        if cfg.only_custom:
            set_hint = f", набор «{cfg.active_set_name}»" if cfg.active_set_name else ""
            return f"Режим: только свои замены ({len(cfg.phrases)} фр.{set_hint}, pii-guard отключён)"
        if cfg.has_phrases:
            base = "NER + правила" if self._use_ner_var.get() else "только правила"
            set_hint = f", набор «{cfg.active_set_name}»" if cfg.active_set_name else ""
            return f"Режим: pii-guard ({base}) + свои замены ({len(cfg.phrases)} фр.{set_hint})"
        return None

    def _handle_selected_files(self, files: list[Path]) -> None:
        dialog = _BatchActionDialog(self, files=files, mode_summary=self._current_mode_summary())
        self.wait_window(dialog)
        if dialog.choice == "anonymize":
            self._run_batch_anonymize(dialog.selected_files)
        elif dialog.choice == "recover":
            self._run_batch_recover(dialog.selected_files)

    def _handle_selected_folder(self, folder: Path) -> None:
        dialog = _BatchActionDialog(self, folder=folder, mode_summary=self._current_mode_summary())
        self.wait_window(dialog)
        if dialog.choice == "anonymize":
            self._run_batch_anonymize(dialog.selected_files)
        elif dialog.choice == "recover":
            self._run_batch_recover(dialog.selected_files)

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
        dialog = _ActionDialog(
            self,
            file_path,
            auto_mapping,
            mode_summary=self._current_mode_summary(),
        )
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

    def _build_anonymize_engine(self, cfg: CustomReplaceConfig) -> tuple[PiiEngine, bool]:
        """Возвращает (engine, needs_model_load) с учётом настроек «Своих замен»."""
        if cfg.only_custom:
            return CustomReplaceEngine(None, cfg), False
        base = self._get_engine()
        if cfg.has_phrases:
            return CustomReplaceEngine(base, cfg), not base.is_loaded
        return base, not base.is_loaded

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

    def _set_busy(self, busy: bool, status_text: str = "", *, cancellable: bool = False) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        for widget in (
            self._btn_up,
            self._btn_dir,
            self._btn_file,
            self._btn_refresh,
            self._btn_custom,
            self._dir_entry,
        ):
            widget.configure(state=state)
        self._chk_ner.configure(state="disabled" if (busy or self._custom_config.only_custom) else "normal")
        if self._drive_combo is not None:
            self._drive_combo.configure(state="disabled" if busy else "readonly")
        self._btn_cancel.configure(state="normal" if (busy and cancellable) else "disabled")
        self._update_action_buttons()
        if status_text:
            self._status_var.set(status_text)
        if busy:
            self._progress.configure(mode="indeterminate")
            self._progress.start(12)
        else:
            self._progress.stop()
            self._progress.configure(mode="determinate", value=0)
            self._cancel_event = None
            self._batch_index = 0
            self._batch_total = 0
            self._batch_current_name = ""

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
        cfg = self._custom_config
        if cfg.only_custom and not cfg.has_phrases:
            messagebox.showwarning(
                "Список фраз пуст",
                "Включён режим «только свои замены», но список фраз пуст.\n"
                "Откройте «⚙ Свои замены» и добавьте фразы или снимите галочку.",
                parent=self,
            )
            return
        engine, needs_load = self._build_anonymize_engine(cfg)
        ocr_engine = self._get_ocr_engine() if is_export_only_file(file_path) else None
        load_note = " (первый запуск может занять 5–20 сек на загрузку модели)" if needs_load else ""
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
            self._safe_after(lambda r=result, c=cfg: self._on_anonymize_done(r, c))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_anonymize_done(
        self,
        result: AnonymizeFileResult,
        custom_cfg: CustomReplaceConfig | None = None,
    ) -> None:
        self._set_busy(False, f"Готово: {result.output_path.name}")
        if custom_cfg is not None and custom_cfg.only_custom:
            mode_str = f"только свои замены ({len(custom_cfg.phrases)} фр.)"
        else:
            mode_str = "NER + правила" if result.stats.ner_enabled else "только правила"
            if custom_cfg is not None and custom_cfg.has_phrases:
                mode_str += f" + свои замены ({len(custom_cfg.phrases)} фр.)"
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

    def _cancel_batch(self) -> None:
        if self._cancel_event is not None and not self._cancel_event.is_set():
            self._cancel_event.set()
            self._btn_cancel.configure(state="disabled")
            self._status_var.set("Отмена после завершения текущего файла…")
            self._log_message("Запрошена отмена пакетной обработки…")

    def _update_batch_file_progress(self, idx: int, total: int, file_path: Path) -> None:
        def _apply() -> None:
            if not self._busy:
                return
            self._batch_index = idx
            self._batch_total = total
            self._batch_current_name = file_path.name
            self._progress.stop()
            self._progress.configure(
                mode="determinate",
                maximum=max(1, total * 100),
                value=(idx - 1) * 100,
            )
            self._status_var.set(f"Файл {idx}/{total}: {file_path.name}…")

        self._safe_after(_apply)

    def _update_batch_item_progress(self, done: int, total: int) -> None:
        def _apply() -> None:
            if not self._busy or self._batch_total <= 0:
                return
            frac = min(1.0, done / max(1, total))
            overall = (self._batch_index - 1) * 100 + int(frac * 100)
            self._progress.stop()
            self._progress.configure(
                mode="determinate",
                maximum=max(1, self._batch_total * 100),
                value=overall,
            )
            self._status_var.set(
                f"Файл {self._batch_index}/{self._batch_total}: "
                f"{self._batch_current_name} (фрагмент {done}/{total})…"
            )

        self._safe_after(_apply)

    def _update_batch_status_text(self, text: str) -> None:
        def _apply() -> None:
            if not self._busy:
                return
            if self._batch_total > 0:
                self._status_var.set(
                    f"Файл {self._batch_index}/{self._batch_total}: {self._batch_current_name} — {text}"
                )
            else:
                self._status_var.set(text)

        self._safe_after(_apply)

    def _run_batch_anonymize(self, files: list[Path]) -> None:
        cfg = self._custom_config
        if cfg.only_custom and not cfg.has_phrases:
            messagebox.showwarning(
                "Список фраз пуст",
                "Включён режим «только свои замены», но список фраз пуст.\n"
                "Откройте «⚙ Свои замены» и добавьте фразы или снимите галочку.",
                parent=self,
            )
            return

        ready, _skipped = filter_batch_files(files, action="anonymize")
        if not ready:
            messagebox.showinfo(
                "Нет файлов для обработки",
                "Среди выбранных нет файлов, подходящих для обезличивания.",
                parent=self,
            )
            return

        engine, needs_load = self._build_anonymize_engine(cfg)
        needs_ocr = any(is_export_only_file(p) for p in ready)
        ocr_engine = self._get_ocr_engine() if needs_ocr else None
        cancel_event = threading.Event()
        self._cancel_event = cancel_event

        load_note = " (инициализация модели…)" if needs_load else ""
        self._set_busy(
            True,
            f"Пакетное обезличивание ({len(ready)} ф.)…{load_note}",
            cancellable=True,
        )
        mode_note = self._current_mode_summary()
        self._log_message(
            f"Старт пакетного обезличивания: {len(ready)} файл(ов)"
            + (f" ({mode_note})" if mode_note else "")
        )

        def _on_item_done(res: AnonymizeFileResult) -> None:
            ocr_tag = ", OCR" if res.ocr_used else ""
            self._safe_after(
                lambda r=res, tag=ocr_tag: self._log_message(
                    f"  OK{tag}: {r.source_path.name} → {r.output_path.name} "
                    f"(ПДн: {r.stats.entities_found}, тегов: {r.stats.unique_tags})"
                )
            )

        def _on_item_error(path: Path, exc: Exception) -> None:
            self._safe_after(
                lambda p=path, e=exc: self._log_message(f"  ОШИБКА [{p.name}]: {e}")
            )

        def _worker() -> None:
            batch_res = anonymize_batch_files(
                files,
                engine,
                ocr_engine=ocr_engine,
                cancel_event=cancel_event,
                file_progress=self._update_batch_file_progress,
                item_progress=self._update_batch_item_progress,
                status_cb=self._update_batch_status_text,
                on_item_done=_on_item_done,
                on_item_error=_on_item_error,
            )
            self._safe_after(lambda r=batch_res: self._on_batch_done(r))

        threading.Thread(target=_worker, daemon=True).start()

    def _run_batch_recover(self, files: list[Path]) -> None:
        ready, _skipped = filter_batch_files(files, action="recover")
        if not ready:
            messagebox.showinfo(
                "Нет файлов для восстановления",
                "Среди выбранных нет файлов с найденным .mapping.",
                parent=self,
            )
            return

        engine = self._get_recover_engine()
        cancel_event = threading.Event()
        self._cancel_event = cancel_event

        load_note = "" if engine.is_loaded else " (инициализация pii-guard…)"
        self._set_busy(
            True,
            f"Пакетное восстановление ({len(ready)} ф.)…{load_note}",
            cancellable=True,
        )
        self._log_message(f"Старт пакетного восстановления: {len(ready)} файл(ов)")

        def _on_item_done(res: RecoverFileResult) -> None:
            self._safe_after(
                lambda r=res: self._log_message(
                    f"  OK: {r.source_path.name} → {r.output_path.name} "
                    f"(записей в маппинге: {r.mapping_entries})"
                )
            )

        def _on_item_error(path: Path, exc: Exception) -> None:
            self._safe_after(
                lambda p=path, e=exc: self._log_message(f"  ОШИБКА [{p.name}]: {e}")
            )

        def _worker() -> None:
            batch_res = recover_batch_files(
                files,
                engine,
                cancel_event=cancel_event,
                file_progress=self._update_batch_file_progress,
                item_progress=self._update_batch_item_progress,
                on_item_done=_on_item_done,
                on_item_error=_on_item_error,
            )
            self._safe_after(lambda r=batch_res: self._on_batch_done(r))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_batch_done(self, result: BatchResult) -> None:
        action_title = "Обезличивание" if result.action == "anonymize" else "Восстановление"
        status_prefix = "Отменено" if result.cancelled else "Готово"
        summary_line = (
            f"{status_prefix}: обработано {len(result.succeeded)}, "
            f"ошибок {len(result.errors)}, пропущено {len(result.skipped)}"
        )
        self._set_busy(False, summary_line)
        self._log_message(f"Пакетная обработка завершена — {summary_line}")
        self._refresh_listing()

        lines = [
            f"Обработано успешно: {len(result.succeeded)}",
            f"Пропущено: {len(result.skipped)}",
            f"Ошибок: {len(result.errors)}",
        ]
        if result.cancelled:
            lines.append("\nОбработка была остановлена пользователем.")
        if result.errors:
            preview = "\n".join(f"• {p.name}: {msg}" for p, msg in result.errors[:5])
            extra = f"\n… и ещё {len(result.errors) - 5} (см. журнал)" if len(result.errors) > 5 else ""
            lines.append(f"\nОшибки:\n{preview}{extra}")

        messagebox.showinfo(
            f"{action_title} завершено" if not result.cancelled else f"{action_title} отменено",
            "\n".join(lines),
            parent=self,
        )


def main() -> int:
    initial = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    app = PiiProtectorApp(initial_path=initial)
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
