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
BORDER    = "#1e2330"
ACCENT    = "#e8622a"
ACCENT2   = "#f0944d"
TEXT      = "#d4dae8"
MUTED     = "#5a6070"
GREEN     = "#3ecf74"
YELLOW    = "#f0c040"
RED       = "#e84040"
FONT_MONO = ("Consolas", 10)
FONT_UI   = ("Segoe UI", 10)
FONT_HUGE = ("Segoe UI Light", 26)

def fmt_duration(seconds):
    if seconds is None or seconds < 0:
        return "--:--:--"
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    return f"{h:02d}:{m:02d}:{s:02d}"

def fmt_time_short(seconds):
    if seconds is None:
        return u"\u2013"
    if seconds < 60:
        return f"{seconds:.1f}s"
    m = int(seconds // 60)
    s = seconds % 60
    return f"{m}m {s:.0f}s"


class RenderTracker:
    """
    Blender 5.0 log format:
      MM:SS.sss  render  | Rendering frame N
      MM:SS.sss  render  | Fra: N | Mem: XM | <status>
      MM:SS.sss  render  | Rendering frame N done. (M:SS.ss)
      MM:SS.sss  render  | Saved: "path/frame0001.png"

    The timestamp at the START of every line is Blender total elapsed time.
    We diff consecutive timestamps to get accurate per-frame durations.
    """

    LINE_TS_RE      = re.compile(r"^(\d+):(\d{2}\.\d+)")
    RENDER_FRAME_RE = re.compile(r"Rendering frame (\d+)$")
    FRA_RE          = re.compile(r"Fra:\s*(\d+)\s*\|")
    SAVED_RE        = re.compile(r"(?:Saved|Append):\s*[\"\'\s]?([^\"\'\'|\n]+)", re.IGNORECASE)
    FRAME_DONE_RE   = re.compile(r"Rendering frame (\d+) done\.\s*\(?([\d:\.]+)\)?")

    def __init__(self, start_frame, end_frame):
        self.start_frame   = start_frame
        self.end_frame     = end_frame
        self.total_frames  = end_frame - start_frame + 1

        self.current_frame   = None
        self.frames_done     = 0
        self.frame_times     = deque(maxlen=20)
        self.last_frame_time = None
        self.eta             = None
        self.frame_start_ts  = None   # wall clock
        self.frame_start_bts = None   # blender elapsed seconds at frame start
        self.session_start   = time.time()
        self.elapsed         = 0
        self.status          = "Waiting..."
        self.finished        = False

        self._active_frame   = None
        self._last_done_frame = None

    @staticmethod
    def _parse_bts(m):
        return int(m.group(1)) * 60 + float(m.group(2))

    def parse_line(self, line):
        raw = line.strip()
        if not raw:
            return False

        changed = False

        # Blender elapsed timestamp at line start
        bm  = self.LINE_TS_RE.match(raw)
        bts = self._parse_bts(bm) if bm else None

        # 1. "Rendering frame N" -> frame starting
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

        # 2. "Fra: N |" lines -> update live elapsed for LAST FRAME card
        fr = self.FRA_RE.search(raw)
        if fr and bts is not None and self._active_frame is not None:
            if self.frame_start_bts is not None:
                live = bts - self.frame_start_bts
                if live > 0:
                    self.last_frame_time = live
                    changed = True

        # 3. "Rendering frame N done." -> most reliable completion signal
        fd = self.FRAME_DONE_RE.search(raw)
        if fd:
            self._commit_frame(int(fd.group(1)), bts)
            changed = True

        # 4. "Saved:" / "Append:" -> backup completion signal
        sm = self.SAVED_RE.search(raw)
        if sm and self._active_frame is not None:
            self._commit_frame(self._active_frame, bts)
            changed = True

        if changed:
            self.elapsed = time.time() - self.session_start
            self._update_eta()

        return changed

    def _commit_frame(self, frame, bts):
        """Record a completed frame. Idempotent — safe to call twice."""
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
        self.minsize(780, 620)

        self._process    = None
        self._tracker    = None
        self._thread     = None
        self._running    = False
        self._clock_job  = None

        # THE FIX: background thread only writes here; main thread reads here.
        self._q = queue.Queue()

        self._build_ui()
        self._start_clock()
        self._poll()                   # start 50ms drain loop on main thread
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ── Queue drain loop (main thread only) ────────────────────────────────────
    def _poll(self):
        """Drain the line queue, parse stats, update UI. Runs on main thread."""
        try:
            limit = 40          # process up to 40 lines per tick
            while limit > 0:
                item = self._q.get_nowait()
                limit -= 1

                if item is None:
                    # Sentinel: render subprocess finished
                    if self._tracker:
                        self._tracker.finish()
                        self._refresh_stats()
                        self._reset_ui(completed=True)
                else:
                    # Regular log line
                    self._append_log(item)
                    if self._tracker:
                        if self._tracker.parse_line(item):
                            self._refresh_stats()

        except queue.Empty:
            pass

        self.after(50, self._poll)

    # ── UI build ────────────────────────────────────────────────────────────────
    def _build_ui(self):
        self._build_header()
        self._build_config()
        self._build_stats()
        self._build_progress()
        self._build_log()
        self._build_controls()
        self.grid_rowconfigure(4, weight=1)
        self.grid_columnconfigure(0, weight=1)

    def _build_header(self):
        hdr = tk.Frame(self, bg=PANEL, pady=18)
        hdr.grid(row=0, column=0, sticky="ew")
        hdr.grid_columnconfigure(0, weight=1)
        tk.Frame(hdr, bg=ACCENT, width=4).place(x=0, y=0, relheight=1)
        tk.Label(hdr, text="  >  BLENDER RENDER TRACKER",
                 font=("Consolas", 14, "bold"),
                 bg=PANEL, fg=ACCENT, padx=28).pack(side="left")
        self._lbl_clock = tk.Label(hdr, text="00:00:00",
                                   font=("Consolas", 20),
                                   bg=PANEL, fg=TEXT, padx=24)
        self._lbl_clock.pack(side="right")
        tk.Label(hdr, text="SESSION", font=("Consolas", 8),
                 bg=PANEL, fg=MUTED, padx=8).pack(side="right")

    def _build_config(self):
        cfg = tk.Frame(self, bg=BG, padx=24, pady=14)
        cfg.grid(row=1, column=0, sticky="ew")
        cfg.grid_columnconfigure(1, weight=1)

        def lbl(text, r, c):
            tk.Label(cfg, text=text, font=FONT_UI,
                     bg=BG, fg=MUTED, anchor="w").grid(
                row=r, column=c, sticky="w", padx=(0,8), pady=3)

        def entry(r, c, var, w=14):
            e = tk.Entry(cfg, textvariable=var, font=FONT_MONO,
                         bg=PANEL, fg=TEXT, insertbackground=ACCENT,
                         relief="flat", highlightthickness=1,
                         highlightbackground=BORDER, highlightcolor=ACCENT,
                         width=w)
            e.grid(row=r, column=c, sticky="ew", pady=3, ipady=5)
            return e

        def bbtn(r, cmd):
            tk.Button(cfg, text="Browse...", font=FONT_UI,
                      bg=BORDER, fg=TEXT, relief="flat",
                      activebackground=ACCENT, cursor="hand2",
                      command=cmd).grid(row=r, column=4,
                                        padx=(6,0), pady=3, ipady=4, ipadx=8)

        lbl("Blender Executable", 0, 0)
        self._var_blender = tk.StringVar(value=self._detect_blender())
        entry(0, 1, self._var_blender, w=40).grid(columnspan=3, sticky="ew")
        bbtn(0, self._browse_blender)

        lbl(".blend File", 1, 0)
        self._var_blend = tk.StringVar()
        entry(1, 1, self._var_blend, w=40).grid(columnspan=3, sticky="ew")
        bbtn(1, self._browse_blend)

        lbl("Output Path", 2, 0)
        self._var_output = tk.StringVar(value="//render/frame_")
        entry(2, 1, self._var_output, w=40).grid(columnspan=3, sticky="ew")
        bbtn(2, self._browse_output)

        lbl("Start Frame", 3, 0)
        self._var_start = tk.StringVar(value="1")
        entry(3, 1, self._var_start, w=8)

        lbl("End Frame", 3, 2)
        self._var_end = tk.StringVar(value="250")
        entry(3, 3, self._var_end, w=8)

        lbl("Render Engine", 4, 0)
        self._var_engine = tk.StringVar(value="CYCLES")
        ttk.Combobox(cfg, textvariable=self._var_engine,
                     values=["CYCLES","BLENDER_EEVEE","BLENDER_WORKBENCH"],
                     font=FONT_MONO, width=20, state="readonly").grid(
            row=4, column=1, sticky="w", pady=3)

    def _build_stats(self):
        stats = tk.Frame(self, bg=BG, padx=24, pady=8)
        stats.grid(row=2, column=0, sticky="ew")
        for i in range(4):
            stats.grid_columnconfigure(i, weight=1)

        self._stat_widgets = {}
        cards = [
            ("FRAMES DONE", "0", "of 0 total",   "_card_done"),
            ("FRAMES LEFT", "-", "-",             "_card_left"),
            ("LAST FRAME",  "-", "duration",      "_card_last"),
            ("ETA",         "-", "-",             "_card_eta"),
        ]
        for i, (title, val, sub, key) in enumerate(cards):
            card = tk.Frame(stats, bg=PANEL, padx=18, pady=12)
            card.grid(row=0, column=i, sticky="nsew",
                      padx=(0 if i == 0 else 8, 0))
            tk.Label(card, text=title, font=("Consolas", 8),
                     bg=PANEL, fg=MUTED).pack(anchor="w")
            lv = tk.Label(card, text=val, font=FONT_HUGE, bg=PANEL, fg=TEXT)
            lv.pack(anchor="w")
            ls = tk.Label(card, text=sub, font=FONT_MONO, bg=PANEL, fg=MUTED)
            ls.pack(anchor="w")
            self._stat_widgets[key] = (lv, ls)

        self._lbl_status = tk.Label(
            stats, text="Idle - configure and press Start Render",
            font=("Consolas", 10), bg=BG, fg=MUTED, anchor="w")
        self._lbl_status.grid(row=1, column=0, columnspan=4,
                               sticky="w", pady=(10, 0))

    def _build_progress(self):
        pf = tk.Frame(self, bg=BG, padx=24, pady=4)
        pf.grid(row=3, column=0, sticky="ew")
        pf.grid_columnconfigure(0, weight=1)
        self._pct_lbl = tk.Label(pf, text="0%", font=("Consolas", 10),
                                  bg=BG, fg=ACCENT, anchor="e")
        self._pct_lbl.grid(row=0, column=0, sticky="e")
        self._prog_canvas = tk.Canvas(pf, bg=BORDER, height=8,
                                       highlightthickness=0)
        self._prog_canvas.grid(row=1, column=0, sticky="ew", pady=(2,0))
        self._prog_canvas.bind("<Configure>", self._redraw_progress)

    def _redraw_progress(self, _event=None):
        c = self._prog_canvas
        c.delete("all")
        w = c.winfo_width()
        h = c.winfo_height()
        pct = self._get_pct()
        fw = int(w * pct)
        if fw > 0:
            c.create_rectangle(0, 0, fw, h,    fill=ACCENT2, outline="")
            c.create_rectangle(0, 0, fw, h//2, fill=ACCENT,  outline="")

    def _get_pct(self):
        if not self._tracker or self._tracker.total_frames == 0:
            return 0.0
        return min(1.0, self._tracker.frames_done / self._tracker.total_frames)

    def _build_log(self):
        lf = tk.Frame(self, bg=BG, padx=24, pady=8)
        lf.grid(row=4, column=0, sticky="nsew")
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
                                  bg=PANEL, fg=TEXT,
                                  insertbackground=ACCENT,
                                  relief="flat", wrap="none",
                                  state="disabled", padx=10, pady=8)
        self._log_text.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(frame, orient="vertical",
                            command=self._log_text.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self._log_text.configure(yscrollcommand=sb.set)
        self._log_text.tag_configure("frame",  foreground=ACCENT)
        self._log_text.tag_configure("saved",  foreground=GREEN)
        self._log_text.tag_configure("error",  foreground=RED)
        self._log_text.tag_configure("normal", foreground=TEXT)

    def _build_controls(self):
        ctrl = tk.Frame(self, bg=PANEL, padx=24, pady=14)
        ctrl.grid(row=5, column=0, sticky="ew")
        self._btn_start = tk.Button(
            ctrl, text=">  START RENDER",
            font=("Consolas", 11, "bold"), bg=ACCENT, fg="white",
            activebackground=ACCENT2, relief="flat", cursor="hand2",
            padx=22, pady=10, command=self._start_render)
        self._btn_start.pack(side="left")
        self._btn_stop = tk.Button(
            ctrl, text="STOP",
            font=("Consolas", 11, "bold"), bg=RED, fg="white",
            activebackground="#c03030", relief="flat", cursor="hand2",
            padx=22, pady=10, state="disabled", command=self._stop_render)
        self._btn_stop.pack(side="left", padx=10)
        tk.Button(ctrl, text="CLEAR LOG",
                  font=("Consolas", 10), bg=BORDER, fg=MUTED,
                  activebackground=PANEL, relief="flat", cursor="hand2",
                  padx=16, pady=10, command=self._clear_log).pack(side="left")
        self._lbl_pid = tk.Label(ctrl, text="",
                                  font=("Consolas", 9), bg=PANEL, fg=MUTED)
        self._lbl_pid.pack(side="right")

    # ── Helpers ────────────────────────────────────────────────────────────────
    def _detect_blender(self):
        for path in [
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
        p = filedialog.askopenfilename(
            title="Select Blender Executable",
            filetypes=[("Executable","*.exe"),("All","*.*")])
        if p:
            self._var_blender.set(p)

    def _browse_blend(self):
        p = filedialog.askopenfilename(
            title="Select .blend File",
            filetypes=[("Blender Project","*.blend"),("All","*.*")])
        if p:
            self._var_blend.set(p)

    def _browse_output(self):
        p = filedialog.askdirectory(title="Select Output Directory")
        if p:
            self._var_output.set(p + "/frame_")

    def _clear_log(self):
        self._log_text.configure(state="normal")
        self._log_text.delete("1.0", "end")
        self._log_text.configure(state="disabled")

    def _append_log(self, line):
        self._log_text.configure(state="normal")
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

    # ── Clock ──────────────────────────────────────────────────────────────────
    def _start_clock(self):
        self._session_start = time.time()
        self._tick_clock()

    def _tick_clock(self):
        self._lbl_clock.configure(
            text=fmt_duration(time.time() - self._session_start))
        self._clock_job = self.after(1000, self._tick_clock)

    # ── Render start/stop ──────────────────────────────────────────────────────
    def _start_render(self):
        blend = self._var_blend.get().strip()
        if not blend:
            messagebox.showerror("Missing File", "Please select a .blend file.")
            return
        blender = self._var_blender.get().strip()
        if not blender:
            messagebox.showerror("Missing Executable",
                                  "Please select the Blender executable.")
            return
        try:
            sf = int(self._var_start.get())
            ef = int(self._var_end.get())
            assert sf <= ef
        except Exception:
            messagebox.showerror("Invalid Frames",
                "Start/End frames must be valid integers with start <= end.")
            return

        cmd = [blender, "-b", blend,
               "-o", self._var_output.get().strip(),
               "-E", self._var_engine.get().strip(),
               "-s", str(sf), "-e", str(ef), "-a"]

        # Drain leftover queue items from any prior render
        while not self._q.empty():
            try:
                self._q.get_nowait()
            except queue.Empty:
                break

        self._tracker = RenderTracker(sf, ef)
        self._running = True
        self._btn_start.configure(state="disabled")
        self._btn_stop.configure(state="normal")
        self._lbl_status.configure(text="Starting Blender...", fg=YELLOW)
        self._refresh_stats()   # show 0/N immediately on start
        self._start_stat_ticker()  # begin live ETA/timer countdown

        self._thread = threading.Thread(
            target=self._run_blender, args=(cmd,), daemon=True)
        self._thread.start()

    def _run_blender(self, cmd):
        """
        Background thread. NEVER touches tkinter. Only writes to self._q.
        None is the sentinel meaning 'process finished'.
        """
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
                    line = raw.decode("utf-8", errors="replace")
                    self._q.put(line)
            # flush remainder
            if buf:
                self._q.put(buf.decode("utf-8", errors="replace"))

            self._process.wait()

        except FileNotFoundError:
            self._q.put("[ERROR] Blender executable not found. Check the path.")
        except Exception as ex:
            self._q.put(f"[ERROR] {ex}")

        # Always send sentinel
        self._q.put(None)

    def _stop_render(self):
        self._running = False
        if self._process:
            try:
                self._process.terminate()
            except Exception:
                pass
        self._lbl_status.configure(text="Render stopped by user.", fg=RED)
        self._reset_ui()

    def _reset_ui(self, completed=False):
        self._running = False
        self._stop_stat_ticker()
        self._btn_start.configure(state="normal")
        self._btn_stop.configure(state="disabled")
        self._lbl_pid.configure(text="")
        if completed and self._tracker:
            self._refresh_stats()
            self._lbl_status.configure(
                text=f"Render complete!  Elapsed: "
                     f"{fmt_duration(self._tracker.elapsed)}",
                fg=GREEN)

    def _start_stat_ticker(self):
        """Tick every 250ms to update ETA countdown and live frame timer."""
        self._stat_ticker_job = None
        self._tick_stats()

    def _stop_stat_ticker(self):
        if hasattr(self, "_stat_ticker_job") and self._stat_ticker_job:
            self.after_cancel(self._stat_ticker_job)
            self._stat_ticker_job = None

    def _tick_stats(self):
        """Called every 250ms to keep LAST FRAME card live via wall clock."""
        if self._running and self._tracker:
            t = self._tracker
            # Update live elapsed for current frame using wall clock
            # so LAST FRAME card ticks up in real time between Blender lines
            if t.frame_start_ts is not None and t._active_frame is not None:
                live_secs = time.time() - t.frame_start_ts
                if t.last_frame_time is None or live_secs > t.last_frame_time:
                    t.last_frame_time = live_secs
            # Recompute ETA from actual frame_times average (never fake-decrement)
            t._update_eta()
            self._refresh_stats()
            self._stat_ticker_job = self.after(250, self._tick_stats)

    def _refresh_stats(self):
        t = self._tracker
        if t is None:
            return

        done  = t.frames_done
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

    # ── Close ──────────────────────────────────────────────────────────────────
    def _on_close(self):
        if self._running:
            if messagebox.askyesno("Quit",
                                    "Render is running. Stop and quit?"):
                self._stop_render()
            else:
                return
        if self._clock_job:
            self.after_cancel(self._clock_job)
        self.destroy()


if __name__ == "__main__":
    app = App()
    app.mainloop()
