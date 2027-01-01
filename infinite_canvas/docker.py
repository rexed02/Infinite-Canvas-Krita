"""Panel. It is all that loads when Krita starts; the engine is imported when it is switched on."""
import sys

from krita import DockWidget, Krita

try:
    from PyQt5.QtCore import QTimer
    from PyQt5.QtWidgets import QApplication, QCheckBox, QVBoxLayout, QWidget
except ImportError:
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QApplication, QCheckBox, QVBoxLayout, QWidget

GROUP = "infinite_canvas"
SUPPORTED = sys.platform == "win32"     # the live view calls into Krita's own DLLs


class InfiniteCanvasDocker(DockWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Infinite Canvas 2")
        self.engine = None
        self.intro = None
        self.steady = 0
        self.toggle = QCheckBox()
        self.toggle.setChecked(SUPPORTED and Krita.instance().readSetting(GROUP, "on", "1") == "1")
        self.toggle.setEnabled(SUPPORTED)
        self._label()
        self.toggle.toggled.connect(self._apply)
        body = QWidget()
        col = QVBoxLayout(body)
        col.addWidget(self.toggle)
        col.addStretch()
        self.setWidget(body)

    def _label(self):
        if not SUPPORTED:
            self.toggle.setText("Overlay (Windows only)")
            return
        self.toggle.setText("Overlay enabled" if self.toggle.isChecked() else "Overlay disabled")

    def _apply(self, *_):
        on = self.toggle.isChecked()
        self._label()
        Krita.instance().writeSetting(GROUP, "on", str(int(on)))
        if self.engine is None:
            if not on:
                return
            from .engine import Engine
            self.engine = Engine()
        self.engine.configure(on)

    def canvasChanged(self, canvas):
        if canvas is not None and self.intro is None and \
                Krita.instance().readSetting(GROUP, "shown", "") != "2":
            self.intro = QTimer(self)
            self.intro.timeout.connect(self._show_first_time)
            self.intro.start(1000)
        if self.engine is not None:
            self.engine.canvas_changed()
        elif canvas is not None and self.toggle.isChecked():
            self._apply()

    def _show_first_time(self):
        """Krita hides newly installed panels, and on startup it places its own whenever it likes:
        keep trying until the window has stayed visible for a few seconds."""
        if self.isVisible() and self.isFloating():
            self.steady += 1
            if self.steady == 3:
                Krita.instance().writeSetting(GROUP, "shown", "2")
                self.intro.stop()
            return
        self.steady = 0
        window = Krita.instance().activeWindow()
        if window is None:
            return
        main = window.qwindow()
        self.setFloating(True)
        self.resize(230, 70)
        handle = main.windowHandle()
        screen = (handle.screen() if handle else QApplication.primaryScreen()).availableGeometry()
        area = screen.intersected(main.frameGeometry())
        area = screen if area.isEmpty() else area
        self.move(area.center().x(), area.top() + min(160, area.height() // 2))
        self.show()
        self.raise_()
