# PyInstaller spec: builds dist/Countdown-Viewer.exe (one file): shows Playout's "<name> - Countdown" NDI output
# on a laptop or another PC of the network
import os
from PyInstaller.utils.hooks import collect_all

datas, binaries, hidden = [(os.path.join(SPECPATH, "endora-playout.ico"), ".")], [], ["ndi_io", "ndi_audio"]
d, b, h = collect_all("cyndilib")
datas += d; binaries += b; hidden += h

a = Analysis(["../countdown_viewer.py"], pathex=[".."], binaries=binaries, datas=datas, hiddenimports=hidden,
             excludes=["av", "flask", "webview", "moderngl", "yt_dlp", "openpyxl", "fpdf"])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name="Countdown-Viewer", console=False, icon="endora-playout.ico")
