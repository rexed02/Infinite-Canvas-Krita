# Infinite Canvas for Krita

Paint outside the canvas with any brush, and see it while you paint.

![Painting, transforming and playing an animation outside the canvas](media/demo.gif)

### [⬇ Download infinite_canvas.zip](https://github.com/rexed02/Infinite-Canvas-Krita/releases/latest/download/infinite_canvas.zip)

[Watch the full demo (3 min)](media/demo.mp4)

Krita already keeps whatever you paint past the edges of the image; it just doesn't show it. This plugin draws that hidden part around the canvas. It is an overlay: your document is never resized or modified.

**Version 2 is a complete rewrite** and replaces the first version of the plugin.

## Features

- **Works with every brush.** The stroke you see outside is the one Krita's own brush engine computed, so nothing is imitated. Tested with 144 presets.
- **Live.** Strokes, moved layers, transforms and transform masks show outside while you drag, not just when you let go.
- **Works for animation.** Playback, frame-by-frame drawings and animation curves keep showing past the edge of the canvas.
- **Same cursor, selections and handles** on both sides of the edge.
- **Undo and redo** work outside too.
- **Zoom out as far as you like.** Detail drops with the zoom, so it stays light.
- **8-bit, 16-bit and float documents**, RGB and CMYK.

The whole interface is one checkbox:

<img src="media/panel.png" width="230" alt="The Infinite Canvas 2 panel, with a single checkbox: Overlay enabled">

## Requirements

- Windows
- Krita 5.2 or 5.3 (tested on 5.2.13 and 5.3.5)
- Canvas graphics acceleration turned on, which is Krita's default

## Install

1. Download [infinite_canvas.zip](https://github.com/rexed02/Infinite-Canvas-Krita/releases/latest/download/infinite_canvas.zip) from the [latest release](https://github.com/rexed02/Infinite-Canvas-Krita/releases/latest). Don't unzip it.
2. In Krita, go to **Tools → Scripts → Import Python Plugin from File…** and choose the ZIP.
3. Say yes to enabling the plugin, then restart Krita.
4. Open a document. The **Infinite Canvas 2** panel appears the first time. After that, it is under **Settings → Dockers**.

### Coming from version 1?

Turn off the old **Infinite Canvas** in **Settings → Configure Krita → Python Plugin Manager**. Otherwise both will run at the same time.

## What it changes in Krita

While the overlay is enabled, the plugin:

- turns off **Instant Preview**, because it hides the real stroke until you release;
- lets you scroll much further away from the canvas;
- hides the arrow strips at the edges of the view that enlarge the image.

Disabling the overlay puts all of it back as you had it.

## Current limitations

These are the things to improve in future versions:

- Windows only for now: the live view calls functions inside Krita's Windows libraries.
- Clone Tool and Texture Spray work, but the stroke can look slightly different until you release, because Krita adds one last dab.
- Warp, mesh and liquify transform masks are not applied outside.
- Less common blending modes show as Normal outside. The usual ones (Multiply, Screen, Overlay, Add and so on) work.
- Vector and file layers update outside when you apply a move, not while dragging.
- Clones of an animated layer stay still outside during playback.
- With onion skins on, a frame can take a moment to show completely when you start scrubbing the timeline.
- If you drag a transform mask very fast, the inside can lag slightly behind the outside, because Krita takes longer to draw it.

Found something else? Please [open an issue](https://github.com/rexed02/Infinite-Canvas-Krita/issues) with your Krita version and, if you can, a screenshot.

## How it works

![Layers, the stroke in progress and the animation frame become small tiles, drawn around the canvas](media/how-it-works.png)

| File | What it does |
| --- | --- |
| `docker.py` | The panel. It is all that loads at startup, so Krita opens as fast as before. |
| `engine.py` | Follows the view, the pen and the document, and decides what to read and when. |
| `layers.py` | Reads the layers and composes them into 256 px tiles, only where you are looking. |
| `live.py` | Reaches into Krita through `ctypes` for the stroke in progress, the Transform tool and the animation. |
| `decorations.py` | Draws the result on Krita's own canvas with OpenGL, in the same pass. |

Krita's internal functions can change between versions. The plugin looks them up when it starts and tests the live view before using it. If something doesn't match, it does without that part: for example, strokes would show outside on release instead of live.

## License

[MIT](LICENSE)
