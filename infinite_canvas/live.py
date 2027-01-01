"""Reads the stroke that Krita has not merged into the layer yet.

While painting, Krita keeps the stroke in a temporary device and only merges it with the layer on
release. KisPaintLayer::copyOriginalToProjection does that same blend for any rectangle, and it is what
Krita uses to show the stroke inside the canvas. Here it is called for the outside area, with a loose
node as the target, and the result is read with the regular API.

The Python API does not offer it, so it is reached through ctypes. No memory offset is hard-coded:
they are looked up at the start, and if anything does not add up the plugin does without that part
and shows the stroke on release."""
import ctypes
import math
import struct
import xml.etree.ElementTree as ET
from ctypes import wintypes


try:
    from PyQt5 import sip
    from PyQt5.QtCore import QByteArray, QObject, QRect, pyqtSlot, qVersion
    from PyQt5.QtGui import QMatrix4x4, QTransform
except ImportError:
    from PyQt6 import sip
    from PyQt6.QtCore import QByteArray, QObject, QRect, pyqtSlot, qVersion
    from PyQt6.QtGui import QMatrix4x4, QTransform

COPY = "_ZNK13KisPaintLayer24copyOriginalToProjectionE12KisSharedPtrI14KisPaintDeviceES2_RK5QRect"
DEVICE = "_ZNK13KisPaintLayer11paintDeviceEv"
NODE = "_ZNK4Node4nodeEv"
REGION = "_ZNK14KisPaintDevice6regionEv"
FREE = "_ZN10QArrayData10deallocateEPS_yy"
MANAGER = "_ZNK14KisPaintDevice11dataManagerEv"
COLORS = "_ZNK14KisPaintDevice10colorSpaceEv"
BYTES = "_ZNK19KisTiledDataManager9readBytesEPhiiiii"
EXTENT = "_ZNK19KisTiledDataManager6extentERiS0_S0_S0_"
LIFT = "_ZN26KisIndirectPaintingSupport18setTemporaryTargetE12KisSharedPtrI14KisPaintDeviceE"
LOCK = "_ZNK26KisIndirectPaintingSupport19lockTemporaryTargetEv"
UNLOCK = "_ZNK26KisIndirectPaintingSupport21unlockTemporaryTargetEv"
IMAGE = "_ZNK11KisBaseNode5imageEv"
LOD_NOW = "_ZNK8KisImage20currentLevelOfDetailEv"
BUSY = "_ZNK8KisImage30currentProjectionUpdatesFilterEv"
LOD_WANTED = "_ZNK8KisImage14lodPreferencesEv"
CONNECT = "_ZN7QObject7connectEPKS_PKcS1_S3_N2Qt14ConnectionTypeE"
ANIMATION = "_ZNK8KisImage18animationInterfaceEv"
UI_TIME = "_ZNK26KisImageAnimationInterface13currentUITimeEv"
ELSEWHERE = "_ZNK26KisImageAnimationInterface19externalFrameActiveEv"
CANVAS = "_ZNK7KisView10canvasBaseEv"
PLAYER = "_ZNK10KisCanvas214animationStateEv"
STATE = "_ZN23KisCanvasAnimationState13playbackStateEv"
SCREEN = "_ZN23KisCanvasAnimationState12displayProxyEv"
SHOWN = "_ZNK20KisFrameDisplayProxy14activeKeyframeEv"
ASKED = "_ZNK20KisFrameDisplayProxy11activeFrameEv"
CHANNEL = "_ZNK11KisBaseNode18getKeyframeChannelERK7QString"
KEY = "_ZNK18KisKeyframeChannel18activeKeyframeTimeEi"
NEXT_KEY = "_ZNK18KisKeyframeChannel16nextKeyframeTimeEi"
FIRST_KEY = "_ZNK18KisKeyframeChannel17firstKeyframeTimeEv"
SAME = "_ZN24KisRasterKeyframeChannel9areClonesEii"
SKINS = "_ZNK24KisRasterKeyframeChannel17onionSkinsEnabledEv"
DRAWING = "_ZN24KisRasterKeyframeChannel13writeToDeviceEi12KisSharedPtrI14KisPaintDeviceE"
VALUE = "_ZNK24KisScalarKeyframeChannel7valueAtEi"
TEXT = "_ZN7QString17fromLatin1_helperEPKci"
CURVES = [b"transform_" + n for n in (b"pos_x", b"pos_y", b"scale_x", b"scale_y", b"shear_x", b"shear_y",
                                      b"rotation_x", b"rotation_y", b"rotation_z")]
TOOLS = "_ZN13KoToolManager8instanceEv"
TOOL = "_ZNK13KoToolManager8toolByIdEP12KoCanvasBaseRK7QString"
AUTO, QUEUED = 0, 2
PLAYING = 2


class _Ptr(ctypes.Structure):
    _fields_ = [("d", ctypes.c_void_p)]


class _Rect(ctypes.Structure):   # QRect: x1, y1, x2, y2
    _fields_ = [(n, ctypes.c_int) for n in ("x1", "y1", "x2", "y2")]


_k32 = ctypes.WinDLL("kernel32")
_k32.GetModuleHandleW.restype = wintypes.HMODULE
_k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_k32.GetCurrentProcess.restype = wintypes.HANDLE
_k32.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                   ctypes.c_size_t, ctypes.c_void_p]


def _word(address):
    """Reads a pointer; None if the address is not valid (without crashing Krita)."""
    out = ctypes.c_uint64()
    ok = _k32.ReadProcessMemory(_k32.GetCurrentProcess(), address, ctypes.byref(out), 8, None)
    return out.value if ok else None


def _dll(name):
    handle = _k32.GetModuleHandleW(name)
    if not handle:
        raise OSError(name)
    return ctypes.CDLL(name, handle=handle)


def notify_config_changed():
    """Makes Krita reread its configuration now, without a restart."""
    try:
        ui = _dll("libkritaui.dll")
        instance = ui["_ZN17KisConfigNotifier8instanceEv"]
        instance.restype = ctypes.c_void_p
        notify = ui["_ZN17KisConfigNotifier19notifyConfigChangedEv"]
        notify.restype = None
        notify.argtypes = [ctypes.c_void_p]
        notify(instance())
    except (OSError, AttributeError) as e:
        print("Infinite Canvas: the settings change will apply after a restart (%s)" % e)


def set_scroll_limit(controller, screens):
    """Krita 5.2 only reads the limit when creating the view; newer versions do not need this."""
    try:
        flake = _dll("libkritaflake.dll")
        setter = flake["_ZN24KoCanvasControllerWidget16setVastScrollingEd"]
        refresh = flake["_ZN24KoCanvasControllerWidget15resetScrollBarsEv"]
    except (OSError, AttributeError):
        return
    setter.restype = refresh.restype = None
    setter.argtypes = [ctypes.c_void_p, ctypes.c_double]
    refresh.argtypes = [ctypes.c_void_p]
    this = sip.unwrapinstance(controller)
    setter(this, screens)
    refresh(this)


def _connect(sender, signal, receiver, slot, kind):
    connect, link = _dll("Qt5Core.dll" if qVersion().startswith("5.") else "Qt6Core.dll")[CONNECT], _Ptr()
    connect.restype = None
    connect.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p,
                        ctypes.c_char_p, ctypes.c_int]
    connect(ctypes.byref(link), sender, b"2" + signal, sip.unwrapinstance(receiver), b"1" + slot, kind)
    if not link.d:
        raise LookupError("Krita does not announce " + signal.decode())


def _find(pairs, outer=0x200, inner=0x200):
    """Offsets (a, b) such that *(*(base + a) + b) == value in every pair."""
    found = None
    for base, target in pairs:
        here = set()
        for a in range(8, outer, 8):
            p = _word(base + a)
            if not p or p < 0x10000 or p & 7:
                continue
            for b in range(0, inner, 8):
                v = _word(p + b)
                if v is None:
                    break
                if v == target:
                    here.add((a, b))
        found = here if found is None else found & here
    if not found:
        raise LookupError("offset not found")
    return min(found)


class LiveReader:
    def __init__(self, doc):
        self.doc = doc
        self.target = None
        self._image = _dll("libkritaimage.dll")
        self._libkis = _dll("libkritalibkis.dll")
        self._copy = self._image[COPY]
        self._copy.restype = None
        self._copy.argtypes = [ctypes.c_void_p] * 4
        # These two return a shared pointer that cannot be released here: they are only called at the
        # start, on throwaway nodes, to learn where everything is. All three have to agree, to rule
        # out coincidences.
        probes = [doc.createNode("infinite_canvas_probe", "paintlayer") for _ in range(3)]
        wrappers = [sip.unwrapinstance(p) for p in probes]
        layers = [self._shared(self._libkis[NODE], w) for w in wrappers]
        devices = [self._shared(self._image[DEVICE], p) for p in layers]
        self._node_at = _find(list(zip(wrappers, layers)))
        self._device_at = _find(list(zip(layers, devices)))
        self._kinds = (_word(layers[0]), _word(devices[0]))
        self._self_test(probes[0])
        try:
            self._learn_planes(probes, devices)
        except (AttributeError, LookupError, TypeError) as e:
            self._plane_at = None
            print("Infinite Canvas: moved or transformed content will show outside once applied (%s)" % e)

    @staticmethod
    def _shared(function, this):
        out = _Ptr()
        function.restype = None
        function.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        function(ctypes.byref(out), this)
        if not out.d:
            raise LookupError("puntero nulo")
        return out.d

    def address(self, node):
        a, b = self._node_at
        return _word(_word(sip.unwrapinstance(node) + a) + b)

    def image(self, node):
        weak = (ctypes.c_void_p * 2)()
        get = self._image[IMAGE]
        get.restype, get.argtypes = None, [ctypes.c_void_p] * 2
        get(ctypes.byref(weak), self.address(node))
        return weak[0]

    def _pointers(self, node):
        layer = self.address(node)
        a, b = self._device_at
        device = _word(_word(layer + a) + b)
        # The virtual table identifies the class: nothing is called on anything unexpected.
        if (_word(layer), _word(device)) != self._kinds:
            raise LookupError("the node is not a paint layer")
        return layer, device

    def _self_test(self, probe):
        size = len(bytes(probe.pixelData(0, 0, 1, 1)))
        data = bytes((i * 37 + 11) % 251 for i in range(16 * 16 * size))
        probe.setPixelData(QByteArray(data), -5000, 7000, 16, 16)
        if bytes(self.read(probe, -5000, 7000, 16, 16).pixelData(-5000, 7000, 16, 16)) != data:
            raise LookupError("the read test does not match")

    def _learn_planes(self, probes, devices):
        """Where a device keeps its pixels: the real ones and, next to them, the reduced copy Krita
        uses to show what is being moved or transformed."""
        colors = self._image[COLORS]
        colors.restype, colors.argtypes = ctypes.c_void_p, [ctypes.c_void_p]
        probes[0].move(1234, -567)
        found = None
        for device in devices:
            manager, space, here = self._shared(self._image[MANAGER], device), colors(device), set()
            for a in range(8, 0x60, 8):
                private = _word(device + a)
                if not private or private < 0x10000 or private & 7:
                    continue
                for b in range(0, 0x100, 8):
                    data = _word(private + b)
                    if data and data >= 0x10000 and not data & 7 and _word(data) == manager:
                        here |= {(a, b, c) for c in range(8, 0x180, 8) if _word(data + c) == space}
            found = here if found is None else found & here
        if not found or len(found) != 1:
            raise LookupError("the layer's pixels cannot be found")
        self._plane_at = found.pop()
        self._bytes, self._extent = self._image[BYTES], self._image[EXTENT]
        self._bytes.restype = self._extent.restype = None
        self._bytes.argtypes = [ctypes.c_void_p] * 2 + [ctypes.c_int] * 5
        self._extent.argtypes = [ctypes.c_void_p] * 5
        self._buffer = None
        if self._plane(devices[0], False)[2:4] != (1234, -567):
            raise LookupError("the layer's position does not match")
        # When moving a selection, the lifted part is kept apart until it is released.
        layer = self._pointers(probes[0])[0]
        self._lift_at = self._base_offset(layer, b"26KisIndirectPaintingSupport")
        lift, self._lock, self._unlock = (self._image[n] for n in (LIFT, LOCK, UNLOCK))
        lift.restype = self._lock.restype = self._unlock.restype = None
        lift.argtypes = [ctypes.c_void_p] * 2
        self._lock.argtypes = self._unlock.argtypes = [ctypes.c_void_p]
        support = layer + self._lift_at
        lift(support, ctypes.byref(_Ptr(devices[1])))
        try:
            self._lifted_at = _find([(support, devices[1])], 0x20, 0x20)
        finally:
            lift(support, ctypes.byref(_Ptr(None)))

    @staticmethod
    def _base_offset(this, name):
        """Where the part of one of its base classes starts inside an object."""
        info = _word(_word(this) - 8)
        count = (_word(info + 16) or 0) >> 32
        for i in range(min(count, 8)):
            base, place = _word(info + 24 + 16 * i), _word(info + 32 + 16 * i)
            if ctypes.string_at(_word(base + 8), len(name) + 1) == name + b"\0":
                return place >> 8
        raise LookupError("base class not found")

    def planes(self, node, reduced):
        """The pixels Krita shows for a layer while moving or transforming it: its own and, on top,
        the lifted part. release(node) must be called after reading them."""
        layer, device = self._pointers(node)
        self._lock(layer + self._lift_at)       # the same lock Krita uses to merge and release it
        own, lifted = self._plane(device, reduced), self._lifted(layer)
        # The lifted part is at its layer's scale, although that is not stored anywhere.
        return own, self._plane(lifted, False, own[0]) if lifted and own else None

    def release(self, node):
        self._unlock(self._pointers(node)[0] + self._lift_at)

    def _lifted(self, layer):
        a, b = self._lifted_at
        return _word(_word(layer + self._lift_at + a) + b)

    def signature(self, node, reduced):
        """Changes, almost always, when the layer or the lifted part moves. Very cheap to check."""
        try:
            return [p and (p[1], p[2], p[3], p[4].getRect()) for p in self.planes(node, reduced)]
        finally:
            self.release(node)

    def lifts_whole(self, node, size, lod):
        """True if this layer's lifted part is full size although a reduced one was expected: it happens
        with vector selections. It takes up at most one extra 64 px square on each side."""
        try:
            lifted = self.planes(node, False)[1]
            if lifted is None:
                return False
            area = lifted[4]
            return (area.width() > (size.width() >> lod) + 127 or
                    area.height() > (size.height() >> lod) + 127)
        finally:
            self.release(node)

    def _plane(self, device, reduced, lod=None):
        """(level of detail, manager, x, y, extent) of the real pixels or of the reduced copy; None if
        there is none."""
        a, b, c = self._plane_at
        private = _word(device + a)
        real = _word(private + b)
        data = _word(private + b + 16) if reduced else real     # behind a QSharedPointer
        if not data:
            return None
        manager, place, level = _word(data), _word(data + c - 8), _word(data + c + 8)
        if not manager or place is None or level is None or _word(data + c) != _word(real + c):
            return None
        if lod is None:
            lod = level & 0xFFFFFFFF
            if not (1 <= lod <= 10 if reduced else lod == 0):
                return None
        x, y = ctypes.c_int32(place & 0xFFFFFFFF).value, ctypes.c_int32(place >> 32).value
        e = [ctypes.c_int() for _ in range(4)]
        self._extent(manager, *map(ctypes.byref, e))
        return lod, manager, x, y, QRect(*(v.value for v in e)).translated(x, y)

    def plane_pixels(self, plane, rect, pixel):
        """The pixels of rect, in that level's coordinates; None if nothing is stored there."""
        _, manager, x, y, area = plane
        if not rect.intersects(area):
            return None
        size = rect.width() * rect.height() * pixel
        if self._buffer is None or len(self._buffer) != size:
            self._buffer = ctypes.create_string_buffer(size)
        self._bytes(manager, self._buffer, rect.x() - x, rect.y() - y, rect.width(), rect.height(),
                    rect.width() * pixel)
        return self._buffer.raw

    def reset(self):
        self.target = None

    def read(self, node, x, y, w, h, target=None):
        """Returns a loose node with the layer and the stroke in progress already blended in that rect."""
        if target is None:
            if self.target is None:
                self.target = self.doc.createNode("infinite_canvas_live", "paintlayer")
            target = self.target
        layer, device = self._pointers(node)
        src, dst = _Ptr(device), _Ptr(self._pointers(target)[1])
        rect = _Rect(x, y, x + w - 1, y + h - 1)
        self._copy(layer, ctypes.byref(src), ctypes.byref(dst), ctypes.byref(rect))
        return target

    def stored(self, node):
        """Rectangles the layer really has stored, or None if that cannot be known.

        A layer's bounds do not tell: they leave out whatever is the paper colour."""
        if not qVersion().startswith("5."):
            return None             # the Qt 6 list is laid out differently
        try:
            region, free = self._image[REGION], _dll("Qt5Core.dll")[FREE]
            device = self._pointers(node)[1]
        except (AttributeError, LookupError, OSError, TypeError):
            return None
        region.restype = free.restype = None
        region.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        free.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t]
        out = _Ptr()
        region(ctypes.byref(out), device)
        # Qt 5 QVector: references and size (two ints), capacity, and where the data starts.
        head, start = _word(out.d), _word(out.d + 16)
        if head is None or start is None:
            return None
        uses, count = ctypes.c_int32(head & 0xFFFFFFFF).value, head >> 32
        found = []
        if count:
            rects = (_Rect * count).from_address(out.d + start)
            found = [QRect(q.x1, q.y1, q.x2 - q.x1 + 1, q.y2 - q.y1 + 1) for q in rects]
        if uses == 1:               # -1 is the shared empty list, which belongs to nobody
            free(out.d, 16, 8)
        return found


class ImageWatch(QObject):
    """Announces every time Krita finishes refreshing the image, and knows what it is working on."""

    def __init__(self, reader, node, updated):
        super().__init__()
        image = _dll("libkritaimage.dll")
        self._image = reader.image(node)
        self.timeline = None
        self._updated = updated
        self._now, self._wanted = image[LOD_NOW], image[LOD_WANTED]
        self._now.restype, self._wanted.restype = ctypes.c_int, ctypes.c_uint64
        self._busy = image[BUSY]
        self._busy.restype = ctypes.c_void_p
        self._now.argtypes = self._wanted.argtypes = self._busy.argtypes = [ctypes.c_void_p]
        _connect(self._image, b"sigImageUpdated(QRect)", self, b"updated(QRect)", QUEUED)

    @pyqtSlot(QRect)
    def updated(self, _rect):
        self._updated()

    def halfway(self):
        """True if Krita is halfway through a step: when transforming it erases what was there and
        paints it again, and meanwhile it does not let the image refresh."""
        return bool(self._busy(self._image)) or (self.timeline is not None and self.timeline.elsewhere())

    def reducing(self):
        """True if Krita is working on the reduced copy right now."""
        return self._now(self._image) > 0

    def wanted(self):
        """Level of the reduced copy the tools show at this zoom; 0 if they do not use one."""
        return self._wanted(self._image) >> 32


def _still(cx, cy, sx, sy, hx, hy, ax, ay, az, camera):
    """Krita's transform calculation, before moving it into place. Angles in degrees."""
    shear = QTransform()
    shear.shear(0, hy)
    shear.shear(hx, 0)
    turn = QMatrix4x4()
    for angle, axis in ((ax, (1, 0, 0)), (ay, (0, 1, 0)), (az, (0, 0, 1))):
        turn.rotate(angle, *axis)
    return (QTransform.fromTranslate(-cx, -cy) * QTransform.fromScale(sx, sy) * shear
            * turn.toTransform(camera))


class Helm:
    """The Transform tool. With its reduced preview, the mask does not know where it is going
    until it is applied: only the tool does."""

    NAMES = "translateX", "translateY", "rotateX", "rotateY", "rotateZ", "scaleX", "scaleY", "shearX", "shearY"

    def __init__(self, view):
        flake, canvas, text = _dll("libkritaflake.dll"), _dll("libkritaui.dll")[CANVAS], _dll("Qt5Core.dll")[TEXT]
        manager, tool = flake[TOOLS], flake[TOOL]
        manager.restype = canvas.restype = tool.restype = text.restype = ctypes.c_void_p
        canvas.argtypes, tool.argtypes = [ctypes.c_void_p], [ctypes.c_void_p] * 3
        text.argtypes = [ctypes.c_char_p, ctypes.c_int]
        name = b"KisToolTransform"
        self._at = tool(manager(), canvas(sip.unwrapinstance(view)),
                        ctypes.byref(_Ptr(text(name, len(name)))))
        if not self._at:
            raise LookupError("the Transform tool cannot be found")
        self._tool = sip.wrapinstance(self._at, QObject)
        self._offset = None

    def _numbers(self, offset, kind, count):
        size = struct.calcsize(kind) * count
        data = ctypes.create_string_buffer(size)
        ok = _k32.ReadProcessMemory(_k32.GetCurrentProcess(), self._at + offset, data, size, None)
        return struct.unpack("<%d%s" % (count, kind), data.raw) if ok else ()

    def matrix(self):
        """What it has done so far; None if it is not a free transform or cannot be known."""
        if self._tool.property("transformMode") != 0:
            return None
        values = tuple(self._tool.property(n) for n in self.NAMES)
        x, y, ax, ay, az, sx, sy, hx, hy = values

        def here(offset):       # centre, original centre, rotation centre..., angles, camera and scale
            return (self._numbers(offset, "d", 2) == values[:2]
                    and self._numbers(offset + 56, "d", 3) == values[2:5]
                    and self._numbers(offset + 96, "d", 4) == values[5:])

        if self._offset is None or not here(self._offset):
            self._offset = next((o for o in range(0, 0x400, 8) if here(o)), None)
            if self._offset is None:
                return None
        center, camera = self._numbers(self._offset + 16, "d", 2), self._numbers(self._offset + 88, "f", 1)
        return (_still(*center, sx, sy, hx, hy, *map(math.degrees, (ax, ay, az)), *camera)
                * QTransform.fromTranslate(x, y))


class Timeline(QObject):
    """The animation: which frame Krita shows and what each layer has in any of them.

    During playback the document does not change frame: Krita shows ready-made copies of the image, without
    the outside. Drawings are requested by time, so it does not matter where the document is."""

    def __init__(self, reader, root, view, shown):
        super().__init__()
        image, ui = _dll("libkritaimage.dll"), _dll("libkritaui.dll")

        def function(dll, name, result, *args):
            f = dll[name]
            f.restype, f.argtypes = result, (ctypes.c_void_p,) + args
            return f

        whole, pointer = ctypes.c_int, ctypes.c_void_p
        self._reader, self._on_shown = reader, shown
        self._key = function(image, KEY, whole, whole)
        self._next, self._first = function(image, NEXT_KEY, whole, whole), function(image, FIRST_KEY, whole)
        self._same = function(image, SAME, ctypes.c_bool, whole, whole)
        self._skins = function(image, SKINS, ctypes.c_bool)
        self._drawing = function(image, DRAWING, None, whole, pointer)
        self._value = function(image, VALUE, ctypes.c_double, whole)
        self._channel = function(image, CHANNEL, pointer, pointer)
        self._time = function(image, UI_TIME, whole)
        self._elsewhere = function(image, ELSEWHERE, ctypes.c_bool)
        self._state, self._shown = function(ui, STATE, whole), function(ui, SHOWN, whole)
        self._asked = function(ui, ASKED, whole)
        text = _dll("Qt5Core.dll")[TEXT]
        text.restype, text.argtypes = pointer, [ctypes.c_char_p, whole]
        self._content, self._opacity, *self._curves = (
            _Ptr(text(n, len(n))) for n in [b"content", b"opacity"] + CURVES)
        self._animation = function(image, ANIMATION, pointer)(reader.image(root))
        canvas = function(ui, CANVAS, pointer)(sip.unwrapinstance(view))
        self._player = function(ui, PLAYER, pointer)(canvas)
        self._screen = function(ui, SCREEN, pointer)(self._player)
        if not (self._animation and self._screen):
            raise LookupError("the animation cannot be found")
        for signal in (b"sigFrameDisplayRefreshed()", b"sigFrameChange()"):
            _connect(self._screen, signal, self, b"shown_changed()", AUTO)

    @pyqtSlot()
    def shown_changed(self):
        self._on_shown()

    def time(self):
        return self._time(self._animation)

    def shown(self):
        """The frame shown on the canvas."""
        asked = self._asked(self._screen)
        # Between identical frames Krita does not note it as shown: the requested one is valid.
        return asked if asked == self.time() and not self.playing() else self._shown(self._screen)

    def playing(self):
        return self._state(self._player) == PLAYING

    def elsewhere(self):
        """True if Krita is preparing another frame: layers answer with that frame's content."""
        return self._elsewhere(self._animation)

    def drawings(self, node):
        """The drawings of a layer or mask; None if it is not animated."""
        return self._channel(self._reader.address(node), ctypes.byref(self._content))

    def fades(self, node):
        return self._channel(self._reader.address(node), ctypes.byref(self._opacity))

    def opacity(self, fades, time):
        value = self._value(fades, time)        # as a percentage
        return min(100.0, max(0.0, value)) / 100.0 if value == value else 1.0

    def curves(self, mask):
        """The curves that move a transform mask, with what does not depend on them; None if it is not
        animated."""
        address = self._reader.address(mask)
        found = [self._channel(address, ctypes.byref(name)) for name in self._curves]
        if not any(found):
            return None
        data = ET.fromstring(mask.toXML().split(">", 1)[1]).find("data")
        free = data.find("free_transform") if data.get("mode") == "0" else None
        if free is None:
            return None             # in the other modes Krita ignores the curves

        def point(name):
            e = free.find(name)
            return float(e.get("x")), float(e.get("y"))

        def number(name):
            return float(free.find(name).get("value"))

        fixed = [*point("transformedCenter"), number("scaleX"), number("scaleY"), number("shearX"),
                 number("shearY"), *(math.degrees(number(n)) for n in ("aX", "aY", "aZ"))]
        return found, fixed, (point("originalCenter"), point("rotationCenterOffset"),
                              float(free.find("cameraPos").get("z")))

    def matrix(self, curves, time):
        """The transform at that moment, with the same calculation Krita does."""
        channels, fixed, ((cx, cy), (ox, oy), camera) = curves
        values = [self._value(c, time) if c else math.nan for c in channels]
        x, y, sx, sy, hx, hy, ax, ay, az = (v if v == v else f for v, f in zip(values, fixed))
        still = _still(cx, cy, sx, sy, hx, hy, ax, ay, az, camera)
        # The curves tell where the rotation centre lands, not the layer's.
        px, py = still.map(float(cx + ox), float(cy + oy))
        return still * QTransform.fromTranslate(x + ox - px, y + oy - py)

    def skins(self, drawings):
        return self._skins(drawings)

    def drawing_at(self, drawings, time):
        """Which drawing is seen at that moment: the time of the first identical one. -1 if none."""
        key = self._key(drawings, time)
        if key >= 0:
            first = self._first(drawings)
            while 0 <= first < key:
                if self._same(drawings, first, key):
                    return first
                first = self._next(drawings, first)
        return key

    def copy(self, drawings, key, target):
        """Copies a whole drawing to a loose node. Krita shares the pixels, so it costs nothing."""
        self._drawing(drawings, key, ctypes.byref(_Ptr(self._reader._pointers(target)[1])))
