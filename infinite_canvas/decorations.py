"""Draws what lies outside the image on Krita's own canvas, with its OpenGL.

It happens right after Krita paints its part, in the same pass, so inside and outside always reach the
screen together. On top goes whatever Krita puts over the canvas (cursor, selection, handles, guides):
it is not imitated, the same function that draws it inside is called. Everything is prepared in an
offscreen buffer on the graphics card, and only what falls outside the image is copied from there."""
import ctypes

try:
    from PyQt5 import sip
    from PyQt5.QtGui import (QColor, QOpenGLContext, QOpenGLFramebufferObject,
                             QOpenGLFramebufferObjectFormat, QOpenGLPaintDevice, QPainter)
    from PyQt5.QtWidgets import QOpenGLWidget
except ImportError:
    from PyQt6 import sip
    from PyQt6.QtGui import QColor, QOpenGLContext, QPainter
    from PyQt6.QtOpenGL import (QOpenGLFramebufferObject, QOpenGLFramebufferObjectFormat,
                                QOpenGLPaintDevice)
    from PyQt6.QtOpenGLWidgets import QOpenGLWidget

from .live import _Rect, _dll, _word

DRAW = "_ZNK19KisCanvasWidgetBase15drawDecorationsER8QPainterRK5QRect"
TABLE = "_ZTV16KisOpenGLCanvas2"
RGBA, UBYTE, SCISSOR = 0x1908, 0x1401, 0x0C11
COLOR, NEAREST, READ, WRITE = 0x4000, 0x2600, 0x8CA8, 0x8CA9

_int, _uint = ctypes.c_int, ctypes.c_uint
GL = {"glDisable": [_uint], "glReadPixels": [_int] * 4 + [_uint, _uint, ctypes.c_void_p],
      "glBindFramebuffer": [_uint] * 2, "glBlitFramebuffer": [_int] * 8 + [_uint] * 2}


class Decorations:
    def __init__(self, canvas):
        """Raises LookupError, OSError or AttributeError if this Krita does not allow it."""
        if canvas.metaObject().className() != "KisOpenGLCanvas2":
            raise LookupError("the canvas does not use OpenGL")
        ui = _dll("libkritaui.dll")
        self._draw = ui[DRAW]
        self._draw.restype = None
        self._draw.argtypes = [ctypes.c_void_p] * 3
        self.canvas = sip.cast(canvas, QOpenGLWidget)
        self._this = self._base(sip.unwrapinstance(canvas), ctypes.addressof(ctypes.c_char.in_dll(ui, TABLE)))
        self._fbo = None
        self._gl = None
        self._before = None

    @staticmethod
    def _base(address, table):
        """The KisCanvasWidgetBase part of the object: the last one with a virtual table of its own.

        Each table is preceded by the distance to the start of the object, which is how it is verified."""
        found = None
        for offset in range(8, 512, 8):
            v = _word(address + offset)
            if v and table < v < table + 8192 and _word(v - 16) == (1 << 64) - offset:
                found = offset
        if found is None:
            raise LookupError("canvas class not recognised")
        return address + found

    def _begin(self):
        """Makes the canvas OpenGL context current. False if that is not possible now."""
        if not self.canvas.isValid():
            return False
        before = QOpenGLContext.currentContext()
        self._before = (before, before.surface()) if before is not None else None
        self.canvas.makeCurrent()
        context = QOpenGLContext.currentContext()
        if context is None:
            return False
        if self._gl is None:
            self._gl = {n: ctypes.WINFUNCTYPE(None, *a)(int(context.getProcAddress(n.encode())))
                        for n, a in GL.items()}
        return True

    def _end(self):
        """Krita uses its OpenGL without making it current first: left with none, it crashes."""
        self.canvas.makeCurrent()       # also goes back to the real canvas, not the offscreen one
        if self._before is not None and self._before[0] is not QOpenGLContext.currentContext():
            self._before[0].makeCurrent(self._before[1])
        self._before = None

    def _read(self, x, y, w, h):
        data = ctypes.create_string_buffer(w * h * 4)
        self._gl["glReadPixels"](x, y, w, h, RGBA, UBYTE, data)
        return data.raw

    def paint(self, rect, outside, tiles):
        """Paints on the canvas the part of rect given by the outside rectangles (in pixels).

        tiles(painter, rect) draws what is there. Nothing is ever written inside the image: nothing is
        painted on Krita's canvas, only the outside is copied over from the offscreen buffer."""
        if not self._begin():
            return
        gl, ratio = self._gl, self.canvas.devicePixelRatioF()
        size = self.canvas.size() * ratio
        area = _Rect(rect.left(), rect.top(), rect.right(), rect.bottom())
        try:
            if self._fbo is None or self._fbo.size() != size:
                # Without a stencil, Qt fills the whole rectangle of anything semitransparent.
                # With a separate format: passed directly, PyQt creates an unusable buffer.
                kind = QOpenGLFramebufferObjectFormat()
                kind.setAttachment(QOpenGLFramebufferObject.Attachment.CombinedDepthStencil)
                self._fbo = QOpenGLFramebufferObject(size, kind)
            if not self._fbo.bind():
                return              # without the offscreen buffer it would paint over the image
            gl["glDisable"](SCISSOR)
            device = QOpenGLPaintDevice(size)
            device.setDevicePixelRatio(ratio)
            p = QPainter(device)
            p.setClipRect(rect)
            tiles(p, rect)
            p.setClipping(False)
            p.beginNativePainting()
            p.endNativePainting()
            self._draw(self._this, sip.unwrapinstance(p), ctypes.byref(area))
            p.end()
            gl["glDisable"](SCISSOR)
            gl["glBindFramebuffer"](READ, self._fbo.handle())
            gl["glBindFramebuffer"](WRITE, self.canvas.defaultFramebufferObject())
            for r in outside:
                x0, x1 = r.x(), r.x() + r.width()
                y0, y1 = size.height() - r.y() - r.height(), size.height() - r.y()
                gl["glBlitFramebuffer"](x0, y0, x1, y1, x0, y0, x1, y1, COLOR, NEAREST)
        finally:
            self._end()

    def colors(self, points):
        """The colour currently shown at those points of the canvas."""
        if not points or not self._begin():
            return []
        ratio = self.canvas.devicePixelRatioF()
        height = round(self.canvas.height() * ratio)
        try:
            found = [self._read(int(p.x() * ratio), height - 1 - int(p.y() * ratio), 1, 1) for p in points]
        finally:
            self._end()
        return [QColor(c[0], c[1], c[2]) for c in found]

    def close(self):
        """The offscreen buffer is released with its OpenGL context current."""
        if self._fbo is not None and not sip.isdeleted(self.canvas) and self._begin():
            self._fbo = None
            self._end()
