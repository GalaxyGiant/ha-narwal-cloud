"""Render Narwal live maps and cleaning-report trajectory maps as PNG."""

from __future__ import annotations

import base64
import io
import json
import math
from pathlib import Path
import struct
from typing import Any
import zlib

from .protocol import NarwalMap, NarwalPose, NarwalRoom, read_varint

ROOM_COLORS = (
    (96, 155, 245),
    (88, 198, 168),
    (242, 158, 174),
    (246, 188, 128),
    (174, 142, 224),
    (104, 192, 228),
    (238, 210, 102),
    (204, 152, 138),
)

ROOM_TYPE_NAMES_KO = {
    0: "방",
    1: "주 침실",
    2: "침실",
    3: "거실",
    4: "주방",
    5: "서재",
    6: "화장실",
    7: "식당",
    8: "복도",
    9: "발코니",
    10: "복도",
    11: "드레스룸",
    12: "아이방",
    13: "놀이방",
    14: "샤워실",
    15: "기타",
}


def resolve_room_names(room_infos: list[dict[str, Any]]) -> dict[int, str]:
    """Build room_id -> display name mapping (custom_name preferred)."""
    type_counts: dict[int, int] = {}
    for info in room_infos:
        if not (info.get("custom_name") or "").strip():
            room_type = int(info.get("type", 0))
            type_counts[room_type] = type_counts.get(room_type, 0) + 1

    names: dict[int, str] = {}
    for info in room_infos:
        room_id = int(info.get("room_id", 0))
        if not room_id:
            continue
        custom = (info.get("custom_name") or "").strip()
        if custom:
            names[room_id] = custom
            continue
        room_type = int(info.get("type", 0))
        base = ROOM_TYPE_NAMES_KO.get(room_type, f"방 {room_id}")
        sub_idx = int(info.get("room_type_id", 0))
        if type_counts.get(room_type, 0) > 1 and sub_idx > 0:
            names[room_id] = f"{base} {sub_idx}"
        else:
            names[room_id] = base
    return names


def decode_trajectory(traj_b64: str) -> list[tuple[float, float]]:
    """Decode protobuf packed float32 x[] (field 1) and y[] (field 2)."""
    if not traj_b64:
        return []
    try:
        raw = base64.b64decode(traj_b64)
    except ValueError:
        return []
    pos = 0
    coords: dict[int, tuple[float, ...]] = {}
    while pos < len(raw):
        try:
            tag, pos = read_varint(raw, pos)
            wire_type = tag & 7
            field_num = tag >> 3
            if wire_type != 2:
                break
            size, pos = read_varint(raw, pos)
        except ValueError:
            break
        if pos + size > len(raw):
            break
        chunk = raw[pos : pos + size]
        pos += size
        if len(chunk) % 4 == 0:
            coords[field_num] = struct.unpack(f"<{len(chunk) // 4}f", chunk)
    return list(zip(coords.get(1, ()), coords.get(2, ())))


def narwal_map_from_detail(detail: dict[str, Any]) -> NarwalMap:
    """Build a NarwalMap from an HTTP clean-record/detail payload."""
    width = int(detail.get("width") or 0)
    height = int(detail.get("height") or 0)
    map_data_b64 = detail.get("map_data") or ""
    compressed_grid = base64.b64decode(map_data_b64) if map_data_b64 else b""
    border_dict = detail.get("border") or {}
    border = (
        int(border_dict.get("left", 0)),
        int(border_dict.get("right", 0)),
        int(border_dict.get("bottom", 0)),
        int(border_dict.get("top", 0)),
    )

    def _dict_pose(raw: Any) -> NarwalPose | None:
        if not isinstance(raw, dict):
            return None
        loc = raw.get("location")
        if not isinstance(loc, dict):
            return None
        return NarwalPose(
            x=float(loc.get("x", 0.0)),
            y=float(loc.get("y", 0.0)),
            angle=float(raw.get("theta", 0.0)),
        )

    room_infos = detail.get("room_infos") or []
    names = resolve_room_names(room_infos)
    rooms = tuple(
        NarwalRoom(
            room_id=int(info["room_id"]),
            name=names.get(int(info["room_id"]), f"방 {info['room_id']}"),
            room_type=int(info.get("type", 0)),
            instance_index=int(info.get("room_type_id", 0)),
        )
        for info in room_infos
        if info.get("room_id")
    )
    station = _dict_pose(detail.get("station"))
    return NarwalMap(
        revision=int(detail.get("map_version") or 0),
        resolution=int(detail.get("resolution") or 60),
        width=width,
        height=height,
        rooms=rooms,
        compressed_grid=compressed_grid,
        border=border,
        origin=_dict_pose(detail.get("origin")),
        station=station,
        robot_pose=station,
        robot_pose_update_time=int(detail.get("end_time") or 0),
    )


def _load_font(size: int, bold: bool = False):
    from PIL import ImageFont

    candidates = (
        [
            "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "C:/Windows/Fonts/malgunbd.ttf",
            "C:/Windows/Fonts/malgun.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
            "C:/Windows/Fonts/malgun.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    )
    for font_path in candidates:
        if Path(font_path).is_file():
            try:
                return ImageFont.truetype(font_path, size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _mute_color(rgb: tuple[int, int, int], factor: float = 0.42) -> tuple[int, int, int]:
    bg = (36, 40, 48)
    return tuple(round(bg[i] + (rgb[i] - bg[i]) * factor) for i in range(3))


def render_clean_report_map(
    detail: dict[str, Any],
    *,
    show_trajectory: bool = True,
    live_pose: NarwalPose | None = None,
    scale: int = 4,
) -> bytes:
    """Render a clean-record/detail floorplan as a pure PNG (no text banner).

    When ``show_trajectory`` is True, highlights cleaned rooms and draws the
    robot's cleaning path (for the Last Clean Map camera / push notifications).
    When False, renders all rooms brightly with the station and live robot
    marker (for the Live Map camera).
    """
    from PIL import Image, ImageDraw

    width = int(detail.get("width") or 0)
    height = int(detail.get("height") or 0)
    map_data_b64 = detail.get("map_data") or ""
    if not map_data_b64 or width <= 0 or height <= 0:
        return b""

    try:
        values = _pixels(base64.b64decode(map_data_b64))
    except (ValueError, zlib.error):
        return b""
    expected = width * height
    values = (values + [0] * expected)[:expected]

    border = detail.get("border") or {}
    left = int(border.get("left", 0))
    bottom = int(border.get("bottom", 0))
    cleaned_rooms = (
        {int(r) for r in (detail.get("clean_order") or [])}
        if show_trajectory
        else set()
    )
    room_names = resolve_room_names(detail.get("room_infos") or [])

    bg_color = (24, 27, 34)
    wall_color = (212, 216, 224)
    raw_img = Image.new("RGB", (width, height), bg_color)
    px = raw_img.load()
    room_sums: dict[int, list[int]] = {}
    min_x, max_x = width, 0
    min_y, max_y = height, 0

    for idx, val in enumerate(values):
        if val in (0, 0x28):
            continue
        gx = idx % width
        gy = idx // width
        iy = height - 1 - gy
        min_x = min(min_x, gx)
        max_x = max(max_x, gx)
        min_y = min(min_y, iy)
        max_y = max(max_y, iy)

        if val == 0x20:
            px[gx, iy] = wall_color
            continue

        room_id = (val >> 8) & 0xFF
        pixel_type = val & 0xFF
        if room_id == 0:
            px[gx, iy] = (68, 74, 86)
            continue

        base = ROOM_COLORS[(room_id - 1) % len(ROOM_COLORS)]
        color = (
            base
            if (not cleaned_rooms or room_id in cleaned_rooms)
            else _mute_color(base, 0.42)
        )
        if pixel_type & 0x10:
            color = tuple(max(c - 42, 0) for c in color)
        else:
            st = room_sums.setdefault(room_id, [0, 0, 0])
            st[0] += gx
            st[1] += iy
            st[2] += 1
        px[gx, iy] = color

    if min_x > max_x or min_y > max_y:
        return b""

    pad = 12
    crop_x0 = max(0, min_x - pad)
    crop_y0 = max(0, min_y - pad)
    crop_x1 = min(width, max_x + pad + 1)
    crop_y1 = min(height, max_y + pad + 1)
    cropped = raw_img.crop((crop_x0, crop_y0, crop_x1, crop_y1))
    map_w = cropped.width * scale
    map_h = cropped.height * scale
    scaled = cropped.resize((map_w, map_h), Image.Resampling.NEAREST).convert("RGBA")

    def world_to_px(wx: float, wy: float) -> tuple[float, float]:
        gx = wx - left
        gy = wy - bottom
        iy = height - 1 - gy
        return (gx - crop_x0 + 0.5) * scale, (iy - crop_y0 + 0.5) * scale

    overlay = Image.new("RGBA", (map_w, map_h), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)

    for carpet in detail.get("carpets") or []:
        poly = carpet.get("polygon") or []
        if len(poly) >= 3:
            pts = [world_to_px(p["x"], p["y"]) for p in poly]
            odraw.polygon(pts, fill=(255, 255, 255, 42), outline=(235, 238, 245, 130))

    for forb in detail.get("forbiddens") or []:
        poly = forb.get("polygon") or []
        if len(poly) >= 3:
            pts = [world_to_px(p["x"], p["y"]) for p in poly]
            odraw.polygon(pts, fill=(235, 78, 78, 45), outline=(245, 96, 96, 175))

    if show_trajectory:
        traj_points = decode_trajectory(detail.get("robot_trajectory") or "")
        if len(traj_points) >= 2:
            pts = [world_to_px(x, y) for x, y in traj_points]
            odraw.line(pts, fill=(255, 255, 255, 95), width=max(4, scale + 1), joint="curve")
            odraw.line(pts, fill=(255, 255, 255, 240), width=max(2, scale // 2), joint="curve")

    station = (detail.get("station") or {}).get("location")
    if isinstance(station, dict) and "x" in station and "y" in station:
        sx, sy = world_to_px(station["x"], station["y"])
        r = max(8, scale * 2 + 2)
        odraw.ellipse(
            (sx - r, sy - r, sx + r, sy + r),
            fill=(44, 128, 255, 245),
            outline=(255, 255, 255, 255),
            width=2,
        )
        font_s = _load_font(max(10, r), bold=True)
        odraw.text((sx, sy), "S", fill=(255, 255, 255, 255), font=font_s, anchor="mm")

    if not show_trajectory and live_pose is not None:
        rx, ry = world_to_px(live_pose.x, live_pose.y)
        rr = max(9, scale * 2 + 3)
        odraw.ellipse(
            (rx - rr, ry - rr, rx + rr, ry + rr),
            fill=(34, 197, 94, 245),
            outline=(255, 255, 255, 255),
            width=3,
        )
        odraw.line(
            (
                rx,
                ry,
                rx + math.cos(live_pose.angle) * rr,
                ry - math.sin(live_pose.angle) * rr,
            ),
            fill=(255, 255, 255, 255),
            width=3,
        )

    composed = Image.alpha_composite(scaled, overlay).convert("RGB")
    draw = ImageDraw.Draw(composed)
    label_font = _load_font(max(13, scale * 3 + 2), bold=True)
    for rid, name in room_names.items():
        st = room_sums.get(rid)
        if not st or st[2] < 15:
            continue
        cx = (st[0] / st[2] - crop_x0 + 0.5) * scale
        cy = (st[1] / st[2] - crop_y0 + 0.5) * scale
        text_color = (
            (255, 255, 255)
            if (not cleaned_rooms or rid in cleaned_rooms)
            else (200, 206, 218)
        )
        try:
            draw.text(
                (cx, cy),
                name,
                font=label_font,
                anchor="mm",
                fill=text_color,
                stroke_width=2,
                stroke_fill=(20, 23, 30),
            )
        except UnicodeEncodeError:
            pass

    output = io.BytesIO()
    composed.save(output, "PNG")
    return output.getvalue()


def _pixels(compressed: bytes) -> list[int]:
    raw = zlib.decompress(compressed)
    position = 0
    if raw and raw[0] == 0x0A:
        _, position = read_varint(raw, 1)
    pixels: list[int] = []
    while position < len(raw):
        value, position = read_varint(raw, position)
        pixels.append(value)
    return pixels


def render_map(map_data: NarwalMap) -> bytes:
    """Render current cloud map data, rooms, station, and robot position."""
    from PIL import Image, ImageDraw, ImageFont

    if (
        not map_data.compressed_grid
        or map_data.width <= 0
        or map_data.height <= 0
    ):
        return b""
    values = _pixels(map_data.compressed_grid)
    expected = map_data.width * map_data.height
    values = (values + [0] * expected)[:expected]

    # Narwal's app presents this model's raw grid transposed.
    image = Image.new("RGB", (map_data.height, map_data.width), (34, 36, 43))
    image_pixels = image.load()
    sums: dict[int, list[int]] = {}
    for index, value in enumerate(values):
        x = index % map_data.width
        y = index // map_data.width
        if value in (0, 0x28):
            continue
        if value == 0x20:
            image_pixels[y, x] = (205, 207, 213)
            continue
        room_id = value >> 8
        pixel_type = value & 0xFF
        color = ROOM_COLORS[(room_id - 1) % len(ROOM_COLORS)]
        if pixel_type & 0x10:
            color = tuple(max(channel - 65, 0) for channel in color)
        else:
            stats = sums.setdefault(room_id, [0, 0, 0])
            stats[0] += x
            stats[1] += y
            stats[2] += 1
        image_pixels[y, x] = color

    image = image.resize(
        (map_data.height * 3, map_data.width * 3),
        Image.Resampling.NEAREST,
    )
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=14)
    for room in map_data.rooms:
        stats = sums.get(room.room_id)
        if not stats or not stats[2]:
            continue
        x = (stats[1] // stats[2]) * 3
        y = (stats[0] // stats[2]) * 3
        try:
            draw.text(
                (x, y),
                room.name,
                font=font,
                anchor="mm",
                fill="white",
                stroke_width=2,
                stroke_fill=(30, 30, 35),
            )
        except UnicodeEncodeError:
            # Pillow's bundled fallback font may not contain a custom
            # non-Latin room name; the room remains selectable in HA.
            pass

    marker = _pose_pixel(map_data)
    if marker is not None:
        raw_x, raw_y = marker
        x = raw_y * 3
        y = raw_x * 3
        radius = 9
        draw.ellipse(
            (x - radius, y - radius, x + radius, y + radius),
            fill=(48, 116, 255),
            outline="white",
            width=3,
        )
        angle = (map_data.robot_pose.angle if map_data.robot_pose else 0.0)
        draw.line(
            (
                x,
                y,
                x + math.cos(angle) * radius,
                y + math.sin(angle) * radius,
            ),
            fill="white",
            width=3,
        )

    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


def calibration_points(map_data: NarwalMap) -> list[dict[str, dict[str, int]]]:
    """Return the same three-point calibration structure used by Dreame."""
    points = []
    for x, y in ((0, 0), (1000, 0), (0, 1000)):
        image_point = _relative_pose_pixel(map_data, x, y)
        points.append(
            {
                "vacuum": {"x": x, "y": y},
                "map": {
                    "x": round(image_point[1] * 3) if image_point else 0,
                    "y": round(image_point[0] * 3) if image_point else 0,
                },
            }
        )
    return points


def map_attributes(map_data: NarwalMap) -> dict:
    """Expose Dreame-compatible map attributes for vacuum map cards."""
    robot = _relative_robot_position(map_data)
    rooms = {
        room.room_id: {
            "room_id": room.room_id,
            "name": room.name,
            "type": room.room_type,
            "index": room.instance_index,
        }
        for room in map_data.rooms
    }
    attributes: dict = {
        "map_id": map_data.revision,
        "frame_id": map_data.robot_pose_update_time or map_data.revision,
        "rotation": 0,
        "rooms": rooms,
        "is_empty": not bool(map_data.compressed_grid),
        "calibration_points": calibration_points(map_data),
    }
    if robot is not None:
        attributes["robot_position"] = {
            "x": robot[0],
            "y": robot[1],
            "a": round(math.degrees(map_data.robot_pose.angle)) % 360,
        }
    if map_data.station is not None:
        attributes["charger_position"] = {"x": 0, "y": 0, "a": 0}
    return attributes


def render_map_data(map_data: NarwalMap) -> bytes:
    """Render a Dreame/Valetudo-compatible PNG map-data payload.

    Dreame's ``map_data`` camera is still an image/png entity. Its PNG embeds
    live ValetudoMap JSON in the compressed ``ValetudoMap`` text chunk.
    """
    from PIL import Image, PngImagePlugin

    layers: list[dict] = []
    entities: list[dict] = []
    pixel_size = max(1, round(map_data.resolution / 10))
    size = 6553
    offset_x = round((size - map_data.height) / 2)
    offset_y = round((size + map_data.width) / 2)

    if map_data.compressed_grid and map_data.width > 0 and map_data.height > 0:
        values = _pixels(map_data.compressed_grid)
        expected = map_data.width * map_data.height
        values = (values + [0] * expected)[:expected]
        grouped: dict[tuple[str, int], list[tuple[int, int]]] = {}
        for index, value in enumerate(values):
            raw_x = index % map_data.width
            raw_y = index // map_data.width
            if value in (0, 0x28):
                continue
            if value == 0x20:
                key = ("wall", 0)
            else:
                room_id = value >> 8
                key = ("segment" if room_id else "floor", room_id)
            grouped.setdefault(key, []).append(
                (offset_x + raw_y, offset_y - raw_x)
            )

        room_names = {room.room_id: room.name for room in map_data.rooms}
        for (layer_type, room_id), pixels in grouped.items():
            pixels.sort(key=lambda point: (point[1], point[0]))
            flat = [coordinate for point in pixels for coordinate in point]
            xs = flat[0::2]
            ys = flat[1::2]
            compressed: list[int] = []
            start_x = current_y = count = None
            for x, y in pixels:
                if current_y != y or start_x is None or x > start_x + count:
                    if start_x is not None:
                        compressed.extend((start_x, current_y, count))
                    start_x, current_y, count = x, y, 1
                elif x != start_x:
                    count += 1
            if start_x is not None:
                compressed.extend((start_x, current_y, count))
            layer = {
                "type": layer_type,
                "pixels": [],
                "compressedPixels": compressed,
                "dimensions": {
                    "x": {
                        "min": min(xs), "max": max(xs),
                        "mid": round((min(xs) + max(xs)) / 2),
                        "avg": round(sum(xs) / len(xs)),
                    },
                    "y": {
                        "min": min(ys), "max": max(ys),
                        "mid": round((min(ys) + max(ys)) / 2),
                        "avg": round(sum(ys) / len(ys)),
                    },
                    "pixelCount": len(pixels),
                },
            }
            if layer_type == "segment":
                layer["metaData"] = {
                    "segmentId": room_id,
                    "active": False,
                    "name": room_names.get(room_id, f"Room {room_id}"),
                }
            layers.append(layer)

    marker = _pose_pixel(map_data)
    if marker is not None:
        entities.append(
            {
                "type": "robot_position",
                "points": [
                    round((offset_x + marker[1]) * pixel_size),
                    round((offset_y - marker[0]) * pixel_size),
                ],
                "metaData": {
                    "angle": round(math.degrees(map_data.robot_pose.angle)) % 360
                },
            }
        )
    station_marker = _relative_pose_pixel(map_data, 0, 0)
    if station_marker is not None:
        entities.append(
            {
                "type": "charger_location",
                "points": [
                    round((offset_x + station_marker[1]) * pixel_size),
                    round((offset_y - station_marker[0]) * pixel_size),
                ],
                "metaData": {"angle": 0},
            }
        )

    payload = {
        "__class": "ValetudoMap",
        "size": {"x": size, "y": size},
        "pixelSize": pixel_size,
        "layers": layers,
        "entities": entities,
        "metaData": {"version": 2, "rotation": 0},
    }
    image = Image.new("RGBA", (1, 1), (0, 0, 0, 0))
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text(
        "ValetudoMap", json.dumps(payload, separators=(",", ":")), zip=True
    )
    output = io.BytesIO()
    image.save(output, "PNG", pnginfo=metadata)
    return output.getvalue()


def _pose_pixel(map_data: NarwalMap) -> tuple[float, float] | None:
    """Convert Narwal's live pose to this model's raw grid coordinates.

    The app anchors the station at the origin-aligned pixel and applies
    robot-vs-station deltas in the origin frame.
    """
    if not map_data.origin or not map_data.station or not map_data.robot_pose:
        return None
    minimum_x, _, minimum_y, _ = map_data.border
    base_x = map_data.origin.y * 10 - minimum_y
    base_y = map_data.origin.x * 10 - minimum_x
    resolution = map_data.resolution / 1000
    if resolution <= 0:
        return None

    delta_x = map_data.robot_pose.x - map_data.station.x
    delta_y = map_data.robot_pose.y - map_data.station.y
    cosine = math.cos(-map_data.origin.angle)
    sine = math.sin(-map_data.origin.angle)
    local_x = delta_x * cosine - delta_y * sine
    local_y = delta_x * sine + delta_y * cosine
    raw_x = base_x + local_y / resolution
    raw_y = base_y + local_x / resolution
    if not (0 <= raw_x < map_data.width and 0 <= raw_y < map_data.height):
        return None
    return raw_x, raw_y


def _relative_pose_pixel(
    map_data: NarwalMap, x_mm: float, y_mm: float
) -> tuple[float, float] | None:
    """Convert station-relative millimetres to raw map pixels."""
    if not map_data.origin or not map_data.station:
        return None
    minimum_x, _, minimum_y, _ = map_data.border
    base_x = map_data.origin.y * 10 - minimum_y
    base_y = map_data.origin.x * 10 - minimum_x
    resolution = map_data.resolution / 1000
    if resolution <= 0:
        return None
    delta_x = x_mm / 1000
    delta_y = y_mm / 1000
    cosine = math.cos(-map_data.origin.angle)
    sine = math.sin(-map_data.origin.angle)
    local_x = delta_x * cosine - delta_y * sine
    local_y = delta_x * sine + delta_y * cosine
    return base_x + local_y / resolution, base_y + local_x / resolution


def _relative_robot_position(map_data: NarwalMap) -> tuple[int, int] | None:
    """Return robot coordinates in millimetres relative to the station."""
    if not map_data.robot_pose or not map_data.station:
        return None
    return (
        round((map_data.robot_pose.x - map_data.station.x) * 1000),
        round((map_data.robot_pose.y - map_data.station.y) * 1000),
    )
