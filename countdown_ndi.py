"""The ad countdown as its own NDI output ("<name> - Countdown"): a full picture, never on air.

Shows the clip on air with its time left as a timecode (HH:MM:SS:FF), the ad block's time left, and the time
left until Playout goes live. Drawn on the NDI output's own thread (ExtraOutput compose), only while someone
receives it, and only when the text changes."""
import numpy as np
from PIL import Image, ImageDraw

WHITE, DIM, AMBER, RED, GREEN = (255, 255, 255), (138, 143, 152), (255, 176, 32), (255, 59, 48), (74, 222, 128)


def timecode(secs, fps):
    """-HH:MM:SS:FF of the time left (frames rounded down, like a broadcast clock)."""
    fps_i = max(1, int(round(fps)))
    f = max(0, int(secs * fps + 1e-6))
    ff, s = f % fps_i, f // fps_i
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}:{ff:02d}"


def mmss(secs):
    s = max(0, int(-(-secs // 1)))
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60:02d}:{s % 60:02d}"


class CountdownPicture:
    def __init__(self, engine):
        self.engine = engine
        self._key, self._pic = None, None

    def __call__(self, _token):
        """ExtraOutput compose: the countdown picture now (flat BGRA of the output size)."""
        W, H = self.engine.width, self.engine.height
        try:
            c = self.engine.countdown()
        except Exception:
            c = {}
        lines = self._lines(c)
        key = (W, H, lines)
        if key != self._key:
            self._key, self._pic = key, self._draw(lines, W, H)
        return self._pic

    @staticmethod
    def _lines(c):
        fps = c.get("fps") or 25.0
        left, block, live = c.get("remaining"), c.get("block_remaining"), c.get("to_live")
        if not c.get("name"):
            return (("STOPPED" if c.get("state") == "STOPPED" and c.get("idle") != "live" else "LIVE",
                     RED if c.get("idle") == "live" else DIM),)
        warn_of = block if block is not None else live if live is not None else left
        col = WHITE if warn_of is None or warn_of > 15 else AMBER if warn_of > 5 else RED
        head = (f"AD {c['ad']} / {c['ads']}   " if c.get("ads") else f"{c.get('category') or ''}   ") + c["name"]
        out = [(head, DIM)]
        if c.get("category") == "LIVE":
            out.append(("LIVE", RED))
            if left is not None:
                out.append(("-" + timecode(left, fps), WHITE))
        else:
            out.append(("-" + timecode(left, fps) if left is not None else "--:--:--:--", col))
        if block is not None:
            out.append((f"AD BLOCK  -{mmss(block)}", col))
        if live is not None and c.get("category") != "LIVE":
            out.append((f"LIVE IN  {mmss(live)}", RED if live <= 5 else AMBER if live <= 15 else GREEN))
            if c.get("live_name"):
                out.append(("NEXT LIVE  " + c["live_name"], DIM))
        if c.get("next") and c.get("next") != c.get("live_name"):
            out.append(("NEXT  " + c["next"], DIM))
        if c.get("state") == "PAUSED":
            out.append(("PAUSED", AMBER))
        return tuple(out)

    @staticmethod
    def _draw(lines, W, H):
        from textcg import get_font
        s = H / 1080
        im = Image.new("RGB", (W, H), (0, 0, 0))
        d = ImageDraw.Draw(im)
        sizes = []
        for i, (text, _c) in enumerate(lines):
            if len(lines) == 1:
                sizes.append(300)
            elif i == 0 or text.startswith(("NEXT", "PAUSED")):
                sizes.append(54)
            elif i == 1:
                sizes.append(230)
            else:
                sizes.append(110)
        gap = int(28 * s)
        total = sum(int(z * s) for z in sizes) + gap * (len(lines) - 1)
        y = (H - total) // 2
        for (text, col), z in zip(lines, sizes):
            px = int(z * s)
            font = get_font("Arial", px, z >= 100)
            while d.textlength(text, font=font) > W * 0.94 and px > 12:      # long clip names: smaller
                px = int(px * 0.9)
                font = get_font("Arial", px, z >= 100)
            d.text((W // 2, y + int(z * s) // 2), text, font=font, fill=col, anchor="mm")
            y += int(z * s) + gap
        r, g, b = im.split()
        a = Image.new("L", (W, H), 255)
        return np.ascontiguousarray(np.dstack([np.asarray(b), np.asarray(g), np.asarray(r), np.asarray(a)])).reshape(-1)
