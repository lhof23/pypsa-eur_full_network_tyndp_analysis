"""
OpenInfraMap substations around given points (for the TYNDP 2024 projects).

Same source and tile handling as
netzentwicklungsplan_2025/download_oim_substations.py, but only the tiles
around the points asked for are downloaded, and everything is cached in
CACHE_FILE (substations and the tiles already downloaded), so later runs need
no internet.
"""

import json
import math
import time
from pathlib import Path

import requests

OIM_TILE_URL = "https://openinframap.org/map/power/{z}/{x}/{y}.pbf"
ZOOM = 9
HEADERS = {"User-Agent": "TYNDP-Grid-Project-Research/1.0"}
LAYERS = ["power_substation", "power_substation_point"]


def distance_km(p, q):
    """Great-circle distance between two (lon, lat) points [km]."""
    lon1, lat1, lon2, lat2 = map(math.radians, [p[0], p[1], q[0], q[1]])
    a = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 6371.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


# ---------------------------------------------------------------------------
# Tile helpers (from download_oim_substations.py)
# ---------------------------------------------------------------------------

def lonlat_to_tile(lon, lat, zoom):
    n = 2 ** zoom
    x = int((lon + 180.0) / 360.0 * n)
    lat_rad = math.radians(lat)
    y = int((1 - math.asinh(math.tan(lat_rad)) / math.pi) / 2 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def tile_xy_to_lonlat(px, py, zoom, tile_x, tile_y, extent=4096):
    """Convert OIM tile-local coordinates to WGS84."""
    n = 2 ** zoom
    global_x = tile_x + px / extent
    # Important: flip Y to match OIM decoded coordinates.
    global_y = tile_y + (extent - py) / extent
    lon = global_x / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * global_y / n))))
    return lon, lat


def representative_point(geometry, zoom, tile_x, tile_y, extent=4096):
    """A point for an OIM substation: the point itself, or the mean of the outer ring."""
    kind, coords = geometry["type"], geometry["coordinates"]
    if kind == "Point":
        return tile_xy_to_lonlat(coords[0], coords[1], zoom, tile_x, tile_y, extent)
    if kind == "Polygon":
        ring = coords[0]
    elif kind == "MultiPolygon":
        ring = max((polygon[0] for polygon in coords), key=len)
    else:
        return None
    points = [tile_xy_to_lonlat(x, y, zoom, tile_x, tile_y, extent) for x, y in ring]
    return (sum(p[0] for p in points) / len(points), sum(p[1] for p in points) / len(points))


def tiles_around(point, radius_km, zoom=ZOOM):
    """Tiles covering the box of radius_km around point (lon, lat)."""
    lon, lat = point
    dlat = radius_km / 111.0
    dlon = radius_km / (111.0 * max(math.cos(math.radians(lat)), 0.1))
    x0, y1 = lonlat_to_tile(lon - dlon, lat - dlat, zoom)
    x1, y0 = lonlat_to_tile(lon + dlon, lat + dlat, zoom)
    return {(zoom, x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)}


# ---------------------------------------------------------------------------
# Cached substation database
# ---------------------------------------------------------------------------

class SubstationDatabase:
    """OIM substations, downloaded tile by tile on demand and cached."""

    def __init__(self, cache_file):
        self.cache_file = Path(cache_file)
        self.tiles = set()
        self.substations = {}
        if self.cache_file.exists():
            data = json.loads(self.cache_file.read_text(encoding="utf-8"))
            self.tiles = {tuple(t) for t in data.get("tiles", [])}
            self.substations = data.get("substations", {})
        self.session = None

    def save(self):
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        self.cache_file.write_text(json.dumps({
            "source": OIM_TILE_URL,
            "tiles": sorted(self.tiles),
            "substations": self.substations,
        }), encoding="utf-8")

    def download(self, points, radius_km):
        """Download the tiles around the points that are not cached yet."""
        missing = set().union(*(tiles_around(p, radius_km) for p in points)) - self.tiles if points else set()
        if not missing:
            return
        import mapbox_vector_tile

        if self.session is None:
            self.session = requests.Session()
            self.session.headers.update(HEADERS)

        print(f"\nDownloading {len(missing)} OpenInfraMap tiles with substations...")
        failed = 0
        for i, (z, x, y) in enumerate(sorted(missing), start=1):
            try:
                response = self.session.get(OIM_TILE_URL.format(z=z, x=x, y=y), timeout=30)
                response.raise_for_status()
                tile = mapbox_vector_tile.decode(response.content)
            except Exception as exc:  # retried on the next run
                failed += 1
                print(f"  FAILED {z}/{x}/{y}: {exc}")
                continue

            for layer_name in LAYERS:
                layer = tile.get(layer_name)
                if not layer:
                    continue
                extent = layer.get("extent", 4096)
                for feature in layer["features"]:
                    props = feature.get("properties", {})
                    if props.get("osm_id") is None:
                        continue
                    point = representative_point(feature["geometry"], z, x, y, extent)
                    if point is None:
                        continue
                    key = str(props["osm_id"])
                    # Prefer point-layer records over polygon records
                    if key not in self.substations or layer_name == "power_substation_point":
                        self.substations[key] = {
                            "osm_id": props["osm_id"],
                            "name": props.get("name"),
                            "voltage": props.get("voltage"),
                            "operator": props.get("operator"),
                            "x": point[0],
                            "y": point[1],
                        }
            self.tiles.add((z, x, y))
            if i % 25 == 0:
                print(f"  {i}/{len(missing)} tiles")
                self.save()
            time.sleep(0.1)

        self.save()
        print(f"  done ({failed} failed), {len(self.substations)} substations cached in {self.cache_file}")

    def near(self, point, radius_km):
        """Named substations within radius_km of point, with their distance."""
        result = []
        for s in self.substations.values():
            if not s.get("name"):
                continue
            d = distance_km(point, (s["x"], s["y"]))
            if d <= radius_km:
                result.append(dict(s, distance=d))
        return result
