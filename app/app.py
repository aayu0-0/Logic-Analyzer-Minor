#!/usr/bin/env python3
"""ESP32 Instrument: analog scope and logic analyzer in one window.   python app.py

One COM port, one firmware. The visible tab owns the port; switching tabs
reconnects and the board changes mode by itself.
"""
import os
import sys
import traceback

from PyQt6 import QtCore, QtWidgets
from serial.tools import list_ports

import logic_ui
import scope_ui

BAUD = 921600


class Instrument(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("ESP32 Instrument")
        self.resize(1400, 900)
        self.wanted = False                      # user pressed Connect

        self.scope = scope_ui.App()
        self.scope.ports.hide()                  # one shared port box below
        self.scope.connect_btn.hide()
        self.logic = logic_ui.MainWindow()
        self.logic.setWindowFlags(QtCore.Qt.WindowType.Widget)
        for action in (self.logic.connect_action, self.logic.disconnect_action):
            action.setVisible(False)
        for action in self.logic.menuBar().actions():
            if action.text() == "&Connection":
                action.setVisible(False)

        bar = self.addToolBar("Connection")
        bar.setMovable(False)
        self.ports = QtWidgets.QComboBox()
        self.ports.setMinimumWidth(160)
        self.button = QtWidgets.QPushButton("Connect")
        self.button.clicked.connect(self.toggle)
        bar.addWidget(QtWidgets.QLabel(" Port  "))
        bar.addWidget(self.ports)
        bar.addWidget(self.button)

        self.tabs = QtWidgets.QTabWidget()
        self.tabs.addTab(self.scope, "Analog scope")
        self.tabs.addTab(self.logic, "Logic analyzer")
        self.tabs.currentChanged.connect(self.switch)
        self.setCentralWidget(self.tabs)

        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(500)
        self.poll()

    def connected(self):
        if self.tabs.currentWidget() is self.scope:
            return self.scope.ser is not None
        return self.logic.source is not None

    def attach(self):
        port = self.ports.currentText()
        if not port:
            QtWidgets.QMessageBox.warning(self, "Connect", "No COM port found. Plug in the ESP32.")
        elif self.tabs.currentWidget() is self.scope:
            self.scope.port_arg = port           # keep it selected through the rescan
            self.scope.refresh_ports(port)
            self.scope.toggle_port()
        else:
            self.logic.connect_to_esp32({"transport": "Serial", "serial_port": port,
                                         "baud": BAUD, "host": "", "port": 5000})
        self.wanted = self.connected()

    def release(self):
        if self.scope.ser:
            self.scope.disconnect_port()
        if self.logic.source:
            self.logic.disconnect_source()

    def toggle(self):
        if self.wanted:
            self.wanted = False
            self.release()
        else:
            self.attach()
        self.poll()

    def switch(self, _index):
        self.release()
        if self.wanted:
            self.attach()
        self.poll()

    def poll(self):
        if self.wanted and not self.connected():  # cable pulled, or a capture file was opened
            self.wanted = False
        self.button.setText("Disconnect" if self.wanted else "Connect")
        self.ports.setEnabled(not self.wanted)
        if not self.wanted:
            found = [p.device for p in list_ports.comports()]
            if found != [self.ports.itemText(i) for i in range(self.ports.count())]:
                current = self.ports.currentText()
                self.ports.clear()
                self.ports.addItems(found)
                if current in found:
                    self.ports.setCurrentText(current)

    def closeEvent(self, event):
        self.release()
        self.scope.close()                       # deletes recordings unless "Keep" is ticked
        self.logic.close()                       # saves channel names and settings
        event.accept()


def main():
    if sys.stderr is None:                       # windowed .exe has no console: log to a file
        sys.stdout = sys.stderr = open(os.path.join(os.path.expanduser("~"), "esp32_instrument.log"),
                                       "a", buffering=1, encoding="utf-8")
    sys.excepthook = traceback.print_exception   # PyQt6 aborts on unhandled slot exceptions
    QtWidgets.QApplication.setHighDpiScaleFactorRoundingPolicy(
        QtCore.Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QtWidgets.QApplication(sys.argv)
    logic_ui.apply_theme(app)
    window = Instrument()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
