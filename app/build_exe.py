"""Build a single-file executable for the OS this runs on:  python build_exe.py"""
import os

# Change folder BEFORE importing PyInstaller: it takes its default output paths from the
# current folder at import time, so this also works when run from the repository root.
os.chdir(os.path.dirname(os.path.abspath(__file__)))

import PyInstaller.__main__  # noqa: E402

PyInstaller.__main__.run([
    "app.py", "--name", "ESP32Instrument",
    "--onefile", "--windowed", "--clean", "--noconfirm",
    "--add-data", "stream.bin:.",                  # demo stream (File > Open Demo Stream)
    "--hidden-import", "serial.tools.list_ports",
])
