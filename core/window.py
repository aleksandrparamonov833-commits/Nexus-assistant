"""Main-thread desktop interface for NEXUS."""

from collections import deque
from tkinter import Canvas, messagebox

import customtkinter as ctk


BACKGROUND = "#080F1A"
PANEL = "#101D2B"
BORDER = "#22374B"
TEXT = "#EDF5FC"
MUTED = "#A1B5C9"
ACCENT = "#54E8E1"
BLUE = "#65ADFF"

STATUSES = {
    "starting": ("Запускаюсь…", MUTED),
    "waiting": ("Ожидание «Нексус»…", ACCENT),
    "listening": ("Слушаю команду…", ACCENT),
    "thinking": ("Думаю…", BLUE),
    "speaking": ("Говорю…", BLUE),
    "paused": ("Пауза", MUTED),
    "error": ("Проверьте журнал", "#FFB28A"),
}


class NexusWindow(ctk.CTk):
    def __init__(self, *, toggle, minimize, exit_app) -> None:
        ctk.set_appearance_mode("dark")
        super().__init__(fg_color=BACKGROUND)
        self.title("NEXUS")
        self.geometry("760x640")
        self.minsize(640, 540)
        self.protocol("WM_DELETE_WINDOW", minimize)
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)
        self.turns: deque[str] = deque(maxlen=40)

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=30, pady=(24, 16))
        ctk.CTkLabel(header, text="NEXUS", text_color=TEXT,
                     font=("Segoe UI", 31, "bold")).pack(anchor="w")
        ctk.CTkLabel(header, text="Голосовой помощник", text_color=MUTED,
                     font=("Segoe UI", 13)).pack(anchor="w")

        status = ctk.CTkFrame(self, fg_color=PANEL, border_color=BORDER, border_width=1, corner_radius=16)
        status.grid(row=1, column=0, sticky="ew", padx=30)
        status.grid_columnconfigure(0, weight=1)
        self.status_label = ctk.CTkLabel(status, text="", text_color=ACCENT,
                                         font=("Segoe UI", 19, "bold"))
        self.status_label.grid(row=0, column=0, sticky="w", padx=20, pady=(15, 0))
        self.mic_label = ctk.CTkLabel(status, text="Микрофон выключен", text_color=MUTED,
                                      font=("Segoe UI", 12))
        self.mic_label.grid(row=1, column=0, sticky="w", padx=20, pady=(0, 15))
        self.meter = Canvas(status, width=144, height=50, background=PANEL, highlightthickness=0)
        self.meter.grid(row=0, column=1, rowspan=2, padx=(0, 20))
        self.bars = [self.meter.create_rectangle(8 + i * 11, 24, 14 + i * 11, 26,
                                                 fill=BORDER, outline="") for i in range(12)]

        tabs = ctk.CTkTabview(self, fg_color=PANEL, border_width=1, border_color=BORDER,
                              segmented_button_fg_color=BACKGROUND,
                              segmented_button_selected_color="#146469",
                              segmented_button_selected_hover_color="#1B787C")
        tabs.grid(row=2, column=0, sticky="nsew", padx=30, pady=(12, 14))
        self.dialog = self._textbox(tabs.add("Диалог"))
        self.dialog.tag_config("user", foreground=BLUE)
        self.dialog.tag_config("assistant", foreground=ACCENT)
        self._replace_text(self.dialog, "Скажите «Нексус» и дождитесь звукового сигнала.")
        self.logs = self._textbox(tabs.add("Журнал"))

        controls = ctk.CTkFrame(self, fg_color="transparent")
        controls.grid(row=3, column=0, sticky="ew", padx=30, pady=(0, 24))
        controls.grid_columnconfigure(2, weight=1)
        self.toggle_button = ctk.CTkButton(controls, text="Пауза", command=toggle,
                                          height=40, fg_color=ACCENT, hover_color="#89EEE9",
                                          text_color=BACKGROUND, font=("Segoe UI", 13, "bold"))
        self.toggle_button.grid(row=0, column=0, sticky="w", padx=(0, 10))
        ctk.CTkButton(controls, text="Свернуть в трей", command=minimize, height=40,
                      fg_color=PANEL, border_width=1, border_color=BORDER,
                      hover_color=BORDER).grid(row=0, column=1, sticky="w")
        ctk.CTkButton(controls, text="Выход", command=exit_app, width=88, height=40,
                      fg_color=PANEL, border_width=1, border_color=BORDER,
                      hover_color=BORDER).grid(row=0, column=3, sticky="e")
        self.set_status("starting", active=True)

    @staticmethod
    def _textbox(parent) -> ctk.CTkTextbox:
        box = ctk.CTkTextbox(parent, fg_color=PANEL, text_color=TEXT, wrap="word",
                             font=("Segoe UI", 15), padx=10, pady=10, state="disabled")
        box.pack(fill="both", expand=True)
        return box

    @staticmethod
    def _replace_text(box: ctk.CTkTextbox, text: str) -> None:
        box.configure(state="normal")
        box.delete("1.0", "end")
        box.insert("end", text)
        box.configure(state="disabled")

    def set_status(self, status: str, *, active: bool) -> None:
        label, color = STATUSES[status]
        self.status_label.configure(text=label, text_color=color)
        mic_active = status in {"waiting", "listening", "speaking"}
        self.mic_label.configure(text="Микрофон активен" if mic_active else "Микрофон выключен")
        self.toggle_button.configure(text="Пауза" if active else "Слушать")
        if not mic_active:
            self.show_level(0.0, False)

    def show_level(self, level: float, mic_active: bool) -> None:
        # Raw RMS comes from the same frames as the recognizer and never affects capture.
        lit = max(1, round(min(1.0, (level * 100.0) ** 0.45) * len(self.bars))) if mic_active else 0
        for index, bar in enumerate(self.bars):
            height = 3 + 17 * (index + 1) / len(self.bars) if index < lit else 2
            self.meter.coords(bar, 8 + index * 11, 25 - height, 14 + index * 11, 25 + height)
            self.meter.itemconfigure(bar, fill=ACCENT if index < lit else BORDER)

    def add_turn(self, role: str, text: str) -> None:
        if not self.turns:
            self._replace_text(self.dialog, "")
        discard = len(self.turns) == self.turns.maxlen
        entry = f"{'Вы' if role == 'user' else 'NEXUS'}\n{text}\n\n"
        self.dialog.configure(state="normal")
        if discard:
            lines = self.turns[0].count("\n")
            self.dialog.delete("1.0", f"{lines + 1}.0")
        self.turns.append(entry)
        title, message = entry.split("\n", 1)
        self.dialog.insert("end", title + "\n", role)
        self.dialog.insert("end", message)
        self.dialog.see("end")
        self.dialog.configure(state="disabled")

    def add_logs(self, entries: list[str]) -> None:
        self.logs.configure(state="normal")
        self.logs.insert("end", "\n".join(entries) + "\n")
        line_count = int(self.logs.index("end-1c").split(".")[0])
        if line_count > 600:
            self.logs.delete("1.0", f"{line_count - 499}.0")
        self.logs.see("end")
        self.logs.configure(state="disabled")

    def confirm_power(self, prompt: str) -> bool:
        return messagebox.askyesno("NEXUS", prompt, parent=self, default=messagebox.NO)
