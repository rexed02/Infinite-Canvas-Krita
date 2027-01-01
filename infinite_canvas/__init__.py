from krita import DockWidgetFactory, DockWidgetFactoryBase, Krita

from .docker import InfiniteCanvasDocker

try:
    _AREA = DockWidgetFactoryBase.DockPosition.DockRight
except AttributeError:
    _AREA = DockWidgetFactoryBase.DockRight

Krita.instance().addDockWidgetFactory(
    DockWidgetFactory("infinite_canvas_2", _AREA, InfiniteCanvasDocker))
