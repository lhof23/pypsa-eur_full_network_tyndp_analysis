
import json
import math
import time
from pathlib import Path
from collections import Counter

import geopandas as gpd
import requests
import mapbox_vector_tile

from shapely.geometry import (
    box,
    shape,
    Point,
    Polygon,
    MultiPolygon,
)


# ------------------------------------------------------------
# CONFIGURATION
# ------------------------------------------------------------

OUTPUT_DIR = Path("data/transmission_projects/netzentwicklungsplan_2025")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

OUTPUT_FILE = OUTPUT_DIR / "other" / "german_substations.geojson"

ZOOM = 9

OIM_TILE_URL = "https://openinframap.org/map/power/{z}/{x}/{y}.pbf"

HEADERS = {
    "User-Agent": "NEP-Grid-Project-Research/1.0"
}


# ------------------------------------------------------------
# GERMANY BOUNDARY
# ------------------------------------------------------------
# Option A: If you already have a GeoDataFrame called germany,
# use it directly and skip loading the boundary file.
#
# Option B: Load a Germany boundary GeoJSON here.
# It must be in longitude/latitude (EPSG:4326).

GERMANY_GEOJSON_PATH = "data/transmission_projects/netzentwicklungsplan_2025/other/germany.geojson"

germany_gdf = gpd.read_file(GERMANY_GEOJSON_PATH)

if germany_gdf.crs is not None:
    germany_gdf = germany_gdf.to_crs("EPSG:4326")

germany_geometry = germany_gdf.loc[
    germany_gdf["CNTR_ID"] == "DE", "geometry"
].union_all()

if germany_geometry.is_empty:
    raise ValueError("Germany boundary geometry is empty.")


# ------------------------------------------------------------
# TILE HELPERS
# ------------------------------------------------------------

def lonlat_to_tile(lon, lat, zoom):
    n = 2 ** zoom

    x = int((lon + 180.0) / 360.0 * n)

    lat_rad = math.radians(lat)
    y = int(
        (1 - math.asinh(math.tan(lat_rad)) / math.pi)
        / 2 * n
    )

    x = max(0, min(n - 1, x))
    y = max(0, min(n - 1, y))

    return x, y


def tile_to_lonlat_bounds(x, y, zoom):
    n = 2 ** zoom

    west = x / n * 360.0 - 180.0
    east = (x + 1) / n * 360.0 - 180.0

    north = math.degrees(
        math.atan(math.sinh(math.pi * (1 - 2 * y / n)))
    )
    south = math.degrees(
        math.atan(math.sinh(math.pi * (1 - 2 * (y + 1) / n)))
    )

    return west, south, east, north


def get_tiles_for_geometry(geometry, zoom):
    minx, miny, maxx, maxy = geometry.bounds

    x_min, y_max = lonlat_to_tile(minx, miny, zoom)
    x_max, y_min = lonlat_to_tile(maxx, maxy, zoom)

    tiles = []

    for x in range(x_min, x_max + 1):
        for y in range(y_min, y_max + 1):
            west, south, east, north = tile_to_lonlat_bounds(
                x, y, zoom
            )

            if geometry.intersects(box(west, south, east, north)):
                tiles.append((zoom, x, y))

    return tiles


# ------------------------------------------------------------
# OIM COORDINATE CONVERSION
# ------------------------------------------------------------

def tile_xy_to_lonlat(px, py, zoom, tile_x, tile_y, extent=4096):
    """Convert OIM tile-local coordinates to WGS84."""
    n = 2 ** zoom

    global_x = tile_x + px / extent

    # Important: flip Y to match OIM decoded coordinates.
    global_y = tile_y + (extent - py) / extent

    lon = global_x / n * 360.0 - 180.0

    lat = math.degrees(
        math.atan(
            math.sinh(
                math.pi * (1 - 2 * global_y / n)
            )
        )
    )

    return lon, lat


def representative_point_from_tile_geometry(
    geometry, zoom, tile_x, tile_y, extent=4096
):
    """Return a representative geographic point for an OIM geometry."""
    geom_type = geometry["type"]
    coords = geometry["coordinates"]

    if geom_type == "Point":
        lon, lat = tile_xy_to_lonlat(
            coords[0], coords[1], zoom, tile_x, tile_y, extent
        )
        return Point(lon, lat)

    def convert_ring(ring):
        return [
            tile_xy_to_lonlat(
                x, y, zoom, tile_x, tile_y, extent
            )
            for x, y in ring
        ]

    if geom_type == "Polygon":
        converted = [convert_ring(ring) for ring in coords]
        geom = Polygon(converted[0], converted[1:])

    elif geom_type == "MultiPolygon":
        converted = [
            [convert_ring(ring) for ring in polygon]
            for polygon in coords
        ]
        geom = MultiPolygon([
            Polygon(polygon[0], polygon[1:])
            for polygon in converted
        ])

    else:
        raise ValueError(
            f"Unsupported geometry type: {geom_type}"
        )

    return geom.representative_point()


# ------------------------------------------------------------
# DOWNLOAD AND EXTRACT SUBSTATIONS
# ------------------------------------------------------------

session = requests.Session()
session.headers.update(HEADERS)

tiles = get_tiles_for_geometry(germany_geometry, ZOOM)

substations = {}
layer_counts = Counter()
failed_tiles = []

for i, (z, x, y) in enumerate(tiles, start=1):
    url = OIM_TILE_URL.format(z=z, x=x, y=y)

    try:
        response = session.get(url, timeout=30)
        response.raise_for_status()

        tile = mapbox_vector_tile.decode(response.content)

        for layer_name in [
            "power_substation",
            "power_substation_point",
        ]:
            layer = tile.get(layer_name)

            if not layer:
                continue

            layer_counts[layer_name] += len(layer["features"])
            extent = layer.get("extent", 4096)

            for feature in layer["features"]:
                props = feature.get("properties", {})
                osm_id = props.get("osm_id")

                if osm_id is None:
                    continue

                key = str(osm_id)

                point = representative_point_from_tile_geometry(
                    feature["geometry"],
                    z,
                    x,
                    y,
                    extent,
                )

                # Exclude features outside Germany.
                if not germany_geometry.covers(point):
                    continue

                record = {
                    "osm_id": osm_id,
                    "name": props.get("name"),
                    "voltage": props.get("voltage"),
                    "operator": props.get("operator"),
                    "substation": props.get("substation"),
                    "longitude": point.x,
                    "latitude": point.y,
                    "layer": layer_name,
                }

                # Prefer point-layer records over polygon records.
                if (
                    key not in substations
                    or layer_name == "power_substation_point"
                ):
                    substations[key] = record

        print(f"[{i}/{len(tiles)}] Downloaded {z}/{x}/{y}")

    except Exception as exc:
        failed_tiles.append((z, x, y, str(exc)))
        print(f"FAILED {z}/{x}/{y}: {exc}")

    time.sleep(0.1)


# ------------------------------------------------------------
# SAVE DATABASE
# ------------------------------------------------------------

if failed_tiles:
    raise RuntimeError(
        f"{len(failed_tiles)} tiles failed. "
        "Fix or retry these before saving the database."
    )

records = list(substations.values())

substations_gdf = gpd.GeoDataFrame(
    records,
    geometry=[
        Point(record["longitude"], record["latitude"])
        for record in records
    ],
    crs="EPSG:4326",
)

substations_gdf.to_file(OUTPUT_FILE, driver="GeoJSON")

print("\n--- SUMMARY ---")
print("Zoom:", ZOOM)
print("Tiles attempted:", len(tiles))
print("Failed tiles:", len(failed_tiles))
print("Features per layer:", dict(layer_counts))
print("Unique substations in Germany:", len(records))
print(
    "Named substations:",
    sum(bool(r["name"]) for r in records),
)
print("Saved:", OUTPUT_FILE.resolve())
