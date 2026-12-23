"""Drawing pieces for the Note graph: everything expensive is drawn ONCE into a small cached image
and copied each frame. A glow halo, a shaded sphere, a text chip or the backdrop would cost far
more as vector work per frame than as a copy, so the page is richer than the plain version and no
slower (the measured budget is the plain draw(): about 5 ms at 1300 x 920).

The look decides the style, as everywhere else in the dashboard: a look with a glow effect
(design.active()["glow"], e.g. Cyberpunk) draws "neon" (halos, glowing links); Default and the
calm looks draw "soft" (shaded spheres, no glow). Read once at start: a look change restarts the
dashboard (themes.restart_dashboard).

No colour literals: colours come from stats_view's palette (recoloured by the theme engine) and
the look's own fg / bg / glow via design.
"""
from __future__ import annotations

import math

import gi

gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
gi.require_foreign("cairo")
from gi.repository import Pango, PangoCairo  # noqa: E402
import cairo  # noqa: E402

import stats_view as _sv  # noqa: E402
from charts import FG, _fs  # noqa: E402
from stats_view import FONT, TEXT, _rounded  # noqa: E402

BG = _sv._ink("bg", (0.08, 0.08, 0.08))     # the same backing stats_view's tooltips use
GRID_STEP = 28                               # backdrop dot spacing, px
LABEL_PAD = (6, 2)                           # chip padding, px (x, y)
# neon halo: kept tight and faint so nodes read crisp (the first version, 2.2*glow + 0.6*r at
# alpha 0.5, looked hazy and pushed neighbouring notes into the background)
HALO_GLOW, HALO_R = 1.0, 0.25                # extent = HALO_GLOW*glow_px + HALO_R*r
HALO_ALPHA = (0.22, 0.06)                    # at the node's edge, and 40 % of the way out
HOT_CORE = 0.35                              # how much the core's centre leans to the fg
UNDER_ALPHA = 0.12                           # neon glow under a highlighted link (was 0.22)


def mix(a, b, t: float) -> tuple:
    return tuple(x + (y - x) * t for x, y in zip(a[:3], b[:3]))


def over(bg, c, alpha: float) -> tuple:
    """c at this alpha over bg, as one opaque colour. Ordinary links are drawn this way: an opaque
    stroke measured about 1.5 ms a frame cheaper than a translucent one for the vault's links."""
    return tuple(b + (x - b) * alpha for b, x in zip(bg[:3], c[:3]))


def shade(c, k: float) -> tuple:
    return tuple(x * k for x in c[:3])


class Style:
    def __init__(self):
        d = _sv.design.active() if _sv.design else None
        self.neon = bool(d and d.get("glow"))
        self.mode = "neon" if self.neon else "soft"
        self.dark = bool(d["dark"]) if d else True
        self.glow = tuple(d["glow"]) if self.neon else None
        self.glow_px = d["glow_px"] if d else 8
        self.rounding = float(d["rounding"]) if d else 6.0
        self.fg = tuple(FG[:3])
        self.bg = tuple(BG[:3])


def _surface(w: float, h: float, sf: int):
    s = cairo.ImageSurface(cairo.FORMAT_ARGB32, max(1, math.ceil(w * sf)), max(1, math.ceil(h * sf)))
    s.set_device_scale(sf, sf)
    return s


def blit(cr, surf, x: float, y: float, w: float, h: float, alpha: float = 1.0) -> None:
    """Copy a cached image with its top-left at (x, y). Clipped to its own rectangle: a bare
    paint() would walk the whole clip region."""
    if alpha <= 0.01:
        return
    if alpha >= 0.999:                   # the common case: a filled rectangle, no save/clip
        cr.set_source_surface(surf, x, y)
        cr.rectangle(x, y, w, h)
        cr.fill()
        return
    cr.save()
    cr.rectangle(x, y, w, h)
    cr.clip()
    cr.set_source_surface(surf, x, y)
    cr.paint_with_alpha(alpha)
    cr.restore()


# --------------------------------------------------------------------------- #
# nodes                                                                        #
# --------------------------------------------------------------------------- #
class Sprites:
    """One image per (colour, radius to 0.5 px, scale): a node is a copy, not a gradient fill."""

    def __init__(self, style: Style):
        self.style = style
        self.cache: dict = {}

    def get(self, colour: tuple, r: float, sf: int, ring: tuple | None = None):
        """``ring``: the recently-edited ring's colour, baked into the image (a vector ring per
        recent note was 0.7 ms a frame)."""
        r = round(r * 2) / 2
        key = (colour[:3], r, sf, ring[:3] if ring else None)
        hit = self.cache.get(key)
        if hit is None:
            hit = self.cache[key] = self._draw(colour[:3], r, sf, ring)
        return hit                               # (surface, half size)

    def _draw(self, col, r, sf, ring=None):
        st = self.style
        halo = (max(5.0, st.glow_px * HALO_GLOW + r * HALO_R) if st.neon
                else (5.0 if ring else 2.0))
        half = r + halo + 1
        s = _surface(half * 2, half * 2, sf)
        cr = cairo.Context(s)
        c = half
        if st.neon:
            g = cairo.RadialGradient(c, c, r, c, c, r + halo)    # starts at the edge: crisp
            g.add_color_stop_rgba(0.0, *col, HALO_ALPHA[0])
            g.add_color_stop_rgba(0.4, *col, HALO_ALPHA[1])
            g.add_color_stop_rgba(1.0, *col, 0.0)
            cr.set_source(g)
            cr.arc(c, c, r + halo, 0, 2 * math.pi)
            cr.fill()
            g = cairo.RadialGradient(c - r * 0.2, c - r * 0.2, 0, c, c, r)
            g.add_color_stop_rgb(0.0, *mix(col, st.fg, HOT_CORE))
            g.add_color_stop_rgb(0.55, *col)
            g.add_color_stop_rgb(1.0, *shade(col, 0.85))
            cr.set_source(g)
            cr.arc(c, c, r, 0, 2 * math.pi)
            cr.fill()
            cr.set_source_rgba(*mix(col, st.fg, 0.5), 0.7)
            cr.set_line_width(1.0)
            cr.arc(c, c, max(0.5, r - 0.5), 0, 2 * math.pi)
            cr.stroke()
        else:
            cr.set_source_rgba(*st.bg, 0.5)                 # a faint shadow below and right
            cr.arc(c + 0.8, c + 1.2, r, 0, 2 * math.pi)
            cr.fill()
            g = cairo.RadialGradient(c - r * 0.35, c - r * 0.35, r * 0.1, c, c, r)
            g.add_color_stop_rgb(0.0, *mix(col, st.fg, 0.45))
            g.add_color_stop_rgb(1.0, *shade(col, 0.72))
            cr.set_source(g)
            cr.arc(c, c, r, 0, 2 * math.pi)
            cr.fill()
            cr.set_source_rgba(*shade(col, 0.55), 0.6)
            cr.set_line_width(0.8)
            cr.arc(c, c, max(0.5, r - 0.4), 0, 2 * math.pi)
            cr.stroke()
        if ring:
            cr.set_source_rgba(*ring[:3], 0.9)
            cr.set_line_width(1.6)
            cr.arc(c, c, r + 3, 0, 2 * math.pi)
            cr.stroke()
        return s, half


# --------------------------------------------------------------------------- #
# labels                                                                       #
# --------------------------------------------------------------------------- #
class LabelCache:
    """A note title as a chip (translucent pill + text), laid out by Pango once."""

    def __init__(self, style: Style):
        self.style = style
        self.cache: dict = {}

    def get(self, title: str, strong: bool, sf: int):
        key = (title, strong, sf)
        hit = self.cache.get(key)
        if hit is None:
            if len(self.cache) > 400:            # titles change with the vault: never grow forever
                self.cache.clear()
            hit = self.cache[key] = self._draw(title, strong, sf)
        return hit                               # (surface, width, height)

    def _draw(self, title, strong, sf):
        st = self.style
        probe = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))
        layout = PangoCairo.create_layout(probe)
        desc = Pango.FontDescription()
        desc.set_family(FONT)
        desc.set_weight(Pango.Weight.BOLD if strong else Pango.Weight.NORMAL)
        desc.set_absolute_size(_fs(11) * Pango.SCALE)
        layout.set_font_description(desc)
        layout.set_text(title, -1)
        tw, th = layout.get_pixel_size()
        px, py = LABEL_PAD
        w, h = tw + 2 * px, th + 2 * py
        s = _surface(w, h, sf)
        cr = cairo.Context(s)
        _rounded(cr, 0.5, 0.5, w - 1, h - 1, min(st.rounding, h / 2))
        cr.set_source_rgba(*st.bg, 0.62 if strong else 0.5)
        cr.fill_preserve()
        cr.set_source_rgba(*st.fg, 0.14 if strong else 0.06)
        cr.set_line_width(1.0)
        cr.stroke()
        cr.move_to(px, py)
        cr.set_source_rgb(*(st.fg if strong else TEXT[:3]))
        PangoCairo.show_layout(cr, layout)
        return s, w, h


# --------------------------------------------------------------------------- #
# backdrop and links                                                           #
# --------------------------------------------------------------------------- #
def dot_colour(style: Style) -> tuple:
    """The backdrop dots as one opaque colour (2 x 2 px at this strength reads like the earlier
    1.5 px dots at 0.07 / 0.05)."""
    return over(style.bg, style.glow if style.neon else style.fg, 0.045 if style.neon else 0.035)


def dots(cr, w: int, h: int, style: Style) -> None:
    """The backdrop: a faint dot grid and nothing else (the vignette and centre glow pushed edge
    notes into the background). Pixel-aligned opaque squares in one path, drawn per frame."""
    cr.set_source_rgb(*dot_colour(style))
    for x in range(GRID_STEP // 2, w, GRID_STEP):
        for y in range(GRID_STEP // 2, h, GRID_STEP):
            cr.rectangle(x, y, 2, 2)
    cr.fill()


def backdrop(w: int, h: int, sf: int, style: Style):
    """The dots, cached as one full-area image per size: copying it measured 0.31 ms a frame,
    filling the dots each frame 0.71 (the old backdrop with its vignette cost 1.2)."""
    s = _surface(w, h, sf)
    dots(cairo.Context(s), w, h, style)
    return s


def line(cr, a: tuple, b: tuple) -> None:
    """A link: straight (the user's choice over the curved version, which also cost about 1 ms a
    frame more)."""
    cr.move_to(*a)
    cr.line_to(*b)


def glowing_link(cr, a: tuple, b: tuple, ca: tuple, cb: tuple, alpha: float, style: Style,
                 glow: float = 1.0) -> None:
    """A highlighted link, straight: a gradient from one note's colour to the other's (neon: over a wide,
    faint copy of itself as the glow). Only links touching the focused note are drawn this way.
    ``glow`` is how settled the graph is (0 moving, 1 still): moving, the link is one blended
    colour with no neon glow (the gradient and its glow doubled the cost of dragging a hub with
    35 links); as the motion cools, the gradient and the glow fade in over it."""
    if style.neon and glow > 0.05:
        under = cairo.LinearGradient(a[0], a[1], b[0], b[1])
        under.add_color_stop_rgba(0.0, *ca[:3], alpha * UNDER_ALPHA * glow)
        under.add_color_stop_rgba(1.0, *cb[:3], alpha * UNDER_ALPHA * glow)
        cr.set_source(under)
        cr.set_line_width(4.5)
        line(cr, a, b)
        cr.stroke()
    cr.set_line_width(1.6)
    if glow < 0.95:                      # moving: one blended colour (a gradient costs more)
        cr.set_source_rgba(*mix(ca, cb, 0.5), alpha * (1 - glow))
        line(cr, a, b)
        cr.stroke()
    if glow > 0.05:                      # cooling / still: the gradient fades in over it
        g = cairo.LinearGradient(a[0], a[1], b[0], b[1])
        g.add_color_stop_rgba(0.0, *ca[:3], alpha * glow)
        g.add_color_stop_rgba(1.0, *cb[:3], alpha * glow)
        cr.set_source(g)
        line(cr, a, b)
        cr.stroke()
    cr.set_line_width(1.0)
