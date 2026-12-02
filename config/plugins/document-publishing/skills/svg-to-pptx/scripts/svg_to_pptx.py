# plugins/document-publishing/skills/svg-to-pptx/scripts/svg_to_pptx.py
"""Convert one, multiple, or a folder of SVG files to an editable PPTX."""

from __future__ import annotations

import argparse
import math
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from lxml import etree
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Pt

PX_TO_PT = 0.75  # 96 DPI px -> 72 DPI pt (1280px -> 960pt = 13.333in)
PT_TO_EMU = 12700
PX_TO_EMU = 9525  # 96 DPI px -> EMU (0.75 * 12700)
DEFAULT_W_PX = 1280.0
DEFAULT_H_PX = 720.0
DEFAULT_FONT = "Noto Sans SC"

A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"

_NAMED_COLORS: dict[str, str] = {
    "black": "000000",
    "white": "FFFFFF",
    "red": "FF0000",
    "green": "008000",
    "blue": "0000FF",
    "gray": "808080",
    "grey": "808080",
    "silver": "C0C0C0",
    "navy": "000080",
    "teal": "008080",
    "orange": "FFA500",
    "yellow": "FFFF00",
}

_SPPR_ORDER: dict[str, int] = {
    "xfrm": 0,
    "custGeom": 1,
    "prstGeom": 1,
    "noFill": 2,
    "solidFill": 2,
    "gradFill": 2,
    "blipFill": 2,
    "pattFill": 2,
    "grpFill": 2,
    "ln": 3,
    "effectLst": 4,
    "effectDag": 4,
    "scene3d": 5,
    "sp3d": 6,
    "extLst": 7,
}

_LN_ORDER: dict[str, int] = {
    "noFill": 0,
    "solidFill": 0,
    "gradFill": 0,
    "pattFill": 0,
    "prstDash": 1,
    "custDash": 1,
    "round": 2,
    "bevel": 2,
    "miter": 2,
    "headEnd": 3,
    "tailEnd": 4,
    "extLst": 5,
}


@dataclass(frozen=True)
class GradientStop:
    offset: float  # 0.0 .. 1.0
    color: RGBColor
    opacity: float  # 0.0 .. 1.0


@dataclass(frozen=True)
class GradientSpec:
    kind: str  # "linear" | "radial"
    units: str  # "objectBoundingBox" | "userSpaceOnUse"
    stops: tuple[GradientStop, ...]
    # Linear coords
    x1: float = 0.0
    y1: float = 0.0
    x2: float = 1.0
    y2: float = 0.0
    # Radial coords
    cx: float = 0.5
    cy: float = 0.5
    r: float = 0.5


@dataclass(frozen=True)
class ShadowSpec:
    dx_px: float
    dy_px: float
    std_dev_px: float
    color: RGBColor
    opacity: float


@dataclass(frozen=True)
class MarkerSpec:
    marker_id: str
    arrow_type: str = "triangle"
    size: str = "med"


@dataclass
class DefsRegistry:
    gradients: dict[str, GradientSpec] = field(default_factory=dict)
    filters: dict[str, ShadowSpec] = field(default_factory=dict)
    markers: dict[str, MarkerSpec] = field(default_factory=dict)


@dataclass(frozen=True)
class RenderContext:
    """Coordinate transform and inherited style context for SVG -> PPTX."""

    slide_w_px: float
    defs: DefsRegistry
    scale: float = 1.0
    offset_x: float = 0.0
    offset_y: float = 0.0
    inherited_filter: str | None = None
    inherited_fill: str | None = None
    inherited_stroke: str | None = None
    inherited_stroke_width: str | None = None

    def pt_x(self, px: float) -> float:
        return (px * self.scale + self.offset_x) * PX_TO_PT

    def pt_y(self, px: float) -> float:
        return (px * self.scale + self.offset_y) * PX_TO_PT

    def pt_len(self, px: float) -> float:
        return px * self.scale * PX_TO_PT


def _local_tag(el: ET.Element) -> str:
    return el.tag.split("}")[-1]


def _natural_key(path: Path) -> list[int | str]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", path.name)]


def _px(val: str | float | None, default: float = 0.0) -> float:
    if val is None:
        return default
    s = str(val).strip()
    if not s:
        return default
    if s.endswith("px"):
        s = s[:-2].strip()
    return float(s)


def _pct_or_float(val: str | None, default: float) -> float:
    if val is None:
        return default
    s = val.strip()
    if not s:
        return default
    if s.endswith("%"):
        return float(s[:-1].strip()) / 100.0
    return float(s)


def _parse_style_map(style_str: str | None) -> dict[str, str]:
    if not style_str:
        return {}
    out: dict[str, str] = {}
    for part in style_str.split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip().lower()] = v.strip()
    return out


def _get_attr(el: ET.Element, key: str, default: str | None = None) -> str | None:
    if key in el.attrib:
        return el.attrib[key]
    style_map = _parse_style_map(el.attrib.get("style"))
    return style_map.get(key.lower(), default)


def _parse_color(color_str: str | None) -> tuple[RGBColor, float | None] | None:
    if not color_str:
        return None
    c = color_str.strip().lower()
    if c in ("none", "transparent", ""):
        return None
    if c.startswith("#"):
        if len(c) == 7:
            return RGBColor.from_string(c[1:].upper()), None
        if len(c) == 4:
            expanded = "".join(ch * 2 for ch in c[1:])
            return RGBColor.from_string(expanded.upper()), None
        return None
    m = re.match(r"rgba?\(\s*([^)]+)\)", c)
    if m:
        parts = [p.strip() for p in m.group(1).split(",")]
        if len(parts) >= 3:
            r = max(0, min(255, int(round(float(parts[0])))))
            g = max(0, min(255, int(round(float(parts[1])))))
            b = max(0, min(255, int(round(float(parts[2])))))
            a = float(parts[3]) if len(parts) >= 4 else None
            return RGBColor(r, g, b), a
    if c in _NAMED_COLORS:
        return RGBColor.from_string(_NAMED_COLORS[c]), None
    return None


def _rgb(hex_color: str | None) -> RGBColor | None:
    parsed = _parse_color(hex_color)
    return parsed[0] if parsed else None


def _extract_url_id(val: str | None) -> str | None:
    if not val:
        return None
    m = re.search(r"url\(\s*['\"]?#([^)'\"\s]+)['\"]?\s*\)", val.strip())
    return m.group(1) if m else None


def _is_bold(weight_val: str | None) -> bool:
    if not weight_val:
        return False
    w = weight_val.strip().lower()
    if w in ("bold", "bolder"):
        return True
    if w in ("normal", "lighter"):
        return False
    try:
        return int(float(w)) >= 600
    except ValueError:
        return False


def _parse_viewbox(root: ET.Element) -> tuple[float, float, float, float]:
    """Return (min_x, min_y, width, height) in px from viewBox or width/height."""
    vb = root.attrib.get("viewBox")
    if vb:
        parts = [float(x) for x in re.split(r"[\s,]+", vb.strip()) if x]
        if len(parts) == 4 and parts[2] > 0 and parts[3] > 0:
            return parts[0], parts[1], parts[2], parts[3]

    w = _px(root.attrib.get("width"), DEFAULT_W_PX)
    h = _px(root.attrib.get("height"), DEFAULT_H_PX)
    return 0.0, 0.0, w if w > 0 else DEFAULT_W_PX, h if h > 0 else DEFAULT_H_PX


def _parse_translate(transform: str | None) -> tuple[float, float]:
    if not transform:
        return 0.0, 0.0
    dx = 0.0
    dy = 0.0
    for m in re.finditer(r"translate\(\s*([^)]+)\)", transform):
        nums = [float(x) for x in re.split(r"[\s,]+", m.group(1).strip()) if x]
        if len(nums) >= 1:
            dx += nums[0]
        if len(nums) >= 2:
            dy += nums[1]
    return dx, dy


def _sort_children(parent, order_map: dict[str, int]) -> None:
    children = list(parent)
    children.sort(key=lambda el: order_map.get(el.tag.split("}")[-1], 99))
    for child in children:
        parent.remove(child)
    for child in children:
        parent.append(child)


def _collect_defs(root: ET.Element) -> DefsRegistry:
    """Scan SVG for gradients, shadow filters, and markers."""
    reg = DefsRegistry()
    raw_grad_els: dict[str, ET.Element] = {}

    for el in root.iter():
        tag = _local_tag(el)
        el_id = el.attrib.get("id")
        if not el_id:
            continue

        if tag in ("linearGradient", "radialGradient"):
            raw_grad_els[el_id] = el
        elif tag == "filter":
            shadow = _parse_filter_shadow(el)
            if shadow is not None:
                reg.filters[el_id] = shadow
        elif tag == "marker":
            mw = _px(el.attrib.get("markerWidth"), 6.0)
            size = "sm" if mw <= 4.0 else ("lg" if mw >= 10.0 else "med")
            reg.markers[el_id] = MarkerSpec(marker_id=el_id, arrow_type="triangle", size=size)

    # Resolve gradients (supporting href / xlink:href inheritance)
    def resolve_grad(gid: str, seen: set[str]) -> GradientSpec | None:
        if gid in reg.gradients:
            return reg.gradients[gid]
        if gid in seen or gid not in raw_grad_els:
            return None
        seen.add(gid)
        el = raw_grad_els[gid]
        href = (
            el.attrib.get("href")
            or el.attrib.get("{http://www.w3.org/1999/xlink}href")
        )
        parent_spec: GradientSpec | None = None
        if href and href.startswith("#"):
            parent_spec = resolve_grad(href[1:], seen)

        tag = _local_tag(el)
        kind = "linear" if tag == "linearGradient" else "radial"
        units = el.attrib.get(
            "gradientUnits",
            parent_spec.units if parent_spec else "objectBoundingBox",
        )

        stops: list[GradientStop] = []
        for child in el:
            if _local_tag(child) == "stop":
                offset = max(0.0, min(1.0, _pct_or_float(_get_attr(child, "offset"), 0.0)))
                c_parsed = _parse_color(_get_attr(child, "stop-color", "#000000"))
                color = c_parsed[0] if c_parsed else RGBColor(0, 0, 0)
                op_str = _get_attr(child, "stop-opacity")
                opacity = float(op_str) if op_str is not None else (
                    c_parsed[1] if c_parsed and c_parsed[1] is not None else 1.0
                )
                stops.append(GradientStop(offset=offset, color=color, opacity=max(0.0, min(1.0, opacity))))
        if not stops and parent_spec:
            stops = list(parent_spec.stops)
        if not stops:
            return None

        if kind == "linear":
            spec = GradientSpec(
                kind="linear",
                units=units,
                stops=tuple(stops),
                x1=_pct_or_float(el.attrib.get("x1"), parent_spec.x1 if parent_spec else 0.0),
                y1=_pct_or_float(el.attrib.get("y1"), parent_spec.y1 if parent_spec else 0.0),
                x2=_pct_or_float(el.attrib.get("x2"), parent_spec.x2 if parent_spec else 1.0),
                y2=_pct_or_float(el.attrib.get("y2"), parent_spec.y2 if parent_spec else 0.0),
            )
        else:
            spec = GradientSpec(
                kind="radial",
                units=units,
                stops=tuple(stops),
                cx=_pct_or_float(el.attrib.get("cx"), parent_spec.cx if parent_spec else 0.5),
                cy=_pct_or_float(el.attrib.get("cy"), parent_spec.cy if parent_spec else 0.5),
                r=_pct_or_float(el.attrib.get("r"), parent_spec.r if parent_spec else 0.5),
            )
        reg.gradients[gid] = spec
        return spec

    for gid in list(raw_grad_els):
        resolve_grad(gid, set())

    return reg


def _parse_filter_shadow(filter_el: ET.Element) -> ShadowSpec | None:
    """Extract drop shadow parameters from <feDropShadow> or blur+offset primitives."""
    for child in filter_el:
        if _local_tag(child) == "feDropShadow":
            dx = _px(child.attrib.get("dx"), 0.0)
            dy = _px(child.attrib.get("dy"), 2.0)
            std_dev = _px(child.attrib.get("stdDeviation"), 2.0)
            c_parsed = _parse_color(child.attrib.get("flood-color", "#000000"))
            color = c_parsed[0] if c_parsed else RGBColor(0, 0, 0)
            op_str = child.attrib.get("flood-opacity")
            opacity = float(op_str) if op_str is not None else (
                c_parsed[1] if c_parsed and c_parsed[1] is not None else 0.3
            )
            return ShadowSpec(dx, dy, std_dev, color, max(0.0, min(1.0, opacity)))

    std_dev = None
    dx = 0.0
    dy = 0.0
    color = RGBColor(0, 0, 0)
    opacity = 0.25
    has_blur = False
    for child in filter_el:
        t = _local_tag(child)
        if t == "feGaussianBlur":
            std_dev = _px(child.attrib.get("stdDeviation"), 2.0)
            has_blur = True
        elif t == "feOffset":
            dx = _px(child.attrib.get("dx"), 0.0)
            dy = _px(child.attrib.get("dy"), 0.0)
        elif t == "feFlood":
            c_parsed = _parse_color(child.attrib.get("flood-color"))
            if c_parsed:
                color = c_parsed[0]
            if "flood-opacity" in child.attrib:
                opacity = float(child.attrib["flood-opacity"])
    if has_blur and std_dev is not None:
        return ShadowSpec(dx, dy, std_dev, color, max(0.0, min(1.0, opacity)))
    return None


def _set_fill_alpha(shape, alpha_float: float) -> None:
    """Set fill opacity (0.0..1.0) on DrawingML solidFill via lxml."""
    sp_pr = shape._element.spPr
    solid_fill = sp_pr.find(f"{{{A_NS}}}solidFill")
    if solid_fill is None:
        return
    srgb = solid_fill.find(f"{{{A_NS}}}srgbClr")
    if srgb is None:
        return
    for old in srgb.findall(f"{{{A_NS}}}alpha"):
        srgb.remove(old)
    alpha_el = etree.SubElement(srgb, f"{{{A_NS}}}alpha")
    alpha_el.set("val", str(int(round(max(0.0, min(1.0, alpha_float)) * 100000))))


def _build_grad_fill_el(
    grad: GradientSpec,
    box_w_px: float,
    box_h_px: float,
    extra_opacity: float = 1.0,
) -> etree._Element:
    grad_fill = etree.Element(f"{{{A_NS}}}gradFill")
    grad_fill.set("rotWithShape", "1")
    gs_lst = etree.SubElement(grad_fill, f"{{{A_NS}}}gsLst")

    for stop in grad.stops:
        gs = etree.SubElement(gs_lst, f"{{{A_NS}}}gs")
        gs.set("pos", str(int(round(stop.offset * 100000))))
        srgb = etree.SubElement(gs, f"{{{A_NS}}}srgbClr")
        srgb.set("val", str(stop.color))
        final_alpha = max(0.0, min(1.0, stop.opacity * extra_opacity))
        if final_alpha < 0.999:
            alpha_el = etree.SubElement(srgb, f"{{{A_NS}}}alpha")
            alpha_el.set("val", str(int(round(final_alpha * 100000))))

    if grad.kind == "linear":
        if grad.units == "objectBoundingBox":
            dx = (grad.x2 - grad.x1) * max(box_w_px, 1e-3)
            dy = (grad.y2 - grad.y1) * max(box_h_px, 1e-3)
        else:
            dx = grad.x2 - grad.x1
            dy = grad.y2 - grad.y1
        deg = math.degrees(math.atan2(dy, dx)) % 360.0
        lin = etree.SubElement(grad_fill, f"{{{A_NS}}}lin")
        lin.set("ang", str(int(round(deg * 60000))))
        lin.set("scaled", "1")
    else:
        path_el = etree.SubElement(grad_fill, f"{{{A_NS}}}path")
        path_el.set("path", "circle")
        cx = max(0.0, min(1.0, grad.cx))
        cy = max(0.0, min(1.0, grad.cy))
        ftr = etree.SubElement(path_el, f"{{{A_NS}}}fillToRect")
        ftr.set("l", str(int(round(cx * 100000))))
        ftr.set("t", str(int(round(cy * 100000))))
        ftr.set("r", str(int(round((1.0 - cx) * 100000))))
        ftr.set("b", str(int(round((1.0 - cy) * 100000))))

    return grad_fill


def _clear_fill_nodes(parent_el) -> None:
    for tag in ("noFill", "solidFill", "gradFill", "blipFill", "pattFill", "grpFill"):
        for old in parent_el.findall(f"{{{A_NS}}}{tag}"):
            parent_el.remove(old)


def _apply_fill(
    shape,
    fill_val: str | None,
    opacity_val: str | None,
    ctx: RenderContext,
    box_w_px: float,
    box_h_px: float,
) -> bool:
    """Apply solid or gradient fill to shape. Returns True if visible fill applied."""
    sp_pr = shape._element.spPr
    grad_id = _extract_url_id(fill_val)
    extra_op = float(opacity_val) if opacity_val is not None else 1.0

    if grad_id and grad_id in ctx.defs.gradients:
        _clear_fill_nodes(sp_pr)
        grad_el = _build_grad_fill_el(ctx.defs.gradients[grad_id], box_w_px, box_h_px, extra_op)
        sp_pr.append(grad_el)
        _sort_children(sp_pr, _SPPR_ORDER)
        return True

    parsed = _parse_color(fill_val)
    if parsed is not None:
        rgb, rgba_alpha = parsed
        shape.fill.solid()
        shape.fill.fore_color.rgb = rgb
        final_alpha = extra_op * (rgba_alpha if rgba_alpha is not None else 1.0)
        if final_alpha < 0.999:
            _set_fill_alpha(shape, final_alpha)
        _sort_children(sp_pr, _SPPR_ORDER)
        return True

    shape.fill.background()
    _sort_children(sp_pr, _SPPR_ORDER)
    return False


def _set_line_dash(line_obj) -> None:
    """Apply dashed line style via DrawingML prstDash."""
    ln = line_obj._get_or_add_ln()
    for old in ln.findall(f"{{{A_NS}}}prstDash"):
        ln.remove(old)
    prst = etree.SubElement(ln, f"{{{A_NS}}}prstDash")
    prst.set("val", "dash")
    _sort_children(ln, _LN_ORDER)


def _apply_line_markers(
    line_obj,
    marker_start: str | None,
    marker_end: str | None,
    ctx: RenderContext,
) -> None:
    start_id = _extract_url_id(marker_start)
    end_id = _extract_url_id(marker_end)
    if not start_id and not end_id:
        return

    ln = line_obj._get_or_add_ln()
    for old_tag in ("headEnd", "tailEnd"):
        for old in ln.findall(f"{{{A_NS}}}{old_tag}"):
            ln.remove(old)

    if start_id and start_id in ctx.defs.markers:
        spec = ctx.defs.markers[start_id]
        head = etree.SubElement(ln, f"{{{A_NS}}}headEnd")
        head.set("type", spec.arrow_type)
        head.set("w", spec.size)
        head.set("len", spec.size)

    if end_id and end_id in ctx.defs.markers:
        spec = ctx.defs.markers[end_id]
        tail = etree.SubElement(ln, f"{{{A_NS}}}tailEnd")
        tail.set("type", spec.arrow_type)
        tail.set("w", spec.size)
        tail.set("len", spec.size)

    _sort_children(ln, _LN_ORDER)


def _apply_stroke(
    shape,
    el: ET.Element,
    ctx: RenderContext,
    box_w_px: float,
    box_h_px: float,
    default_stroke: str | None = None,
) -> None:
    stroke_val = _get_attr(el, "stroke", ctx.inherited_stroke or default_stroke)
    sw_val = _get_attr(el, "stroke-width", ctx.inherited_stroke_width or "1.0")
    dash_val = _get_attr(el, "stroke-dasharray")
    stroke_op = _get_attr(el, "stroke-opacity")

    grad_id = _extract_url_id(stroke_val)
    if grad_id and grad_id in ctx.defs.gradients:
        shape.line.width = Pt(ctx.pt_len(_px(sw_val, 1.0)))
        ln = shape.line._get_or_add_ln()
        _clear_fill_nodes(ln)
        ln.append(
            _build_grad_fill_el(
                ctx.defs.gradients[grad_id],
                box_w_px,
                box_h_px,
                float(stroke_op) if stroke_op is not None else 1.0,
            )
        )
        if dash_val and dash_val.lower() != "none":
            _set_line_dash(shape.line)
        _apply_line_markers(
            shape.line,
            _get_attr(el, "marker-start"),
            _get_attr(el, "marker-end"),
            ctx,
        )
        _sort_children(ln, _LN_ORDER)
        _sort_children(shape._element.spPr, _SPPR_ORDER)
        return

    parsed = _parse_color(stroke_val)
    if parsed is not None:
        rgb, rgba_alpha = parsed
        shape.line.color.rgb = rgb
        shape.line.width = Pt(ctx.pt_len(_px(sw_val, 1.0)))
        final_alpha = (float(stroke_op) if stroke_op is not None else 1.0) * (
            rgba_alpha if rgba_alpha is not None else 1.0
        )
        if final_alpha < 0.999:
            ln = shape.line._get_or_add_ln()
            sf = ln.find(f"{{{A_NS}}}solidFill")
            if sf is not None:
                srgb = sf.find(f"{{{A_NS}}}srgbClr")
                if srgb is not None:
                    alpha_el = etree.SubElement(srgb, f"{{{A_NS}}}alpha")
                    alpha_el.set("val", str(int(round(max(0.0, min(1.0, final_alpha)) * 100000))))
        if dash_val and dash_val.lower() != "none":
            _set_line_dash(shape.line)
        _apply_line_markers(
            shape.line,
            _get_attr(el, "marker-start"),
            _get_attr(el, "marker-end"),
            ctx,
        )
    else:
        shape.line.fill.background()

    _sort_children(shape._element.spPr, _SPPR_ORDER)


def _apply_shadow(shape, filter_val: str | None, ctx: RenderContext) -> None:
    shape.shadow.inherit = False
    sp_pr = shape._element.spPr
    for old in sp_pr.findall(f"{{{A_NS}}}effectLst"):
        sp_pr.remove(old)

    fid = _extract_url_id(filter_val)
    if not fid or fid not in ctx.defs.filters:
        _sort_children(sp_pr, _SPPR_ORDER)
        return

    spec = ctx.defs.filters[fid]
    blur_rad = max(0, int(round(spec.std_dev_px * 2.0 * ctx.scale * PX_TO_EMU)))
    dx_emu = spec.dx_px * ctx.scale * PX_TO_EMU
    dy_emu = spec.dy_px * ctx.scale * PX_TO_EMU
    dist = max(0, int(round(math.hypot(dx_emu, dy_emu))))
    dir_ang = int(round((math.degrees(math.atan2(dy_emu, dx_emu)) % 360.0) * 60000))

    eff_lst = etree.SubElement(sp_pr, f"{{{A_NS}}}effectLst")
    outer = etree.SubElement(eff_lst, f"{{{A_NS}}}outerShdw")
    outer.set("blurRad", str(blur_rad))
    outer.set("dist", str(dist))
    outer.set("dir", str(dir_ang))
    outer.set("algn", "tl")
    outer.set("rotWithShape", "0")

    srgb = etree.SubElement(outer, f"{{{A_NS}}}srgbClr")
    srgb.set("val", str(spec.color))
    alpha_el = etree.SubElement(srgb, f"{{{A_NS}}}alpha")
    alpha_el.set("val", str(int(round(spec.opacity * 100000))))

    _sort_children(sp_pr, _SPPR_ORDER)


def _apply_rect(slide, el: ET.Element, ctx: RenderContext) -> None:
    x = _px(el.attrib.get("x"))
    y = _px(el.attrib.get("y"))
    w = _px(el.attrib.get("width"))
    h = _px(el.attrib.get("height"))
    rx = _px(el.attrib.get("rx"), 0.0)
    if w <= 0 or h <= 0:
        return

    shape_type = MSO_SHAPE.ROUNDED_RECTANGLE if rx > 0 else MSO_SHAPE.RECTANGLE
    shape = slide.shapes.add_shape(
        shape_type,
        Pt(ctx.pt_x(x)),
        Pt(ctx.pt_y(y)),
        Pt(ctx.pt_len(w)),
        Pt(ctx.pt_len(h)),
    )
    if rx > 0 and min(w, h) > 0:
        shape.adjustments[0] = min(0.5, rx / min(w, h))

    fill_val = _get_attr(el, "fill", ctx.inherited_fill)
    opacity_val = _get_attr(el, "fill-opacity") or _get_attr(el, "opacity")
    has_fill = _apply_fill(shape, fill_val, opacity_val, ctx, w, h)
    _apply_stroke(shape, el, ctx, w, h)

    filter_val = _get_attr(el, "filter") or (ctx.inherited_filter if has_fill else None)
    _apply_shadow(shape, filter_val, ctx)


def _apply_line(slide, el: ET.Element, ctx: RenderContext) -> None:
    x1_px = _px(el.attrib.get("x1"))
    y1_px = _px(el.attrib.get("y1"))
    x2_px = _px(el.attrib.get("x2"))
    y2_px = _px(el.attrib.get("y2"))

    conn = slide.shapes.add_connector(
        MSO_CONNECTOR.STRAIGHT,
        Pt(ctx.pt_x(x1_px)),
        Pt(ctx.pt_y(y1_px)),
        Pt(ctx.pt_x(x2_px)),
        Pt(ctx.pt_y(y2_px)),
    )
    _apply_stroke(
        conn,
        el,
        ctx,
        max(abs(x2_px - x1_px), 1.0),
        max(abs(y2_px - y1_px), 1.0),
        default_stroke="#000000",
    )
    _apply_shadow(conn, _get_attr(el, "filter"), ctx)


def _apply_circle(slide, el: ET.Element, ctx: RenderContext) -> None:
    cx = _px(el.attrib.get("cx"))
    cy = _px(el.attrib.get("cy"))
    r = _px(el.attrib.get("r"))
    if r <= 0:
        return
    _add_oval(slide, el, ctx, cx, cy, r, r)


def _apply_ellipse(slide, el: ET.Element, ctx: RenderContext) -> None:
    cx = _px(el.attrib.get("cx"))
    cy = _px(el.attrib.get("cy"))
    rx = _px(el.attrib.get("rx"))
    ry = _px(el.attrib.get("ry"))
    if rx <= 0 or ry <= 0:
        return
    _add_oval(slide, el, ctx, cx, cy, rx, ry)


def _add_oval(
    slide, el: ET.Element, ctx: RenderContext, cx: float, cy: float, rx: float, ry: float
) -> None:
    w = 2.0 * rx
    h = 2.0 * ry
    shape = slide.shapes.add_shape(
        MSO_SHAPE.OVAL,
        Pt(ctx.pt_x(cx - rx)),
        Pt(ctx.pt_y(cy - ry)),
        Pt(ctx.pt_len(w)),
        Pt(ctx.pt_len(h)),
    )
    fill_val = _get_attr(el, "fill", ctx.inherited_fill)
    opacity_val = _get_attr(el, "fill-opacity") or _get_attr(el, "opacity")
    has_fill = _apply_fill(shape, fill_val, opacity_val, ctx, w, h)
    _apply_stroke(shape, el, ctx, w, h)
    filter_val = _get_attr(el, "filter") or (ctx.inherited_filter if has_fill else None)
    _apply_shadow(shape, filter_val, ctx)


def _apply_polygon(slide, el: ET.Element, ctx: RenderContext) -> None:
    raw_pts = el.attrib.get("points", "").strip()
    coords_px: list[tuple[float, float]] = []
    nums = [float(x) for x in re.split(r"[\s,]+", raw_pts) if x]
    for i in range(0, len(nums) - 1, 2):
        coords_px.append((nums[i], nums[i + 1]))
    if len(coords_px) < 3:
        return

    xs = [p[0] for p in coords_px]
    ys = [p[1] for p in coords_px]
    w = max(max(xs) - min(xs), 1.0)
    h = max(max(ys) - min(ys), 1.0)

    builder = slide.shapes.build_freeform(Pt(ctx.pt_x(coords_px[0][0])), Pt(ctx.pt_y(coords_px[0][1])))
    builder.add_line_segments([Pt(ctx.pt_x(x)), Pt(ctx.pt_y(y))] for x, y in coords_px[1:])
    shape = builder.convert_to_shape()

    fill_val = _get_attr(el, "fill", ctx.inherited_fill)
    opacity_val = _get_attr(el, "fill-opacity") or _get_attr(el, "opacity")
    has_fill = _apply_fill(shape, fill_val, opacity_val, ctx, w, h)
    _apply_stroke(shape, el, ctx, w, h)
    filter_val = _get_attr(el, "filter") or (ctx.inherited_filter if has_fill else None)
    _apply_shadow(shape, filter_val, ctx)


# ---------------------------------------------------------------------------
# SVG <path> parser & DrawingML custGeom compiler
# ---------------------------------------------------------------------------

_NUM_RE = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")


class _PathReader:
    """Cursor-based SVG path data reader (handles compact arc flags like 0110)."""

    def __init__(self, d: str) -> None:
        self.d = d
        self.pos = 0
        self.n = len(d)

    def _skip_ws_comma(self) -> None:
        while self.pos < self.n and self.d[self.pos] in " \t\r\n,":
            self.pos += 1

    def has_more(self) -> bool:
        self._skip_ws_comma()
        return self.pos < self.n

    def peek_is_cmd(self) -> bool:
        self._skip_ws_comma()
        return self.pos < self.n and self.d[self.pos].isalpha()

    def read_cmd(self) -> str:
        self._skip_ws_comma()
        ch = self.d[self.pos]
        self.pos += 1
        return ch

    def read_num(self) -> float:
        self._skip_ws_comma()
        m = _NUM_RE.match(self.d, self.pos)
        if not m:
            raise ValueError(f"Invalid SVG path number at pos {self.pos}: {self.d[self.pos:self.pos+16]!r}")
        self.pos = m.end()
        return float(m.group(0))

    def read_flag(self) -> int:
        self._skip_ws_comma()
        ch = self.d[self.pos]
        if ch not in ("0", "1"):
            raise ValueError(f"Invalid SVG arc flag at pos {self.pos}: {ch!r}")
        self.pos += 1
        return int(ch)


def _arc_to_cubics(
    x1: float,
    y1: float,
    rx_in: float,
    ry_in: float,
    phi_deg: float,
    large_arc: int,
    sweep: int,
    x2: float,
    y2: float,
) -> list[tuple[tuple[float, float], tuple[float, float], tuple[float, float]]]:
    """Convert SVG elliptical arc to cubic Bezier segments (W3C SVG F.6.5/F.6.6)."""
    if abs(x1 - x2) < 1e-9 and abs(y1 - y2) < 1e-9:
        return []
    rx = abs(rx_in)
    ry = abs(ry_in)
    if rx < 1e-9 or ry < 1e-9:
        # Degenerate arc -> straight line represented as cubic
        return [((x1, y1), (x2, y2), (x2, y2))]

    phi = math.radians(phi_deg % 360.0)
    cos_phi = math.cos(phi)
    sin_phi = math.sin(phi)

    dx2 = (x1 - x2) / 2.0
    dy2 = (y1 - y2) / 2.0
    x1p = cos_phi * dx2 + sin_phi * dy2
    y1p = -sin_phi * dx2 + cos_phi * dy2

    lam = (x1p * x1p) / (rx * rx) + (y1p * y1p) / (ry * ry)
    if lam > 1.0:
        s_lam = math.sqrt(lam)
        rx *= s_lam
        ry *= s_lam

    rx2 = rx * rx
    ry2 = ry * ry
    x1p2 = x1p * x1p
    y1p2 = y1p * y1p

    denom = rx2 * y1p2 + ry2 * x1p2
    if denom < 1e-12:
        return [((x1, y1), (x2, y2), (x2, y2))]

    num = max(0.0, rx2 * ry2 - rx2 * y1p2 - ry2 * x1p2)
    factor = math.sqrt(num / denom)
    if large_arc == sweep:
        factor = -factor

    cxp = factor * (rx * y1p) / ry
    cyp = factor * (-ry * x1p) / rx

    cx = cos_phi * cxp - sin_phi * cyp + (x1 + x2) / 2.0
    cy = sin_phi * cxp + cos_phi * cyp + (y1 + y2) / 2.0

    def vec_angle(ux: float, uy: float, vx: float, vy: float) -> float:
        dot = ux * vx + uy * vy
        mag = math.hypot(ux, uy) * math.hypot(vx, vy)
        if mag < 1e-12:
            return 0.0
        cos_v = max(-1.0, min(1.0, dot / mag))
        ang = math.acos(cos_v)
        if ux * vy - uy * vx < 0:
            ang = -ang
        return ang

    vx1 = (x1p - cxp) / rx
    vy1 = (y1p - cyp) / ry
    vx2 = (-x1p - cxp) / rx
    vy2 = (-y1p - cyp) / ry

    theta1 = vec_angle(1.0, 0.0, vx1, vy1)
    dtheta = vec_angle(vx1, vy1, vx2, vy2)
    if sweep == 0 and dtheta > 0:
        dtheta -= 2.0 * math.pi
    elif sweep == 1 and dtheta < 0:
        dtheta += 2.0 * math.pi

    segs = max(1, int(math.ceil(abs(dtheta) / (math.pi / 2.0))))
    delta = dtheta / segs
    alpha = (4.0 / 3.0) * math.tan(delta / 4.0)

    def map_pt(px: float, py: float) -> tuple[float, float]:
        return (
            cx + cos_phi * rx * px - sin_phi * ry * py,
            cy + sin_phi * rx * px + cos_phi * ry * py,
        )

    cubics: list[tuple[tuple[float, float], tuple[float, float], tuple[float, float]]] = []
    t = theta1
    for _ in range(segs):
        t2 = t + delta
        c1, s1 = math.cos(t), math.sin(t)
        c2, s2 = math.cos(t2), math.sin(t2)
        p1 = map_pt(c1 - alpha * s1, s1 + alpha * c1)
        p2 = map_pt(c2 + alpha * s2, s2 - alpha * c2)
        p3 = map_pt(c2, s2)
        cubics.append((p1, p2, p3))
        t = t2
    return cubics


def _parse_svg_path(d: str) -> list[tuple[str, tuple[tuple[float, float], ...]]]:
    """Parse SVG path `d` into absolute DrawingML-ready segments."""
    reader = _PathReader(d)
    segs: list[tuple[str, tuple[tuple[float, float], ...]]] = []
    cur_x = 0.0
    cur_y = 0.0
    start_x = 0.0
    start_y = 0.0
    last_cubic_ctrl: tuple[float, float] | None = None
    last_quad_ctrl: tuple[float, float] | None = None
    cmd = ""

    while reader.has_more():
        if reader.peek_is_cmd():
            cmd = reader.read_cmd()
        elif cmd == "M":
            cmd = "L"
        elif cmd == "m":
            cmd = "l"

        if cmd in ("Z", "z"):
            segs.append(("close", ()))
            cur_x, cur_y = start_x, start_y
            last_cubic_ctrl = None
            last_quad_ctrl = None
            continue

        rel = cmd.islower()
        ucmd = cmd.upper()

        if ucmd == "M":
            x = reader.read_num() + (cur_x if rel else 0.0)
            y = reader.read_num() + (cur_y if rel else 0.0)
            segs.append(("moveTo", ((x, y),)))
            cur_x, cur_y = x, y
            start_x, start_y = x, y
            last_cubic_ctrl = None
            last_quad_ctrl = None
            cmd = "l" if rel else "L"
        elif ucmd == "L":
            x = reader.read_num() + (cur_x if rel else 0.0)
            y = reader.read_num() + (cur_y if rel else 0.0)
            segs.append(("lnTo", ((x, y),)))
            cur_x, cur_y = x, y
            last_cubic_ctrl = None
            last_quad_ctrl = None
        elif ucmd == "H":
            x = reader.read_num() + (cur_x if rel else 0.0)
            segs.append(("lnTo", ((x, cur_y),)))
            cur_x = x
            last_cubic_ctrl = None
            last_quad_ctrl = None
        elif ucmd == "V":
            y = reader.read_num() + (cur_y if rel else 0.0)
            segs.append(("lnTo", ((cur_x, y),)))
            cur_y = y
            last_cubic_ctrl = None
            last_quad_ctrl = None
        elif ucmd == "C":
            x1 = reader.read_num() + (cur_x if rel else 0.0)
            y1 = reader.read_num() + (cur_y if rel else 0.0)
            x2 = reader.read_num() + (cur_x if rel else 0.0)
            y2 = reader.read_num() + (cur_y if rel else 0.0)
            x = reader.read_num() + (cur_x if rel else 0.0)
            y = reader.read_num() + (cur_y if rel else 0.0)
            segs.append(("cubicBezTo", ((x1, y1), (x2, y2), (x, y))))
            last_cubic_ctrl = (x2, y2)
            last_quad_ctrl = None
            cur_x, cur_y = x, y
        elif ucmd == "S":
            if last_cubic_ctrl is not None:
                x1 = 2.0 * cur_x - last_cubic_ctrl[0]
                y1 = 2.0 * cur_y - last_cubic_ctrl[1]
            else:
                x1, y1 = cur_x, cur_y
            x2 = reader.read_num() + (cur_x if rel else 0.0)
            y2 = reader.read_num() + (cur_y if rel else 0.0)
            x = reader.read_num() + (cur_x if rel else 0.0)
            y = reader.read_num() + (cur_y if rel else 0.0)
            segs.append(("cubicBezTo", ((x1, y1), (x2, y2), (x, y))))
            last_cubic_ctrl = (x2, y2)
            last_quad_ctrl = None
            cur_x, cur_y = x, y
        elif ucmd == "Q":
            x1 = reader.read_num() + (cur_x if rel else 0.0)
            y1 = reader.read_num() + (cur_y if rel else 0.0)
            x = reader.read_num() + (cur_x if rel else 0.0)
            y = reader.read_num() + (cur_y if rel else 0.0)
            segs.append(("quadBezTo", ((x1, y1), (x, y))))
            last_quad_ctrl = (x1, y1)
            last_cubic_ctrl = None
            cur_x, cur_y = x, y
        elif ucmd == "T":
            if last_quad_ctrl is not None:
                x1 = 2.0 * cur_x - last_quad_ctrl[0]
                y1 = 2.0 * cur_y - last_quad_ctrl[1]
            else:
                x1, y1 = cur_x, cur_y
            x = reader.read_num() + (cur_x if rel else 0.0)
            y = reader.read_num() + (cur_y if rel else 0.0)
            segs.append(("quadBezTo", ((x1, y1), (x, y))))
            last_quad_ctrl = (x1, y1)
            last_cubic_ctrl = None
            cur_x, cur_y = x, y
        elif ucmd == "A":
            rx = reader.read_num()
            ry = reader.read_num()
            x_rot = reader.read_num()
            large_arc = reader.read_flag()
            sweep = reader.read_flag()
            x = reader.read_num() + (cur_x if rel else 0.0)
            y = reader.read_num() + (cur_y if rel else 0.0)
            for p1, p2, p3 in _arc_to_cubics(cur_x, cur_y, rx, ry, x_rot, large_arc, sweep, x, y):
                segs.append(("cubicBezTo", (p1, p2, p3)))
            cur_x, cur_y = x, y
            last_cubic_ctrl = None
            last_quad_ctrl = None
        else:
            break

    return segs


def _apply_path(slide, el: ET.Element, ctx: RenderContext) -> None:
    d = el.attrib.get("d", "").strip()
    if not d:
        return
    segs = _parse_svg_path(d)
    pts = [pt for _, pt_tuple in segs for pt in pt_tuple]
    if not pts:
        return

    min_x = min(p[0] for p in pts)
    max_x = max(p[0] for p in pts)
    min_y = min(p[1] for p in pts)
    max_y = max(p[1] for p in pts)

    # Guard against 1D horizontal/vertical paths (zero-width or zero-height bbox)
    w_px = max(max_x - min_x, 1.0)
    h_px = max(max_y - min_y, 1.0)

    shape = slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE,
        Pt(ctx.pt_x(min_x)),
        Pt(ctx.pt_y(min_y)),
        Pt(ctx.pt_len(w_px)),
        Pt(ctx.pt_len(h_px)),
    )

    sp_pr = shape._element.spPr
    for old_geom in sp_pr.findall(f"{{{A_NS}}}prstGeom"):
        sp_pr.remove(old_geom)
    for old_geom in sp_pr.findall(f"{{{A_NS}}}custGeom"):
        sp_pr.remove(old_geom)

    cust_geom = etree.SubElement(sp_pr, f"{{{A_NS}}}custGeom")
    etree.SubElement(cust_geom, f"{{{A_NS}}}avLst")
    etree.SubElement(cust_geom, f"{{{A_NS}}}gdLst")
    etree.SubElement(cust_geom, f"{{{A_NS}}}ahLst")
    etree.SubElement(cust_geom, f"{{{A_NS}}}cxnLst")
    rect_el = etree.SubElement(cust_geom, f"{{{A_NS}}}rect")
    rect_el.set("l", "0")
    rect_el.set("t", "0")
    rect_el.set("r", "r")
    rect_el.set("b", "b")

    w_emu = max(1, int(round(ctx.pt_len(w_px) * PT_TO_EMU)))
    h_emu = max(1, int(round(ctx.pt_len(h_px) * PT_TO_EMU)))
    path_lst = etree.SubElement(cust_geom, f"{{{A_NS}}}pathLst")
    dml_path = etree.SubElement(path_lst, f"{{{A_NS}}}path")
    dml_path.set("w", str(w_emu))
    dml_path.set("h", str(h_emu))

    for op, pt_tuple in segs:
        op_el = etree.SubElement(dml_path, f"{{{A_NS}}}{op}")
        for px, py in pt_tuple:
            pt_el = etree.SubElement(op_el, f"{{{A_NS}}}pt")
            lx = int(round(ctx.pt_len(px - min_x) * PT_TO_EMU))
            ly = int(round(ctx.pt_len(py - min_y) * PT_TO_EMU))
            pt_el.set("x", str(lx))
            pt_el.set("y", str(ly))

    fill_val = _get_attr(el, "fill", ctx.inherited_fill)
    opacity_val = _get_attr(el, "fill-opacity") or _get_attr(el, "opacity")
    has_fill = _apply_fill(shape, fill_val, opacity_val, ctx, w_px, h_px)
    if not has_fill:
        dml_path.set("fill", "none")

    _apply_stroke(shape, el, ctx, w_px, h_px)
    filter_val = _get_attr(el, "filter") or (ctx.inherited_filter if has_fill else None)
    _apply_shadow(shape, filter_val, ctx)


def _style_run(
    run,
    text: str,
    font_size_pt: float,
    bold: bool,
    fill_rgb: RGBColor,
    baseline_shift: str | None = None,
) -> None:
    run.text = text
    run.font.name = DEFAULT_FONT
    run.font.size = Pt(font_size_pt)
    run.font.bold = bold
    run.font.color.rgb = fill_rgb

    if baseline_shift == "super":
        r_pr = run._r.get_or_add_rPr()
        r_pr.set("baseline", "30000")
    elif baseline_shift == "sub":
        r_pr = run._r.get_or_add_rPr()
        r_pr.set("baseline", "-25000")


def _apply_text(slide, el: ET.Element, ctx: RenderContext) -> None:
    x_px = _px(el.attrib.get("x"))
    y_px = _px(el.attrib.get("y"))
    font_size_px = _px(_get_attr(el, "font-size"), 16.0)
    font_size_pt = ctx.pt_len(font_size_px)
    bold = _is_bold(_get_attr(el, "font-weight"))
    base_rgb = _rgb(_get_attr(el, "fill")) or RGBColor(0x00, 0x00, 0x00)
    anchor = _get_attr(el, "text-anchor", "start")

    # Convert SVG baseline y to PowerPoint textbox top
    top_pt = ctx.pt_y(y_px - 0.88 * font_size_px)
    height_pt = max(12.0, 1.35 * font_size_pt)
    x_pt = ctx.pt_x(x_px)
    slide_w_pt = ctx.slide_w_px * PX_TO_PT

    if anchor == "middle":
        half_w = max(40.0, min(x_pt, slide_w_pt - x_pt))
        left_pt = x_pt - half_w
        width_pt = 2.0 * half_w
        align = PP_ALIGN.CENTER
    elif anchor == "end":
        left_pt = 0.0
        width_pt = max(40.0, x_pt)
        align = PP_ALIGN.RIGHT
    else:
        left_pt = x_pt
        width_pt = max(40.0, slide_w_pt - x_pt)
        align = PP_ALIGN.LEFT

    tb = slide.shapes.add_textbox(Pt(left_pt), Pt(top_pt), Pt(width_pt), Pt(height_pt))
    tf = tb.text_frame
    tf.word_wrap = False
    tf.vertical_anchor = MSO_ANCHOR.TOP
    tf.margin_left = Pt(0)
    tf.margin_right = Pt(0)
    tf.margin_top = Pt(0)
    tf.margin_bottom = Pt(0)

    p = tf.paragraphs[0]
    p.alignment = align

    if el.text:
        _style_run(p.add_run(), el.text, font_size_pt, bold, base_rgb)

    for child in el:
        tag = _local_tag(child)
        if tag == "tspan":
            c_size_pt = ctx.pt_len(_px(_get_attr(child, "font-size"), font_size_px))
            c_rgb = _rgb(_get_attr(child, "fill")) or base_rgb
            w_attr = _get_attr(child, "font-weight")
            c_bold = _is_bold(w_attr) if w_attr is not None else bold
            b_shift = _get_attr(child, "baseline-shift")
            if child.text:
                _style_run(p.add_run(), child.text, c_size_pt, c_bold, c_rgb, b_shift)
        if child.tail:
            _style_run(p.add_run(), child.tail, font_size_pt, bold, base_rgb)


def _walk_elements(slide, parent: ET.Element, ctx: RenderContext) -> None:
    """Recursively render SVG elements, accumulating <g> offsets and inherited styles."""
    for el in parent:
        tag = _local_tag(el)
        if tag in ("defs", "style", "title", "desc", "metadata"):
            continue
        if tag == "g":
            dx, dy = _parse_translate(el.attrib.get("transform"))
            child_ctx = RenderContext(
                slide_w_px=ctx.slide_w_px,
                defs=ctx.defs,
                scale=ctx.scale,
                offset_x=ctx.offset_x + dx * ctx.scale,
                offset_y=ctx.offset_y + dy * ctx.scale,
                inherited_filter=_get_attr(el, "filter") or ctx.inherited_filter,
                inherited_fill=_get_attr(el, "fill") or ctx.inherited_fill,
                inherited_stroke=_get_attr(el, "stroke") or ctx.inherited_stroke,
                inherited_stroke_width=_get_attr(el, "stroke-width") or ctx.inherited_stroke_width,
            )
            _walk_elements(slide, el, child_ctx)
        elif tag == "rect":
            _apply_rect(slide, el, ctx)
        elif tag == "line":
            _apply_line(slide, el, ctx)
        elif tag == "circle":
            _apply_circle(slide, el, ctx)
        elif tag == "ellipse":
            _apply_ellipse(slide, el, ctx)
        elif tag == "polygon":
            _apply_polygon(slide, el, ctx)
        elif tag == "path":
            _apply_path(slide, el, ctx)
        elif tag == "text":
            _apply_text(slide, el, ctx)


def resolve_svg_inputs(raw_inputs: list[str], sort_mode: str = "input") -> list[Path]:
    """Expand files/directories into an ordered, deduplicated list of SVG paths."""
    collected: list[Path] = []
    seen: set[Path] = set()

    for item in raw_inputs:
        p = Path(item)
        if not p.exists():
            raise FileNotFoundError(f"Input path does not exist: {p}")

        if p.is_dir():
            dir_svgs = [
                f for f in p.iterdir()
                if f.is_file() and f.suffix.lower() == ".svg"
            ]
            if not dir_svgs:
                raise FileNotFoundError(f"No .svg files found in directory: {p}")
            if sort_mode == "mtime":
                dir_svgs.sort(key=lambda f: f.stat().st_mtime)
            else:
                dir_svgs.sort(key=_natural_key)
            candidates = dir_svgs
        elif p.is_file():
            if p.suffix.lower() != ".svg":
                raise ValueError(f"Not an .svg file: {p}")
            candidates = [p]
        else:
            raise ValueError(f"Unsupported input path: {p}")

        for c in candidates:
            resolved = c.resolve()
            if resolved not in seen:
                seen.add(resolved)
                collected.append(resolved)

    if sort_mode == "name":
        collected.sort(key=_natural_key)
    elif sort_mode == "mtime":
        collected.sort(key=lambda f: f.stat().st_mtime)

    return collected


def resolve_output_path(
    raw_inputs: list[str], svg_files: list[Path], output_arg: str | None
) -> Path:
    """Determine output PPTX path, defaulting to the SVG sibling directory."""
    if output_arg:
        return Path(output_arg).resolve()

    if len(raw_inputs) == 1:
        single = Path(raw_inputs[0]).resolve()
        if single.is_dir():
            return single / f"{single.name}.pptx"
        return single.with_suffix(".pptx")

    all_files = all(Path(item).is_file() for item in raw_inputs)
    if all_files:
        first = svg_files[0]
        return first.parent / f"{first.stem}_merged.pptx"

    return svg_files[0].parent / "presentation.pptx"


def convert_svgs(
    svg_files: list[Path],
    output_pptx: Path,
    slide_w_px: float | None = None,
    slide_h_px: float | None = None,
) -> None:
    """Convert resolved SVG files into a single editable PPTX file."""
    roots = [ET.parse(p).getroot() for p in svg_files]
    _, _, first_w, first_h = _parse_viewbox(roots[0])

    target_w_px = slide_w_px if slide_w_px and slide_w_px > 0 else first_w
    target_h_px = slide_h_px if slide_h_px and slide_h_px > 0 else first_h

    prs = Presentation()
    prs.slide_width = Pt(target_w_px * PX_TO_PT)
    prs.slide_height = Pt(target_h_px * PX_TO_PT)
    blank_layout = prs.slide_layouts[6]

    for root in roots:
        vb_x, vb_y, svg_w, svg_h = _parse_viewbox(root)
        scale = min(target_w_px / svg_w, target_h_px / svg_h)
        offset_x = (target_w_px - svg_w * scale) / 2.0 - vb_x * scale
        offset_y = (target_h_px - svg_h * scale) / 2.0 - vb_y * scale

        ctx = RenderContext(
            slide_w_px=target_w_px,
            defs=_collect_defs(root),
            scale=scale,
            offset_x=offset_x,
            offset_y=offset_y,
        )
        slide = prs.slides.add_slide(blank_layout)
        _walk_elements(slide, root, ctx)

    output_pptx.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(output_pptx))
    print(f"Saved {len(svg_files)} slide(s) to {output_pptx}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Convert single, multiple, or a folder of SVG files into an editable PPTX."
    )
    parser.add_argument(
        "inputs",
        nargs="+",
        help="One or more SVG files and/or directories containing .svg files.",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Output .pptx path (defaults to the SVG sibling directory).",
    )
    parser.add_argument(
        "--sort",
        choices=["input", "name", "mtime"],
        default="input",
        help="Sort order for collected SVGs (default: input; folders always sort naturally by name).",
    )
    parser.add_argument("--width", type=float, default=None, help="Override slide width in px.")
    parser.add_argument("--height", type=float, default=None, help="Override slide height in px.")

    args = parser.parse_args(argv)
    try:
        svg_files = resolve_svg_inputs(args.inputs, sort_mode=args.sort)
        output_path = resolve_output_path(args.inputs, svg_files, args.output)
        convert_svgs(svg_files, output_path, slide_w_px=args.width, slide_h_px=args.height)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
