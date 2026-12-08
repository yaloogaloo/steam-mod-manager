# WebView2 candidate Python backend. Does not replace the Qt SMM.spec pack.
from PyInstaller.utils.hooks import collect_submodules
from pathlib import Path
import PySide6

repo = Path(SPECPATH).resolve().parent.parent
qt_runtime = Path(PySide6.__file__).parent
runtimes = [(str(qt_runtime / name), ".") for name in ("VCRUNTIME140.dll", "VCRUNTIME140_1.dll") if (qt_runtime / name).is_file()]
skip = (
    "web_window",
    "QtWebEngine",
    "QtPdf",
    "playwright",
    "pytest",
    "IPython",
)
hidden = []
for package in ("core", "services", "frontend", "ui", "desktop.smm_runtime"):
    hidden += [name for name in collect_submodules(package) if not any(token in name for token in skip)]
hidden += [
    "curl_cffi",
    "bs4",
    "lxml",
    "py7zr",
    "rarfile",
    "psutil",
    "pypinyin",
    "requests",
    "google.auth.transport.requests",
    "google.oauth2.credentials",
    "google_auth_oauthlib.flow",
    "socks",
    "PySide6.QtCore",
    "PySide6.QtGui",
    "PySide6.QtWidgets",
    "PySide6.QtNetwork",
]
excludes = [
    "tkinter",
    "matplotlib",
    "pandas",
    "scipy",
    "pytest",
    "IPython",
    "playwright",
    "frontend.web_window",
    "PySide6.QtWebEngine",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtPdf",
]
entry = str(repo / "desktop" / "packaging" / "smm_runtime_entry.py")
a = Analysis(
    [entry],
    pathex=[str(repo)],
    binaries=runtimes,
    datas=[],
    hiddenimports=hidden,
    excludes=excludes,
    noarchive=False,
)
a.binaries = [entry for entry in a.binaries if entry[0].lower() not in ("icuuc.dll", "icuin.dll", "icudt.dll")]
a.binaries = [entry for entry in a.binaries if "Qt6WebEngine" not in entry[0] and "QtWebEngine" not in entry[0]]
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SmmRuntime",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=str(repo / "resources" / "app.ico"),
    contents_directory=".",
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="SmmRuntime")
