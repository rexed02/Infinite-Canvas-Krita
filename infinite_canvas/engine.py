"""Infinite canvas overlay: shows what the layers hold outside the image.

Krita already paints outside the canvas with any brush; it just isn't visible. This draws, on top of
what Krita paints, only what falls outside the image. The document is not modified."""
import math
from collections import deque
from time import perf_counter

from krita import Krita

try:
    from PyQt5.QtCore import (Q_ARG, QAbstractItemModel, QEvent, QMetaObject, QObject, QPointF,
                              QRectF, QSize, Qt, QTimer)
    from PyQt5.QtGui import (QColor, QPainter, QPainterPath, QPen, QPolygonF, QRegion,
                             QTransform)
    from PyQt5.QtWidgets import QAbstractButton, QAbstractScrollArea, QApplication, QMdiArea, QWidget
except ImportError:
    from PyQt6.QtCore import (Q_ARG, QAbstractItemModel, QEvent, QMetaObject, QObject, QPointF,
                              QRectF, QSize, Qt, QTimer)
    from PyQt6.QtGui import (QColor, QPainter, QPainterPath, QPen, QPolygonF, QRegion,
                             QTransform)
    from PyQt6.QtWidgets import QAbstractButton, QAbstractScrollArea, QApplication, QMdiArea, QWidget

from .decorations import Decorations
from .docker import GROUP
from .layers import MAX_FILM, MAX_LOD, LayerTiles, Source, lod_for, tile_rect, tiles_in
from .live import Helm, ImageWatch, Timeline, notify_config_changed, set_scroll_limit

FRAME_MS = 16           # pace of the live view
BUDGET = 0.006          # seconds per turn to load tiles
BUDGET_DRAWING = 0.003  # the same while painting
POLL_MS = 300           # how often layers are checked for changes (visibility, opacity...)
BUDGET_LIVE = 0.012     # seconds per frame to reread the path of the stroke
BUDGET_MOVING = 0.03    # and how far it stretches if areas are still changing, so they change together
BUDGET_FILM = 0.06      # seconds per repaint to read what is missing from the frame on screen
BURST_MS = 15           # Krita announces each refresh in pieces, in quick succession
HANDLES = 24            # px that the handles of a transform stick out
RETRY_ATTACH_MS = 500
BUDGET_BEGIN = 0.2      # seconds a stroke may wait for the frame to be read
RETRY_MS = 4            # if Krita is halfway through a step, look again right away
HOLLOW = 0.4            # how long a layer may stay empty when a transform starts or ends
SILENCE = 0.6           # moving something that does not touch the image is silent in Krita: check just in case
SETTLED = 0.5           # a painted area that has stayed the same this long is finished
UNTOUCHED = 2.5         # how long to wait for Krita to reach an area of the path
REST_MS = 120
CHANGED_MS = 15
MAX_TILES = 700         # beyond this, tiles that are not visible are forgotten
SCREENS = 100           # how many screens the view can move away from the canvas
CARRIERS = ("KisToolTransform", "KritaTransform/KisToolMove")   # tools that carry painted content

T = QEvent.Type
PRESS = (T.TabletPress, T.MouseButtonPress)
MOVE = (T.TabletMove, T.MouseMove)
RELEASE = (T.TabletRelease, T.MouseButtonRelease)


def event_pos(event):
    if hasattr(event, "position"):
        return event.position()
    return event.posF() if hasattr(event, "posF") else event.localPos()


def same_place(a, b):
    return all((a.map(p) - b.map(p)).manhattanLength() < 0.05
               for p in (QPointF(0, 0), QPointF(1000, 0), QPointF(0, 1000)))


class Steering:
    """A mask being moved with the Transform tool."""

    def __init__(self, node, name, start, by_mask):
        self.node, self.name, self.start = node, name, start
        self.by_mask = by_mask          # whether Krita updates it along the way, rather than waiting for Apply
        self.ready = False              # whether the tool has loaded it yet
        self.past = deque(maxlen=64)    # where it has been


class Overlay(QWidget):
    """Fallback, if drawing on Krita's canvas is not possible: a transparent window on top."""

    def __init__(self, canvas, engine):
        super().__init__(canvas)
        self.engine = engine
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setGeometry(canvas.rect())
        self.lower()            # above the canvas, but not above the buttons Krita puts on it
        self.show()

    def paintEvent(self, event):
        p = QPainter(self)
        try:
            self.engine.paint(p, event.rect())
        finally:
            p.end()


class Engine(QObject):
    def __init__(self):
        super().__init__()
        self.app = Krita.instance()
        self.on = False
        self.loader = QTimer(self)          # loads tiles in short bursts
        self.loader.setInterval(4)
        self.loader.timeout.connect(self._load_some)
        self.frame = QTimer(self)           # live view while painting
        self.frame.setTimerType(Qt.TimerType.PreciseTimer)
        self.frame.timeout.connect(self._live_tick)
        self.poll = QTimer(self)
        self.poll.setInterval(POLL_MS)
        self.poll.timeout.connect(self._poll)
        self.rest = QTimer(self)
        self.rest.setSingleShot(True)
        self.rest.setInterval(REST_MS)
        self.rest.timeout.connect(self._at_rest)
        self.changed = QTimer(self)         # something changed: reread as soon as Krita is done
        self.changed.setInterval(CHANGED_MS)
        self.changed.timeout.connect(self._reread)
        self.carry = QTimer(self)           # Krita has just refreshed what is being moved
        self.carry.setSingleShot(True)
        self.carry.timeout.connect(self._read_carried)
        self.attend = QTimer(self)          # part of the frame on screen is still unread
        self.attend.setSingleShot(True)
        self.attend.timeout.connect(self._refresh)
        self._clear()
        self.history = None
        self.source = None
        self.attacher = QTimer(self)        # Krita announces each canvas several times in a row
        self.attacher.setSingleShot(True)
        self.attacher.timeout.connect(self.attach)

    def canvas_changed(self):
        self._detach()
        if self.on:
            self.attacher.start(0)

    def _clear(self):
        for timer in (self.loader, self.frame, self.poll, self.rest, self.changed, self.carry, self.attend):
            timer.stop()
        self.doc = self.view = self.tiles = None
        self.canvas = self.controller = self.overlay = self.gone = None
        self.painting, self.sample = False, True
        self.decorations = None
        self.border = QColor(128, 128, 128)     # Krita's grey around the image
        self.transform = self.inverse = None
        self.scale = 1.0
        self.lod = 0
        self.moving = False
        self.composites = {}    # tile -> (generation, image)
        self.generation = 0
        self.jobs = deque()
        self.job = None
        self.pressed = False
        self.active = []        # layers changing right now
        self.last = None        # last point of the stroke, in the document
        self.path = {}          # tile -> [area of the path, last pass, last change]
        self.sweep = deque()
        self.finishing = False
        self.watch = None
        self.timeline = None    # the document's animation
        self.helm = None        # the Transform tool
        self.steering = None    # the mask moving with it; False if it is moving something else
        self.warping = False    # a transform mask is being moved
        self.settling = False   # the document has just changed frame and is still being read
        self.film = {}          # tiles shown the last time another frame was on screen
        self.ahead = None       # what is being read from the other frames before playback
        self.ahead_for = None
        self.carriers = []      # buttons of the tools that move or transform
        self.carrying = False   # one of them is in use
        self.reduced = False    # whether it shows the layer's reduced copy
        self.carried_at = self.silent_since = 0.0
        self.carried_seen = None
        self.hollows = False    # whether the tool empties the layer for a moment, and since when to watch
        self.hollow_from = 0.0
        self.held = None        # (what was read but not shown yet, since when)
        self.carried_area = QRegion()
        self.lifting = None     # size of the selection being moved
        self.loaded = False     # tiles were loaded in the meantime
        self.cursor = None
        self.stats = []         # seconds of each live refresh, for measuring

    # ------------------------------------------------------------- switching on and following the view
    def configure(self, on):
        if on != self.on:
            self.on = on
            self._adjust_krita(on)
            self.attach()

    def attach(self):
        self._detach()
        win = self.app.activeWindow() if self.on else None
        view = win.activeView() if win else None
        doc = view.document() if view else None
        if doc is None or doc.rootNode() is None:
            if not self.on and self.source is not None:
                self.source.close()
                self.source = None
            return
        if self.source is None:
            self.source = Source()
        window = win.qwindow()
        mdi = window.findChild(QMdiArea)
        sub = mdi.currentSubWindow() if mdi else None
        if sub is None:
            if self.on:
                self.attacher.start(RETRY_ATTACH_MS)    # without focus, Krita 5.3 cannot tell which one yet
            return
        canvas = controller = None
        for w in sub.findChildren(QWidget):
            name = w.metaObject().className()
            if name == "KisCanvasController" and isinstance(w, QAbstractScrollArea):
                controller = w
            elif name in ("KisOpenGLCanvas2", "KisQPainterCanvas"):
                canvas = w
        if canvas is None or controller is None:
            return
        self.doc, self.view, self.canvas, self.controller = doc, view, canvas, controller
        self.tiles = LayerTiles(doc, self.source)
        self._watch_animation()
        self.tiles.refresh()
        self._watch_history(window)
        self._watch_image(window)
        set_scroll_limit(controller, SCREENS)
        self._show_grow_strips(False)
        # On the application and not on the canvas: whenever the canvas gets focus, Krita puts its own
        # filter ahead of the others and keeps the presses.
        QApplication.instance().installEventFilter(self)
        self.gone = canvas.destroyed.connect(self._canvas_gone)
        for bar in (controller.horizontalScrollBar(), controller.verticalScrollBar()):
            bar.valueChanged.connect(self._view_moved)
        try:
            self.decorations = Decorations(canvas)
        except (OSError, LookupError, AttributeError, TypeError) as e:
            print("Infinite Canvas: outside the canvas only the brush outline will be shown (%s)" % e)
            self.overlay = Overlay(canvas, self)
        border = self.app.readSetting("", "canvasBorderColor", "").split(",")
        if len(border) >= 3 and all(c.strip().isdigit() for c in border[:3]):
            self.border = QColor(*map(int, border[:3]))
        self._view_moved()
        self.poll.start()

    def _detach(self):
        if self.canvas is not None:
            QApplication.instance().removeEventFilter(self)
            QObject.disconnect(self.gone)
            for bar in (self.controller.horizontalScrollBar(), self.controller.verticalScrollBar()):
                bar.valueChanged.disconnect(self._view_moved)
            if not self.on:
                self._show_grow_strips(True)
                set_scroll_limit(self.controller, 0.9)
            if self.decorations is not None:
                self.decorations.close()
            for watcher in (self.watch, self.timeline):
                if watcher is not None:
                    watcher.deleteLater()
            if self.overlay is not None:
                self.overlay.hide()
                self.overlay.deleteLater()
            self.canvas.update()
        self._clear()

    def _canvas_gone(self, *_):
        QApplication.instance().removeEventFilter(self)
        self._clear()

    def _watch_history(self, window):
        """The history model announces any change that can be undone."""
        if self.history is None:
            models = {m.metaObject().className(): m for m in window.findChildren(QAbstractItemModel)}
            # The layer model is the fallback, in case the history panel is disabled.
            self.history = models.get("KisUndoModel") or models.get("KisNodeModel")
            if self.history is not None:
                self.history.modelReset.connect(self._history_changed)
                self.history.rowsInserted.connect(self._history_changed)
                self.history.dataChanged.connect(self._history_changed)

    def _watch_image(self, window):
        reader = self.tiles.reader
        paint = [n for top in self.tiles.root for n in top.walk() if n.type == "paintlayer"]
        if reader is None or reader._plane_at is None or not paint:
            return
        try:
            self.watch = ImageWatch(reader, paint[0].node, self._image_updated)
        except (OSError, LookupError, AttributeError, TypeError) as e:
            print("Infinite Canvas: moved or transformed content will show outside once applied (%s)" % e)
            return
        self.watch.timeline = self.timeline
        self.tiles.reducing = self.watch.reducing
        self.carriers = [b for b in window.findChildren(QAbstractButton) if b.objectName() in CARRIERS]

    def _watch_animation(self):
        view = self.canvas
        while view is not None and view.metaObject().className() != "KisView":
            view = view.parentWidget()
        if view is None or self.tiles.reader is None:
            return
        try:
            self.timeline = Timeline(self.tiles.reader, self.doc.rootNode(), view, self._frame_shown)
        except (OSError, LookupError, AttributeError, TypeError) as e:
            print("Infinite Canvas: animation playback will not show outside the canvas (%s)" % e)
        self.tiles.timeline = self.timeline
        try:
            self.helm = Helm(view)
        except (OSError, LookupError, AttributeError, TypeError) as e:
            print("Infinite Canvas: a mask being moved will show outside once applied (%s)" % e)

    def _adjust_krita(self, on):
        """Some Krita settings change while it is on; the originals are kept in the configuration so
        they can be restored even if Krita closes in between."""
        read, write = self.app.readSetting, self.app.writeSetting
        preview = self.app.action("level_of_detail_mode")
        saved = read(GROUP, "krita_settings", "")
        if on and not saved:
            previewing = preview is not None and preview.isChecked()
            write(GROUP, "krita_settings",
                  "%s %d" % (read("", "vastScrolling", "") or "0.9", previewing))
            # How far the view can move away from the canvas.
            write("", "vastScrolling", str(SCREENS))
            # With instant preview Krita paints a reduced copy first and the real stroke only exists
            # on release: there would be nothing to show outside.
            if previewing:
                preview.trigger()
        elif saved and not on:
            scrolling, previewing = saved.split()
            write("", "vastScrolling", scrolling)
            write(GROUP, "krita_settings", "")
            if previewing == "1" and preview is not None and not preview.isChecked():
                preview.trigger()
        else:
            return
        notify_config_changed()

    def _show_grow_strips(self, on):
        """Far from the canvas, Krita puts strips with arrows on the edges of the view that swallow
        the stroke and enlarge the image: exactly what is not wanted here."""
        window = self.controller.window()
        for o in window.findChildren(QObject):
            if o.metaObject().className() == "KisInfinityManager":
                QMetaObject.invokeMethod(o, "setVisible", Q_ARG(bool, on))

    def _view_moved(self, *_):
        inv, ok = self.view.flakeToImageTransform().inverted()
        if not ok:
            return
        t = inv * self.view.flakeToCanvasTransform()
        if t == self.transform:
            return
        self.transform = t
        self.inverse = t.inverted()[0]
        self.scale = math.hypot(t.m11(), t.m12())
        self.lod = lod_for(self.scale)
        self.moving = True
        self.rest.start()
        self._want_tiles()
        self._refresh()

    def _refresh(self, area=None):
        (self.overlay or self.canvas).update(self.canvas.rect() if area is None else area)

    def _at_rest(self):
        self.moving = False
        self.sample = True          # the next repaint looks at Krita's grey again
        self._refresh()

    def _sample_border(self):
        """The grey as it reaches the screen: Krita runs it through the monitor's colour profile."""
        if self.decorations is None:
            return
        w, h = self.canvas.width() - 1, self.canvas.height() - 1
        frame = self.transform.map(QPolygonF(QRectF(self.doc.bounds())))
        points = [QPointF(x, y) for x in (0, w // 3, w * 2 // 3, w) for y in (0, h)]
        points = [p for p in points if not frame.containsPoint(p, Qt.FillRule.OddEvenFill)]
        found = [c.rgb() for c in self.decorations.colors(points)]
        common = max(found, key=found.count) if found else None
        if common is not None and found.count(common) >= 2:
            self.border = QColor(common)

    # ------------------------------------------------------------- which tiles are needed
    def _visible(self):
        return self.inverse.mapRect(QRectF(self.canvas.rect())).toAlignedRect()

    def _outside(self):
        """Visible tiles that are not entirely inside the image, from the centre outwards."""
        seen, image = self._visible(), self.doc.bounds()
        c = seen.center()
        keys = [k for k in tiles_in(seen, self.lod) if not image.contains(tile_rect(k))]
        keys.sort(key=lambda k: (tile_rect(k).center() - c).manhattanLength())
        return keys

    def _want_tiles(self):
        self.jobs = deque(k for k in self._outside()
                          if self.composites.get(k, (None,))[0] != self.generation)
        if (self.jobs or self.tiles.animated) and not self.loader.isActive():
            self.loader.start()

    def _recompose(self):
        self.generation += 1
        self.job = None
        self._want_tiles()

    def _load_some(self):
        if not self.carrying and any(b.isChecked() for b in self.carriers):
            self._poll()                # if it has just picked up the layer again, don't read it empty
        if self.carrying:
            if self.watch.reducing() or self.watch.halfway():
                return          # right now layers answer with their reduced copy, or halfway
            self.loaded = True
        if self.tiles.waits():
            return
        end = perf_counter() + (BUDGET_DRAWING if self.pressed else BUDGET)
        while perf_counter() < end:
            if self.job is None:
                if not self.jobs:
                    if self.settling:
                        self.settling = self.warping = False
                        self._refresh()
                    if not self._load_ahead():
                        self.loader.stop()
                        self._forget()
                    return
                key = self.jobs.popleft()
                self.job = (key, self.generation, self.tiles.build(key))
            key, generation, build = self.job
            try:
                next(build)
            except StopIteration as done:
                self.job = None
                if generation == self.generation:
                    self.composites[key] = (generation, done.value)
                    self._update_doc_rect(tile_rect(key))

    # ------------------------------------------------------------- other frames
    def _time_shown(self):
        """The frame on screen, if it is not the one already read from the document."""
        if self.timeline is None or not (self.tiles.animated or self.settling):
            return None
        shown = self.timeline.shown()
        late = self.settling and (self.warping or not (self.pressed or self.finishing or self.carrying))
        return shown if late or self.tiles.moment(shown) != self.tiles.now else None

    def _frame_shown(self):
        """Krita has just put another frame on the canvas."""
        if self.tiles is None:
            return
        self._change_frame()
        if self.tiles.animated:
            self._refresh()

    def _change_frame(self):
        """If the document has changed frame, reads the new one; until it is complete it is shown
        like the others."""
        if (self.pressed or self.finishing or self.carrying or self.timeline.playing()
                or self.timeline.time() == self.tiles.time):
            return
        before = self.tiles.now
        self.tiles.refresh()
        self.settling = self.settling or self.tiles.now != before
        self._recompose()

    def _film(self, time, keys):
        """The tiles of another frame. Whatever has not been read yet is read now."""
        end, image, found = perf_counter() + BUDGET_FILM, self.doc.bounds(), {}
        for key in keys:
            if image.contains(tile_rect(key)):
                continue
            if perf_counter() > end:
                found[key] = self.film.get(key)
                self.attend.start(0)
                continue
            build = self.tiles.film(time, key)
            while key not in found:
                try:
                    next(build)
                except StopIteration as done:
                    found[key] = done.value
                if key not in found and self.tiles.reducing() and perf_counter() > end:
                    found[key] = self.film.get(key)     # Krita is still on the reduced copy
                    self.attend.start(0)
        self.film.update(found)
        return found

    def _load_ahead(self):
        """Reads a little more of the other frames, so they are ready for playback. False if nothing
        is left or this is not the moment."""
        if not self.tiles.animated or self.pressed or self.finishing or self.carrying or self.steering:
            return False
        if self.moving:
            return True
        seen = self._visible()
        now = self.tiles.stamp, self.lod, seen.getRect()
        if now != self.ahead_for:
            keys = self._outside()
            if len(self.tiles.films) > MAX_FILM // 2:
                self.tiles.prune(set(keys))
            self.ahead, self.ahead_for = self._read_ahead(keys), now
        end = perf_counter() + (BUDGET if self.timeline.playing() else BUDGET_DRAWING)
        while perf_counter() < end:
            if self.tiles.full() or next(self.ahead, True):
                return False
        return True

    def _read_ahead(self, keys):
        first, last, now = self.doc.playBackStartTime(), self.doc.playBackEndTime(), self.timeline.shown()
        now = min(max(now, first), last)
        for time in (*range(now, last + 1), *range(first, now)):
            for key in keys:
                for _ in self.tiles.film(time, key):
                    yield False
            yield False

    def _forget(self):
        if len(self.composites) + len(self.tiles.images) > MAX_TILES:
            keep = set(self._outside())
            self.composites = {k: v for k, v in self.composites.items() if k in keep}
            self.tiles.prune(keep)

    def _update_doc_rect(self, rect):
        r = self.transform.mapRect(QRectF(rect)).toAlignedRect().adjusted(-1, -1, 1, 1)
        self._refresh(r.intersected(self.canvas.rect()))

    # ------------------------------------------------------------- document changes
    def _poll(self):
        if self.pressed or self.finishing:
            return
        if self.timeline is not None:
            if self.timeline.playing() or self.timeline.elsewhere():
                return
            if not self.carrying:
                self._change_frame()
            if self.settling:
                return
        if not self.doc.tryBarrierLock():
            # An open transform changes the layer with nothing pressed on the canvas.
            self._follow()
            self.finishing = True
            self.frame.start(FRAME_MS)
            return
        self.doc.unlock()
        if self.tiles.refresh():
            self._recompose()
            self.changed.start()    # Krita recomposes groups in another thread

    def _history_changed(self, *_):
        if self.tiles is None or self.pressed or self.finishing:
            return          # the end of the stroke already takes care of the active layer
        self.changed.start()

    def _reread(self):
        """Krita announces when it starts undoing, not when it ends: reading earlier gives the old image."""
        if (self.pressed or self.finishing or (self.timeline is not None and self.timeline.playing())
                or not self.doc.tryBarrierLock()):
            return
        self.doc.unlock()
        self.changed.stop()
        self.tiles.touch()
        self.tiles.refresh()
        self._recompose()

    # ------------------------------------------------------------- canvas events
    def eventFilter(self, obj, event):
        if obj is not self.canvas:
            return False
        t = event.type()
        if t in MOVE:
            self._moved(event_pos(event))
        elif t == T.Paint:
            if self.painting:
                return False
            self._view_moved()
            if self.steering:
                self._steer()       # together with the tool's box
            if self.overlay is not None:
                self.overlay.update(event.region())     # Krita redraws the cursor or the selection
                return False
            self.painting = True
            try:
                QApplication.sendEvent(obj, event)      # its own part first
                if self.sample and event.rect().contains(obj.rect()):
                    self.sample = False     # now: later the outside will already be painted there
                    self._sample_border()
                self._paint_outside(event.rect())
            finally:
                self.painting = False
            return True
        elif t in PRESS:
            # The pen also generates mouse events: only the first press counts.
            if not self.pressed and event.button() == Qt.MouseButton.LeftButton:
                self._begin(event_pos(event))
        elif t in RELEASE:
            if self.pressed and event.button() == Qt.MouseButton.LeftButton:
                self._end()
        elif t == T.Resize:
            if self.overlay is not None:
                self.overlay.setGeometry(self.canvas.rect())
            self._want_tiles()
        elif t == T.Leave:
            self._show_cursor(None)
        return False

    def _moved(self, pos):
        if self.pressed and not self.carrying:
            self._extend_path(self.inverse.map(QPointF(pos)))
        self._show_cursor(QPointF(pos))

    def _show_cursor(self, pos):
        old, self.cursor = self.cursor, pos
        for c in (old, pos):
            if c is not None:
                self._refresh(self._cursor_box(c).intersected(self.canvas.rect()))

    def _cursor_box(self, c):
        r = self.view.brushSize() * self.scale * 0.75 + 24      # the tip may not be round
        return QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r).toAlignedRect()

    # ------------------------------------------------------------- the live stroke
    def _begin(self, pos):
        before = [n.uid for n in self.active] if self.finishing else None
        if self.carrying:           # the transform is still open, or the last move is yet to be merged
            self.pressed, self.finishing = True, False
            self.hollow_from = perf_counter()
            return
        if self.settling:           # painting right after changing frame: make sure it is read
            end = perf_counter() + BUDGET_BEGIN
            while self.settling and not self.tiles.waits() and perf_counter() < end:
                self._load_some()
            self.settling = False
        self.pressed = True
        self.finishing = False
        self._follow()
        if [n.uid for n in self.active] != before:
            self.path.clear()       # otherwise the previous stroke still has to finish showing
        self.sweep.clear()
        self.last = None
        self._extend_path(self.inverse.map(QPointF(pos)))
        self.frame.start(FRAME_MS)

    def _follow(self):
        """The layers the tool may be changing: the active one and those selected with it."""
        self._steer()
        self.tiles.refresh()
        nodes = [self.doc.activeNode()]
        if hasattr(self.view, "selectedNodes"):
            nodes += self.view.selectedNodes()
        found = {}
        for node in nodes:
            top = self.tiles.find(node)
            for layer in top.walk() if top is not None else ():
                if layer.type == "paintlayer":
                    found[layer.uid] = layer
        self.active = list(found.values())
        tool = next((b.objectName() for b in self.carriers if b.isChecked()), None)
        self.carrying = bool(self.active and tool)
        if self.carrying:
            # At some zoom levels the tool shows a reduced copy, unless that was turned off.
            self.reduced = (self.watch.wanted() > 0 and
                            self.app.readSetting(tool, "forceLodMode", "true") != "false")
            self.loaded, self.carried_at = False, perf_counter()
            self.silent_since, self.carried_seen = self.carried_at, None
            self.hollows, self.hollow_from, self.held = tool.endswith("Transform"), self.carried_at, None
            picked = self.doc.selection() if tool.endswith("Move") else None
            self.lifting = QSize(picked.width(), picked.height()) if picked is not None else None

    def _end(self):
        self.pressed = False
        self.finishing = True       # Krita still has to finish merging the stroke

    def _extend_path(self, point):
        """Notes the tiles touched by the new segment, without gaps even if the cursor is fast."""
        now = perf_counter()
        start, self.last = self.last or point, point
        m = self.view.brushSize() * 0.75 + 8
        move = point - start
        steps = max(1, math.ceil(math.hypot(move.x(), move.y()) / max(m, 48)))
        for i in range(steps):
            a, b = start + move * (i / steps), start + move * ((i + 1) / steps)
            box = QRectF(a, b).normalized().adjusted(-m, -m, m, m).toAlignedRect()
            for key in self._outside_in(box):
                part = box.intersected(tile_rect(key))
                seen = self.path.get(key)
                if seen is None:
                    self.path[key] = [part, now, 0.0]
                else:
                    seen[0], seen[1] = seen[0].united(part), now

    def _live_tick(self):
        start = perf_counter()
        if self.finishing:
            if self.doc.tryBarrierLock():
                self.doc.unlock()
                self._finish()
                return
        self._steer()
        if self.carrying:
            if (start - self.silent_since > SILENCE and not self.watch.halfway()
                    and self.carried_seen != self._carried_signature()):
                self._read_carried()
            return
        if self.active and self.tiles.reader is not None:
            self._read_path(start)
            self._read_sweep()
        cost = perf_counter() - start
        self.stats.append(cost)
        # If reading is expensive (huge brush, zoomed out), leave room between reads.
        self.frame.setInterval(max(FRAME_MS, int(cost * 1600)))

    def _image_updated(self):
        """Krita has just refreshed and is about to paint: read now, so the outside comes out with it."""
        if self.carrying:
            self.silent_since = perf_counter()
            if self.watch.reducing() and not self.lifting:
                self.reduced = True
            if perf_counter() - self.carried_at > BURST_MS / 1000:
                self._read_carried()
            self.carry.start(BURST_MS)  # and again when the burst ends, in case it was read too early

        elif self.tiles.warped:
            self._steer()
            if (self.tiles.steered is None and self.timeline is not None and not self.watch.reducing()
                    and not self.timeline.playing() and not self.timeline.elsewhere() and self.tiles.refresh()):
                self.settling = self.warping = True     # shown whole at once, not tile by tile
                self._recompose()
                self._refresh()

    def _steer(self):
        """While a transform mask is being moved, follows it through the tool.

        With the reduced preview the mask does not change until it is applied, and meanwhile it may answer
        for another frame or another scale: it only counts if it reports somewhere the tool has already
        been, and then it is exactly what is shown inside."""
        open_ = (self.helm is not None and not self.carrying and self.tiles.placed
                 and any(b.isChecked() and b.objectName().endswith("Transform") for b in self.carriers))
        if open_ and self.doc.tryBarrierLock():
            self.doc.unlock()
            open_ = False
        if open_ and self.steering is None:
            # Only at the start: Krita 5.3 handles other things before telling the active layer.
            node = self.doc.activeNode()
            name = node.uniqueId().toString() if node is not None else None
            if name not in self.tiles.placed:
                self.steering = False       # something else is being transformed
            elif self.steering is None:
                reduced = self.app.readSetting("KisToolTransform", "forceLodMode", "true") != "false"
                self.steering = Steering(node, name, self.tiles.placed[name], not reduced)
        elif not open_:
            self.steering = None
        if not self.steering:
            self._steer_to(None)
            return
        s, place = self.steering, self.helm.matrix()
        if not s.ready:
            # Until it loads the mask, the tool still reports the previous one.
            s.ready = place is not None and same_place(place, s.start)
            self._steer_to(None if s.by_mask else (s.name, s.start))
            return
        if place is None:
            return
        if not s.past or not same_place(place, s.past[-1]):
            s.past.append(place)
        kept = self.tiles.place_kept(s.node)
        if (s.by_mask or not same_place(kept, s.start)) and any(same_place(kept, p) for p in s.past):
            s.by_mask, place = True, kept
        if place is kept or not s.by_mask:
            self._steer_to((s.name, place))

    def _steer_to(self, steered):
        if steered != self.tiles.steered:
            if self.tiles.steer(steered):
                self.settling = self.warping = True     # shown whole at once, not tile by tile
                self._recompose()
                self._refresh()

    def _carried_signature(self):
        return [self.tiles.reader.signature(n.node, self.tiles.carried.get(n.uid, self.reduced))
                for n in self.active]

    def _read_carried(self):
        if not self.carrying:
            return
        start = perf_counter()
        reader, reduced = self.tiles.reader, self.reduced
        fresh = None
        if not self.watch.halfway():
            if reduced and self.lifting:
                reduced = not any(reader.lifts_whole(n.node, self.lifting, self.watch.wanted())
                                  for n in self.active)
            if set(self.tiles.carried.values()) != {reduced}:
                self.tiles.carry(self.active, reduced)
            outs = {k: self.composites[k][1] for k in self._outside() if k in self.composites}
            seen = self._carried_signature()
            fresh = self.tiles.read_carried(self.active, outs)
        if fresh is None or self.watch.halfway():     # halfway through a step: what was read is no good
            self.carry.start(RETRY_MS)
            return
        if self._is_hollow(fresh, start):
            self.carry.start(BURST_MS)
            return
        self.carried_seen = seen
        area = QRegion()
        for key in self.tiles.update_carried(fresh, outs):
            r = self.transform.mapRect(QRectF(tile_rect(key))).toAlignedRect()
            area += r.adjusted(-HANDLES, -HANDLES, HANDLES, HANDLES)
        if not area.isEmpty():
            self._refresh(area.united(self.carried_area))
            self.carried_area = area
        self.carried_at = perf_counter()
        self.stats.append(self.carried_at - start)

    def _is_hollow(self, fresh, now):
        """When a transform starts, and sometimes when it ends, the layer spends a moment without the
        transformed part; Krita never gets to show that inside. If something is merely missing, wait for
        another read: a gap stays the same, while what is being transformed keeps changing."""
        if not self.hollows:
            return False
        if self.held is not None:
            held, since = self.held
            if all(img == held.get(where) for where, img in fresh.items()):
                return now - since < HOLLOW
            self.held = None
            return False
        if (not self.pressed or now - self.hollow_from < HOLLOW) and self.tiles.only_loses(fresh):
            self.held = fresh, now
            return True
        return False

    def _read_path(self, now):
        """Krita paints in another thread and may be far behind the cursor: each area of the path is
        reread until it stops changing. Those changing right now go first."""
        for key in [k for k, (_, passed, changed) in self.path.items()
                    if now - max(passed, changed) > (SETTLED if changed >= passed else UNTOUCHED)]:
            del self.path[key]
        for key in sorted(self.path, key=lambda k: now - self.path[k][2] > 0.1):
            entry = self.path.pop(key)
            self.path[key] = entry      # to the end: next time starts with the ones there was no time for
            changing = now - entry[2] < 0.1
            if self._live_read(key, entry[0]):
                entry[2] = perf_counter()
            if perf_counter() - now > (BUDGET_MOVING if changing else BUDGET_LIVE):
                break

    def _outside_in(self, box):
        seen, image = self._visible().intersected(box), self.doc.bounds()
        if seen.isEmpty():
            return []
        return [k for k in tiles_in(seen, self.lod) if not image.contains(tile_rect(k))]

    def _read_sweep(self):
        """Slow sweep of everything visible: symmetries, scatter, stabiliser, other tools."""
        if not self.sweep:
            self.sweep.extend(self._outside())
        end = perf_counter() + BUDGET_DRAWING
        while self.sweep:
            key = self.sweep.popleft()
            if self._live_read(key, tile_rect(key).intersected(self._visible())):
                self._follow_change(key)
            if perf_counter() > end:
                break

    def _follow_change(self, key):
        """Something changes here far from the cursor: this tile and its neighbours are watched closely."""
        now, side = perf_counter(), tile_rect(key).width()
        around = tile_rect(key).adjusted(-side, -side, side, side)
        for k in self._outside_in(around):
            area = tile_rect(k).intersected(self._visible())
            seen = self.path.get(k)
            self.path[k] = [area if seen is None else area.united(seen[0]), now, now]

    def _live_read(self, key, rect):
        have = self.composites.get(key)
        if have is None or rect.isEmpty():
            return False
        done = self.tiles.update_live(self.active, key, rect, have[1])
        if done is not None:
            self._update_doc_rect(done)
        return done is not None

    def _finish(self):
        """The stroke is in the layer now: it is reread from there, while still showing what was there."""
        self.finishing = False
        self.frame.stop()
        self.steering = self.tiles.steered = None
        if self.carrying:
            self.carrying = False
            self.tiles.carry([], False)
            if self.loaded:
                self.tiles.touch()
        # The whole path at once: in pieces, the tiles would be seen popping in.
        if self.active and self.tiles.reader is not None:
            for key, entry in self.path.items():
                self._live_read(key, entry[0])
        self.path.clear()
        for content in [n.content for n in self.active] or [None]:
            self.tiles.touch(content)
        self.active = []
        self.tiles.refresh()
        self._recompose()

    # ------------------------------------------------------------- drawing
    def _paint_stand_in(self, p, key):
        """Tile not loaded yet: meanwhile the one from another zoom level is shown, if there is one."""
        area = tile_rect(key)
        for lod in range(key[0] + 1, MAX_LOD + 1):
            have = self.composites.get(next(tiles_in(area, lod)))
            if have is not None:
                big, s = tile_rect(next(tiles_in(area, lod))), 1 << lod
                p.drawImage(QRectF(area), have[1],
                            QRectF((area.x() - big.x()) / s, (area.y() - big.y()) / s,
                                   area.width() / s, area.height() / s))
                return
        if key[0]:
            for k in tiles_in(area, key[0] - 1):
                have = self.composites.get(k)
                if have is not None:
                    p.drawImage(QRectF(tile_rect(k)), have[1])

    def _paint_outside(self, dirty):
        """The outside, on the canvas Krita has just painted."""
        ratio = self.canvas.devicePixelRatioF()
        if ratio != round(ratio):
            dirty = self.canvas.rect()      # in that case Krita repaints all of it too
        frame = self.transform.map(QPolygonF(QRectF(self.doc.bounds())))
        pixels = QTransform.fromScale(ratio, ratio).map(frame)
        if self.transform.m12():
            hole = QRegion(pixels.toPolygon())
        else:
            b = pixels.boundingRect()
            x, y = round(b.x()), round(b.y())
            hole = QRegion(x, y, round(b.x() + b.width()) - x, round(b.y() + b.height()) - y)
        whole = QRectF(dirty.x() * ratio, dirty.y() * ratio, dirty.width() * ratio, dirty.height() * ratio)
        outside = QRegion(whole.toAlignedRect()).subtracted(hole)
        if not outside.isEmpty():
            parts = outside.rects() if hasattr(outside, "rects") else list(outside)

            def draw(p, rect):
                self._paint_tiles(p, rect)
                self._paint_frame(p, frame)

            self.decorations.paint(dirty, parts, draw)

    def _paint_frame(self, p, frame):
        """The line around the image: of its two pixels only the outer one is visible."""
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(98, 98, 98), 2.0))
        p.drawPolygon(frame)

    def paint(self, p, dirty):
        """The same, in the fallback window."""
        if self.transform is None:
            return
        frame = self.transform.map(QPolygonF(QRectF(self.doc.bounds())))
        outside = QPainterPath()
        outside.addRect(QRectF(self.overlay.rect()))
        hole = QPainterPath()
        hole.addPolygon(frame)
        hole.closeSubpath()
        p.setClipRect(dirty)
        p.setClipPath(outside.subtracted(hole), Qt.ClipOperation.IntersectClip)
        self._paint_tiles(p, dirty)
        self._paint_frame(p, frame)
        if self.cursor is not None:
            self._paint_cursor(p)

    def _paint_tiles(self, p, dirty):
        p.fillRect(dirty, self.border)
        p.save()
        p.setTransform(self.transform, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, not self.moving and self.scale < 2)
        seen = self.inverse.mapRect(QRectF(dirty)).toAlignedRect()
        keys = list(tiles_in(seen, self.lod))
        time = self._time_shown()
        if time is not None:
            images = self._film(time, keys)
        else:
            images = {k: self.composites[k][1] for k in keys if k in self.composites}
        if self.transform.m12():
            # When rotated, some pixels show between tiles: a slightly larger pass goes underneath.
            e = 1.5 / self.scale
            for key in keys:
                if images.get(key) is not None:
                    p.drawImage(QRectF(tile_rect(key)).adjusted(-e, -e, e, e), images[key])
        for key in keys:
            if images.get(key) is not None:
                p.drawImage(QRectF(tile_rect(key)), images[key])
            elif time is None:
                self._paint_stand_in(p, key)
        p.restore()

    def _paint_cursor(self, p):
        """Fallback, if Krita cannot be asked to draw it: a circle the size of the brush."""
        r = self.view.brushSize() * self.scale / 2
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(127, 127, 127, 220), 1.0))
        p.drawEllipse(self.cursor, r, r)
