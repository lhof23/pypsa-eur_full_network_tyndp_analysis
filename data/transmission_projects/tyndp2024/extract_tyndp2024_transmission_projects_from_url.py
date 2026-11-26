"""
Extract TYNDP 2024 transmission projects from the ENTSO-E project map
and the TYNDP 2024 Trans.Investments Excel sheet.

The resulting CSV files follow the format expected by PyPSA-Eur:

    data/transmission_projects/tyndp2024/new_lines.csv
    data/transmission_projects/tyndp2024/new_links.csv

The map API is used for project coordinates (saved to MAP_FILE, so later runs
can work offline with USE_SAVED_MAP = True).
The Excel file is used for project metadata, including route length.

End points
----------
All map features of an investment are used (an investment can be drawn as
several pieces), in this order of preference:
  1. lines (LineString, MultiLineString): the pieces are joined; if they form
     one line, its two ends, otherwise the two piece ends farthest apart
  2. corridors (Polygon, MultiPolygon, drawn when the route is not fixed yet):
     the two points of the corridor farthest apart
  3. points: the two farthest apart, if there are at least two
An investment drawn as several separate segments (A-B and C-D, a Y shape)
becomes one line per segment or one line between its outer ends; you are
asked once per investment (saved in SEGMENT_CHOICES).

The line ends are then moved onto the substations named in 'Substation From'
and 'Substation To': OpenInfraMap substations within SNAP_RADIUS_KM of the
ends, matched by name. Clear matches are taken automatically, unclear ones
are asked once (saved in SUBSTATION_CHOICES); 'l' keeps the map end for now
and lists the end in other/ends_to_look_up.csv. PyPSA-Eur then connects each
end to the bus at that substation. How each line was found is in the tags
(geometry_source, end_source).

Projects at an offshore hub that is a bidding zone of its own
(BEOF, NLLL, DEKF, DKKF in data/processed/bidding_zones.geojson of
virtualpowerline) are written to other/offshore_hub_projects.csv instead of
new_lines/new_links: the hubs are not in the PyPSA-Eur network, the
virtualpowerline pipeline connects them with artificial links
(manual_xb_connections.csv). Whether a project is one you decide: every line between two of DE, DK, NL,
UK, BE, or from one of them out to sea, is asked once, normal or hub project
(saved in other/hub_choices.json). Hub projects are then added by hand to
manual_xb_connections.csv.

Everything that still cannot be processed automatically is written to
other/manual_projects.csv with the reason: not on the map, no usable geometry,
implausible commissioning year, substation not decided yet (TBD).
"""

import copy
import difflib
import json
import os
import re
import sys
import unicodedata
from math import radians, sin, cos, sqrt, atan2
from pathlib import Path

import pandas as pd
import requests

from oim_substations import SubstationDatabase


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

MAP_URL = "https://tyndp2024.entsoe.eu/api/maps/all"

OUTPUT_DIR = Path("data/transmission_projects/tyndp2024")

# Change this to the location of your TYNDP 2024 Excel file
EXCEL_FILE = Path("data/transmission_projects/tyndp2024/other/20250312_export_transmission.xlsx")

EXCEL_SHEET = "Trans.Investments"

# The downloaded project map is saved here. With USE_SAVED_MAP = True the
# saved map is used instead of downloading it again.
MAP_FILE = OUTPUT_DIR / "other" / "tyndp2024_map.json"
USE_SAVED_MAP = False

MANUAL_FILE = OUTPUT_DIR / "other" / "manual_projects.csv"

# Line ends are moved onto the substations named in 'Substation From' and
# 'Substation To' (OpenInfraMap, cached in SUBSTATION_CACHE), looked for
# within SNAP_RADIUS_KM of the ends of the drawn line. A name match of at
# least AUTO_SCORE without a rival of similar score is taken automatically;
# otherwise you are asked once and the answer is saved. The voltages of the
# substations and of the line are shown when you are asked.
SUBSTATION_CACHE = OUTPUT_DIR / "other" / "oim_substations.json"
SUBSTATION_CHOICES = OUTPUT_DIR / "other" / "substation_choices.json"
SNAP_RADIUS_KM = 30
AUTO_SCORE = 0.85
AUTO_MARGIN = 0.15
# Investments whose substation From or To is a placeholder (TBD, ...) go to
# MANUAL_FILE. When asked about a substation, 'l' = look it up later keeps the
# map end for now and lists the end in ENDS_TO_LOOK_UP; with REASK_LATER = True
# those ends are asked again.
ENDS_TO_LOOK_UP = OUTPUT_DIR / "other" / "ends_to_look_up.csv"
REASK_LATER = False
PLACEHOLDER_NAMES = re.compile(r"^\s*(?:tbd|tbc|n/?a|-)\s*$|to be decided|connection point to be", re.IGNORECASE)

# Offshore hubs that are bidding zones of their own (BEOF, NLLL, DEKF, DKKF)
# are not in the PyPSA-Eur network: the virtualpowerline pipeline adds a
# representative bus for each and connects it with artificial links
# (manual_xb_connections.csv). Hub projects are therefore not written to
# new_lines/new_links (they would connect the wrong zones), but to HUB_FILE,
# to be added by hand to MANUAL_XB_FILE. Which projects are hub projects you decide:
# for every line between two of HUB_COUNTRIES, or from one of them out to sea,
# you are asked once (answers saved in HUB_CHOICES). An end within
# HUB_MARGIN_KM of a hub is pointed out when you are asked.
# Paths relative to the pypsa-eur folder (external/pypsa-eur in virtualpowerline).
BIDDING_ZONES_FILE = Path("../../data/processed/bidding_zones.geojson")
MANUAL_XB_FILE = Path("../../data/processed/network_cleaning/manual_xb_connections.csv")
HUB_FILE = OUTPUT_DIR / "other" / "offshore_hub_projects.csv"
HUB_CHOICES = OUTPUT_DIR / "other" / "hub_choices.json"

# Projects to bidding zones outside PyPSA-Eur's area (TN00, MA00, TR00, ...)
# would be dropped by PyPSA-Eur (build_transmission_projects.py keeps only
# lines within europe_shape). They are written to NON_EUROPEAN_FILE instead;
# virtualpowerline's reproduce_pypsa_eur_network.py copies it next to the
# other project files, and stage A connects each of them to the zone's
# representative bus (two zones outside Europe: between their representative
# buses). Projects within one zone outside Europe are dropped.
EUROPE_SHAPE_FILE = Path("resources/my_run/europe_shape.geojson")
NON_EUROPEAN_FILE = OUTPUT_DIR / "other" / "non_european_projects.csv"
HUB_COUNTRIES = {"DE", "DK", "NL", "UK", "BE"}
HUB_MARGIN_KM = 15

# Investments drawn as several separate segments: one line per segment or
# one line, asked once per investment and saved here
SEGMENT_CHOICES = OUTPUT_DIR / "other" / "segment_choices.json"

# Commissioning years outside this range are typos in the Excel (e.g. 02-0296)
PLAUSIBLE_YEARS = (2000, 2060)

PROJECT_COLUMN = "This investment belongs to project number…"


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------

STATUS_COLUMN = (
    "Status ID\n"
    "1 : Under Consideration,\n"
    "2 : In Planning but not permitting,\n"
    "3 : In permitting,\n"
    "4 : Under Construction\n"
    "5 : Commissioned\n"
    "6 : Completed"
)

TRANSMISSION_TYPES = [
    "ACTransmissionLine",
    "DCTransmissionLine",
    "OffshoreACTransmissionCable",
    "OffshoreDCTransmissionCable",
    "OnshoreACTransmissionCable"
]

def make_unique(names):
    '''
    Creates unique names from a list of names.
    If the name is repeated, it will be appended with a counter.
    '''
    counts = {}
    unique_names = []

    for name in names:

        if name not in counts:
            counts[name] = 0
            unique_names.append(name)

        else:
            counts[name] += 1
            unique_names.append(
                f"{name}_{counts[name]}"
            )

    return unique_names

def load_map():
    """
    Download the TYNDP 2024 project map and save it to MAP_FILE, or read the
    saved map (USE_SAVED_MAP, or if the download fails).
    """

    if USE_SAVED_MAP and MAP_FILE.exists():
        print(f"Map: saved copy {MAP_FILE}")
        data = json.loads(MAP_FILE.read_text(encoding="utf-8"))

    else:
        print(f"Map: downloading {MAP_URL}")
        try:
            response = requests.get(MAP_URL, timeout=60)
            response.raise_for_status()
            data = response.json()
        except requests.RequestException as error:
            if not MAP_FILE.exists():
                raise
            print(f"  download failed ({error}), using the saved copy {MAP_FILE}")
            data = json.loads(MAP_FILE.read_text(encoding="utf-8"))
        else:
            MAP_FILE.parent.mkdir(parents=True, exist_ok=True)
            MAP_FILE.write_text(json.dumps(data), encoding="utf-8")
            print(f"  saved to {MAP_FILE}")

    if data.get("type") != "FeatureCollection":
        raise ValueError("Unexpected map format.")

    print(f"  {len(data['features'])} features")

    return data

def read_investments(excel_file):
    """Read the TYNDP 2024 Trans.Investments sheet."""

    print(f"Excel: {excel_file}")

    investments = pd.read_excel(
        excel_file,
        sheet_name=EXCEL_SHEET,
        header=1,
    )

    print(f"  {len(investments)} investments")

    return investments

def create_map_dataframe(map_data):
    """Convert GeoJSON features into a dataframe (one row per feature)."""

    rows = []

    for feature in map_data["features"]:

        properties = feature.get("properties", {})
        geometry = feature.get("geometry") or {}

        row = properties.copy()

        row["geometry_type"] = geometry.get("type")
        row["coordinates"] = geometry.get("coordinates")
        row["geometry"] = geometry

        rows.append(row)

    return pd.DataFrame(rows)

def print_test_result(name, mask, dataframe, fate, detail=None, why=""):
    """
    One line per check: how many investments pass, and what happens to the
    others:
      fate = "dropped": not needed (other element types, built later), not listed
      fate = "manual":  written to MANUAL_FILE; listed with the detail column
    """
    passed, failed = int(mask.sum()), int((~mask).sum())
    line = f"  {name:<44} {passed:>4} pass"
    if failed and fate == "dropped":
        line += f", {failed:>3} dropped ({why})" if why else f", {failed:>3} dropped"
    elif failed:
        line += f", {failed:>3} -> {MANUAL_FILE.name}"
    print(line)

    if failed and fate == "manual":
        for _, row in dataframe.loc[~mask].iterrows():
            extra = f"  {row[detail]}" if detail else ""
            print(f"        {row['Investment number']!s:>6}  {str(row['Investment Name'])[:50]:<50}{extra}")


# ---------------------------------------------------------------------------
# End points from the map features
# ---------------------------------------------------------------------------

def normalize_longitude(lon):
    """Convert arbitrary wrapped longitude to [-180, 180]."""
    return ((lon + 180) % 360) - 180

def distance_km(p, q):
    """Great-circle distance between two (lon, lat) points [km]."""
    lon1, lat1, lon2, lat2 = map(radians, [p[0], p[1], q[0], q[1]])
    a = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 6371.0 * 2 * atan2(sqrt(a), sqrt(1 - a))

def farthest_pair(points):
    """The two points (lon, lat) farthest apart."""
    points = list(dict.fromkeys((round(x, 6), round(y, 6)) for x, y in points))
    if len(points) > 50:
        points = convex_hull(points)
    best, pair = -1.0, None
    for i, p in enumerate(points):
        for q in points[i + 1:]:
            d = distance_km(p, q)
            if d > best:
                best, pair = d, (p, q)
    return pair

def convex_hull(points):
    """Convex hull of (lon, lat) points (monotone chain); the farthest pair lies on it."""
    points = sorted(set(points))
    if len(points) <= 2:
        return points

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower, upper = [], []
    for p in points:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(points):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]

def geometry_parts(geometry):
    """
    Parts of a GeoJSON geometry, longitudes in [-180, 180]:
    (kind, list of (lon, lat)) with kind "line", "polygon" or "point".
    """
    kind = geometry.get("type")
    coords = geometry.get("coordinates")

    def pts(c):
        return [(normalize_longitude(float(p[0])), float(p[1])) for p in c if len(p) >= 2]

    if kind == "LineString":
        return [("line", pts(coords))]
    if kind == "MultiLineString":
        return [("line", pts(c)) for c in coords]
    if kind == "Polygon":
        return [("polygon", pts(coords[0]))] if coords else []
    if kind == "MultiPolygon":
        return [("polygon", pts(c[0])) for c in coords if c]
    if kind == "Point":
        return [("point", pts([coords]))]
    if kind == "MultiPoint":
        return [("point", pts(coords))]
    if kind == "GeometryCollection":
        return [part for g in geometry.get("geometries", []) for part in geometry_parts(g)]
    return []

def line_length_km(coords):
    """Length of a polyline of (lon, lat) points [km]."""
    return sum(distance_km(p, q) for p, q in zip(coords[:-1], coords[1:]))

def line_segments(pieces, tolerance=1e-3):
    """
    Join line pieces into segments.

    Pieces whose ends meet (within tolerance degrees, ~100 m) are joined;
    a segment runs between two points where the drawing ends or branches.
    A line drawn in many touching pieces is one segment; A-B and C-D, or a
    Y shape, are several.

    Returns
    -------
    list of segments, each a list of (lon, lat) from one end to the other
    """
    def key(p):
        return (round(p[0] / tolerance), round(p[1] / tolerance))

    edges_at = {}
    for i, piece in enumerate(pieces):
        for k in (key(piece[0]), key(piece[-1])):
            edges_at.setdefault(k, []).append(i)

    def degree(k):
        return len(edges_at[k])

    used, segments = set(), []

    def walk(start_key, i):
        coords = []
        k = start_key
        while True:
            used.add(i)
            piece = pieces[i]
            if key(piece[0]) != k:
                piece = piece[::-1]
            coords.extend(piece if not coords else piece[1:])
            k = key(piece[-1])
            following = [j for j in edges_at[k] if j not in used]
            if degree(k) != 2 or not following:
                return coords
            i = following[0]

    # Segments from every end or branch point
    for k in edges_at:
        if degree(k) != 2:
            for i in edges_at[k]:
                if i not in used:
                    segments.append(walk(k, i))
    # Closed loops left over
    for i in range(len(pieces)):
        if i not in used:
            segments.append(walk(key(pieces[i][0]), i))

    return segments

def investment_geometry(geometries):
    """
    Geometry of an investment from all its map features (module docstring).

    Returns
    -------
    (segments, source): segments as lists of (lon, lat). Lines give their
    segments; a corridor or points give one segment between their two
    points farthest apart. (None, reason) if there is no usable geometry.
    """
    lines, polygons, points = [], [], []

    for geometry in geometries:
        if not isinstance(geometry, dict):
            continue
        if not geometry.get("coordinates") and not geometry.get("geometries"):
            continue
        try:
            parts = geometry_parts(geometry)
        except (TypeError, ValueError, IndexError):
            continue
        for kind, coords in parts:
            if kind == "line" and len(coords) >= 2:
                lines.append(coords)
            elif kind == "polygon" and len(coords) >= 3:
                polygons.append(coords)
            elif kind == "point":
                points.extend(coords)

    if lines:
        segments = line_segments(lines)
        if len(lines) == 1:
            source = "line"
        elif len(segments) == 1:
            source = f"line from {len(lines)} pieces"
        else:
            source = f"{len(segments)} line segments"
        return segments, source

    if polygons:
        p, q = farthest_pair([p for polygon in polygons for p in polygon])
        return [[p, q]], "corridor"

    if len(set(points)) >= 2:
        p, q = farthest_pair(points)
        return [[p, q]], "points"

    types = sorted({g.get("type") for g in geometries if isinstance(g, dict)} - {None})
    return None, f"no usable geometry ({', '.join(types) or 'none'})"


# ---------------------------------------------------------------------------
# Answers given in the terminal (saved, so a rerun asks nothing)
# ---------------------------------------------------------------------------

PROJECT_URL = "https://tyndp2024.entsoe.eu/projects-map/transmission/{}"

def heading(row):
    """Heading of a question: project and investment number, name, link to the project page."""
    project = int(row[PROJECT_COLUMN])
    return (
        f"\nProject {project}, investment {int(row['Investment number'])}: {row['Investment Name']}\n"
        f"  {PROJECT_URL.format(project)}"
    )

class Progress:
    """
    Question counter of one round, shown as [3/17]: questions asked so far /
    asked plus still open. Questions that fall away (e.g. the second end of
    an investment you put into manual_projects.csv) are dropped.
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

def tagged(progress, key, text):
    """text (e.g. a heading starting with a blank line) with the counter in front."""
    stripped = text.lstrip("\n")
    return "\n" * (len(text) - len(stripped)) + progress.next(key) + stripped

def load_choices(path):
    """Saved answers; an empty file counts as none, a broken one stops the script."""
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        print(f"\n{path} is empty: these questions are asked again.")
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise SystemExit(
            f"\n{path} cannot be read ({error}).\n"
            "Fix it (e.g. a missing or extra comma where you edited it) or delete it to answer these questions again."
        )

def save_choices(path, choices):
    """Written to a temporary file first, so an interruption never leaves a broken file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(choices, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)

def interactive():
    """Questions are only asked in a terminal."""
    return sys.stdin.isatty()

def ask(prompt, allowed):
    while True:
        answer = input(prompt).strip().lower()
        if answer in allowed:
            return answer
        print(f"Please enter one of: {', '.join(sorted(allowed))}")

def ask_coordinates():
    while True:
        try:
            x = float(input("  Longitude (x): "))
            y = float(input("  Latitude  (y): "))
        except ValueError:
            print("Please enter numbers.")
            continue
        if -180 <= x <= 180 and -90 <= y <= 90:
            return x, y
        print("Longitude must be in [-180, 180], latitude in [-90, 90].")


# ---------------------------------------------------------------------------
# Several segments: one line per segment, or one line?
# ---------------------------------------------------------------------------

SEGMENT_HEADER_SHOWN = []
SEGMENT_PROGRESS = Progress()

def decide_segments(row, segments, choices):
    """
    'split' (one line per segment) or 'join' (one line between the outer
    ends), from SEGMENT_CHOICES or asked once in the terminal.
    """
    number, name = row["Investment number"], row["Investment Name"]
    key = str(number)
    if key in choices:
        return choices[key]

    if not interactive():
        print(f"  [{number}] {name}: {len(segments)} segments, joined (not asked: no terminal)")
        return "join"

    if not SEGMENT_HEADER_SHOWN:
        print(f"\n--- Round 1: segments (one line per piece or one line?), {len(SEGMENT_PROGRESS)} question{'s' if len(SEGMENT_PROGRESS) != 1 else ''} ---")
        SEGMENT_HEADER_SHOWN.append(True)
    print(tagged(SEGMENT_PROGRESS, key, heading(row)))
    print(f"  Drawn as {len(segments)} separate segments:")
    for i, seg in enumerate(segments, start=1):
        print(
            f"  {i}. ({seg[0][0]:.4f}, {seg[0][1]:.4f}) -> ({seg[-1][0]:.4f}, {seg[-1][1]:.4f}), "
            f"{line_length_km(seg):.0f} km"
        )
    answer = ask("  's' = one line per segment, 'j' = one line between the outer ends: ", {"s", "j"})
    choices[key] = "split" if answer == "s" else "join"
    save_choices(SEGMENT_CHOICES, choices)
    return choices[key]

def outer_ends(segments):
    """The two ends of the drawing farthest apart (ends that belong to one segment only, if any)."""
    ends = [p for seg in segments for p in (seg[0], seg[-1])]
    count = {}
    for p in ends:
        k = (round(p[0], 3), round(p[1], 3))
        count[k] = count.get(k, 0) + 1
    single = [p for p in ends if count[(round(p[0], 3), round(p[1], 3))] == 1]
    return farthest_pair(single if len(single) >= 2 else ends)


# ---------------------------------------------------------------------------
# Line ends at the named substations
# ---------------------------------------------------------------------------

GENERIC_WORDS = {
    "substation", "ss", "ts", "sub", "station", "stazione", "elettrica", "poste",
    "subestacion", "subestacao", "umspannwerk", "uw", "schaltanlage", "trafostasjon",
    "transformatorstasjon", "koblingsstasjon", "stacja", "rozdzielnia", "postaja",
    "transformatorstation", "the", "de", "di", "da", "la", "le", "del", "new", "nuova",
    "existing", "by", "kv", "ohl", "converter",
}

def name_tokens(name):
    """Words of a substation name: lower case, no accents, no generic words or voltages."""
    s = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode().casefold()
    s = re.sub(r"\d+\s*kv", " ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return [t for t in s.split() if t not in GENERIC_WORDS and len(t) > 1]

def name_score(query, candidate):
    """
    How well a substation name from the Excel matches an OSM name (0-1).
    The Excel name is tried as it is and without the part in brackets,
    e.g. 'Feira (by Ribeira de Pena)' or 'Gatica (ES)'.
    """
    cand = name_tokens(candidate)
    if not cand:
        return 0.0
    best = 0.0
    for variant in {query, re.sub(r"\([^)]*\)", " ", str(query))}:
        q = name_tokens(variant)
        if not q:
            continue
        found = sum(any(c == t or (len(t) >= 4 and c.startswith(t)) for c in cand) for t in q)
        ratio = difflib.SequenceMatcher(None, " ".join(q), " ".join(cand)).ratio()
        best = max(best, found / len(q), ratio)
    return best

def voltages_kv(voltage):
    """
    Voltages of an OSM substation in kV, highest first. OpenInfraMap gives
    kV ('400.000', '380;220'); values of 1000 and more are taken as volts.
    """
    values = set()
    for part in re.split(r"[;,/]", str(voltage or "")):
        try:
            v = float(part)
        except ValueError:
            continue
        if v > 0:
            values.add(round(v / 1000 if v >= 1000 else v))
    return sorted(values, reverse=True)

def kv(voltage):
    """'400;220' -> '400/220 kV', unknown -> '? kV'."""
    values = voltages_kv(voltage)
    return "/".join(map(str, values)) + " kV" if values else "? kV"

# Line ends to look up later ('l'), written to ENDS_TO_LOOK_UP; ends not asked (no terminal)
LOOK_UP_LATER = []
# While counting the questions of round 3 (a list): keys that would be asked
COUNT_ONLY = None
SUBSTATION_PROGRESS = Progress()
NOT_ASKED = []
# How the substation of each line end was decided (summary after the round)
SUBSTATION_COUNT = {"automatic": 0, "saved answer": 0, "asked": 0}
# Answer 'x': the whole investment is added by hand (MANUAL_FILE)
BY_HAND = {"by_hand": True}

def choose_substation(key, label, name, candidates, choices, line_kv=None, description="", placeholder=False,
                      title=""):
    """
    The substation for one line end: from SUBSTATION_CHOICES, automatic if
    the name match is clear (never for placeholder names like TBD),
    otherwise asked once in the terminal.

    Returns {"x", "y", "name"} or None (keep the end of the map line).
    """
    later = {"key": key, "label": label, "name": name, "description": description}
    if key in choices:
        choice = choices[key]
        if choice.get("choice") == "later":
            LOOK_UP_LATER.append(later)
            if not (REASK_LATER and interactive()):
                SUBSTATION_COUNT["saved answer"] += 1
                return None
        else:
            SUBSTATION_COUNT["saved answer"] += 1
            if choice.get("choice") == "by_hand":
                return BY_HAND
            return None if choice.get("choice") == "map" else choice

    # Best name match first, then closest. The voltage is only shown: the
    # substation may still have to be built or extended for the project.
    ranked = sorted(candidates, key=lambda c: (-round(c["score"], 2), c["distance"]))
    if placeholder:
        ranked = sorted(candidates, key=lambda c: c["distance"])
    if ranked and not placeholder:
        best = ranked[0]
        # Other substations of similar score at another place (> 2 km away)
        rivals = [
            c for c in ranked[1:]
            if c["score"] > best["score"] - AUTO_MARGIN
            and distance_km((c["x"], c["y"]), (best["x"], best["y"])) > 2
        ]
        if best["score"] >= AUTO_SCORE and not rivals:
            SUBSTATION_COUNT["automatic"] += 1
            return {"x": best["x"], "y": best["y"], "name": best["name"], "osm_id": best["osm_id"]}

    if not interactive():
        NOT_ASKED.append(label)
        if placeholder and later not in LOOK_UP_LATER:
            LOOK_UP_LATER.append(later)
        return None
    if COUNT_ONLY is not None:
        COUNT_ONLY.append(key)
        return None
    if later in LOOK_UP_LATER:
        LOOK_UP_LATER.remove(later)
    SUBSTATION_COUNT["asked"] += 1

    line_text = f" (line: {line_kv:.0f} kV)" if line_kv else ""
    print(tagged(SUBSTATION_PROGRESS, key, title or f"\n{label}"))
    role = label.rsplit("substation ", 1)[-1]
    print(f"  Substation {role} in the Excel: '{name}'{line_text}")
    if placeholder:
        print("  No substation given in the Excel; maybe the description names it:")
    if isinstance(description, str) and description.strip() and description.strip() != "nan":
        print("  Description: " + " ".join(description.split())[:400])
    options = ("'m' = enter coordinates, 'k' = keep the end of the map line, 'l' = look it up later,\n"
               "  'x' = add this investment by hand (several lines, unclear route; -> manual_projects.csv)")
    if ranked:
        print(f"  Named substations within {SNAP_RADIUS_KM} km of the line ends"
              + (" (closest first):" if placeholder else ":"))
        for i, c in enumerate(ranked[:9], start=1):
            match = "" if placeholder else f" | name match {c['score']:.2f}"
            print(
                f"  {i}. {c['name']} | {kv(c.get('voltage'))} | {c['distance']:.1f} km from the line end{match}"
            )
        allowed = {str(i) for i in range(1, min(len(ranked), 9) + 1)} | {"m", "k", "l", "x"}
        answer = ask(f"  Number, {options}: ", allowed)
    else:
        print(f"  No named substation within {SNAP_RADIUS_KM} km of the line ends.")
        answer = ask(f"  {options}: ", {"m", "k", "l", "x"})

    if answer == "x":
        choices[key] = {"choice": "by_hand"}
        result = BY_HAND
    elif answer == "l":
        choices[key] = {"choice": "later"}
        LOOK_UP_LATER.append(later)
        result = None
    elif answer == "k":
        choices[key] = {"choice": "map"}
        result = None
    elif answer == "m":
        x, y = ask_coordinates()
        choices[key] = result = {"choice": "manual", "x": x, "y": y, "name": name}
    else:
        c = ranked[int(answer) - 1]
        choices[key] = result = {
            "choice": "substation", "x": c["x"], "y": c["y"], "name": c["name"], "osm_id": c["osm_id"],
        }
    save_choices(SUBSTATION_CHOICES, choices)
    return result

def snap_to_substations(number, inv_name, lines, from_name, to_name, database, choices, line_kv=None,
                        description="", title="", only_ends=None):
    """
    Move the line ends of an investment to its 'Substation From' and
    'Substation To'. Each named substation is looked for within
    SNAP_RADIUS_KM of the line ends and moved onto the end closest to it;
    From and To go to different ends. The other ends (e.g. where split
    segments meet) stay as drawn.

    lines: list of dicts with "start", "end" (lon, lat), changed in place
    (plus "start_name", "end_name").
    only_ends: match only these ends, with whichever of From/To has the best
    name match near them (the European end of a line leaving Europe).
    """
    ends = list(dict.fromkeys(p for line in lines for p in (line["start"], line["end"])))
    roles = [("From", from_name), ("To", to_name)]
    if only_ends is not None:
        ends = list(only_ends)

        def best_score(name):
            if not isinstance(name, str) or not name.strip():
                return -1.0
            near = [s for e in ends for s in database.near(e, SNAP_RADIUS_KM)]
            return max((name_score(name, s["name"]) for s in near), default=0.0)

        roles = [max(roles, key=lambda role: best_score(role[1]))]
    taken = set()

    for role, name in roles:
        if not isinstance(name, str) or not name.strip():
            continue
        placeholder = bool(PLACEHOLDER_NAMES.search(name))
        pool = {}
        for e in ends:
            for s in database.near(e, SNAP_RADIUS_KM):
                d = min(distance_km(x, (s["x"], s["y"])) for x in ends)
                pool[s["osm_id"]] = dict(s, distance=d, score=name_score(name, s["name"]))
        chosen = choose_substation(
            f"{number}|{role}|{name}", f"[{number}] {inv_name}, substation {role}",
            name, list(pool.values()), choices, line_kv, description, placeholder, title,
        )
        if chosen is BY_HAND:
            return "by_hand"
        if chosen is None:
            continue
        target = (chosen["x"], chosen["y"])
        free = [e for e in ends if e not in taken] or ends
        end = min(free, key=lambda e: distance_km(e, target))
        taken.add(end)
        for line in lines:
            for side in ("start", "end"):
                if line[side] == end:
                    line[side] = target
                    line[f"{side}_name"] = chosen["name"]
        ends = [target if e == end else e for e in ends]
        taken = {target if e == end else e for e in taken}


# ---------------------------------------------------------------------------
# Offshore hubs (bidding zones of their own, e.g. BEOF, NLLL, DEKF, DKKF)
# ---------------------------------------------------------------------------

def point_in_ring(p, ring):
    """Whether point p (lon, lat) lies in the polygon ring (ray casting)."""
    x, y = p
    inside = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside

def load_zones():
    """
    Bidding zones from BIDDING_ZONES_FILE: offshore hubs as circles
    (centre, radius in km) and onshore zones as outer rings.
    None if the file is not there.
    """
    if not BIDDING_ZONES_FILE.exists():
        print(f"\n{BIDDING_ZONES_FILE} not found: projects at offshore hubs are not separated.")
        return None
    data = json.loads(BIDDING_ZONES_FILE.read_text(encoding="utf-8"))
    hubs, onshore = {}, []
    for feature in data["features"]:
        props, geom = feature["properties"], feature["geometry"]
        polygons = geom["coordinates"] if geom["type"] == "MultiPolygon" else [geom["coordinates"]]
        rings = [[tuple(p[:2]) for p in polygon[0]] for polygon in polygons]
        if props.get("type") == "offshore":
            points = [p for ring in rings for p in ring]
            centre = (sum(p[0] for p in points) / len(points), sum(p[1] for p in points) / len(points))
            radius = max(distance_km(centre, p) for p in points)
            hubs[props["zone_name"]] = (centre, radius)
        else:
            boxes = [(min(p[0] for p in r), min(p[1] for p in r), max(p[0] for p in r), max(p[1] for p in r)) for r in rings]
            onshore.append((props["zone_name"], rings, boxes))
    return {"hubs": hubs, "onshore": onshore}

def hub_of(point, zones):
    """The offshore hub whose circle is within HUB_MARGIN_KM of the point, else None."""
    for name, (centre, radius) in zones["hubs"].items():
        if distance_km(point, centre) <= radius + HUB_MARGIN_KM:
            return name
    return None

def zone_of(point, zones):
    """Offshore hub (hub_of), else the onshore zone containing the point, else None."""
    hub = hub_of(point, zones)
    if hub:
        return hub
    x, y = point
    for name, rings, boxes in zones["onshore"]:
        for ring, (x0, y0, x1, y1) in zip(rings, boxes):
            if x0 <= x <= x1 and y0 <= y <= y1 and point_in_ring(point, ring):
                return name
    return None

def ask_hub(row, points, zones_of_ends, hubs_near, zones, tag=""):
    """Ask whether a line is a normal project or an offshore hub project: "none" or "hub"."""
    print("\n" + tag + heading(row).lstrip("\n"))
    print(
        f"  {row['Technology']}, {row['Capacity of the investment (MW) ']} MW, status {create_project_status(row)}, "
        f"commissioning {row['Commissioning Year']}"
    )
    print(f"  Excel: from '{row['Substation From']}' to '{row['Substation To']}'")
    description = str(row.get("Description of the investment", ""))
    if description.strip() and description.strip() != "nan":
        print("  Description: " + " ".join(description.split())[:400])
    for e in (0, 1):
        near = f" | within {HUB_MARGIN_KM} km of the {hubs_near[e]} hub" if hubs_near[e] else ""
        print(f"  end {e} (as drawn): zone {zones_of_ends[e] or 'at sea'} | "
              f"({points[e][0]:.3f}, {points[e][1]:.3f}){near}")
    answer = ask(
        f"  'n' = normal project, 'h' = offshore hub project ({', '.join(sorted(zones['hubs']))}; "
        f"saved for {MANUAL_XB_FILE.name}): ",
        {"n", "h"},
    )
    return "hub" if answer == "h" else "none"


def nearest_zone(point, zones):
    """The onshore zone containing the point, else the one with the closest border point (ends off the coast)."""
    zone = zone_of(point, zones)
    if zone and zone not in zones["hubs"]:
        return zone
    best, best_d = None, float("inf")
    for name, rings, _ in zones["onshore"]:
        for ring in rings:
            for p in ring[::5]:
                d = distance_km(point, p)
                if d < best_d:
                    best, best_d = name, d
    return best


def report_hub_projects(hub_rows):
    """List the offshore hub projects (to be added to MANUAL_XB_FILE by hand)."""
    print("\n" + "=" * 80)
    print("OFFSHORE HUB PROJECTS (not in new_lines/new_links; add them by hand as artificial")
    print(f"links to {MANUAL_XB_FILE.name})")
    print("=" * 80)
    for _, r in hub_rows.iterrows():
        print(f"  [{r['Investment number']}] {str(r['Investment Name'])[:60]}, status {r['project_status']}, "
              f"{r['build_year']}")
        print(f"      Excel: {r['Substation From']} - {r['Substation To']} | ends: "
              f"{r['zone0'] or 'at sea'} ({r['x0']:.3f}, {r['y0']:.3f}), "
              f"{r['zone1'] or 'at sea'} ({r['x1']:.3f}, {r['y1']:.3f})")


# ---------------------------------------------------------------------------
# Projects to zones outside the PyPSA-Eur area (e.g. TN00, MA00)
# ---------------------------------------------------------------------------

def load_europe_shape():
    """
    Outer rings and their boxes of PyPSA-Eur's europe_shape (the area whose
    projects build_transmission_projects.py keeps). None if not there.
    """
    if not EUROPE_SHAPE_FILE.exists():  # checked at the start (check_required_files)
        return None
    data = json.loads(EUROPE_SHAPE_FILE.read_text(encoding="utf-8"))
    rings = []
    for feature in data["features"]:
        geom = feature["geometry"]
        polygons = geom["coordinates"] if geom["type"] == "MultiPolygon" else [geom["coordinates"]]
        rings += [[tuple(p[:2]) for p in polygon[0]] for polygon in polygons]
    return [(ring, (min(p[0] for p in ring), min(p[1] for p in ring),
                    max(p[0] for p in ring), max(p[1] for p in ring))) for ring in rings]

def in_europe(point, europe):
    x, y = point
    return any(
        x0 <= x <= x1 and y0 <= y <= y1 and point_in_ring(point, ring)
        for ring, (x0, y0, x1, y1) in europe
    )

def leaves_europe_between_ends(p, q, europe, samples=20):
    """Whether the straight line between two ends inside europe_shape passes outside it."""
    return not all(
        in_europe((p[0] + (q[0] - p[0]) * k / samples, p[1] + (q[1] - p[1]) * k / samples), europe)
        for k in range(1, samples)
    )


# ---------------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------------

def create_projects(investments, map_df, max_build_year=2030):
    """
    Select transmission investments and combine Excel metadata
    with map coordinates.

    Returns
    -------
    AC investments, DC investments (with x0, y0, x1, y1, geometry_source),
    and the investments to be handled by hand (with a reason).
    """


    manual = []

    def to_manual(rows, reason):
        if len(rows):
            manual.append(rows.assign(reason=reason))

    # ------------------------------------------------------------------
    # 1. Transmission elements only
    # ------------------------------------------------------------------

    print(f"\nChecks ({len(investments)} investments in the Excel):")

    mask = investments["Type of Element"].isin(TRANSMISSION_TYPES)

    print_test_result(
        "line or cable (not a substation etc.)",
        mask,
        investments,
        "dropped",
        why="other element types",
        )

    trans = investments.loc[mask].copy()

    # ------------------------------------------------------------------
    # 2. Investment ID must exist
    # ------------------------------------------------------------------

    mask = trans["Investment number"].notna()

    print_test_result(
        "investment number given",
        mask,
        trans,
        "manual",
        )

    to_manual(trans.loc[~mask], "no investment number")
    trans = trans.loc[mask].copy()
    trans["Investment number"] = trans["Investment number"].astype(int)

    # ------------------------------------------------------------------
    # 3. Commissioning year must be plausible
    # ------------------------------------------------------------------

    commissioning_dates = pd.to_datetime(
        trans["Commissioning Year"],
        format="%m-%Y",
        errors="coerce",
        )
    year = commissioning_dates.dt.year

    mask = year.between(*PLAUSIBLE_YEARS)

    print_test_result(
        f"commissioning year readable, {PLAUSIBLE_YEARS[0]}-{PLAUSIBLE_YEARS[1]}",
        mask,
        trans,
        "manual",
        detail="Commissioning Year",
        )

    to_manual(
        trans.loc[~mask],
        "commissioning year not readable (check it; add by hand if built by the max year)",
        )
    trans = trans.loc[mask].copy()
    year = year.loc[mask]

    # ------------------------------------------------------------------
    # 4. Commissioning year
    #
    # We introduce this check because the further away the projects
    # are, the more uncertain the actual project geometry is, and thus
    # it is not easy to create a line project for this.
    # ------------------------------------------------------------------

    mask = year <= max_build_year

    print_test_result(
        f"commissioned by {max_build_year}",
        mask,
        trans,
        "dropped",
        why="later",
        )

    trans = trans.loc[mask].copy()

    # ------------------------------------------------------------------
    # 5. Route length. A missing or zero length is filled by PyPSA-Eur
    #    from the end points (fill_length_from_geometry).
    # ------------------------------------------------------------------

    length = trans["Total route length (km)"]
    missing_length = length.isna() | length.le(0)
    print(f"  {'route length given':<44} {int((~missing_length).sum()):>4} pass, {int(missing_length.sum()):>3} "
          "kept (PyPSA-Eur takes the length from the end points)")
    trans.loc[missing_length, "Total route length (km)"] = float("nan")

    # ------------------------------------------------------------------
    # 5b. Substations not decided yet (TBD, ...): handled by hand
    # ------------------------------------------------------------------

    placeholder = (
        trans["Substation From"].astype(str).str.contains(PLACEHOLDER_NAMES)
        | trans["Substation To"].astype(str).str.contains(PLACEHOLDER_NAMES)
    )
    mask = ~placeholder

    trans["substations"] = trans["Substation From"].astype(str) + " -> " + trans["Substation To"].astype(str)
    print_test_result(
        "substations decided (not TBD)",
        mask,
        trans,
        "manual",
        detail="substations",
        )

    to_manual(trans.loc[~mask].drop(columns="substations"), "substation not decided yet (TBD; description or online)")
    trans = trans.loc[mask].drop(columns="substations").copy()

    # ------------------------------------------------------------------
    # 6. Map features: all features of each investment
    # ------------------------------------------------------------------

    features = map_df.dropna(subset=["investmentId"]).copy()
    features["investmentId"] = features["investmentId"].astype(int)
    features_of = features.groupby("investmentId")

    n_features = features_of.size()

    mask = trans["Investment number"].isin(n_features.index)

    print_test_result(
        "on the TYNDP project map",
        mask,
        trans,
        "manual",
        )

    to_manual(trans.loc[~mask], "not on the project map (route from the TYNDP project page)")
    trans = trans.loc[mask].copy()

    # ------------------------------------------------------------------
    # 7. Geometry from all features
    # ------------------------------------------------------------------

    geometry = {
        number: investment_geometry(list(features_of.get_group(number)["geometry"]))
        for number in trans["Investment number"]
    }

    trans["geometry_types"] = trans["Investment number"].map(
        lambda n: ", ".join(sorted(set(features_of.get_group(n)["geometry_type"].dropna())))
        )
    trans["coordinates"] = trans["Investment number"].map(
        lambda n: json.dumps(list(features_of.get_group(n)["coordinates"]))
        )
    trans["geometry_source"] = trans["Investment number"].map(lambda n: geometry[n][1])

    mask = trans["Investment number"].map(lambda n: geometry[n][0] is not None)

    print_test_result(
        "drawn as a line or corridor",
        mask,
        trans,
        "manual",
        detail="geometry_types",
        )

    failed = trans.loc[~mask]
    for reason, rows in failed.groupby("geometry_source"):
        to_manual(rows.drop(columns="geometry_source"), reason)
    trans = trans.loc[mask].copy()

    sources = trans["geometry_source"].str.replace(r"\d+ ", "n ", regex=True).value_counts()
    print("\nGeometry: " + ", ".join(f"{n} {source}" for source, n in sources.items())
          + " (corridor: its two farthest points)")

    if interactive():
        print(
            "\nQuestions come in three rounds (answers are saved in other/*_choices.json,\n"
            "a rerun only asks what is new):\n"
            "  1. Segments: an investment drawn as separate pieces -> one line per piece or one line?\n"
            "  2. Offshore hubs: lines between DE, DK, NL, UK, BE or out to sea -> normal or hub project?\n"
            "     Hub projects are then left out of round 3.\n"
            f"  3. Substations: each line end is matched to the substation named in the Excel\n"
            f"     (OpenInfraMap, within {SNAP_RADIUS_KM} km of the drawn end). Clear matches are taken\n"
            "     automatically; only unclear ones are asked. Lines to zones outside Europe: only\n"
            "     their European end. 'x' puts an investment that is not one simple line (e.g.\n"
            "     two lines in a Y) into manual_projects.csv."
        )

    # ------------------------------------------------------------------
    # 8. Lines of each investment: several segments -> one line per
    #    segment or one line (asked once per investment)
    # ------------------------------------------------------------------

    segment_choices = load_choices(SEGMENT_CHOICES)
    lines_of = {}
    SEGMENT_PROGRESS.drop(list(SEGMENT_PROGRESS.pending))
    SEGMENT_PROGRESS.pending = {
        str(number) for number in trans["Investment number"]
        if len(geometry[number][0]) > 1 and str(number) not in segment_choices
    }

    for _, row in trans.iterrows():
        number = row["Investment number"]
        segments = geometry[number][0]
        if len(segments) > 1 and decide_segments(row, segments, segment_choices) == "split":
            lines_of[number] = [
                {"start": seg[0], "end": seg[-1], "km": line_length_km(seg)} for seg in segments
            ]
        else:
            p, q = (segments[0][0], segments[0][-1]) if len(segments) == 1 else outer_ends(segments)
            lines_of[number] = [{"start": p, "end": q, "km": sum(line_length_km(s) for s in segments)}]

    # ------------------------------------------------------------------
    # 9. What each line is (before the substations, so that nothing is
    #    asked that is not used):
    #    - "non_european": an end outside PyPSA-Eur's area -> stage A
    #    - "hub": offshore hub project (asked) -> manual_xb_connections.csv
    #    - "normal": for PyPSA-Eur
    # ------------------------------------------------------------------

    zones = load_zones()
    europe = load_europe_shape()
    hub_choices = load_choices(HUB_CHOICES)
    hubs_not_asked, within_one_zone, crossing = [], [], []
    hub_questions = []  # (row, line, key, points, zones of the ends), asked below

    for _, row in trans.iterrows():
        number = row["Investment number"]
        lines = lines_of[number]
        for i, line in enumerate(lines, start=1):
            line["name"] = f"{row['Investment Name']} (segment {i})" if len(lines) > 1 else row["Investment Name"]
            points = [line["start"], line["end"]]
            inside = [in_europe(p, europe) for p in points] if europe is not None else [True, True]
            line["inside"] = inside

            if not all(inside):
                z = [nearest_zone(p, zones) if zones else None for p in points]
                line["zones"] = z
                if not any(inside) and z[0] is not None and z[0] == z[1]:
                    line["kind"] = "drop"
                    within_one_zone.append(f"{line['name']} ({z[0]})")
                else:
                    line["kind"] = "non_european"
                continue

            z = [zone_of(p, zones) for p in points] if zones else [None, None]
            line["zones"] = z
            line["kind"] = "normal"
            if europe is not None and leaves_europe_between_ends(points[0], points[1], europe):
                crossing.append(f"project {int(row[PROJECT_COLUMN])}, investment {number}: {line['name']}")

            # Offshore hub? Only lines between two of HUB_COUNTRIES, or from one of them out to sea
            countries = [zone[:2] if zone else None for zone in z]
            if zones is None or not (
                any(c in HUB_COUNTRIES for c in countries)
                and all(c in HUB_COUNTRIES or c is None for c in countries)
                and (countries[0] != countries[1] or None in countries)
            ):
                continue
            key = f"{number}|{line['name']}"
            if key in hub_choices:
                if hub_choices[key] != "none":
                    line["kind"] = "hub"
            elif interactive():
                hub_questions.append((row, line, key, points, z))
            else:
                hubs_not_asked.append(f"[{number}] {line['name']}")

    if hub_questions:
        print(f"\n--- Round 2: offshore hubs (normal or hub project?), {len(hub_questions)} question{'s' if len(hub_questions) != 1 else ''} ---")
    hub_progress = Progress(q[2] for q in hub_questions)
    for row, line, key, points, z in hub_questions:
        answer = ask_hub(row, points, z, [hub_of(p, zones) for p in points], zones,
                         tag=hub_progress.next(key))
        hub_choices[key] = answer
        save_choices(HUB_CHOICES, hub_choices)
        if answer != "none":
            line["kind"] = "hub"

    if within_one_zone:
        print(f"Dropped, within one zone outside Europe (one representative bus): {'; '.join(within_one_zone)}")
    if crossing:
        print(f"Warning: {len(crossing)} lines pass outside europe_shape between their ends; PyPSA-Eur will drop them:")
        print("  " + "\n  ".join(crossing))
    if hubs_not_asked:
        print("Not asked whether these are offshore hub projects (no terminal), taken as normal:")
        print("  " + "\n  ".join(hubs_not_asked))

    # ------------------------------------------------------------------
    # 10. Line ends at the substations named in the Excel: all ends of
    #     normal lines, only the European end of lines to zones outside
    #     Europe (stage A uses the representative bus there), none of
    #     offshore hub projects
    # ------------------------------------------------------------------

    def ends_to_match(line):
        if line["kind"] == "normal":
            return [line["start"], line["end"]]
        if line["kind"] == "non_european":
            return [p for p, ins in zip((line["start"], line["end"]), line["inside"]) if ins]
        return []

    database = SubstationDatabase(SUBSTATION_CACHE)
    all_ends = list({p for lines in lines_of.values() for line in lines for p in ends_to_match(line)})
    try:
        database.download(all_ends, SNAP_RADIUS_KM)
    except Exception as exc:  # e.g. no internet: work with what is cached
        print(f"Could not download OpenInfraMap substations ({exc}); using the cache only.")

    substation_choices = load_choices(SUBSTATION_CHOICES)
    by_hand = []

    def match_substations(row, lines_of):
        number = row["Investment number"]
        line_kv = pd.to_numeric(row["Nominal voltage (kV) "], errors="coerce")
        args = dict(
            from_name=row["Substation From"], to_name=row["Substation To"], database=database,
            choices=substation_choices, line_kv=line_kv if pd.notna(line_kv) else None,
            description=row["Description of the investment"], title=heading(row),
        )
        normal = [line for line in lines_of[number] if line["kind"] == "normal"]
        results = []
        if normal:
            results.append(snap_to_substations(number, row["Investment Name"], normal, **args))
        for line in lines_of[number]:
            if line["kind"] == "non_european" and any(line["inside"]) and "by_hand" not in results:
                results.append(snap_to_substations(number, row["Investment Name"], [line],
                                                   only_ends=ends_to_match(line), **args))
        return "by_hand" in results

    # Count the questions first (on a copy, without asking or counting matches)
    global COUNT_ONLY
    if interactive():
        saved = (dict(SUBSTATION_COUNT), list(LOOK_UP_LATER), list(NOT_ASKED))
        COUNT_ONLY = []
        copy_of_lines = copy.deepcopy(lines_of)
        for _, row in trans.iterrows():
            match_substations(row, copy_of_lines)
        SUBSTATION_PROGRESS.pending = set(COUNT_ONLY)
        COUNT_ONLY = None
        SUBSTATION_COUNT.clear()
        SUBSTATION_COUNT.update(saved[0])
        LOOK_UP_LATER[:] = saved[1]
        NOT_ASKED[:] = saved[2]
        print(f"\n--- Round 3: substations (only unclear matches are asked), "
              f"{len(SUBSTATION_PROGRESS)} question{'s' if len(SUBSTATION_PROGRESS) != 1 else ''} ---")

    for _, row in trans.iterrows():
        number = row["Investment number"]
        if match_substations(row, lines_of):
            by_hand.append(number)
            # the other end of this investment is not asked any more
            SUBSTATION_PROGRESS.drop([k for k in SUBSTATION_PROGRESS.pending if k.startswith(f"{number}|")])

    # Investments you marked with 'x': handled by hand
    to_manual(trans.loc[trans["Investment number"].isin(by_hand)],
              "marked by you: several lines or unclear route (add by hand)")
    trans = trans.loc[~trans["Investment number"].isin(by_hand)].copy()

    # ------------------------------------------------------------------
    # 11. One row per line; the route length is split by segment length
    # ------------------------------------------------------------------

    rows = []
    for _, row in trans.iterrows():
        lines = lines_of[row["Investment number"]]
        total_km = sum(line["km"] for line in lines)
        for i, line in enumerate(lines, start=1):
            if line["kind"] == "drop":
                continue
            new = row.copy()
            new["kind"] = line["kind"]
            if len(lines) > 1:
                new["Investment Name"] = line["name"]
                share = line["km"] / total_km if total_km > 0 else 1 / len(lines)
                new["Total route length (km)"] = row["Total route length (km)"] * share
            new["x0"], new["y0"] = line["start"]
            new["x1"], new["y1"] = line["end"]
            new["zone0"], new["zone1"] = line["zones"]
            new["inside0"], new["inside1"] = line["inside"]
            # Bus names: the substation an end was moved to; otherwise the
            # Excel name, except for split segments (their inner ends have none)
            new["bus0_name"] = line.get("start_name") or ("" if len(lines) > 1 else row["Substation From"])
            new["bus1_name"] = line.get("end_name") or ("" if len(lines) > 1 else row["Substation To"])
            new["matched0"] = line.get("start_name", "")
            new["matched1"] = line.get("end_name", "")
            ends = sum(bool(line.get(f"{side}_name")) for side in ("start", "end"))
            new["end_source"] = f"{ends} of 2 ends at named substations"
            rows.append(new)
    trans = pd.DataFrame(rows)

    print(
        f"\nSubstations of the line ends: {SUBSTATION_COUNT['automatic']} matched automatically, "
        f"{SUBSTATION_COUNT['saved answer']} from saved answers, {SUBSTATION_COUNT['asked']} asked"
        + (f", {len(NOT_ASKED)} not asked (no terminal)" if NOT_ASKED else "")
    )
    normal = trans["kind"].eq("normal")
    ends_at = trans.loc[normal, "end_source"].str.extract(r"^(\d)")[0].value_counts().sort_index(ascending=False)
    print("Line ends moved onto the Excel substations: "
          + ", ".join(f"{n} lines with {k} of 2" for k, n in ends_at.items()))
    if NOT_ASKED:
        print(f"  {len(NOT_ASKED)} line ends without a clear match kept as drawn "
              "(not asked: no terminal; run it in a terminal to answer them)")

    # ------------------------------------------------------------------
    # 12. Separate the lines to zones outside Europe and the offshore hub
    #     projects from those for PyPSA-Eur
    # ------------------------------------------------------------------

    rows = []
    for _, r in trans.loc[trans["kind"].eq("non_european")].iterrows():
        capacity = pd.to_numeric(r["Capacity of the investment (MW) "], errors="coerce")
        row = {
            "Investment number": r["Investment number"],
            "project": int(r[PROJECT_COLUMN]),
            "Investment Name": r["Investment Name"],
            "project_status": create_project_status(r),
            "build_year": str(r["Commissioning Year"])[-4:],
            "Technology": r["Technology"],
            "capacity_mw": capacity if capacity > 0 else float("nan"),  # 0 = not given
            "v_nom": pd.to_numeric(r["Nominal voltage (kV) "], errors="coerce"),
            "length": r["Total route length (km)"],
            "Substation From": r["Substation From"],
            "Substation To": r["Substation To"],
        }
        for e in (0, 1):
            row.update({
                f"zone{e}": r[f"zone{e}"],
                f"x{e}": r[f"x{e}"], f"y{e}": r[f"y{e}"],
                f"outside_europe{e}": not r[f"inside{e}"],
                f"osm_substation{e}": r[f"matched{e}"],
            })
        row["url"] = PROJECT_URL.format(int(r[PROJECT_COLUMN]))
        rows.append(row)
    non_european = pd.DataFrame(rows)
    if len(non_european):
        foreign = pd.concat([
            non_european.loc[non_european[f"outside_europe{e}"], f"zone{e}"] for e in (0, 1)
        ]).fillna("?")
        print(f"Projects to zones outside PyPSA-Eur's area: {len(non_european)} ({', '.join(sorted(set(foreign)))})")

    hub_rows = trans.loc[trans["kind"].eq("hub")].copy()
    hub_rows["hub_by"] = "your answer"
    print(f"Offshore hub projects: {len(hub_rows)}")

    trans = trans.loc[trans["kind"].eq("normal")].copy()

    check_project_coordinates(trans)

    # ------------------------------------------------------------------
    # 13. Split AC and DC
    # ------------------------------------------------------------------

    ac_mask = trans["Technology"].eq("AC")
    dc_mask = trans["Technology"].eq("DC")

    other = trans.loc[~(ac_mask | dc_mask)]
    print(f"\n{int(ac_mask.sum())} AC lines, {int(dc_mask.sum())} DC links"
          + (f", {len(other)} neither AC nor DC (-> {MANUAL_FILE.name})" if len(other) else ""))
    to_manual(other, "technology neither AC nor DC")

    manual = pd.concat(manual) if manual else pd.DataFrame(columns=list(investments.columns) + ["reason"])

    return trans.loc[ac_mask].copy(), trans.loc[dc_mask].copy(), manual, hub_rows, non_european

def check_project_coordinates(trans):
    """
    Report suspicious end points: invalid latitudes, ends far apart, and
    ends whose distance does not fit the route length (the route is never
    shorter than the straight line, and rarely more than 3 times longer).
    """

    problems = []

    for _, row in trans.iterrows():

        p, q = (row["x0"], row["y0"]), (row["x1"], row["y1"])
        number = row["Investment number"]

        for name, lat in (("y0", p[1]), ("y1", q[1])):
            if not -90 <= lat <= 90:
                problems.append({"investment": number, "reason": f"Invalid latitude {name}={lat}"})

        straight = distance_km(p, q)
        route = row["Total route length (km)"]

        if abs(q[0] - p[0]) > 20 or abs(q[1] - p[1]) > 20:
            problems.append({"investment": number, "reason": "Endpoints geographically far apart"})

        # A corridor's farthest points lie on its edge, beyond the route ends
        elif pd.notna(route) and straight > (
                1.3 * route + 30 if row["geometry_source"] == "corridor" else 1.2 * route + 5):
            problems.append({
                "investment": number,
                "reason": f"ends {straight:.0f} km apart, route only {route:.0f} km",
            })

        elif pd.notna(route) and route > 3 * straight + 20:
            problems.append({
                "investment": number,
                "reason": f"ends only {straight:.0f} km apart, route {route:.0f} km",
            })

        if problems and problems[-1]["investment"] == number:
            problems[-1].update({
                "name": str(row["Investment Name"])[:40],
                "source": row["geometry_source"],
            })

    problems = pd.DataFrame(problems)

    if problems.empty:
        print("\nEnd points: all fit their route length.")
    else:
        print(
            f"\nEnd points: {len(problems)} lines whose ends do not fit the route length "
            "(check them on the TYNDP map):"
        )
        print(problems.to_string(index=False))

    return problems

def create_lines_dataframe(trans):
    """Create new_lines.csv dataframe."""

    lines = pd.DataFrame()

    lines["project_status"] = trans.apply(
        create_project_status,
        axis=1,
    )

    lines["length"] = trans["Total route length (km)"]

    lines["build_year"] = (
        trans["Commissioning Year"]
        .astype(str)
        .str.extract(r"(\d{4})")[0]
        .astype("Int64")
    )

    lines["underground"] = False

    lines["v_nom"] = trans["Nominal voltage (kV) "]

    lines["tags"] = trans.apply(create_project_tags, axis=1)

    lines["x0"] = trans["x0"]
    lines["y0"] = trans["y0"]
    lines["x1"] = trans["x1"]
    lines["y1"] = trans["y1"]

    lines["bus0"] = trans["bus0_name"]
    lines["bus1"] = trans["bus1_name"]

    # Not in the TYNDP data: left empty, PyPSA-Eur then takes 2 circuits
    # (build_transmission_projects.py needs the column)
    lines["num_parallel"] = float("nan")

    # TYNDP2024 project ID

    line_names = make_unique(trans["Investment Name"].values)

    lines.index = line_names

    lines.index.name = None

    return lines

def create_links_dataframe(trans):
    """Create new_links.csv dataframe."""

    links = pd.DataFrame()

    links["project_status"] = trans.apply(
        create_project_status,
        axis=1,
    )

    links["length"] = trans["Total route length (km)"]

    links["build_year"] = (
        trans["Commissioning Year"]
        .astype(str)
        .str.extract(r"(\d{4})")[0]
        .astype("Int64")
    )

    links["underground"] = False

    links["p_nom"] = trans["Capacity of the investment (MW) "]

    links["tags"] = trans.apply(create_project_tags, axis=1)

    links["x0"] = trans["x0"]
    links["y0"] = trans["y0"]
    links["x1"] = trans["x1"]
    links["y1"] = trans["y1"]

    links["bus0"] = trans["bus0_name"]
    links["bus1"] = trans["bus1_name"]

    # TYNDP2024 project ID
    link_names = make_unique(trans["Investment Name"].values)

    links.index = link_names

    links.index.name = None

    return links

def save_projects(lines, links, manual, hub_rows, non_european, output_dir):
    """Save new_lines.csv, new_links.csv, other/manual_projects.csv and other/offshore_hub_projects.csv."""

    output_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    lines_file = output_dir / "new_lines.csv"
    links_file = output_dir / "new_links.csv"

    lines.to_csv(
        lines_file,
        index=True,
    )

    links.to_csv(
        links_file,
        index=True,
    )

    MANUAL_FILE.parent.mkdir(parents=True, exist_ok=True)
    first = ["reason", "Investment number", "Investment Name", PROJECT_COLUMN, "Commissioning Year"]
    manual = manual[[c for c in first if c in manual] + [c for c in manual.columns if c not in first]]
    manual.to_csv(MANUAL_FILE, index=False)

    if len(hub_rows):
        hub_rows = hub_rows.assign(project_status=hub_rows.apply(create_project_status, axis=1))
        hub_rows["build_year"] = hub_rows["Commissioning Year"].astype(str).str.extract(r"(\d{4})")[0]
        columns = [
            "zone0", "zone1", "Investment number", "Investment Name", PROJECT_COLUMN, "project_status",
            "build_year", "Technology", "Capacity of the investment (MW) ", "Nominal voltage (kV) ",
            "Substation From", "Substation To", "bus0_name", "bus1_name", "x0", "y0", "x1", "y1",
            "hub_by", "geometry_source", "end_source",
        ]
        hub_rows[[c for c in columns if c in hub_rows]].to_csv(HUB_FILE, index=False)
        report_hub_projects(hub_rows)
    elif HUB_FILE.exists():
        HUB_FILE.unlink()

    if len(non_european):
        non_european.to_csv(NON_EUROPEAN_FILE, index=False)
    elif NON_EUROPEAN_FILE.exists():
        NON_EUROPEAN_FILE.unlink()

    print("\nWritten:")
    print(f"  {lines_file}: {len(lines)} lines")
    print(f"  {links_file}: {len(links)} links")
    if len(hub_rows):
        print(f"  {HUB_FILE}: {len(hub_rows)} offshore hub projects (add them to {MANUAL_XB_FILE.name})")
    if len(non_european):
        print(f"  {NON_EUROPEAN_FILE}: {len(non_european)} projects to zones outside Europe "
              "(for stage A, via reproduce_pypsa_eur_network.py)")

    if LOOK_UP_LATER:
        later = pd.DataFrame(LOOK_UP_LATER).drop_duplicates("key")
        parts = later["key"].str.split("|", n=2, expand=True)
        later.insert(0, "Investment number", parts[0])
        later.insert(1, "end", parts[1])
        later = later.rename(columns={"name": "substation in the Excel"}).drop(columns="key")
        later.to_csv(ENDS_TO_LOOK_UP, index=False)
        print(f"  {ENDS_TO_LOOK_UP}: {len(later)} line ends to look up "
              "(map end kept for now; answer them with REASK_LATER = True)")
    elif ENDS_TO_LOOK_UP.exists():
        ENDS_TO_LOOK_UP.unlink()

    print(f"  {MANUAL_FILE}: {len(manual)} investments to add by hand")
    for reason, n in manual["reason"].value_counts().items():
        print(f"      {n:>3}  {reason}")

def create_project_tags(row):
    """
    Create PyPSA-Eur-style tags for a TYNDP 2024 investment: link to the
    project page, project and investment number, and how the end points
    were found.
    """

    project_number = int(row[PROJECT_COLUMN])

    return (
        f'"""url""=>""https://tyndp2024.entsoe.eu/projects-map/'
        f'transmission/{project_number}"", '
        f'""tyndp2024_project_id""=>""{project_number}"", '
        f'""tyndp2024_invest_id""=>""{int(row["Investment number"])}"", '
        f'""geometry_source""=>""{row["geometry_source"]}"", '
        f'""end_source""=>""{row["end_source"]}"""'
    )

def create_project_status(row):
    """
    Convert the TYNDP 2024 numeric Status ID into the corresponding
    PyPSA-Eur project status string.

    TYNDP 2024 Status ID:
        1 Under Consideration, 2 In Planning but not permitting,
        3 In permitting, 4 Under Construction, 5 Commissioned, 6 Completed

    PyPSA-Eur only accepts the following status:
    - under_construction
    - in_permitting
    - confirmed
    - planned_not_yet_permitted
    - under_consideration
    Which of them are built is set in the config (transmission_projects:
    status). See
    https://pypsa-eur.readthedocs.io/en/latest/configuration/#transmission_projects_cf
    """

    status_column = next(
        col for col in row.index
        if col.startswith("Status ID")
    )

    status_id = row[status_column]

    status_map = {
        1: "under_consideration",
        2: "planned_not_yet_permitted",
        3: "in_permitting",
        4: "under_construction",
        5: "under_construction", # It seems to come closest semantically even though it is already built.
        6: "under_construction", # It seems to come closest semantically even though it is already operational.
    }

    return status_map.get(status_id)

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def check_required_files():
    """
    Stop before anything is asked if a file is missing without which the
    run would be silently wrong (projects to zones outside Europe would go to
    PyPSA-Eur, which drops them, and an earlier non_european_projects.csv
    would be deleted).
    """
    missing = []
    if not EUROPE_SHAPE_FILE.exists():
        missing.append(
            f"  {EUROPE_SHAPE_FILE} (PyPSA-Eur's area). Build it with PyPSA-Eur, from the pypsa-eur folder:\n"
            f"    pixi run snakemake {EUROPE_SHAPE_FILE.as_posix()} --configfile config/my_config.yaml --cores all"
        )
    if not BIDDING_ZONES_FILE.exists():
        missing.append(
            f"  {BIDDING_ZONES_FILE} (bidding zones of virtualpowerline). Build it in virtualpowerline with\n"
            "    uv run python scripts/build_bidding_zones.py"
        )
    if missing:
        raise SystemExit(
            "\nMissing input, nothing was done:\n" + "\n".join(missing)
            + "\n(Run this script from the pypsa-eur folder.)"
        )

def main():

    print("\n" + "=" * 70)
    print("  TYNDP 2024 → PyPSA-Eur Transmission Projects")
    print("=" * 70)

    check_required_files()

    while True:
        try:
            max_build_year = int(
                input(
                    "\nEnter maximum commissioning year "
                    "(e.g. 2030): "
                )
            )

            if max_build_year < 2000:
                print("Please enter a valid year (>= 2000).")
                continue

            break

        except ValueError:
            print("Please enter the year as a number, e.g. 2030.")

    print(
        f"\n→ Selecting transmission projects commissioned "
        f"by {max_build_year}."
    )

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    print()

    investments = read_investments(EXCEL_FILE)

    map_data = load_map()

    map_df = create_map_dataframe(map_data)

    trans_lines, trans_links, manual, hub_rows, non_european = create_projects(investments, map_df, max_build_year)

    # --------------------------------------------------------------
    # Convert to PyPSA-Eur format
    # --------------------------------------------------------------

    lines = create_lines_dataframe(trans_lines)

    links = create_links_dataframe(trans_links)

    # --------------------------------------------------------------
    # Save
    # --------------------------------------------------------------

    save_projects(
        lines,
        links,
        manual,
        hub_rows,
        non_european,
        OUTPUT_DIR,
    )


if __name__ == "__main__":
    main()
