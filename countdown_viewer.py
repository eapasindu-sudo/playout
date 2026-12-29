"""Endora Countdown Viewer: shows one NDI source (Playout's "<name> - Countdown") in a window, for a laptop
or a second PC on the same network. Picks the Countdown source by itself; F11 or double-click = full screen,
Esc leaves full screen. The source it showed last is remembered."""
import json
import os
import sys
import time
import tkinter as tk
from tkinter import ttk

from PIL import Image, ImageTk

from ndi_io import LiveInput, SourceFinder

W, H = 1280, 720            # the picture is received at this size, then fitted to the window
CONF = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "Endora Countdown Viewer", "settings.json")


def load_conf():
    try:
        with open(CONF, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_conf(d):
    try:
        os.makedirs(os.path.dirname(CONF), exist_ok=True)
        with open(CONF, "w", encoding="utf-8") as f:
            json.dump(d, f)
    except Exception:
        pass


class Viewer:
    def __init__(self, root):
        self.root = root
        self.conf = load_conf()
        self.finder = SourceFinder()
        self.inp = LiveInput(self.finder, W, H)
        self.full = False
        self.photo = None
        self._names, self._names_t = [], 0.0
        root.title("Endora Countdown Viewer")
        root.configure(bg="black")
        root.geometry("960x600")
        bar = tk.Frame(root, bg="#15171a")
        bar.pack(side="top", fill="x")
        tk.Label(bar, text="NDI source", bg="#15171a", fg="#c9ccd1").pack(side="left", padx=(10, 6), pady=6)
        self.pick = ttk.Combobox(bar, state="readonly", width=48)
        self.pick.pack(side="left", pady=6)
        self.pick.bind("<<ComboboxSelected>>", lambda e: self.use(self.pick.get()))
        tk.Button(bar, text="Full screen (F11)", command=self.toggle).pack(side="left", padx=8)
        self.status = tk.Label(bar, text="", bg="#15171a", fg="#8a8f98")
        self.status.pack(side="left", padx=8)
        self.bar = bar
        self.canvas = tk.Canvas(root, bg="black", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.img_id = self.canvas.create_image(0, 0, anchor="center")
        self.msg_id = self.canvas.create_text(0, 0, text="Looking for Playout's Countdown on the network...",
                                              fill="#8a8f98", font=("Segoe UI", 18))
        root.bind("<F11>", lambda e: self.toggle())
        root.bind("<Escape>", lambda e: self.toggle(False))
        self.canvas.bind("<Double-Button-1>", lambda e: self.toggle())
        root.protocol("WM_DELETE_WINDOW", self.quit)
        self.source = self.conf.get("source")
        if self.source:
            self.inp.set_source(self.source)
        self.tick()

    def use(self, name):
        if name and name != self.source:
            self.source = name
            self.inp.set_source(name)
            self.conf["source"] = name
            save_conf(self.conf)

    def toggle(self, on=None):
        self.full = (not self.full) if on is None else on
        self.root.attributes("-fullscreen", self.full)
        if self.full:
            self.bar.pack_forget()
            self.root.config(cursor="none")
        else:
            self.bar.pack(side="top", fill="x", before=self.canvas)
            self.root.config(cursor="")

    def refresh_sources(self):
        now = time.monotonic()
        if now - self._names_t < 2.0:
            return
        self._names_t = now
        try:
            names = self.finder.names()
        except Exception:
            names = []
        if names != self._names:
            self._names = names
            self.pick["values"] = names
        if self.source not in names:
            # first start, or the remembered source is gone: take Playout's Countdown when it appears
            cd = [n for n in names if n.rstrip(")").endswith("- Countdown")]
            if cd and (not self.source or self.source not in names):
                self.use(cd[0])
        if self.source:
            self.pick.set(self.source)

    def tick(self):
        t0 = time.monotonic()
        self.refresh_sources()
        video = None
        try:
            video, _a = self.inp.grab(1600)
        except Exception:
            video = None
        cw, ch = max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height())
        self.canvas.coords(self.img_id, cw // 2, ch // 2)
        self.canvas.coords(self.msg_id, cw // 2, ch // 2)
        if video is not None:
            im = Image.frombuffer("RGBA", (W, H), video, "raw", "BGRA", 0, 1).convert("RGB")
            s = min(cw / W, ch / H)
            size = (max(1, int(W * s)), max(1, int(H * s)))
            if size != (W, H):
                im = im.resize(size, Image.BILINEAR)
            if self.photo is None or (self.photo.width(), self.photo.height()) != size:
                self.photo = ImageTk.PhotoImage(im)
                self.canvas.itemconfigure(self.img_id, image=self.photo)
            else:
                self.photo.paste(im)
            self.canvas.itemconfigure(self.msg_id, text="")
            self.status.config(text="receiving")
        else:
            self.canvas.itemconfigure(self.msg_id, text=(f"Waiting for {self.source}..." if self.source else
                                                         "Looking for Playout's Countdown on the network...\n"
                                                         "Playout: Settings > NDI > Countdown"))
            if self.photo is not None:
                self.photo = None
                self.canvas.itemconfigure(self.img_id, image="")
            self.status.config(text="no picture")
        wait = max(5, 40 - int((time.monotonic() - t0) * 1000))
        self.root.after(wait, self.tick)

    def quit(self):
        try:
            self.inp.set_source(None)
            self.finder.close()
        except Exception:
            pass
        self.root.destroy()


def main():
    if "--selftest" in sys.argv:            # CI: the exe starts, the NDI library loads, it can look for sources
        f = SourceFinder()
        time.sleep(1)
        print("NDI sources:", f.names())
        f.close()
        return
    root = tk.Tk()
    try:
        here = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        root.iconbitmap(os.path.join(here, "endora-playout.ico"))
    except Exception:
        pass
    Viewer(root)
    root.mainloop()


if __name__ == "__main__":
    main()
