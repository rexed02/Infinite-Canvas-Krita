"""Document layers turned into tiles.

A tile is TILE x TILE pixels at a level of detail: at level n each pixel sums up 2^n of the document,
so zooming out costs no extra memory or drawing."""
import copy
import math

from krita import Krita

try:
    from PyQt5.QtCore import QPointF, QRect, QRectF, Qt
    from PyQt5.QtGui import QColor, QImage, QPainter, QRegion, QTransform
except ImportError:
    from PyQt6.QtCore import QPointF, QRect, QRectF, Qt
    from PyQt6.QtGui import QColor, QImage, QPainter, QRegion, QTransform

from .live import LiveReader

TILE = 256
MAX_LOD = 5
CHUNK = 256             # longest side (document px) of each read; larger pieces perform worse
STORED = 64             # Krita stores each layer in squares of this side
PAPER_REACH = 20000     # how far from the image to look for extended paper
RECYCLE_AFTER = 2000    # reads before releasing the helper node's memory
MAX_SOURCES = 400       # untransformed tiles kept for layers that carry a mask
MAX_FILM = 1200         # tiles kept from other frames (256 KB each)

PREMUL = QImage.Format.Format_ARGB32_Premultiplied
_CM = QPainter.CompositionMode
SOURCE, OVER, KEEP = (_CM.CompositionMode_Source, _CM.CompositionMode_SourceOver,
                      _CM.CompositionMode_DestinationIn)
MODES = {
    "normal": OVER, "erase": _CM.CompositionMode_DestinationOut,
    "behind": _CM.CompositionMode_DestinationOver, "multiply": _CM.CompositionMode_Multiply,
    "screen": _CM.CompositionMode_Screen, "overlay": _CM.CompositionMode_Overlay,
    "darken": _CM.CompositionMode_Darken, "lighten": _CM.CompositionMode_Lighten,
    "dodge": _CM.CompositionMode_ColorDodge, "burn": _CM.CompositionMode_ColorBurn,
    "hard_light": _CM.CompositionMode_HardLight, "soft_light_svg": _CM.CompositionMode_SoftLight,
    "soft_light": _CM.CompositionMode_SoftLight, "diff": _CM.CompositionMode_Difference,
    "exclusion": _CM.CompositionMode_Exclusion, "add": _CM.CompositionMode_Plus,
    "linear_dodge": _CM.CompositionMode_Plus,
}


def blank(w=TILE, h=TILE):
    img = QImage(w, h, PREMUL)
    img.fill(0)
    return img


def tile_rect(key):
    lod, tx, ty = key
    side = TILE << lod
    return QRect(tx * side, ty * side, side, side)


def tiles_in(rect, lod):
    side = TILE << lod
    for ty in range(rect.top() // side, rect.bottom() // side + 1):
        for tx in range(rect.left() // side, rect.right() // side + 1):
            yield lod, tx, ty


def aligned(rect, lod):
    """The smallest rect that contains this one and falls on whole pixels of that level."""
    s = 1 << lod
    x0, y0 = rect.left() // s * s, rect.top() // s * s
    x1, y1 = -(-(rect.right() + 1) // s) * s, -(-(rect.bottom() + 1) // s) * s
    return QRect(x0, y0, x1 - x0, y1 - y0)


def lod_for(scale):
    return min(MAX_LOD, max(0, int(math.floor(math.log2(1.0 / scale) + 1e-6)))) if scale < 1 else 0


def _to_image(data, w, h, depth="U8"):
    raw = bytes(data)
    if depth == "U8" and len(raw) == w * h * 4:
        return QImage(raw, w, h, w * 4, QImage.Format.Format_ARGB32).convertToFormat(PREMUL)
    if depth == "U16" and len(raw) == w * h * 8:
        return QImage(raw, w, h, w * 8, QImage.Format.Format_RGBA64).rgbSwapped().convertToFormat(PREMUL)
    return None


def _raw(c):
    """The colour as it is stored in a PREMUL image."""
    a = c.alpha()
    r, g, b = ((v * a + ((v * a) >> 8) + 128) >> 8 if a < 255 else v
               for v in (c.red(), c.green(), c.blue()))
    return a << 24 | r << 16 | g << 8 | b


def _mask(bits):
    """One-bit-per-pixel mask (1 = keep) to an image with that transparency."""
    bits.setColorTable([0x00000000, 0xFFFFFFFF])
    return bits.convertToFormat(PREMUL)


class Layer:
    """Snapshot of a layer: what is needed to compose it without asking Krita again."""

    def __init__(self, node):
        self.node = node
        self.uid = node.uniqueId().toString()
        self.content = self.uid     # what the layer shows: for an animated one, also which drawing
        self.drawings = None        # its animation, if any
        self.drawing = None         # the drawing on show
        self.fades = None           # the animation of its opacity
        self.skins = False          # whether it also shows the neighbouring drawings (onion skin)
        self.type = node.type()
        self.opacity = node.opacity() / 255.0
        self.mode = MODES.get(node.blendingMode(), OVER)
        self.inherit = node.inheritAlpha()
        self.bounds = node.bounds()
        self.depth = node.colorDepth()
        self.pixel = 0         # bytes per pixel, if it is not 8-bit RGBA
        self.children = []
        self.masks = []
        self.mask_drawings = []     # [animation, drawing on show] of each mask
        self.warps = []             # transform masks
        self.inner = 0              # how many of the others come before them
        self.curves = []            # the curves that move each one, if animated
        self.matrix = None          # what they all do together
        self.passthrough = False
        self.base = None       # paper colour: what the layer gives where nobody has painted
        self.paper = QRect()   # how far that paper is really stored
        self.extent = QRect()  # how far Krita adds the paper when copying the layer
        if self.type == "grouplayer":
            self.passthrough = node.passThroughMode()
        for child in node.childNodes():
            if not child.visible():
                continue
            if child.type() == "transparencymask":
                self.masks.append(child)
            elif child.type() == "transformmask" and self.type in ("paintlayer", "grouplayer"):
                self.warps.append(child)
                self.inner = len(self.masks)
            elif self.type == "grouplayer" and child.type().endswith("layer"):
                self.children.append(Layer(child))

    def signature(self):
        b = self.bounds
        return (self.content, self.place_of_matrix(), self.skins, self.opacity, self.mode, self.inherit, self.passthrough,
                (b.x(), b.y(), b.width(), b.height()) if self.type != "grouplayer" else None,
                tuple(m.uniqueId().toString() for m in self.masks),
                tuple(c.signature() for c in self.children))

    def place_of_matrix(self):
        m = self.matrix
        return m and (m.m11(), m.m12(), m.m13(), m.m21(), m.m22(), m.m23(), m.m31(), m.m32(), m.m33())

    def set_matrix(self, parts):
        whole = QTransform()
        for m in parts:
            whole = whole * m
        self.matrix = None if whole.isIdentity() else whole

    def leaves(self):
        """The layers painted one by one; a transformed group counts as a single one."""
        if self.type != "grouplayer" or self.warps:
            yield self
        else:
            for c in self.children:
                yield from c.leaves()

    def walk(self):
        yield self
        for c in self.children:
            yield from c.walk()


class Source:
    """Helper document in 8-bit sRGB where layers are copied to be read.

    When copying to its nodes, Krita itself converts the colour, whatever the depth or model of the
    user's document."""

    def __init__(self):
        self.doc = Krita.instance().createDocument(
            1, 1, "infinite_canvas", "RGBA", "U8", "sRGB-elle-V2-srgbtrc.icc", 72.0)
        self.reader = None
        try:
            self.reader = LiveReader(self.doc)
        except (OSError, LookupError, AttributeError, TypeError) as e:
            print("Infinite Canvas: no live view, strokes will show on release (%s)" % e)

    def close(self):
        self.reader = None
        self.doc.setModified(False)
        self.doc.close()


class LayerTiles:
    """Reads layers and composes them. The stroke in progress is already included in the active layer."""

    def __init__(self, doc, source):
        self.doc = doc
        self.helper = source.doc
        self.reader = source.reader
        self.reads = 0
        self.root = []
        self.signature = None
        self.images = {}       # (uid, tile) -> (version, image, or None if empty)
        self.epoch = 0         # goes up when anything may have changed
        self.versions = {}     # content -> times it has changed since then
        self.bases = {}        # (content, with onion skin) -> (bounds, base, paper, extent)
        self.timeline = None   # set from outside, if Krita lets the animation be queried
        self.reducing = lambda: False   # whether Krita is on the reduced copy now; also set from outside
        self.time = 0
        self.steered = None    # (transform mask, where the tool moving it is)
        self.placed = {}       # mask -> where it put its layer the last time it was checked
        self.animated = []     # layers with something that changes over time
        self.now = ()          # what they show in the document's frame
        self.frames = {}       # node -> (version, loose copy of one of its drawings)
        self.stamp = 0         # goes up when what was known about other frames is no longer valid
        self._forget_times()
        self.films = {}        # (tile, what is seen in it) -> image, for other frames
        self.passing = {}      # the same, once they no longer fit: only the latest
        self.sources = {}      # like images, untransformed, for layers with a mask
        self.warped = False    # whether any carries one
        self.drawn = {}        # like images, with the last drawing read from each animated layer
        self.stale = False
        self.carried = {}      # uid -> whether the reduced copy is read, for the layers being moved
        self.masks = {}        # (mask, tile) -> image, while that lasts

    # ------------------------------------------------------------- structure
    def refresh(self):
        """Looks at the layers again. True if something that affects the composition changed."""
        root = [Layer(n) for n in self.doc.rootNode().childNodes()
                if n.visible() and n.type().endswith("layer")]
        time = self.timeline.time() if self.timeline is not None else self.doc.currentTime()
        layers = [layer for top in root for layer in top.walk()]
        animated = [layer for layer in layers if self._find_animation(layer)]
        for layer in animated:
            self._set_time(layer, time)
        self.placed = {m.uniqueId().toString(): self._place(m, c, time) for layer in layers
                       for m, c in zip(layer.warps, layer.curves or [None] * len(layer.warps))}
        away = bool(animated) and self.away()
        for layer in layers:
            if away or layer.warps:
                layer.place = None      # they answer with another drawing's bounds, or already transformed
        signature = tuple(n.signature() for n in root)
        if signature == self.signature and time == self.time and not self.stale:
            return False
        old = {n.content: n.place for top in self.root for n in top.walk()}
        if time != self.time:
            # Krita composes these, and they may depend on others that are animated.
            for layer in layers:
                if layer.skins:
                    self.bases.pop((layer.content, True), None)
                elif layer.type not in ("paintlayer", "grouplayer"):
                    self.touch(layer.content)
        for layer in layers:
            if layer.type == "paintlayer":
                before = old.get(layer.content)
                if layer.place is None:
                    layer.place = before
                elif before is not None and before != layer.place:
                    self.touch(layer.content)
                self._measure(layer)
                if (layer.depth, layer.node.colorModel()) != ("U8", "RGBA"):
                    layer.pixel = len(bytes(layer.node.pixelData(0, 0, 1, 1)))
        self.root, self.signature, self.stale, self.time = root, signature, False, time
        self.animated, self.warped = animated, any(layer.warps for layer in layers)
        self._forget_times()
        self.now = self.moment(time)
        return True

    def touch(self, content=None):
        """The content of a layer (or all) may have changed: it is reread while still being shown."""
        self.stale = True
        if content is None:
            self.epoch += 1
            for kept in (self.versions, self.bases, self.films, self.passing, self.drawn, self.sources):
                kept.clear()
        else:
            self.versions[content] = self.versions.get(content, 0) + 1
            self.bases.pop((content, False), None)
            self.bases.pop((content, True), None)
        self._forget_times()

    def _version(self, layer):
        """Changes when the layer's tiles have to be made again."""
        return layer.place_of_matrix(), self._source_version(layer)

    def _source_version(self, layer):
        """The same, leaving out where its transform masks put it."""
        inside = tuple((c.opacity, c.mode, c.inherit, self._version(c)) for c in layer.children)
        return (layer.content, self.time if layer.skins else None, self.epoch,
                self.versions.get(layer.content, 0), inside)

    def _measure(self, layer):
        """How far the painted content and the paper reach."""
        name = layer.content, layer.skins
        if name not in self.bases:
            if layer.drawing is not None and not layer.skins:
                layer.bounds = self._node(layer).bounds() if layer.drawing >= 0 else QRect()
            elif layer.warps and self.reader is not None:
                stored = self.reader.stored(layer.node)
                if stored is not None:
                    layer.bounds = QRect()
                    for r in stored:
                        layer.bounds = layer.bounds.united(r)
            base = self._base(layer)
            self.bases[name] = (layer.bounds, base) + (self._paper(layer) if base
                                                       else (QRect(), QRect()))
        layer.bounds, layer.base, layer.paper, layer.extent = self.bases[name]

    # ------------------------------------------------------------- animation
    def _find_animation(self, layer):
        layer.place = layer.bounds
        if layer.warps:
            layer.set_matrix(self._place(m) for m in layer.warps)
        if self.timeline is None:
            return False
        layer.curves = [self.timeline.curves(m) for m in layer.warps]
        layer.fades = self.timeline.fades(layer.node)
        if layer.type != "grouplayer":
            layer.mask_drawings = [[self.timeline.drawings(m), None] for m in layer.masks]
        if layer.type == "paintlayer":
            layer.drawings = self.timeline.drawings(layer.node)
            layer.skins = bool(layer.drawings and self.timeline.skins(layer.drawings))
        return bool(layer.fades or layer.drawings or any(layer.curves)
                    or any(d for d, _ in layer.mask_drawings))

    def _set_time(self, layer, time):
        at = self.timeline.drawing_at
        if layer.fades:
            layer.opacity = self.timeline.opacity(layer.fades, time)
        if any(layer.curves):
            layer.set_matrix(self._place(m, c, time) for c, m in zip(layer.curves, layer.warps))
        if layer.drawings:
            layer.drawing = at(layer.drawings, time)
        layer.mask_drawings = [[d, at(d, time) if d else None] for d, _ in layer.mask_drawings]
        if layer.drawings or any(d for d, _ in layer.mask_drawings):
            layer.content = (layer.uid, layer.drawing) + tuple(k for _, k in layer.mask_drawings)

    def _place(self, mask, curves=None, time=0):
        """What a transform mask does at that moment."""
        if self.steered is not None:
            name = mask.uniqueId().toString()
            if name == self.steered[0]:
                return self.steered[1]
            if name in self.placed:
                return self.placed[name]        # with the tool open they cannot be trusted
        return self.timeline.matrix(curves, time) if curves else mask.finalAffineTransform()

    def steer(self, steered):
        """Puts a mask where the tool is, without asking about the layers again. True if anything
        changes."""
        self.steered = steered
        if steered is None:
            return self.refresh()
        for top in self.root:
            for layer in top.walk():
                if layer.warps:
                    layer.set_matrix(self._place(m) for m in layer.warps)
        self._forget_times()
        before, self.signature = self.signature, tuple(n.signature() for n in self.root)
        self.now = self.moment(self.time)
        return self.signature != before

    def place_kept(self, mask):
        """The same according to Krita, leaving out where the tool is."""
        curves = self.timeline.curves(mask) if self.timeline is not None else None
        return self.timeline.matrix(curves, self.timeline.time()) if curves else mask.finalAffineTransform()

    def away(self):
        """True if the layers are now answering with what they hold in another frame."""
        return self.timeline is not None and self.doc.currentTime() != self.timeline.time()

    def waits(self):
        """True if some layer can only be read with the image on its own frame, and it is not there."""
        return bool(self.animated) and self.away() and any(
            n.skins or n.type not in ("paintlayer", "grouplayer") for top in self.root for n in top.walk())

    def _forget_times(self):
        self.stamp += 1
        self.moments = {}      # frame -> what the animated layers show in it
        self.trees = {}        # frame -> (the layers in it, {tile: what is seen in it})

    def moment(self, time):
        """What tells one frame from another: if it is equal, they look the same."""
        if time not in self.moments:
            found = []
            for layer in self.animated:
                layer = copy.copy(layer)
                self._set_time(layer, time)
                found.append((layer.content, layer.opacity, layer.place_of_matrix()))
            self.moments[time] = tuple(found)
        return self.moments[time]

    def _tree(self, time):
        if time not in self.trees:
            animated = {layer.uid for layer in self.animated}

            def at(layer):
                layer = copy.copy(layer)
                layer.children = [at(c) for c in layer.children]
                if layer.uid in animated:
                    self._set_time(layer, time)
                    layer.skins = False         # not shown during playback
                    if layer.type == "paintlayer" and layer.drawings:
                        self._measure(layer)
                return layer

            self.trees[time] = [at(layer) for layer in self.root], {}
        return self.trees[time]

    def _node(self, layer, mask=None):
        """Where the layer (or one of its masks) is read from: if animated, a copy of the drawing."""
        node, drawings, key = layer.node, layer.drawings, layer.drawing
        if mask is not None:
            node, (drawings, key) = layer.masks[mask], layer.mask_drawings[mask]
        if not drawings or key < 0 or layer.skins:
            return node
        name, version = (layer.uid, mask), self._source_version(layer)
        have = self.frames.get(name)
        if have is None or have[0] != version:
            have = version, have[1] if have else self.helper.createNode("infinite_canvas_frame", "paintlayer")
            self.timeline.copy(drawings, key, have[1])
            self.frames[name] = have
        return have[1]

    def _seen(self, layers, key):
        """What is seen in that tile, without drawing it: empty if there is nothing."""
        found, area = [], tile_rect(key)
        for layer in layers:
            look = layer.opacity, layer.mode, layer.inherit, layer.passthrough
            if layer.type == "grouplayer" and not layer.warps:
                inside = self._seen(layer.children, key)
                if inside:
                    found.append((look, inside))
            elif area.intersects(self._reach(layer)):
                found.append((look, self._version(layer)))
        return tuple(found)

    def _source_reach(self, layer):
        """How far the layer's content reaches, before transforming it."""
        if layer.type != "grouplayer":
            return layer.bounds.united(layer.paper)
        whole = QRect()
        for child in layer.children:
            whole = whole.united(self._reach(child))
        return whole

    def _reach(self, layer):
        r = self._source_reach(layer)
        if layer.matrix is None or r.isEmpty():
            return r
        return layer.matrix.mapRect(QRectF(r)).toAlignedRect().adjusted(-1, -1, 1, 1)

    def film(self, time, key):
        """Generator: the tile as seen in another frame, or None if empty. Those that do not change
        from one frame to another are the same one."""
        tree, names = self._tree(time)
        if key not in names:
            names[key] = self._seen(tree, key)
        name = key, names[key]
        if not name[1]:
            return None
        have = self.films.get(name) or self.passing.get(name)
        if have is not None:
            return have
        images = {}
        for top in tree:
            for layer in top.leaves():
                images[(layer.uid, key)] = yield from self._load_film(layer, key)
        out = blank()
        self._paint(out, key, tree, QRectF(0, 0, TILE, TILE), images)
        if not self.full():
            self.films[name] = out
        else:
            if len(self.passing) > MAX_FILM // 8:
                self.passing.clear()
            self.passing[name] = out
        return out

    def _load_film(self, layer, key):
        where, version = (layer.uid, key), self._version(layer)
        for kept in (self.images, self.drawn):
            have = kept.get(where)
            if have is not None and have[0] == version:
                return have
        kept = self.drawn if layer.content != layer.uid or layer.warps else self.images
        kept[where] = version, (yield from self._fetch(layer, key))
        return kept[where]

    def full(self):
        return len(self.films) >= MAX_FILM

    def find(self, node):
        uid = node.uniqueId().toString() if node is not None else None
        for top in self.root:
            for layer in top.walk():
                if layer.uid == uid:
                    return layer
        return None

    def _base(self, layer):
        """Colour of a pixel nobody has painted. None if transparent, which is the usual case."""
        b, node = layer.bounds, self._node(layer)
        data = node.pixelData(b.right() + 9001, b.bottom() + 9001, 1, 1)
        img = self._convert(node, data, 1, 1) if any(bytes(data)) else None
        c = img.pixelColor(0, 0) if img is not None else QColor(0, 0, 0, 0)
        return c if c.alpha() else None

    def _paper(self, layer):
        """(How far the paper is really extended, how far the layer has anything stored).

        Krita leaves it out of the layer's bounds, and it also stores the paper around each stroke in
        64 px squares. It only counts if it fills a whole side of the image: otherwise a white square
        would show around what was painted."""
        d = self.doc.bounds()
        stored = self.reader.stored(self._node(layer)) if self.reader is not None else None
        if stored is None:
            return d, d.united(layer.bounds)
        extent = QRect(d)
        for r in stored:
            extent = extent.united(r)
        step = STORED

        def filled(x, y, w, h):
            cell = QRect(x, y, w, h)
            parts = [cell.intersected(r) for r in stored if cell.intersects(r)]
            return sum(q.width() * q.height() for q in parts) >= 0.9 * w * h

        def reach(edge, way, line):
            """Last filled position, going outwards square by square."""
            cell, last = edge // step + way, edge
            while abs(cell * step - edge) < PAPER_REACH and filled(*line(cell * step + step // 2)):
                last = cell * step if way < 0 else cell * step + step - 1
                cell += way
            return last

        across, down = (lambda x: (x, d.top(), 1, d.height())), (lambda y: (d.left(), y, d.width(), 1))
        left, right = reach(d.left(), -1, across), reach(d.right(), 1, across)
        top, bottom = reach(d.top(), -1, down), reach(d.bottom(), 1, down)
        return QRect(left, top, right - left + 1, bottom - top + 1), extent

    def _convert(self, node, data, w, h):
        """Pixels in the node's colour model, to an image."""
        if self.reader is None or (node.colorModel(), node.colorDepth()) == ("RGBA", "U8"):
            return _to_image(data, w, h, node.colorDepth())
        sample = self.helper.createNode("infinite_canvas_sample", "paintlayer")
        sample.setColorSpace(node.colorModel(), node.colorDepth(), node.colorProfile())
        sample.setPixelData(data, 0, 0, w, h)
        return _to_image(self.reader.read(sample, 0, 0, w, h).pixelData(0, 0, w, h), w, h)

    def _read_paint(self, layer, node, x, y, w, h):
        if self.reader is None:
            img = _to_image(node.pixelData(x, y, w, h), w, h, layer.depth)
        else:
            self.reads += 1
            if self.reads >= RECYCLE_AFTER:
                self.reads = 0
                self.reader.reset()
            img = _to_image(self.reader.read(node, x, y, w, h).pixelData(x, y, w, h), w, h)
        rect = QRect(x, y, w, h)
        if layer.base is None or img is None or layer.paper.contains(rect):
            return img
        out = img.copy()
        if not layer.extent.contains(rect):
            # Further out the copy brings the stroke alone; on release it will be blended with the paper.
            p = QPainter(out)
            p.setClipRegion(QRegion(QRect(0, 0, w, h)).subtracted(QRegion(layer.extent.translated(-x, -y))))
            p.setCompositionMode(MODES["behind"])
            p.fillRect(0, 0, w, h, layer.base)
            p.end()
        return self._without_paper(out, img, layer.base, layer.paper.intersected(rect).translated(-x, -y))

    @staticmethod
    def _without_paper(out, img, base, real):
        """Makes the paper colour transparent in out, except in real, where img's content goes."""
        keep = _mask(out.createMaskFromColor(_raw(base), Qt.MaskMode.MaskOutColor))
        p = QPainter(out)
        p.setCompositionMode(KEEP)
        p.drawImage(0, 0, keep)
        if not real.isEmpty():
            p.setCompositionMode(SOURCE)
            p.drawImage(real.topLeft(), img, real)
        p.end()
        return out

    def prune(self, keep):
        for name in ("images", "drawn"):
            setattr(self, name, {k: v for k, v in getattr(self, name).items() if k[1] in keep})
        self.films = {k: v for k, v in self.films.items() if k[0] in keep}

    # ------------------------------------------------------------- reading
    def _read_rect(self, layer, r, live):
        """With live the layer itself is read, including the stroke in progress. If the layer is
        transformed, only the masks that come before are applied."""
        x, y, w, h = r.x(), r.y(), r.width(), r.height()
        if layer.type == "paintlayer":
            img = self._read_paint(layer, layer.node if live else self._node(layer), x, y, w, h)
        else:
            img = _to_image(layer.node.projectionPixelData(x, y, w, h), w, h, layer.depth)
        for i, mask in enumerate(layer.masks):
            if img is None or (layer.warps and i >= layer.inner):
                break
            raw = bytes((mask if live or not layer.mask_drawings else self._node(layer, i))
                        .pixelData(x, y, w, h))
            if len(raw) == w * h:
                p = QPainter(img)
                p.setCompositionMode(KEEP)
                p.drawImage(0, 0, QImage(raw, w, h, w, QImage.Format.Format_Alpha8))
                p.end()
        return img

    def _read_into(self, layer, key, rect, img, live=False):
        """Puts in img (tile key) what the layer has in rect. Yields after each piece."""
        lod = key[0]
        origin = tile_rect(key).topLeft()
        for cy in range(rect.top(), rect.bottom() + 1, CHUNK):
            for cx in range(rect.left(), rect.right() + 1, CHUNK):
                part = QRect(cx, cy, CHUNK, CHUNK).intersected(rect)
                src = self._read_rect(layer, part, live)
                if src is None:
                    continue
                if lod:
                    src = src.scaled(part.width() >> lod, part.height() >> lod,
                                     Qt.AspectRatioMode.IgnoreAspectRatio,
                                     Qt.TransformationMode.SmoothTransformation)
                p = QPainter(img)
                p.setCompositionMode(SOURCE)
                p.drawImage((cx - origin.x()) >> lod, (cy - origin.y()) >> lod, src)
                p.end()
                yield

    def _load(self, layer, key):
        """Makes sure the layer's tile is up to date."""
        version = self._version(layer)
        have = self.images.get((layer.uid, key))
        if have is not None and have[0] == version:
            return
        if layer.uid in self.carried:
            try:
                img = self._read_carried(layer, key, self.reader.planes(layer.node, self.carried[layer.uid]))
            finally:
                self.reader.release(layer.node)
            self.images[(layer.uid, key)] = (version, img)
            return
        self.images[(layer.uid, key)] = (version, (yield from self._fetch(layer, key)))

    def _fetch(self, layer, key, live=False):
        if not layer.warps:
            return (yield from self._whole(layer, key))

        def source(k):
            where, version = (layer.uid, k), self._source_version(layer)
            have = self.sources.get(where)
            if live or have is None or have[0] != version:
                have = version, (yield from self._plain(layer, k, True) if live else self._whole(layer, k))
                if live:
                    return have[1]
                if len(self.sources) >= MAX_SOURCES:
                    self.sources.clear()
                self.sources[where] = have
            return have[1]

        if layer.matrix is None:
            img = yield from source(key)
        else:
            img = yield from self._warp(layer, key, source, live)
        for i in range(layer.inner, len(layer.masks)) if img is not None and layer.type == "paintlayer" else ():
            r = tile_rect(key)
            raw = bytes(self._node(layer, i).pixelData(r.x(), r.y(), r.width(), r.height()))
            img = img.copy()
            p = QPainter(img)
            p.setCompositionMode(KEEP)
            p.drawImage(QRectF(0, 0, TILE, TILE),
                        QImage(raw, r.width(), r.height(), r.width(), QImage.Format.Format_Alpha8))
            p.end()
        return img

    def _warp(self, layer, key, source, live=False):
        """The tile of a transformed layer. source provides the untransformed tiles."""
        back, ok = layer.matrix.inverted()
        if not ok:
            return None
        area, lod = tile_rect(key), key[0]
        size = math.sqrt(abs(layer.matrix.determinant())) or 1.0
        lod_from = min(MAX_LOD, max(0, int(math.floor(lod - math.log2(size) + 1e-6))))
        m = 2 << lod_from
        need = back.mapRect(QRectF(area)).toAlignedRect().adjusted(-m, -m, m, m)
        if not live:            # the stroke in progress does not count in the layer's extent yet
            need = need.intersected(self._source_reach(layer))
        if need.isEmpty():
            return None
        need = aligned(need, lod_from)
        # All on one sheet: drawn tile by tile, the seams would show.
        sheet, empty = blank(need.width() >> lod_from, need.height() >> lod_from), True
        for k in tiles_in(need, lod_from):
            img = yield from source(k)
            if img is not None:
                empty = False
                r = tile_rect(k)
                p = QPainter(sheet)
                p.setCompositionMode(SOURCE)
                p.drawImage((r.x() - need.x()) >> lod_from, (r.y() - need.y()) >> lod_from, img)
                p.end()
        if empty:
            return None
        out = blank()
        p = QPainter(out)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.setTransform(layer.matrix * QTransform.fromTranslate(-area.x(), -area.y())
                       * QTransform.fromScale(1 / (1 << lod), 1 / (1 << lod)))
        p.drawImage(QRectF(need), sheet)
        p.end()
        return out

    def _whole(self, layer, key):
        """Like _plain, discarding what is read while layers answer with the reduced copy."""
        while True:
            while self.reducing():
                yield
            img = yield from self._plain(layer, key)
            if not self.reducing():
                return img

    def _plain(self, layer, key, live=False):
        """The tile as the layer has it, untransformed."""
        if layer.type == "grouplayer":
            images = {}
            for child in layer.children:
                for leaf in child.leaves():
                    images[(leaf.uid, key)] = yield from self._load_film(leaf, key)
            out = blank()
            self._paint(out, key, layer.children, QRectF(0, 0, TILE, TILE), images)
            return out
        if layer.drawing is not None and layer.drawing < 0:
            return None
        area = tile_rect(key)
        rect = area if live else area.intersected(layer.bounds.united(layer.paper))
        img = None if rect.isEmpty() else blank()
        if not rect.isEmpty():
            yield from self._read_into(layer, key, aligned(rect, key[0]).intersected(area), img, live)
        return img

    def build(self, key):
        """Generator: composes the whole tile; the result is the return value."""
        for top in self.root:
            for layer in top.leaves():
                yield from self._load(layer, key)
        out = blank()
        self._paint(out, key, self.root, QRectF(0, 0, TILE, TILE))
        return out

    def update_live(self, layers, key, rect, out):
        """Rereads only rect from the layers that are changing and, if it changed, recomposes it in out.

        Returns the recomposed rect, or None if everything stays the same."""
        area, lod = tile_rect(key), key[0]
        rect = aligned(rect.intersected(area), lod)
        local = QRect((rect.x() - area.x()) >> lod, (rect.y() - area.y()) >> lod,
                      rect.width() >> lod, rect.height() >> lod)
        changed = False
        for layer in layers:
            have = self.images.get((layer.uid, key))
            if have is None:
                continue
            version, img = have
            if img is None:
                img = blank()
                self.images[(layer.uid, key)] = (version, img)
            if layer.warps:
                # The stroke ends up somewhere else: the whole tile is redone.
                fresh = self._run(self._fetch(layer, key, live=True)) or blank()
                if fresh != img:
                    self.images[(layer.uid, key)] = (version, fresh)
                    changed, rect, local = True, area, QRect(0, 0, TILE, TILE)
                continue
            before = img.copy(local)
            for _ in self._read_into(layer, key, rect, img, live=True):
                pass
            changed = changed or img.copy(local) != before
        if not changed:
            return None
        self._paint(out, key, self.root, QRectF(local))
        return rect

    # ------------------------------------------------------------- what is being moved or transformed
    @staticmethod
    def _run(steps):
        while True:
            try:
                next(steps)
            except StopIteration as done:
                return done.value

    def _read_carried(self, layer, key, planes):
        if layer.matrix is None:
            return self._read_planes(layer, key, planes)

        def source(k):
            yield
            return self._read_planes(layer, k, planes)

        return self._run(self._warp(layer, key, source))

    def _read_planes(self, layer, key, planes):
        """The tile as it is now in the pixels Krita shows: a plain copy, so there is time to do it
        with all of them on every frame."""
        area = tile_rect(key)
        lod = planes[0][0] if planes[0] else 0
        side = area.width() >> lod
        rect = QRect(area.x() >> lod, area.y() >> lod, side, side)
        plain = layer.depth == "U8" and layer.node.colorModel() == "RGBA"
        parts = []
        for plane in planes:
            data = self.reader.plane_pixels(plane, rect, 4 if plain else layer.pixel) if plane else None
            if data is not None:
                data = _to_image(data, side, side) if plain else self._convert(layer.node, data, side, side)
            parts.append(data)
        own, lifted = parts
        img = own or lifted
        if img is None:
            return None
        if layer.base is not None:
            real = layer.paper.intersected(area)
            img = self._without_paper(img.copy(), img, layer.base, QRect(
                (real.x() - area.x()) >> lod, (real.y() - area.y()) >> lod,
                real.width() >> lod, real.height() >> lod))
        if own and lifted:
            p = QPainter(img)
            p.drawImage(0, 0, lifted)
            p.end()
        if side != TILE:
            img = img.scaled(TILE, TILE, Qt.AspectRatioMode.IgnoreAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
        for mask in layer.masks:
            p = QPainter(img)
            p.setCompositionMode(KEEP)
            p.drawImage(0, 0, self._mask_tile(mask, key))
            p.end()
        return img

    def _mask_tile(self, mask, key):
        """The mask is not followed while dragging: it is read once."""
        name = (mask.uniqueId().toString(), key)
        if name not in self.masks:
            r = tile_rect(key)
            raw = bytes(mask.pixelData(r.x(), r.y(), r.width(), r.height()))
            img = QImage(raw, r.width(), r.height(), r.width(), QImage.Format.Format_Alpha8)
            self.masks[name] = img.scaled(TILE, TILE, Qt.AspectRatioMode.IgnoreAspectRatio,
                                          Qt.TransformationMode.SmoothTransformation)
        return self.masks[name]

    def carry(self, layers, reduced):
        self.carried = {layer.uid: reduced for layer in layers}
        self.masks = {}

    def read_carried(self, layers, keys):
        """What those tiles of the moving layers hold now, without showing it yet."""
        fresh = {}
        for layer in layers:
            try:
                planes = self.reader.planes(layer.node, self.carried[layer.uid])
                for key in keys:
                    fresh[(layer.uid, key)] = self._read_carried(layer, key, planes)
            finally:
                self.reader.release(layer.node)
        return fresh

    def only_loses(self, fresh):
        """True if what was read is what is on show minus a piece, with nothing new elsewhere."""
        def cover(img):
            if img is None:
                return bytes(64)
            small = img.scaled(8, 8, Qt.AspectRatioMode.IgnoreAspectRatio,
                               Qt.TransformationMode.SmoothTransformation)
            return bytes(small.pixelColor(x, y).alpha() for y in range(8) for x in range(8))

        lost = False
        for where, img in fresh.items():
            have = self.images.get(where, (0, None))[1]
            if img != have:
                before, after = cover(have), cover(img)
                if any(b - a > 24 for a, b in zip(before, after)):
                    return False
                lost = lost or any(a - b > 64 for a, b in zip(before, after))
        return lost

    def update_carried(self, fresh, outs):
        """Recomposes the tiles ({tile: image}) that change with what was read. Returns which ones."""
        changed = set()
        versions = {n.uid: self._version(n) for top in self.root for n in top.walk()}
        for (uid, key), img in fresh.items():
            have = self.images.get((uid, key))
            if have is None or img != have[1]:
                self.images[(uid, key)] = (versions.get(uid), img)
                changed.add(key)
        for key in changed:
            self._paint(outs[key], key, self.root, QRectF(0, 0, TILE, TILE))
        return changed

    # ------------------------------------------------------------- composition
    def _paint(self, out, key, layers, clip, images=None):
        p = QPainter(out)
        p.setClipRect(clip)
        p.setCompositionMode(SOURCE)
        p.fillRect(clip, QColor(0, 0, 0, 0))
        p.end()
        self._stack(out, key, layers, clip, self.images if images is None else images)

    def _stack(self, out, key, layers, clip, images):
        solid = False           # there is paper below: not shown, but it counts as opaque
        for layer in layers:
            solid = solid or layer.base is not None
            if layer.type == "grouplayer" and not layer.warps:
                if layer.passthrough:
                    self._stack(out, key, layer.children, clip, images)
                    continue
                img = blank()
                self._stack(img, key, layer.children, clip, images)
            else:
                have = images.get((layer.uid, key))
                img = have[1] if have else None
                if img is None:
                    continue
            if layer.inherit and not solid:
                img = img.copy()
                p = QPainter(img)
                p.setCompositionMode(KEEP)
                p.drawImage(0, 0, out)
                p.end()
            p = QPainter(out)
            p.setClipRect(clip)
            p.setOpacity(layer.opacity)
            p.setCompositionMode(layer.mode)
            p.drawImage(QPointF(0, 0), img)
            p.end()
