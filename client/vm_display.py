#!/usr/bin/env python3
"""Native macOS viewer for the remote Gen5W VM test bench (tools/panel.py)."""
import io
import json
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request

from PIL import Image, ImageTk

BASE_URL = os.environ.get("VM_PANEL_URL", "http://127.0.0.1:8765").rstrip("/")
SCREEN_W, SCREEN_H = 1920, 720
DRAG_THRESHOLD_PX = 14


class PanelClient:
    def __init__(self, base_url: str):
        self.base_url = base_url
        self.token = None
        self.lock = threading.Lock()

    def fetch_token(self) -> str:
        req = urllib.request.Request(self.base_url + "/")
        with urllib.request.urlopen(req, timeout=5) as resp:
            html = resp.read().decode("utf-8", errors="replace")
        m = re.search(r'"token"\s*:\s*"([^"]+)"', html)
        if not m:
            raise RuntimeError("Could not find panel token on /")
        self.token = m.group(1)
        return self.token

    def get_screen(self) -> Image.Image:
        req = urllib.request.Request(self.base_url + "/screen.png")
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = resp.read()
        return Image.open(io.BytesIO(data)).convert("RGB")

    def post(self, path: str, payload: dict) -> dict:
        with self.lock:
            if not self.token:
                self.fetch_token()
            body = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                self.base_url + path,
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Panel-Token": self.token,
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code == 403:
                    # Panel restarted -> refresh token once and retry
                    self.fetch_token()
                    req.remove_header("X-panel-token")
                    req.add_header("X-Panel-Token", self.token)
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        return json.loads(resp.read().decode("utf-8"))
                raise


class VMDisplayApp:
    def __init__(self, root: tk.Tk, client: PanelClient):
        self.root = root
        self.client = client
        self.stopped = threading.Event()
        self.frames: queue.Queue = queue.Queue(maxsize=1)
        self.actions: queue.Queue = queue.Queue()

        self.root.title("IONIQ Gen5W — VM Test Bench")
        self.root.configure(bg="#0d0e12")

        # Initial 8:3 window sized comfortably for the MacBook screen
        max_w = min(1440, self.root.winfo_screenwidth() - 80)
        max_h = self.root.winfo_screenheight() - 160
        init_w = min(max_w, max_h * 8 // 3)
        init_h = init_w * 3 // 8

        self.canvas = tk.Canvas(
            root, width=init_w, height=init_h, bg="#000000", highlightthickness=0
        )
        self.canvas.pack(fill="both", expand=True)
        self.picture = self.canvas.create_image(0, 0, anchor="nw")
        self.photo = None
        self.last_image = None
        self.view_rect = (0, 0, init_w, init_h)  # (ox, oy, w, h)

        # Compact automotive hardware-key bar
        bar = tk.Frame(root, bg="#14161d", padx=10, pady=6)
        bar.pack(fill="x", side="bottom")

        btn_style = dict(
            bg="#222633",
            fg="#e8ecf5",
            activebackground="#343b50",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=10,
            pady=4,
            font=("SF Pro Text", 12, "bold"),
            cursor="pointinghand",
        )
        accent_style = dict(btn_style, bg="#25426b", activebackground="#31588f")
        danger_style = dict(btn_style, bg="#5c2329", activebackground="#7d2f38")

        hw_keys = [
            ("HOME", "home"),
            ("MAP", "map"),
            ("NAV", "nav"),
            ("RADIO", "radio"),
            ("MEDIA", "media"),
            ("SETUP", "setup"),
            ("◀", "seek_prev"),
            ("▶", "seek_next"),
        ]
        for label, key_name in hw_keys:
            tk.Button(
                bar,
                text=label,
                command=lambda k=key_name: self.enqueue("/api/key", {"name": k}, f"key {k}"),
                **btn_style,
            ).pack(side="left", padx=3)

        tk.Frame(bar, width=14, bg="#14161d").pack(side="left")

        tk.Button(
            bar,
            text="IGN ON",
            command=lambda: self.enqueue("/api/mcu", {"action": "ignition_on"}, "IGN ON"),
            **accent_style,
        ).pack(side="left", padx=3)
        tk.Button(
            bar,
            text="IGN OFF",
            command=lambda: self.enqueue("/api/mcu", {"action": "ignition_off"}, "IGN OFF"),
            **btn_style,
        ).pack(side="left", padx=3)
        tk.Button(
            bar,
            text="RESET",
            command=lambda: self.enqueue("/api/mcu", {"action": "reset"}, "RESET"),
            **danger_style,
        ).pack(side="left", padx=3)

        self.status_var = tk.StringVar(value="Connecting to VM…")
        tk.Label(
            bar,
            textvariable=self.status_var,
            bg="#14161d",
            fg="#8c95ab",
            font=("SF Mono", 11),
            anchor="e",
        ).pack(side="right", padx=6)

        # Mouse -> tap / swipe
        self.press_xy = None
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)
        self.canvas.bind("<Configure>", self.on_resize)

        # Keyboard shortcuts
        shortcuts = {
            "h": ("/api/key", {"name": "home"}, "key home"),
            "m": ("/api/key", {"name": "map"}, "key map"),
            "n": ("/api/key", {"name": "nav"}, "key nav"),
            "r": ("/api/key", {"name": "radio"}, "key radio"),
            "e": ("/api/key", {"name": "media"}, "key media"),
            "s": ("/api/key", {"name": "setup"}, "key setup"),
        }
        for ch, (path, payload, label) in shortcuts.items():
            self.root.bind(
                ch, lambda _ev, p=path, d=payload, l=label: self.enqueue(p, d, l)
            )
        self.root.bind("<Escape>", lambda _ev: self.enqueue("/api/key", {"name": "home"}, "key home"))
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        self.fps_count = 0
        self.fps_t0 = time.monotonic()
        self.fps = 0.0
        self.last_action_msg = ""

        threading.Thread(target=self.frame_loop, daemon=True).start()
        threading.Thread(target=self.action_loop, daemon=True).start()
        self.root.after(16, self.ui_tick)

    def canvas_to_unit(self, cx: int, cy: int):
        ox, oy, vw, vh = self.view_rect
        if vw <= 0 or vh <= 0:
            return None
        ux = int(round((cx - ox) * SCREEN_W / vw))
        uy = int(round((cy - oy) * SCREEN_H / vh))
        ux = max(0, min(SCREEN_W - 1, ux))
        uy = max(0, min(SCREEN_H - 1, uy))
        return ux, uy

    def on_press(self, ev):
        self.press_xy = (ev.x, ev.y)

    def on_release(self, ev):
        if not self.press_xy:
            return
        x1, y1 = self.press_xy
        x2, y2 = ev.x, ev.y
        self.press_xy = None
        p1 = self.canvas_to_unit(x1, y1)
        p2 = self.canvas_to_unit(x2, y2)
        if not p1 or not p2:
            return
        if abs(x2 - x1) < DRAG_THRESHOLD_PX and abs(y2 - y1) < DRAG_THRESHOLD_PX:
            self.enqueue("/api/tap", {"x": p2[0], "y": p2[1]}, f"tap {p2[0]},{p2[1]}")
        else:
            self.enqueue(
                "/api/swipe",
                {"x1": p1[0], "y1": p1[1], "x2": p2[0], "y2": p2[1]},
                f"swipe {p1[0]},{p1[1]}→{p2[0]},{p2[1]}",
            )

    def on_resize(self, _ev):
        if self.last_image is not None:
            self.render_image(self.last_image)

    def enqueue(self, path: str, payload: dict, label: str):
        self.last_action_msg = label
        self.actions.put((path, payload, label))

    def frame_loop(self):
        while not self.stopped.is_set():
            try:
                img = self.client.get_screen()
                if self.frames.full():
                    try:
                        self.frames.get_nowait()
                    except queue.Empty:
                        pass
                self.frames.put_nowait((img, None))
            except Exception as exc:
                if self.frames.full():
                    try:
                        self.frames.get_nowait()
                    except queue.Empty:
                        pass
                self.frames.put_nowait((None, str(exc)))
                time.sleep(0.5)
            else:
                time.sleep(0.15)

    def action_loop(self):
        while not self.stopped.is_set():
            try:
                path, payload, label = self.actions.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                res = self.client.post(path, payload)
                if not res.get("ok", True):
                    self.last_action_msg = f"{label}: {res.get('result', 'err')}"
            except Exception as exc:
                self.last_action_msg = f"{label} err: {exc}"

    def render_image(self, img: Image.Image):
        cw = max(1, self.canvas.winfo_width())
        ch = max(1, self.canvas.winfo_height())
        if cw * SCREEN_H > ch * SCREEN_W:
            vh = ch
            vw = max(1, ch * SCREEN_W // SCREEN_H)
        else:
            vw = cw
            vh = max(1, cw * SCREEN_H // SCREEN_W)
        ox = (cw - vw) // 2
        oy = (ch - vh) // 2
        self.view_rect = (ox, oy, vw, vh)
        resized = img.resize((vw, vh), Image.Resampling.BILINEAR)
        self.photo = ImageTk.PhotoImage(resized)
        self.canvas.coords(self.picture, ox, oy)
        self.canvas.itemconfigure(self.picture, image=self.photo)

    def ui_tick(self):
        if self.stopped.is_set():
            return
        try:
            img, err = self.frames.get_nowait()
            if img is not None:
                self.last_image = img
                self.render_image(img)
                self.fps_count += 1
                now = time.monotonic()
                if now - self.fps_t0 >= 2.0:
                    self.fps = self.fps_count / (now - self.fps_t0)
                    self.fps_count = 0
                    self.fps_t0 = now
                suffix = f" · {self.last_action_msg}" if self.last_action_msg else ""
                self.status_var.set(f"{self.fps:.1f} fps · {BASE_URL}{suffix}")
            elif err:
                self.status_var.set(f"Waiting for VM ({err})")
        except queue.Empty:
            pass
        self.root.after(20, self.ui_tick)

    def on_close(self):
        self.stopped.set()
        self.root.destroy()


def main():
    client = PanelClient(BASE_URL)
    root = tk.Tk()
    VMDisplayApp(root, client)
    root.mainloop()


if __name__ == "__main__":
    main()
