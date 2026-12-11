#!/usr/bin/env python3
"""I.R.I.D.E. — OPERA e Radar-DPC."""

from __future__ import annotations

import json
import re
import sys
import struct
import zlib
import traceback
import xml.etree.ElementTree as ET

from datetime import datetime, timedelta, timezone
from pathlib import Path
from functools import lru_cache
from urllib.parse import quote

import h5py
import numpy as np
import requests

from pyproj import CRS, Transformer
from scipy import ndimage
from scipy.optimize import linear_sum_assignment

import radar_dpc

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
HIST = DATA / "iride_history.json"

S3 = "https://s3.r1.cloud.eumetsat.int"
BUCKET = "openradar-24h"
PREFIX = "OPERA/COMP"
OPERA_ARCHIVES = (
    (S3, BUCKET, "EUMETSAT openradar-24h"),
    ("https://object-store.os-api.cci1.ecmwf.int",
     "openradar-24h-backup", "ECMWF openradar-24h-backup"),
)

TIMEOUT = 45
MAX_BYTES = 250_000_000
THRESHOLD = 25.0
MIN_PIXELS = 8
MAX_CELLS = 40
MAX_3D_CELLS = 30
MAX_LAZIO_EXTRA = 8

def lazio_cell(cell):
    points = [[cell['lat'], cell['lon']]] + cell.get('perimeter', [])
    return (min(p[0] for p in points) <= 43.3 and max(p[0] for p in points) >= 40.5
            and min(p[1] for p in points) <= 15 and max(p[1] for p in points) >= 10.5)

MATRIX_SIDE = 72
MATRIX_FLOOR = 8.0
CONTEXT_FACTOR = 2.4
MIN_CONTEXT = 48
MAX_CONTEXT = 360

REGION = {
    "west": -15.0,
    "east": 38.0,
    "south": 30.0,
    "north": 72.0
}

TRACK_MAX_AGE_MIN = 70
TRACK_MAX_DISTANCE_KM = 100.0
TRACK_MAX_SPEED_KMH = 140.0
TRACK_HISTORY_SIZE = 24
TRACK_SAME_SCAN_KM = 8.0
TRACK_MAX_PREDICTION_ERROR_KM = 25.0
TRACK_COST_REJECT = 1_000_000.0
UA = "IRIDE-open-radar/3.0"


def now():
    return datetime.now(timezone.utc)


def stamp(value):
    return value.astimezone(timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )


def attr(group, key, default=None):
    if group is None or key not in group.attrs:
        return default
    value = group.attrs[key]
    if isinstance(value, np.ndarray) and value.shape == ():
        value = value.item()
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def number(value, default=None):
    try:
        result = float(np.asarray(value).item())
        return result if np.isfinite(result) else default
    except Exception:
        return default


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(
        json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8"
    )
    temp.replace(path)


def parse_product_time(key):
    match = re.search(r"OPERA@(\d{8}T\d{4})@0@DBZH\.h5$", key)
    if not match:
        return None
    return datetime.strptime(
        match.group(1), "%Y%m%dT%H%M"
    ).replace(tzinfo=timezone.utc)


@lru_cache(maxsize=4)
def list_day(day):
    prefix = f"{day:%Y/%m/%d}/{PREFIX}/"
    token = None
    results = []
    while True:
        params = {"list-type": "2", "prefix": prefix}
        if token:
            params["continuation-token"] = token
        response = requests.get(
            f"{S3}/{BUCKET}/",
            params=params,
            timeout=TIMEOUT,
            headers={"User-Agent": UA}
        )
        response.raise_for_status()
        root = ET.fromstring(response.content)
        ns = {"s": "http://s3.amazonaws.com/doc/2006-03-01/"}
        for item in root.findall("s:Contents", ns):
            key = item.findtext("s:Key", "", ns)
            size = int(item.findtext("s:Size", "0", ns))
            if (
                key.endswith("@0@DBZH.h5")
                and 0 < size <= MAX_BYTES
                and parse_product_time(key)
            ):
                results.append((key, size))
        truncated = root.findtext("s:IsTruncated", "false", ns)
        if truncated.lower() != "true":
            break
        token = root.findtext("s:NextContinuationToken", None, ns)
        if not token:
            raise RuntimeError("Paginazione archivio OPERA incompleta.")
    return results


def latest():
    current = now()
    products = []
    for offset in range(3):
        day = (current - timedelta(days=offset)).date()
        try:
            products.extend(list_day(datetime(
                day.year, day.month, day.day, tzinfo=timezone.utc
            )))
        except Exception as exc:
            print(f"Archivio {day}: {exc}", file=sys.stderr)
    if not products:
        raise RuntimeError("Nessun prodotto OPERA DBZH trovato.")
    return max(products, key=lambda item: parse_product_time(item[0]))


def fetch(key, expected_size):
    folder = DATA / "raw"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "opera_latest.h5"
    url = f"{S3}/{BUCKET}/" + quote(key, safe="/@")
    total = 0
    with requests.get(
        url,
        stream=True,
        timeout=TIMEOUT,
        headers={"User-Agent": UA}
    ) as response:
        response.raise_for_status()
        with path.open("wb") as output:
            for chunk in response.iter_content(1024 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_BYTES:
                    raise RuntimeError(
                        "File OPERA oltre il limite consentito."
                    )
                output.write(chunk)
    if expected_size and total != expected_size:
        path.unlink(missing_ok=True)
        raise RuntimeError(
            f"Download incompleto: {total}/{expected_size} byte."
        )
    return path, url


def decode(path):
    with h5py.File(path, "r") as h:
        data_path = "dataset1/data1/data"
        if data_path not in h:
            raise RuntimeError("Dataset DBZH ODIM assente.")
        raw = h[data_path][()]
        parameter = h.get("dataset1/data1/what")
        quantity = str(attr(parameter, "quantity", "")).upper()
        if quantity != "DBZH":
            raise RuntimeError(f"Prodotto non DBZH: {quantity}")
        gain = number(attr(parameter, "gain"), 1.0)
        offset = number(attr(parameter, "offset"), 0.0)
        nodata = number(attr(parameter, "nodata"))
        undetect = number(attr(parameter, "undetect"))
        radar = raw.astype(np.float32) * gain + offset
        invalid = ~np.isfinite(radar)
        if nodata is not None:
            invalid |= raw == nodata
        if undetect is not None:
            invalid |= raw == undetect
        radar[invalid] = np.nan

        where = h.get("where")
        if where is None:
            raise RuntimeError("Metadati geografici ODIM assenti.")
        projection = attr(where, "projdef")
        xscale = number(attr(where, "xscale"))
        yscale = number(attr(where, "yscale"))
        nx = int(number(attr(where, "xsize"), radar.shape[1]))
        ny = int(number(attr(where, "ysize"), radar.shape[0]))

        if radar.shape != (ny, nx):
            raise RuntimeError(
                "Dimensioni raster e metadati ODIM non coerenti."
            )
        if not projection or xscale is None or yscale is None:
            raise RuntimeError("Georeferenziazione ODIM incompleta.")

        ll_x = number(attr(where, "LL_x"))
        ll_y = number(attr(where, "LL_y"))
        if ll_x is None or ll_y is None:
            ll_lon = number(attr(where, "LL_lon"))
            ll_lat = number(attr(where, "LL_lat"))
            if ll_lon is None or ll_lat is None:
                raise RuntimeError(
                    "Coordinate geografiche LL ODIM mancanti."
                )
            forward = Transformer.from_crs(
                CRS.from_epsg(4326),
                CRS.from_user_input(projection),
                always_xy=True
            )
            ll_x, ll_y = forward.transform(ll_lon, ll_lat)

        if xscale <= 0 or yscale <= 0:
            raise RuntimeError("Risoluzione spaziale ODIM non valida.")

        inverse = Transformer.from_crs(
            CRS.from_user_input(projection),
            CRS.from_epsg(4326),
            always_xy=True
        )
        grid = {
            "xscale_m": xscale,
            "yscale_m": yscale,
            "xsize": nx,
            "ysize": ny,
            "projection": str(projection)
        }
        product_time = None
        product_what = h.get("what")
        date_value = attr(product_what, "date")
        time_value = attr(product_what, "time")
        if date_value and time_value:
            try:
                product_time = datetime.strptime(
                    f"{date_value}{time_value[:6]}",
                    "%Y%m%d%H%M%S"
                ).replace(tzinfo=timezone.utc)
            except ValueError:
                product_time = None
        return radar, grid, inverse, (ll_x, ll_y), product_time


def haversine(a, b):
    from math import radians, sin, cos, asin, sqrt
    p1, p2 = radians(a["lat"]), radians(b["lat"])
    dp = radians(b["lat"] - a["lat"])
    dl = radians(b["lon"] - a["lon"])
    q = sin(dp / 2) ** 2 + cos(p1) * cos(p2) * sin(dl / 2) ** 2
    return 6371.0 * 2 * asin(min(1.0, sqrt(q)))


def inside_region(lat, lon):
    return (
        REGION["south"] <= lat <= REGION["north"]
        and REGION["west"] <= lon <= REGION["east"]
)

def contextual_matrix(radar, cx, cy, component_slice):
    ys, xs = component_slice
    size = int(np.ceil(
        max(xs.stop - xs.start, ys.stop - ys.start) * CONTEXT_FACTOR
    ))
    size = min(MAX_CONTEXT, max(MIN_CONTEXT, size))
    half = size // 2
    x0, y0 = int(round(cx)) - half, int(round(cy)) - half
    x1, y1 = x0 + size, y0 + size
    patch = np.zeros((size, size), dtype=np.float32)
    sx0, sy0 = max(0, x0), max(0, y0)
    sx1, sy1 = min(radar.shape[1], x1), min(radar.shape[0], y1)
    if sx1 > sx0 and sy1 > sy0:
        dx0, dy0 = sx0 - x0, sy0 - y0
        patch[dy0:dy0 + sy1 - sy0, dx0:dx0 + sx1 - sx0] = (
            radar[sy0:sy1, sx0:sx1]
        )
    patch[~np.isfinite(patch) | (patch < MATRIX_FLOOR)] = 0
    output = np.zeros((MATRIX_SIDE, MATRIX_SIDE), dtype=np.float32)
    for oy in range(MATRIX_SIDE):
        py0 = int(oy * size / MATRIX_SIDE)
        py1 = max(py0 + 1, int((oy + 1) * size / MATRIX_SIDE))
        for ox in range(MATRIX_SIDE):
            px0 = int(ox * size / MATRIX_SIDE)
            px1 = max(px0 + 1, int((ox + 1) * size / MATRIX_SIDE))
            block = patch[py0:py1, px0:px1]
            valid = block[block >= MATRIX_FLOOR]
            if valid.size:
                output[oy, ox] = float(valid.max())
    info = {
        "rows": MATRIX_SIDE,
        "cols": MATRIX_SIDE,
        "context_pixels": size,
        "floor_dbz": MATRIX_FLOOR,
        "aggregation": "maximum_dbzh",
        "vertical_information": False
    }
    return np.round(output, 1).tolist(), info


def oriented_geometry(component, x_start, y_start, grid, inverse, origin):
    """Four-corner oriented envelope in ODIM projection; no polar sorting."""
    yy, xx = np.nonzero(component)
    if len(xx) < 3:
        return [], 0.0, 0.0, 1.0
    sx, sy = grid["xscale_m"], grid["yscale_m"]
    xy = np.column_stack((xx * sx, yy * sy)).astype(np.float64)
    centre = xy.mean(axis=0)
    eigenvalues, eigenvectors = np.linalg.eigh(np.cov((xy - centre).T))
    axes = eigenvectors[:, np.argsort(eigenvalues)[::-1]]
    uv = (xy - centre) @ axes
    margin = 0.5 * np.hypot(sx, sy)
    lower = uv.min(axis=0) - margin
    upper = uv.max(axis=0) + margin
    vertices = np.array([
        [lower[0], lower[1]], [upper[0], lower[1]],
        [upper[0], upper[1]], [lower[0], upper[1]]
    ])
    pixels = (centre + vertices @ axes.T) / np.array([sx, sy])
    points = []
    ox, oy = origin
    for px, py in pixels:
        global_x = x_start + px
        global_y = y_start + py
        gx = ox + (global_x + 0.5) * sx
        gy = oy + (grid["ysize"] - 0.5 - global_y) * sy
        lon, lat = inverse.transform(gx, gy)
        if not (np.isfinite(lat) and np.isfinite(lon)):
            return [], 0.0, 0.0, 1.0
        points.append([round(float(lat), 5), round(float(lon), 5)])
    length_km = float(upper[0] - lower[0]) / 1000
    width_km = float(upper[1] - lower[1]) / 1000
    elongation = length_km / max(width_km, 0.001)
    return points, length_km, width_km, elongation


def classify_mesoscale(component, dbz, sx, sy, length_km, elongation):
    """Experimental 2D candidates; no unsupported rotation diagnoses."""
    area_km2 = float(component.sum()) * sx * sy / 1e6
    strong = component & np.isfinite(dbz) & (dbz >= 40.0)
    core_labels, count = ndimage.label(
        strong, structure=np.ones((3, 3), dtype=np.uint8)
    )
    sizes = np.bincount(core_labels[core_labels > 0]) if count else []
    cores = int(np.count_nonzero(np.asarray(sizes) >= 4))
    category, label = "unclassified_echo", "Eco non classificato"
    if cores <= 1 and area_km2 < 400:
        category, label = "isolated_cell_candidate", "Cella isolata candidata"
    if cores >= 2:
        category, label = "multicell_candidate", "Multicella candidata"
    if elongation >= 3 and length_km >= 50:
        category, label = "linear_echo_candidate", "Eco lineare candidato"
    if elongation >= 3 and length_km >= 80 and cores >= 3:
        category, label = "squall_line_candidate", "Squall Line candidata"
    if area_km2 >= 10000 and cores >= 3 and elongation < 3:
        category, label = "mcs_candidate", "MCS candidato"
    return {
        "class": category,
        "label": label,
        "status": "experimental_2d_candidate",
        "confirmed": False,
        "convective_cores": cores,
        "area_km2": round(area_km2, 2),
        "reason": (
            "Morfologia del composito DBZH 2D; "
            "MCC, MCV, hook echo e supercella non confermabili "
            "senza dati temporali, Doppler o verticali adeguati."
        )
    }


def detect(radar, grid, inverse, origin):
    mask = np.isfinite(radar) & (radar >= THRESHOLD)
    labels, count = ndimage.label(
        mask,
        structure=np.ones((3, 3), dtype=np.uint8)
    )
    objects = ndimage.find_objects(labels)
    ox, oy = origin
    cells = []
    for label_id, sl in enumerate(objects, 1):
        if sl is None:
            continue
        ys, xs = sl
        component = labels[sl] == label_id
        area = int(component.sum())
        if area < MIN_PIXELS:
            continue
        yy, xx = np.where(component)
        values = radar[sl][yy, xx]
        core = values >= 35.0
        weights = np.maximum(values - THRESHOLD + 1, 1)
        if np.count_nonzero(core) >= 4:
            weights = np.where(core, np.maximum(values - 35.0 + 1, 1), 0.0)
        cx = xs.start + float(np.average(xx, weights=weights))
        cy = ys.start + float(np.average(yy, weights=weights))
        gx = ox + (cx + 0.5) * grid["xscale_m"]
        gy = oy + (grid["ysize"] - 0.5 - cy) * grid["yscale_m"]
        lon, lat = inverse.transform(gx, gy)
        if not inside_region(float(lat), float(lon)):
            continue
        matrix, matrix_info = contextual_matrix(radar, cx, cy, sl)
        perimeter, length_km, width_km, oriented_elongation = (
            oriented_geometry(
                component, xs.start, ys.start, grid, inverse, origin
            )
        )
        mesoscala = classify_mesoscale(
            component, radar[sl],
            grid["xscale_m"], grid["yscale_m"],
            length_km, oriented_elongation
        )
        bbox_width = max(1, xs.stop - xs.start)
        bbox_height = max(1, ys.stop - ys.start)
        elongation = max(
            bbox_width / bbox_height,
            bbox_height / bbox_width
        )
        fill_ratio = area / float(bbox_width * bbox_height)
        morphology = mesoscala["class"]
        morphology_label = mesoscala["label"]
        cells.append({
            "id": f"OPERA-{label_id:05d}",
            "lat": round(float(lat), 4),
            "lon": round(float(lon), 4),
            "max_dbz": round(float(values.max()), 1),
            "mean_dbz": round(float(values.mean()), 1),
            "threshold_dbz": THRESHOLD,
            "area_pixels": area,
            "approx_area_km2": round(
                area * abs(grid["xscale_m"] * grid["yscale_m"]) / 1e6, 1
            ),
            "perimeter": perimeter,
            "perimeter_semantics": (
                "Rettangolo orientato dell'eco DBZH >= soglia; "
                "inviluppo geometrico, non confine meteorologico."
            ),
            "morphology": {
                "class": morphology,
                "label": morphology_label,
                "elongation_ratio": round(float(oriented_elongation), 2),
                "length_km": round(length_km, 2),
                "width_km": round(width_km, 2),
                "fill_ratio": round(float(fill_ratio), 3),
                "status": "morphological_candidate_not_mcs_diagnosis"
            },
            "mesoscale_classification": mesoscala,
            "grid_matrix": matrix,
            "matrix_sampling": matrix_info,
            "matrix_semantics": {
                "kind": "observed_2d_dbzh_context",
                "units": "dBZ",
                "vertical_information": False
            },
            "classification": "unclassified_radar_echo",
            "severity": {
                "vil": None,
                "echo_top": None,
                "rain_mmh": None
            }
        })

    def operational_score(cell):
        intensity = min(float(cell["max_dbz"]), 65.0)
        area = max(0.0, float(cell["approx_area_km2"]))
        area_score = min(np.log1p(area), 11.0) * 1.8
        category = cell["mesoscale_classification"]["class"]
        structure_score = {
            "squall_line_candidate": 8.0,
            "mcs_candidate": 8.0,
            "linear_echo_candidate": 5.0,
            "multicell_candidate": 4.0,
            "isolated_cell_candidate": 2.0,
        }.get(category, 0.0)
        return intensity + area_score + structure_score

    cells.sort(key=operational_score, reverse=True)
    primary = cells[:MAX_CELLS]
    extra = [c for c in cells[MAX_CELLS:] if lazio_cell(c)][:MAX_LAZIO_EXTRA]
    return primary + extra


def read_history():
    try:
        old = json.loads(HIST.read_text(encoding="utf-8"))
        if old.get("schema_version") != 2:
            return {"schema_version": 2, "tracks": {}}
        if not isinstance(old.get("tracks"), dict):
            return {"schema_version": 2, "tracks": {}}
        return old
    except Exception:
        return {"schema_version": 2, "tracks": {}}


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def bearing_degrees(a, b):
    from math import atan2, cos, degrees, radians, sin
    lat1 = radians(float(a["lat"]))
    lat2 = radians(float(b["lat"]))
    delta_lon = radians(float(b["lon"]) - float(a["lon"]))
    y = sin(delta_lon) * cos(lat2)
    x = (
        cos(lat1) * sin(lat2)
        - sin(lat1) * cos(lat2) * cos(delta_lon)
    )
    return (degrees(atan2(y, x)) + 360.0) % 360.0


def angular_difference(a, b):
    return abs((a - b + 180.0) % 360.0 - 180.0)


def destination(point, bearing, distance_km):
    from math import asin, atan2, cos, degrees, radians, sin
    angular = distance_km / 6371.0088
    direction = radians(bearing)
    lat1 = radians(float(point["lat"]))
    lon1 = radians(float(point["lon"]))
    lat2 = asin(
        sin(lat1) * cos(angular)
        + cos(lat1) * sin(angular) * cos(direction)
    )
    lon2 = lon1 + atan2(
        sin(direction) * sin(angular) * cos(lat1),
        cos(angular) - sin(lat1) * sin(lat2)
    )
    return {
        "lat": degrees(lat2),
        "lon": (degrees(lon2) + 540.0) % 360.0 - 180.0
    }


def track_prediction(track, timestamp):
    observations = track.get("observations", [])
    if len(observations) < 2:
        return None
    try:
        previous, last = observations[-2:]
        t0 = parse_time(previous["timestamp"])
        t1 = parse_time(last["timestamp"])
        interval = (t1 - t0).total_seconds() / 60.0
        if not 5.0 <= interval <= 45.0:
            return None
        speed = haversine(previous, last) / (interval / 60.0)
        if not 5.0 <= speed <= 90.0:
            return None
        bearing = bearing_degrees(previous, last)
        age = (timestamp - t1).total_seconds() / 60.0
        if age < 0:
            return None
        return destination(last, bearing, speed * age / 60.0)
    except Exception:
        return None

def track_cells(cells, timestamp, history):
    tracks = history.setdefault("tracks", {})
    active = {}
    for track_id, track in tracks.items():
        observations = track.get("observations", [])
        if not observations:
            continue
        try:
            age = (
                timestamp - parse_time(observations[-1]["timestamp"])
            ).total_seconds() / 60.0
        except Exception:
            continue
        if 0 <= age <= TRACK_MAX_AGE_MIN:
            active[track_id] = track

    track_ids = list(active)
    cell_count = len(cells)
    track_count = len(track_ids)
    assignments = {}
    if cell_count and track_count:
        costs = np.full(
            (track_count, cell_count),
            TRACK_COST_REJECT,
            dtype=np.float64
        )
        for ti, track_id in enumerate(track_ids):
            track = active[track_id]
            last = track["observations"][-1]
            try:
                age = (
                    timestamp - parse_time(last["timestamp"])
                ).total_seconds() / 60.0
                distance_limit = (
                    TRACK_SAME_SCAN_KM if age == 0
                    else min(
                        TRACK_MAX_DISTANCE_KM,
                        max(5.0, age * TRACK_MAX_SPEED_KMH / 60.0)
                    )
                )
            except Exception:
                continue
            predicted = track_prediction(track, timestamp)
            for ci, cell in enumerate(cells):
                distance = haversine(last, cell)
                if age == 0:
                    if distance <= TRACK_SAME_SCAN_KM:
                        costs[ti, ci] = distance
                    continue
                if distance > distance_limit:
                    continue
                if predicted is not None:
                    prediction_error = haversine(predicted, cell)
                    if prediction_error > TRACK_MAX_PREDICTION_ERROR_KM:
                        continue
                    cost = (
                        prediction_error * 0.75
                        + distance * 0.25
                    )
                else:
                    cost = distance

                if len(track.get("observations", [])) >= 2:
                    previous = track["observations"][-2]
                    try:
                        old_bearing = bearing_degrees(previous, last)
                        new_bearing = bearing_degrees(last, cell)
                        turn = angular_difference(old_bearing, new_bearing)
                        if turn > 100.0 and age > 0:
                            cost += (turn - 100.0) * 0.35
                    except Exception:
                        pass
                costs[ti, ci] = cost

        # Reject near-tied associations rather than inventing motion.
        eligible = costs < TRACK_COST_REJECT
        for ti in range(track_count):
            candidates = np.sort(costs[ti, eligible[ti]])
            if len(candidates) > 1 and candidates[1] - candidates[0] < 5.0:
                costs[ti, :] = TRACK_COST_REJECT
        for ci in range(cell_count):
            candidates = np.sort(costs[eligible[:, ci], ci])
            if len(candidates) > 1 and candidates[1] - candidates[0] < 5.0:
                costs[:, ci] = TRACK_COST_REJECT
        row_indices, col_indices = linear_sum_assignment(costs)
        for ti, ci in zip(row_indices, col_indices):
            if costs[ti, ci] < TRACK_COST_REJECT:
                assignments[int(ci)] = track_ids[int(ti)]

    current_stamp = stamp(timestamp)
    for index, cell in enumerate(cells):
        track_id = assignments.get(index)
        if track_id is None:
            track_id = f"IRIDE-{timestamp:%Y%m%dT%H%M}-{index:03d}"
            suffix = 0
            base_id = track_id
            while track_id in tracks:
                suffix += 1
                track_id = f"{base_id}-{suffix:02d}"
            tracks[track_id] = {"observations": []}

        track = tracks[track_id]
        observations = track.setdefault("observations", [])
        observation = {
            "timestamp": current_stamp,
            "lat": cell["lat"],
            "lon": cell["lon"],
            "max_dbz": cell["max_dbz"]
        }
        if observations and observations[-1]["timestamp"] == current_stamp:
            observations[-1] = observation
        else:
            observations.append(observation)
        del observations[:-TRACK_HISTORY_SIZE]

        track_data = {
            "track_id": track_id,
            "observations": observations[-TRACK_HISTORY_SIZE:],
            "forecast_status": "insufficient_observations",
            "real_vector": None,
            "forecast_30m": None,
            "forecast_60m": None,
            "forecast_180m": None,
            "speed_kmh": None,
            "observed_interval_minutes": None,
            "motion_quality": "insufficient_history"
        }

        # Observed motion is independent of forecast eligibility.
        if len(observations) >= 2:
            p1, p2 = observations[-2:]
            minutes = (parse_time(p2["timestamp"]) - parse_time(p1["timestamp"])).total_seconds() / 60.0
            if 5.0 <= minutes <= 45.0:
                speed = haversine(p1, p2) * 60.0 / minutes
                if 0.0 <= speed <= TRACK_MAX_SPEED_KMH:
                    track_data.update({
                        "real_vector": [[p1["lat"], p1["lon"]], [p2["lat"], p2["lon"]]],
                        "speed_kmh": round(speed, 1),
                        "observed_interval_minutes": round(minutes, 1),
                        "motion_quality": "two_scan_observed_displacement"
                    })

        if len(observations) >= 3:
            p0, p1, p2 = observations[-3:]
            try:
                t0 = parse_time(p0["timestamp"])
                t1 = parse_time(p1["timestamp"])
                t2 = parse_time(p2["timestamp"])
                minutes1 = (t1 - t0).total_seconds() / 60.0
                minutes2 = (t2 - t1).total_seconds() / 60.0
            except Exception:
                minutes1 = minutes2 = -1

            if (
                5.0 <= minutes1 <= 45.0
                and 5.0 <= minutes2 <= 45.0
                and 0.5 <= minutes2 / minutes1 <= 2.0
            ):
                distance1 = haversine(p0, p1)
                distance2 = haversine(p1, p2)
                speed1 = distance1 / (minutes1 / 60.0)
                speed2 = distance2 / (minutes2 / 60.0)
                bearing1 = bearing_degrees(p0, p1)
                bearing2 = bearing_degrees(p1, p2)
                turn = angular_difference(bearing1, bearing2)
                if (
                    5.0 <= speed1 <= 90.0
                    and 5.0 <= speed2 <= 90.0
                    and turn <= 45.0
                ):
                    def predict(future_minutes):
                        distance = speed2 * future_minutes / 60.0
                        point = destination(p2, bearing2, distance)
                        return [
                            round(point["lat"], 5),
                            round(point["lon"], 5)
                        ]

                    track_data.update({
                        "forecast_status":
                            "experimental_consistent_motion_extrapolation",
                        "real_vector": [
                            [p1["lat"], p1["lon"]],
                            [p2["lat"], p2["lon"]]
                        ],
                        "forecast_30m": [
                            [p2["lat"], p2["lon"]], predict(30)
                        ],
                        "forecast_60m": [
                            [p2["lat"], p2["lon"]], predict(60)
                        ],
                        "forecast_180m": [
                            [p2["lat"], p2["lon"]], predict(180)
                        ],
                        "speed_kmh": round(speed2, 1),
                        "observed_interval_minutes": round(minutes2, 1),
                        "motion_quality":
                            "two_interval_direction_speed_consistency"
                    })

        cell["track_id"] = track_id
        cell["track"] = track_data
        cell["vectors"] = {
            "real": track_data["real_vector"],
            "predictive_30m": track_data["forecast_30m"],
            "predictive_60m": track_data["forecast_60m"],
            "predictive_180m": track_data["forecast_180m"],
            "forecast_status": track_data["forecast_status"]
        }

    history["tracks"] = active | {
        cell["track_id"]: tracks[cell["track_id"]]
        for cell in cells
    }
    return cells, history


def restore_recent_observations(product_time, history):
    """Fill scheduling gaps using actual archived scans, never interpolated cells."""
    last_times = []
    for track in history.get("tracks", {}).values():
        try:
            last_times.append(parse_time(track["observations"][-1]["timestamp"]))
        except (KeyError, IndexError, ValueError, TypeError):
            continue
    last_time = max(last_times) if last_times else None
    if last_time and product_time <= last_time:
        return history
    if last_time and (product_time-last_time).total_seconds() <= 1800:
        return history

    products = []
    for offset in (1, 0):
        day = (product_time-timedelta(days=offset)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        try:
            products.extend(list_day(day))
        except Exception as exc:
            print(f"Storico OPERA non disponibile: {exc}", file=sys.stderr)
    candidates = sorted(
        (item for item in products
         if 5 <= (product_time-parse_product_time(item[0])).total_seconds()/60 <= 60
         and (last_time is None or parse_product_time(item[0]) > last_time)),
        key=lambda item: parse_product_time(item[0]), reverse=True
    )
    selected = []
    next_time = product_time
    for item in candidates:
        scan_time = parse_product_time(item[0])
        if (next_time-scan_time).total_seconds() >= 600:
            selected.append(item)
            next_time = scan_time
        if len(selected) == 3:
            break
    for key, size in reversed(selected):
        path = None
        try:
            path, _ = fetch(key, size)
            radar, grid, inverse, origin, decoded_time = decode(path)
            scan_time = parse_product_time(key)
            if decoded_time and abs((decoded_time-scan_time).total_seconds()) > 120:
                raise ValueError("Timestamp storico ODIM incoerente")
            detected = detect(radar, grid, inverse, origin)
            _, history = track_cells(detected, scan_time, history)
            print(f"Storico recuperato: {stamp(scan_time)}, {len(detected)} celle")
        except Exception as exc:
            print(f"Scansione storica saltata: {exc}", file=sys.stderr)
        finally:
            if path:
                path.unlink(missing_ok=True)
    return history

def png_chunk(kind, data):
    body = kind + data
    return (
        struct.pack(">I", len(data))
        + body
        + struct.pack(">I", zlib.crc32(body) & 0xffffffff)
    )


def write_png(path, width, height, rgba):
    rgba = np.asarray(rgba, dtype=np.uint8)
    if rgba.shape != (height, width, 4):
        raise ValueError(
            f"Raster RGBA non valido: {rgba.shape}; "
            f"atteso {(height, width, 4)}"
        )
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        raw.extend(rgba[y].tobytes())
    header = struct.pack(">2I", width, height)
    header += bytes([8, 6, 0, 0, 0])
    content = (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", header)
        + png_chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + png_chunk(b"IEND", b"")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_bytes(content)
    temp.replace(path)


def generate_radar_overlay(radar, grid, origin):
    width = 720
    height = 1007
    west = REGION["west"]
    east = REGION["east"]
    south = REGION["south"]
    north = REGION["north"]

    longitudes = west + (
        np.arange(width, dtype=np.float64) + 0.5
    ) * (east - west) / width
    mercator_north = np.log(
        np.tan(np.pi / 4 + np.deg2rad(north) / 2)
    )
    mercator_south = np.log(
        np.tan(np.pi / 4 + np.deg2rad(south) / 2)
    )
    mercator_y = mercator_north - (
        np.arange(height, dtype=np.float64) + 0.5
    ) * (mercator_north - mercator_south) / height
    latitudes = np.rad2deg(
        2 * np.arctan(np.exp(mercator_y)) - np.pi / 2
    )
    lon_grid, lat_grid = np.meshgrid(longitudes, latitudes)
    forward = Transformer.from_crs(
        CRS.from_epsg(4326),
        CRS.from_user_input(grid["projection"]),
        always_xy=True
    )
    projected_x, projected_y = forward.transform(lon_grid, lat_grid)
    ox, oy = origin
    pixel_x_float = (projected_x - ox) / grid["xscale_m"] - 0.5
    pixel_y_float = (
        grid["ysize"] - 0.5
    ) - (projected_y - oy) / grid["yscale_m"]
    valid = (
        np.isfinite(projected_x)
        & np.isfinite(projected_y)
        & (pixel_x_float >= -0.5)
        & (pixel_x_float < grid["xsize"] - 0.5)
        & (pixel_y_float >= -0.5)
        & (pixel_y_float < grid["ysize"] - 0.5)
    )
    pixel_x = np.zeros((height, width), dtype=np.int32)
    pixel_y = np.zeros((height, width), dtype=np.int32)
    pixel_x[valid] = np.rint(pixel_x_float[valid]).astype(np.int32)
    pixel_y[valid] = np.rint(pixel_y_float[valid]).astype(np.int32)
    sampled = np.full((height, width), np.nan, dtype=np.float32)
    sampled[valid] = radar[pixel_y[valid], pixel_x[valid]]
    rgba = np.zeros((height, width, 4), dtype=np.uint8)
    classes = [
        (15.0, 25.0, (57, 126, 232)),
        (25.0, 30.0, (36, 189, 112)),
        (30.0, 35.0, (244, 212, 62)),
        (35.0, 45.0, (240, 120, 50)),
        (45.0, float("inf"), (237, 66, 200))
    ]
    for lower, upper, rgb in classes:
        selected = (
            np.isfinite(sampled)
            & (sampled >= lower)
            & (sampled < upper)
        )
        rgba[selected, 0] = rgb[0]
        rgba[selected, 1] = rgb[1]
        rgba[selected, 2] = rgb[2]
        rgba[selected, 3] = 230

    path = ROOT / "docs" / "data" / "iride_radar.png"
    write_png(path, width, height, rgba)
    return {
        "image": "data/iride_radar.png",
        "bounds": [[south, west], [north, east]],
        "width": width,
        "height": height,
        "format": "PNG RGBA",
        "opacity": 0.82,
        "minimum_dbz": 15,
        "transparent_below_dbz": 15,
        "georeferencing": (
            "EPSG:3857 pixel-centre sampling "
            "from ODIM projection"
        ),
        "timestamp": None
    }


def main():
    global S3, BUCKET
    started = now()
    source_path = None
    try:
        source_id = "OPERA"
        try:
            errors = []
            for endpoint, bucket, archive_name in OPERA_ARCHIVES:
                S3, BUCKET = endpoint, bucket
                list_day.cache_clear()
                try:
                    key, size = latest()
                    key_time = parse_product_time(key)
                    age = (now() - key_time).total_seconds() / 60
                    if not -5 <= age <= 90:
                        raise RuntimeError(f"Prodotto OPERA obsoleto: {age:.1f} minuti")
                    source_path, source_url = fetch(key, size)
                    radar, grid, inverse, origin, decoded_time = decode(source_path)
                    if decoded_time and abs((decoded_time-key_time).total_seconds()) > 120:
                        raise RuntimeError("Timestamp ODIM e archivio non coerenti")
                    product_time = decoded_time or key_time
                    source = {
                        "provider": "EUMETNET OPERA",
                        "archive": archive_name,
                        "url": source_url,
                        "object_key": key,
                        "product": "OPERA DBZH composite",
                        "license": "CC BY 4.0",
                        "license_url": "https://creativecommons.org/licenses/by/4.0/",
                        "attribution": "EUMETNET OPERA · CC BY 4.0 · elaborazione I.R.I.D.E."
                    }
                    break
                except Exception as exc:
                    errors.append(f"{archive_name}: {exc}")
                    print(errors[-1], file=sys.stderr)
            else:
                raise RuntimeError("; ".join(errors))
        except Exception as opera_error:
            print(
                f"OPERA non disponibile: {opera_error}; provo Radar-DPC",
                file=sys.stderr
            )
            source_id = "DPC_VMI"
            radar, grid, inverse, origin, product_time, source = (
                radar_dpc.acquire(DATA / "raw")
            )
            source["fallback_reason"] = str(opera_error)

        history = read_history()
        if history.get("source_id", "OPERA") != source_id:
            history = {"schema_version": 2, "tracks": {}}
        if source_id == "OPERA":
            history = restore_recent_observations(product_time, history)
        history["source_id"] = source_id

        cells = detect(radar, grid, inverse, origin)
        if source_id == "DPC_VMI":
            for cell in cells:
                cell["id"] = cell["id"].replace("OPERA-", "DPC-")
                cell["matrix_semantics"]["kind"] = "observed_2d_vmi_context"

        radar_overlay = generate_radar_overlay(radar, grid, origin)
        radar_overlay["timestamp"] = stamp(product_time)
        cells, history = track_cells(cells, product_time, history)

        for index, cell in enumerate(cells):
            cell["3d_available"] = index < MAX_3D_CELLS or lazio_cell(cell)
            cell["3d_rank"] = (
                index + 1 if cell["3d_available"] else None
            )

        payload = {
            "schema_version": 6,
            "product": (
                "I.R.I.D.E. — Integrated Radar Imaging "
                "& Detection Engine"
            ),
            "status": "ok",
            "timestamp": stamp(product_time),
            "generated_at": stamp(now()),
            "region": REGION,
            "source": source,
            "grid": grid,
            "radar_overlay": radar_overlay,
            "processing": {
                "threshold_dbz": THRESHOLD,
                "minimum_cell_pixels": MIN_PIXELS,
                "maximum_detected_cells": MAX_CELLS + MAX_LAZIO_EXTRA,
                "regional_extra_limit": MAX_LAZIO_EXTRA,
                "maximum_3d_cells": MAX_CELLS + MAX_LAZIO_EXTRA,
                "primary_3d_limit": MAX_3D_CELLS,
                "morphology": (
                    "2D DBZH morphology only; "
                    "mesoscale classes are not confirmed"
                ),
                "matrix_size": [MATRIX_SIDE, MATRIX_SIDE],
                "tracking": (
                    "one-to-one global assignment "
                    "with motion-aware prediction "
                    "and distance gating"
                ),
                "forecast": (
                    "experimental geodesic extrapolation "
                    "after three observations with "
                    "two coherent motion intervals"
                ),
                "vertical_data": (
                    "not available from 2D DBZH composite"
                )
            },
            "cell_count": len(cells),
            "cells": cells
        }

        save(DATA / "iride.json", payload)
        save(ROOT / "docs" / "data" / "iride.json", payload)
        save(HIST, history)
        save(DATA / "status.json", {
            "status": "ok",
            "timestamp": payload["timestamp"],
            "source": source_id,
            "cell_count": len(cells),
            "cells_3d": sum(bool(c.get("3d_available")) for c in cells),
            "elapsed_seconds": round(
                (now() - started).total_seconds(), 1
            )
        })
        print(
            f"IRIDE OK: {len(cells)} celle; "
            f"{min(len(cells), MAX_3D_CELLS)} abilitate 3D; "
            f"{payload['timestamp']}"
        )
    except Exception as error:
        save(DATA / "status.json", {
            "status": "error",
            "generated_at": stamp(now()),
            "message": str(error),
            "previous_data_preserved": True,
            "map_fallback": "RainViewer (frontend)"
        })
        traceback.print_exc()
        raise
    finally:
        if source_path:
            source_path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
