# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the Wispr Dragon Windows client (onedir build).

Build (from a Windows shell, with the client venv's python):
    python -m PyInstaller --noconfirm packaging/wispr_dragon_client.spec

Produces dist/WisprDragonClient/WisprDragonClient.exe — a standalone client
that talks to the WSL transcription server. The heavy server stack
(faster-whisper / torch / CUDA) is NOT part of this bundle; the client only
captures audio, streams it over a WebSocket, and injects the returned text.
"""

import os

from PyInstaller.utils.hooks import collect_data_files

# SPECPATH is the directory containing this spec (…/packaging); the repo root
# is its parent, and must be on pathex so `wispr_dragon` imports during analysis.
REPO_ROOT = os.path.dirname(SPECPATH)
ENTRY = os.path.join(SPECPATH, "client_entry.py")

# Tray icon artwork (wispr_dragon/assets/mic_on.png, mic_off.png), loaded by
# wispr_dragon/icons.py relative to the package. Without these the frozen tray
# falls back to Qt's generic play/pause pixmaps.
# PortAudio needs nothing here: pyinstaller-hooks-contrib's sounddevice hook
# bundles the _sounddevice_data DLL (collect_*("sounddevice") returned []).
datas = collect_data_files("wispr_dragon", includes=["assets/*.png"])

a = Analysis(
    [ENTRY],
    pathex=[REPO_ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=[
        "sounddevice",
        # pynput resolves its backend lazily by platform; name the Win32 ones.
        "pynput.keyboard._win32",
        "pynput.mouse._win32",
        # Lazily imported inside app.py (_prompt_setup / tray path) — name it so
        # PyInstaller bundles the first-run setup dialog.
        "wispr_dragon.client.setup_dialog",
        # Lazily imported inside app.py (_open_correction) — bundle the
        # correction dialog (it pulls in correction.alternates).
        "wispr_dragon.client.correction_dialog",
        # Lazily imported in text_context.py (UI Automation).
        "comtypes", "comtypes.client", "comtypes.stream",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # Server-only / heavy deps — never reached by the client, excluded so a
        # stray transitive import can't bloat the bundle with CUDA or models.
        "torch", "faster_whisper", "ctranslate2", "whisper", "openai",
        "wispr_dragon.engine", "wispr_dragon.server",
        # Desktop UI. The client only reaches it via icons.icon_for_mic_state(),
        # which the client tray never calls (it uses mic_on_icon/mic_off_icon).
        "wispr_dragon.ui",
        # Unused GUI/plotting weight.
        "matplotlib", "tkinter",
        "PyQt6.QtWebEngineCore", "PyQt6.QtWebEngineWidgets", "PyQt6.QtWebChannel",
        "PyQt6.Qt3DCore", "PyQt6.QtMultimedia", "PyQt6.QtQuick", "PyQt6.QtQml",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="WisprDragonClient",
    icon=os.path.join(SPECPATH, "wispr_dragon.ico"),
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    # Tray UI is the intended surface, so no console window on launch. Logs go
    # to %LOCALAPPDATA%\WisprDragon\client.log (rotating); run from a terminal
    # with --no-tray during development to see them live.
    console=False,
    disable_windowed_traceback=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="WisprDragonClient",
)
