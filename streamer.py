"""Live streaming of the program output to up to 3 RTMP/RTMPS destinations (Facebook, YouTube...).

The program is encoded once (H.264 + AAC, in-process with PyAV) into an MPEG-TS
byte stream. Each destination is its own FFmpeg process that copies that stream
to its RTMP(S) URL, so destinations start, stop and reconnect independently.

A destination can also be vertical (9:16, for Facebook Reels / YouTube Shorts / TikTok live):
its FFmpeg turns the program into a 1080x1920 picture (centre crop, or the whole picture with
blurred top and bottom) and encodes that, so the other destinations are not touched.
"""
import logging
import queue
import shutil
import subprocess
import sys
import threading
import time
from fractions import Fraction

import av
import numpy as np

import gpu
import gpuengine
from framequeue import FrameQueue

from ndi_io import SAMPLE_RATE


def find_ffmpeg(configured=""):
    if configured:
        return configured
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or "ffmpeg"


class _Fanout:
    """File-like sink for the MPEG-TS muxer; copies every write to each running destination."""

    def __init__(self, streamer):
        self.streamer = streamer

    def write(self, data):
        self.streamer._fanout(bytes(data))
        return len(data)

    def flush(self):
        pass


BACKLOG_SECONDS = 30    # how far a destination may fall behind (connecting, a slow moment) before it reconnects
STALL_SECONDS = 15      # FFmpeg took nothing for this long (a dead connection, a server that never answers): reconnect
RETRY_SECONDS = 1       # pause before a dropped destination connects again
LAG_SECONDS = 8         # this far behind while still sending: the internet is slower than the stream -> lower the bitrate
MIN_VIDEO_KBPS = 500    # auto quality never goes below this
SEND_BUFFER = 1 << 20   # bytes


LAYOUTS = ("", "crop", "blur")      # 16:9 as is / 9:16 centre crop / 9:16 whole picture on a blurred background


def vertical_filter(layout, pos=50, out_w=1080, out_h=1920):
    """FFmpeg filter that makes a 9:16 picture from the 16:9 program."""
    p = max(0, min(100, int(pos))) / 100
    if layout == "crop":
        return f"crop=trunc(ih*9/16/2)*2:ih:trunc((iw-ih*9/16)*{p:.2f}/2)*2:0,scale={out_w}:{out_h},setsar=1"
    return (f"split[a][b];[a]scale={out_w}:{out_h}:force_original_aspect_ratio=increase,crop={out_w}:{out_h},"
            f"scale=iw/8:ih/8,boxblur=12:2,scale={out_w}:{out_h},eq=brightness=-0.12[bg];"
            f"[b]scale={out_w}:-2[fg];[bg][fg]overlay=0:(H-h)/2,setsar=1")


class Destination:
    def __init__(self, slot, ffmpeg, streamer=None):
        self.slot = slot
        self.ffmpeg = ffmpeg
        self.streamer = streamer
        self.layout = ""          # "" 16:9, "crop" / "blur" = vertical 9:16
        self.crop_pos = 50        # vertical crop: 0 left ... 50 centre ... 100 right
        self.name = f"Destination {slot + 1}"
        self.url = ""
        self.key = ""
        self.enabled = False      # operator wants it live
        self.proc = None
        self.started = None
        self.status = "off"
        self.error = ""
        self.bytes = 0
        self._log = []
        self._restart_at = 0.0
        self.reconnects = 0
        self._rate = []           # (time, bytes) for the bitrate of the last seconds
        self._out = None          # bytes waiting for this destination's FFmpeg (its own thread writes them)
        self._waiting = 0
        self.last_error = ""      # kept after a reconnect (self.error is cleared once live again)
        self.late = 0             # times this destination could not keep up and was restarted
        self.native_feed = False  # vertical picture made and encoded by the GPU engine: FFmpeg only sends it
        self._last_ok = 0.0       # last time FFmpeg took a piece of the stream (see Streamer._fanout)

    def target(self):
        url = self.url.strip()
        if self.key.strip():
            url = url.rstrip("/") + "/" + self.key.strip()
        return url

    def command(self):
        st = self.streamer
        vertical = self.layout in ("crop", "blur") and st is not None and not self.native_feed
        cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-fflags", "+genpts"]
        if vertical:
            cmd += ["-hwaccel", "auto"]          # decode on the graphics card when it can
        cmd += ["-f", "mpegts", "-i", "pipe:0"]
        if vertical:
            out_w, out_h = (720, 1280) if st.height <= 720 else (1080, 1920)
            kbps = st.video_kbps
            gop = str(int(round(float(st.engine.fps) * 2)))
            enc = gpu.resolve(st.encoder)
            cmd += ["-filter_complex", "[0:v:0]" + vertical_filter(self.layout, self.crop_pos, out_w, out_h) + "[v]",
                    "-map", "[v]", "-map", "0:a:0?", "-c:v", enc, "-pix_fmt", "yuv420p",
                    "-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k",
                    "-g", gop, "-keyint_min", gop, "-bf", "0"]
            if enc == "libx264":
                cmd += ["-preset", "veryfast", "-tune", "zerolatency", "-sc_threshold", "0"]
            else:
                for k, v in gpu.hw_options(enc, kbps, int(gop)).items():
                    if k not in ("maxrate", "bufsize", "g", "bf"):
                        cmd += ["-" + k, v]
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c", "copy"]
        if self.target().startswith(("rtmp://", "rtmps://")):
            # a 1 MB socket send buffer: the PC's own buffer is never what holds the upload back on a far server
            cmd += ["-send_buffer_size", str(SEND_BUFFER)]
        return cmd + ["-bsf:a", "aac_adtstoasc", "-f", "flv", self.target()]

    def spawn(self):
        cmd = self.command()
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, creationflags=flags)
        self.started = self._last_ok = time.time()
        self.bytes = 0
        self._rate = []
        self.status = "connecting"
        self._out = queue.Queue()
        self._waiting = 0         # bytes in self._out
        threading.Thread(target=self._read_errors, args=(self.proc,), daemon=True).start()
        threading.Thread(target=self._writer, args=(self.proc, self._out), daemon=True,
                         name=f"stream out {self.slot + 1}").start()

    def _read_errors(self, proc):
        for line in proc.stderr:
            text = line.decode("utf-8", "replace").strip()
            if self.key.strip():
                text = text.replace(self.key.strip(), "(key)")     # the stream key stays out of the log and the screen
            if text and not ("AVHWDeviceContext" in text or "Device creation failed" in text):   # GPU decode not there: fine
                self.error = self.last_error = text[-300:]
                logging.info("stream %s: %s", self.name, text[-300:])
        code = proc.wait()
        up = time.time() - (self.started or time.time())
        if self.enabled and code != 0:
            logging.info("stream %s: FFmpeg stopped (exit code %s) after %.0fs; last error: %s",
                         self.name, code, up, self.last_error or "none")

    def write(self, data):
        """From the encoder thread: never waits. A slow network or a stuck FFmpeg only holds up
        this destination; the encoder and the other destinations go on."""
        q = self._out
        if self.proc is None or q is None:
            return
        limit = max(8_000_000, (self.streamer.video_kbps + 320) * 125 * BACKLOG_SECONDS) if self.streamer else 16_000_000
        if self._waiting + len(data) <= limit:
            self._waiting += len(data)
            q.put_nowait(data)
        else:
            self.late += 1
            self.kill(wait=False)
            self.status = "reconnecting"
            self.error = "The connection could not keep up; reconnecting"
            self.reconnects += 1
            self._restart_at = time.time() + RETRY_SECONDS

    def _writer(self, proc, q):
        while True:
            data = q.get()
            if data is None:
                return
            if q is self._out:
                self._waiting -= len(data)
            try:
                proc.stdin.write(data)
            except (BrokenPipeError, OSError, ValueError):
                if self.proc is proc:
                    self.kill(wait=False)
                    self.status = "reconnecting"
                    self.reconnects += 1
                    self._restart_at = time.time() + RETRY_SECONDS
                return
            self.bytes += len(data)
            now = self._last_ok = time.time()
            if not self._rate or now - self._rate[-1][0] >= 1:
                self._rate.append((now, self.bytes))
                del self._rate[:-6]
            # "starting" too: turned on again while its FFmpeg was still running (it then never says "connecting")
            if self.status in ("connecting", "starting") and now - self.started > 3:
                self.status = "live"
                self.error = ""

    def kill(self, wait=True):
        p, self.proc = self.proc, None
        q, self._out = self._out, None
        if q is not None:
            while True:         # whatever is still waiting is dropped; the writer thread then ends
                try:
                    q.get_nowait()
                except queue.Empty:
                    break
            q.put(None)
        if p and not wait:          # from the encoder or writer thread: never block it
            try:
                p.kill()
            except Exception:
                pass
        elif p:
            # closing stdin lets FFmpeg end the stream cleanly; in its own thread, since it waits for a write that a
            # stalled FFmpeg never takes (the Stop button and the whole stream would hang on it)
            threading.Thread(target=self._close_stdin, args=(p,), daemon=True).start()
            try:
                p.wait(timeout=3)
            except Exception:
                p.kill()

    @staticmethod
    def _close_stdin(p):
        try:
            p.stdin.close()
        except Exception:
            pass

    def now_kbps(self):
        """Bitrate going out over the last few seconds (0 when stalled)."""
        r = self._rate
        if self.proc is None or len(r) < 2 or time.time() - r[-1][0] > 3:
            return 0
        (t0, b0), (t1, b1) = r[0], r[-1]
        return round((b1 - b0) * 8 / max(0.5, t1 - t0) / 1000)

    def info(self):
        up = time.time() - self.started if (self.proc and self.started) else 0
        return {"slot": self.slot, "name": self.name, "url": self.url, "key_set": bool(self.key.strip()),
                "enabled": self.enabled, "status": self.status if self.enabled else "off",
                "error": self.error, "uptime": round(up), "kbps": round(self.bytes * 8 / up / 1000) if up > 1 else 0,
                "now_kbps": self.now_kbps(), "reconnects": self.reconnects, "last_error": self.last_error,
                "layout": self.layout, "crop_pos": self.crop_pos}


class Streamer:
    # pictures waiting for the encoder: after a busy moment the output loop catches up with a burst of
    # frames, which 8 (0.3 s) could not hold; 16 rides it out (the RAM is only used while it is behind)
    QUEUE = 16

    def __init__(self, engine, cfg):
        s = cfg.get("stream", {})
        self.engine = engine
        self.width = int(s.get("width", engine.width))
        self.height = int(s.get("height", engine.height))
        self.video_kbps = int(s.get("video_kbps", 4500))
        self.audio_kbps = int(s.get("audio_kbps", 128))
        enc = s.get("encoder", "auto")
        self.encoder = "auto" if enc == "libx264" else enc     # CPU only when chosen in Stream settings
        self.active_encoder = None
        self.preset = s.get("preset", "veryfast")
        self.ffmpeg = find_ffmpeg(s.get("ffmpeg_path", ""))
        self.dests = [Destination(i, self.ffmpeg, self) for i in range(3)]
        self._q = FrameQueue(self.QUEUE)
        self._lock = threading.Lock()
        self._thread = None
        self._encoding = False
        self.dropped = 0
        self._taps = set()
        self._native = False           # encoded by the GPU engine (gpuengine.py) straight from the mixed picture
        self._vfeeds = {}              # vertical destination slot -> its GPU encode (see _sync_vertical)
        self._vfail = {}
        self.auto_quality = bool(s.get("auto_quality", True))   # lower the bitrate by itself when the internet is too slow
        self.auto_from = None          # (resolution, kbps) the operator chose, while auto quality has lowered it
        self.auto_note = ""
        self._auto_next = 0.0          # no second lowering before this time

    # -- config ---------------------------------------------------------
    def load(self, saved):
        for d, s in zip(self.dests, saved or []):
            d.name = s.get("name") or d.name
            d.url = s.get("url", "")
            d.key = s.get("key", "")
            d.layout = s.get("layout", "") if s.get("layout", "") in LAYOUTS else ""
            d.crop_pos = int(s.get("crop_pos", 50))

    def dump(self):
        return [{"name": d.name, "url": d.url, "key": d.key, "layout": d.layout, "crop_pos": d.crop_pos}
                for d in self.dests]

    def configure(self, slot, name=None, url=None, key=None, layout=None, crop_pos=None):
        d = self.dests[slot]
        if layout is not None and layout in LAYOUTS:
            d.layout = layout
        if crop_pos is not None:
            d.crop_pos = max(0, min(100, int(crop_pos)))
        if name is not None:
            d.name = name
        if url is not None:
            d.url = url
        if key is not None and key != "":
            d.key = key
        if d.enabled:   # apply new settings
            self.set_enabled(slot, False)
            self.set_enabled(slot, True)

    # -- start / stop ----------------------------------------------------
    def set_enabled(self, slot, on):
        d = self.dests[slot]
        with self._lock:
            if on and not d.target().startswith(("rtmp://", "rtmps://", "srt://")):
                d.error = "Enter an rtmp:// or rtmps:// URL first"
                d.status = "error"
                return
            d.enabled = on
            if on:
                d.status = "starting"
                d.error = ""
                d.reconnects = 0
            if not on:
                d.kill()
                d.status = "off"
            need = any(x.enabled for x in self.dests)
        if need and not self._encoding:
            self._start_encoder()
        elif not need and self._encoding:
            self._encoding = False

    def stop_all(self):
        for d in self.dests:
            self.set_enabled(d.slot, False)

    def push(self, video, audio):
        """Called by the engine's output loop for every program frame."""
        if not self._encoding or self._native:
            return
        if not self._q.put(video, audio):
            self.dropped += 1

    # -- encoder thread --------------------------------------------------
    def _start_encoder(self):
        self._encoding = True
        self._q = FrameQueue(self.QUEUE)
        target = self._encode_native if gpuengine.available() else self._encode
        self._thread = threading.Thread(target=target, daemon=True, name="stream encoder")
        self._thread.start()

    def add_tap(self, fn):
        """fn(data) gets every piece of the encoded stream (MPEG-TS bytes) as it is sent, and fn(None) when the
        stream encoder stops: the recorder saves the same picture without encoding it a second time."""
        self._taps.add(fn)

    def remove_tap(self, fn):
        self._taps.discard(fn)

    def _fanout(self, data, only=None):
        """data to every destination; only=d: a vertical destination's own GPU encode, to it alone."""
        if only is None:
            for fn in list(self._taps):
                try:
                    fn(data)
                except Exception:
                    pass
        with self._lock:
            now = time.time()
            for d in self.dests:
                if not d.enabled:
                    continue
                if (d is not only) if only is not None else d.native_feed:
                    continue
                if d.proc is None and now >= d._restart_at:
                    try:
                        d.spawn()
                        nat = gpuengine.active() if self._native or only is not None else None
                        if nat is not None:          # joined mid-stream: a keyframe (SPS/PPS) at once
                            nat.stream_key(f"v{only.slot}" if only is not None else "stream")
                    except Exception as e:
                        d.error = str(e)
                        d.status = "error"
                        d._restart_at = now + 5
                        continue
                if d.proc is not None and d.proc.poll() is not None:
                    d.kill(wait=False)
                    d.status = "reconnecting"
                    d.reconnects += 1
                    d._restart_at = now + RETRY_SECONDS
                    continue
                if d.proc is not None and d._waiting > 0 and now - d._last_ok > STALL_SECONDS:
                    # FFmpeg has taken nothing for a while: the connection is dead or the server never answered
                    logging.info("stream %s: no data sent for %ds; reconnecting", d.name, STALL_SECONDS)
                    d.kill(wait=False)
                    d.status = "reconnecting"
                    d.error = f"No answer from the server for {STALL_SECONDS} s; reconnecting"
                    d.reconnects += 1
                    d._restart_at = now + RETRY_SECONDS
                    continue
                if (self.auto_quality and d.status == "live" and now >= self._auto_next and now - d.started > 15
                        and d._waiting * 8 > (self.video_kbps + self.audio_kbps) * 1000 * LAG_SECONDS):
                    sent = d.now_kbps()
                    if sent > 0:      # still sending, only slower than the stream: a smaller bitrate fits
                        self._auto_next = now + 20
                        threading.Thread(target=self._lower, args=(d.name, sent), daemon=True,
                                         name="stream auto quality").start()
                d.write(data)

    def _encode(self):
        fps = self.engine.fps
        out = None
        try:
            out = av.open(_Fanout(self), "w", format="mpegts")
            enc = gpu.resolve(self.encoder)
            self.active_encoder = enc
            pix = gpu.input_format(enc) or "yuv420p"
            vs = out.add_stream(enc, rate=fps)
            vs.width, vs.height = self.width, self.height
            vs.pix_fmt = pix
            vs.bit_rate = self.video_kbps * 1000
            vtb = Fraction(1, 1) / fps   # keep: vs.time_base changes to 1/90000 once muxing starts
            vs.time_base = vtb
            gop = int(round(float(fps) * 2))   # keyframe every 2 s (Facebook requirement)
            if enc == "libx264":
                opts = {"g": str(gop), "bf": "0", "preset": self.preset, "tune": "zerolatency",
                        "x264-params": f"keyint={gop}:min-keyint={gop}:scenecut=0:nal-hrd=cbr",
                        "maxrate": f"{self.video_kbps}k", "bufsize": f"{self.video_kbps * 2}k"}
            else:
                opts = gpu.hw_options(enc, self.video_kbps, gop)
            vs.codec_context.options = opts
            aus = out.add_stream("aac", rate=SAMPLE_RATE)
            aus.layout = "stereo"
            aus.bit_rate = self.audio_kbps * 1000
            vpts = apts = 0
            while self._encoding:
                try:
                    video, audio, frames = self._q.get(timeout=0.5)
                except queue.Empty:
                    continue
                img = np.asarray(video).reshape(self.engine.height, self.engine.width, 4)
                vf = av.VideoFrame.from_ndarray(img, format="bgra")
                if pix != "bgra" or (self.width, self.height) != (self.engine.width, self.engine.height):
                    vf = vf.reformat(width=self.width, height=self.height, format=pix, interpolation="FAST_BILINEAR")
                vf.pts = vpts
                vf.time_base = vtb
                vpts += frames
                for pkt in vs.encode(vf):
                    out.mux(pkt)
                af = av.AudioFrame.from_ndarray(np.ascontiguousarray(audio, dtype=np.float32),
                                                format="fltp", layout="stereo")
                af.sample_rate = SAMPLE_RATE
                af.pts = apts
                af.time_base = Fraction(1, SAMPLE_RATE)
                apts += af.samples
                for pkt in aus.encode(af):
                    out.mux(pkt)
        except Exception as e:
            for d in self.dests:
                if d.enabled:
                    d.error = f"Encoder: {e}"
                    d.status = "error"
        finally:
            self._encoding = False
            if out is not None:
                try:
                    out.close()
                except Exception:
                    pass
            self._finished()

    def _encode_native(self):
        """The GPU engine encodes the mixed picture on the graphics card and sends the MPEG-TS through a pipe:
        here it only goes on to the destinations. If the engine cannot encode, the older way (_encode) runs."""
        fps = self.engine.fps
        gop = int(round(float(fps) * 2))   # keyframe every 2 s (Facebook requirement)
        enc = self.encoder if self.encoder in gpu.ENCODERS else "auto"
        started = False
        try:
            while self._encoding:
                nat = gpuengine.active()
                if nat is None:
                    if not gpuengine.available():
                        break                      # given up on: the older way below
                    time.sleep(0.5)                # restarting
                    continue
                pipe, msg = nat.stream_start(self.width, self.height, self.video_kbps, self.audio_kbps, enc, gop)
                if pipe is None:
                    for d in self.dests:
                        if d.enabled:
                            d.error = f"GPU engine encoder: {msg}"
                    break
                started = True
                self._native = True
                self.active_encoder = msg.split(" ")[0]
                f = None
                for _ in range(50):
                    try:
                        f = open(pipe, "rb", buffering=0)
                        break
                    except OSError:
                        time.sleep(0.1)
                if f is None:
                    nat.stream_stop()
                    raise RuntimeError("could not read the GPU engine's stream")
                with f:
                    synced = 0.0
                    while self._encoding:
                        data = f.read(1 << 16)
                        if not data:
                            break              # engine stopped (it is started again) or the stream was stopped
                        self._fanout(data)
                        if time.monotonic() - synced > 0.5:
                            synced = time.monotonic()
                            self._sync_vertical(nat, enc, gop)
                self._stop_vertical(nat)
                nat.stream_stop()
                self._native = False
                if self._encoding:
                    time.sleep(0.5)
        except Exception as e:
            for d in self.dests:
                if d.enabled:
                    d.error = f"Encoder: {e}"
                    d.status = "error"
        finally:
            self._native = False
        if self._encoding and not started:
            for d in self.dests:
                if d.enabled and d.error.startswith("GPU engine"):
                    d.error = ""
            self._q = FrameQueue(self.QUEUE)
            self._encode()                         # the older way: encoded here from each program frame
            return
        self._encoding = False
        self._finished()

    def _sync_vertical(self, nat, enc, gop):
        """9:16 destinations get their own picture, cropped / blurred and encoded on the GPU (no FFmpeg re-encode)."""
        want = {d.slot: (d.layout, d.crop_pos) for d in self.dests if d.enabled and d.layout in ("crop", "blur")}
        for slot, feed in list(self._vfeeds.items()):
            if want.get(slot) != feed["cfg"]:
                self._stop_feed(nat, slot)
        for slot, cfg in want.items():
            if slot in self._vfeeds or self._vfail.get(slot) == cfg:
                continue
            d = self.dests[slot]
            out_w, out_h = (720, 1280) if self.height <= 720 else (1080, 1920)
            pipe, msg = nat.stream_start(out_w, out_h, self.video_kbps, self.audio_kbps, enc, gop,
                                         name=f"v{slot}", layout=cfg[0], pos=cfg[1])
            if pipe is None:
                self._vfail[slot] = cfg               # FFmpeg makes this one, as before
                logging.info("vertical destination %d on the GPU engine: %s", slot + 1, msg)
                continue
            feed = {"cfg": cfg, "run": True}
            self._vfeeds[slot] = feed
            with self._lock:
                d.native_feed = True
                d.kill(wait=False)                    # starts again as a plain sender
            threading.Thread(target=self._read_feed, args=(pipe, d, feed), daemon=True,
                             name=f"vertical stream {slot + 1}").start()

    def _read_feed(self, pipe, d, feed):
        f = None
        for _ in range(50):
            try:
                f = open(pipe, "rb", buffering=0)
                break
            except OSError:
                time.sleep(0.1)
        if f is None:
            return
        with f:
            while feed["run"]:
                data = f.read(1 << 16)
                if not data:
                    break
                self._fanout(data, only=d)

    def _stop_feed(self, nat, slot):
        feed = self._vfeeds.pop(slot, None)
        if feed is None:
            return
        feed["run"] = False
        nat.stream_stop(f"v{slot}")
        d = self.dests[slot]
        with self._lock:
            if d.native_feed:
                d.native_feed = False
                d.kill(wait=False)

    def _stop_vertical(self, nat):
        for slot in list(self._vfeeds):
            self._stop_feed(nat, slot)
        self._vfail = {}

    def _finished(self):
        for fn in list(self._taps):
            try:
                fn(None)
            except Exception:
                pass
        with self._lock:
            for d in self.dests:
                d.kill()
                d.enabled = False
                if d.status != "error":
                    d.status = "off"

    RESOLUTIONS = {"720p": (1280, 720), "1080p": (1920, 1080)}

    def settings(self):
        res = next((k for k, v in self.RESOLUTIONS.items() if v == (self.width, self.height)),
                   f"{self.width}x{self.height}")
        return {"resolution": res, "video_kbps": self.video_kbps, "audio_kbps": self.audio_kbps,
                "encoder": self.encoder, "active_encoder": gpu.NAMES.get(gpu.resolve(self.encoder)),
                "auto_quality": self.auto_quality}

    def _lower(self, name, sent_kbps):
        """A destination falls behind: the internet sends less than the stream. Start the stream again at a bitrate
        that fits (about 80% of what got through), instead of it dropping every minute. 720p below 2000 kbps."""
        old, old_res = self.video_kbps, self.settings()["resolution"]
        new = max(MIN_VIDEO_KBPS, min(int(sent_kbps * 0.8) - self.audio_kbps, int(old * 0.75))) // 100 * 100
        if new >= old:
            return                     # already as low as it goes: it reconnects as before
        res = "720p" if self.height > 720 and new < 2000 else None
        if self.auto_from is None:
            self.auto_from = (old_res, old)
        now_res = res or old_res
        self.auto_note = (f"Internet too slow for {old_res} {old} kbps (only {sent_kbps} kbps got through): "
                          f"lowered to {now_res} {new} kbps by itself")
        logging.info("stream %s: %s", name, self.auto_note)
        self.apply_settings(res, new, lowering=True)
        self._auto_next = time.time() + 20

    def apply_settings(self, resolution=None, video_kbps=None, audio_kbps=None, encoder=None, auto_quality=None,
                       lowering=False):
        """Change stream size / bitrate. Running destinations restart with the new settings.
        lowering=True: auto quality doing it (see _lower); otherwise it is the operator's own choice."""
        if not lowering:               # auto quality starts again from the operator's choice
            self.auto_from = None
            self.auto_note = ""
        if auto_quality is not None:
            self.auto_quality = bool(auto_quality)
        if resolution in self.RESOLUTIONS:
            self.width, self.height = self.RESOLUTIONS[resolution]
        if video_kbps:
            self.video_kbps = max(300, min(50000, int(video_kbps)))
        if audio_kbps:
            self.audio_kbps = max(64, min(320, int(audio_kbps)))
        if encoder in gpu.ENCODERS:
            self.encoder = encoder
        live = [d.slot for d in self.dests if d.enabled]
        if live:
            self.stop_all()
            if self._thread:
                self._thread.join(timeout=5)
            for slot in live:
                self.set_enabled(slot, True)
        return self.settings()

    def info(self):
        return {"encoding": self._encoding, "dropped": self.dropped,
                "active_encoder": gpu.NAMES.get(self.active_encoder, self.active_encoder) if self._encoding else None,
                "format": f"{self.height}p {self.video_kbps} kbps",
                "settings": self.settings(), "auto_note": self.auto_note,
                "destinations": [d.info() for d in self.dests]}
