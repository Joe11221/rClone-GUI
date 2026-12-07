# PyInstaller build definition. Run through packaging/build.ps1.
from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

datas = [
    ("../app/templates", "app/templates"),
    ("../app/static", "app/static"),
    ("../desktop/assets", "desktop/assets"),
    ("bin/rclone-README.txt", "bin"),
    ("bin/restic-LICENSE.txt", "bin"),
    ("../LICENSE", "."),
]
# APScheduler finds its triggers and executors through package metadata.
datas += copy_metadata("APScheduler")
datas += collect_data_files("tzdata")
# Apprise loads its notification plugins dynamically.
datas += collect_data_files("apprise")

analysis = Analysis(
    ["entry.py"],
    pathex=[".."],
    binaries=[("bin/rclone.exe", "bin"), ("bin/restic.exe", "bin")],
    datas=datas,
    hiddenimports=[
        "pystray._win32",
        *collect_submodules("apscheduler"),
        *collect_submodules("apprise"),
    ],
    # pywebview's own hook collects its WebView2 and .NET files.
    excludes=["gunicorn", "pytest", "tkinter"],
)
pyz = PYZ(analysis.pure)
exe = EXE(
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="rClone GUI",
    console=False,
    icon="../desktop/assets/icon.ico",
)
coll = COLLECT(exe, analysis.binaries, analysis.datas, name="rClone GUI")
