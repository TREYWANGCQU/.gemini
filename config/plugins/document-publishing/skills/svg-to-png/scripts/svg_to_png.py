# config/plugins/document-publishing/skills/svg-to-png/scripts/svg_to_png.py
"""Convert SVG/SVGZ files to PNG at a specified width while preserving aspect ratio."""

from __future__ import annotations

import argparse
import gzip
import io
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

try:
    import resvg_py
except ImportError as exc:
    raise SystemExit(
        "Missing dependency 'resvg-py'. Install it with: pip install resvg-py"
    ) from exc

try:
    from PIL import Image
except ImportError as exc:
    raise SystemExit(
        "Missing dependency 'Pillow'. Install it with: pip install Pillow"
    ) from exc

SVG_EXTENSIONS = {".svg", ".svgz"}
CSS_UNIT_TO_PX_96DPI: dict[str, float] = {
    "": 1.0,
    "px": 1.0,
    "pt": 96.0 / 72.0,
    "pc": 16.0,
    "in": 96.0,
    "cm": 96.0 / 2.54,
    "mm": 96.0 / 25.4,
}
_LENGTH_RE = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([a-zA-Z%]*)\s*$")
_VIEWBOX_SPLIT_RE = re.compile(r"[\s,]+")


def parse_css_length_px(raw: str | None) -> float | None:
    """Parse a CSS length attribute into 96-DPI pixels; return None if invalid or relative."""
    if not raw:
        return None
    match = _LENGTH_RE.match(raw)
    if not match:
        return None
    value = float(match.group(1))
    unit = match.group(2).lower()
    if value <= 0 or unit not in CSS_UNIT_TO_PX_96DPI:
        return None
    return value * CSS_UNIT_TO_PX_96DPI[unit]


def parse_viewbox(raw: str | None) -> tuple[float, float] | None:
    """Parse an SVG viewBox attribute into (width, height) if positive and well-formed."""
    if not raw:
        return None
    parts = [p for p in _VIEWBOX_SPLIT_RE.split(raw.strip()) if p]
    if len(parts) != 4:
        return None
    try:
        vb_w = float(parts[2])
        vb_h = float(parts[3])
    except ValueError:
        return None
    if vb_w <= 0 or vb_h <= 0:
        return None
    return vb_w, vb_h


def read_svg_root(svg_path: Path) -> ET.Element:
    """Read and parse the root XML element from an .svg or .svgz file."""
    if svg_path.suffix.lower() == ".svgz":
        with gzip.open(svg_path, "rb") as fh:
            data = fh.read()
    else:
        data = svg_path.read_bytes()
    return ET.fromstring(data)


def parse_svg_intrinsic_size(svg_path: Path) -> tuple[float, float]:
    """Extract positive intrinsic (width, height) in pixels from an SVG file.

    Uses viewBox aspect ratio when width/height are omitted or percentage-based,
    and falls back to explicit width/height attributes converted at 96 DPI.
    """
    root = read_svg_root(svg_path)
    vb_size = parse_viewbox(root.attrib.get("viewBox"))
    attr_w = parse_css_length_px(root.attrib.get("width"))
    attr_h = parse_css_length_px(root.attrib.get("height"))

    if attr_w is not None and attr_h is not None:
        return attr_w, attr_h
    if vb_size is not None:
        vb_w, vb_h = vb_size
        if attr_w is not None:
            return attr_w, attr_w * (vb_h / vb_w)
        if attr_h is not None:
            return attr_h * (vb_w / vb_h), attr_h
        return vb_w, vb_h

    raise ValueError(
        f"Cannot determine intrinsic dimensions for '{svg_path}': "
        "missing valid positive 'viewBox' or 'width'/'height' attributes."
    )


def resolve_inputs(raw_inputs: list[str], recursive: bool) -> list[Path]:
    """Expand file and directory arguments into a deduplicated list of SVG paths."""
    resolved: list[Path] = []
    seen: set[Path] = set()

    for raw in raw_inputs:
        path = Path(raw).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"Input path does not exist: {raw}")
        if path.is_dir():
            iterator = path.rglob("*") if recursive else path.iterdir()
            candidates = sorted(
                (p for p in iterator if p.is_file() and p.suffix.lower() in SVG_EXTENSIONS),
                key=lambda p: p.name.lower(),
            )
            if not candidates:
                raise ValueError(f"No SVG files found in directory: {raw}")
            for candidate in candidates:
                if candidate not in seen:
                    seen.add(candidate)
                    resolved.append(candidate)
        elif path.is_file():
            if path.suffix.lower() not in SVG_EXTENSIONS:
                raise ValueError(f"Unsupported file extension (expected .svg/.svgz): {raw}")
            if path not in seen:
                seen.add(path)
                resolved.append(path)
        else:
            raise ValueError(f"Unsupported input path type: {raw}")

    return resolved


def resolve_output_path(
    svg_path: Path,
    output_arg: Path | None,
    single_file_mode: bool,
) -> Path:
    """Determine the target PNG path for a given SVG input."""
    if output_arg is None:
        return svg_path.with_suffix(".png")

    if single_file_mode and output_arg.suffix.lower() == ".png":
        return output_arg

    return output_arg / f"{svg_path.stem}.png"


def convert_svg_to_png(
    svg_path: Path,
    output_path: Path,
    target_width: int,
    background: str | None = None,
    font_dirs: list[str] | None = None,
    overwrite: bool = False,
) -> tuple[int, int]:
    """Render an SVG file to PNG at target_width while preserving aspect ratio."""
    if target_width <= 0:
        raise ValueError(f"Target width must be a positive integer, got: {target_width}")

    if output_path.exists() and not overwrite:
        raise FileExistsError(
            f"Output file already exists (pass --overwrite to replace): {output_path}"
        )

    intrinsic_w, intrinsic_h = parse_svg_intrinsic_size(svg_path)
    expected_h = max(1, round(target_width * (intrinsic_h / intrinsic_w)))

    bg_arg = None if background in (None, "", "transparent", "none") else background
    png_bytes = resvg_py.svg_to_bytes(
        svg_path=str(svg_path),
        width=target_width,
        dpi=96.0,
        background=bg_arg,
        resources_dir=str(svg_path.parent),
        font_dirs=font_dirs,
    )

    with Image.open(io.BytesIO(png_bytes)) as img:
        actual_w, actual_h = img.size

    if actual_w != target_width or abs(actual_h - expected_h) > 1:
        raise RuntimeError(
            f"Rendered dimensions ({actual_w}x{actual_h}) deviated from expected "
            f"aspect-ratio target ({target_width}x{expected_h}) for '{svg_path}'."
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(png_bytes)
    return actual_w, actual_h


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Convert SVG/SVGZ files to PNG at a specified width while preserving aspect ratio."
    )
    parser.add_argument(
        "inputs",
        nargs="+",
        help="One or more SVG/SVGZ files or directories containing SVG files.",
    )
    parser.add_argument(
        "-w",
        "--width",
        type=int,
        default=1920,
        help="Target output PNG width in pixels (default: 1920). Height is scaled proportionally.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output PNG file (single input only) or output directory.",
    )
    parser.add_argument(
        "--bg",
        "--background",
        dest="background",
        default=None,
        help="Optional CSS background color (e.g. '#ffffff', 'white'). Default: transparent.",
    )
    parser.add_argument(
        "--font-dir",
        action="append",
        dest="font_dirs",
        default=None,
        help="Additional directory containing .ttf/.otf fonts (can be repeated).",
    )
    parser.add_argument(
        "-r",
        "--recursive",
        action="store_true",
        help="Recursively scan input directories for SVG files.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing PNG output files.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        svg_files = resolve_inputs(args.inputs, recursive=args.recursive)
        single_file_mode = len(svg_files) == 1 and Path(args.inputs[0]).expanduser().is_file()

        if args.output is not None and not single_file_mode and args.output.suffix.lower() == ".png":
            raise ValueError(
                "When converting multiple SVGs or a directory, -o/--output must be a directory."
            )

        for svg_path in svg_files:
            out_path = resolve_output_path(svg_path, args.output, single_file_mode)
            w, h = convert_svg_to_png(
                svg_path=svg_path,
                output_path=out_path,
                target_width=args.width,
                background=args.background,
                font_dirs=args.font_dirs,
                overwrite=args.overwrite,
            )
            print(f"[OK] {svg_path.name} -> {out_path} ({w}x{h})")
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
