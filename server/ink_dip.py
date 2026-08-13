"""Ink-well keep-out analysis and auto-dip checkpoint planning."""

from __future__ import annotations

from pathlib import Path
import copy
import math
import os
import xml.etree.ElementTree as ET


INCH_TO_MM = 25.4
AXIDRAW_MAX_SPEED_IN_S = 8.6979
DEFAULT_AUTO_DIP_MAX_EFFECTIVE_SPEED_MM_S = float(
    os.environ.get("PLOTTER_AUTO_DIP_MAX_EFFECTIVE_SPEED_MM_S", "30")
)
DEFAULT_AUTO_DIP_STROKE_OVERHEAD_S = float(
    os.environ.get("PLOTTER_AUTO_DIP_STROKE_OVERHEAD_S", "0.5")
)
INKSCAPE_NAMESPACE = "http://www.inkscape.org/namespaces/inkscape"


def parse_plob_polylines(path: Path) -> list[list[tuple[float, float]]]:
    """Read an AxiDraw PLOB digest and return ordered polylines in millimetres."""
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise ValueError(f"Invalid AxiDraw plot digest: {exc}") from exc

    polylines: list[list[tuple[float, float]]] = []
    for element in root.iter():
        if _local_name(element.tag) != "polyline":
            continue
        points = _parse_points(element.attrib.get("points", ""))
        if len(points) >= 2:
            polylines.append(points)

    if not polylines:
        raise ValueError("AxiDraw plot digest contains no drawable polylines")
    return polylines


def effective_pen_down_speed_mm_s(
    speed_pendown: int,
    *,
    max_effective_speed_mm_s: float = DEFAULT_AUTO_DIP_MAX_EFFECTIVE_SPEED_MM_S,
) -> tuple[float, float]:
    """Return (estimated_mm_s, nominal_mm_s) for pen-down travel."""
    if not 1 <= int(speed_pendown) <= 100:
        raise ValueError("speed_pendown must be between 1 and 100")
    if not math.isfinite(max_effective_speed_mm_s) or max_effective_speed_mm_s <= 0:
        raise ValueError("max_effective_speed_mm_s must be positive")
    nominal_speed_mm_s = int(speed_pendown) * AXIDRAW_MAX_SPEED_IN_S * INCH_TO_MM / 110.0
    return min(nominal_speed_mm_s, max_effective_speed_mm_s), nominal_speed_mm_s


def split_polylines_to_max_length(
    polylines: list[list[tuple[float, float]]],
    max_length_mm: float,
) -> list[list[tuple[float, float]]]:
    """Cut pen-down paths so no piece is longer than max_length_mm.

    Used when stroke continuity does not matter (e.g. masking fluid) so dips can
    land near the requested interval instead of waiting for a long original stroke.
    """
    if not math.isfinite(max_length_mm) or max_length_mm <= 0:
        raise ValueError("max_length_mm must be positive")
    pieces: list[list[tuple[float, float]]] = []
    for points in polylines:
        pieces.extend(_split_one_polyline(points, max_length_mm))
    return pieces or list(polylines)


def _split_one_polyline(
    points: list[tuple[float, float]],
    max_length_mm: float,
) -> list[list[tuple[float, float]]]:
    if len(points) < 2:
        return [list(points)] if points else []
    if polyline_length(points) <= max_length_mm + 1e-9:
        return [list(points)]

    pieces: list[list[tuple[float, float]]] = []
    piece: list[tuple[float, float]] = [points[0]]
    budget = max_length_mm
    cursor = points[0]

    for end in points[1:]:
        while True:
            seg_len = math.dist(cursor, end)
            if seg_len <= 1e-9:
                cursor = end
                break
            if budget + 1e-9 >= seg_len:
                piece.append(end)
                budget -= seg_len
                cursor = end
                break
            # Split this segment so the current piece hits max_length exactly.
            t = budget / seg_len
            mid = (cursor[0] + t * (end[0] - cursor[0]), cursor[1] + t * (end[1] - cursor[1]))
            piece.append(mid)
            if len(piece) >= 2:
                pieces.append(piece)
            piece = [mid]
            cursor = mid
            budget = max_length_mm

    if len(piece) >= 2:
        pieces.append(piece)
    return pieces


def rewrite_digest_polylines(source: Path, target: Path, polylines: list[list[tuple[float, float]]]) -> int:
    """Replace drawable polylines in a PLOB digest with the given mm-space paths."""
    try:
        tree = ET.parse(source)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid AxiDraw plot digest: {exc}") from exc
    root = tree.getroot()

    groups = [child for child in list(root) if _local_name(child.tag) == "g"]
    path_nodes: list[tuple[ET.Element, ET.Element]] = []
    for group in groups:
        label = group.attrib.get(f"{{{INKSCAPE_NAMESPACE}}}label", "")
        if label.lstrip().startswith("!"):
            raise ValueError(
                "Automatic dipping cannot be combined with existing AxiDraw programmatic pause layers"
            )
        for child in list(group):
            if _local_name(child.tag) == "polyline":
                path_nodes.append((group, child))

    if not path_nodes:
        raise ValueError("AxiDraw plot digest contains no drawable polylines")
    if not polylines:
        raise ValueError("No polylines provided for digest rewrite")

    # Rebuild all drawable groups from the first source group attributes.
    root_children = list(root)
    insert_at = min(root_children.index(group) for group in groups)
    for group in groups:
        root.remove(group)

    template_group = path_nodes[0][0]
    template_path = path_nodes[0][1]
    new_group = ET.Element(template_group.tag, dict(template_group.attrib))
    for points_mm in polylines:
        if len(points_mm) < 2:
            continue
        path = ET.Element(template_path.tag, dict(template_path.attrib))
        path.set("points", _format_points_inches(points_mm))
        new_group.append(path)
    if len(list(new_group)) == 0:
        raise ValueError("Split polylines produced no drawable paths")
    root.insert(insert_at, new_group)

    target.parent.mkdir(parents=True, exist_ok=True)
    tree.write(target, encoding="utf-8", xml_declaration=True)
    return len(list(new_group))


def estimate_checkpoint_schedule(
    polylines: list[list[tuple[float, float]]],
    *,
    speed_pendown: int,
    interval_s: float,
    max_effective_speed_mm_s: float = DEFAULT_AUTO_DIP_MAX_EFFECTIVE_SPEED_MM_S,
    stroke_overhead_s: float = DEFAULT_AUTO_DIP_STROKE_OVERHEAD_S,
    break_long_strokes: bool = False,
) -> dict:
    if not math.isfinite(interval_s) or interval_s <= 0:
        raise ValueError("interval_s must be positive")
    if not math.isfinite(stroke_overhead_s) or stroke_overhead_s < 0:
        raise ValueError("stroke_overhead_s must be non-negative")

    speed_mm_s, nominal_speed_mm_s = effective_pen_down_speed_mm_s(
        speed_pendown,
        max_effective_speed_mm_s=max_effective_speed_mm_s,
    )

    working = list(polylines)
    original_stroke_count = len(polylines)
    split_count = 0
    if break_long_strokes:
        # Budget pure pen-down travel for the interval (no per-piece overhead),
        # so a 2s setting cuts ~speed*2 mm pieces instead of waiting on long strokes.
        max_length_mm = max(0.5, speed_mm_s * interval_s)
        working = split_polylines_to_max_length(polylines, max_length_mm)
        split_count = max(0, len(working) - original_stroke_count)
        # Artificial splits do not pay full AxiDraw stroke overhead.
        stroke_overhead_s = min(stroke_overhead_s, 0.05)

    stroke_lengths = [polyline_length(points) for points in working]
    stroke_times = [(length / speed_mm_s) + stroke_overhead_s for length in stroke_lengths]

    checkpoints: list[int] = []
    elapsed_since_dip = 0.0
    for index, stroke_time in enumerate(stroke_times, start=1):
        elapsed_since_dip += stroke_time
        if elapsed_since_dip >= interval_s and index < len(stroke_times):
            checkpoints.append(index)
            elapsed_since_dip = 0.0

    return {
        "stroke_count": len(working),
        "original_stroke_count": original_stroke_count,
        "break_long_strokes": bool(break_long_strokes),
        "split_stroke_count": split_count,
        "checkpoint_after_strokes": checkpoints,
        "estimated_dip_count_per_layer": 1 + len(checkpoints),
        "estimated_pen_down_time_s": round(sum(stroke_times), 3),
        "longest_stroke_time_s": round(max(stroke_times, default=0.0), 3),
        "longest_stroke_length_mm": round(max(stroke_lengths, default=0.0), 3),
        "estimated_speed_mm_s": round(speed_mm_s, 3),
        "nominal_speed_mm_s": round(nominal_speed_mm_s, 3),
        "max_effective_speed_mm_s": round(max_effective_speed_mm_s, 3),
        "stroke_overhead_s": round(stroke_overhead_s, 3),
        "interval_s": round(interval_s, 3),
        "polylines": working if break_long_strokes else None,
    }


def find_keepout_collision(
    polylines: list[list[tuple[float, float]]],
    *,
    origin_mm: tuple[float, float],
    centre_mm: tuple[float, float],
    radius_mm: float,
) -> dict | None:
    """Return the first pen-down or pen-up segment intersecting the keep-out circle."""
    if not math.isfinite(radius_mm) or radius_mm <= 0:
        raise ValueError("radius_mm must be positive")

    origin = (float(origin_mm[0]), float(origin_mm[1]))
    absolute = [
        [(origin[0] + point[0], origin[1] + point[1]) for point in polyline]
        for polyline in polylines
    ]

    previous = origin
    for stroke_index, points in enumerate(absolute, start=1):
        collision = _segment_collision(previous, points[0], centre_mm, radius_mm)
        if collision:
            return {
                "motion": "pen_up",
                "stroke": stroke_index,
                "segment": 0,
                **collision,
            }

        for segment_index, (start, end) in enumerate(zip(points, points[1:]), start=1):
            collision = _segment_collision(start, end, centre_mm, radius_mm)
            if collision:
                return {
                    "motion": "pen_down",
                    "stroke": stroke_index,
                    "segment": segment_index,
                    **collision,
                }
        previous = points[-1]

    collision = _segment_collision(previous, origin, centre_mm, radius_mm)
    if collision:
        return {
            "motion": "pen_up_return_home",
            "stroke": len(absolute),
            "segment": 0,
            **collision,
        }
    return None


def read_plotdata(path: Path) -> dict[str, str] | None:
    """Return AxiDraw resume plotdata attributes, or None if absent/unreadable."""
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return None
    for element in root.iter():
        if _local_name(element.tag) != "plotdata":
            continue
        if element.attrib.get("pause_dist") is None:
            return None
        return dict(element.attrib)
    return None


def apply_plotdata(path: Path, plotdata: dict[str, str]) -> None:
    """Write or replace the plotdata element used by AxiDraw res_plot resume."""
    try:
        tree = ET.parse(path)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid SVG for plotdata update: {exc}") from exc
    root = tree.getroot()
    for element in list(root):
        if _local_name(element.tag) == "plotdata":
            root.remove(element)
    # AxiDraw writes an un-namespaced <plotdata> child of the root svg.
    node = ET.Element("plotdata", {str(key): str(value) for key, value in plotdata.items()})
    root.append(node)
    path.parent.mkdir(parents=True, exist_ok=True)
    tree.write(path, encoding="utf-8", xml_declaration=True)


def write_checkpoint_digest(
    source: Path,
    target: Path,
    checkpoint_after_strokes: list[int],
) -> int:
    """Split a PLOB into layers that pause before each scheduled continuation."""
    try:
        tree = ET.parse(source)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid AxiDraw plot digest: {exc}") from exc
    root = tree.getroot()
    checkpoints = set(checkpoint_after_strokes)
    if any(index <= 0 for index in checkpoints):
        raise ValueError("Checkpoint stroke indexes must be positive")

    groups = [child for child in list(root) if _local_name(child.tag) == "g"]
    paths: list[tuple[ET.Element, ET.Element]] = []
    for group in groups:
        label = group.attrib.get(f"{{{INKSCAPE_NAMESPACE}}}label", "")
        if label.lstrip().startswith("!"):
            raise ValueError(
                "Automatic dipping cannot be combined with existing AxiDraw programmatic pause layers"
            )
        for child in list(group):
            if _local_name(child.tag) == "polyline":
                paths.append((group, child))

    if not paths:
        raise ValueError("AxiDraw plot digest contains no drawable polylines")
    if checkpoints and max(checkpoints) >= len(paths):
        raise ValueError("Checkpoints must occur before the final stroke")

    root_children = list(root)
    insert_at = min(root_children.index(group) for group in groups)
    for group in groups:
        root.remove(group)

    new_groups: list[ET.Element] = []
    active_group: ET.Element | None = None
    active_source: ET.Element | None = None
    for stroke_index, (source_group, path) in enumerate(paths, start=1):
        pause_before = stroke_index > 1 and stroke_index - 1 in checkpoints
        if active_group is None or active_source is not source_group or pause_before:
            active_group = ET.Element(source_group.tag, dict(source_group.attrib))
            active_source = source_group
            if pause_before:
                active_group.set(f"{{{INKSCAPE_NAMESPACE}}}label", f"!ink-dip-{stroke_index}")
            new_groups.append(active_group)
        active_group.append(copy.deepcopy(path))

    for offset, group in enumerate(new_groups):
        root.insert(insert_at + offset, group)

    target.parent.mkdir(parents=True, exist_ok=True)
    tree.write(target, encoding="utf-8", xml_declaration=True)
    return len(new_groups)


def polyline_length(points: list[tuple[float, float]]) -> float:
    return sum(math.dist(start, end) for start, end in zip(points, points[1:]))


def _parse_points(value: str) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []
    for pair in value.split():
        try:
            x_text, y_text = pair.split(",", 1)
            points.append((float(x_text) * INCH_TO_MM, float(y_text) * INCH_TO_MM))
        except ValueError as exc:
            raise ValueError(f"Invalid point in AxiDraw plot digest: {pair!r}") from exc
    return points


def _format_points_inches(points_mm: list[tuple[float, float]]) -> str:
    pairs = []
    for x_mm, y_mm in points_mm:
        pairs.append(f"{x_mm / INCH_TO_MM:.6f},{y_mm / INCH_TO_MM:.6f}")
    return " ".join(pairs)


def _segment_collision(
    start: tuple[float, float],
    end: tuple[float, float],
    centre: tuple[float, float],
    radius: float,
) -> dict | None:
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    length_squared = dx * dx + dy * dy
    if length_squared == 0:
        nearest = start
    else:
        projection = (
            (centre[0] - start[0]) * dx + (centre[1] - start[1]) * dy
        ) / length_squared
        projection = max(0.0, min(1.0, projection))
        nearest = (start[0] + projection * dx, start[1] + projection * dy)

    distance = math.dist(nearest, centre)
    if distance > radius:
        return None
    return {
        "start": {"x_mm": round(start[0], 4), "y_mm": round(start[1], 4)},
        "end": {"x_mm": round(end[0], 4), "y_mm": round(end[1], 4)},
        "nearest": {"x_mm": round(nearest[0], 4), "y_mm": round(nearest[1], 4)},
        "distance_mm": round(distance, 4),
        "radius_mm": round(radius, 4),
    }


def segment_intersects_keepout(
    start_mm: tuple[float, float],
    end_mm: tuple[float, float],
    *,
    centre_mm: tuple[float, float],
    radius_mm: float,
) -> dict | None:
    """Check whether a single straight-line segment intersects the keep-out circle.

    Returns collision details dict or None if clear. Intended for manual jog /
    move / drag checks where the motion is a single pen-up segment rather than a
    full SVG plot path.
    """
    if not math.isfinite(radius_mm) or radius_mm <= 0:
        return None
    collision = _segment_collision(start_mm, end_mm, centre_mm, radius_mm)
    if collision is None:
        return None
    return {
        "motion": "manual",
        **collision,
    }


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]
