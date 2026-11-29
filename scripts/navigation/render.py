"""Readable notification and e-paper maps from the read-only analysis bundle."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from PIL import Image, ImageDraw, ImageFont, PngImagePlugin
from matplotlib import font_manager
from scipy.ndimage import label

try:
    from .analyze import decode_rle, warp_mask
except ImportError:
    from analyze import decode_rle, warp_mask


def _stamp(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def _on_reference(record):
    return bool(record.get("coverage_eligible") and record.get("registration", {}).get("accepted"))


def map_layers(dataset, analysis, floor_filter=None):
    """Return actual latest trace plus previous reliable passages in image pixels.

    floor_filter picks which cycle counts as the latest: "reference" keeps the cycles
    registered on the reference map (the mapped floor), "other" the ones that are not
    (another floor, or a cycle the registration rejected), None all of them.
    """
    runs = dataset.get("runs", [])
    records = {record["id"]: record for record in analysis.get("runs", [])}
    candidates = [run for run in runs if floor_filter is None
                  or _on_reference(records.get(run["id"], {})) == (floor_filter == "reference")]
    latest = max(candidates, key=lambda run: run.get("ended_at") or run.get("started_at") or run["id"], default=None)
    reference = dataset["reference"]
    floor = decode_rle(reference["floor_rle"], reference["width"], reference["height"])
    record = records.get(latest["id"], {}) if latest else {}
    registered = bool(record.get("coverage_eligible") and record.get("registration", {}).get("accepted"))
    if latest and not registered:
        grid = latest.get("grid", latest)
        floor = decode_rle(grid["floor_rle"], grid["width"], grid["height"])
    latest_mask = np.zeros(floor.shape, dtype=bool)
    age_days = np.full(floor.shape, np.nan)
    anchor = _stamp(latest.get("ended_at") or latest.get("started_at")) if latest else None
    for run in runs:
        grid = run.get("grid", run)
        if not grid.get("run_rle"):
            continue
        path = decode_rle(grid["run_rle"], grid["width"], grid["height"])
        path_values = grid.get("path_values")
        mask = np.isin(path, path_values) if path_values is not None else ~np.isin(path, [128, 100, 200])
        item = records.get(run["id"], {})
        if registered:
            registration = item.get("registration", {})
            if not item.get("coverage_eligible") or not registration.get("accepted"):
                continue
            matrix = registration.get("transform", {}).get("matrix3x3")
            if matrix is None:
                continue
            mask = warp_mask(mask, matrix, floor.shape)
        elif latest is None or run["id"] != latest["id"]:
            continue
        if latest and run["id"] == latest["id"]:
            latest_mask = mask
        ended = _stamp(run.get("ended_at"))
        if anchor and ended and run.get("status") in {"complete", "incomplete", "canceled"}:
            age = max(0, (anchor - ended).total_seconds() / 86400)
            age_days[mask] = np.fmin(age_days[mask], age)
    return floor, latest_mask, age_days, latest, record, registered


def _font(size):
    return ImageFont.truetype(font_manager.findfont("DejaVu Sans"), size=size)


def _fit_text(draw, text, position, width, font, fill=0):
    """Keep metadata within its card, using an explicit ellipsis when needed."""
    while text and draw.textlength(text, font=font) > width:
        text = text[:-2].rstrip() + "…" if not text.endswith("…") else text[:-2] + "…"
    draw.text(position, text, font=font, fill=fill)


def _viewport(floor, latest_mask, age_days):
    """Crop box of the useful footprint, or None when nothing is known."""
    height, width = floor.shape
    occupied = np.isin(floor, [1, 2]) | latest_mask
    if not occupied.any():
        occupied = np.isfinite(age_days)
    # Stray uncertain pixels must not shrink the actual house into a tiny icon.
    # This only selects the display viewport; evidence masks are unchanged.
    components, count = label(occupied, structure=np.ones((3, 3), dtype=int))
    if count:
        counts = np.bincount(components.ravel())
        counts[0] = 0
        supported = counts >= min(12, max(1, int(counts.max())))
        occupied = supported[components]
    if not np.any(occupied):
        return None
    ys, xs = np.where(occupied)
    return (max(0, xs.min() - 4), max(0, ys.min() - 4), min(width, xs.max() + 5), min(height, ys.max() + 5))


AGE_WALL, AGE_FLOOR, AGE_NONE = 0, 250, 255
AGE_BASE, AGE_STEPS_PER_DAY, AGE_MAX_STEPS = 10, 4, 200


def load_plan(shape):
    """Optional surveyed floor plan already warped on the reference grid, K times finer.

    A private file (NAVIGATION_PLAN, default $DATA_DIR/plan.png): 0 walls, 250 inside
    the home, 255 outside. Returns None when absent or not an integer multiple of `shape`.
    """
    path = Path(os.environ.get("NAVIGATION_PLAN") or Path(os.environ.get("DATA_DIR", "/data")) / "plan.png")
    try:
        with Image.open(path) as image:
            plan = np.asarray(image.convert("L"))
    except (OSError, ValueError):
        return None
    factor = plan.shape[0] // shape[0] if shape[0] else 0
    if factor < 1 or plan.shape != (shape[0] * factor, shape[1] * factor):
        return None
    return plan


def age_map(floor, latest_mask, age_days, plan=None):
    """Plan plus the age of the last pass per cell, for displays that pick their own tones.

    With `plan` (see load_plan) the walls and the extent come from the surveyed plan,
    at its finer resolution, and passes are kept only inside the home; the robot's
    own obstacle map is then not drawn.

    One pixel per grid cell, cropped like the cards, no caption. Values: AGE_WALL
    walls, AGE_FLOOR known floor never passed, AGE_NONE nothing, otherwise
    AGE_BASE + quarter-days between the last pass and the latest cycle's end
    (clamped). The reader adds the time elapsed since that cycle to get real ages.
    """
    ages = np.where(latest_mask, 0.0, age_days)
    out = np.full(floor.shape, AGE_NONE, dtype=np.uint8)
    out[floor == 1] = AGE_FLOOR
    passed = np.isfinite(ages)
    steps = np.clip(np.rint(np.where(passed, ages, 0) * AGE_STEPS_PER_DAY), 0, AGE_MAX_STEPS)
    out[passed] = (AGE_BASE + steps[passed]).astype(np.uint8)
    if plan is not None:
        factor = plan.shape[0] // floor.shape[0]
        fine = np.repeat(np.repeat(np.where(passed, out, AGE_NONE), factor, axis=0), factor, axis=1)
        inside = plan == AGE_FLOOR
        result = np.where(inside, np.where(fine != AGE_NONE, fine, AGE_FLOOR), AGE_NONE).astype(np.uint8)
        result[plan == AGE_WALL] = AGE_WALL
        ys, xs = np.nonzero(plan != AGE_NONE)
        if len(ys):
            pad = 2 * factor
            result = result[max(0, ys.min() - pad):ys.max() + 1 + pad, max(0, xs.min() - pad):xs.max() + 1 + pad]
        return Image.fromarray(result, mode="L")
    out[floor == 2] = AGE_WALL
    image = Image.fromarray(out, mode="L")
    bounds = _viewport(floor, latest_mask, age_days)
    return image.crop(bounds) if bounds else image


def _draw_map(floor, latest_mask, age_days, box_size, monochrome=True):
    """Crop the useful footprint and scale it up as well as down."""
    height, width = floor.shape
    rgb = np.full((height, width, 3), 255, dtype=np.uint8)
    yy, xx = np.indices(floor.shape)
    recent = np.isfinite(age_days) & ~latest_mask
    hatch = ((xx + yy) % 7 <= 1)
    rgb[floor == 1] = [248, 249, 247] if not monochrome else [255, 255, 255]
    rgb[floor == 3] = [231, 234, 230] if not monochrome else [255, 255, 255]
    rgb[recent] = [235, 239, 241] if not monochrome else [219, 219, 219]
    if not monochrome:
        rgb[recent & hatch] = [167, 181, 191]
    rgb[latest_mask] = [35, 150, 139] if not monochrome else [146, 146, 146]
    rgb[floor == 2] = [24, 44, 49] if not monochrome else [0, 0, 0]
    image = Image.fromarray(rgb)
    bounds = _viewport(floor, latest_mask, age_days)
    if bounds:
        image = image.crop(bounds)
    factor = min(box_size[0] / image.width, box_size[1] / image.height)
    image = image.resize((max(1, round(image.width * factor)), max(1, round(image.height * factor))),
                         Image.Resampling.NEAREST)
    return image.convert("L") if monochrome else image


def _render_card(layers, size, monochrome=True, heading=None):
    width, height = size
    if width < 320 or height < 220:
        raise ValueError("Map cards require at least 320×220 pixels")
    floor, latest_mask, age_days, latest, record, registered = layers
    image = Image.new("L" if monochrome else "RGB", size, 255 if monochrome else "white")
    draw = ImageDraw.Draw(image)
    scale = min(width / 680, height / 420)
    margin = max(10, round(16 * scale))
    title_font = _font(max(16, round(25 * scale)))
    text_font = _font(max(12, round(18 * scale)))
    small_font = _font(max(11, round(15 * scale)))
    status = {"complete": "terminé", "incomplete": "incomplet", "canceled": "interrompu"}.get(
        latest.get("status") if latest else None, "état inconnu")
    title = f"{heading} · cycle {status}" if heading else "Cycle " + status
    _fit_text(draw, title, (margin, margin), width - 2 * margin, title_font)
    date = _stamp(latest.get("ended_at") or latest.get("started_at")) if latest else None
    display_zone = ZoneInfo(os.environ.get("TZ", "America/Toronto"))
    date_label = date.astimezone(display_zone).strftime("%d/%m %H:%M %Z") if date else "Aucun cycle disponible"
    label = date_label if registered else f"{date_label} · localisation incertaine"
    _fit_text(draw, label, (margin, margin + round(35 * scale)), width - 2 * margin, text_font)
    map_top = margin + round(67 * scale)
    footer_height = round(60 * scale)
    map_height = max(70, height - map_top - footer_height - margin)
    map_image = _draw_map(floor, latest_mask, age_days, (width - 2 * margin, map_height), monochrome)
    image.paste(map_image, ((width - map_image.width) // 2, map_top + (map_height - map_image.height) // 2))
    footer_top = height - footer_height
    legend = "Gris foncé : ce cycle · clair : avant" if monochrome else "Vert : ce cycle · hachures : passages antérieurs"
    _fit_text(draw, legend, (margin, footer_top),
              width - 2 * margin, small_font)
    warning = "Passages observés" if registered else "Tracé seul, exclu du cumul"
    _fit_text(draw, warning, (margin, footer_top + round(23 * scale)), width - 2 * margin, text_font)
    return image


def render(dataset, analysis, output_dir, *, eink_size=(680, 300), latest_size=(1200, 800)):
    """Write latest.png and eink.png atomically into the service generation."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    layers = map_layers(dataset, analysis)
    consensus_path = output / "consensus-map.json"
    plan = None
    if consensus_path.exists():
        consensus = json.loads(consensus_path.read_text(encoding="utf-8"))
        plan = decode_rle(consensus["label_rle"], consensus["width"], consensus["height"])
    if layers[-1] and plan is not None:
        if plan.shape != layers[0].shape:
            raise ValueError("Consensus and reference shapes differ")
        layers = (plan, *layers[1:])
    result = {}
    for name, size in [("latest", latest_size), ("eink", eink_size)]:
        path = output / (name + ".png")
        temporary = output / (name + ".png.tmp")
        _render_card(layers, size, monochrome=name == "eink").save(temporary, format="PNG")
        temporary.replace(path)
        result[name] = path
    # One card per floor: the mapped floor (cycles registered on the reference) and the
    # rest (another floor, or a rejected registration). A floor without a cycle writes no file.
    floors = {}
    for key, heading in (("reference", "Rez-de-chaussée"), ("other", "Étage (non recalé)")):
        candidate = map_layers(dataset, analysis, floor_filter=key)
        if candidate[3] is None:
            continue
        if key == "reference" and plan is not None and plan.shape == candidate[0].shape:
            candidate = (plan, *candidate[1:])
        floors[key] = candidate
        path, temporary = output / f"floor-{key}.png", output / f"floor-{key}.png.tmp"
        _render_card(candidate, latest_size, monochrome=False,
                     heading=os.environ.get(f"FLOOR_{key.upper()}_NAME", heading)).save(temporary, format="PNG")
        temporary.replace(path)
        result["floor-" + key] = path
    # Age layer for the kitchen e-paper renderer, which chooses its own tones. It follows
    # the mapped floor, so a cycle on another floor does not replace the plan on that screen.
    if "reference" in floors:
        layers = floors["reference"]
    floor, latest_mask, age_days, latest = layers[0], layers[1], layers[2], layers[3]
    anchor = _stamp(latest.get("ended_at") or latest.get("started_at")) if latest else None
    info = PngImagePlugin.PngInfo()
    info.add_text("anchor", anchor.isoformat() if anchor else "")
    info.add_text("encoding", f"wall={AGE_WALL};floor={AGE_FLOOR};none={AGE_NONE};"
                              f"base={AGE_BASE};steps_per_day={AGE_STEPS_PER_DAY}")
    path, temporary = output / "ages.png", output / "ages.png.tmp"
    surveyed = load_plan(floor.shape) if layers[-1] else None   # only when the cycle is registered on the reference
    age_map(floor, latest_mask, age_days, surveyed).save(temporary, format="PNG", pnginfo=info)
    temporary.replace(path)
    result["ages"] = path
    return result
