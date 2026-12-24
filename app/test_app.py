"""End-to-end test of the combined window against a simulated board on a pseudo-terminal.
Needs Linux or macOS:  QT_QPA_PLATFORM=offscreen python test_app.py"""
import os, sys, threading, time, select, struct, tempfile, types, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


@unittest.skipIf(os.name == "nt", "needs a pseudo-terminal")
class CombinedApp(unittest.TestCase):
    def test_mode_switching(self):
        import pty, tty
        from PyQt6 import QtCore, QtWidgets
        from serial.tools import list_ports
        import app as combined

        master, slave = pty.openpty()
        tty.setraw(slave)
        name = os.ttyname(slave)
        list_ports.comports = lambda: [types.SimpleNamespace(device=name)]
        os.chdir(tempfile.mkdtemp())
        QtCore.QSettings.setPath(QtCore.QSettings.Format.NativeFormat,
                                 QtCore.QSettings.Scope.UserScope, os.getcwd())

        modes, stop = [], threading.Event()
        with open(os.path.join(HERE, "stream.bin"), "rb") as f:
            logic_stream = f.read()
        payload = struct.pack("<H", 1650) * 16384

        def send(data):                      # a pty may accept only part of a write
            while data and not stop.is_set():
                if select.select([], [master], [], 0.05)[1]:
                    data = data[os.write(master, data[:1024]):]

        def board():
            buf, sent = b"", 0.0
            while not stop.is_set():
                if select.select([master], [], [], 0.02)[0]:
                    buf += os.read(master, 4096)
                    *lines, buf = buf.split(b"\n")
                    for line in lines:
                        mode = int(line.split()[0][1:])
                        if not modes or modes[-1] != mode:
                            modes.append(mode)
                if modes and time.time() - sent > 0.2:   # keep streaming, like the board
                    if modes[-1] == 0:
                        body = struct.pack("<I", 0) + payload
                        send(b"\xa5\x5a" + body + bytes([sum(body) & 255]))
                    else:
                        send(logic_stream)
                    sent = time.time()

        qt = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        window = combined.Instrument()
        thread = threading.Thread(target=board, daemon=True)
        thread.start()

        def wait(condition, what):
            end = time.time() + 10
            while time.time() < end:
                qt.processEvents()
                if condition():
                    return
                time.sleep(0.005)
            self.fail(f"timed out: {what} (modes seen {modes})")

        try:
            window.toggle()
            wait(lambda: window.scope.volts is not None, "scope data")
            window.tabs.setCurrentIndex(1)
            self.assertIsNone(window.scope.ser)
            wait(lambda: window.logic.parser.stats.frames > 0, "logic frames")
            window.tabs.setCurrentIndex(0)
            self.assertIsNone(window.logic.source)
            window.scope.volts = None
            wait(lambda: window.scope.volts is not None, "scope data after switching back")
            window.toggle()
            self.assertIsNone(window.scope.ser)
            self.assertEqual(modes, [0, 4, 0])
        finally:
            stop.set()
            thread.join(2)
            window.close()


if __name__ == "__main__":
    unittest.main()
