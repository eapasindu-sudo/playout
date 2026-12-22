"""Ad countdown drawn on the program output (an option: the ads are cut out of the recording afterwards).

A small box in the top-right corner while a Commercial clip plays: this ad's time left and the ad block's.
The picture is drawn again only when its text changes (once a second), so the GPU engine uploads it rarely.
It goes in with the CGs, so the Clean feed never has it."""
import numpy as np
from PIL import Image, ImageDraw


class CountdownOverlay:
    def __init__(self, engine):
        self.engine = engine
        self.on = False
        self._key = None
        self._layer = None

    @staticmethod
    def _fmt(s):
        s = max(0, int(-(-s // 1)))       # seconds left, rounded up
        return f"{s // 60:02d}:{s % 60:02d}"

    def layer(self):
        """(image, x, y, opacity) for CGManager.render, or None."""
        if not self.on:
            return None
        try:
            c = self.engine.countdown()
        except Exception:
            return None
        if c.get("block_remaining") is None or c.get("remaining") is None:
            return None
        W, H = self.engine.width, self.engine.height
        top = f"AD {c['ad']}/{c['ads']}  -{self._fmt(c['remaining'])}"
        bottom = f"AD BLOCK   -{self._fmt(c['block_remaining'])}"
        warn = 2 if c["block_remaining"] <= 5 else 1 if c["block_remaining"] <= 15 else 0
        key = (top, bottom, warn, W, H)
        if key != self._key:
            self._key = key
            self._layer = (self._draw(top, bottom, warn, W, H),) + self._pos(W, H)
        return self._layer

    def _pos(self, W, H):
        s = H / 1080
        w, h = int(480 * s), int(150 * s)
        return W - w - int(48 * s), int(48 * s), 255

    def _draw(self, top, bottom, warn, W, H):
        from textcg import get_font
        s = H / 1080
        w, h = int(480 * s), int(150 * s)
        im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        d.rounded_rectangle((0, 0, w - 1, h - 1), radius=int(14 * s), fill=(0, 0, 0, 190))
        col = [(255, 255, 255, 255), (255, 176, 32, 255), (255, 59, 48, 255)][warn]
        big, small = get_font("Arial", int(50 * s), True), get_font("Arial", int(36 * s), True)
        d.text((w // 2, int(48 * s)), top, font=big, fill=col, anchor="mm")
        d.text((w // 2, int(112 * s)), bottom, font=small, fill=col, anchor="mm")
        r, g, b, a = im.split()
        return np.ascontiguousarray(np.dstack([np.asarray(b), np.asarray(g), np.asarray(r), np.asarray(a)]))
