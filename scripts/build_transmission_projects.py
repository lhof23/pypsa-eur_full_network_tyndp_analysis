# SPDX-FileCopyrightText: Contributors to PyPSA-Eur <https://github.com/pypsa/pypsa-eur>
#
# SPDX-License-Identifier: MIT


"""
Gets the transmission projects defined in the config file, concatenates and
deduplicates them. Projects are later included in [add_electricity][].

Inputs
------

- `networks/base_network.nc`:  Base network topology for the electricity grid. This is processed in [base_network][].
- `data/transmission_projects/"project_name"/`: Takes the transmission projects from the subfolder of data/transmission_projects. The subfolder name is the project name.
- `offshore_shapes.geojson`: Shapefile containing the offshore regions. Used to determine if a new bus should be added for a new line or link.
- `europe_shape.geojson`: Shapefile containing the shape of Europe. Used to determine if a project is within the considered countries.

Outputs
-------

- `transmission_projects/new_lines.csv`: New project lines to be added to the network. This includes new lines and upgraded lines.
- `transmission_projects/new_links.csv`: New project links to be added to the network. This includes new links and upgraded links.
- `transmission_projects/adjust_lines.csv`: For lines which are upgraded, the decommissioning year of the existing line is adjusted to the build year of the upgraded line.
- `transmission_projects/adjust_links.csv`: For links which are upgraded, the decommissioning year of the existing link is adjusted to the build year of the upgraded link.
- `transmission_projects/new_buses.csv`: For some links, we have to add new buses (e.g. North Sea Wind Power Hub).
"""

import logging
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pypsa
import shapely
from pypsa.descriptors import nominal_attrs
from scipy import spatial
from shapely.geometry import LineString, Point

from scripts._helpers import PYPSA_V1, configure_logging, set_scenario_config

logger = logging.getLogger(__name__)

if PYPSA_V1:
    pypsa.options.params.add.return_names = True


def add_new_buses(n, new_ports):
    # Add buses only for unique coordinates
    duplicated = new_ports.duplicated(subset=["x", "y"], keep="first")
    to_add = new_ports.loc[~duplicated].copy()

    # Generate unique bus names
    existing_names = set(n.buses.index)
    bus_names = []

    for port_name in to_add.index:
        base_name = f"{port_name} bus"
        name = base_name
        identifier = 2

        while name in existing_names or name in bus_names:
            name = f"{base_name} ({identifier})"
            identifier += 1

        bus_names.append(name)

    # Align all attributes to the generated bus names
    x = pd.Series(to_add["x"].to_numpy(), index=bus_names)
    y = pd.Series(to_add["y"].to_numpy(), index=bus_names)

    added_buses = n.add(
        "Bus",
        name=bus_names,
        x=x,
        y=y,
        v_nom=380,
        under_construction=True,
        symbol="substation",
        substation_off=True,
        substation_lv=False,
        carrier="AC",
    )

    new_buses = n.buses.loc[added_buses].copy().dropna(axis=1, how="all")

    # Map original port names to the generated bus names
    port_to_bus = dict(zip(to_add.index, added_buses))
    new_ports.loc[to_add.index, "neighbor"] = pd.Series(port_to_bus)

    # Ports at identical coordinates share the same bus
    new_ports["neighbor"] = (
        new_ports.groupby(["x", "y"])["neighbor"].transform("first")
    )

    return new_ports, new_buses

def find_country_for_bus(bus, shapes):
    """
    Find the country of a bus based on its coordinates.
    Returns None if no country shape contains the bus.
    """
    point = Point(bus.x, bus.y)
    country = shapes.loc[shapes.contains(point), "country"]

    return country.iloc[0] if not country.empty else None

def coordinates_km(x, y):
    """Coordinates in km (ETRS89-LAEA Europe, EPSG:3035), for distances in km."""
    points = gpd.GeoSeries(gpd.points_from_xy(x, y), crs=4326).to_crs(3035)
    return np.column_stack([points.x, points.y]) / 1000


def connect_new_lines(
    lines,
    n,
    new_buses_df,
    country_shapes=None,
    offshore_shapes=None,
    distance_upper_bound=np.inf,
    bus_carrier="AC",
):
    """
    Find the closest existing bus to the port of each line.

    If closest bus is further away than distance_upper_bound (in km),
    a new bus is created and the line is connected to it.
    """
    bus_carrier = np.atleast_1d(bus_carrier)
    buses = n.buses.query("carrier in @bus_carrier").copy()
    bus_tree = spatial.KDTree(coordinates_km(buses["x"], buses["y"]))

    # Combine country and offshore shapes, if provided
    shape_frames = []

    if country_shapes is not None and not country_shapes.empty:
        shape_frames.append(country_shapes)

    if offshore_shapes is not None and not offshore_shapes.empty:
        offshore = offshore_shapes.copy()

        if country_shapes is not None and not country_shapes.empty:
            if offshore.crs != country_shapes.crs:
                offshore = offshore.to_crs(country_shapes.crs)

        shape_frames.append(offshore)

    if shape_frames:
        all_shapes = gpd.GeoDataFrame(
            pd.concat(shape_frames, ignore_index=True),
            geometry="geometry",
            crs=shape_frames[0].crs,
        )
    else:
        all_shapes = None
    
    for port in [0, 1]:
        lines_port = lines["geometry"].apply(
            lambda x: pd.Series(
                get_bus_coords_from_port(x, port=port), index=["x", "y"]
            )
        )
        distances, indices = bus_tree.query(coordinates_km(lines_port["x"], lines_port["y"]))
        # Series of lines with closest bus in the existing network and whether they match the distance criterion
        lines_port["neighbor"] = buses.iloc[indices].index
        lines_port["match_distance"] = distances < distance_upper_bound
        # For buses which are not close to any existing bus, only add a new bus if the line is going offshore (e.g. North Sea Wind Power Hub)
        # if not lines_port.match_distance.all() and offshore_shapes.union_all():
        #     potential_new_buses = lines_port[~lines_port.match_distance]
        #     is_offshore = potential_new_buses.apply(
        #         lambda x: offshore_shapes.union_all().contains(Point(x.x, x.y)), axis=1
        #     )
        #     new_buses = potential_new_buses[is_offshore]
        #     if not new_buses.empty:
        #         new_port, new_buses = add_new_buses(n, new_buses)
        #         new_buses["country"] = new_buses.apply(
        #             lambda bus: find_country_for_bus(bus, offshore_shapes), axis=1
        #         )
        #         lines_port.loc[new_port.index, "match_distance"] = True
        #         lines_port.loc[new_port.index, "neighbor"] = new_port.neighbor
        #         new_buses_df = pd.concat([new_buses_df, new_buses])

        # Create new buses for all ports too far from existing buses
        if not lines_port.match_distance.all():
            potential_new_buses = lines_port[~lines_port.match_distance].copy()

            if not potential_new_buses.empty:
                new_port, new_buses = add_new_buses(n, potential_new_buses)

                # Assign countries using both onshore and offshore shapes
                if all_shapes is not None:
                    new_buses["country"] = new_buses.apply(
                        lambda bus: find_country_for_bus(bus, all_shapes),
                        axis=1,
                    )

                lines_port.loc[new_port.index, "match_distance"] = True
                lines_port.loc[new_port.index, "neighbor"] = new_port.neighbor

                new_buses_df = pd.concat([new_buses_df, new_buses])

        if not lines_port.match_distance.all():
            logger.warning(
                "Could not find bus close enough to connect the the following lines:\n"
                + str(lines_port[~lines_port.match_distance].index.to_list())
                + "\n Lines will be ignored."
            )
            lines.drop(lines_port[~lines_port.match_distance].index, inplace=True)
            lines_port = lines_port[lines_port.match_distance]

        lines.loc[lines_port.index, f"bus{port}"] = lines_port["neighbor"]

    lines = lines.assign(under_construction=True)

    return lines, new_buses_df


def get_branch_coords_from_geometry(linestring, reversed=False):
    """
    Reduces a linestring to its start and end points. Used to simplify the
    linestring which can have more than two points.

    Parameters
    ----------
    linestring : Shapely linestring
        The linestring to reduce.
    reversed : bool, optional
        If True, returns the end and start points instead of the start and end points.
        Defaults to False.

    Returns
    -------
    numpy.ndarray
        Flattened array of start and end coordinates.
    """
    coords = np.asarray(linestring.coords)
    ind = [0, -1] if not reversed else [-1, 0]
    start_end_coords = coords[ind]
    return start_end_coords.flatten()


def get_branch_coords_from_buses(line):
    """
    Gets line string for branch component in an pypsa network.

    Parameters
    ----------
    line : pandas.Series
        A row from a branch component DataFrame with bus0 and bus1 attributes.

    Returns
    -------
    numpy.ndarray: Flattened array of start and end coordinates.
    """
    start_coords = n.buses.loc[line.bus0, ["x", "y"]].values
    end_coords = n.buses.loc[line.bus1, ["x", "y"]].values
    return np.array([start_coords, end_coords]).flatten()


def get_bus_coords_from_port(linestring, port=0):
    """
    Extracts the coordinates of a specified port from a given linestring.

    Parameters
    ----------
    linestring: The shapely linestring.
    port (int): The index of the port to extract coordinates from. Default is 0.

    Returns
    -------
    tuple: The coordinates of the specified port as a tuple (x, y).
    """
    coords = np.asarray(linestring.coords)
    ind = [0, -1]
    coords = coords[ind]
    coords = coords[port]
    return coords


def branches_km(coords):
    """Rows (x0, y0, x1, y1) in degrees -> the same in km (EPSG:3035)."""
    coords = np.asarray(coords, dtype=float)
    start = coordinates_km(coords[:, 0], coords[:, 1])
    end = coordinates_km(coords[:, 2], coords[:, 3])
    return np.hstack([start, end])


def find_closest_lines(lines, new_lines, distance_upper_bound=10, type="new"):
    """
    Find the closest lines in the existing set of lines to a set of new lines.

    Parameters
    ----------
    lines (pandas.DataFrame): DataFrame of the existing lines.
    new_lines (pandas.DataFrame): DataFrame with column geometry containing the new lines.
    distance_upper_bound (float, optional): Maximum distance in km to consider a line as a match: the
        distance between the start points and between the end points combined (square root of the sum of
        both squared). Defaults to 10 km.

    Returns
    -------
    pandas.Series: Series containing with index the new lines and values providing closest existing line.
    """

    # get coordinates of start and end points of all lines, for new lines we need to check both directions
    treelines = lines.apply(get_branch_coords_from_buses, axis=1)
    querylines = pd.concat(
        [
            new_lines["geometry"].apply(get_branch_coords_from_geometry),
            new_lines["geometry"].apply(get_branch_coords_from_geometry, reversed=True),
        ]
    )
    treelines = branches_km(np.vstack(treelines))
    querylines = branches_km(np.vstack(querylines))
    tree = spatial.KDTree(treelines)
    dist, ind = tree.query(querylines, distance_upper_bound=distance_upper_bound)
    found_b = ind < len(lines)
    # since the new lines are checked in both directions, we need to find the correct index of the new line
    found_i = np.arange(len(querylines))[found_b] % len(new_lines)
    # create a DataFrame with the distances, new line and its closest existing line
    line_map = pd.DataFrame(
        dict(D=dist[found_b], existing_line=lines.index[ind[found_b] % len(lines)]),
        index=new_lines.index[found_i].rename("new_lines"),
    )
    if type == "new":
        if len(found_i) != 0:
            # compare if attribute of new line and existing line is similar
            attr = "p_nom" if "p_nom" in lines else "v_nom"
            # potential duplicates
            duplicated = line_map["existing_line"]
            # only if lines are similar in terms of p_nom or v_nom they are kept as duplicates
            to_keep = is_similar(
                new_lines.loc[duplicated.index, attr],
                duplicated.map(lines[attr]),
                percentage=10,
            )
            line_map = line_map[to_keep]
            if not line_map.empty:
                logger.info(
                    "Found new lines similar to existing lines (dropped as duplicates unless "
                    "marked keep_duplicate, see below):\n"
                    + str(line_map["existing_line"].to_dict())
                )
    elif type == "upgraded":
        if len(found_i) < len(new_lines):
            not_found = new_lines.index.difference(line_map.index)
            logger.warning(
                "Could not find upgraded lines close enough to existing lines:\n"
                + str(not_found.to_list())
                + "\n Lines will be ignored."
            )
    # only keep the closer line of the new line pair (since lines are checked in both directions)
    line_map = line_map.sort_values(by="D")[
        lambda ds: ~ds.index.duplicated(keep="first")
    ].sort_index()["existing_line"]
    return line_map


def use_given_lines(line_map, lines, existing):
    """
    Upgrade the existing line named in the column 'existing_line' of the
    project file (e.g. one of several parallel lines between the same buses)
    instead of the nearest one.
    """
    if "existing_line" not in lines:
        return line_map
    given = lines["existing_line"].dropna().astype(str)
    unknown = given[~given.isin(existing.index)]
    if not unknown.empty:
        logger.warning(
            "Upgraded lines refer to lines not in the network, the nearest line is used instead:\n"
            + str(unknown.to_dict())
        )
    given = given[given.isin(existing.index)]
    line_map = pd.concat([line_map.drop(given.index, errors="ignore"), given])
    line_map = line_map.reindex([i for i in lines.index if i in line_map.index])
    line_map.index.name = "new_lines"
    return line_map.rename("existing_line")


def keep_marked_duplicates(duplicates, new_lines):
    """
    Projects marked 'keep_duplicate' in the project file (e.g. by
    merge_transmission_projects.py: a new line next to an existing one) are
    kept, although they are close to an existing line of similar voltage.
    """
    if "keep_duplicate" not in new_lines or duplicates.empty:
        return duplicates
    marked = new_lines.index[
        new_lines["keep_duplicate"].astype(str).str.strip().str.lower().isin(["true", "1", "yes"])
    ]
    kept = duplicates.index.intersection(marked)
    if len(kept):
        logger.info(
            "Kept although similar to existing lines (keep_duplicate):\n"
            + str(duplicates.loc[kept].to_dict())
        )
    dropped = duplicates.drop(kept)
    if len(dropped):
        logger.warning(
            "Dropped as duplicates of existing lines:\n" + str(dropped.to_dict())
        )
    return dropped


def drop_retired(upgraded, attr):
    """
    Upgrades to 0 circuits (lines: num_parallel) or 0 MW (links: p_nom): the
    existing line is retired, it is decommissioned (or removed, see
    replaced_lines) without a replacement.
    """
    if attr not in upgraded:
        return upgraded
    retired = upgraded.index[pd.to_numeric(upgraded[attr], errors="coerce") == 0]
    if len(retired):
        logger.info(
            f"Retired without replacement ({attr} = 0): "
            + ", ".join(str(i).removesuffix("_upgraded") for i in retired)
        )
    return upgraded.drop(retired)


def adjust_decommissioning(upgraded_lines, line_map):
    """
    Adjust the decommissioning year of the existing lines to the built year of
    the upgraded lines.
    """
    to_update = pd.DataFrame(index=line_map)
    to_update["build_year"] = (
        1990  # dummy build_year to make existing lines decommissioned when upgraded lines are built
    )
    to_update["lifetime"] = (
        upgraded_lines.rename(line_map)["build_year"] - 1990
    )  # set lifetime to the difference between build year of upgraded line and existing line
    return to_update


def get_upgraded_lines(branch_component, n, upgraded_lines, line_map):
    """
    Get upgraded lines by merging information of existing line and upgraded
    line.
    """
    # get first the information of the existing lines which will be upgraded
    lines_to_add = n.df(branch_component).loc[line_map].copy()
    # get columns of upgraded lines which are not in existing lines
    new_columns = upgraded_lines.columns.difference(lines_to_add.columns)
    # rename upgraded lines to match existing lines
    upgraded_lines = upgraded_lines.rename(line_map)
    # set the same index names to be able to merge
    upgraded_lines.index.name = lines_to_add.index.name
    # merge upgraded lines with existing lines
    lines_to_add.update(upgraded_lines)
    # add column which was added in upgraded lines
    lines_to_add = pd.concat([lines_to_add, upgraded_lines[new_columns]], axis=1)
    # only consider columns of original upgraded lines and bus0 and bus1
    lines_to_add = lines_to_add.loc[:, ["bus0", "bus1", *upgraded_lines.columns]]
    # set capacity of upgraded lines to capacity of existing lines (lines: s_nom
    # is computed later from type, v_nom and num_parallel); an upgraded link
    # keeps the p_nom given in the project file, if any
    attr = nominal_attrs[branch_component]
    existing_capacity = n.df(branch_component).loc[line_map, attr].to_numpy(dtype=float)
    if branch_component == "Link" and attr in upgraded_lines:
        given = pd.to_numeric(upgraded_lines[attr], errors="coerce").to_numpy(dtype=float)
        lines_to_add[attr] = np.where(np.isnan(given), existing_capacity, given)
    else:
        lines_to_add[attr] = existing_capacity
    # change index of new lines to avoid duplicates
    lines_to_add.index = lines_to_add.index.astype(str) + "_upgraded"
    return lines_to_add


def get_project_files(path, skip=[]):
    path = Path(path)
    lines = {}
    files = [
        p
        for p in path.iterdir()
        if p.is_file()
        and p.suffix == ".csv"
        and not any(substring in p.name for substring in skip)
    ]
    if not files:
        logger.warning(f"No projects found for {path.parent.name}")
        return lines
    for file in files:
        df = pd.read_csv(file, index_col=0)
        df["geometry"] = df.apply(
            lambda x: LineString([[x.x0, x.y0], [x.x1, x.y1]]), axis=1
        )
        df.drop(columns=["x0", "y0", "x1", "y1"], inplace=True)
        lines[file.stem] = df
    return lines


def remove_projects_outside_countries(lines, europe_shape):
    """
    Remove projects which are not in the considered countries.
    """
    europe_shape_prepped = shapely.prepared.prep(europe_shape)
    is_within_covered_countries = lines["geometry"].apply(
        lambda x: europe_shape_prepped.contains(x)
    )

    if not is_within_covered_countries.all():
        logger.warning(
            "Project lines outside of the covered area (skipping): "
            + ", ".join(str(i) for i in lines.loc[~is_within_covered_countries].index)
        )

    lines = lines.loc[is_within_covered_countries]
    return lines


def is_similar(ds1, ds2, percentage=10):
    """
    Check if values in series ds2 are within a specified percentage of series
    ds1.

    Returns:
    - A boolean series where True indicates ds2 values are within the percentage range of ds2.
    """
    lower_bound = ds1 * (1 - percentage / 100)
    upper_bound = ds1 * (1 + percentage / 100)
    return np.logical_and(ds2 >= lower_bound, ds2 <= upper_bound)


def set_underwater_fraction(new_links, offshore_shapes):
    new_links_gds = gpd.GeoSeries(new_links["geometry"])
    new_links["underwater_fraction"] = (
        new_links_gds.intersection(offshore_shapes.union_all()).length
        / new_links_gds.length
    ).round(2)


def add_projects(
    n,
    new_lines_df,
    new_links_df,
    adjust_lines_df,
    adjust_links_df,
    new_buses_df,
    europe_shape,
    country_shapes,
    offshore_shapes,
    path,
    plan,
    status=["confirmed", "under construction"],
    skip=[],
    connect_distance_km=10,
    duplicate_distance_km=10,
    upgrade_distance_km=25,
):
    lines_dict = get_project_files(path, skip=skip)
    for key, lines in lines_dict.items():
        logger.info(f"Processing {key.replace('_', ' ')} projects from {plan}.")
        lines = remove_projects_outside_countries(lines, europe_shape)
        if isinstance(status, dict):
            status = status[plan]
        lines = lines.loc[lines.project_status.isin(status)]
        if lines.empty:
            continue
        if key == "new_lines":
            new_lines, new_buses_df = connect_new_lines(
                lines,
                n,
                new_buses_df,
                country_shapes=country_shapes,
                bus_carrier="AC",
                distance_upper_bound=connect_distance_km,
            )
            duplicate_lines = find_closest_lines(
                n.lines, new_lines, distance_upper_bound=duplicate_distance_km, type="new"
            )
            duplicate_lines = keep_marked_duplicates(duplicate_lines, new_lines)
            new_lines = new_lines.drop(duplicate_lines.index, errors="ignore")
            new_lines = new_lines.drop(columns="keep_duplicate", errors="ignore")
            new_lines_df = pd.concat([new_lines_df, new_lines])
            # add new lines to network to be able to find added duplicates
            n.add("Line", new_lines.index, **new_lines)
        elif key == "new_links":
            new_links, new_buses_df = connect_new_lines(
                lines,
                n,
                new_buses_df,
                country_shapes=country_shapes,
                offshore_shapes=offshore_shapes,
                distance_upper_bound=connect_distance_km,
                bus_carrier=["AC", "DC"],
            )
            duplicate_links = find_closest_lines(
                n.links, new_links, distance_upper_bound=duplicate_distance_km, type="new"
            )
            duplicate_links = keep_marked_duplicates(duplicate_links, new_links)
            new_links = new_links.drop(duplicate_links.index, errors="ignore")
            new_links = new_links.drop(columns="keep_duplicate", errors="ignore")
            set_underwater_fraction(new_links, offshore_shapes)
            new_links_df = pd.concat([new_links_df, new_links])
            # add new links to network to be able to find added duplicates
            n.add("Link", new_links.index, **new_links)
        elif key == "upgraded_lines":
            line_map = find_closest_lines(
                n.lines, lines, distance_upper_bound=upgrade_distance_km, type="upgraded"
            )
            line_map = use_given_lines(line_map, lines, n.lines)
            upgraded_lines = lines.loc[line_map.index].drop(
                columns="existing_line", errors="ignore"
            )
            lines_to_adjust = adjust_decommissioning(upgraded_lines, line_map)
            adjust_lines_df = pd.concat([adjust_lines_df, lines_to_adjust])
            upgraded_lines = get_upgraded_lines("Line", n, upgraded_lines, line_map)
            upgraded_lines = drop_retired(upgraded_lines, "num_parallel")
            new_lines_df = pd.concat([new_lines_df, upgraded_lines])
        elif key == "upgraded_links":
            line_map = find_closest_lines(
                n.links.query("carrier=='DC'"),
                lines,
                distance_upper_bound=upgrade_distance_km,
                type="upgraded",
            )
            line_map = use_given_lines(line_map, lines, n.links.query("carrier=='DC'"))
            upgraded_links = lines.loc[line_map.index].drop(
                columns="existing_line", errors="ignore"
            )
            links_to_adjust = adjust_decommissioning(upgraded_links, line_map)
            adjust_links_df = pd.concat([adjust_links_df, links_to_adjust])
            upgraded_links = get_upgraded_lines("Link", n, upgraded_links, line_map)
            upgraded_links = drop_retired(upgraded_links, "p_nom")
            new_links_df = pd.concat([new_links_df, upgraded_links])
            set_underwater_fraction(new_links_df, offshore_shapes)
        else:
            logger.warning(f"Unknown project type {key}")
            continue
    return new_lines_df, new_links_df, adjust_lines_df, adjust_links_df, new_buses_df


def fill_length_from_geometry(line, line_factor=1.2):
    if not pd.isna(line.length):
        return line.length
    length = gpd.GeoSeries(line["geometry"], crs=4326).to_crs(3035).length.values[0]
    length = length / 1000 * line_factor
    return round(length, 1)


if __name__ == "__main__":
    if "snakemake" not in globals():
        from scripts._helpers import mock_snakemake

        snakemake = mock_snakemake("build_transmission_projects")
    configure_logging(snakemake)
    set_scenario_config(snakemake)

    line_factor = snakemake.params.line_factor
    s_max_pu = snakemake.params.s_max_pu

    n = pypsa.Network(snakemake.input.base_network)

    new_lines_df = pd.DataFrame()
    new_links_df = pd.DataFrame()
    adjust_lines_df = pd.DataFrame()
    adjust_links_df = pd.DataFrame()
    new_buses_df = pd.DataFrame()

    europe_shape = gpd.read_file(snakemake.input.europe_shape).loc[0, "geometry"]
    country_shapes = gpd.read_file(snakemake.input.country_shapes).rename(
        {"name": "country"}, axis=1
    )
    offshore_shapes = gpd.read_file(snakemake.input.offshore_shapes).rename(
        {"name": "country"}, axis=1
    )

    transmission_projects = snakemake.params.transmission_projects
    projects = [
        project
        for project, include in transmission_projects["include"].items()
        if include
    ]
    paths = snakemake.input.transmission_projects
    for project in projects:
        path = list(filter(lambda path: project in path, paths))[0]
        new_lines_df, new_links_df, adjust_lines_df, adjust_links_df, new_buses_df = (
            add_projects(
                n,
                new_lines_df,
                new_links_df,
                adjust_lines_df,
                adjust_links_df,
                new_buses_df,
                europe_shape,
                country_shapes,
                offshore_shapes,
                path=path,
                plan=project,
                status=transmission_projects["status"],
                skip=transmission_projects["skip"],
                connect_distance_km=transmission_projects.get("connect_distance_km", 10),
                duplicate_distance_km=transmission_projects.get("duplicate_distance_km", 10),
                upgrade_distance_km=transmission_projects.get("upgrade_distance_km", 25),
            )
        )
    if not new_lines_df.empty:
        line_type = "Al/St 240/40 4-bundle 380.0"
        # Add new line type for new lines
        logger.info(
            "new_lines_df shape before filling type: %s",
            new_lines_df.shape
            )
        logger.info(
            "new_lines_df columns before filling type: %s",
            new_lines_df.columns.tolist()
            )

        if "type" not in new_lines_df.columns:
            new_lines_df["type"] = pd.NA

        new_lines_df["type"] = new_lines_df["type"].fillna(line_type)

        new_lines_df["num_parallel"] = new_lines_df["num_parallel"].fillna(2)
        if "underground" in new_lines_df.columns:
            new_lines_df["underground"] = (
                new_lines_df["underground"].astype("bool").fillna(False)
            )
        # Add carrier types of lines
        new_lines_df["carrier"] = "AC"
        # Fill empty length values with length calculated from geometry
        new_lines_df["length"] = new_lines_df.apply(
            fill_length_from_geometry, args=(line_factor,), axis=1
        )
        # get s_nom from line type
        new_lines_df["s_nom"] = (
            np.sqrt(3)
            * n.line_types.loc[new_lines_df["type"], "i_nom"].values
            * new_lines_df["v_nom"]
            * new_lines_df["num_parallel"]
        ).round(2)
        # set s_max_pu
        new_lines_df["s_max_pu"] = s_max_pu
    if not new_links_df.empty:
        # Add carrier types of lines and links
        new_links_df["carrier"] = "DC"
        # Fill empty length values with length calculated from geometry
        new_links_df["length"] = new_links_df.apply(
            fill_length_from_geometry, args=(line_factor,), axis=1
        )
        # Whether to keep existing link capacity or set to zero
        not_upgraded = ~new_links_df.index.str.contains("upgraded")
        if transmission_projects["new_link_capacity"] == "keep":
            new_links_df.loc[not_upgraded, "p_nom"] = new_links_df["p_nom"].fillna(0)
        elif transmission_projects["new_link_capacity"] == "zero":
            new_links_df.loc[not_upgraded, "p_nom"] = 0
    # export csv files for new buses, lines, links and adjusted lines and links
    new_lines_df.to_csv(snakemake.output.new_lines)
    new_links_df.to_csv(snakemake.output.new_links)
    adjust_lines_df.to_csv(snakemake.output.adjust_lines)
    adjust_links_df.to_csv(snakemake.output.adjust_links)
    new_buses_df.to_csv(snakemake.output.new_buses)
