"""
Merge the transmission projects of several sources (TYNDP 2024, NEP 2025,
projects added by hand) into one folder for PyPSA-Eur, without duplicates.

Run it from the pypsa-eur folder, after the project files of all sources are
written (e.g. by tyndp2024/extract_tyndp2024_transmission_projects_from_url.py):

    pixi run python data/transmission_projects/merge_transmission_projects.py

It writes

    data/transmission_projects/merged/new_lines.csv
    data/transmission_projects/merged/new_links.csv
    data/transmission_projects/merged/upgraded_lines.csv
    data/transmission_projects/merged/upgraded_links.csv

and in config/my_config.yaml only 'merged' is included:

    transmission_projects:
      include:
        merged: true        # the sources themselves: false

Three rounds of questions (each with a counter, e.g. [3/17]); answers are
saved in merged/other/merge_choices.json, a rerun only asks what is new:

  1. Same project in two sources: two projects (lines with lines, links with
     links) whose ends lie at the same buses of the PyPSA-Eur network. Keep
     one of them or both (all projects are in one file, and PyPSA-Eur does not
     compare the projects of one file with each other).
  2. Project on the route of an existing line: a new line whose ends are those
     of an existing line of PyPSA-Eur's base network (OSM). PyPSA-Eur would
     drop it as a duplicate if the voltage (links: capacity) is within 10 %.
     Already in OSM (not added), upgrade of that line (moved to
     upgraded_lines/upgraded_links with the new voltage and circuits; links:
     the new capacity) or a new line next to it (marked keep_duplicate: the
     fork's build_transmission_projects.py does not drop it as a duplicate). The capacity of an upgraded
     line is computed by PyPSA-Eur from the line type, voltage and circuits;
     with a new voltage the standard type of that voltage is used.
     Several parallel lines can be upgraded by one project (e.g. 1,2 or all).
     0 circuits (links: 0 MW) = the existing line is retired: it is removed
     and nothing replaces it (e.g. a 220 kV line replaced by the new 380 kV
     line of the project).
  3. Several upgrades of the same existing line: PyPSA-Eur can only add one,
     you choose which.

"At the same buses" is decided as in PyPSA-Eur's build_transmission_projects.py:
each end is moved to the nearest bus within transmission_projects:
connect_distance_km of the config (default 10 km), then
the distances between the start points and between the end points combined
(square root of the sum of both squared, both orientations) must be below
duplicate_distance_km (default 10 km). Upgrades: upgrade_distance_km (25 km).

Upgrades replace the existing line: with transmission_projects: replaced_lines:
remove in the config, PyPSA-Eur removes the old line. Two upgrades of the same
existing line are not possible (PyPSA-Eur would add '<line>_upgraded' twice);
you are asked which one to keep.

What happened to every project is in merged/other/merge_report.csv.
"""

import json
import os
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

# ---------------------------------------------------------------------------
# Configuration (paths relative to the pypsa-eur folder)
# ---------------------------------------------------------------------------

PROJECTS_DIR = Path("data/transmission_projects")

# Sources in order of preference: in round 1 the first one is the default
SOURCES = ["netzentwicklungsplan_2025", "tyndp2024", "tyndp2024_manual"]

OUTPUT_DIR = PROJECTS_DIR / "merged"
CHOICES_FILE = OUTPUT_DIR / "other" / "merge_choices.json"
REPORT_FILE = OUTPUT_DIR / "other" / "merge_report.csv"

# Rounds 1 and 2: each question is shown on a map in the browser (the
# project(s), in round 2 the existing lines on its route numbered as in the
# question, other lines nearby in grey). Nothing is saved.
PLOT_QUESTIONS = True
PLOT_MARGIN = 0.15  # degrees around the project for the grey lines nearby

BASE_NETWORK_FILE = Path("resources/my_run/networks/base.nc")
CONFIG_FILE = Path("config/my_config.yaml")
DEFAULT_CONFIG_FILE = Path("config/config.default.yaml")

FILES = {
    "new_lines": "Line",
    "upgraded_lines": "Line",
    "new_links": "Link",
    "upgraded_links": "Link",
}


SECOND_CIRCUIT = re.compile(r"\b(?:second|2nd|third|3rd|additional|new)\s+circuit|\bcircuit\s*2\b", re.IGNORECASE)
URL = re.compile(r"https?://[^\s\"|,]+")

# Helper columns, not written to the output
HELPERS = ["source", "file", "name", "uid", "orig_uid", "sx0", "sy0", "sx1", "sy1"]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def interactive():
    return sys.stdin.isatty()

def ask(prompt, allowed):
    while True:
        answer = input(prompt).strip().lower()
        if answer in allowed:
            return answer
        print(f"Please enter one of: {', '.join(sorted(allowed))}")

def ask_number(prompt, default, allow_zero=False):
    """A positive number (or 0 if allow_zero), or the default on Enter."""
    while True:
        answer = input(f"{prompt} [{default:g}]: ").strip().replace(",", ".")
        if not answer:
            return float(default)
        try:
            value = float(answer)
        except ValueError:
            print("Please enter a number (or nothing for the default).")
            continue
        if value > 0 or (allow_zero and value == 0):
            return value
        print("Please enter a positive number" + (" or 0." if allow_zero else "."))

class Progress:
    """
    Question counter of one round, shown as [3/17]: questions asked so far /
    asked plus still open. Questions that fall away (e.g. a pair whose other
    project was dropped before) are dropped from the count.
    """
    def __init__(self, pending=()):
        self.done = 0
        self.pending = set(pending)

    def next(self, key):
        self.pending.discard(key)
        self.done += 1
        return f"[{self.done}/{self.done + len(self.pending)}] "

    def drop(self, keys):
        self.pending -= set(keys)

    def __len__(self):
        return len(self.pending)

def load_choices():
    """Saved answers; an empty file counts as none, a broken one stops the script."""
    if not CHOICES_FILE.exists():
        return {}
    text = CHOICES_FILE.read_text(encoding="utf-8")
    if not text.strip():
        print(f"\n{CHOICES_FILE} is empty: all questions are asked again.")
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise SystemExit(
            f"\n{CHOICES_FILE} cannot be read ({error}).\n"
            "Fix it (e.g. a missing or extra comma where you edited it) or delete it to answer everything again."
        )

def save_choices(choices):
    """Written to a temporary file first, so an interruption never leaves a broken file."""
    CHOICES_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = CHOICES_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(choices, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, CHOICES_FILE)

def is_similar(new, existing, percentage=10):
    """As in build_transmission_projects.py: within +-percentage % of the new value."""
    return new * (1 - percentage / 100) <= existing <= new * (1 + percentage / 100)

def url_of(row):
    match = URL.search(str(row.get("tags", "")))
    return match.group(0) if match else ""

def number(value, unit):
    value = pd.to_numeric(value, errors="coerce")
    return f"{value:g} {unit}" if pd.notna(value) else f"? {unit}"


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------

def check_required_files():
    missing = []
    if not BASE_NETWORK_FILE.exists():
        missing.append(
            f"  {BASE_NETWORK_FILE} (PyPSA-Eur's network before the projects). Build it from the pypsa-eur folder:\n"
            f"    pixi run snakemake {BASE_NETWORK_FILE.as_posix()} --configfile {CONFIG_FILE.as_posix()} --cores all"
        )
    for source in SOURCES:
        if not (PROJECTS_DIR / source).is_dir():
            missing.append(f"  {PROJECTS_DIR / source} (a source in SOURCES)")
    if missing:
        raise SystemExit(
            "\nMissing input, nothing was done:\n" + "\n".join(missing)
            + "\n(Run this script from the pypsa-eur folder.)"
        )

def read_sources():
    """All project files of all sources, one frame per component, with helper columns."""
    frames = {"Line": [], "Link": []}
    for source in SOURCES:
        for key, component in FILES.items():
            path = PROJECTS_DIR / source / f"{key}.csv"
            if not path.exists():
                continue
            df = pd.read_csv(path, index_col=0)
            if df.empty:
                continue
            df.index = df.index.astype(str)
            df = df.reset_index(names="name")
            # PyPSA-Eur needs unique names: a repeated name gets " (2)", " (3)", ...
            repeated = df["name"].duplicated(keep=False)
            if repeated.any():
                print(f"  Note: {path} has names more than once, numbered: "
                      + ", ".join(sorted(set(df.loc[repeated, "name"]))))
                number = df.groupby("name").cumcount() + 1
                df.loc[number > 1, "name"] = df["name"] + " (" + number.astype(str) + ")"
            df["source"] = source
            df["file"] = key
            df["uid"] = source + "|" + key + "|" + df["name"]
            frames[component].append(df)
            print(f"  {path}: {len(df)}")
    return {c: pd.concat(f, ignore_index=True) if f else pd.DataFrame() for c, f in frames.items()}

def load_base_network():
    import pypsa  # the script runs in PyPSA-Eur's environment
    n = pypsa.Network(BASE_NETWORK_FILE)
    return n.buses, n.lines, n.links

def distance_km(x, y, xs, ys):
    """Great-circle distance in km from (x, y) to the points (xs, ys), all in degrees."""
    lon1, lat1, lon2, lat2 = map(np.radians, (x, y, np.asarray(xs, dtype=float), np.asarray(ys, dtype=float)))
    a = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371 * np.arcsin(np.sqrt(a))

def config_km(key, default):
    """A distance of transmission_projects in the config (km), as used by build_transmission_projects.py."""
    for path in (CONFIG_FILE, DEFAULT_CONFIG_FILE):
        if path.exists():
            config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            value = (config.get("transmission_projects") or {}).get(key)
            if value is not None:
                return float(value)
    return float(default)

def connect_distance_km():
    return config_km("connect_distance_km", 10)

def duplicate_distance_km():
    return config_km("duplicate_distance_km", 10)

def upgrade_distance_km():
    return config_km("upgrade_distance_km", 25)

def snap(projects, buses, carriers):
    """End coordinates moved to the nearest bus within connect_distance_km (sx0, sy0, sx1, sy1)."""
    candidates = buses.loc[buses["carrier"].isin(carriers), ["x", "y"]]
    limit = connect_distance_km()
    for e in (0, 1):
        sx, sy = [], []
        for x, y in zip(projects[f"x{e}"], projects[f"y{e}"]):
            d = pd.Series(distance_km(x, y, candidates["x"], candidates["y"]), index=candidates.index)
            if len(d) and d.min() < limit:
                bus = d.idxmin()
                x, y = candidates.at[bus, "x"], candidates.at[bus, "y"]
            sx.append(x)
            sy.append(y)
        projects[f"sx{e}"], projects[f"sy{e}"] = sx, sy
    return projects

def route_distance(route, x0, y0, x1, y1):
    """
    Distance in km between a route (x0, y0, x1, y1) and routes given as arrays:
    distances of the start points and of the end points combined (square root
    of the sum of both squared), the smaller of both orientations. As in
    build_transmission_projects.py (fork, km).
    """
    a0, b0, a1, b1 = route
    forward = np.sqrt(distance_km(a0, b0, x0, y0) ** 2 + distance_km(a1, b1, x1, y1) ** 2)
    backward = np.sqrt(distance_km(a0, b0, x1, y1) ** 2 + distance_km(a1, b1, x0, y0) ** 2)
    return np.minimum(forward, backward)

def line_types():
    """lines: types of config.default.yaml, overridden by CONFIG_FILE (voltage -> type)."""
    types = {}
    for path in (DEFAULT_CONFIG_FILE, CONFIG_FILE):
        if path.exists():
            config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            types.update({float(v): t for v, t in ((config.get("lines") or {}).get("types") or {}).items()})
    return types

def line_type(v_nom):
    """Standard line type of a voltage (nearest configured voltage), as in base_network.py."""
    types = line_types()
    if not types:
        return float("nan")  # PyPSA-Eur then keeps the existing line's type
    return types[min(types, key=lambda v: abs(v - v_nom))]

def configured_status():
    """transmission_projects: status of the config (list, or dict with 'merged')."""
    if not CONFIG_FILE.exists():
        return None
    config = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {}
    status = (config.get("transmission_projects") or {}).get("status")
    if isinstance(status, dict):
        status = status.get(OUTPUT_DIR.name)
    return set(status) if status else None


# ---------------------------------------------------------------------------
# Round 1: same project in two sources
# ---------------------------------------------------------------------------

def describe_project(row, component):
    kind = "upgrade" if row["file"].startswith("upgraded") else "new"
    if component == "Line":
        size = f"{number(row.get('v_nom'), 'kV')}, {number(row.get('num_parallel'), 'circuit(s)')}"
        if pd.notna(row.get("s_nom", float("nan"))):
            size += f", {number(row.get('s_nom'), 'MVA')}"
    else:
        size = number(row.get("p_nom"), "MW")
    text = (f"[{row['source']}, {kind}] {row['name']}: {size}, {number(row.get('length'), 'km')}, "
            f"{row.get('build_year', '?')}, {row.get('project_status', '?')}")
    url = url_of(row)
    return text + (f"\n       {url}" if url else "")

ROUND1_INTRO = (
    "  Both ends at the same buses of the PyPSA-Eur network.\n"
    "  '1' / '2' = keep only that one, 'b' = keep both (two separate projects)"
)

def same_route_pairs(projects, component):
    """
    Pairs of projects from different sources on the same route, as
    (a, b, key): a from the preferred source. Both can be kept: they end up
    in the same file, and PyPSA-Eur does not compare the projects of one file
    with each other, only with the lines already in the network.
    """
    routes = projects[["sx0", "sy0", "sx1", "sy1"]].to_numpy(dtype=float)
    limit = duplicate_distance_km()
    pairs = []
    for i in range(len(projects)):
        distances = route_distance(routes[i], routes[:, 0], routes[:, 1], routes[:, 2], routes[:, 3])
        for j in range(i + 1, len(projects)):
            if projects.at[i, "source"] == projects.at[j, "source"]:
                continue
            if distances[j] >= limit:
                continue
            a, b = projects.loc[i], projects.loc[j]
            if SOURCES.index(b["source"]) < SOURCES.index(a["source"]):
                a, b = b, a
            key = "same|" + "||".join(sorted([a["uid"], b["uid"]]))
            pairs.append((a, b, key))
    return pairs

def same_pending(projects, component, choices):
    return [key for _, _, key in same_route_pairs(projects, component) if choices.get(key) is None]

def same_projects(projects, component, choices, report, progress, buses=None, existing=None):
    """Pairs of projects from different sources on the same route: keep one or both."""
    dropped = set()
    for a, b, key in same_route_pairs(projects, component):
        if a["uid"] in dropped or b["uid"] in dropped:
            progress.drop([key])
            continue
        answer = choices.get(key)
        if answer is None:
            if not interactive():
                print(f"  {a['name']} ({a['source']}) and {b['name']} ({b['source']}) on the same route: "
                      "both kept (not asked: no terminal)")
                continue
            tag = progress.next(key)
            print(f"\n{tag}Same route:")
            print(f"  1. {describe_project(a, component)}")
            print(f"  2. {describe_project(b, component)}")
            if PLOT_QUESTIONS and buses is not None:
                plot_question({"1": a, "2": b}, [], existing, component, buses,
                              f"{tag}1: {a['name']} ({a['source']})  /  2: {b['name']} ({b['source']})")
            answer = {"1": a["uid"], "2": b["uid"], "b": "both"}[ask("  1/2/b: ", {"1", "2", "b"})]
            choices[key] = answer
            save_choices(choices)
        if answer == "both":
            continue
        loser = b if answer == a["uid"] else a
        winner = a if answer == a["uid"] else b
        dropped.add(loser["uid"])
        report[loser["uid"]] = f"dropped, same project in another source: {winner['name']} ({winner['source']})"

    return projects.loc[~projects["uid"].isin(dropped)].reset_index(drop=True)


# ---------------------------------------------------------------------------
# Round 2: project on the route of an existing line
# ---------------------------------------------------------------------------

def describe_existing(name, branch, component):
    length = f"{branch['length']:.0f} km" if pd.notna(branch.get("length")) else "? km"
    if component == "Line":
        return (f"{name}: {branch['v_nom']:.0f} kV, {branch['num_parallel']:g} circuit(s), "
                f"{branch['s_nom']:.0f} MVA, {length}, {branch['bus0']} - {branch['bus1']}")
    return (f"{name}: {branch['p_nom']:.0f} MW, {branch.get('carrier', '')}, {length}, "
            f"{branch['bus0']} - {branch['bus1']}")

ROUND2_INTRO = (
            "  Both ends of these projects lie at the ends of an existing line of the\n"
            "  PyPSA-Eur network (OSM). Either the project is already in OSM, or it is\n"
            "  an upgrade of that line (higher voltage, more circuits, reconductoring).\n"
            "  'a' = already in OSM: the project is not added\n"
            "  'u' = upgrade / additional circuit: the existing line is replaced by one\n"
            "        with the new totals (upgraded_lines/upgraded_links.csv); for lines\n"
            "        voltage and circuits, the capacity follows from the line type;\n"
            "        0 circuits (links: 0 MW) = that line is retired (removed, not replaced)\n"
            "  'k' = keep as a new line next to the existing one (marked keep_duplicate,\n"
            "        so PyPSA-Eur does not drop it as a duplicate)"
)

def branch_coordinates(name, branch, buses):
    """Lon/lat lists of a line: its OSM geometry if the network has it, else straight between its buses."""
    geometry = branch.get("geometry")
    if isinstance(geometry, str) and geometry.strip():
        try:
            import shapely.wkt
            shape = shapely.wkt.loads(geometry)
            parts = getattr(shape, "geoms", [shape])
            xs, ys = [], []
            for part in parts:
                x, y = part.xy
                xs += list(x) + [None]
                ys += list(y) + [None]
            return xs, ys
        except Exception:
            pass
    return ([buses.at[branch["bus0"], "x"], buses.at[branch["bus1"], "x"]],
            [buses.at[branch["bus0"], "y"], buses.at[branch["bus1"], "y"]])

COLORS = ["#1f77b4", "#2ca02c", "#9467bd", "#ff7f0e", "#17becf", "#8c564b", "#e377c2", "#bcbd22"]

PROJECT_COLORS = ["red", "#d62728", "#ff00ff"]

def plot_question(projects, names, existing, component, buses, title):
    """
    Map of one question in the browser: the projects (red/magenta: as given,
    faded dots: their ends at the nearest bus), the existing lines in names
    (numbered as in the question) and the other lines nearby (grey).
    """
    try:
        import plotly.graph_objects as go
    except ImportError:
        return
    fig = go.Figure()

    xs_all = [v for p in projects.values() for v in (p["x0"], p["x1"], p["sx0"], p["sx1"])]
    ys_all = [v for p in projects.values() for v in (p["y0"], p["y1"], p["sy0"], p["sy1"])]
    xmin, xmax = min(xs_all) - PLOT_MARGIN, max(xs_all) + PLOT_MARGIN
    ymin, ymax = min(ys_all) - PLOT_MARGIN, max(ys_all) + PLOT_MARGIN

    # Other lines nearby, grey
    bx0, by0 = existing["bus0"].map(buses["x"]), existing["bus0"].map(buses["y"])
    bx1, by1 = existing["bus1"].map(buses["x"]), existing["bus1"].map(buses["y"])
    near = existing.index[
        (((bx0 >= xmin) & (bx0 <= xmax) & (by0 >= ymin) & (by0 <= ymax))
         | ((bx1 >= xmin) & (bx1 <= xmax) & (by1 >= ymin) & (by1 <= ymax)))
        & ~existing.index.isin(names)
    ]
    xs, ys, texts = [], [], []
    for name in near:
        x, y = branch_coordinates(name, existing.loc[name], buses)
        label = describe_existing(name, existing.loc[name], component)
        xs += x + [None]
        ys += y + [None]
        texts += [label] * (len(x) + 1)
    if xs:
        fig.add_trace(go.Scattermap(lon=xs, lat=ys, mode="lines", line=dict(color="#b0b0b0", width=2),
                                    text=texts, hoverinfo="text", name="existing lines nearby"))

    # Existing lines of the question, numbered
    for i, name in enumerate(names, start=1):
        branch = existing.loc[name]
        x, y = branch_coordinates(name, branch, buses)
        color = COLORS[(i - 1) % len(COLORS)]
        label = f"{i}. {describe_existing(name, branch, component)}"
        fig.add_trace(go.Scattermap(lon=x, lat=y, mode="lines", line=dict(color=color, width=5),
                                    text=label, hoverinfo="text", name=label[:90]))
        points = [(px, py) for px, py in zip(x, y) if px is not None]
        mx, my = points[len(points) // 2]
        fig.add_trace(go.Scattermap(lon=[mx], lat=[my], mode="markers+text", text=[str(i)],
                                    textposition="top right", textfont=dict(size=18, color=color),
                                    marker=dict(size=12, color=color), hoverinfo="skip", showlegend=False))
        for bus in (branch["bus0"], branch["bus1"]):
            fig.add_trace(go.Scattermap(lon=[buses.at[bus, "x"]], lat=[buses.at[bus, "y"]], mode="markers",
                                        marker=dict(size=9, color="black"), text=bus, hoverinfo="text",
                                        showlegend=False))

    # The projects: as given and with their ends at the nearest bus
    for k, (label, project) in enumerate(projects.items()):
        color = PROJECT_COLORS[k % len(PROJECT_COLORS)]
        fig.add_trace(go.Scattermap(
            lon=[project["x0"], project["x1"]], lat=[project["y0"], project["y1"]],
            mode="lines+markers+text", line=dict(color=color, width=3), marker=dict(size=10, color=color),
            text=["", label] if len(projects) > 1 else None, textposition="top right",
            textfont=dict(size=16, color=color), hovertext=describe_project(project, component),
            hoverinfo="text", name=f"{label} {project['name']} ({project['source']})"[:90]))
        fig.add_trace(go.Scattermap(
            lon=[project["sx0"], project["sx1"]], lat=[project["sy0"], project["sy1"]],
            mode="markers", marker=dict(size=14, color=color, opacity=0.4),
            text=f"{label} end at the nearest bus", hoverinfo="text", showlegend=False))

    fig.update_layout(
        title=title,
        map=dict(style="open-street-map", center=dict(lon=(xmin + xmax) / 2, lat=(ymin + ymax) / 2), zoom=9),
        legend=dict(x=0, y=0, bgcolor="rgba(255,255,255,0.85)"),
        margin=dict(l=0, r=0, t=40, b=0),
    )
    # opened in the browser from memory, no file is written
    fig.show(renderer="browser")

def ask_existing(project, names, existing, component, dropped, tag="", buses=None):
    """'a' (already in OSM), 'u' (upgrade) or 'k' (keep as new) for one project."""
    print(f"\n{tag}Project {describe_project(project, component)}")
    print("  Existing on the same route:")
    for i, other in enumerate(names, start=1):
        print(f"  {i}. {describe_existing(other, existing.loc[other], component)}")
    if PLOT_QUESTIONS and buses is not None:
        plot_question({"project": project}, names, existing, component, buses,
                      f"{tag}{project['name']} ({project['source']})")

    # PyPSA-Eur only upgrades DC links (build_transmission_projects.py)
    upgradable = [o for o in names if component == "Line" or existing.at[o, "carrier"] == "DC"]
    allowed = {"a", "k"} | ({"u"} if upgradable else set())
    notes = []
    if dropped:
        notes.append("PyPSA-Eur may see it as a duplicate; 'k' keeps it anyway")
    if not upgradable:
        notes.append("no 'u': PyPSA-Eur only upgrades DC links")
    note = f" ({'; '.join(notes)})" if notes else ""
    answer = ask(f"  {'/'.join(sorted(allowed))}{note}: ", allowed)
    if answer != "u":
        return {"answer": answer}

    if len(upgradable) > 1:
        print("  Which existing lines are upgraded? One number, several (e.g. 1,2) or 'all'.")
        while True:
            answer = input(f"  1-{len(upgradable)}, e.g. 1,2, or all: ").strip().lower()
            if answer == "all":
                picked = upgradable
                break
            try:
                numbers = sorted({int(x) for x in answer.replace(" ", "").split(",") if x})
            except ValueError:
                numbers = []
            if numbers and all(1 <= k <= len(upgradable) for k in numbers):
                picked = [upgradable[k - 1] for k in numbers]
                break
            print(f"Please enter numbers between 1 and {len(upgradable)}, separated by commas, or 'all'.")
    else:
        picked = upgradable

    upgrades = []
    if component == "Line":
        v_project = pd.to_numeric(project.get("v_nom"), errors="coerce")
        v_new = ask_number("  New voltage in kV (all of them)", v_project if pd.notna(v_project) else existing.at[picked[0], "v_nom"])
        for other in picked:
            old = existing.loc[other]
            circuits = old["num_parallel"] + (1 if SECOND_CIRCUIT.search(project["name"]) else 0)
            label = f" of {other}" if len(picked) > 1 else ""
            c_new = ask_number(f"  Circuits after the upgrade{label} (0 = line retired)", circuits, allow_zero=True)
            upgrades.append({"existing": other, "v_nom": v_new, "num_parallel": c_new})
        return {"answer": "u", "upgrades": upgrades}

    p_project = pd.to_numeric(project.get("p_nom"), errors="coerce")
    for other in picked:
        old = existing.loc[other]
        label = f" of {other}" if len(picked) > 1 else ""
        print(f"  Existing{label} {old['p_nom']:.0f} MW, project {number(p_project, 'MW')}")
        p_new = ask_number(f"  Capacity after the upgrade{label} in MW (0 = link retired)",
                           p_project if pd.notna(p_project) else old["p_nom"], allow_zero=True)
        upgrades.append({"existing": other, "p_nom": p_new})
    return {"answer": "u", "upgrades": upgrades}

def retired(u):
    """An upgrade to 0 circuits (links: 0 MW): the existing line is removed, nothing replaces it."""
    return u.get("num_parallel", u.get("p_nom")) == 0

def upgrades_of(choice):
    """The upgrades of an answer (older answers: one upgrade at the top level)."""
    if "upgrades" in choice:
        return choice["upgrades"]
    return [{k: v for k, v in choice.items() if k != "answer"}]

def upgrade_row(project, u, component, buses, existing, several):
    """A row of upgraded_lines/upgraded_links for the upgrade u of one existing line."""
    old = existing.loc[u["existing"]]
    upgrade = project.copy()
    upgrade["file"] = "upgraded_lines" if component == "Line" else "upgraded_links"
    upgrade["orig_uid"] = project["uid"]
    if several:
        upgrade["name"] = f"{project['name']} ({u['existing']})"
        upgrade["uid"] = f"{project['uid']}|{u['existing']}"
    # PyPSA-Eur upgrades exactly this line (fork: column existing_line); the
    # coordinates are its buses', for the nearest-line search otherwise
    upgrade["existing_line"] = u["existing"]
    upgrade["length"] = float("nan")  # the existing line's length is kept
    upgrade["x0"], upgrade["y0"] = buses.at[old["bus0"], "x"], buses.at[old["bus0"], "y"]
    upgrade["x1"], upgrade["y1"] = buses.at[old["bus1"], "x"], buses.at[old["bus1"], "y"]
    upgrade["sx0"], upgrade["sy0"], upgrade["sx1"], upgrade["sy1"] = (
        upgrade["x0"], upgrade["y0"], upgrade["x1"], upgrade["y1"])
    for column in ("bus0", "bus1", "type", "s_nom"):
        if column in upgrade:
            upgrade[column] = float("nan")  # the existing line's
    if component == "Line":
        upgrade["underground"] = old.get("underground", False)
        upgrade["v_nom"], upgrade["num_parallel"] = u["v_nom"], u["num_parallel"]
        # capacity and impedance follow from the line type: with a new
        # voltage the standard type of that voltage (lines: types of the
        # config), otherwise the existing line's type is kept
        if u["v_nom"] != old["v_nom"]:
            upgrade["type"] = line_type(u["v_nom"])
    else:
        upgrade["p_nom"] = u["p_nom"]
    return upgrade

def matches_on_route(project, buses, existing):
    """Existing branches on the project's route (within duplicate_distance_km), nearest first."""
    x0, y0 = existing["bus0"].map(buses["x"]), existing["bus0"].map(buses["y"])
    x1, y1 = existing["bus1"].map(buses["x"]), existing["bus1"].map(buses["y"])
    route = (project["sx0"], project["sy0"], project["sx1"], project["sy1"])
    distance = pd.Series(route_distance(route, x0, y0, x1, y1), index=existing.index)
    return distance[distance < duplicate_distance_km()].sort_values()

def existing_answer(choices, key, existing):
    """The saved answer of a project, None if it has to be asked."""
    choice = choices.get(key)
    if choice and choice.get("answer") == "u" and any(
            u["existing"] not in existing.index for u in upgrades_of(choice)):
        return None  # an existing line is no longer in the network
    return choice

def existing_pending(projects, buses, existing, choices):
    return [
        "osm|" + project["uid"] for _, project in projects.iterrows()
        if project["file"].startswith("new")
        and existing_answer(choices, "osm|" + project["uid"], existing) is None
        and not matches_on_route(project, buses, existing).empty
    ]

def existing_routes(projects, component, buses, existing, choices, report, progress):
    """New projects on the route of an existing line: already in OSM, upgrade or new."""
    attr = "v_nom" if component == "Line" else "p_nom"

    rows = []
    for _, project in projects.iterrows():
        if not project["file"].startswith("new"):
            rows.append(project)
            continue
        matches = matches_on_route(project, buses, existing)
        if matches.empty:
            rows.append(project)
            continue

        value = pd.to_numeric(project.get(attr), errors="coerce")
        # PyPSA-Eur may take any of them as the nearest: similar to one = may be dropped
        dropped = bool(pd.notna(value) and any(is_similar(value, existing.at[m, attr]) for m in matches.index))
        key = "osm|" + project["uid"]
        choice = existing_answer(choices, key, existing)
        if choice is None:
            if not interactive():
                fate = "dropped by PyPSA-Eur" if dropped else "kept as new"
                print(f"  {project['name']} ({project['source']}): on the route of {matches.index[0]} "
                      f"({fate}; not asked: no terminal)")
                rows.append(project)
                continue
            choice = ask_existing(project, list(matches.index), existing, component, dropped,
                                  tag=progress.next(key), buses=buses)
            choices[key] = choice
            save_choices(choices)

        if choice["answer"] == "a":
            report[project["uid"]] = f"dropped, already in OSM: {matches.index[0]}"
        elif choice["answer"] == "k":
            report[project["uid"]] = f"new line next to an existing one: {matches.index[0]}"
            # build_transmission_projects.py (fork) skips the duplicate test for
            # it. Always set: PyPSA-Eur may find another nearest line than this
            # script (e.g. 220 and 380 kV buses at the same substation)
            project = project.copy()
            project["keep_duplicate"] = True
            rows.append(project)
        else:
            upgrades = upgrades_of(choice)
            for u in upgrades:
                rows.append(upgrade_row(project, u, component, buses, existing, len(upgrades) > 1))
            report[project["uid"]] = ("upgrade of an existing line: " + ", ".join(
                u["existing"] + (" (retired)" if retired(u) else "") for u in upgrades))

    return pd.DataFrame(rows).reset_index(drop=True)


# ---------------------------------------------------------------------------
# Two upgrades of the same existing line
# ---------------------------------------------------------------------------

def original_uid(row):
    """uid of the project a row comes from (several upgrades of one project share it)."""
    original = row.get("orig_uid")
    return original if isinstance(original, str) else row["uid"]

def upgrade_targets(projects, component, buses, existing, report):
    """
    The existing line each upgrade replaces: the one named in existing_line,
    otherwise the nearest within upgrade_distance_km (links: DC links only).
    Returns {row index: line} and the existing lines considered.
    """
    upgrades = projects.loc[projects["file"].str.startswith("upgraded")]
    if component == "Link":
        existing = existing.loc[existing["carrier"] == "DC"]
    target = {}
    if upgrades.empty:
        return target, existing
    x0, y0 = existing["bus0"].map(buses["x"]), existing["bus0"].map(buses["y"])
    x1, y1 = existing["bus1"].map(buses["x"]), existing["bus1"].map(buses["y"])
    limit = upgrade_distance_km()
    for i, row in upgrades.iterrows():
        given = row.get("existing_line")
        if isinstance(given, str) and given in existing.index:
            target[i] = given
            continue
        route = (row["x0"], row["y0"], row["x1"], row["y1"])
        d = pd.Series(route_distance(route, x0, y0, x1, y1), index=existing.index)
        if d.empty or d.min() >= limit:
            if report is not None:
                print(f"  Upgrade {row['name']} ({row['source']}): no existing line within "
                      f"{limit:g} km, PyPSA-Eur ignores it")
                report[original_uid(row)] = "upgrade without existing line, ignored by PyPSA-Eur: -"
            continue
        target[i] = d.idxmin()
    return target, existing

def conflicts(projects, target):
    """Existing lines with more than one upgrade: {line: (rows, key)}."""
    groups = {}
    for i, line in target.items():
        groups.setdefault(line, []).append(i)
    result = {}
    for line, index in groups.items():
        if len(index) > 1:
            rows = projects.loc[index]
            result[line] = (rows, "upgrades|" + "||".join(sorted(rows["uid"])))
    return result

def conflict_pending(projects, component, buses, existing, choices):
    target, _ = upgrade_targets(projects, component, buses, existing, None)
    return [key for rows, key in conflicts(projects, target).values()
            if choices.get(key) not in set(rows["uid"])]

def one_upgrade_per_line(projects, component, buses, existing, choices, report, progress):
    """Two upgrades of the same existing line: keep one (PyPSA-Eur can only add one)."""
    target, existing = upgrade_targets(projects, component, buses, existing, report)

    dropped = set()
    for line, (rows, key) in conflicts(projects, target).items():
        keep = choices.get(key)
        if keep not in set(rows["uid"]):
            if not interactive():
                keep = rows["uid"].iloc[0]
                print(f"  {len(rows)} upgrades of {line}: only {keep} kept (not asked: no terminal)")
            else:
                print(f"\n{progress.next(key)}{len(rows)} upgrades of the same existing line:\n"
                      f"  {describe_existing(line, existing.loc[line], component)}")
                for k, (_, row) in enumerate(rows.iterrows(), start=1):
                    print(f"  {k}. {describe_project(row, component)}")
                pick = ask(f"  1-{len(rows)}: ", {str(k) for k in range(1, len(rows) + 1)})
                keep = rows["uid"].iloc[int(pick) - 1]
                choices[key] = keep
                save_choices(choices)
        for _, row in rows.iterrows():
            if row["uid"] == keep:
                continue
            dropped.add(row["uid"])
            original = original_uid(row)
            if original == row["uid"]:
                report[original] = f"dropped, line upgraded by another project: {line}"
            else:  # one of several upgrades of a project
                report[original] = report.get(original, "upgrade of an existing line: ") + \
                    f" (not {line}: upgraded by another project)"

    return projects.loc[~projects["uid"].isin(dropped)].reset_index(drop=True)


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def write_output(merged, all_projects, report, status):
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    print("\nWritten:")
    for key, component in FILES.items():
        path = OUTPUT_DIR / f"{key}.csv"
        df = merged[component]
        df = df.loc[df["file"].eq(key)] if len(df) else df
        if df.empty:
            if path.exists():
                path.unlink()
            continue
        names = df["name"].where(~df["name"].duplicated(keep=False), df["name"] + " (" + df["source"] + ")")
        # still the same name (e.g. several upgrades named alike): number them
        number = names.groupby(names).cumcount() + 1
        names = names.where(number == 1, names + " (" + number.astype(str) + ")")
        out = df.drop(columns=[c for c in HELPERS if c in df]).dropna(axis=1, how="all")
        if "build_year" in out:
            out["build_year"] = pd.to_numeric(out["build_year"], errors="coerce").astype("Int64")
        if key.startswith("new") and "num_parallel" not in out and component == "Line":
            out["num_parallel"] = float("nan")  # build_transmission_projects.py needs the column
        out.index = names.values
        out.to_csv(path)
        print(f"  {path}: {len(out)}")
        for uid in df["uid"]:
            report.setdefault(uid, "kept: -")

    rows = []
    for component, df in all_projects.items():
        for _, row in df.iterrows():
            rows.append({
                "source": row["source"], "file": row["file"], "name": row["name"],
                "fate": report.get(row["uid"], "?: -").split(": ", 1)[0],
                "detail": report.get(row["uid"], "?: -").split(": ", 1)[1],
                "project_status": row.get("project_status"), "url": url_of(row),
            })
    report_df = pd.DataFrame(rows)
    REPORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    report_df.to_csv(REPORT_FILE, index=False)
    print(f"  {REPORT_FILE}: what happened to each of the {len(report_df)} projects")

    for fate, n in report_df["fate"].value_counts().items():
        print(f"      {n:>3}  {fate}")

    if status is not None:
        kept = report_df.loc[~report_df["fate"].str.startswith("dropped")]
        outside = kept.loc[~kept["project_status"].isin(status)]
        if len(outside):
            print(f"\nNote: {len(outside)} kept projects have a status that is not in "
                  f"transmission_projects: status of {CONFIG_FILE} and are left out by PyPSA-Eur:")
            for _, row in outside.iterrows():
                print(f"  {row['name']} ({row['source']}): {row['project_status']}")


def main():
    print("\n" + "=" * 70)
    print("  Merge transmission projects: " + ", ".join(SOURCES))
    print("=" * 70)
    check_required_files()

    print("\nRead:")
    projects = read_sources()
    print("\nLoading the base network ...")
    buses, lines, links = load_base_network()
    choices = load_choices()
    report = {}

    branches = {"Line": (lines, ["AC"]), "Link": (links, ["AC", "DC"])}
    all_projects, merged = {}, {}
    for component, (existing, carriers) in branches.items():
        all_projects[component] = projects[component]
        merged[component] = (snap(projects[component].copy(), buses, carriers)
                             if len(projects[component]) else projects[component])
    present = [c for c in branches if len(merged[c])]

    # Round 1: same project in two sources
    progress = Progress(k for c in present for k in same_pending(merged[c], c, choices))
    if len(progress) and interactive():
        print(f"\n--- Round 1: same project in two sources, {len(progress)} question{'s' if len(progress) != 1 else ''} ---\n{ROUND1_INTRO}")
    for c in present:
        merged[c] = same_projects(merged[c], c, choices, report, progress, buses, branches[c][0])

    # Round 2: project on the route of an existing line
    progress = Progress(k for c in present for k in existing_pending(merged[c], buses, branches[c][0], choices))
    if len(progress) and interactive():
        print(f"\n--- Round 2: projects on the route of an existing line, {len(progress)} question{'s' if len(progress) != 1 else ''} ---\n"
              f"{ROUND2_INTRO}")
    for c in present:
        merged[c] = existing_routes(merged[c], c, buses, branches[c][0], choices, report, progress)

    # Round 3: two upgrades of the same existing line
    progress = Progress(k for c in present for k in conflict_pending(merged[c], c, buses, branches[c][0], choices))
    if len(progress) and interactive():
        print(f"\n--- Round 3: several upgrades of the same existing line, {len(progress)} question{'s' if len(progress) != 1 else ''} ---\n"
              "  PyPSA-Eur can only add one upgrade per line; which one is kept?")
    for c in present:
        merged[c] = one_upgrade_per_line(merged[c], c, buses, branches[c][0], choices, report, progress)

    write_output(merged, all_projects, report, configured_status())
    print(f"\nIn {CONFIG_FILE}: transmission_projects: include: {OUTPUT_DIR.name}: true, "
          "the sources false; replaced_lines: remove.")


if __name__ == "__main__":
    main()
