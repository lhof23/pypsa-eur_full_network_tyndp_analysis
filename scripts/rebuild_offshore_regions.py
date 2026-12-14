
# SPDX-FileCopyrightText: Contributors to PyPSA-Eur
# SPDX-License-Identifier: MIT

import logging
import time
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pypsa
import requests
import shapely
from shapely.geometry import MultiPoint, Point
from shapely.ops import voronoi_diagram

logger = logging.getLogger(__name__)

# Onshore/offshore classification of the buses (virtualpowerline keeps
# onshore_bus as it is):
#   * farther than CLOSE_CALL_M from the coastline of country_shapes: on its
#     land -> onshore, otherwise offshore (inside an offshore shape)
#   * within CLOSE_CALL_M of it (close calls): that coastline (NUTS
#     1:1 000 000) is off by up to about 2 km, so these buses are checked
#     against OpenStreetMap's land polygons (natural=coastline, the map the
#     network's buses come from): on land or at sea within OSM_ONSHORE_BUFFER_M
#     of it -> onshore (in case the OSM coastline or a bus's position is not
#     exact, e.g. a substation on a quay), farther out at sea -> offshore
# The land polygons are downloaded once to OSM_LAND_ZIP (about 930 MB, next to
# this repository in virtualpowerline/external/); only the polygons near the
# close calls are read, offline.
# onshore_bus decides which buses simplify_network protects from the stub
# removal (offshore buses and their path to land). Which buses get offshore
# wind potential is decided by substation_off (offshore buses and the
# highest-voltage bus of each substation on land), which this does not change
# except for setting it for offshore buses.
# OpenStreetMap data (c) OpenStreetMap contributors, ODbL.
CLOSE_CALL_M = 5_000
OSM_ONSHORE_BUFFER_M = 500
OSM_SEARCH_M = 7_000

OSM_LAND_URL = "https://osmdata.openstreetmap.de/download/land-polygons-split-4326.zip"
# Snakemake runs this script from the PyPSA-Eur directory
OSM_LAND_ZIP = Path.cwd().parent / "osm_land_polygons" / "land-polygons-split-4326.zip"
OSM_LAND_LAYER = "land-polygons-split-4326/land_polygons.shp"


def download_osm_land(attempts=10):
    """
    Download the OSM land polygons to OSM_LAND_ZIP once (about 930 MB). The
    download is resumed where it broke off (HTTP range requests), so a dropped
    connection only costs the missing part.
    """
    if OSM_LAND_ZIP.exists():
        return
    OSM_LAND_ZIP.parent.mkdir(parents=True, exist_ok=True)
    partial = OSM_LAND_ZIP.with_suffix(".zip.part")

    total = int(requests.head(OSM_LAND_URL, allow_redirects=True, timeout=60).headers["content-length"])
    logger.info(
        "Downloading the OpenStreetMap land polygons (%.0f MB) to %s (once).",
        total / 1e6, OSM_LAND_ZIP,
    )

    for attempt in range(1, attempts + 1):
        done = partial.stat().st_size if partial.exists() else 0
        if done >= total:
            break
        try:
            headers = {"Range": f"bytes={done}-"} if done else {}
            with requests.get(OSM_LAND_URL, headers=headers, stream=True, timeout=120) as response:
                response.raise_for_status()
                if done and response.status_code != 206:
                    done = 0  # server ignored the range: start again
                with open(partial, "ab" if done else "wb") as f:
                    for chunk in response.iter_content(chunk_size=8 * 1024 * 1024):
                        f.write(chunk)
        except requests.RequestException as error:
            got = partial.stat().st_size if partial.exists() else 0
            logger.warning(
                "Download interrupted at %.0f of %.0f MB (attempt %s of %s): %s; resuming.",
                got / 1e6, total / 1e6, attempt, attempts, error,
            )
            time.sleep(5 * attempt)

    if not partial.exists() or partial.stat().st_size != total:
        raise RuntimeError(
            f"Download of {OSM_LAND_URL} incomplete after {attempts} attempts; run again "
            f"to resume, or download it by hand to {OSM_LAND_ZIP}."
        )
    partial.replace(OSM_LAND_ZIP)
    logger.info("Download complete.")


def read_osm_land_near(points):
    """
    OSM land polygons within OSM_SEARCH_M of the points (EPSG:3035). Reads
    the rectangle around all points (a plain rectangle filter is fast; a
    complex mask is not) and keeps the polygons near a point.
    """
    download_osm_land()
    # Rectangle in longitude/latitude around the points plus OSM_SEARCH_M.
    # (Not by reprojecting a rectangle from EPSG:3035: its edges curve in
    # lon/lat, so its corners miss land far north, e.g. northern Norway.)
    lonlat = points.to_crs(4326)
    west, south, east, north = lonlat.total_bounds
    pad_lat = OSM_SEARCH_M / 111_320
    pad_lon = OSM_SEARCH_M / (111_320 * np.cos(np.radians(min(max(abs(south), abs(north)), 89))))
    bbox = (
        max(west - pad_lon, -180), max(south - pad_lat, -90),
        min(east + pad_lon, 180), min(north + pad_lat, 90),
    )
    logger.info("Reading the OpenStreetMap land polygons...")
    land = gpd.read_file(f"/vsizip/{OSM_LAND_ZIP.as_posix()}/{OSM_LAND_LAYER}", bbox=bbox)
    land = land.to_crs(3035).geometry.values
    tree = shapely.STRtree(land)
    _, near = tree.query(points.values, predicate="dwithin", distance=OSM_SEARCH_M)
    land = shapely.make_valid(land[np.unique(near)])
    logger.info("Kept %s OpenStreetMap land polygons near the close calls.", len(land))
    return land


def distance_to_edge(points, polygon):
    """Distance of each point to the edge of the polygon [m]."""
    pieces = []
    for line in shapely.get_parts(polygon.boundary):
        coords = shapely.get_coordinates(line)
        for i in range(0, len(coords) - 1, 200):
            pieces.append(shapely.LineString(coords[i:i + 201]))
    tree = shapely.STRtree(pieces)
    (point_index, _), distance = tree.query_nearest(points, return_distance=True, all_matches=False)
    result = np.empty(len(points))
    result[point_index] = distance
    return result


def voronoi(points, outline):
    """Create Voronoi polygons for points, clipped to an outline."""

    if len(points) == 1:
        return gpd.GeoSeries(
            [outline],
            index=points.index,
            crs=None,
        )

    multipoint = MultiPoint(
        list(zip(points["x"], points["y"]))
    )

    diagram = voronoi_diagram(
        multipoint,
        envelope=outline.envelope,
        edges=False,
    )

    cells = list(diagram.geoms)
    geometries = []

    for _, point in points.iterrows():
        site = Point(point["x"], point["y"])

        # Find the Voronoi cell containing this site.
        cell = next(
            (polygon for polygon in cells if polygon.covers(site)),
            None,
        )

        if cell is None:
            geometries.append(None)
        else:
            geometries.append(cell.intersection(outline))

    return gpd.GeoSeries(
        geometries,
        index=points.index,
    )

def process_offshore_regions(buses, offshore_shapes, countries, crs):
    """Build offshore Voronoi regions using offshore substations as sites."""
    offshore_regions = []

    for country in countries:
        if country not in offshore_shapes.index:
            continue

        offshore_shape = offshore_shapes[country]

        offshore_locs = buses.loc[
            (buses["country"] == country) & buses["substation_off"].fillna(False),
            ["x", "y"],
        ].dropna().rename_axis("name")

        # Some countries may have no offshore substations.
        if offshore_locs.empty:
            continue

        regions = gpd.GeoDataFrame(
            {
                "name": offshore_locs.index,
                "x": offshore_locs["x"].values,
                "y": offshore_locs["y"].values,
                "geometry": voronoi(offshore_locs, offshore_shape),
                "country": country,
            },
            crs=crs,
        )

        # Match the area filter used in base_network.py.
        regions = regions.loc[regions.to_crs(3035).area > 10]
        offshore_regions.append(regions)

    if offshore_regions:
        return gpd.GeoDataFrame(
            pd.concat(offshore_regions, ignore_index=True),
            geometry="geometry",
            crs=crs,
        )

    return gpd.GeoDataFrame(
        columns=["name", "x", "y", "geometry", "country"],
        geometry="geometry",
        crs=crs,
    )


def main():
    # Load both networks so that we can identify the newly added buses.
    n = pypsa.Network(snakemake.input.network)

    # onshore_bus is set to 1.0 / 0.0 below. base_network.py writes it as bool;
    # with transmission projects it becomes float (NaN for the new buses), without
    # projects it stays bool and the mixed bool/float column cannot be written
    # to NetCDF. Use float (1.0 onshore, 0.0 offshore) in both cases.
    if "onshore_bus" in n.buses.columns:
        n.buses["onshore_bus"] = n.buses["onshore_bus"].astype(float)

    offshore_shapes_gdf = gpd.read_file(snakemake.input.offshore_shapes)
    offshore_shapes = (
        offshore_shapes_gdf
        .set_index("name")["geometry"]
    )

    # Land of country_shapes (metric CRS)
    country_shapes = gpd.read_file(snakemake.input.country_shapes)
    land = country_shapes.to_crs(3035).geometry.union_all()
    shapely.prepare(land)

    located = n.buses[["x", "y"]].dropna()
    logger.info("Checking %s buses for offshore classification.", len(located))
    points = gpd.GeoSeries(
        gpd.points_from_xy(located["x"], located["y"]), index=located.index, crs=4326
    ).to_crs(3035)
    on_coarse_land = pd.Series(shapely.covers(land, points.values), index=located.index)
    coast_distance = pd.Series(distance_to_edge(points.values, land), index=located.index)

    # onshore (True) / offshore (False) per bus
    onshore = on_coarse_land.copy()

    # Close calls: decided by the OSM land polygons
    close = coast_distance <= CLOSE_CALL_M
    n_without_osm = 0
    if close.any():
        logger.info("Checking %s close calls against the OpenStreetMap land.", int(close.sum()))
        checked = close.index[close]
        osm_land = read_osm_land_near(points[checked])
        tree = shapely.STRtree(osm_land)
        for bus in checked:
            point = points[bus]
            near = tree.query(point, predicate="dwithin", distance=OSM_SEARCH_M)
            if len(near) == 0:
                # No OSM land read near the bus: keep the country_shapes result
                onshore[bus] = on_coarse_land[bus]
                n_without_osm += 1
                continue
            local = shapely.union_all(osm_land[near])
            onshore[bus] = local.intersects(point) or point.distance(local) <= OSM_ONSHORE_BUFFER_M
        logger.info(
            "Close calls: %s onshore, %s offshore; %s without OpenStreetMap land "
            "within %s m (country_shapes used).",
            int(onshore[checked].sum()), int((~onshore[checked]).sum()),
            n_without_osm, OSM_SEARCH_M,
        )

    # Onshore buses
    to_onshore = onshore.index[onshore]
    if "onshore_bus" in n.buses.columns:
        reclassified = n.buses.loc[to_onshore, "onshore_bus"].eq(0).sum()
        n.buses.loc[to_onshore, "onshore_bus"] = 1.0
        logger.info(
            "%s buses onshore (%s of them had been set offshore by "
            "base_network.py earlier in this run).",
            len(to_onshore), reclassified,
        )

    # Offshore buses: country of the offshore shape they lie in (else kept)
    n_offshore = 0
    for bus in onshore.index[~onshore]:
        point = Point(n.buses.at[bus, "x"], n.buses.at[bus, "y"])
        offshore_country = next(
            (
                country
                for country in snakemake.params.countries
                if country in offshore_shapes.index and offshore_shapes[country].covers(point)
            ),
            None,
        )
        if offshore_country is None and not close[bus]:
            continue  # far from the coast and in no offshore shape: unchanged
        if offshore_country is not None:
            n.buses.loc[bus, "country"] = offshore_country
        n.buses.loc[bus, "substation_off"] = True
        if "onshore_bus" in n.buses.columns:
            n.buses.loc[bus, "onshore_bus"] = 0.0
        n_offshore += 1
        logger.debug("Classified bus %s as offshore.", bus)

    logger.info("%s buses classified as offshore.", n_offshore)

    buses = n.buses[
        ["x", "y", "country", "substation_off"]
    ].copy()

    regions = process_offshore_regions(
        buses=buses,
        offshore_shapes=offshore_shapes,
        countries=snakemake.params.countries,
        crs=n.crs.name,
    )

    # Export both outputs required by the Snakemake rule.
    n.export_to_netcdf(snakemake.output.network)
    regions.to_file(snakemake.output.regions_offshore, driver="GeoJSON", index=False)

    logger.info("Wrote %s offshore regions.", len(regions))


if __name__ == "__main__":
    main()
