"""
Scrape the NEP 2037/2045 (2025) digital project library.

Source:
https://www.netzentwicklungsplan.de/projektbibliothek/projektbibliothek-archiv-NEP-37-45-25-2E

Outputs:
    data/transmission_projects/netzentwicklungsplan_2025/nep_2025_projects.csv
    data/transmission_projects/netzentwicklungsplan_2025/nep_2025_measures.csv
    data/transmission_projects/netzentwicklungsplan_2025/nep_2025_raw.json
    data/transmission_projects/netzentwicklungsplan_2025/nep_2025/html/*.html
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse
import json

import webbrowser
import pandas as pd
import geopandas as gpd
import requests
from bs4 import BeautifulSoup

BASE_URL = "https://www.netzentwicklungsplan.de"

PROJECT_LIBRARY_URL = "https://www.netzentwicklungsplan.de/projektbibliothek"

OUTPUT_DIR = Path("data/transmission_projects/netzentwicklungsplan_2025")

BUS_COORDINATES_FILE = OUTPUT_DIR / "other" / "bus_coordinates.json"

HTML_DIR = OUTPUT_DIR / "html"

REQUEST_DELAY = 0.3

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 "
        "(Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 "
        "(KHTML, like Gecko) "
        "Chrome/140 Safari/537.36"
    )
}

OIM_SUBSTATIONS_FILE = Path(__file__) / "other" /"german_substations.geojson"

if not OIM_SUBSTATIONS_FILE.exists():
    raise FileNotFoundError(
        f"OIM substation database not found: "
        f"{OIM_SUBSTATIONS_FILE}"
    )

oim_substations = gpd.read_file(OIM_SUBSTATIONS_FILE)

print(
    f"Loaded {len(oim_substations)} OIM substations "
    f"from {OIM_SUBSTATIONS_FILE}"
)

# ============================================================
# HTTP
# ============================================================

session = requests.Session()
session.headers.update(HEADERS)

def get(url: str) -> requests.Response:
    """Download a page with a small delay."""

    time.sleep(REQUEST_DELAY)

    response = session.get(url, timeout=30)
    response.raise_for_status()

    return response

# ============================================================
# Helpers
# ============================================================

def clean_text(value) -> str:
    """Normalize whitespace."""

    if value is None:
        return ""

    return re.sub(r"\s+", " ", str(value)).strip()

def absolute_url(url: str) -> str:
    return urljoin(BASE_URL, url)

def extract_project_id(text: str) -> str | None:
    """
    Extract project IDs such as:

        P707
        P714
        P50Hertz-P360

    """

    match = re.search(
        r"\bP(?:[0-9]+|[A-Za-z0-9]+-[A-Za-z0-9]+)\b",
        text
    )

    return match.group(0) if match else None

def safe_filename(value: str) -> str:
    """
    Make a string safe to use as a Windows filename.
    """
    value = str(value)

    invalid_chars = '<>:"/\\|?*'

    for char in invalid_chars:
        value = value.replace(char, "_")

    return value.strip().rstrip(".")

def split_line_measures(measures: list[dict]) -> list[dict]:

    split_measures = []

    for measure in measures:

        measure_name = measure.get("measure_name", "")

        parts = [
            part.strip()
            for part in measure_name.split(" - ")
            if part.strip()
        ]

        if len(parts) <= 2:
            split_measures.append(measure)
            continue

        for i in range(len(parts) - 1):
            new_measure = measure.copy()

            # new_measure["measure_id"] = (
            #     f"{measure['measure_id']}-{i + 1}"
            # )

            new_measure["measure_name"] = (
                f"{parts[i]} - {parts[i + 1]}"
            )

            new_measure["start_name"] = parts[i]

            new_measure["end_name"] = parts[i + 1]

            split_measures.append(new_measure)

    return split_measures

def extract_build_year(value):
    """Extract the earliest commissioning year as an integer."""
    if value is None:
        return None

    match = re.search(r"\b(20\d{2})\b", str(value))

    return int(match.group(1)) if match else None

def calculate_length_km(x0, y0, x1, y1):
    """
    Calculate the great-circle distance between two WGS84
    coordinates (longitude, latitude), in kilometres.
    """
    if any(v is None for v in (x0, y0, x1, y1)):
        return None

    import math

    lon0, lat0, lon1, lat1 = map(
        math.radians,
        (float(x0), float(y0), float(x1), float(y1)),
    )

    dlon = lon1 - lon0
    dlat = lat1 - lat0

    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat0)
        * math.cos(lat1)
        * math.sin(dlon / 2) ** 2
    )

    # Protect against floating-point rounding errors
    a = min(1.0, max(0.0, a))

    return 6371.0088 * 2 * math.asin(math.sqrt(a))

def normalize_name(name):
    """Normalize connection names for use in an index."""
    if pd.isna(name):
        return "unknown"

    name = str(name).strip()
    name = (
        name.replace("ä", "ae")
        .replace("ö", "oe")
        .replace("ü", "ue")
        .replace("Ä", "Ae")
        .replace("Ö", "Oe")
        .replace("Ü", "Ue")
        .replace("ß", "ss")
    )
    return re.sub(r"[^A-Za-z0-9]+", "", name)

def extract_project_uuid(url):
    return urlparse(url).path.rstrip("/").split("/")[-1]

def create_identifiers(df, measures_df, projects_df, bus_coordinates):
    df = df.copy()
    measures = measures_df.copy()
    projects = projects_df.copy()

    # Extract project URL and measure ID from tags.
    tags = df["tags"].str.rsplit("|", n=1, expand=True)

    df["_project_uuid"] = tags[0].str.strip().map(extract_project_uuid)
    df["_measure_id"] = tags[1].str.strip()

    projects["_project_uuid"] = projects["project_url"].map(
        extract_project_uuid
    )

    project_map = (
        projects[["_project_uuid", "project_id"]]
        .drop_duplicates()
        .set_index("_project_uuid")["project_id"]
    )

    df["_project_id"] = df["_project_uuid"].map(project_map)

    if df["_project_id"].isna().any():
        raise ValueError(
            "Some project URLs in tags could not be matched to projects_df."
        )

    # Prepare measure identifiers.
    measures["_project_id"] = measures["project_id"].astype(str)
    measures["_measure_id"] = measures["measure_id"].astype(str)

    # Preserve order for repeated measures within the same project.
    df["_occurrence"] = df.groupby(
        ["_project_id", "_measure_id"]
    ).cumcount()

    measures["_occurrence"] = measures.groupby(
        ["_project_id", "_measure_id"]
    ).cumcount()

    # Match using project ID, measure ID, and occurrence.
    df = df.merge(
        measures[
            [
                "_project_id",
                "_measure_id",
                "_occurrence",
                "start_name",
                "end_name",
            ]
        ],
        on=["_project_id", "_measure_id", "_occurrence"],
        how="left",
        validate="one_to_one",
        sort=False,
    )

    if df[["start_name", "end_name"]].isna().any().any():
        for i, df_i in df.iterrows():
            start_bus_coords = list(df_i[["x0", "y0"]].values)
            start_bus = next((k for k, v in bus_coordinates.items() if v == start_bus_coords),None)
            df.loc[(i,"start_name")] = start_bus

            end_bus_coords = list(df_i[["x1", "y1"]].values)
            end_bus = next((k for k, v in bus_coordinates.items() if v == end_bus_coords),None)
            df.loc[(i,"end_name")] = end_bus

        unmatched = df.loc[
            df[["start_name", "end_name"]].isna().any(axis=1),
            ["tags", "_project_id", "_measure_id"],
        ]
        if not unmatched.empty:
            raise ValueError(
                f"Could not match all measures to endpoints:\n{unmatched}"
            )

    # Build meaningful indices.
    identifiers = df.apply(
        lambda row: (
            f"{row['_measure_id']}_"
            f"{normalize_name(row['start_name'])}_"
            f"{normalize_name(row['end_name'])}"
        ),
        axis=1,
    )

    if identifiers.duplicated().any():
        raise ValueError(
            f"Duplicate identifiers found:\n"
            f"{identifiers[identifiers.duplicated(keep=False)]}"
        )

    df.index = pd.Index(identifiers, name="project_id")

    return df.drop(
        columns=[
            "_project_uuid",
            "_project_id",
            "_measure_id",
            "_occurrence",
            "start_name",
            "end_name",
        ]
    )

# ============================================================
# Archive pages
# ============================================================

def parse_project_library_page(
    html: str,
    # url: str,
    ) -> list[dict]:

    soup = BeautifulSoup(html, "html.parser")

    projects = []

    # Each project is represented by a project container.
    project_containers = soup.select(
        "div.project-library__project"
    )

    print(
        f"    project containers found: "
        f"{len(project_containers)}"
    )

    for container in project_containers:

        # ----------------------------------------------------
        # Project ID
        # ----------------------------------------------------

        number = container.select_one(
            ".project-library__project__number"
        )

        if number is None:
            continue

        project_id = clean_text(
            number.get_text(" ", strip=True)
        )

        # ----------------------------------------------------
        # Project name
        # ----------------------------------------------------

        title = container.select_one(
            ".project-library__project-label"
        )

        project_name = (
            clean_text(
                title.get_text(" ", strip=True)
            )
            if title
            else ""
        )

        # ----------------------------------------------------
        # Status
        # ----------------------------------------------------

        status_element = container.select_one(
            ".pmd-project__network-type"
        )

        status = (
            clean_text(
                status_element.get_text(
                    " ",
                    strip=True,
                )
            )
            if status_element
            else None
        )

        # ----------------------------------------------------
        # Project URL
        # ----------------------------------------------------

        project_link = container.select_one(
            "a.project-library__project__link"
        )

        if project_link is None:
            continue

        project_url = absolute_url(
            project_link.get("href")
        )

        # ----------------------------------------------------
        # PDF
        # ----------------------------------------------------

        pdf_link = container.select_one(
            "a.print__link--pdf"
        )

        pdf_url = (
            absolute_url(
                pdf_link.get("href")
            )
            if pdf_link
            else None
        )

        # ----------------------------------------------------
        # Measures
        # ----------------------------------------------------

        measures = []

        for measure in container.select(
            "article.project-library__measure-teaser"
        ):

            measure_id_element = measure.select_one(
                ".project-library__measure__assembled-name"
            )

            measure_type_element = measure.select_one(
                ".project-library__measure__type"
            )

            measure_title_element = measure.select_one(
                ".project-library__measure__title"
            )

            measure_nova_element = measure.select_one(
                ".project-library__measure__nova"
            )

            state_elements = measure.select(
                ".pmd-measure__state"
            )

            measure_id = (
                clean_text(
                    measure_id_element.get_text(
                        " ",
                        strip=True,
                    )
                )
                if measure_id_element
                else None
            )

            measure_type = (
                clean_text(
                    measure_type_element.get_text(
                        " ",
                        strip=True,
                    )
                )
                if measure_type_element
                else None
            )

            measure_name = (
                clean_text(
                    measure_title_element.get_text(
                        " ",
                        strip=True,
                    )
                )
                if measure_title_element
                else None
            )

            nova_category = (
                clean_text(
                    measure_nova_element.get_text(
                        " ",
                        strip=True,
                    )
                )
                if measure_nova_element
                else None
            )

            states = [
                clean_text(
                    state.get_text(
                        " ",
                        strip=True,
                    )
                )
                for state in state_elements
            ]
            

            measures.append(
                {
                    "project_id": project_id,
                    "measure_id": measure_id,
                    "measure_name": measure_name,
                    "measure_type": measure_type,
                    "states": states,
                    "nova_category": nova_category,

                }
            )

        # ----------------------------------------------------
        # Project record
        # ----------------------------------------------------

        projects.append(
            {
                "project_id": project_id,
                "project_name": project_name,
                "status": status,
                "project_url": project_url,
                "pdf_url": pdf_url,
                "measures": measures,
            }
        )

    return projects

def scrape_project_library():
    """
    Scrape all pages of the CURRENT NEP project library.

    The project library uses:
        /projektbibliothek
        /projektbibliothek?page=1
        /projektbibliothek?page=2
        ...

    We stop when a page contains no new projects.
    """

    all_projects = []
    seen_project_ids = set()

    page = 0

    while True:
        if page == 0:
            url = PROJECT_LIBRARY_URL
        else:
            url = f"{PROJECT_LIBRARY_URL}?page={page}"

        print(f"\nProject library page {page}: {url}")

        response = get(url)
        html = response.text

        projects = parse_project_library_page(
            html,
            # url
            )

        print(f"    found={len(projects)} projects")

        if not projects:
            print("    No projects found -> stopping.")
            break

        new_projects = 0

        for project in projects:
            project_id = project["project_id"]

            if project_id not in seen_project_ids:
                seen_project_ids.add(project_id)

                Leitung_measures = [
                    measure
                    for measure in project["measures"]
                    if measure["measure_type"] == "Leitung"
                ]

                if not Leitung_measures:
                    continue

                project["measures"] = Leitung_measures

                all_projects.append(project)
                new_projects += 1

        print(f"    lines={new_projects}, total={len(all_projects)}")

        # Safety condition:
        # if a page contains only projects we've already seen,
        # we've reached the end.
        if new_projects == 0:
            print("    No new projects -> stopping.")
            break

        page += 1

    return all_projects

# ============================================================
# Project detail pages
# ============================================================

def parse_project_detail(html: str, project: dict):

    soup = BeautifulSoup(html, "html.parser")

    project_id = project["project_id"]

    # ============================================================
    # PROJECT LEVEL
    # ============================================================

    project_data = {
        "project_id": project_id,
        "project_name": None,
        "project_url": project["project_url"],
        "pdf_url": project.get("pdf_url"),

        "date": None,

        "network_type": None,
        "location": None,
        "technology": None,

        "description": None,

    }

    # ------------------------------------------------------------
    # Project title
    # ------------------------------------------------------------

    h1 = soup.find("h1")

    if h1:
        project_data["project_name"] = clean_text(
            h1.get_text(" ", strip=True)
        )

    # ------------------------------------------------------------
    # Date
    # ------------------------------------------------------------

    # Usually the date appears near the project title.
    # We will refine this once we've seen several pages.
    text = soup.get_text("\n", strip=True)

    date_match = re.search(
        r"\b\d{2}\.\d{2}\.\d{4}\b",
        text,
    )

    if date_match:
        project_data["date"] = date_match.group(0)

    # ------------------------------------------------------------
    # Basisdaten
    # ------------------------------------------------------------

    # The project page has the values:
    #
    # Zubaunetz
    # Onshore
    # AC
    #
    # We extract the three basis-data values from the project
    # base-data section.

    # Extract project base data: network status, location, technology
    basis = soup.select_one(".pmd-project__base-data")

    if basis:
        network_type = basis.select_one(".pmd-project__network-type")
        location = basis.select_one(".field--name-field-project-type")
        technology = basis.select_one(".field--name-field-current-type")

        if network_type:
            project_data["network_type"] = clean_text(
                network_type.get_text(" ", strip=True)
            )

        if location:
            project_data["location"] = clean_text(
                location.get_text(" ", strip=True)
            )

        if technology:
            project_data["technology"] = clean_text(
                technology.get_text(" ", strip=True)
            )


    # ------------------------------------------------------------
    # Project description
    # ------------------------------------------------------------

    description_heading = soup.find(
        lambda tag:
        tag.name in ["h2", "h3"]
        and clean_text(tag.get_text(" ", strip=True))
        == "Projektbeschreibung"
    )

    if description_heading:

        parts = []

        for element in description_heading.find_all_next():

            if element.name in ["h2", "h3"]:
                break

            if element.name == "p":
                value = clean_text(
                    element.get_text(" ", strip=True)
                )

                if value:
                    parts.append(value)

        if parts:
            project_data["description"] = " ".join(parts)


    # ============================================================
    # MEASURES
    # ============================================================

    measures = project["measures"].copy()

    for measure in measures:

        measure_id = measure["measure_id"]

        # Find the measure ID on the detail page.
        measure_id_element = soup.find(
            class_="field--name-field-assembled-name",
            string=lambda x:
                x and x.strip() == measure_id,
        )

        measure_container = measure_id_element.find_parent(
            "article",
            class_="pmd-measure",
        )

        if measure_container is None:
            measure["commissioning_year"] = None
            continue


        commissioning_year_element = measure_container.select_one(
            ".pmd-measure__commissioning-year "
            ".field--name-field-commissioning-year "
            "> div:not(.field__label)"
        )

        if commissioning_year_element is None:
            measure["commissioning_year"] = None
            continue

        raw_year = (
            clean_text(commissioning_year_element.get_text(" ", strip=True))
            if commissioning_year_element
            else None
            )

        measure["commissioning_year"] = extract_build_year(raw_year)

        title_element = measure_container.select_one(".pmd-measure__label")

        measure_name = (
            clean_text(
                title_element.get_text(" ", strip=True)
            )
            if title_element
            else None
        )

        if measure_name and " - " in measure_name:
            start_name, end_name = measure_name.split(
                " - ",
                1,
            )
        else:
            start_name = None
            end_name = None

        measure["measure_name"] = measure_name
        measure["start_name"] = start_name
        measure["end_name"] = end_name

    return project_data, measures

def scrape_project(project: dict) -> tuple[dict, list[dict]]:
    """
    Download and parse one NEP project detail page.
    """

    project_id = project["project_id"]
    project_url = project["project_url"]

    print(f"Project: {project_id}")
    print(f"URL: {project_url}")

    # ------------------------------------------------------------
    # Local HTML cache
    # ------------------------------------------------------------

    safe_project_id = safe_filename(project_id)
    html_path = HTML_DIR / f"{safe_project_id}.html"

    if html_path.exists():
        print("        using cached HTML")
        html = html_path.read_text(encoding="utf-8")

    else:
        response = get(project_url)
        html = response.text

        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(html, encoding="utf-8")

    # ------------------------------------------------------------
    # Parse
    # ------------------------------------------------------------

    project_data, measures = parse_project_detail(
        html=html,
        project=project,
    )


    return project_data, measures

# =============================================================
# OSM lookup functions
# ==============================================================

def save_bus_coordinates(bus_coordinates):
    """Persist confirmed bus coordinates."""
    with open(BUS_COORDINATES_FILE, "w", encoding="utf-8") as f:
        json.dump(
            bus_coordinates,
            f,
            indent=4,
            ensure_ascii=False,
        )

def manual_bus_coordinates(bus_name):
    """Ask for coordinates until valid longitude/latitude are entered."""
    print(f"Enter coordinates manually for {bus_name}:")

    while True:
        try:
            x = float(input("  Longitude (x): "))
            y = float(input("  Latitude  (y): "))

            if not -180 <= x <= 180:
                print("Longitude must be between -180 and 180.")
                continue

            if not -90 <= y <= 90:
                print("Latitude must be between -90 and 90.")
                continue

            return (x, y)

        except ValueError:
            print("Invalid input. Please enter numeric coordinates.")

def find_oim_substations(bus_name, substations):
    """Find OIM substations whose names contain the bus name."""
    if not bus_name or not bus_name.strip():
        return substations.iloc[0:0]

    query = bus_name.strip().casefold()
    names = substations["name"].fillna("").astype(str)

    return substations[
        names.str.casefold().str.contains(query, regex=False)
    ].copy()

def resolve_bus_coordinates(bus_name, bus_coordinates):
    """
    Reuse saved coordinates, search the local OIM database,
    or request manual coordinates.
    """

    # 1. Reuse previously confirmed coordinates
    if bus_name in bus_coordinates:
        coords = bus_coordinates[bus_name]

        print(
            f"Using saved coordinates for {bus_name}: "
            f"longitude={coords[0]}, latitude={coords[1]}"
        )
        return tuple(coords)

    # 2. Search the local OIM substation database
    candidates = find_oim_substations(
        bus_name,
        oim_substations,
    ).reset_index(drop=True)

    if not candidates.empty:
        print(f"\nOIM substation matches for '{bus_name}':")

        for i, candidate in candidates.iterrows():
            print(
                f"{i + 1}. {candidate['name']} "
                f"| OSM ID: {candidate['osm_id']} "
                f"| Voltage: {candidate.get('voltage')} "
                f"| Coordinates: "
                f"({candidate.geometry.x:.6f}, "
                f"{candidate.geometry.y:.6f})"
            )

        choice = input(
            "Select candidate number, 'm' for manual input, "
            "or 's' to skip: "
        ).strip().lower()

        if choice == "s":
            return None

        if choice == "m":
            coords = manual_bus_coordinates(bus_name)

        else:
            try:
                selected = candidates.iloc[int(choice) - 1]
                coords = (
                    float(selected.geometry.x),
                    float(selected.geometry.y),
                )

            except (ValueError, IndexError):
                print("Invalid selection. Switching to manual input.")
                coords = manual_bus_coordinates(bus_name)

    else:
        # 3. No OIM matches: manual fallback or skip
        print(f"No OIM results found for '{bus_name}'.")

        while True:
            choice = input(
                "Enter 'm' for manual coordinates or 's' to skip: "
            ).strip().lower()

            if choice == "s":
                return None

            if choice == "m":
                coords = manual_bus_coordinates(bus_name)
                break

            print("Please enter 'm' or 's'.")

    # 4. Save confirmed coordinates for future runs
    bus_coordinates[bus_name] = list(coords)
    save_bus_coordinates(bus_coordinates)

    print(
        f"Saved coordinates for {bus_name}: "
        f"longitude={coords[0]}, latitude={coords[1]}"
    )

    return coords

def load_existing_measures():
    """Return measure tags already covered by existing lines or links."""
    existing_measures = set()

    for filename in ("new_lines.csv", "new_links.csv"):
        filepath = OUTPUT_DIR / filename

        if not filepath.exists():
            continue

        df = pd.read_csv(filepath, index_col=0)

        if "tags" not in df.columns:
            continue

        existing_measures.update(
            df["tags"].dropna().astype(str).str.strip()
        )

    return existing_measures

# ============================================================
# Main
# ============================================================

def main(commissioning_deadline):

    OUTPUT_DIR.mkdir(exist_ok=True)
    HTML_DIR.mkdir(exist_ok=True)

    print("=" * 70)
    print("NEP 2037/2045 (2025) – 2nd draft")
    print("Digital Project Library scraper")
    print("=" * 70)

    # --------------------------------------------------------
    # 1. Find projects
    # --------------------------------------------------------

    projects = scrape_project_library()

    # Load coordinates saved from previous runs
    if BUS_COORDINATES_FILE.exists():
        with open(BUS_COORDINATES_FILE, "r", encoding="utf-8") as f:
            bus_coordinates = json.load(f)

        print(f"Loaded {len(bus_coordinates)} saved bus coordinates.")

    else:
        bus_coordinates = {}

    line_records = []
    link_records = []
    project_records = []
    measure_records = []

    print(f"\nFound {len(projects)} unique projects.")

    existing_measures = load_existing_measures()
    print(f"Found {len(existing_measures)} measures already covered by existing files.")

    # --------------------------------------------------------
    # 2. Scrape project pages
    # --------------------------------------------------------

    for i, project in enumerate(projects, 1):

        print()
        print("=" * 80)
        print(f"[{i}/{len(projects)}]")

        try:

            metadata, measures = scrape_project(project)

            project_records.append(metadata)

            print("=" * 80,"\n")

            measures = split_line_measures(measures)

            # Save all scraped measures, regardless of commissioning deadline
            measure_records.extend(measures)

            measures = [
                measure
                for measure in measures
                if measure.get("commissioning_year") is not None
                and measure["commissioning_year"] <= commissioning_deadline
            ]

            if len(measures) == 0:
                print(f"No measures that are commissioned before {commissioning_deadline}.")
                print("-" * 80,"\n\n")
                continue

            project_url = metadata.get("project_url")

            # Skip measures already represented in new_lines.csv or new_links.csv
            for measure in measures.copy():
                measure_tag = (
                    f"{project_url} | {measure.get('measure_id')}"
                )
                if measure_tag in existing_measures:
                    print(
                        f"Skipping {measure.get('measure_id')}: "
                        "already covered by new_lines.csv or new_links.csv."
                    )
                    measures.remove(measure)

            if len(measures) == 0:
                print(
                    "No new measures that are not already " \
                    "represented in new_lines.csv or new_links.csv."
                    )
                print("-" * 80,"\n\n")
                continue

            # ------------------------------------------------
            # 3. Manually enter coordinates and capacity
            # ------------------------------------------------

            technology = str(metadata.get("technology") or "").strip().upper()

            if technology not in ("AC", "DC"):
                print(
                    f"WARNING: Unknown technology '{technology}' "
                    f"for {metadata.get('project_id')}. Skipping."
                )
                continue


            # Open the project page once if eligible measures exist
            if project_url:
                print(f"Opening project page: {project_url}")
                webbrowser.open(project_url)

            for measure in measures:

                print("\n" + "-" * 70)
                print(f"Project: {metadata.get('project_id')}")
                print(f"Technology: {technology}")
                print(f"Measure ID: {measure.get('measure_id')}")
                print(
                    f"Commissioning year: "
                    f"{measure.get('commissioning_year')}"
                )
                print(f"Project URL: {project_url}")
                print("-" * 70)

                print(f"Enter coordinates and capacity for {measure['measure_name']}")

                # Get coordinates for both endpoints via saved
                # coordinates, OSM suggestions, or manual entry.
                endpoint_coordinates = []
                skip_measure = False

                for endpoint in ("from_bus", "to_bus"):

                    bus_name = input(
                        f"\n{endpoint} name "
                        f"[enter 'skip' to skip measure]: "
                    ).strip()

                    if bus_name.lower() == "skip":
                        skip_measure = True
                        break

                    coords = resolve_bus_coordinates(
                        bus_name,
                        bus_coordinates,
                    )

                    if coords is None:
                        skip_measure = True
                        break

                    endpoint_coordinates.append(coords)

                if skip_measure:
                    print("Skipping measure.")
                    continue

                (x0, y0), (x1, y1) = endpoint_coordinates

                # Technical properties depend on AC/DC
                if technology == "AC":
                    v_nom = float(
                        input("Nominal voltage v_nom (kV): ")
                    )
                    p_nom = None

                    line_type = input(
                        "Line type: [enter 'skip' to skip] "
                    ).strip()

                    if line_type == "skip":
                        line_type = pd.NA

                else:  # DC
                    p_nom = float(
                        input("Nominal capacity p_nom (MW): ")
                    )
                    v_nom = None


                build_year = int(measure["commissioning_year"])

                length = calculate_length_km(
                    x0, y0,
                    x1, y1,
                )

                common_record = {
                    # "project_status": metadata.get("network_type"),
                    "project_status": "under_construction",
                    "length": length,
                    "build_year": build_year,
                    "underground": False,
                    "tags": (
                        f"{project_url} | "
                        f"{measure.get('measure_id')}"
                    ),
                    "x0": x0,
                    "y0": y0,
                    "x1": x1,
                    "y1": y1,
                }

                if technology == "AC":

                    line_record = {
                        **common_record,
                        "v_nom": v_nom,
                        "num_parallel": None,
                        "type": line_type,
                    }

                    line_records.append(line_record)

                    print(
                        f"Added AC line: {v_nom} kV, "
                        f"{length:.2f} km"
                    )

                else:  # DC

                    link_record = {
                        **common_record,
                        "p_nom": p_nom,
                    }

                    link_records.append(link_record)

                    print(
                        f"Added DC link: {p_nom} MW, "
                        f"{length:.2f} km"
                    )

        except Exception as exc:

            print(
                f"ERROR: {project['project_id']}: "
                f"{type(exc).__name__}: {exc}"
            )

    # --------------------------------------------------------
    # 4. Save results
    # --------------------------------------------------------

    projects_df = pd.DataFrame(project_records)
    measures_df = pd.DataFrame(measure_records)

    projects_df.to_csv(OUTPUT_DIR / "other" /"projects.csv",index=False)
    measures_df.to_csv(OUTPUT_DIR / "other" / "measures.csv",index=False)

    lines_df = pd.DataFrame(line_records)
    links_df = pd.DataFrame(link_records)

    lines_df = create_identifiers(lines_df, measures_df, projects_df, bus_coordinates)
    links_df = create_identifiers(links_df, measures_df, projects_df, bus_coordinates)

    existing_lines_df = pd.read_csv(OUTPUT_DIR / "new_lines.csv", index_col=0)
    existing_links_df = pd.read_csv(OUTPUT_DIR / "new_links.csv", index_col=0)

    new_lines_df = pd.concat((lines_df, existing_lines_df))
    new_links_df = pd.concat((links_df, existing_links_df))

    new_lines_df.to_csv(OUTPUT_DIR / "new_lines.csv")
    new_links_df.to_csv(OUTPUT_DIR / "new_links.csv")

    print("\n" + "=" * 70)
    print(f"Projects saved: {len(projects_df)}")
    print(f"Measures saved: {len(measures_df)}")
    print(f"AC lines saved: {len(lines_df)}")
    print(f"DC links saved: {len(links_df)}")
    print("=" * 70)

if __name__ == "__main__":

    commissioning_deadline = input("Enter commissioning deadline: ")
    main(commissioning_deadline)
