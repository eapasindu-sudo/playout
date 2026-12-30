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

from cyndilib import Receiver
from cyndilib.video_frame import VideoFrameSync
from cyndilib.wrapper.ndi_recv import RecvBandwidth, RecvColorFormat

from ndi_io import SourceFinder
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


class VideoIn:
    """One NDI source, pictures only (no sound), at the size the source sends; scaled to the window with PIL."""

    def __init__(self, finder):
        self.finder = finder
        self.name, self.receiver, self.video, self._try = None, None, None, 0.0

    def set_source(self, name):
        if self.receiver is not None:
            try:
                self.receiver.disconnect()
            except Exception:
                pass
        self.name, self.receiver, self._try = name or None, None, 0.0

    def grab(self):
        """A PIL RGB picture of the newest frame, or None."""
        if self.receiver is None:
            if not self.name or time.monotonic() - self._try < 2.0:
                return None
            self._try = time.monotonic()
            src = self.finder.get(self.name)
            if src is None:
                return None
            r = Receiver(color_format=RecvColorFormat.BGRX_BGRA, bandwidth=RecvBandwidth.highest,
                         recv_name="Endora Countdown Viewer")
            self.video = VideoFrameSync()
            r.frame_sync.set_video_frame(self.video)
            r.set_source(src)
            self.receiver = r
        self.receiver.frame_sync.capture_video()
        w, h = self.video.get_resolution()
        if w <= 0 or h <= 0:
            return None
        arr = self.video.get_array()
        stride = self.video.get_line_stride() or w * 4
        if len(arr) < stride * h:
            return None
        return Image.frombuffer("RGBA", (w, h), bytes(arr[:stride * h]), "raw", "BGRA", stride, 1).convert("RGB")


class Viewer:
    def __init__(self, root):
        self.root = root
        self.conf = load_conf()
        self.finder = SourceFinder()
        self.inp = VideoIn(self.finder)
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
        tk.Button(bar, text="Refresh", command=self.refresh).pack(side="left", padx=(8, 0))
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

    def refresh(self):
        """Look for the NDI sources again and connect to the picked one again."""
        try:
            self.finder.close()
        except Exception:
            pass
        self.finder = SourceFinder()
        self.inp.finder = self.finder
        self.inp.set_source(self.source)
        self._names, self._names_t = [], 0.0
        self.status.config(text="looking for sources...")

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
        try:
            self._tick()
        except Exception as e:                  # never stop the loop: show what went wrong
            self.status.config(text=f"error: {e}")
            try:
                with open(os.path.join(os.path.dirname(CONF), "viewer.log"), "a", encoding="utf-8") as f:
                    import traceback
                    f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + traceback.format_exc() + "\n")
            except Exception:
                pass
        wait = max(5, 40 - int((time.monotonic() - t0) * 1000))
        self.root.after(wait, self.tick)

    def _tick(self):
        self.refresh_sources()
        im = None
        err = ""
        try:
            im = self.inp.grab()
        except Exception as e:
            im, err = None, str(e)
            self.inp.set_source(self.source)    # connect again
        cw, ch = max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height())
        self.canvas.coords(self.img_id, cw // 2, ch // 2)
        self.canvas.coords(self.msg_id, cw // 2, ch // 2)
        if im is not None:
            W, H = im.size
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
            self.status.config(text=("error: " + err) if err else "no picture")

    def quit(self):
        try:
            self.inp.set_source(None)
            self.finder.close()
        except Exception:
            pass
        self.root.destroy()


def allow_firewall():
    """Windows Firewall: let this exe receive NDI on every network (private and public), asked once (UAC)."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    conf = load_conf()
    exe = sys.executable
    if conf.get("firewall") == exe:
        return
    import subprocess
    try:
        out = subprocess.run(["netsh", "advfirewall", "firewall", "show", "rule", "name=Endora Countdown Viewer"],
                             capture_output=True, text=True, creationflags=0x08000000).stdout
    except Exception:
        out = ""
    if exe.lower() not in out.lower():
        import ctypes
        args = (f'advfirewall firewall add rule name="Endora Countdown Viewer" dir=in action=allow '
                f'program="{exe}" enable=yes profile=any')
        if ctypes.windll.shell32.ShellExecuteW(None, "runas", "netsh", args, None, 0) <= 32:
            return                            # said no: Windows asks itself when the first picture comes
    conf["firewall"] = exe
    save_conf(conf)


def main():
    if "--selftest" in sys.argv:            # CI: the exe starts, the NDI library loads, it can look for sources
        f = SourceFinder()
        time.sleep(1)
        print("NDI sources:", f.names())
        f.close()
        return
    try:
        allow_firewall()
    except Exception:
        pass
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
