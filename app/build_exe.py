"""Build a single-file executable for the OS this runs on:  python build_exe.py"""
import os
import PyInstaller.__main__

os.chdir(os.path.dirname(os.path.abspath(__file__)))
PyInstaller.__main__.run([
    "app.py", "--name", "ESP32Instrument",
    "--onefile", "--windowed", "--clean", "--noconfirm",
    "--add-data", "stream.bin:.",                  # demo stream (File > Open Demo Stream)
    "--hidden-import", "serial.tools.list_ports",
])
