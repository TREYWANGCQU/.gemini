# plugins/document-publishing/skills/svg-to-pptx/scripts/svg_to_pptx.py
"""Convert one, multiple, or a folder of SVG files to an editable PPTX."""

from __future__ import annotations

import argparse
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from lxml import etree
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Pt

PX_TO_PT = 0.75  # 96 DPI px -> 72 DPI pt (1280px -> 960pt = 13.333in)
DEFAULT_W_PX = 1280.0
DEFAULT_H_PX = 720.0
DEFAULT_FONT = "Noto Sans SC"

A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"


@dataclass(frozen=True)
class RenderContext:
    """Coordinate transform context for mapping SVG px to PPTX pt."""

    slide_w_px: float
    scale: float = 1.0
    offset_x: float = 0.0
    offset_y: float = 0.0

    def pt_x(self, px: float) -> float:
        return (px * self.scale + self.offset_x) * PX_TO_PT

    def pt_y(self, px: float) -> float:
        return (px * self.scale + self.offset_y) * PX_TO_PT

    def pt_len(self, px: float) -> float:
        return px * self.scale * PX_TO_PT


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


def _rgb(hex_color: str | None) -> RGBColor | None:
    if not hex_color:
        return None
    c = hex_color.strip().lower()
    if c in ("none", "transparent", ""):
        return None
    if c.startswith("#"):
        if len(c) == 7:
            return RGBColor.from_string(c[1:].upper())
        if len(c) == 4:
            expanded = "".join(ch * 2 for ch in c[1:])
            return RGBColor.from_string(expanded.upper())
    return None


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


def _set_line_dash(line_obj) -> None:
    """Apply dashed line style via DrawingML prstDash."""
    ln = line_obj._get_or_add_ln()
    for old in ln.findall(f"{{{A_NS}}}prstDash"):
        ln.remove(old)
    prst = etree.SubElement(ln, f"{{{A_NS}}}prstDash")
    prst.set("val", "dash")


def _apply_rect(slide, el: ET.Element, ctx: RenderContext) -> None:
    a = el.attrib
    x = _px(a.get("x"))
    y = _px(a.get("y"))
    w = _px(a.get("width"))
    h = _px(a.get("height"))
    rx = _px(a.get("rx"), 0.0)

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

    fill_rgb = _rgb(a.get("fill"))
    if fill_rgb is not None:
        shape.fill.solid()
        shape.fill.fore_color.rgb = fill_rgb
        alpha = a.get("fill-opacity") or a.get("opacity")
        if alpha is not None:
            _set_fill_alpha(shape, float(alpha))
    else:
        shape.fill.background()

    stroke_rgb = _rgb(a.get("stroke"))
    if stroke_rgb is not None:
        shape.line.color.rgb = stroke_rgb
        shape.line.width = Pt(ctx.pt_len(_px(a.get("stroke-width"), 1.0)))
        if "stroke-dasharray" in a:
            _set_line_dash(shape.line)
    else:
        shape.line.fill.background()

    shape.shadow.inherit = False


def _apply_line(slide, el: ET.Element, ctx: RenderContext) -> None:
    a = el.attrib
    x1 = ctx.pt_x(_px(a.get("x1")))
    y1 = ctx.pt_y(_px(a.get("y1")))
    x2 = ctx.pt_x(_px(a.get("x2")))
    y2 = ctx.pt_y(_px(a.get("y2")))

    conn = slide.shapes.add_connector(
        MSO_CONNECTOR.STRAIGHT, Pt(x1), Pt(y1), Pt(x2), Pt(y2)
    )
    stroke_rgb = _rgb(a.get("stroke")) or RGBColor(0x00, 0x00, 0x00)
    conn.line.color.rgb = stroke_rgb
    conn.line.width = Pt(ctx.pt_len(_px(a.get("stroke-width"), 1.0)))
    if "stroke-dasharray" in a:
        _set_line_dash(conn.line)
    conn.shadow.inherit = False


def _apply_circle(slide, el: ET.Element, ctx: RenderContext) -> None:
    a = el.attrib
    cx = _px(a.get("cx"))
    cy = _px(a.get("cy"))
    r = _px(a.get("r"))
    shape = slide.shapes.add_shape(
        MSO_SHAPE.OVAL,
        Pt(ctx.pt_x(cx - r)),
        Pt(ctx.pt_y(cy - r)),
        Pt(ctx.pt_len(2 * r)),
        Pt(ctx.pt_len(2 * r)),
    )
    fill_rgb = _rgb(a.get("fill"))
    if fill_rgb is not None:
        shape.fill.solid()
        shape.fill.fore_color.rgb = fill_rgb
        alpha = a.get("fill-opacity") or a.get("opacity")
        if alpha is not None:
            _set_fill_alpha(shape, float(alpha))
    else:
        shape.fill.background()

    stroke_rgb = _rgb(a.get("stroke"))
    if stroke_rgb is not None:
        shape.line.color.rgb = stroke_rgb
        shape.line.width = Pt(ctx.pt_len(_px(a.get("stroke-width"), 1.0)))
    else:
        shape.line.fill.background()
    shape.shadow.inherit = False


def _apply_polygon(slide, el: ET.Element, ctx: RenderContext) -> None:
    a = el.attrib
    raw_pts = a.get("points", "").strip()
    coords: list[tuple[float, float]] = []
    for pair in re.split(r"\s+", raw_pts):
        if "," in pair:
            px_s, py_s = pair.split(",", 1)
            coords.append((ctx.pt_x(float(px_s)), ctx.pt_y(float(py_s))))
    if len(coords) < 3:
        return

    builder = slide.shapes.build_freeform(Pt(coords[0][0]), Pt(coords[0][1]))
    builder.add_line_segments([Pt(x), Pt(y)] for x, y in coords[1:])
    shape = builder.convert_to_shape()

    fill_rgb = _rgb(a.get("fill"))
    if fill_rgb is not None:
        shape.fill.solid()
        shape.fill.fore_color.rgb = fill_rgb
    else:
        shape.fill.background()
    shape.line.fill.background()
    shape.shadow.inherit = False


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
    a = el.attrib
    x_px = _px(a.get("x"))
    y_px = _px(a.get("y"))
    font_size_px = _px(a.get("font-size"), 16.0)
    font_size_pt = ctx.pt_len(font_size_px)
    bold = _is_bold(a.get("font-weight"))
    base_rgb = _rgb(a.get("fill")) or RGBColor(0x00, 0x00, 0x00)
    anchor = a.get("text-anchor", "start")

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
        tag = child.tag.split("}")[-1]
        if tag == "tspan":
            ca = child.attrib
            c_size_pt = ctx.pt_len(_px(ca.get("font-size"), font_size_px))
            c_rgb = _rgb(ca.get("fill")) or base_rgb
            c_bold = _is_bold(ca.get("font-weight")) if "font-weight" in ca else bold
            b_shift = ca.get("baseline-shift")
            if child.text:
                _style_run(p.add_run(), child.text, c_size_pt, c_bold, c_rgb, b_shift)
        if child.tail:
            _style_run(p.add_run(), child.tail, font_size_pt, bold, base_rgb)


def _walk_elements(slide, parent: ET.Element, ctx: RenderContext) -> None:
    """Recursively render SVG elements, accumulating <g> translate offsets."""
    for el in parent:
        tag = el.tag.split("}")[-1]
        if tag == "g":
            dx, dy = _parse_translate(el.attrib.get("transform"))
            child_ctx = RenderContext(
                slide_w_px=ctx.slide_w_px,
                scale=ctx.scale,
                offset_x=ctx.offset_x + dx * ctx.scale,
                offset_y=ctx.offset_y + dy * ctx.scale,
            )
            _walk_elements(slide, el, child_ctx)
        elif tag == "rect":
            _apply_rect(slide, el, ctx)
        elif tag == "line":
            _apply_line(slide, el, ctx)
        elif tag == "circle":
            _apply_circle(slide, el, ctx)
        elif tag == "polygon":
            _apply_polygon(slide, el, ctx)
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
