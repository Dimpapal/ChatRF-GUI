#!/usr/bin/env python3
"""ChatRF desktop launcher. Run with Python 3.9+ and Tk.

Usage: python3 chatrf_gui.py [path/to/ChatRF]
The launcher starts the stock ChatRF scripts in a private working directory.
Save Settings writes the INIs used by normal terminal launches.
"""

import argparse
import ast
import configparser
from datetime import datetime
import hashlib
import io
import json
import math
import os
from pathlib import Path
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import wave


DEFAULT_PROJECT = Path("/Users/dimpap/Desktop/ChatRF/ChatRF")
MODES = {
    "Repeater": ("repeater.py", "RepeaterConfig", "config.ini"),
    "AI Mode": ("aimode.py", "AIConfig", "aimode_config.ini"),
}
FEATURES = {
    "Audio repeat": "--no-audio-repeat",
    "Roger beep": "--no-roger",
    "CW identification": "--no-cw-id",
    "Voice identification": "--no-voice-id",
    "DTMF listening": "--no-dtmf",
    "GPIO PTT": "--no-ptt",
}
COMMANDS = {
    "*": "Start or cancel the AI assistant",
    "#": "Play the spoken command menu",
    "0": "Play repeater information",
    "1": "Announce the time and date",
    "2": "Read the local weather",
    "3": "Report HF band conditions",
    "4": "Read a random fun fact",
    "5": "Look up a spoken callsign",
    "6": "Predict a satellite pass",
    "7": "Play a random meme sound",
    **{key: "Available to custom modules" for key in "89ABCD"},
}
SOUNDS = {
    "AI activation": "ai_mode_file",
    "AI loading loop": "loading_file",
    "AI ready chime": "ding_file",
    "AI timeout / end of session": "timeout_file",
    "Spoken DTMF menu": "menu_file",
    "Spoken station information": "repeater_info_file",
    "Callsign lookup prompt": "callsign_prompt_file",
}
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
LOG_LINE = re.compile(r"^(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d) - (\w+) - (.*)$")
BACKGROUND = "#11161c"
PANEL = "#192129"
FIELD = "#11181f"
BORDER = "#354451"
HOVER = "#2b3d49"
TEXT = "#eef4f6"
MUTED = "#a9b9c5"
ACCENT = "#83dfca"
WARNING = "#f4ce90"
ERROR = "#ffadad"


def config_text(parser):
    buffer = io.StringIO()
    parser.write(buffer)
    return buffer.getvalue()


def write_file(path, data, backup=False):
    """Replace a file atomically and retain a byte-for-byte copy on request."""
    old = path.read_bytes() if path.exists() else None
    if old == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup and old is not None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        copy = path.with_name(f"{path.name}.{stamp}.bak")
        write_file(copy, old)
    descriptor, temporary = tempfile.mkstemp(prefix=".chatrf-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def schema(source, class_name):
    """Read ChatRF's default literals without importing its audio dependencies."""
    tree = ast.parse(source.read_bytes(), filename=str(source))
    definition = next(node for node in tree.body
                      if isinstance(node, ast.ClassDef) and node.name == class_name)
    creator = next(node for node in definition.body if isinstance(node, ast.FunctionDef)
                   and node.name == "_create_default_config")
    defaults = {}
    for statement in creator.body:
        if isinstance(statement, ast.Assign) and isinstance(statement.targets[0], ast.Subscript):
            defaults[ast.literal_eval(statement.targets[0].slice)] = ast.literal_eval(statement.value)
    types = {}
    for call in ast.walk(definition):
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
            continue
        if call.func.attr not in ("getint", "getfloat", "getboolean") or len(call.args) < 2:
            continue
        section, option = call.args[:2]
        if isinstance(section, ast.Constant) and isinstance(option, ast.Constant):
            types[section.value, option.value] = call.func.attr
    return defaults, types


def parse_ini(data):
    parser = configparser.ConfigParser()
    if data is not None:
        parser.read_string(data.decode("utf-8-sig"))
    return parser


def repository_path(root, value):
    path = Path(value).expanduser()
    return path if path.is_absolute() else root / path


def state_directory(root):
    if sys.platform == "darwin":
        base = Path.home() / "Library/Application Support"
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home()))
    else:
        base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    key = hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
    return base / "ChatRF Launcher" / key


def console_is_running(root):
    """Find a stock console process using this checkout on macOS and Linux."""
    if os.name == "nt":
        return False
    root = root.resolve()
    report = subprocess.run(["/bin/ps", "-axo", "pid=,command="],
                            capture_output=True, text=True, timeout=1, check=True)
    for line in report.stdout.splitlines():
        pid, _, command = line.strip().partition(" ")
        if not re.search(r"(?:^|/)python(?:[0-9.]+|w)?(?:\s|$)", command, re.I):
            continue
        try:
            arguments = shlex.split(command)
        except ValueError:
            continue
        scripts = [Path(arg) for arg in arguments[1:] if Path(arg).name in
                   ("repeater.py", "aimode.py", "ptt_audio_monitor.py")]
        if not scripts:
            continue
        if all(path.is_absolute() for path in scripts):
            if any(path.resolve().parent == root for path in scripts):
                return True
            continue
        try:
            if sys.platform == "darwin":
                cwd = subprocess.run(
                    ["/usr/sbin/lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"],
                    capture_output=True, text=True, timeout=1,
                )
                directories = [Path(item[1:]) for item in cwd.stdout.splitlines()
                               if item.startswith("n")]
            else:
                directories = [Path(os.readlink(f"/proc/{pid}/cwd"))]
        except (OSError, subprocess.SubprocessError):
            continue
        if any((directory / script).resolve().parent == root
               for directory in directories for script in scripts):
            return True
    return False


def lock_instance(state):
    state.mkdir(parents=True, exist_ok=True)
    handle = (state / "launcher.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise RuntimeError("The launcher is already open for this ChatRF folder.") from None
    return handle


def launch_flags(features, disabled, repeater):
    result = [flag for label, flag in FEATURES.items()
              if not features[label] or (label == "GPIO PTT" and os.name == "nt")]
    if disabled:
        result.extend(["--disable-dtmf", *sorted(disabled)])
    # The stock CLI ignores zero-valued overrides. The snapshot INI also holds these values.
    for option in ("audio_boost", "threshold"):
        value = repeater.get("Audio", option)
        if float(value):
            result.extend(["--" + option.replace("_", "-"), value])
    return result


def make_runtime(project, runtime, state, configs, prompt, sounds, memes):
    """Prepare a copy of the active settings and selected audio for the stock scripts."""
    for filename in project.glob("*.py"):
        if filename.name != Path(__file__).name:
            shutil.copyfile(filename, runtime / filename.name)
    for name in ("modules", "locales", "audio/system", "config/prompts"):
        if (project / name).is_dir():
            shutil.copytree(project / name, runtime / name, ignore=shutil.ignore_patterns(
                "__pycache__", "*.bak"))
    for name in ("audio/temp", "audio/memes", "flags", "logs", "config/settings"):
        (runtime / name).mkdir(parents=True, exist_ok=True)
    for filename in memes:
        shutil.copyfile(project / "audio/memes" / filename, runtime / "audio/memes" / filename)

    silent = runtime / "audio/system/gui-silence.wav"
    silent.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(silent), "wb") as sound:
        sound.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        sound.writeframes(b"\x00\x00" * 800)
    if prompt is not None:
        prompt_file = runtime / "config/prompts/gui-active-prompt.txt"
        prompt_file.parent.mkdir(parents=True, exist_ok=True)
        prompt_file.write_text(prompt, encoding="utf-8")

    def runtime_path(value, persistent=False, seed=False):
        original = repository_path(project, value).resolve()
        try:
            relative = original.relative_to(project)
        except ValueError:
            digest = hashlib.sha256(os.fsencode(original)).hexdigest()[:12]
            relative = Path("external") / digest / original.name
        destination = (state if persistent else runtime) / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if seed and original.is_file() and not destination.exists():
            shutil.copyfile(original, destination)
        return str(destination)

    for mode, ini in configs.items():
        ini = parse_ini(config_text(ini).encode("utf-8"))
        # This data is retained across launcher sessions, even when the working directory is removed.
        for section, option in (
            ("Weather", "cache_file"), ("Satellite", "tle_cache_file"),
            ("Callsign", "radioid_local_file"), ("Callsign", "database_file"),
            ("Paths", "context_file"),
        ):
            if ini.has_option(section, option):
                value = ini.get(section, option)
                ini.set(section, option, runtime_path(value, persistent=True, seed=True).replace("%", "%%"))
        for option in ("cancel_file", "ai_ready_file", "ready_file", "output_file"):
            if ini.has_option("Paths", option):
                value = ini.get("Paths", option)
                ini.set("Paths", option, runtime_path(value).replace("%", "%%"))

        for section, option in (("Piper", "model_path"), ("Database", "fun_facts_file")):
            if ini.has_option(section, option):
                value = ini.get(section, option)
                ini.set(section, option, str(repository_path(project, value)).replace("%", "%%"))

        if mode == "Repeater":
            for label, option in SOUNDS.items():
                target = repository_path(project, ini.get("Paths", option)) if sounds[label] else silent
                ini.set("Paths", option, str(target).replace("%", "%%"))
        elif prompt is not None:
            ini.set("Paths", "system_prompt_file", str(prompt_file).replace("%", "%%"))
        else:
            target = repository_path(project, ini.get("Paths", "system_prompt_file"))
            ini.set("Paths", "system_prompt_file", str(target).replace("%", "%%"))
        (runtime / "config/settings" / MODES[mode][2]).write_text(config_text(ini), encoding="utf-8")


class Settings:
    def __init__(self, project, state, master):
        self.project = project
        self.state = state
        self.master = master
        self.fields = {}
        self.defaults = {}
        self.types = {}
        self.originals = {}
        self.paths = {}
        self.initial_fields = {}
        for mode, (script, class_name, name) in MODES.items():
            defaults, types = schema(project / script, class_name)
            self.defaults[mode] = defaults
            self.types[mode] = types
            self.paths[mode] = project / "config/settings" / name
            self.fields[mode] = {}
            self.read_mode(mode)

    def read_mode(self, mode):
        path = self.paths[mode]
        data = path.read_bytes() if path.exists() else None
        self.originals[mode] = data
        original = parse_ini(data)
        editable = {}
        for section, options in self.defaults[mode].items():
            for option, default in options.items():
                editable[section, option] = original.get(section, option, raw=True, fallback=default)
        editable.update({("DEFAULT", key): value for key, value in original.defaults().items()})
        for section in original.sections():
            for option, value in original.items(section, raw=True):
                editable[section, option] = value
        for key in self.fields[mode].keys() - editable.keys():
            del self.fields[mode][key]
        for key, value in editable.items():
            if key not in self.fields[mode]:
                self.fields[mode][key] = tk.StringVar(self.master, value)
            else:
                self.fields[mode][key].set(value)
        self.initial_fields[mode] = editable

    def snapshot(self):
        result = {}
        for mode in MODES:
            original = parse_ini(self.originals[mode])
            for (section, option), field in self.fields[mode].items():
                if section != "DEFAULT" and not original.has_section(section):
                    original.add_section(section)
                value = field.get().strip()
                changed = field.get() != self.initial_fields[mode].get((section, option))
                if changed or not original.has_option(section, option):
                    try:
                        original.set(section, option, value)
                    except ValueError as exc:
                        raise ValueError(f"{mode} / {section} / {option}\n{exc}") from exc
            for (section, option), method in self.types[mode].items():
                try:
                    value = getattr(original, method)(section, option)
                    if method == "getfloat" and not math.isfinite(value):
                        raise ValueError("use a finite number")
                    if option in ("rate", "chunk", "wpm", "id_interval", "voice_id_interval",
                                  "default_timeout", "llm_timeout", "llm_connect_timeout",
                                  "silence_limit_seconds", "ollama_port", "max_commands",
                                  "window_seconds", "audio_buffer_max_seconds") and value <= 0:
                        raise ValueError("use a number greater than zero")
                    if option in ("threshold", "audio_boost") and value < 0:
                        raise ValueError("use zero or a positive number")
                    if option == "channels" and value not in (1, 2):
                        raise ValueError("use 1 for mono or 2 for stereo")
                except (ValueError, configparser.Error) as exc:
                    raise ValueError(f"{mode} / {section} / {option}\n{exc}") from exc
            speed = original.get("CW", "farnsworth_wpm", fallback="").strip()
            if speed and (not speed.isdecimal() or int(speed) < 1):
                raise ValueError("Enter a positive Farnsworth speed or leave it blank.")
            result[mode] = original
        return result

    def check_for_disk_changes(self):
        for mode, path in self.paths.items():
            contents = path.read_bytes() if path.exists() else None
            if contents != self.originals[mode]:
                raise ValueError(f"{path.name} changed on disk. Use Reload before continuing.")


def add_scroller(parent):
    frame = ttk.Frame(parent)
    frame.pack(fill="both", expand=True)
    canvas = tk.Canvas(frame, background=BACKGROUND, highlightthickness=0)
    scroll = ttk.Scrollbar(frame, orient="vertical", command=canvas.yview)
    canvas.configure(yscrollcommand=scroll.set)
    canvas.pack(side="left", fill="both", expand=True)
    scroll.pack(side="right", fill="y")
    contents = ttk.Frame(canvas, padding=(12, 8, 12, 16))
    window = canvas.create_window((0, 0), window=contents, anchor="nw")
    canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window, width=event.width))
    contents.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all")))

    def wheel(event):
        direction = -1 if event.delta > 0 else 1
        if event.num in (4, 5):
            direction = -1 if event.num == 4 else 1
        canvas.yview_scroll(direction * 3, "units")

    frame.scroll_bindings = (canvas, wheel)
    return frame, contents


class Launcher:
    def __init__(self, root, project, state):
        self.root, self.project, self.state = root, project, state
        self.settings = Settings(project, state, root)
        self.editable = []
        self.events = queue.Queue()
        self.process = None
        self.runtime = None
        self.closing = False
        self.stopping = False
        self.failed = False
        self.repeater_ready = False
        self.external = False
        self.raw_window = None
        self.raw_view = None
        self.raw_history = []
        self.log_history = []
        self.console_label = tk.StringVar(root)
        self.ai_status = tk.StringVar(root)
        self.status = tk.StringVar(root, "Stopped")
        self.station_detail = tk.StringVar(root)
        self.ai_detail = tk.StringVar(root)
        self.last_tone = tk.StringVar(root, "Last tone  —")
        self.lock_status = tk.StringVar(root)
        self.guide_hint = tk.StringVar(root)
        self.level = tk.StringVar(root, "All events")
        self.launch_notice = tk.StringVar(root)

        prefs_file = state / "launcher.json"
        prefs = json.loads(prefs_file.read_text(encoding="utf-8")) if prefs_file.is_file() else {}
        find_python = next((path for path in (
            state / "python/bin/python", state / "python/Scripts/python.exe",
            project / ".venv/bin/python", project / "venv/bin/python",
            project / ".venv/Scripts/python.exe",
        ) if path.is_file()), Path(sys.executable))
        if find_python.name.lower() == "pythonw.exe" and find_python.with_name("python.exe").is_file():
            find_python = find_python.with_name("python.exe")
        self.python = tk.StringVar(root, prefs.get("python", str(find_python)))
        self.features = {
            label: tk.BooleanVar(root, self.feature_default(label, prefs.get("features", {})))
            for label in FEATURES
        }
        self.commands = {key: tk.BooleanVar(root, key not in prefs.get("disabled", []))
                         for key in COMMANDS}
        self.sounds = {label: tk.BooleanVar(root, prefs.get("sounds", {}).get(label, True))
                       for label in SOUNDS}
        meme_dir = project / "audio/memes"
        self.memes = {path.name: tk.BooleanVar(root, path.name not in prefs.get("muted_memes", []))
                      for path in sorted(meme_dir.glob("*"))
                      if path.is_file() and path.suffix.lower() in (".mp3", ".wav")}
        self.repeater_fields = self.settings.fields["Repeater"]
        self.ai_fields = self.settings.fields["AI Mode"]
        self.initial_ollama_model = prefs.get("initial_ollama_model")
        self.use_initial_model()
        self.callsign = self.repeater_fields["CW", "callsign"]
        self._build()
        initial_prompt = self.read_prompt()
        self.set_prompt(initial_prompt)
        self.loaded_prompt = initial_prompt
        self.loaded_prompt_path = self.ai_fields["Paths", "system_prompt_file"].get().strip()
        self.refresh()
        self.sync_controls()
        self.poll()
        self.check_console()
        root.protocol("WM_DELETE_WINDOW", self.close)
        if sys.platform == "darwin":
            root.createcommand("::tk::mac::Quit", self.close)

    def feature_default(self, label, saved):
        if label == "GPIO PTT":
            return os.name != "nt" and saved.get(label, Path("/dev/gpiochip0").exists())
        return saved.get(label, True)

    def use_initial_model(self):
        if self.initial_ollama_model and self.settings.originals["AI Mode"] is None:
            self.ai_fields["AI", "ollama_model"].set(self.initial_ollama_model)

    def _build(self):
        self.root.title("ChatRF Launcher")
        self.root.geometry("1100x770")
        self.root.minsize(870, 630)
        self.root.configure(background=BACKGROUND)
        self.configure_styles()

        shell = ttk.Frame(self.root, padding=(22, 14, 22, 12))
        shell.pack(fill="both", expand=True)
        header = ttk.Frame(shell)
        header.pack(fill="x", pady=(0, 13))
        ttk.Label(header, text="ChatRF", style="Title.TLabel").pack(side="left")
        ttk.Label(header, text="Repeater console", style="Muted.TLabel").pack(side="left", padx=13, pady=(7, 0))

        self.pages = ttk.Notebook(shell)
        self.pages.pack(fill="both", expand=True)
        dashboard = self.tab(self.pages, "Station", padding=14)
        self.settings_page = self.tab(self.pages, "Settings")
        guide = self.tab(self.pages, "DTMF Guide", padding=18)
        self.build_station(dashboard)

        self.settings_tabs = ttk.Notebook(self.settings_page)
        self.settings_tabs.pack(fill="both", expand=True)
        self.make_settings_forms()
        sounds = self.tab(self.settings_tabs, "Sounds & Fun")
        self.build_sounds(sounds)
        launch = self.tab(self.settings_tabs, "Launch")
        ttk.Label(launch, text="ChatRF Python").pack(anchor="w", pady=(4, 7))
        python_row = ttk.Frame(launch)
        python_row.pack(fill="x")
        self.entry(python_row, self.python).pack(side="left", fill="x", expand=True)
        browse = ttk.Button(python_row, text="Browse…", command=self.choose_python)
        browse.pack(side="left", padx=8)
        self.editable.append((browse, "normal"))
        ttk.Label(launch, text="Choose the Python executable where ChatRF’s dependencies are installed.",
                  style="Muted.TLabel", wraplength=670).pack(anchor="w", pady=8)
        ttk.Button(launch, text="Copy terminal command", command=self.copy_command).pack(anchor="w")
        ttk.Label(launch, textvariable=self.console_label, wraplength=670, style="Muted.TLabel"
                  ).pack(anchor="w", pady=8)

        footer = ttk.Frame(self.settings_page)
        footer.pack(fill="x", pady=(9, 0))
        self.save_button = ttk.Button(footer, text="Save Settings", command=self.save, style="Start.TButton")
        self.save_button.pack(side="right")
        self.reload_button = ttk.Button(footer, text="Reload", command=self.reload)
        self.reload_button.pack(side="right", padx=8)
        self.editable.extend([(self.save_button, "normal"), (self.reload_button, "normal")])
        ttk.Label(footer, textvariable=self.launch_notice, style="Muted.TLabel",
                  wraplength=545).pack(side="left")

        ttk.Label(guide, text="Touch-tone commands", style="Heading.TLabel").pack(anchor="w")
        ttk.Label(guide, textvariable=self.guide_hint, wraplength=700, justify="left",
                  style="Muted.TLabel").pack(anchor="w", pady=(5, 12))
        columns = ("key", "action", "state")
        self.guide = ttk.Treeview(guide, columns=columns, show="headings", height=11)
        for col, width, name in zip(columns, (125, 430, 120), ("Send", "Action", "Availability")):
            self.guide.heading(col, text=name, anchor="w")
            self.guide.column(col, width=width, stretch=col == "action")
        self.guide.pack(fill="x")
        ttk.Label(guide, text="Enable individual commands and set the input device under Settings › Repeater.",
                  style="Muted.TLabel").pack(anchor="w", pady=(10, 0))
        self.repeater_fields["Commands", "dtmf_prefix"].trace_add("write", self.refresh)

    def configure_styles(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        regular = ("TkDefaultFont", 11)
        style.configure(".", font=regular, foreground=TEXT, background=BACKGROUND,
                        bordercolor=BORDER, lightcolor=PANEL, darkcolor=PANEL, focuscolor=ACCENT)
        style.configure("Title.TLabel", font=("TkDefaultFont", 27, "bold"))
        style.configure("Heading.TLabel", font=("TkDefaultFont", 15, "bold"))
        style.configure("Caption.TLabel", font=("TkDefaultFont", 10, "bold"), foreground=MUTED)
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("Surface.TFrame", background=PANEL, bordercolor=BORDER, relief="solid", borderwidth=1)
        style.configure("Surface.TLabel", background=PANEL)
        style.configure("SurfaceMuted.TLabel", background=PANEL, foreground=MUTED)
        style.configure("SurfaceCaption.TLabel", background=PANEL, foreground=MUTED,
                        font=("TkDefaultFont", 10, "bold"))
        style.configure("State.TLabel", background=PANEL, font=("TkDefaultFont", 18, "bold"))
        for name, color in (("Live", ACCENT), ("Pending", WARNING), ("Error", ERROR)):
            style.configure(f"{name}.State.TLabel", foreground=color)
        style.configure("TEntry", padding=(7, 6), fieldbackground=FIELD, insertcolor=TEXT)
        style.map("TEntry", fieldbackground=[("disabled", PANEL)],
                  foreground=[("disabled", MUTED)], bordercolor=[("focus", ACCENT)])
        style.configure("TCombobox", padding=(5, 4), fieldbackground=FIELD, arrowcolor=TEXT,
                        selectbackground=FIELD, selectforeground=TEXT)
        style.map("TCombobox", fieldbackground=[("readonly", FIELD), ("disabled", PANEL)],
                  foreground=[("readonly", TEXT), ("disabled", MUTED)], bordercolor=[("focus", ACCENT)])
        style.configure("TCheckbutton", padding=(1, 3), indicatorbackground=FIELD, indicatormargin=(0, 0, 8, 0))
        style.map("TCheckbutton", indicatorcolor=[("selected", ACCENT), ("!selected", FIELD)],
                  foreground=[("disabled", MUTED)], background=[("active", HOVER)])
        style.configure("TButton", padding=(12, 8), background=PANEL, borderwidth=1)
        style.map("TButton", background=[("active", HOVER)], foreground=[("disabled", MUTED)],
                  bordercolor=[("focus", ACCENT)])
        style.configure("Start.TButton", background=ACCENT, foreground=BACKGROUND,
                        font=("TkDefaultFont", 11, "bold"))
        style.map("Start.TButton", background=[("disabled", PANEL), ("active", "#a3f1df")],
                  foreground=[("disabled", MUTED)], bordercolor=[("focus", TEXT)])
        style.configure("Stop.TButton", foreground=ERROR)
        style.map("Stop.TButton", foreground=[("disabled", MUTED)])
        style.configure("TNotebook", borderwidth=1, tabmargins=(0, 0, 0, 2))
        style.configure("TNotebook.Tab", padding=(17, 8), background=BACKGROUND, foreground=MUTED)
        style.map("TNotebook.Tab", background=[("selected", PANEL), ("active", HOVER)],
                  foreground=[("selected", TEXT)], bordercolor=[("focus", ACCENT)])
        style.configure("TScrollbar", background=PANEL, troughcolor=FIELD, arrowcolor=MUTED)
        style.configure("Treeview", background=FIELD, fieldbackground=FIELD, foreground=TEXT,
                        rowheight=27, font=regular)
        style.configure("Treeview.Heading", padding=(6, 6), background=PANEL,
                        foreground=MUTED, font=("TkDefaultFont", 10, "bold"), relief="flat")
        style.map("Treeview", background=[("selected", HOVER)], foreground=[("selected", TEXT)])

    def build_station(self, dashboard):
        dashboard.columnconfigure(1, weight=1)
        dashboard.rowconfigure(0, weight=1)
        controls = ttk.Frame(dashboard, padding=(1, 0, 16, 0))
        controls.grid(row=0, column=0, sticky="ns")
        display = ttk.Frame(dashboard)
        display.grid(row=0, column=1, sticky="nsew")

        ttk.Label(controls, text="Station controls", style="Heading.TLabel").pack(anchor="w", pady=(0, 15))
        ttk.Label(controls, text="Station callsign", style="Caption.TLabel").pack(anchor="w", pady=(0, 5))
        self.entry(controls, self.callsign, 20).pack(fill="x")
        transport = ttk.Frame(controls)
        transport.pack(fill="x", pady=(10, 7))
        self.start_button = ttk.Button(transport, text="Start repeater", command=self.start, style="Start.TButton")
        self.start_button.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.stop_button = ttk.Button(transport, text="Stop", command=self.stop, style="Stop.TButton")
        self.stop_button.pack(side="right")
        ttk.Label(controls, textvariable=self.lock_status, style="Muted.TLabel", wraplength=215,
                  justify="left").pack(anchor="w", pady=(0, 13))
        ttk.Separator(controls).pack(fill="x", pady=(0, 11))

        ttk.Label(controls, text="Repeater features", style="Caption.TLabel").pack(anchor="w", pady=(0, 4))
        for label, variable in self.features.items():
            widget = self.check(controls, label, variable)
            widget.pack(anchor="w", pady=(0, 1))
            if label == "GPIO PTT" and os.name == "nt":
                self.editable.remove((widget, "normal"))
                widget.configure(state="disabled")

        tuning = ttk.Frame(controls)
        tuning.pack(fill="x", pady=(12, 0))
        for index, (label, key) in enumerate((("Audio boost", "audio_boost"),
                                               ("Detection threshold", "threshold"))):
            ttk.Label(tuning, text=label, style="Muted.TLabel").grid(row=index, column=0, sticky="w", pady=3)
            self.entry(tuning, self.repeater_fields["Audio", key], 6).grid(row=index, column=1,
                                                                        sticky="e", padx=(9, 0), pady=3)
        tuning.columnconfigure(1, weight=1)

        status_row = ttk.Frame(display)
        status_row.pack(fill="x", pady=(0, 15))
        for column in range(2):
            status_row.columnconfigure(column, weight=1, uniform="station-status")
        self.repeater_badge = self.status_panel(
            status_row, 0, "REPEATER", self.status, self.station_detail)
        self.ai_badge = self.status_panel(
            status_row, 1, "AI ASSISTANT · DTMF", self.ai_status, self.ai_detail)

        log_bar = ttk.Frame(display)
        log_bar.pack(fill="x", pady=(0, 8))
        ttk.Label(log_bar, text="Activity", style="Heading.TLabel").pack(side="left")
        ttk.Button(log_bar, text="Console", command=self.show_console).pack(side="right")
        ttk.Button(log_bar, text="Save log…", command=self.export_log).pack(side="right", padx=(6, 6))
        log_filter = ttk.Combobox(log_bar, values=("All events", "Warnings and errors"),
                                  textvariable=self.level, state="readonly", width=16)
        log_filter.pack(side="right")
        log_filter.bind("<<ComboboxSelected>>", lambda _event: self.redraw_log())
        log_frame = ttk.Frame(display)
        log_frame.pack(fill="both", expand=True)
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        self.log = ttk.Treeview(log_frame, columns=("time", "level", "message"), show="headings")
        for column, width, minimum, title in (
            ("time", 77, 77, "Time"), ("level", 81, 81, "Level"), ("message", 430, 250, "Event")
        ):
            self.log.heading(column, text=title, anchor="w")
            self.log.column(column, width=width, minwidth=minimum, stretch=column == "message",
                            anchor="w")
        for tag, color in {"WARNING": WARNING, "ERROR": ERROR, "CRITICAL": ERROR,
                           "INFO": TEXT, "LAUNCHER": ACCENT, "OUTPUT": MUTED}.items():
            self.log.tag_configure(tag, foreground=color)
        vertical = ttk.Scrollbar(log_frame, command=self.log.yview)
        horizontal = ttk.Scrollbar(log_frame, orient="horizontal", command=self.log.xview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        self.log.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.log.grid(row=0, column=0, sticky="nsew")
        self.log.bind("<Double-1>", self.log_detail)
        self.log.bind("<Return>", self.log_detail)
        self.log.bind("<Command-c>", self.copy_event)
        self.log.bind("<Control-c>", self.copy_event)

        footer = ttk.Frame(display)
        footer.pack(fill="x", pady=(7, 0))
        ttk.Label(footer, textvariable=self.last_tone, style="Muted.TLabel").pack(side="left")
        ttk.Label(footer, text="Double-click an event to read it in full",
                  style="Muted.TLabel").pack(side="right")

    def status_panel(self, parent, column, label, state, detail):
        panel = ttk.Frame(parent, style="Surface.TFrame", padding=(12, 10, 12, 11))
        panel.grid(row=0, column=column, sticky="nsew", padx=(0, 10) if column == 0 else (0, 0))
        ttk.Label(panel, text=label, style="SurfaceCaption.TLabel").pack(anchor="w")
        badge = ttk.Label(panel, textvariable=state, style="State.TLabel", anchor="w")
        badge.pack(fill="x", pady=(4, 5))
        note = ttk.Label(panel, textvariable=detail, style="SurfaceMuted.TLabel", justify="left",
                         anchor="nw", wraplength=220)
        note.pack(fill="x", expand=True)
        panel.bind("<Configure>", lambda event: note.configure(wraplength=max(120, event.width - 26)))
        return badge

    def tab(self, notebook, name, padding=11):
        page = ttk.Frame(notebook, padding=padding)
        notebook.add(page, text=name)
        return page

    def entry(self, parent, variable, width=None, secret=False):
        options = {"width": width} if width else {}
        widget = ttk.Entry(parent, textvariable=variable, show="•" if secret else "", **options)
        self.editable.append((widget, "normal"))
        return widget

    def check(self, parent, label, variable):
        widget = ttk.Checkbutton(parent, text=label, variable=variable, command=self.refresh)
        self.editable.append((widget, "normal"))
        return widget

    def make_settings_forms(self):
        self.config_pages = {}
        for mode in MODES:
            page = self.tab(self.settings_tabs, mode, padding=5)
            self.config_pages[mode] = page
        self.rebuild_forms()

    def rebuild_forms(self):
        for mode, page in self.config_pages.items():
            for widget in page.winfo_children():
                widget.destroy()
            self.editable = [(widget, state) for widget, state in self.editable if widget.winfo_exists()]
            frame, inner = add_scroller(page)
            if mode == "Repeater":
                keys = ttk.LabelFrame(inner, text="Allowed DTMF commands", padding=9)
                keys.pack(fill="x", pady=(0, 9))
                for idx, (key, variable) in enumerate(self.commands.items()):
                    self.check(keys, key, variable).grid(row=idx // 8, column=idx % 8,
                                                        sticky="w", padx=8, pady=3)
            else:
                box = ttk.LabelFrame(inner, text="AI system prompt", padding=10)
                box.pack(fill="x", pady=(0, 9))
                ttk.Label(box, text="Instructions for the assistant when the repeater starts an AI session from DTMF.",
                          style="Muted.TLabel").pack(anchor="w", pady=(0, 5))
                self.prompt = tk.Text(box, height=8, wrap="word", **self.text_style())
                self.prompt.pack(fill="x")
                self.editable.append((self.prompt, "normal"))
                button = ttk.Button(box, text="Load from configured file", command=self.load_prompt)
                button.pack(anchor="w", pady=(7, 0))
                self.editable.append((button, "normal"))
            sections = {}
            for (section, name), variable in self.settings.fields[mode].items():
                if section not in sections:
                    block = ttk.LabelFrame(inner, text=section, padding=(9, 6))
                    block.pack(fill="x", pady=(0, 9))
                    block.columnconfigure(1, weight=1)
                    sections[section] = block
                block = sections[section]
                row = block.grid_size()[1]
                display = name.replace("_", " ").capitalize()
                ttk.Label(block, text=display).grid(row=row, column=0, sticky="w", padx=(0, 13), pady=3)
                method = self.settings.types[mode].get((section, name))
                if method == "getboolean":
                    widget = ttk.Combobox(block, values=("true", "false"), textvariable=variable,
                                          state="readonly")
                    self.editable.append((widget, "readonly"))
                else:
                    widget = self.entry(block, variable, secret="api_key" in name or "password" in name)
                widget.grid(row=row, column=1, sticky="ew", pady=3)
            canvas, wheel = frame.scroll_bindings

            def bind_all_fields(widget):
                if not isinstance(widget, (tk.Text, ttk.Combobox)):
                    for event in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                        widget.bind(event, wheel)
                for child in widget.winfo_children():
                    bind_all_fields(child)

            bind_all_fields(inner)
            for event in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                canvas.bind(event, wheel)

    def build_sounds(self, page):
        groups = (
            ("Entertainment", [("Fun facts and jokes (DTMF 4)", self.commands["4"]),
                               ("Random meme playback (DTMF 7)", self.commands["7"])]),
            ("Meme library", list(self.memes.items())),
            ("Repeater sounds", [("Roger beep", self.features["Roger beep"]),
                                 ("Periodic voice ID", self.features["Voice identification"]),
                                 *self.sounds.items()]),
        )
        for name, options in groups:
            box = ttk.LabelFrame(page, text=name, padding=(10, 6))
            box.pack(fill="x", pady=(0, 9))
            if not options:
                ttk.Label(box, text="No WAV or MP3 clips found.").pack(anchor="w")
            for idx, (label, var) in enumerate(options):
                self.check(box, label, var).grid(row=idx // 2, column=idx % 2, sticky="w", padx=(0, 15), pady=3)
        ai = ttk.LabelFrame(page, text="AI sounds", padding=(10, 6))
        ai.pack(fill="x")
        field = self.ai_fields["ThinkingSound", "enabled"]
        selected = tk.BooleanVar(self.root)

        def update_sound(*_):
            selected.set(configparser.ConfigParser.BOOLEAN_STATES.get(field.get().strip().lower(), False))

        field.trace_add("write", update_sound)
        update_sound()
        button = ttk.Checkbutton(ai, text="Thinking sound", variable=selected,
                                 command=lambda: field.set("true" if selected.get() else "false"))
        button.pack(anchor="w")
        self.editable.append((button, "normal"))

    def text_style(self):
        return {"background": PANEL, "foreground": TEXT, "insertbackground": TEXT,
                "selectbackground": "#345868", "relief": "flat", "padx": 8, "pady": 7}

    def choose_python(self):
        if self.is_locked():
            return
        selected = filedialog.askopenfilename(parent=self.root, title="Select the ChatRF Python executable")
        if selected and not self.is_locked():
            self.python.set(selected)

    def prompt_path(self):
        return repository_path(self.project, self.ai_fields["Paths", "system_prompt_file"].get().strip())

    def read_prompt(self):
        path = self.prompt_path()
        return path.read_text(encoding="utf-8") if path.is_file() else ""

    def set_prompt(self, text):
        self.prompt.configure(state="normal")
        self.prompt.delete("1.0", "end")
        self.prompt.insert("1.0", text)

    def load_prompt(self):
        if self.is_locked():
            return
        try:
            value = self.read_prompt()
            if self.prompt.get("1.0", "end-1c") != self.loaded_prompt and not messagebox.askyesno(
                    "Load prompt", "Replace the unsaved prompt in this editor?", parent=self.root):
                return
            self.set_prompt(value)
            self.loaded_prompt = value
            self.loaded_prompt_path = self.ai_fields["Paths", "system_prompt_file"].get().strip()
        except (OSError, UnicodeError) as exc:
            self.show_error("Could not read the prompt", exc)

    def custom_prompt(self):
        value = self.prompt.get("1.0", "end-1c")
        if value == self.loaded_prompt:
            return None
        if self.loaded_prompt_path != self.ai_fields["Paths", "system_prompt_file"].get().strip():
            raise ValueError("Load the newly configured prompt file before editing its contents.")
        return value

    def refresh(self, *_):
        if not hasattr(self, "guide") or self.process is not None:
            return
        enabled = self.features["DTMF listening"].get()
        prefix = self.repeater_fields["Commands", "dtmf_prefix"].get().strip()
        instruction = (
            f"Key your radio, send {prefix} followed by the command tone, then release PTT." if prefix else
            "Key your radio, send the command tone, then release PTT."
        )
        self.guide_hint.set(instruction)
        self.guide.delete(*self.guide.get_children())
        for key, description in COMMANDS.items():
            if key in "89ABCD":
                continue
            available = enabled and self.commands[key].get()
            muted = ((key == "7" and not any(item.get() for item in self.memes.values()))
                     or (key == "#" and not self.sounds["Spoken DTMF menu"].get())
                     or (key == "0" and not self.sounds["Spoken station information"].get()))
            availability = "Disabled" if not available else ("Muted" if muted else "Enabled")
            self.guide.insert("", "end", values=(prefix + key, description, availability))
        repeat = self.features["Audio repeat"].get()
        self.start_button.configure(text="Start repeater" if repeat else "Start monitor")
        self.station_summary()
        self.set_ai_status("Standby")

    def station_summary(self):
        repeat = "Audio relay on" if self.features["Audio repeat"].get() else "Monitor only"
        dtmf = "DTMF on" if self.features["DTMF listening"].get() else "DTMF off"
        ptt = "GPIO PTT on" if self.features["GPIO PTT"].get() else "GPIO PTT off"
        self.station_detail.set("  ·  ".join((repeat, dtmf, ptt)))

    def set_station_status(self, state, tone=""):
        self.status.set(state)
        self.repeater_badge.configure(style=f"{tone}.State.TLabel" if tone else "State.TLabel")

    def set_ai_status(self, state):
        prefix = self.repeater_fields["Commands", "dtmf_prefix"].get().strip()
        tone = prefix + "*"
        if self.external:
            state, detail = "Unavailable", "Activity from this terminal session is outside the launcher log."
        elif not self.features["DTMF listening"].get():
            state, detail = "Disabled", "Enable DTMF listening to activate AI from the radio."
        elif not self.commands["*"].get():
            state, detail = "Disabled", "Allow the * command in Repeater settings."
        else:
            detail = {
                "Standby": f"Key your radio, send {tone}, then release PTT. Send {tone} again to cancel.",
                "Waiting for silence": "Activation received. Release PTT to let the repeater start AI.",
                "Starting": "The repeater is starting the assistant.",
                "Listening": f"Speak into your radio. Send {tone} to cancel.",
                "Transcribing": "Converting the received speech to text.",
                "Thinking": "Waiting for the model to respond.",
                "Speaking": "Playing the assistant’s response.",
                "Cancelling": "The repeater sent the AI cancel signal.",
                "Ending": "Waiting for the repeater to finish the AI session.",
                "Start failed": "See Activity for the reason.",
            }[state]
        self.ai_status.set(state)
        self.ai_detail.set(detail)
        if state in ("Listening", "Transcribing", "Thinking", "Speaking"):
            style = "Live.State.TLabel"
        elif state in ("Waiting for silence", "Starting", "Cancelling", "Ending"):
            style = "Pending.State.TLabel"
        elif state == "Start failed":
            style = "Error.State.TLabel"
        else:
            style = "State.TLabel"
        self.ai_badge.configure(style=style)

    def is_locked(self):
        return self.process is not None or self.external or self.closing

    def sync_controls(self):
        locked = self.is_locked()
        for widget, normal in self.editable:
            widget.configure(state="disabled" if locked else normal)
        self.start_button.configure(state="disabled" if locked else "normal")
        self.stop_button.configure(state="normal" if self.process is not None and not self.stopping
                                   else "disabled")
        self.lock_status.set("Settings locked during this run." if locked
                             else "Changes apply to the next start.")
        self.launch_notice.set("Settings locked while ChatRF is running." if locked
                               else "Save Settings applies the INIs to terminal launches too.")

    def check_console(self):
        if self.process is None and not self.closing:
            try:
                self.external = console_is_running(self.project)
            except (OSError, subprocess.SubprocessError):
                self.external = False
            if self.external:
                self.set_station_status("Running in terminal", "Live")
                self.set_ai_status("Standby")
            elif self.status.get() == "Running in terminal":
                self.set_station_status("Stopped")
                self.set_ai_status("Standby")
            self.sync_controls()
        if not self.closing:
            self.root.after(2000, self.check_console)

    def confirm_idle(self):
        if self.is_locked():
            return False
        self.external = console_is_running(self.project)
        if self.external:
            self.set_station_status("Running in terminal", "Live")
            self.set_ai_status("Standby")
            self.sync_controls()
        return not self.external

    def mutes(self):
        disabled = {key for key, var in self.commands.items() if not var.get()}
        if not any(item.get() for item in self.memes.values()):
            disabled.add("7")
        return disabled

    def save(self):
        try:
            if not self.confirm_idle():
                return
            self.settings.check_for_disk_changes()
            configs = self.settings.snapshot()
            prompt = self.custom_prompt()
            if prompt is not None:
                relative = Path("config/prompts/chatrf_gui_prompt.txt")
                write_file(self.project / relative, prompt.encode("utf-8"), backup=True)
                configs["AI Mode"].set("Paths", "system_prompt_file", relative.as_posix())
            for mode, ini in configs.items():
                old = self.settings.originals[mode]
                if old is None or config_text(parse_ini(old)) != config_text(ini):
                    write_file(self.settings.paths[mode], config_text(ini).encode("utf-8"), backup=True)
                self.settings.read_mode(mode)
            prefs = {"python": self.python.get().strip(),
                     "features": {key: var.get() for key, var in self.features.items()},
                     "disabled": [key for key, var in self.commands.items() if not var.get()],
                     "sounds": {key: var.get() for key, var in self.sounds.items()},
                     "muted_memes": [key for key, var in self.memes.items() if not var.get()]}
            write_file(self.state / "launcher.json", json.dumps(prefs, indent=2).encode("utf-8"))
            if prompt is not None:
                self.loaded_prompt = prompt
                self.loaded_prompt_path = relative.as_posix()
            elif self.loaded_prompt_path != self.ai_fields["Paths", "system_prompt_file"].get().strip():
                self.load_prompt()
            self.add_log("LAUNCHER", "Settings saved. Previous versions of edited files are kept beside them.")
        except (OSError, ValueError, UnicodeError, configparser.Error, subprocess.SubprocessError) as exc:
            self.show_error("Could not save settings", exc)

    def reload(self):
        try:
            if not self.confirm_idle() or not messagebox.askyesno(
                    "Reload settings", "Discard unsaved configuration and prompt edits?",
                    parent=self.root):
                return
            if not self.confirm_idle():
                return
            for mode in MODES:
                self.settings.read_mode(mode)
            self.use_initial_model()
            self.rebuild_forms()
            self.loaded_prompt = self.read_prompt()
            self.loaded_prompt_path = self.ai_fields["Paths", "system_prompt_file"].get().strip()
            self.set_prompt(self.loaded_prompt)
            self.sync_controls()
            self.refresh()
            self.add_log("LAUNCHER", "Configuration reloaded from disk.")
        except (OSError, ValueError, UnicodeError, configparser.Error, subprocess.SubprocessError) as exc:
            self.show_error("Could not reload settings", exc)

    def copy_command(self):
        try:
            configs = self.settings.snapshot()
            args = [self.python.get().strip(), MODES["Repeater"][0]]
            args.extend(launch_flags({k: v.get() for k, v in self.features.items()},
                                     self.mutes(), configs["Repeater"]))
            if os.name == "nt":
                # PowerShell quoting protects DTMF symbols and paths with spaces.
                quoted = ["'" + arg.replace("'", "''") + "'" for arg in args]
                command = "Set-Location -LiteralPath '" + str(self.project).replace("'", "''")
                command += "'; & " + " ".join(quoted)
            else:
                command = f"cd {shlex.quote(str(self.project))} && {shlex.join(args)}"
            self.root.clipboard_clear()
            self.root.clipboard_append(command)
            self.console_label.set("Copied. Save Settings first to share INI edits with the terminal.")
        except (ValueError, configparser.Error) as exc:
            self.show_error("Could not copy the command", exc)

    def start(self):
        if self.is_locked():
            return
        try:
            if not self.confirm_idle():
                return
            self.settings.check_for_disk_changes()
            configs = self.settings.snapshot()
            callsign = self.callsign.get().strip()
            if not re.fullmatch(r"[A-Za-z0-9]+(?:/[A-Za-z0-9]+)*", callsign):
                raise ValueError("Enter a callsign using letters, numbers and optional / separators.")
            configs["Repeater"].set("CW", "callsign", callsign.upper())
            prompt = self.custom_prompt()
            executable = Path(self.python.get().strip()).expanduser()
            if not executable.is_file():
                raise ValueError("Choose the ChatRF Python interpreter under Settings › Launch.")
            self.runtime = tempfile.TemporaryDirectory(prefix="chatrf-launch-")
            cwd = Path(self.runtime.name)
            make_runtime(self.project, cwd, self.state, configs, prompt,
                         {k: v.get() for k, v in self.sounds.items()},
                         [k for k, v in self.memes.items() if v.get()])
            command = [str(executable.absolute()), "-u", MODES["Repeater"][0]]
            command.extend(launch_flags({k: v.get() for k, v in self.features.items()},
                                        self.mutes(), configs["Repeater"]))
            environment = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8",
                               PYTHONDONTWRITEBYTECODE="1")
            # Find command-line audio tools even when Finder supplied a minimal PATH.
            if sys.platform == "darwin":
                environment["PATH"] = os.pathsep.join(
                    [str(executable.parent), "/opt/homebrew/bin", "/usr/local/bin",
                     environment.get("PATH", os.defpath)])
            startup = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {
                "start_new_session": True}
            self.warn_unmatched_ai_flags(configs)
            self.process = subprocess.Popen(command, cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                            text=True, encoding="utf-8", errors="replace", **startup)
            self.failed = False
            self.repeater_ready = False
            self.last_tone.set("Last tone  —")
            self.set_station_status("Starting", "Pending")
            self.set_ai_status("Standby")
            self.add_log("LAUNCHER", f"Starting repeater with callsign {callsign.upper()}.")
            self.sync_controls()
            threading.Thread(target=self.read_output, args=(self.process,), daemon=True).start()
        except (OSError, ValueError, configparser.Error, subprocess.SubprocessError) as exc:
            if self.runtime is not None:
                self.runtime.cleanup()
                self.runtime = None
            self.show_error("Could not start ChatRF", exc)

    def warn_unmatched_ai_flags(self, configs):
        if not (self.features["DTMF listening"].get() and self.commands["*"].get()):
            return
        repeater = configs["Repeater"]
        ai = configs["AI Mode"]
        for label, repeater_key, ai_key in (
            ("cancel", "cancel_file", "cancel_file"), ("ready", "ai_ready_file", "ready_file")
        ):
            repeater_path = repository_path(self.project, repeater.get("Paths", repeater_key)).resolve()
            ai_path = repository_path(self.project, ai.get("Paths", ai_key)).resolve()
            if repeater_path != ai_path:
                self.add_log("WARNING", f"The AI {label} file differs between Repeater and AI Mode settings.")

    def read_output(self, process):
        try:
            with process.stdout:
                for line in process.stdout:
                    self.events.put(("line", line))
        finally:
            self.events.put(("exit", process.wait()))

    def poll(self):
        for _ in range(250):
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "line":
                self.handle_line(value)
            else:
                self.finish(value)
        if self.root.winfo_exists():
            self.root.after(70, self.poll)

    def handle_line(self, line):
        self.raw_history.append(line)
        if len(self.raw_history) > 4000:
            del self.raw_history[:200]
        if self.raw_view is not None:
            self.write_console(line)
        clean = ANSI.sub("", line).rstrip()
        match = LOG_LINE.match(clean)
        if not match:
            if clean.startswith(("Traceback ", "ModuleNotFoundError:", "ImportError:", "PermissionError:")):
                self.add_log("ERROR", clean)
            elif clean and not re.search(r"[▓█░]", clean) and not re.fullmatch(r"[\s-]+", clean):
                self.add_log("OUTPUT", clean.strip())
            return
        _, time, level, message = match.groups()
        self.add_log(level, message, time)
        if self.stopping:
            return
        if message.startswith("Ham repeater running"):
            self.repeater_ready = True
            state = "Repeater running" if self.features["Audio repeat"].get() else "Monitor mode running"
            self.set_station_status(state, "Live")
        tone = re.match(r"DTMF detected: ([0-9A-D*#])", message)
        if tone:
            self.last_tone.set(f"Last tone  {tone[1]}  ·  {time}")
        if message.startswith(("Fatal error:", "Error in repeater main loop",
                               "Failed to initialize audio streams")):
            self.failed = True
        self.update_ai_from_log(message)

    def update_ai_from_log(self, message):
        current = self.ai_status.get()
        if message == "AI mode completed":
            self.set_ai_status("Standby")
        elif message.startswith("Failed to start AI mode subprocess"):
            self.set_ai_status("Start failed")
        elif message == "AI mode activation requested":
            self.set_ai_status("Waiting for silence")
        elif message.startswith(("AI mode cancel signal sent", "AI mode cancelled by user")):
            self.set_ai_status("Cancelling")
        elif message.startswith(("AI mode exited before ready signal", "Fatal error in AI mode")):
            # The repeater keeps running even if the AI subprocess fails.
            if current != "Cancelling":
                self.set_ai_status("Ending")
        elif current in ("Cancelling", "Ending"):
            return
        elif message in ("Starting AI mode", "Starting Ham Radio AI mode..."):
            self.set_ai_status("Starting")
        elif message.startswith("Waiting for speech") or (message == "AI mode ready" and current == "Starting"):
            self.set_ai_status("Listening")
        elif message.startswith("Transcribing audio") and current == "Listening":
            self.set_ai_status("Transcribing")
        elif message.startswith("Generating AI response"):
            self.set_ai_status("Thinking")
        elif re.match(r"Speaking \d+ sentence\(s\)$", message) and current in ("Transcribing", "Thinking"):
            self.set_ai_status("Speaking")
        elif message.startswith(("AI mode shutdown complete", "Recording timeout reached")):
            self.set_ai_status("Ending")

    def stop(self):
        if self.process is None or self.stopping:
            return
        process = self.process
        self.stopping = True
        self.set_station_status("Stopping", "Pending")
        self.sync_controls()
        self.add_log("LAUNCHER", "Stopping ChatRF.")
        self.signal_process(process, False)
        self.root.after(6000, lambda: self.signal_process(process, True)
                        if process is self.process else None)

    def signal_process(self, process, force):
        try:
            if os.name == "nt":
                command = ["taskkill", "/PID", str(process.pid), "/T"]
                if force:
                    command.append("/F")
                subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                os.killpg(process.pid, signal.SIGKILL if force else signal.SIGINT)
        except ProcessLookupError:
            pass
        except OSError as exc:
            self.add_log("ERROR", f"Could not stop ChatRF: {exc}")

    def finish(self, code):
        if self.runtime is not None:
            try:
                self.runtime.cleanup()
            except OSError as exc:
                self.add_log("WARNING", f"Could not remove the temporary run folder: {exc}")
            self.runtime = None
        self.process = None
        failure = not self.stopping and (self.failed or code != 0 or not self.repeater_ready)
        self.stopping = False
        self.set_station_status("Run failed" if failure else "Stopped", "Error" if failure else "")
        self.set_ai_status("Standby")
        self.add_log("ERROR" if failure else "LAUNCHER", f"ChatRF exited (status {code}).")
        self.sync_controls()
        if self.closing:
            self.root.destroy()

    def close(self):
        self.closing = True
        if self.process is None:
            self.root.destroy()
        else:
            self.stop()

    def add_log(self, level, message, stamp=None):
        entry = (stamp or datetime.now().strftime("%H:%M:%S"), level, message)
        self.log_history.append(entry)
        if len(self.log_history) > 4000:
            del self.log_history[:200]
            self.redraw_log()
        elif self.log_visible(entry):
            self.insert_log(entry)

    def log_visible(self, entry):
        return self.level.get() == "All events" or entry[1] in ("WARNING", "ERROR", "CRITICAL")

    def insert_log(self, entry):
        following_tail = self.log.yview()[1] >= 0.999
        item = self.log.insert("", "end", values=entry, tags=(entry[1],))
        if following_tail:
            self.log.see(item)

    def redraw_log(self):
        self.log.delete(*self.log.get_children())
        for entry in self.log_history:
            if self.log_visible(entry):
                self.insert_log(entry)
        if items := self.log.get_children():
            self.log.see(items[-1])

    def copy_event(self, _event):
        selected = self.log.selection()
        if selected:
            self.root.clipboard_clear()
            self.root.clipboard_append("\t".join(self.log.item(selected[0], "values")))

    def log_detail(self, _event):
        selected = self.log.selection()
        if selected:
            stamp, level, message = self.log.item(selected[0], "values")
            messagebox.showinfo(f"{stamp}  {level}", message, parent=self.root)

    def export_log(self):
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension=".log",
                                            initialfile="chatrf-activity.log")
        if not path:
            return
        try:
            Path(path).write_text("".join(f"{time}  {level:8}  {message}\n"
                                         for time, level, message in self.log_history),
                                  encoding="utf-8")
        except OSError as exc:
            self.show_error("Could not export the log", exc)

    def show_console(self):
        if self.raw_window is not None:
            self.raw_window.lift()
            return
        self.raw_window = tk.Toplevel(self.root)
        self.raw_window.title("ChatRF Console")
        self.raw_window.geometry("930x490")
        frame = ttk.Frame(self.raw_window, padding=8)
        frame.pack(fill="both", expand=True)
        scroll = ttk.Scrollbar(frame)
        self.raw_view = tk.Text(frame, wrap="none", font="TkFixedFont", yscrollcommand=scroll.set,
                                **self.text_style())
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=self.raw_view.xview)
        self.raw_view.configure(xscrollcommand=horizontal.set)
        scroll.configure(command=self.raw_view.yview)
        scroll.pack(side="right", fill="y")
        horizontal.pack(side="bottom", fill="x")
        self.raw_view.pack(fill="both", expand=True)
        self.write_console("".join(self.raw_history))
        self.raw_window.protocol("WM_DELETE_WINDOW", self.close_console)

    def write_console(self, text):
        view = self.raw_view
        view.configure(state="normal")
        follows = view.yview()[1] > .99
        view.insert("end", ANSI.sub("", text))
        if int(view.index("end-1c").split(".")[0]) > 4200:
            view.delete("1.0", "201.0")
        view.configure(state="disabled")
        if follows:
            view.see("end")

    def close_console(self):
        self.raw_window.destroy()
        self.raw_window = self.raw_view = None

    def show_error(self, title, error):
        messagebox.showerror(title, str(error), parent=self.root)


def main():
    parser = argparse.ArgumentParser(description="Start the ChatRF graphical launcher.")
    parser.add_argument("project", nargs="?", type=Path,
                        default=Path(__file__).parent if Path(__file__).with_name("repeater.py").is_file()
                        else DEFAULT_PROJECT, help="directory containing repeater.py and aimode.py")
    parser.add_argument("--state-dir", type=Path, help="override the launcher data folder")
    args = parser.parse_args()
    project = args.project.expanduser().resolve()
    root = tk.Tk()
    root.withdraw()
    if not all((project / script).is_file() for script, _, _ in MODES.values()):
        selected = filedialog.askdirectory(parent=root, title="Open the ChatRF application folder")
        if not selected:
            root.destroy()
            return
        project = Path(selected).resolve()
    state = args.state_dir.expanduser().resolve() if args.state_dir else state_directory(project)
    try:
        with lock_instance(state):
            Launcher(root, project, state)
            root.deiconify()
            root.mainloop()
    except (OSError, RuntimeError, ValueError, StopIteration, SyntaxError, configparser.Error) as exc:
        messagebox.showerror("Could not open ChatRF Launcher", str(exc) or
                             f"Check that {project} contains a supported ChatRF checkout.", parent=root)
        root.destroy()


if __name__ == "__main__":
    main()
