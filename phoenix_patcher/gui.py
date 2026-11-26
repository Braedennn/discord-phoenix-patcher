from __future__ import annotations

import queue
import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, font, messagebox, ttk

from .core import (
    TOOL_VERSION,
    Inspection,
    PatchResult,
    PatchState,
    PhoenixPatcher,
    discover_executable,
)

BACKGROUND = "#090b10"
SURFACE = "#10141b"
SURFACE_RAISED = "#151a23"
CONTROL = "#1b212c"
BORDER = "#252c38"
TEXT = "#f5f3ff"
MUTED = "#969ead"
DIM = "#687283"
ACCENT = "#8b5cf6"
ACCENT_HOVER = "#9d71f8"
ACCENT_DISABLED = "#3c3154"
GREEN = "#55d6a5"
GREEN_SURFACE = "#10281f"
RED = "#ff7d8a"
RED_SURFACE = "#2b151b"
AMBER = "#f2bd6b"
AMBER_SURFACE = "#2a2114"


def resource_path(relative: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / relative


class PhoenixPatcherApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.events: queue.Queue = queue.Queue()
        self.busy = False
        self.current_inspection: Inspection | None = None
        self.path_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Finding your Phoenix installation")
        self.status_detail_var = tk.StringVar(value="This only takes a moment.")
        self.status_pill_var = tk.StringVar(value="INSPECTING")
        self.build_var = tk.StringVar(value="0.1.0.2208")
        self.backup_var = tk.StringVar(value="Checking…")
        self.hash_var = tk.StringVar(value="Calculating…")
        self.busy_var = tk.StringVar(value="LOCAL ONLY  •  NO CREDENTIALS")
        self.buttons: dict[str, tk.Button] = {}
        self.logo_image: tk.PhotoImage | None = None
        self.icon_image: tk.PhotoImage | None = None
        self._configure_window()
        self._build_ui()
        self._load_branding()
        try:
            self.path_var.set(str(discover_executable()))
        except Exception:
            pass
        self._append_log("Ready. Changes are verified before and after they are applied.")
        self.root.after(100, self.refresh)
        self.root.after(100, self._poll_events)

    def _configure_window(self) -> None:
        self.root.title("Phoenix Patcher")
        self.root.geometry("880x790")
        self.root.minsize(780, 720)
        self.root.configure(bg=BACKGROUND)
        self.root.protocol("WM_DELETE_WINDOW", self.root.destroy)

        self.ui_font = font.Font(family="Segoe UI Variable Text", size=10)
        self.ui_small = font.Font(family="Segoe UI Variable Text", size=9)
        self.ui_semibold = font.Font(family="Segoe UI Variable Text Semibold", size=10)
        self.title_font = font.Font(family="Segoe UI Variable Display", size=27, weight="bold")
        self.heading_font = font.Font(family="Segoe UI Variable Display", size=14, weight="bold")
        self.mono_font = font.Font(family="Cascadia Mono", size=9)

        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TEntry", fieldbackground=CONTROL, foreground=TEXT, bordercolor=BORDER)
        style.configure("TEntry", lightcolor=CONTROL, darkcolor=CONTROL, padding=11)
        style.map(
            "TEntry",
            bordercolor=[("focus", ACCENT)],
            lightcolor=[("focus", ACCENT)],
            darkcolor=[("focus", ACCENT)],
        )
        style.configure(
            "Phoenix.Horizontal.TProgressbar",
            troughcolor=SURFACE,
            background=ACCENT,
            bordercolor=SURFACE,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
            thickness=2,
        )

    def _load_branding(self) -> None:
        logo_path = resource_path("assets/eni-logo.png")
        try:
            self.icon_image = tk.PhotoImage(file=str(logo_path))
            self.logo_image = self.icon_image.subsample(4, 4)
            self.root.iconphoto(True, self.icon_image)
            self.logo_label.configure(image=self.logo_image)
            self.logo_label.pack(side="left", padx=(0, 15), before=self.wordmark)
        except tk.TclError:
            pass

    def _label(self, parent: tk.Widget, text: str = "", **kwargs) -> tk.Label:
        options = {
            "bg": parent.cget("bg") if isinstance(parent, (tk.Frame, tk.Label)) else BACKGROUND,
            "fg": TEXT,
            "font": self.ui_font,
            "anchor": "w",
            "justify": "left",
        }
        options.update(kwargs)
        return tk.Label(parent, text=text, **options)

    def _build_ui(self) -> None:
        accent_line = tk.Frame(self.root, bg=ACCENT, height=2)
        accent_line.pack(fill="x")

        container = tk.Frame(self.root, bg=BACKGROUND, padx=34, pady=26)
        container.pack(fill="both", expand=True)

        header = tk.Frame(container, bg=BACKGROUND)
        header.pack(fill="x")
        brand = tk.Frame(header, bg=BACKGROUND)
        brand.pack(side="left", fill="x", expand=True)
        self.logo_label = self._label(brand)
        wordmark = tk.Frame(brand, bg=BACKGROUND)
        wordmark.pack(side="left", fill="x", expand=True)
        self.wordmark = wordmark
        self._label(
            wordmark,
            "PHOENIX PATCHER",
            font=self.ui_semibold,
            fg=TEXT,
        ).pack(anchor="w")
        self._label(
            wordmark,
            "CLIENT CARE, SIMPLIFIED",
            font=("Segoe UI Variable Text", 8),
            fg=DIM,
        ).pack(anchor="w", pady=(3, 0))
        version = self._label(
            header,
            f"  v{TOOL_VERSION}  ",
            font=self.ui_small,
            fg="#c8b7fb",
            bg=SURFACE_RAISED,
            padx=8,
            pady=6,
        )
        version.pack(side="right")

        hero = tk.Frame(container, bg=BACKGROUND)
        hero.pack(fill="x", pady=(30, 22))
        self._label(hero, "Phoenix, without the friction.", font=self.title_font).pack(anchor="w")
        self._label(
            hero,
            "Persistent client fixes. Careful backups. A clean way back.",
            fg=MUTED,
            font=("Segoe UI Variable Text", 11),
        ).pack(anchor="w", pady=(7, 0))

        status_card = tk.Frame(
            container,
            bg=SURFACE,
            padx=22,
            pady=20,
            highlightbackground=BORDER,
            highlightthickness=1,
        )
        status_card.pack(fill="x")
        status_top = tk.Frame(status_card, bg=SURFACE)
        status_top.pack(fill="x")
        self.status_dot = tk.Label(status_top, text="●", bg=SURFACE, fg=AMBER, font=self.ui_font)
        self.status_dot.pack(side="left", padx=(0, 8))
        self._label(status_top, textvariable=self.status_var, font=self.heading_font).pack(side="left")
        self.status_pill = self._label(
            status_top,
            textvariable=self.status_pill_var,
            font=("Segoe UI Variable Text Semibold", 8),
            fg=AMBER,
            bg=AMBER_SURFACE,
            padx=9,
            pady=4,
        )
        self.status_pill.pack(side="right")
        self._label(status_card, textvariable=self.status_detail_var, fg=MUTED).pack(
            anchor="w", pady=(7, 18), padx=(21, 0)
        )

        stats = tk.Frame(status_card, bg=SURFACE)
        stats.pack(fill="x")
        for index, (caption, variable) in enumerate(
            (("SUPPORTED BUILD", self.build_var), ("ORIGINAL BACKUP", self.backup_var), ("EXECUTABLE HASH", self.hash_var))
        ):
            column = tk.Frame(stats, bg=SURFACE)
            column.grid(row=0, column=index, sticky="w", padx=(0, 44 if index < 2 else 0))
            self._label(column, caption, font=("Segoe UI Variable Text", 8), fg=DIM).pack(anchor="w")
            self._label(column, textvariable=variable, font=self.mono_font, fg=MUTED).pack(
                anchor="w", pady=(5, 0)
            )

        install_section = tk.Frame(container, bg=BACKGROUND)
        install_section.pack(fill="x", pady=(24, 0))
        self._label(
            install_section,
            "INSTALLATION",
            font=("Segoe UI Variable Text Semibold", 8),
            fg=DIM,
        ).pack(anchor="w", pady=(0, 8))
        path_row = tk.Frame(install_section, bg=BACKGROUND)
        path_row.pack(fill="x")
        self.path_entry = ttk.Entry(path_row, textvariable=self.path_var, font=self.mono_font)
        self.path_entry.pack(side="left", fill="x", expand=True, ipady=2)
        self.path_entry.bind("<KeyRelease>", lambda _event: self._invalidate_status())
        self._button(path_row, "detect", "Auto-detect", self.detect, kind="ghost").pack(
            side="left", padx=(8, 0)
        )
        self._button(path_row, "browse", "Browse", self.browse, kind="ghost").pack(
            side="left", padx=(8, 0)
        )

        actions = tk.Frame(container, bg=BACKGROUND)
        actions.pack(fill="x", pady=(20, 0))
        self._button(actions, "patch", "Apply fixes   →", self.patch, kind="accent").pack(
            side="left", fill="x", expand=True, ipady=3
        )
        self._button(actions, "restore", "Restore original", self.restore, kind="secondary").pack(
            side="left", padx=(10, 0), ipady=3
        )
        self._button(actions, "launch", "Launch Phoenix", self.launch, kind="secondary").pack(
            side="left", padx=(10, 0), ipady=3
        )
        self._button(actions, "refresh", "↻", self.refresh, kind="ghost", width=4).pack(
            side="left", padx=(10, 0), ipady=3
        )

        self._label(
            container,
            "Close Phoenix completely before applying or restoring fixes.",
            fg=DIM,
            font=self.ui_small,
        ).pack(anchor="w", pady=(10, 0))

        activity_header = tk.Frame(container, bg=BACKGROUND)
        activity_header.pack(fill="x", pady=(24, 8))
        self._label(
            activity_header,
            "ACTIVITY",
            font=("Segoe UI Variable Text Semibold", 8),
            fg=DIM,
        ).pack(side="left")
        self._label(activity_header, textvariable=self.busy_var, fg=MUTED, font=self.ui_small).pack(
            side="right"
        )
        self.progress = ttk.Progressbar(
            container,
            mode="indeterminate",
            style="Phoenix.Horizontal.TProgressbar",
        )
        # The progress track is shown only while an operation is running.

        self.log = tk.Text(
            container,
            height=5,
            bg=SURFACE,
            fg=MUTED,
            insertbackground=TEXT,
            relief="flat",
            highlightbackground=BORDER,
            highlightthickness=1,
            padx=15,
            pady=12,
            font=self.mono_font,
            state="disabled",
            wrap="word",
            selectbackground=ACCENT,
            spacing1=2,
            spacing3=2,
        )
        self.log.pack(fill="both", expand=True)

    def _button(
        self,
        parent: tk.Widget,
        name: str,
        text: str,
        command,
        *,
        kind: str = "secondary",
        width: int | None = None,
    ) -> tk.Button:
        palette = {
            "accent": (ACCENT, ACCENT_HOVER, "#ffffff", ACCENT_DISABLED),
            "secondary": (CONTROL, "#252d3b", TEXT, "#171b23"),
            "ghost": (BACKGROUND, SURFACE_RAISED, MUTED, BACKGROUND),
        }
        background, active, foreground, disabled = palette[kind]
        button = tk.Button(
            parent,
            name=name,
            text=text,
            command=command,
            bg=background,
            fg=foreground,
            activebackground=active,
            activeforeground=TEXT if kind != "ghost" else TEXT,
            disabledforeground=DIM if kind != "accent" else "#8d82a7",
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER if kind != "accent" else ACCENT,
            highlightcolor=ACCENT,
            padx=16,
            pady=10,
            font=self.ui_semibold if kind == "accent" else self.ui_small,
            cursor="hand2",
            width=width or 0,
        )
        button.bind("<Enter>", lambda _event: self._button_hover(button, active))
        button.bind("<Leave>", lambda _event: self._button_hover(button, background))
        button._phoenix_default = background  # type: ignore[attr-defined]
        button._phoenix_disabled = disabled  # type: ignore[attr-defined]
        self.buttons[name] = button
        return button

    @staticmethod
    def _button_hover(button: tk.Button, color: str) -> None:
        if str(button.cget("state")) != "disabled":
            button.configure(bg=color)

    def _invalidate_status(self) -> None:
        self.current_inspection = None
        self.status_var.set("Installation path changed")
        self.status_detail_var.set("Refresh to inspect the selected executable.")
        self.status_pill_var.set("REFRESH")
        self.status_dot.configure(fg=AMBER)
        self.status_pill.configure(fg=AMBER, bg=AMBER_SURFACE)
        self._update_buttons()

    def detect(self) -> None:
        try:
            self.path_var.set(str(discover_executable()))
            self._append_log("Detected the default Discord Phoenix installation.")
        except Exception as error:
            messagebox.showerror("Phoenix not found", str(error), parent=self.root)
        self.refresh()

    def browse(self) -> None:
        selected = filedialog.askopenfilename(
            parent=self.root,
            title="Select Discord Phoenix",
            filetypes=[("Discord Phoenix", "Discord.exe"), ("Executables", "*.exe")],
        )
        if selected:
            self.path_var.set(selected)
            self.refresh()

    def refresh(self) -> None:
        self._start("refresh")

    def patch(self) -> None:
        self._start("patch")

    def restore(self) -> None:
        self._start("restore")

    def launch(self) -> None:
        self._start("launch")

    def _start(self, action: str) -> None:
        if self.busy:
            return
        path = Path(self.path_var.get().strip().strip('"'))
        if not str(path) or str(path) == ".":
            messagebox.showerror("Path required", "Select Phoenix app\\Discord.exe first.", parent=self.root)
            return
        self.busy = True
        self.busy_var.set(
            {
                "refresh": "Verifying installation…",
                "patch": "Applying and verifying fixes…",
                "restore": "Restoring the original…",
                "launch": "Launching Phoenix…",
            }[action]
        )
        self.progress.pack(fill="x", pady=(0, 8), before=self.log)
        self.progress.start(12)
        self._update_buttons()
        threading.Thread(target=self._worker, args=(action, path), daemon=True).start()

    def _worker(self, action: str, path: Path) -> None:
        try:
            patcher = PhoenixPatcher(path)
            if action == "refresh":
                result: Inspection | PatchResult | None = patcher.inspect()
                message = "Installation status refreshed."
            elif action == "patch":
                result = patcher.patch()
                message = result.message
            elif action == "restore":
                result = patcher.restore()
                message = result.message
            else:
                patcher.launch()
                result = None
                message = "Phoenix launch requested."
            self.events.put(("done", action, result, message))
        except Exception as error:
            self.events.put(("error", action, None, str(error)))

    def _poll_events(self) -> None:
        try:
            while True:
                kind, action, result, message = self.events.get_nowait()
                self.busy = False
                self.busy_var.set("LOCAL ONLY  •  NO CREDENTIALS")
                self.progress.stop()
                self.progress.pack_forget()
                if kind == "error":
                    self._append_log(message)
                    messagebox.showerror("Phoenix Patcher", message, parent=self.root)
                else:
                    if isinstance(result, PatchResult):
                        self._update_inspection(result.inspection)
                    elif isinstance(result, Inspection):
                        self._update_inspection(result)
                    self._append_log(message)
                    if action in ("patch", "restore"):
                        messagebox.showinfo("Phoenix Patcher", message, parent=self.root)
                self._update_buttons()
        except queue.Empty:
            pass
        self.root.after(100, self._poll_events)

    def _update_inspection(self, inspection: Inspection) -> None:
        self.current_inspection = inspection
        presentation = {
            PatchState.MISSING: (
                "Phoenix wasn't found",
                "Select the Discord.exe inside your Phoenix app folder.",
                "NOT FOUND",
                RED,
                RED_SURFACE,
            ),
            PatchState.CLEAN: (
                "Ready when you are",
                "The supported installation is verified and ready for its fixes.",
                "READY",
                AMBER,
                AMBER_SURFACE,
            ),
            PatchState.PATCHED: (
                "Everything is in place",
                "Your fixes are verified and will remain active after restarts.",
                "ALL FIXED",
                GREEN,
                GREEN_SURFACE,
            ),
            PatchState.UNKNOWN: (
                "This build needs a closer look",
                "The executable does not match this release. Nothing has been changed.",
                "UNSUPPORTED",
                RED,
                RED_SURFACE,
            ),
        }
        title, detail, pill, color, surface = presentation[inspection.state]
        if inspection.running_pids:
            detail = "Phoenix is currently running. Close it completely to change the installation."
        self.status_var.set(title)
        self.status_detail_var.set(detail)
        self.status_pill_var.set(pill)
        self.status_dot.configure(fg=color)
        self.status_pill.configure(fg=color, bg=surface)
        self.backup_var.set("Verified ✓" if inspection.backup_valid else "Not available")
        self.hash_var.set(
            f"{inspection.sha256[:12]}…{inspection.sha256[-6:]}" if inspection.sha256 else "Not available"
        )

    def _update_buttons(self) -> None:
        for button in self.buttons.values():
            button.configure(state="disabled" if self.busy else "normal")
        inspection = self.current_inspection
        if not self.busy:
            if inspection is None:
                for name in ("patch", "restore", "launch"):
                    self.buttons[name].configure(state="disabled")
            else:
                running = bool(inspection.running_pids)
                if inspection.state not in (PatchState.CLEAN, PatchState.PATCHED) or running:
                    self.buttons["patch"].configure(state="disabled")
                if inspection.state != PatchState.PATCHED or running or not inspection.backup_valid:
                    self.buttons["restore"].configure(state="disabled")
                if inspection.state == PatchState.MISSING or running:
                    self.buttons["launch"].configure(state="disabled")
        for button in self.buttons.values():
            color = (
                button._phoenix_default  # type: ignore[attr-defined]
                if str(button.cget("state")) == "normal"
                else button._phoenix_disabled  # type: ignore[attr-defined]
            )
            button.configure(bg=color)

    def _append_log(self, message: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.log.configure(state="normal")
        self.log.insert("end", f"{timestamp}   {message}\n")
        self.log.see("end")
        self.log.configure(state="disabled")


def run() -> None:
    root = tk.Tk()
    PhoenixPatcherApp(root)
    root.mainloop()
