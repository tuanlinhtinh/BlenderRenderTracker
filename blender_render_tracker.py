import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import subprocess
import threading
import queue
import time
import re
import os
import sys
from datetime import datetime, timedelta
from collections import deque

# ── Color palette ──────────────────────────────────────────────────────────────
BG        = "#0d0f14"
PANEL     = "#13161e"
PANEL2    = "#181b24"
BORDER    = "#1e2330"
ACCENT    = "#e8622a"
ACCENT2   = "#f0944d"
TEXT      = "#d4dae8"
MUTED     = "#5a6070"
GREEN     = "#3ecf74"
YELLOW    = "#f0c040"
RED       = "#e84040"
BLUE      = "#4a9eff"
FONT_MONO = ("Consolas", 10)
FONT_UI   = ("Segoe UI", 10)
FONT_HUGE = ("Segoe UI Light", 26)

ST_WAITING = "waiting"
ST_RUNNING = "running"
ST_DONE    = "done"
ST_ERROR   = "error"
ST_SKIPPED = "skipped"

ST_COLOR = {ST_WAITING: MUTED, ST_RUNNING: YELLOW,
            ST_DONE: GREEN, ST_ERROR: RED, ST_SKIPPED: MUTED}
ST_ICON  = {ST_WAITING: "o", ST_RUNNING: ">", ST_DONE: "v",
            ST_ERROR: "x", ST_SKIPPED: "-"}

def fmt_duration(seconds):
    if seconds is None or seconds < 0:
        return "--:--:--"
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    return f"{h:02d}:{m:02d}:{s:02d}"

def fmt_time_short(seconds):
    if seconds is None:
        return "-"
    if seconds < 60:
        return f"{seconds:.1f}s"
    m = int(seconds // 60)
    s = seconds % 60
    return f"{m}m {s:.0f}s"


class RenderJob:
    _id_counter = 0
    def __init__(self, blend, output, start_frame, end_frame, engine):
        RenderJob._id_counter += 1
        self.job_id      = RenderJob._id_counter
        self.blend       = blend
        self.output      = output
        self.start_frame = start_frame
        self.end_frame   = end_frame
        self.engine      = engine
        self.status      = ST_WAITING
        self.elapsed     = None
        self.error_msg   = None

    @property
    def name(self):
        return os.path.basename(self.blend)

    @property
    def frame_range(self):
        return f"{self.start_frame}-{self.end_frame}"


class RenderTracker:
    LINE_TS_RE      = re.compile(r"^(\d+):(\d{2}\.\d+)")
    RENDER_FRAME_RE = re.compile(r"Rendering frame (\d+)$")
    FRA_RE          = re.compile(r"Fra:\s*(\d+)\s*\|")
    SAVED_RE        = re.compile(r"(?:Saved|Append):\s*[\"'\s]?([^\"'|\n]+)", re.IGNORECASE)
    FRAME_DONE_RE   = re.compile(r"Rendering frame (\d+) done\.\s*\(?([\d:\.]+)\)?")

    def __init__(self, start_frame, end_frame):
        self.start_frame   = start_frame
        self.end_frame     = end_frame
        self.total_frames  = end_frame - start_frame + 1
        self.current_frame    = None
        self.frames_done      = 0
        self.frame_times      = deque(maxlen=20)
        self.last_frame_time  = None
        self.eta              = None
        self.frame_start_ts   = None
        self.frame_start_bts  = None
        self.session_start    = time.time()
        self.elapsed          = 0
        self.status           = "Waiting..."
        self.finished         = False
        self._active_frame    = None
        self._last_done_frame = None

    @staticmethod
    def _parse_bts(m):
        return int(m.group(1)) * 60 + float(m.group(2))

    def parse_line(self, line):
        raw = line.strip()
        if not raw:
            return False
        changed = False
        bm  = self.LINE_TS_RE.match(raw)
        bts = self._parse_bts(bm) if bm else None

        fm = self.RENDER_FRAME_RE.search(raw)
        if fm:
            frame = int(fm.group(1))
            if frame != self._active_frame:
                self._active_frame   = frame
                self.current_frame   = frame
                self.frame_start_ts  = time.time()
                self.frame_start_bts = bts
                self.status          = f"Rendering frame {frame}..."
                changed = True

        fr = self.FRA_RE.search(raw)
        if fr and bts is not None and self._active_frame is not None:
            if self.frame_start_bts is not None:
                live = bts - self.frame_start_bts
                if live > 0:
                    self.last_frame_time = live
                    changed = True

        fd = self.FRAME_DONE_RE.search(raw)
        if fd:
            self._commit_frame(int(fd.group(1)), bts)
            changed = True

        sm = self.SAVED_RE.search(raw)
        if sm and self._active_frame is not None:
            self._commit_frame(self._active_frame, bts)
            changed = True

        if changed:
            self.elapsed = time.time() - self.session_start
            self._update_eta()
        return changed

    def _commit_frame(self, frame, bts):
        if frame == self._last_done_frame:
            return
        self._last_done_frame = frame
        if (self.frame_start_bts is not None and bts is not None
                and bts > self.frame_start_bts):
            duration = bts - self.frame_start_bts
        elif self.frame_start_ts is not None:
            duration = time.time() - self.frame_start_ts
        else:
            duration = self.last_frame_time or 0
        self.frame_times.append(duration)
        self.last_frame_time = duration
        self.frames_done    += 1
        self.status = f"Frame {frame} done ({fmt_time_short(duration)})"

    def _update_eta(self):
        if self.frame_times:
            avg = sum(self.frame_times) / len(self.frame_times)
            self.eta = avg * max(0, self.total_frames - self.frames_done)

    def finish(self):
        if (self._active_frame is not None
                and self._active_frame != self._last_done_frame
                and self.frame_start_ts is not None):
            duration = time.time() - self.frame_start_ts
            self.frame_times.append(duration)
            self.last_frame_time = duration
            self.frames_done = min(self.frames_done + 1, self.total_frames)
        self.frames_done = self.total_frames
        self.elapsed     = time.time() - self.session_start
        self.status      = "Render complete!"
        self.eta         = 0
        self.finished    = True


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Blender Render Tracker")
        self.configure(bg=BG)
        self.resizable(True, True)
        self.minsize(960, 700)

        self._process          = None
        self._tracker          = None
        self._thread           = None
        self._running          = False
        self._clock_job        = None
        self._stat_ticker_job  = None
        self._q                = queue.Queue()

        self._jobs             = []
        self._current_job      = None
        self._batch_running    = False
        self._stop_requested   = False

        self._build_ui()
        self._start_clock()
        self._poll()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ══════════════════════════════════════════════════════════════════════════
    # UI BUILD
    # ══════════════════════════════════════════════════════════════════════════
    def _build_ui(self):
        self._build_header()
        main = tk.Frame(self, bg=BG)
        main.grid(row=1, column=0, sticky="nsew")
        main.grid_columnconfigure(0, weight=0, minsize=320)
        main.grid_columnconfigure(1, weight=1)
        main.grid_rowconfigure(0, weight=1)
        self._build_queue_panel(main)
        self._build_right_panel(main)
        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)

    def _build_header(self):
        hdr = tk.Frame(self, bg=PANEL, pady=16)
        hdr.grid(row=0, column=0, sticky="ew")
        hdr.grid_columnconfigure(1, weight=1)
        tk.Frame(hdr, bg=ACCENT, width=4).place(x=0, y=0, relheight=1)
        tk.Label(hdr, text="  > BLENDER RENDER TRACKER",
                 font=("Consolas", 14, "bold"),
                 bg=PANEL, fg=ACCENT, padx=28).grid(row=0, column=0, sticky="w")
        self._lbl_batch_status = tk.Label(hdr, text="",
                 font=("Consolas", 10), bg=PANEL, fg=MUTED)
        self._lbl_batch_status.grid(row=0, column=1, sticky="w", padx=8)
        self._lbl_clock = tk.Label(hdr, text="00:00:00",
                                   font=("Consolas", 20),
                                   bg=PANEL, fg=TEXT, padx=24)
        self._lbl_clock.grid(row=0, column=2, sticky="e")
        tk.Label(hdr, text="SESSION  ", font=("Consolas", 8),
                 bg=PANEL, fg=MUTED).grid(row=0, column=3)

    # ── Left: Queue panel ──────────────────────────────────────────────────────
    def _build_queue_panel(self, parent):
        qf = tk.Frame(parent, bg=PANEL2, width=320)
        qf.grid(row=0, column=0, sticky="nsew")
        qf.grid_propagate(False)
        qf.grid_rowconfigure(1, weight=1)
        qf.grid_columnconfigure(0, weight=1)

        # Queue header
        hdr = tk.Frame(qf, bg=PANEL, pady=10, padx=14)
        hdr.grid(row=0, column=0, sticky="ew")
        hdr.grid_columnconfigure(0, weight=1)
        tk.Label(hdr, text="RENDER QUEUE", font=("Consolas", 9, "bold"),
                 bg=PANEL, fg=ACCENT).grid(row=0, column=0, sticky="w")
        self._lbl_queue_count = tk.Label(hdr, text="0 jobs",
                 font=("Consolas", 8), bg=PANEL, fg=MUTED)
        self._lbl_queue_count.grid(row=0, column=1, sticky="e")

        # Scrollable job list
        list_wrap = tk.Frame(qf, bg=PANEL2)
        list_wrap.grid(row=1, column=0, sticky="nsew")
        list_wrap.grid_rowconfigure(0, weight=1)
        list_wrap.grid_columnconfigure(0, weight=1)

        self._job_canvas = tk.Canvas(list_wrap, bg=PANEL2, highlightthickness=0)
        self._job_canvas.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(list_wrap, orient="vertical",
                            command=self._job_canvas.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self._job_canvas.configure(yscrollcommand=sb.set)
        self._job_list_inner = tk.Frame(self._job_canvas, bg=PANEL2)
        self._job_canvas_win = self._job_canvas.create_window(
            (0, 0), window=self._job_list_inner, anchor="nw")
        self._job_list_inner.bind("<Configure>",
            lambda e: self._job_canvas.configure(
                scrollregion=self._job_canvas.bbox("all")))
        self._job_canvas.bind("<Configure>",
            lambda e: self._job_canvas.itemconfig(
                self._job_canvas_win, width=e.width))

        # Add job form
        self._build_add_form(qf)

        # Queue buttons
        btn_frame = tk.Frame(qf, bg=PANEL, pady=10, padx=10)
        btn_frame.grid(row=3, column=0, sticky="ew")
        btn_frame.grid_columnconfigure(0, weight=1)
        btn_frame.grid_columnconfigure(1, weight=1)

        self._btn_start_queue = tk.Button(
            btn_frame, text="> START QUEUE",
            font=("Consolas", 10, "bold"), bg=ACCENT, fg="white",
            activebackground=ACCENT2, relief="flat", cursor="hand2",
            pady=8, command=self._start_queue)
        self._btn_start_queue.grid(row=0, column=0, sticky="ew", padx=(0, 4))

        self._btn_stop_queue = tk.Button(
            btn_frame, text="STOP",
            font=("Consolas", 10, "bold"), bg=RED, fg="white",
            activebackground="#c03030", relief="flat", cursor="hand2",
            pady=8, state="disabled", command=self._stop_queue)
        self._btn_stop_queue.grid(row=0, column=1, sticky="ew", padx=(4, 0))

        tk.Button(btn_frame, text="Clear finished / errors",
                  font=("Consolas", 9), bg=BORDER, fg=MUTED,
                  relief="flat", cursor="hand2", pady=6,
                  command=self._clear_finished).grid(
            row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))

    def _build_add_form(self, parent):
        form = tk.Frame(parent, bg=PANEL2, padx=12, pady=10)
        form.grid(row=2, column=0, sticky="ew")
        form.grid_columnconfigure(1, weight=1)

        tk.Label(form, text="ADD JOB", font=("Consolas", 8, "bold"),
                 bg=PANEL2, fg=ACCENT).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))

        def row_lbl(text, r):
            tk.Label(form, text=text, font=("Segoe UI", 9),
                     bg=PANEL2, fg=MUTED, anchor="w").grid(
                row=r, column=0, sticky="w", padx=(0, 6), pady=2)

        def row_entry(r, var, w=16):
            e = tk.Entry(form, textvariable=var, font=FONT_MONO,
                         bg=PANEL, fg=TEXT, insertbackground=ACCENT,
                         relief="flat", highlightthickness=1,
                         highlightbackground=BORDER,
                         highlightcolor=ACCENT, width=w)
            e.grid(row=r, column=1, sticky="ew", pady=2, ipady=4)
            return e

        def browse_btn(r, cmd):
            tk.Button(form, text="...", font=FONT_UI, bg=BORDER, fg=TEXT,
                      relief="flat", cursor="hand2", padx=4,
                      command=cmd).grid(row=r, column=2, padx=(4, 0), pady=2)

        row_lbl("Blender", 1)
        self._var_blender = tk.StringVar(value=self._detect_blender())
        row_entry(1, self._var_blender)
        browse_btn(1, self._browse_blender)

        row_lbl(".blend", 2)
        self._var_blend = tk.StringVar()
        row_entry(2, self._var_blend)
        browse_btn(2, self._browse_blend)

        row_lbl("Output", 3)
        self._var_output = tk.StringVar(value="//render/frame_")
        row_entry(3, self._var_output)
        browse_btn(3, self._browse_output)

        # Frames row
        fr_row = tk.Frame(form, bg=PANEL2)
        fr_row.grid(row=4, column=0, columnspan=3, sticky="ew", pady=2)
        tk.Label(fr_row, text="Frames", font=("Segoe UI", 9),
                 bg=PANEL2, fg=MUTED).pack(side="left")
        self._var_start = tk.StringVar(value="1")
        tk.Entry(fr_row, textvariable=self._var_start, font=FONT_MONO,
                 bg=PANEL, fg=TEXT, insertbackground=ACCENT,
                 relief="flat", highlightthickness=1,
                 highlightbackground=BORDER, highlightcolor=ACCENT,
                 width=5).pack(side="left", padx=(6, 2), ipady=4)
        tk.Label(fr_row, text="to", font=("Segoe UI", 9),
                 bg=PANEL2, fg=MUTED).pack(side="left")
        self._var_end = tk.StringVar(value="250")
        tk.Entry(fr_row, textvariable=self._var_end, font=FONT_MONO,
                 bg=PANEL, fg=TEXT, insertbackground=ACCENT,
                 relief="flat", highlightthickness=1,
                 highlightbackground=BORDER, highlightcolor=ACCENT,
                 width=5).pack(side="left", padx=(2, 0), ipady=4)

        row_lbl("Engine", 5)
        self._var_engine = tk.StringVar(value="CYCLES")
        ttk.Combobox(form, textvariable=self._var_engine,
                     values=["CYCLES", "BLENDER_EEVEE", "BLENDER_WORKBENCH"],
                     font=FONT_MONO, width=14, state="readonly").grid(
            row=5, column=1, columnspan=2, sticky="ew", pady=2)

        tk.Button(form, text="+ Add to Queue",
                  font=("Consolas", 10, "bold"),
                  bg=BLUE, fg="white", activebackground="#6ab5ff",
                  relief="flat", cursor="hand2", pady=7,
                  command=self._add_job).grid(
            row=6, column=0, columnspan=3, sticky="ew", pady=(8, 0))

    # ── Right: stats + log ─────────────────────────────────────────────────────
    def _build_right_panel(self, parent):
        rf = tk.Frame(parent, bg=BG)
        rf.grid(row=0, column=1, sticky="nsew")
        rf.grid_rowconfigure(3, weight=1)
        rf.grid_columnconfigure(0, weight=1)
        self._build_stats(rf)
        self._build_progress(rf)
        self._build_log(rf)

    def _build_stats(self, parent):
        stats = tk.Frame(parent, bg=BG, padx=20, pady=12)
        stats.grid(row=0, column=0, sticky="ew")
        for i in range(4):
            stats.grid_columnconfigure(i, weight=1)

        self._stat_widgets = {}
        cards = [
            ("FRAMES DONE", "0",  "of 0 total",  "_card_done"),
            ("FRAMES LEFT", "-",  "-",            "_card_left"),
            ("LAST FRAME",  "-",  "duration",     "_card_last"),
            ("ETA",         "-",  "-",            "_card_eta"),
        ]
        for i, (title, val, sub, key) in enumerate(cards):
            card = tk.Frame(stats, bg=PANEL, padx=14, pady=10)
            card.grid(row=0, column=i, sticky="nsew",
                      padx=(0 if i == 0 else 6, 0))
            tk.Label(card, text=title, font=("Consolas", 8),
                     bg=PANEL, fg=MUTED).pack(anchor="w")
            lv = tk.Label(card, text=val, font=FONT_HUGE, bg=PANEL, fg=TEXT)
            lv.pack(anchor="w")
            ls = tk.Label(card, text=sub, font=FONT_MONO, bg=PANEL, fg=MUTED)
            ls.pack(anchor="w")
            self._stat_widgets[key] = (lv, ls)

        self._lbl_status = tk.Label(
            stats, text="Idle - add jobs and press Start Queue",
            font=("Consolas", 10), bg=BG, fg=MUTED, anchor="w")
        self._lbl_status.grid(row=1, column=0, columnspan=4,
                               sticky="w", pady=(8, 0))

    def _build_progress(self, parent):
        pf = tk.Frame(parent, bg=BG, padx=20, pady=4)
        pf.grid(row=1, column=0, sticky="ew")
        pf.grid_columnconfigure(0, weight=1)

        top = tk.Frame(pf, bg=BG)
        top.grid(row=0, column=0, sticky="ew")
        top.grid_columnconfigure(0, weight=1)

        self._lbl_job_name = tk.Label(top, text="",
                 font=("Consolas", 9), bg=BG, fg=MUTED, anchor="w")
        self._lbl_job_name.grid(row=0, column=0, sticky="w")
        self._pct_lbl = tk.Label(top, text="0%",
                 font=("Consolas", 10), bg=BG, fg=ACCENT, anchor="e")
        self._pct_lbl.grid(row=0, column=1, sticky="e")

        # Per-job progress
        self._prog_canvas = tk.Canvas(pf, bg=BORDER, height=8,
                                       highlightthickness=0)
        self._prog_canvas.grid(row=1, column=0, sticky="ew", pady=(2, 0))
        self._prog_canvas.bind("<Configure>", self._redraw_progress)

        # Overall queue progress
        tk.Label(pf, text="QUEUE PROGRESS", font=("Consolas", 7),
                 bg=BG, fg=MUTED).grid(row=2, column=0, sticky="w", pady=(8, 0))
        self._batch_canvas = tk.Canvas(pf, bg=BORDER, height=5,
                                        highlightthickness=0)
        self._batch_canvas.grid(row=3, column=0, sticky="ew", pady=(2, 0))
        self._batch_canvas.bind("<Configure>", self._redraw_batch_progress)

    def _build_log(self, parent):
        lf = tk.Frame(parent, bg=BG, padx=20, pady=8)
        lf.grid(row=3, column=0, sticky="nsew")
        lf.grid_rowconfigure(1, weight=1)
        lf.grid_columnconfigure(0, weight=1)
        tk.Label(lf, text="OUTPUT LOG", font=("Consolas", 8),
                 bg=BG, fg=MUTED, anchor="w").grid(row=0, column=0, sticky="w")
        frame = tk.Frame(lf, bg=PANEL, highlightthickness=1,
                         highlightbackground=BORDER)
        frame.grid(row=1, column=0, sticky="nsew")
        frame.grid_rowconfigure(0, weight=1)
        frame.grid_columnconfigure(0, weight=1)
        self._log_text = tk.Text(frame, font=("Consolas", 9),
                                  bg=PANEL, fg=TEXT, insertbackground=ACCENT,
                                  relief="flat", wrap="none",
                                  state="disabled", padx=10, pady=8)
        self._log_text.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(frame, orient="vertical",
                            command=self._log_text.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self._log_text.configure(yscrollcommand=sb.set)
        self._log_text.tag_configure("frame",   foreground=ACCENT)
        self._log_text.tag_configure("saved",   foreground=GREEN)
        self._log_text.tag_configure("error",   foreground=RED)
        self._log_text.tag_configure("job_hdr", foreground=BLUE,
                                      font=("Consolas", 9, "bold"))
        self._log_text.tag_configure("normal",  foreground=TEXT)

    # ══════════════════════════════════════════════════════════════════════════
    # JOB LIST
    # ══════════════════════════════════════════════════════════════════════════
    def _rebuild_job_list(self):
        for w in self._job_list_inner.winfo_children():
            w.destroy()

        if not self._jobs:
            tk.Label(self._job_list_inner,
                     text="No jobs yet.\nFill the form and click\n'+ Add to Queue'",
                     font=("Segoe UI", 9), bg=PANEL2, fg=MUTED,
                     justify="center").pack(pady=30)
        else:
            for i, job in enumerate(self._jobs):
                self._make_job_row(job)

        total  = len(self._jobs)
        done   = sum(1 for j in self._jobs if j.status == ST_DONE)
        errors = sum(1 for j in self._jobs if j.status == ST_ERROR)
        parts  = [f"{total} job{'s' if total != 1 else ''}"]
        if done:   parts.append(f"{done} done")
        if errors: parts.append(f"{errors} err")
        self._lbl_queue_count.configure(text="  ".join(parts))
        self._redraw_batch_progress()

    def _make_job_row(self, job):
        is_current = (job is self._current_job)
        row_bg = "#1a1e2a" if is_current else PANEL2
        border_col = ACCENT if is_current else BORDER

        row = tk.Frame(self._job_list_inner, bg=row_bg,
                        pady=8, padx=10,
                        highlightthickness=1,
                        highlightbackground=border_col)
        row.pack(fill="x", padx=6, pady=3)
        row.grid_columnconfigure(1, weight=1)

        color = ST_COLOR[job.status]
        icon  = ST_ICON[job.status]

        # Status icon
        tk.Label(row, text=icon, font=("Consolas", 16, "bold"),
                 bg=row_bg, fg=color, width=2).grid(
            row=0, column=0, rowspan=2, sticky="ns", padx=(0, 8))

        # Name
        name_font = ("Consolas", 9, "bold") if is_current else ("Consolas", 9)
        tk.Label(row, text=job.name, font=name_font,
                 bg=row_bg, fg=TEXT, anchor="w").grid(
            row=0, column=1, sticky="ew")

        # Detail
        if job.status == ST_ERROR:
            detail = f"ERROR: {job.error_msg or 'unknown'}"
            detail_fg = RED
        elif job.status == ST_DONE and job.elapsed:
            detail = f"Frames {job.frame_range}  *  {fmt_duration(job.elapsed)}"
            detail_fg = GREEN
        else:
            detail = f"Frames {job.frame_range}  *  {job.engine}"
            detail_fg = MUTED
        tk.Label(row, text=detail, font=("Consolas", 8),
                 bg=row_bg, fg=detail_fg, anchor="w").grid(
            row=1, column=1, sticky="ew")

        # Remove button (waiting jobs only, when not running)
        if job.status == ST_WAITING and not self._batch_running:
            tk.Button(row, text="x", font=("Consolas", 9),
                      bg=row_bg, fg=MUTED, relief="flat",
                      activebackground=RED, activeforeground="white",
                      cursor="hand2",
                      command=lambda j=job: self._remove_job(j)).grid(
                row=0, column=2, rowspan=2, padx=(6, 0))

    # ══════════════════════════════════════════════════════════════════════════
    # QUEUE MANAGEMENT
    # ══════════════════════════════════════════════════════════════════════════
    def _add_job(self):
        blend = self._var_blend.get().strip()
        if not blend:
            messagebox.showerror("Missing File", "Please select a .blend file.")
            return
        if not os.path.exists(blend):
            messagebox.showerror("File Not Found", f"Cannot find:\n{blend}")
            return
        try:
            sf = int(self._var_start.get())
            ef = int(self._var_end.get())
            assert sf <= ef
        except Exception:
            messagebox.showerror("Invalid Frames",
                "Frames must be integers with start <= end.")
            return

        job = RenderJob(
            blend=blend,
            output=self._var_output.get().strip(),
            start_frame=sf,
            end_frame=ef,
            engine=self._var_engine.get().strip(),
        )
        self._jobs.append(job)
        self._rebuild_job_list()

        # Auto-suggest output for next job
        base    = os.path.splitext(os.path.basename(blend))[0]
        out_dir = os.path.dirname(blend)
        self._var_output.set(
            os.path.join(out_dir, base, "frame_").replace("\\", "/"))

    def _remove_job(self, job):
        if job in self._jobs:
            self._jobs.remove(job)
            self._rebuild_job_list()

    def _clear_finished(self):
        self._jobs = [j for j in self._jobs
                      if j.status not in (ST_DONE, ST_ERROR, ST_SKIPPED)]
        self._rebuild_job_list()

    # ══════════════════════════════════════════════════════════════════════════
    # BATCH EXECUTION
    # ══════════════════════════════════════════════════════════════════════════
    def _start_queue(self):
        waiting = [j for j in self._jobs if j.status == ST_WAITING]
        if not waiting:
            messagebox.showinfo("Nothing to render",
                "No waiting jobs.\nAdd jobs or clear finished ones first.")
            return
        blender = self._var_blender.get().strip()
        if not blender:
            messagebox.showerror("Missing Executable",
                "Please set the Blender executable path.")
            return

        self._batch_running  = True
        self._stop_requested = False
        self._btn_start_queue.configure(state="disabled")
        self._btn_stop_queue.configure(state="normal")
        self._rebuild_job_list()
        self._run_next_job()

    def _run_next_job(self):
        if self._stop_requested:
            self._batch_done()
            return

        waiting = [j for j in self._jobs if j.status == ST_WAITING]
        if not waiting:
            self._batch_done()
            return

        job = waiting[0]
        self._current_job = job
        job.status = ST_RUNNING

        blender = self._var_blender.get().strip()
        cmd = [blender, "-b", job.blend,
               "-o", job.output,
               "-E", job.engine,
               "-s", str(job.start_frame),
               "-e", str(job.end_frame),
               "-a"]

        # Reset tracker and UI for this job
        self._tracker = RenderTracker(job.start_frame, job.end_frame)
        self._running = True
        self._rebuild_job_list()
        self._refresh_stats()
        self._start_stat_ticker()

        # Drain stale queue
        while not self._q.empty():
            try: self._q.get_nowait()
            except queue.Empty: break

        # Log header for this job
        total_jobs = len(self._jobs)
        job_index  = self._jobs.index(job) + 1
        self._append_log(
            f"\n{'='*55}\n  JOB {job_index}/{total_jobs}: {job.blend}\n"
            f"  Frames {job.frame_range}  |  Engine: {job.engine}\n{'='*55}",
            tag="job_hdr")

        self._lbl_job_name.configure(
            text=f"Job {job_index}/{total_jobs}: {job.name}")
        self._lbl_batch_status.configure(
            text=f"Running job {job_index} of {total_jobs}", fg=YELLOW)

        self._thread = threading.Thread(
            target=self._run_blender, args=(cmd,), daemon=True)
        self._thread.start()

    def _batch_done(self):
        self._batch_running  = False
        self._current_job    = None
        self._running        = False
        self._stop_stat_ticker()
        self._btn_start_queue.configure(state="normal")
        self._btn_stop_queue.configure(state="disabled")
        self._rebuild_job_list()

        done   = sum(1 for j in self._jobs if j.status == ST_DONE)
        errors = sum(1 for j in self._jobs if j.status == ST_ERROR)
        total  = len(self._jobs)

        if self._stop_requested:
            msg = "Batch stopped by user."
            col = RED
        elif errors:
            msg = f"Done: {done}/{total} OK, {errors} error{'s' if errors > 1 else ''}"
            col = YELLOW
        else:
            msg = f"All {done} job{'s' if done != 1 else ''} completed successfully!"
            col = GREEN

        self._lbl_batch_status.configure(text=msg, fg=col)
        self._lbl_status.configure(text=msg, fg=col)
        self._redraw_batch_progress()

    def _stop_queue(self):
        self._stop_requested = True
        self._running = False
        if self._process:
            try: self._process.terminate()
            except Exception: pass
        if self._current_job and self._current_job.status == ST_RUNNING:
            self._current_job.status = ST_SKIPPED
        self._batch_done()

    # ══════════════════════════════════════════════════════════════════════════
    # BLENDER SUBPROCESS (background thread)
    # ══════════════════════════════════════════════════════════════════════════
    def _run_blender(self, cmd):
        try:
            flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            self._process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=False,
                bufsize=0,
                creationflags=flags
            )
            self._q.put(f"[PID {self._process.pid}] Blender started")

            buf = b""
            while self._running:
                chunk = self._process.stdout.read(256)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    self._q.put(raw.decode("utf-8", errors="replace"))
            if buf:
                self._q.put(buf.decode("utf-8", errors="replace"))

            self._process.wait()
            exit_code = self._process.returncode

        except FileNotFoundError:
            self._q.put("[ERROR] Blender executable not found.")
            exit_code = -1
        except Exception as ex:
            self._q.put(f"[ERROR] {ex}")
            exit_code = -1

        self._q.put(("__DONE__", exit_code))

    # ══════════════════════════════════════════════════════════════════════════
    # POLL (main thread — drains queue every 50ms)
    # ══════════════════════════════════════════════════════════════════════════
    def _poll(self):
        try:
            limit = 60
            while limit > 0:
                item = self._q.get_nowait()
                limit -= 1

                if isinstance(item, tuple) and item[0] == "__DONE__":
                    self._on_job_finished(item[1])
                else:
                    self._append_log(item)
                    if self._tracker:
                        if self._tracker.parse_line(item):
                            self._refresh_stats()

        except queue.Empty:
            pass

        self.after(50, self._poll)

    def _on_job_finished(self, exit_code):
        self._stop_stat_ticker()

        if self._tracker:
            self._tracker.finish()
            self._refresh_stats()

        job = self._current_job
        if job:
            frames_ok = self._tracker and self._tracker.frames_done > 0
            if exit_code == 0 or frames_ok:
                job.status  = ST_DONE
                job.elapsed = self._tracker.elapsed if self._tracker else None
            else:
                job.status    = ST_ERROR
                job.error_msg = f"exit code {exit_code}"

        self._running = False
        self._rebuild_job_list()

        # Wait 300ms then start next job (gives UI time to repaint)
        if self._batch_running and not self._stop_requested:
            self.after(300, self._run_next_job)
        else:
            self._batch_done()

    # ══════════════════════════════════════════════════════════════════════════
    # STAT TICKER
    # ══════════════════════════════════════════════════════════════════════════
    def _start_stat_ticker(self):
        self._stat_ticker_job = None
        self._tick_stats()

    def _stop_stat_ticker(self):
        if self._stat_ticker_job:
            self.after_cancel(self._stat_ticker_job)
            self._stat_ticker_job = None

    def _tick_stats(self):
        if self._running and self._tracker:
            t = self._tracker
            if t.frame_start_ts is not None and t._active_frame is not None:
                live = time.time() - t.frame_start_ts
                if t.last_frame_time is None or live > t.last_frame_time:
                    t.last_frame_time = live
            t._update_eta()
            self._refresh_stats()
            self._stat_ticker_job = self.after(250, self._tick_stats)

    # ══════════════════════════════════════════════════════════════════════════
    # STATS DISPLAY
    # ══════════════════════════════════════════════════════════════════════════
    def _get_pct(self):
        if not self._tracker or self._tracker.total_frames == 0:
            return 0.0
        return min(1.0, self._tracker.frames_done / self._tracker.total_frames)

    def _get_batch_pct(self):
        total = len(self._jobs)
        if total == 0:
            return 0.0
        done = sum(1 for j in self._jobs
                   if j.status in (ST_DONE, ST_ERROR, ST_SKIPPED))
        if self._tracker and self._current_job:
            done += self._get_pct()
        return min(1.0, done / total)

    def _redraw_progress(self, _e=None):
        c = self._prog_canvas
        c.delete("all")
        w = c.winfo_width(); h = c.winfo_height()
        fw = int(w * self._get_pct())
        if fw > 0:
            c.create_rectangle(0, 0, fw, h,    fill=ACCENT2, outline="")
            c.create_rectangle(0, 0, fw, h//2, fill=ACCENT,  outline="")

    def _redraw_batch_progress(self, _e=None):
        c = self._batch_canvas
        c.delete("all")
        w = c.winfo_width(); h = c.winfo_height()
        fw = int(w * self._get_batch_pct())
        if fw > 0:
            c.create_rectangle(0, 0, fw, h, fill=BLUE, outline="")

    def _refresh_stats(self):
        t = self._tracker
        if t is None:
            return
        done = t.frames_done
        total = t.total_frames
        left  = max(0, total - done)
        pct   = self._get_pct()

        v, s = self._stat_widgets["_card_done"]
        v.configure(text=str(done), fg=GREEN if done == total else ACCENT)
        s.configure(text=f"of {total} total")

        v, s = self._stat_widgets["_card_left"]
        v.configure(text=str(left), fg=GREEN if left == 0 else TEXT)
        s.configure(text=f"{pct*100:.1f}% complete")

        v, s = self._stat_widgets["_card_last"]
        if t.last_frame_time is not None:
            avg = sum(t.frame_times)/len(t.frame_times) if t.frame_times else 0
            v.configure(text=fmt_time_short(t.last_frame_time), fg=TEXT)
            s.configure(text=f"avg {fmt_time_short(avg)}")
        else:
            v.configure(text="-", fg=MUTED)
            s.configure(text="no frame yet")

        v, s = self._stat_widgets["_card_eta"]
        if t.eta is not None and t.eta > 0:
            eta_dt = datetime.now() + timedelta(seconds=t.eta)
            v.configure(text=fmt_duration(t.eta), fg=YELLOW)
            s.configure(text=f"done ~{eta_dt.strftime('%H:%M:%S')}")
        elif t.eta == 0:
            v.configure(text="Done!", fg=GREEN)
            s.configure(text="")
        else:
            v.configure(text="-", fg=MUTED)
            s.configure(text="calculating...")

        self._lbl_status.configure(text=t.status, fg=TEXT)
        self._pct_lbl.configure(text=f"{pct*100:.1f}%")
        self._redraw_progress()
        self._redraw_batch_progress()

    # ══════════════════════════════════════════════════════════════════════════
    # LOG
    # ══════════════════════════════════════════════════════════════════════════
    def _append_log(self, line, tag=None):
        self._log_text.configure(state="normal")
        if tag is None:
            if "Fra:" in line:
                tag = "frame"
            elif "Saved:" in line or "Append:" in line:
                tag = "saved"
            elif "error" in line.lower():
                tag = "error"
            else:
                tag = "normal"
        self._log_text.insert("end", line + "\n", tag)
        self._log_text.see("end")
        self._log_text.configure(state="disabled")

    # ══════════════════════════════════════════════════════════════════════════
    # CLOCK + BROWSE + CLOSE
    # ══════════════════════════════════════════════════════════════════════════
    def _start_clock(self):
        self._session_start = time.time()
        self._tick_clock()

    def _tick_clock(self):
        self._lbl_clock.configure(
            text=fmt_duration(time.time() - self._session_start))
        self._clock_job = self.after(1000, self._tick_clock)

    def _detect_blender(self):
        for path in [
            r"C:\Program Files\Blender Foundation\Blender 5.0\blender.exe",
            r"C:\Program Files\Blender Foundation\Blender 4.2\blender.exe",
            r"C:\Program Files\Blender Foundation\Blender 4.1\blender.exe",
            r"C:\Program Files\Blender Foundation\Blender 4.0\blender.exe",
            r"C:\Program Files\Blender Foundation\Blender 3.6\blender.exe",
            r"C:\Program Files\Blender Foundation\Blender\blender.exe",
        ]:
            if os.path.exists(path):
                return path
        return "blender"

    def _browse_blender(self):
        p = filedialog.askopenfilename(title="Select Blender Executable",
            filetypes=[("Executable", "*.exe"), ("All", "*.*")])
        if p: self._var_blender.set(p)

    def _browse_blend(self):
        p = filedialog.askopenfilename(title="Select .blend File",
            filetypes=[("Blender Project", "*.blend"), ("All", "*.*")])
        if p: self._var_blend.set(p)

    def _browse_output(self):
        p = filedialog.askdirectory(title="Select Output Directory")
        if p: self._var_output.set(p + "/frame_")

    def _on_close(self):
        if self._batch_running:
            if messagebox.askyesno("Quit", "Batch is running. Stop and quit?"):
                self._stop_queue()
            else:
                return
        if self._clock_job:
            self.after_cancel(self._clock_job)
        self.destroy()


if __name__ == "__main__":
    app = App()
    app.mainloop()
