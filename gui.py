"""Windows front end for the same recording and analysis commands as the CLI."""

import json
from pathlib import Path
import queue
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import profile as profiles
from simulate import PRESETS, seconds


CONFIG = Path(__file__).with_name(".gui-settings.json")
CLI = Path(__file__).with_name("simulate.py")
FIELDS = {
    "initial": ("Initial duration", "0"), "initial_speed": ("Initial speed", "max"),
    "live_seconds": ("Live seconds", "15"), "live_speed": ("Live speed", "1"),
    "width": ("Width", ""), "height": ("Height", ""), "fps": ("FPS", ""),
    "codec": ("Codec", ""), "bitrate": ("Video kbps", ""), "gop": ("GOP frames", ""),
    "bframes": ("B frames", ""), "audio_tracks": ("Audio tracks", ""),
    "audio_bitrate": ("Audio kbps", ""), "max_gib": ("Limit (GiB)", "1"),
    "output_root": ("Output folder", str(CLI.parent / "runs")),
}


class Window:
    def __init__(self, root):
        self.root = root
        self.root.title("OBS Recording Simulator")
        self.root.minsize(630, 450)
        self.events = queue.Queue()
        self.run = None
        self.output = None
        self.running = False
        self.closing = False
        try:
            config = json.loads(CONFIG.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            config = {}
        self.inputs = {key: tk.StringVar(value=config.get(key, default))
                       for key, (_, default) in FIELDS.items()}
        self.profile = tk.StringVar()
        self.preset = tk.StringVar(value=config.get("preset", "lightweight"))
        self.backend = tk.StringVar(value=config.get("backend", "obs"))
        self.status = tk.StringVar(value="Ready")
        panel = ttk.Frame(root, padding=14)
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(1, weight=1)
        panel.columnconfigure(3, weight=1)
        self.choice(panel, 0, "Backend", self.backend, ("obs", "ffmpeg"), 0)
        self.choice(panel, 0, "Preset", self.preset, list(PRESETS), 2)
        try:
            options = [""] + sorted(item.name for item in profiles.profile_root().iterdir()
                                    if (item / "basic.ini").is_file())
        except OSError:
            options = [""]
        self.choice(panel, 1, "OBS profile", self.profile, options, 0)
        ttk.Button(panel, text="Preview profile", command=self.preview).grid(row=1, column=2, columnspan=2, sticky="ew")
        for i, (key, (label, _)) in enumerate(FIELDS.items()):
            row, column = 2 + i // 2, (i % 2) * 2
            ttk.Label(panel, text=label).grid(row=row, column=column, sticky="w", padx=(0, 8), pady=3)
            entry = ttk.Entry(panel, textvariable=self.inputs[key])
            if key == "output_root":
                entry.grid(row=row, column=1, columnspan=2, sticky="ew")
                ttk.Button(panel, text="Browse…", command=self.choose_folder).grid(row=row, column=3, sticky="ew")
            else:
                entry.grid(row=row, column=column + 1, sticky="ew", padx=(0, 8))
        bar = ttk.Frame(panel)
        bar.grid(row=10, column=0, columnspan=4, sticky="ew", pady=(10, 8))
        self.start_button = ttk.Button(bar, text="Start", command=self.start)
        self.start_button.pack(side="left")
        self.controls = {}
        for action in ("pause", "resume", "stop", "abort"):
            button = ttk.Button(bar, text=action.title(), command=lambda value=action: self.control(value))
            button.pack(side="left")
            self.controls[action] = button
        self.report = ttk.Button(bar, text="Export JSON…", state="disabled", command=self.export)
        self.report.pack(side="right")
        ttk.Label(panel, textvariable=self.status, wraplength=600).grid(row=11, column=0, columnspan=4, sticky="w")
        self.details = tk.Text(panel, wrap="word", height=6, padx=6, pady=5, state="disabled")
        self.details.grid(row=12, column=0, columnspan=4, sticky="nsew", pady=(6, 0))
        panel.rowconfigure(12, weight=1)
        self.enable_controls()
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(80, self.refresh)

    @staticmethod
    def choice(panel, row, label, field, options, column):
        ttk.Label(panel, text=label).grid(row=row, column=column, sticky="w", pady=3)
        ttk.Combobox(panel, textvariable=field, values=options, state="readonly").grid(
            row=row, column=column + 1, sticky="ew", padx=(0, 8))

    def show(self, message):
        self.details.configure(state="normal")
        self.details.insert("end", message + "\n")
        self.details.see("end")
        self.details.configure(state="disabled")

    def choose_folder(self):
        folder = filedialog.askdirectory()
        if folder:
            self.inputs["output_root"].set(folder)

    def preview(self):
        try:
            profile = profiles.load(profiles.profile_root(), self.profile.get())
            self.show(json.dumps(profile, ensure_ascii=False, indent=2))
        except (OSError, ValueError) as error:
            messagebox.showerror("Profile", str(error))

    def command(self, args, kind):
        def run():
            try:
                process = subprocess.Popen([sys.executable, str(CLI), *args], text=True, encoding="utf-8",
                                           errors="replace", stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                           creationflags=subprocess.CREATE_NO_WINDOW)
                with process.stdout:
                    for line in process.stdout:
                        try:
                            self.events.put((kind, json.loads(line)))
                        except ValueError:
                            self.events.put((kind, dict(event="message", message=line.strip())))
                self.events.put((kind, dict(event="exit", code=process.wait())))
            except OSError as error:
                self.events.put((kind, dict(event="message", message=str(error))))
                self.events.put((kind, dict(event="exit", code=2)))
        threading.Thread(target=run, daemon=True).start()

    def start(self):
        values = {key: value.get().strip() for key, value in self.inputs.items()}
        try:
            cap = float(values["max_gib"])
            selected = profiles.load(profiles.profile_root(), self.profile.get())["settings"] if self.profile.get() else {}
            settings = {**PRESETS[self.preset.get()], **selected}
            bitrate = int(values["bitrate"] or settings["bitrate"])
            tracks = int(values["audio_tracks"] or settings["audio_tracks"])
            audio = int(values["audio_bitrate"] or settings["audio_bitrate"])
            total = None if values["live_seconds"] == "unlimited" else seconds(values["initial"]) + seconds(values["live_seconds"])
            estimate = f"Estimated size {total * (bitrate + tracks * audio) * 125 * 1.02 / 1024**3:.2f} GiB." if total is not None else "Unlimited duration."
        except (OSError, ValueError) as error:
            messagebox.showerror("Settings", str(error))
            return
        if cap > 1 and not messagebox.askyesno("Confirm disk usage", f"{estimate}\nAllow up to {cap:.2f} GiB?"):
            return
        args = ["generate", "--preset", self.preset.get(), "--backend", self.backend.get()]
        if cap > 1:
            args.append("--allow-large")
        if self.profile.get():
            args += ["--profile", self.profile.get()]
        for key, value in values.items():
            if value:
                args += ["--" + key.replace("_", "-"), value]
        try:
            CONFIG.write_text(json.dumps(dict(values, preset=self.preset.get(), backend=self.backend.get()),
                                         indent=2) + "\n", encoding="utf-8")
        except OSError as error:
            self.show(str(error))
        self.run = self.output = None
        self.running = True
        self.report.configure(state="disabled")
        self.status.set(estimate + " Preparing seed.")
        self.enable_controls()
        self.command(args, "generate")

    def enable_controls(self):
        self.start_button.configure(state="disabled" if self.running else "normal")
        for action, button in self.controls.items():
            active = self.running and self.run and (self.backend.get() == "obs" or action in ("stop", "abort"))
            button.configure(state="normal" if active else "disabled")

    def control(self, action):
        if action == "abort" and not messagebox.askyesno("Abort", "Terminate the test muxer without finalizing its file?"):
            return
        if self.run:
            if action == "stop":
                (self.run / "stop").touch()
            else:
                self.command(["control", str(self.run), action], "control")

    def export(self):
        path = filedialog.asksaveasfilename(defaultextension=".json", filetypes=[("JSON", "*.json")])
        if path and self.output:
            self.command(["analyze", str(self.output), "--json", path], "export")

    def refresh(self):
        while not self.events.empty():
            kind, data = self.events.get_nowait()
            if not isinstance(data, dict):
                continue
            event = data.get("event")
            if kind == "generate" and event == "created":
                self.run = Path(data["run"])
                self.output = Path(data["output"])
                self.show(str(self.output))
                self.enable_controls()
                if self.closing:
                    self.control("stop")
            elif kind == "generate" and event == "sample":
                wall, media = data["seconds"], data.get("media_seconds")
                media_text = f"  Media {media:.1f} s  Average {media / wall:.1f}×" if media is not None and wall > 0 else ""
                self.status.set(f"Elapsed {wall:.1f} s  {data['observed_bytes'] / 1024**2:.1f} MiB{media_text}")
            elif kind == "generate" and event == "exit":
                self.running = False
                self.enable_controls()
                self.report.configure(state="normal" if self.output and self.output.is_file() else "disabled")
                if self.closing:
                    self.root.destroy()
                    return
            elif event in ("message", "error", "finished", "live", "paused", "resumed"):
                summary = data.get("message") or data.get("reason") or event
                self.status.set(str(summary))
                self.show(str(summary))
            elif kind == "export" and event == "exit" and data["code"] == 0:
                self.show("Report saved.")
        self.root.after(80, self.refresh)

    def close(self):
        if self.running:
            self.closing = True
            self.control("stop")
        else:
            self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    Window(root)
    root.mainloop()
