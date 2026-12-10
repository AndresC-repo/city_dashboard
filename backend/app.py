"""
City dashboard backend: which cities exist, what is done for each, what to run next, and the results.

It never talks to the cluster. It reads data/_dashboard/, a copy of the folder that
`python src/city/status.py` writes on the cluster (see README.md), and it builds the commands
you paste into your cluster terminal.
"""
from __future__ import annotations

import csv
import json
import math
import os
import re
import threading
from pathlib import Path

import numpy as np

import urllib.error
import urllib.request

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("DASHBOARD_DATA", ROOT / "data")) / "_dashboard"
CITIES_CSV = Path(os.environ.get("DASHBOARD_CITIES", ROOT / "cities.csv"))
CONFIG = json.loads((ROOT / "config.json").read_text())
CITY_FIELDS = ["name", "label", "state", "place", "lon", "lat", "density_est", "survey"]

# ---- study design (decided 2026-12-07) -------------------------------------------------------------
# STUDY_DENSITY = 8: main sample at 8 points per m² (d8 runs); d4 is the robustness run, required only for
#   cities whose density check says "robustness only"; full density is optional (within-city work).
# STUDY_DENSITY = 4: the old setup: d4 is the main run for every city, d8 optional, no sample verdict.
STUDY_DENSITY = 8
MAIN_DENSITY = STUDY_DENSITY
SECOND_DENSITY = 4 if STUDY_DENSITY == 8 else 8
USE_VERDICT = STUDY_DENSITY == 8          # the density check decides main sample / robustness / too sparse
CHUNK = 50                # tiles per cluster job on gpu_a100_il
# gpu_a100_short (max 30 min per job): fewer tiles per job so a job finishes in time
SHORT_PARTITION = "--partition=gpu_a100_short --time=00:30:00"
SHORT_CHUNK = {"d4": 35, "d8": 35, "full": 18}
SAMPLE_LABELS = {"main": "Main sample", "robustness": "Robustness only", "too_sparse": "Too sparse",
                 "unknown": "Run the density check again", None: "Not checked"}

app = FastAPI(title="City dashboard")


# ----------------------------------------------------------------------------- reading
def read_cities() -> list[dict]:
    with open(CITIES_CSV, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        r["lon"], r["lat"] = float(r["lon"]), float(r["lat"])
        r["density_est"] = float(r["density_est"]) if r.get("density_est") else None
    return rows


def synced_density() -> dict[str, dict]:
    """Densest survey per city from the cluster's survey_density.csv, if it was copied over."""
    p = DATA / "survey_density.csv"
    best: dict[str, dict] = {}
    if p.exists():
        with open(p, newline="") as f:
            for r in csv.DictReader(f):
                if not r.get("density_est_pts_per_m2"):
                    continue
                d = float(r["density_est_pts_per_m2"])
                if r["city"] not in best or d > best[r["city"]]["density_est"]:
                    best[r["city"]] = dict(density_est=d, survey=r["survey"])
    return best


def synced_outlines() -> set[str]:
    """Cities whose official outline was downloaded on the cluster (also before they have a plan)."""
    p = DATA / "outlines.json"
    return set(json.loads(p.read_text())) if p.exists() else set()


def outline_name(name: str) -> str:
    """Outline file a city uses: its own, or for a re-planned copy (helena_2022, x_mosaic) the base
    city's outline when only that one was downloaded."""
    have = synced_outlines()
    if name in have:
        return name
    base = re.sub(r"_(\d{4}|mosaic|m\d+)$", "", name)
    return base if base in have else name


def read_status(name: str) -> dict | None:
    p = DATA / name / "status.json"
    return json.loads(p.read_text()) if p.exists() else None


def read_density(name: str) -> dict | None:
    """Density check of the city (cluster: density_map.py, copied by status.py), with the verdict
    main sample / robustness only / too sparse computed on the cluster by src/city/sample.py."""
    p = DATA / name / "density_summary.json"
    return json.loads(p.read_text()) if p.exists() else None


def sample_of(name: str) -> str | None:
    d = read_density(name)
    return ((d or {}).get("verdict") or {}).get("sample")


def required_run(name: str) -> str | None:
    """The run that must be finished for the city to count as done."""
    if not USE_VERDICT:
        return None                                   # old setup: the first finished run counts
    s = sample_of(name)
    if s == "too_sparse":
        return ""                                     # nothing required: the city is left out
    return f"d{SECOND_DENSITY}" if s == "robustness" else f"d{MAIN_DENSITY}"


def read_people(name: str) -> dict:
    """Buildings, Census blocks and trees-around-homes state, from the cluster's people_status.py."""
    p = DATA / name / "people.json"
    return json.loads(p.read_text()) if p.exists() else {}


def num(x: str):
    if x == "":
        return None
    try:
        v = float(x)
        return None if math.isnan(v) else v
    except ValueError:
        return x


# ----------------------------------------------------------------------------- steps
FULL_TAG = "full"          # all points, no thinning: the best detection, for comparisons within a city


def wanted_runs(density: float | None) -> list[tuple[str, int]]:
    """Runs offered for every city: the main run (STUDY_DENSITY, comparable across cities), the second
    density and all points (full density, best detection within a city). Which one is required comes from
    required_run(); the others are optional (see build_steps). Density 0 = no thinning."""
    return [(f"d{MAIN_DENSITY}", MAIN_DENSITY), (f"d{SECOND_DENSITY}", SECOND_DENSITY), (FULL_TAG, 0)]


def run_role(tag: str) -> str:
    if tag == f"d{MAIN_DENSITY}":
        return "main run"
    if tag == f"d{SECOND_DENSITY}":
        return "robustness run" if USE_VERDICT else "optional"
    if tag == FULL_TAG:
        return "within-city run, optional"
    return "test"


def build_steps(city: dict, st: dict | None) -> list[dict]:
    c = CONFIG["cluster"]
    name = city["name"]
    cd = f"cd {c['repo']}"
    city_dir = f"data/cities/{name}"
    plan = st["plan"] if st else None
    tiles = st["tiles"] if st else dict(planned=0, downloaded=0, empty=0)
    runs = st["runs"] if st else {}
    measured = next((r["density_measured"] for r in runs.values() if r.get("density_measured")), None)
    density = measured or (plan or {}).get("survey_density_est") or city.get("density_est")
    steps = []

    def add(key, title, state, detail, where, command, why="", run=None):
        steps.append(dict(key=key, title=title, state=state, detail=detail, where=where, command=command, why=why,
                          run=run, optional=False))

    # 1 lidar available? (the density check below answers it too, tile by tile)
    dm0 = read_density(name) if USE_VERDICT else None
    if dm0 and not plan:
        add("lidar", "Check the lidar", "done",
            f"{dm0.get('tiles_with_lidar')} of {dm0.get('tiles')} tiles have lidar (density check); "
            f"best single survey {dm0.get('best_single_survey')}", "cluster", "")
    elif plan:
        add("lidar", "Check the lidar", "done",
            f"Survey {plan['survey']}" + (f", about {density:g} points per m²" if density else ""), "cluster", "")
    elif city.get("density_est"):
        add("lidar", "Check the lidar", "done",
            f"Survey {city.get('survey') or '?'}, about {city['density_est']:g} points per m² (estimate)", "cluster", "")
    else:
        add("lidar", "Check the lidar", "todo", "Is there public lidar for this city, and how dense?", "cluster",
            f"{cd}\npython src/city/survey_density.py --point {name} {city['lon']} {city['lat']}",
            "Lists the public surveys covering the city centre. No survey means the city cannot be processed.")

    # 2 outline
    outline_cmd = (f"{cd}\nconda activate pdal\n"
                   f"python src/city/city_limits.py --name {name} --place \"{city.get('place') or city['label']}\" --state {city['state']}")
    if (st and st.get("outline")) or (not plan and name in synced_outlines()):
        add("outline", "City outline", "done", "Official city limits", "cluster", "")
    elif plan:
        # No command here on purpose: re-planning renumbers the tiles and would mismatch
        # everything already downloaded and processed in this city's folder.
        add("outline", "City outline", "warn",
            "Planned from a box, not the city limits, so neighbourhoods at the edge are cut. "
            "To process the official city limits, add it as a new city; do not re-plan this one.",
            "cluster", "")
    else:
        add("outline", "City outline", "todo", "Download the official city limits", "cluster", outline_cmd,
            "The outline decides which tiles are downloaded.")

    # density check: local density of every survey per tile, and the sample verdict (before planning)
    dm = read_density(name)
    vd = (dm or {}).get("verdict") or {}
    oname = outline_name(name)
    has_outline_file = bool((st and st.get("outline")) or oname in synced_outlines())
    if USE_VERDICT:
        if dm:
            add("density", "Density check", "warn" if vd.get("sample") in ("too_sparse", "unknown") else "done",
                f"{SAMPLE_LABELS.get(vd.get('sample'), vd.get('sample'))}: {vd.get('text', '')}"
                + (f"; median {dm['median_best_density']} points per m²" if dm.get("median_best_density") is not None else ""),
                "cluster", "")
        else:
            add("density", "Density check", "todo",
                f"Which share of the city reaches {MAIN_DENSITY} points per m²: decides main sample, robustness only or too sparse",
                "cluster", (f"{cd}\nconda activate urban-trees\npython src/city/density_map.py --name {name} "
                            f"--polygon data/cities/outlines/{oname}.geojson --target {MAIN_DENSITY}") if has_outline_file else "",
                "Login node, internet, a few minutes. Reads only the surveys' index files, downloads no points. "
                + ("Then status.py and refresh." if has_outline_file else "Needs the official city outline first."))

    # 3 plan
    mosaic_flag = f" --mosaic {MAIN_DENSITY}" if vd.get("needs_mosaic") else ""
    if plan:
        detail = f"{plan['n_tiles']} tiles of {plan['tile_m']:g} m = {plan['area_km2']:g} km²"
        if plan.get("mosaic_target"):
            detail += f", survey chosen per tile (mosaic at {plan['mosaic_target']:g})"
            add("plan", "Plan the tiles", "done", detail, "cluster", "")
        elif mosaic_flag:
            add("plan", "Plan the tiles", "warn",
                detail + f". Planned with one survey: {dm['share_reaching_target_single']:.0%} of the tiles reach "
                f"{MAIN_DENSITY}, with the best survey per tile {dm['share_reaching_target_per_tile']:.0%}. To use that, "
                f"add the city again under a new name (e.g. {name}_mosaic) and plan it with --mosaic {MAIN_DENSITY}; "
                f"do not re-plan this one (its tiles are downloaded).", "cluster", "")
        else:
            add("plan", "Plan the tiles", "done", detail, "cluster", "")
    else:
        add("plan", "Plan the tiles", "todo",
            "Split the city into 500 m tiles and pick the survey" + (" per tile (mosaic)" if mosaic_flag else ""), "cluster",
            f"{cd}\nconda activate urban-trees\npython src/city/plan.py --name {name} --polygon data/cities/outlines/{oname}.geojson{mosaic_flag}",
            (f"--mosaic {MAIN_DENSITY}: the density check found that choosing the survey tile by tile reaches "
             f"{dm['share_reaching_target_per_tile']:.0%} of the tiles at {MAIN_DENSITY} points per m², against "
             f"{dm['share_reaching_target_single']:.0%} with the best single survey. " if mosaic_flag else "")
            + ("Run the density check first: it decides whether the plan needs --mosaic." if USE_VERDICT and not dm else ""))

    # 4 download
    broken = tiles.get("broken") or 0               # cut-short downloads (laz_check.py on the cluster)
    got, planned = tiles["downloaded"] - broken + tiles["empty"], tiles["planned"]
    fetch_cmd = (f"{cd}\nconda activate urban-trees\n"
                 f"nohup python src/city/fetch.py --city-dir {city_dir} --tiles all --workers 4 \\\n"
                 f"  --pdal {c['pdal']} > fetch_{name}.log 2>&1 &\n"
                 f"# progress:\ntail -2 fetch_{name}.log")
    if plan and broken:
        ids = ", ".join(tiles.get("broken_ids") or [])
        add("download", "Download the lidar", "partial",
            f"{broken} downloaded tile{'s are' if broken > 1 else ' is'} broken (cut short, cannot be read)"
            + (f": {ids}" if ids else ""), "cluster",
            f"{cd}\nconda activate urban-trees\npython src/city/laz_check.py --city-dir {city_dir} --fix\n" + fetch_cmd.split("\n", 2)[2],
            "laz_check.py --fix deletes the broken files; fetch.py then downloads only the missing tiles. "
            "Afterwards process again (finished tiles are skipped).")
    elif plan and got >= planned:
        add("download", "Download the lidar", "done",
            f"{tiles['downloaded']} tiles" + (f" ({tiles['empty']} empty)" if tiles["empty"] else ""), "cluster", "")
    else:
        add("download", "Download the lidar", "partial" if got else "todo",
            f"{got} of {planned} tiles" if plan else "After the plan", "cluster", fetch_cmd if plan else "",
            "Runs on the login node in the background. Tiles already there are skipped."
            + (f" This is a large city ({planned:,} tiles): check the free space of the workspace first, "
               f"and download in parts with --tiles 0-999, 1000-1999, ..." if planned > 1000 else ""))

    # 5 census
    census = st.get("census") if st else None
    census_cmd = f"{cd}\nconda activate pdal\npython src/city/census.py --city-dir {city_dir}"
    if census and census.get("has_survey"):
        add("census", "Census data", "done", f"{census['block_groups']} block groups with population and income", "cluster", "")
    else:
        add("census", "Census data", "partial" if census else "todo",
            "Population only; income and housing are missing" if census else "Block groups, population, income, renters, building age",
            "cluster", census_cmd if plan else "", "Reads your Census key from the .env file in the repo folder on the cluster (a line KEY=...). Independent of the lidar steps.")

    # greenness from NAIP aerial images (independent of the density runs)
    naip = st.get("naip") if st else None
    naip_cmd = (f"{cd}\nconda activate pdal\n"
                f"python src/city/naip.py --city-dir {city_dir} --workers 4")
    expected = tiles["downloaded"]
    if naip and expected and naip["tiles"] >= expected:
        add("naip", "Greenness (NAIP)", "done", f"NDVI for {naip['tiles']} tiles, NAIP {naip.get('year') or ''}".strip(), "cluster", "")
    else:
        add("naip", "Greenness (NAIP)", "partial" if naip and naip["tiles"] else "todo",
            f"NDVI for {naip['tiles']} of {expected} tiles" if naip and naip["tiles"] else
            "Green cover from aerial images, and a check for missed trees",
            "cluster", naip_cmd if plan and tiles["downloaded"] else "",
            "Login node, needs internet. Picks the NAIP year closest to the lidar. Run the result tables again afterwards.")

    # people: buildings (USA Structures) and Census blocks with residents per building
    people = read_people(name)
    # same outline file as the density check and the plan (helena_2022 uses helena's)
    has_outline = bool((st and st.get("outline")) or oname in synced_outlines())
    outline_arg = f"--outline data/cities/outlines/{oname}.geojson"
    pb, pk = people.get("buildings"), people.get("blocks")
    if pb:
        n_in = pb.get("buildings_in_city")
        add("buildings", "Buildings (USA Structures)", "done",
            f"{pb['buildings']:,} buildings downloaded" + (f", {n_in:,} inside the city limits" if n_in is not None else "")
            + (f" (FEMA data of {pb['source_data_last_edited']})" if pb.get("source_data_last_edited") else ""), "cluster", "")
    else:
        add("buildings", "Buildings (USA Structures)", "todo",
            "Every building of at least 450 ft² with its use (residential, commercial…), height and floor area",
            "cluster", f"{cd}\npython src/city/buildings.py --city {name} {outline_arg}" if has_outline else "",
            "Login node, needs internet, a few minutes. Downloads from FEMA/ORNL's public map service, no key. "
            + ("" if has_outline else "Needs the official city outline first."))
    if pk and pk.get("residents_allocated_in_city") is not None:
        add("blocks", "Census blocks and residents per building", "done",
            f"{pk['residents_allocated_in_city']:,} of {pk['residents_in_city_census2020']:,} residents placed in buildings"
            + (f" ({pk['of_which_to_non_residential_buildings_fallback']:,} in non-residential ones, e.g. student halls)"
               if pk.get("of_which_to_non_residential_buildings_fallback") else ""), "cluster", "")
    else:
        add("blocks", "Census blocks and residents per building", "partial" if pk else "todo",
            "Blocks are there; run again after the buildings to place the residents" if pk else
            "2020 Census residents per block, spread over the block's residential buildings by floor area",
            "cluster", (f"{cd}\npython src/city/blocks.py --city {name} --state {city['state']} {outline_arg}"
                        if has_outline else ""),
            "Login node, needs internet. Downloads the state's block file once (Arizona: 204 MB) into data/census/tiger2020/. "
            "Run after the buildings step.")

    # 6.. per density: process, then tables
    n_jobs = max(math.ceil(planned / CHUNK), 1)
    for tag, dens in wanted_runs(density):
        r = runs.get(tag)
        if dens == 0:
            label = "all points" + (f" (about {density:g} per m²)" if density else "") + f" ({run_role(tag)})"
        else:
            label = f"{dens} points per m² ({run_role(tag)})"
        sparse = (dens > 0 and density is not None and density < dens)
        sparse_note = (f" This survey has only about {density:g} points per m²: at {dens} nothing is thinned, so this run "
                       f"uses all points." if sparse else "")
        done_tiles = (r["tiles_processed"] + r["tiles_skipped"]) if r else 0
        # job name shown by squeue: <city>-<run>-<step>, e.g. san_diego-d4-process
        process_cmd = (f"{cd}\nsbatch --job-name={name}-{tag}-process --time=01:30:00 --array=0-{n_jobs - 1} "
                       f"--export=ALL,CITY={name},TARGET_DENSITY={dens},TAG={tag} hpc/city_process.slurm\n"
                       f"# watch the queue (full job names):\nsqueue --me -o \"%.18i %.32j %.2t %.10M %R\"")
        sc = SHORT_CHUNK.get(tag, 30)
        n_short = max(math.ceil(planned / sc), 1)
        short_why = (f"{n_short} GPU jobs of up to {sc} tiles on gpu_a100_short (at most 30 min each). A job that runs "
                     f"out of time leaves its finished tiles; submit the same command again for the rest.")
        short_cmd = (f"{cd}\nsbatch --job-name={name}-{tag}-process {SHORT_PARTITION} "
                     f"--array=0-{n_short - 1} "
                     f"--export=ALL,CITY={name},TARGET_DENSITY={dens},TAG={tag},CHUNK={sc} hpc/city_process.slurm\n"
                     f"# jobs that run out of time: submit the same command again (finished tiles are skipped)\n"
                     f"squeue --me -o \"%.18i %.32j %.2t %.10M %R\"")
        ready = bool(plan) and tiles["downloaded"] > 0
        # runs processed before 2026-11-16 have no canopy maps (needed for canopy cover per neighbourhood)
        no_canopy = bool(r and r.get("canopy_maps") is not None and r["canopy_maps"] < r["tiles_processed"])
        failed = (r or {}).get("tiles_failed") or 0
        if failed and ready:
            ids = ", ".join((r or {}).get("tiles_failed_ids") or [])
            add(f"process_{tag}", f"Process at {label}", "partial",
                f"{failed} tile{'s' if failed > 1 else ''} could not be processed" + (f": {ids}" if ids else "")
                + " (the job log has the error; usually a broken download)", "cluster",
                f"{cd}\nconda activate urban-trees\npython src/city/laz_check.py --city-dir {city_dir} --fix\n"
                f"# if it deleted tiles: download them again (the Download step shows the command), then\n"
                + process_cmd.split("\n", 1)[1],
                "Processing again picks up only the tiles without results. If laz_check finds nothing, look at "
                "the error in stats/<tile>.failed on the cluster.", run=tag)
            steps[-1]["command_short"] = short_cmd
            steps[-1]["why_short"] = short_why
        elif no_canopy and ready:
            add(f"process_{tag}", f"Process at {label}", "partial",
                f"{r['tiles_processed'] - r['canopy_maps']} of {r['tiles_processed']} tiles were processed before the canopy map existed: process again",
                "cluster", process_cmd.replace(f"TAG={tag} ", f"TAG={tag},REDO=1 "),
                "REDO=1 processes the tiles again and replaces their results. Needed once, for canopy cover per neighbourhood.", run=tag)
            steps[-1]["command_short"] = short_cmd.replace(f"TAG={tag},", f"TAG={tag},REDO=1,")
            steps[-1]["why_short"] = short_why + " REDO=1 processes the tiles again and replaces their results."
        elif r and tiles["downloaded"] and done_tiles >= tiles["downloaded"] and got >= planned:
            add(f"process_{tag}", f"Process at {label}", "done", f"{r['tiles_processed']} tiles processed", "cluster", "", run=tag)
        else:
            add(f"process_{tag}", f"Process at {label}", "partial" if done_tiles else "todo",
                f"{done_tiles} of {tiles['downloaded']} downloaded tiles" if ready else "After the download",
                "cluster", process_cmd if ready else "",
                f"{n_jobs} GPU job{'s' if n_jobs > 1 else ''} of up to {CHUNK} tiles. Finished tiles are skipped, so it is safe to submit again."
                + sparse_note
                + (f" All points, no thinning: the best detection, for comparisons within the city. Cities have "
                   f"different densities, so compare cities with the {MAIN_DENSITY} points per m² run." if dens == 0 else ""), run=tag)
            if ready:
                steps[-1]["command_short"] = short_cmd
                steps[-1]["why_short"] = short_why + sparse_note

        has_def = bool(r and (r.get("summary") or {}).get("tree_definition"))
        has_canopy = bool(r and r.get("neighbourhoods_has_canopy", True))
        needs_green = bool(naip and expected and naip["tiles"] >= expected and r and r.get("neighbourhoods") is not None
                           and not r.get("neighbourhoods_has_green", False))
        tables_ok = bool(r and r.get("combined") and r.get("neighbourhoods") is not None
                         and not r.get("neighbourhoods_stale") and has_def and has_canopy and not no_canopy
                         and not needs_green)
        tables_cmd = (f"{cd}\nconda activate pdal\n"
                      f"python src/city/combine.py --city-dir {city_dir} --tag {tag} \\\n"
                      f"  --polygons {city_dir}/block_groups.geojson | tail -4")
        if tables_ok:
            add(f"tables_{tag}", f"Result tables, {label.split(' (')[0]}", "done",
                f"{r['summary'].get('trees', 0):,} trees, {r['neighbourhoods']} block groups", "cluster", "", run=tag)
        else:
            some = bool(r and (r.get("summary") or r.get("neighbourhoods") is not None))
            if r and r.get("combined") and r.get("neighbourhoods") is not None and not has_def:
                detail = "Made before the tree definition was set: every detected object is counted. Run again."
            elif r and r.get("neighbourhoods") is not None and (not has_canopy or no_canopy):
                detail = "No canopy cover per neighbourhood yet: " + ("process the tiles again first" if no_canopy else "run again")
            elif needs_green:
                detail = "Greenness is ready but not in the tables yet: run again"
            elif r and r.get("combined") and r.get("neighbourhoods") is None:
                detail = "Tree table and summary exist; the neighbourhood table is missing"
            elif some:
                detail = "Out of date: tiles were processed after the last tables"
            else:
                detail = "Tree table, summary and neighbourhood table"
            add(f"tables_{tag}", f"Result tables, {label.split(' (')[0]}", "partial" if some else "todo", detail,
                "cluster", tables_cmd if (r and census) else "", "Needs the processing and the census data.", run=tag)

        # trees around homes (per building, then block / block group / city), needs the tables and the blocks
        ex = (people.get("exposure") or {}).get(tag)
        short = label.split(" (")[0]
        if ex and tables_ok:
            ic = ex.get("inside_city") or {}
            cs = ic.get("canopy_share_50")
            add(f"homes_{tag}", f"Trees around homes, {short}", "done",
                f"{ic.get('buildings', 0):,} homes, {ic.get('residents', 0):,.0f} residents"
                + (f"; canopy within 50 m: {cs:.1%} on average (resident-weighted)" if cs is not None else ""),
                "cluster", "", run=tag)
        else:
            ready_h = tables_ok and bool(pk and pk.get("residents_allocated_in_city") is not None)
            add(f"homes_{tag}", f"Trees around homes, {short}", "partial" if ex else "todo",
                "Out of date: the result tables are newer, run again" if ex else
                "Canopy, trees and crown volume within 0, 25, 50 and 100 m of every home, then per block, block group and city",
                "cluster", (f"{cd}\nconda activate pdal\n"
                            f"python src/city/building_exposure.py --city-dir {city_dir} --tag {tag} | tail -25") if ready_h else "",
                "Needs this run's result tables and the residents per building. Login node, a few minutes.", run=tag)

    # The run that counts: from the density check (main sample -> d8, robustness only -> d4, too sparse ->
    # none), or in the old setup (STUDY_DENSITY = 4) the first finished run, main run first. The steps of
    # every other run are optional: shown with their state and command, but not needed for "done", not in
    # the step count and never "Next".
    def finished(tag):
        rs = [s for s in steps if s["run"] == tag]
        return bool(rs) and all(s["state"] in ("done", "warn") for s in rs)
    tags = [t for t, _ in wanted_runs(density)]
    counting = required_run(name)
    if counting is None:
        counting = next((t for t in tags if finished(t)), tags[0])
    for s in steps:
        s["optional"] = s["run"] is not None and s["run"] != counting

    # which step is next: the first unfinished required one that has a command (none for a too-sparse city)
    nxt = None if counting == "" else next(
        (s for s in steps if s["state"] in ("todo", "partial") and s["command"] and not s["optional"]), None)
    for s in steps:
        s["next"] = s is nxt
    return steps


def overall(city: dict, st: dict | None, steps: list[dict]) -> str:
    if USE_VERDICT and sample_of(city["name"]) == "too_sparse":
        return "too_sparse"
    if st is None:
        return "no_lidar" if (city.get("density_est") is None and city.get("survey") == "none") else "not_started"
    return "done" if all(s["state"] in ("done", "warn") for s in steps if not s.get("optional")) else "in_progress"


def city_payload(city: dict, with_steps: bool = True) -> dict:
    st = read_status(city["name"])
    steps = build_steps(city, st)
    measured = next((r["density_measured"] for r in (st or {}).get("runs", {}).values() if r.get("density_measured")), None)
    req = required_run(city["name"])
    main = (st or {}).get("runs", {}).get(req or f"d{MAIN_DENSITY}") or {}
    dm = read_density(city["name"])
    vd = (dm or {}).get("verdict") or {}
    out = dict(city, status=overall(city, st, steps), density_measured=measured,
               sample=vd.get("sample") if USE_VERDICT else None,
               sample_label=SAMPLE_LABELS.get(vd.get("sample")) if USE_VERDICT else None,
               required_run=req,
               steps_done=sum(s["state"] in ("done", "warn") for s in steps if not s["optional"]),
               steps_total=sum(not s["optional"] for s in steps),
               next_step=next((s["title"] for s in steps if s["next"]), None),
               trees=(main.get("summary") or {}).get("trees"),
               updated=(st or {}).get("generated"),
               runs=sorted((st or {}).get("runs", {})))
    if with_steps:
        out["steps"] = steps
        out["plan"] = (st or {}).get("plan")
        out["lidar_when"] = lidar_when(st)
        if dm and USE_VERDICT:
            out["density_check"] = dict(
                verdict=vd, target=dm.get("target"), tiles=dm.get("tiles"), tiles_with_lidar=dm.get("tiles_with_lidar"),
                share_single=dm.get("share_reaching_target_single"), share_per_tile=dm.get("share_reaching_target_per_tile"),
                share_4=dm.get("share_reaching_4_per_tile"), median=dm.get("median_best_density"),
                best_single_survey=dm.get("best_single_survey"),
                surveys=[x for x in dm.get("surveys", []) if x.get("tiles_chosen")],
                map=(f"/api/city/{city['name']}/densitymap?v={int((DATA / city['name'] / 'density_map.png').stat().st_mtime)}"
                     if (DATA / city["name"] / "density_map.png").exists() else None))
    return out


def lidar_when(st: dict | None) -> str | None:
    """When the city's lidar was flown, for the summary line: "flown 13–27 Jul 2022", "year 2017",
    "years 2017–2021" (survey chosen per tile). status.py fills st["lidar"]; older status files: the
    year in the survey name (as src/city/plan.py survey_year)."""
    if not st:
        return None
    L = st.get("lidar") or {}
    d = L.get("dates")
    if d and len(d) == 2 and d[0] and d[1]:
        from datetime import date
        a, b = date.fromisoformat(d[0][:10]), date.fromisoformat(d[1][:10])
        if a == b:
            return f"flown {a.day} {a:%b %Y}"
        if (a.year, a.month) == (b.year, b.month):
            return f"flown {a.day}–{b.day} {b:%b %Y}"
        return f"flown {a.day} {a:%b}{' ' + str(a.year) if a.year != b.year else ''} – {b.day} {b:%b %Y}"
    ys = L.get("years") or []
    if len(ys) > 1:
        return f"years {min(ys)}–{max(ys)}"
    if L.get("year") or ys:
        return f"year {L.get('year') or ys[0]}"
    name = ((st.get("plan") or {}).get("survey")) or ""
    m = re.search(r"(?<!\d)(19\d\d|20\d\d)(?!\d)", name) or re.search(r"_[A-Z](\d\d)$", name)
    if not m:
        return None
    y = m.group(1)
    return f"year {y if len(y) == 4 else '20' + y}"


def study() -> dict:
    """What the frontend needs to label runs and explain which run counts."""
    return dict(main=f"d{MAIN_DENSITY}", second=f"d{SECOND_DENSITY}", full=FULL_TAG, use_verdict=USE_VERDICT,
                main_density=MAIN_DENSITY, second_density=SECOND_DENSITY)


# ----------------------------------------------------------------------------- API
@app.get("/api/cities")
def api_cities():
    dens = synced_density()
    cities = read_cities()
    for c in cities:
        if c["name"] in dens:
            c.update(dens[c["name"]])
    return dict(cities=[city_payload(c, with_steps=False) for c in cities], refresh=refresh_commands(),
                data_found=DATA.exists(), study=study())


def find_city(name: str) -> dict:
    dens = synced_density()
    for c in read_cities():
        if c["name"] == name:
            if name in dens:
                c.update(dens[name])
            return c
    raise HTTPException(404, f"No city called {name}")


@app.get("/api/city/{name}")
def api_city(name: str):
    return city_payload(find_city(name))


@app.get("/api/city/{name}/results")
def api_results(name: str, run: str):
    find_city(name)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", run):
        raise HTTPException(400, "bad run name")
    d = DATA / name / run
    summary = json.loads((d / "summary.json").read_text()) if (d / "summary.json").exists() else None
    rows = []
    if (d / "neighbourhoods.csv").exists():
        with open(d / "neighbourhoods.csv", newline="") as f:
            for r in csv.DictReader(f):
                rows.append({k: (v if k == "GEOID" else num(v)) for k, v in r.items()})
    bg = DATA / name / "block_groups.geojson"
    shapes = json.loads(bg.read_text()) if bg.exists() else None
    checks = json.loads((d / "checks.json").read_text()) if (d / "checks.json").exists() else None
    return dict(summary=summary, rows=rows, shapes=shapes, checks=checks, layers=run_layers(name, run))


# ----------------------------------------------------------------------------- explore a tile
# Given a latitude / longitude: which tile of the city's plan holds it, and the commands to get that tile's raw
# lidar and the model's labels for it (same settings as a run) to open both in the labelling tool.
EXPLORE_FOLDER = CONFIG.get("look_folder_wsl", "/mnt/c/Users/andre/Documents/urban-tree-detection/data/look")
MODEL_RUN = "models/instance_checkpoints/inst_d5_full_offset_only_run"          # as in hpc/city_process.slurm
SEMANTIC_RUN = "models/finetune_checkpoints/d5_final_run"


def _merc(lat: float, lon: float) -> tuple[float, float]:
    return lon * 20037508.342789244 / 180.0, math.log(math.tan(math.pi / 4 + math.radians(lat) / 2)) * 6378137.0


def _lonlat(x: float, y: float) -> tuple[float, float]:
    return x * 180.0 / 20037508.342789244, math.degrees(2 * math.atan(math.exp(y / 6378137.0)) - math.pi / 2)


def _load_tile_boxes(path: Path) -> list[tuple]:
    with open(path, newline="") as f:
        return [(i, r["tile_id"], float(r["merc_x0"]), float(r["merc_y0"]), float(r["merc_x1"]), float(r["merc_y1"]))
                for i, r in enumerate(csv.DictReader(f))]


@app.get("/api/city/{name}/tile_at")
def api_tile_at(name: str, lat: float, lon: float, run: str = ""):
    find_city(name)
    if run and not re.fullmatch(r"[A-Za-z0-9_.-]+", run):
        raise HTTPException(400, "bad run")
    c = CONFIG["cluster"]
    tp = DATA / name / "tiles.csv"
    if not tp.exists():
        return dict(found=None, note="This city's tile list is not on the PC yet: on the cluster run status.py "
                                     "(after git pull), then refresh.")
    plan = json.loads((DATA / name / "plan.json").read_text()) if (DATA / name / "plan.json").exists() else {}
    buf = float(plan.get("buffer_m") or 0)
    x, y = _merc(lat, lon)
    k = 1.0 / math.cos(math.radians(lat))          # Mercator metres per ground metre
    hits = [t for t in _cached(tp, _load_tile_boxes) if t[2] <= x <= t[4] and t[3] <= y <= t[5]]
    if not hits:
        return dict(found=False, note="This spot is outside the city's planned tiles.")
    # boxes overlap by the buffer: take the tile whose centre is nearest
    pos, tid, x0, y0, x1, y1 = min(hits, key=lambda t: ((t[2] + t[4]) / 2 - x) ** 2 + ((t[3] + t[5]) / 2 - y) ** 2)
    b = buf * k
    (w, s_), (e, n) = _lonlat(x0 + b, y0 + b), _lonlat(x1 - b, y1 - b)
    # the run's settings: points per m² from its summary, else from the name (d8 -> 8, full -> all points)
    dens = None
    sp = DATA / name / run / "summary.json" if run else None
    if sp and sp.exists():
        dens = json.loads(sp.read_text()).get("target_density")
    if dens is None:
        m = re.fullmatch(r"d(\d+)", run or "")
        dens = int(m.group(1)) if m else 0
    dens = int(dens) if float(dens).is_integer() else dens
    tag = f"explore_{run or 'full'}"
    login = f"{c['user']}@{c['host']}"
    cluster = (f"cd {c['repo']}\n"
               f"# the raw lidar of the tile (downloaded again only if it was cleaned up)\n"
               f"conda activate pdal\n"
               f"python src/city/fetch.py --city-dir data/cities/{name} --tiles {pos} --pdal {c.get('pdal', 'pdal')}\n"
               f"conda deactivate\n"
               f"# the model's labels for this tile at {dens or 'all'} points per m², like the {run or 'full'} run (a few minutes)\n"
               f"sbatch --job-name={name}-explore-tile{tid} --partition={{partition}} --gres=gpu:1 --cpus-per-task=4 --mem=24G \\\n"
               f"  --time={{time}} --output=../../logs/explore_tile_%j.out \\\n"
               f"  --wrap=\"module purge; module load devel/cuda/11.8 compiler/gnu/11; \\\n"
               f"  source \\$(ws_find urban_trees)/miniconda3/etc/profile.d/conda.sh; conda activate urban-trees; \\\n"
               f"  python src/city/process.py --city-dir data/cities/{name} --run {MODEL_RUN} --semantic-run {SEMANTIC_RUN} \\\n"
               f"  --tiles {pos} --target-density {dens} --tag {tag} --save-las --redo\"\n"
               f"squeue --me -o \"%.18i %.32j %.2t %.10M %R\"")
    d = f"{EXPLORE_FOLDER.rstrip('/')}/{name}"
    pc = (f"mkdir -p {d}\n"
          f"rsync -av {login}:{c['data']}/cities/{name}/tiles/{tid}.laz {d}/{tid}_raw.laz\n"
          f"rsync -av {login}:{c['data']}/cities/{name}/runs/{tag}/labelled/{tid}.laz {d}/{tid}_{run or 'full'}_labelled.laz")
    return dict(found=True, tile_id=tid, position=pos, run=run, density=dens, tag=tag,
                bounds=[[s_, w], [n, e]], cluster=cluster, pc=pc,
                files=dict(raw=f"{d}/{tid}_raw.laz", labelled=f"{d}/{tid}_{run or 'full'}_labelled.laz"))


def run_layers(name: str, run: str) -> dict | None:
    """Map pictures from layers.py for this city and run: NDVI and our canopy against NDVI."""
    f = DATA / name / "layers" / "layers.json"
    if not f.exists():
        return None
    info = json.loads(f.read_text())
    out = {}
    for key, l in info.get("layers", {}).items():
        if (key == "ndvi" or l.get("run") == run) and (f.parent / l["file"]).exists():
            kind = "ndvi" if key == "ndvi" else "compare" if key.endswith("_compare") else "canopy"
            out[kind] = dict(label=l["label"], url=f"/api/city/{name}/layer/{l['file']}?v={int((f.parent / l['file']).stat().st_mtime)}")
    return dict(bounds=info["bounds"], cell_m=info.get("cell_m"), green_ndvi=info.get("green_ndvi"), items=out) if out else None


# ----------------------------------------------------------------------------- map buttons (NDVI, trees, buildings)
MAX_TREES = 40000          # trees sent for one view; more than that: "zoom in"
MAX_BUILDINGS = 15000
_MAP_CACHE: dict = {}


def _cached(path: Path, loader):
    """Parsed file kept in memory until the file changes (one entry per file and loader)."""
    key = (path, getattr(loader, "__qualname__", repr(loader)))
    m = path.stat().st_mtime
    hit = _MAP_CACHE.get(key)
    if hit and hit[0] == m:
        return hit[1]
    val = loader(path)
    _MAP_CACHE[key] = (m, val)
    return val


# ---- tree index: trees_map.csv can hold millions of trees (Austin: 4 million, 490 MB). Parsing it into Python
# objects took minutes and gigabytes, so the map showed nothing. Instead, one pass over the file keeps only
# lat, lon, diameter, height and where each row starts, as numpy arrays (Austin: about 100 MB), saved in
# data/_cache so it is built once per file. Map views filter the arrays; a building's selection reads the full
# rows of the few trees near it straight from the CSV.
CACHE = ROOT / "data" / "_cache"
_TREE_INDEX: dict = {}          # csv path -> (mtime, arrays)
_TREE_BUILDING: set = set()     # csv paths being indexed right now
_TREE_LOCK = threading.Lock()


def _tree_index_file(path: Path) -> Path:
    return CACHE / path.parent.parent.name / path.parent.name / "trees_index.npz"


def _build_tree_index(path: Path) -> None:
    try:
        mtime = path.stat().st_mtime
        lat, lon, dia, hgt, off = [], [], [], [], []
        with open(path, "rb") as f:
            header = f.readline()
            if header.split(b",")[:4] != [b"lat", b"lon", b"d", b"h"]:
                raise ValueError(f"{path}: expected the columns lat,lon,d,h first")
            pos = len(header)
            for line in f:
                a = line.split(b",", 4)
                if len(a) >= 4 and a[0] and a[1]:
                    lat.append(float(a[0])); lon.append(float(a[1]))
                    dia.append(float(a[2] or 0)); hgt.append(float(a[3] or 0)); off.append(pos)
                pos += len(line)
        idx = dict(lat=np.array(lat), lon=np.array(lon), d=np.array(dia, np.float32), h=np.array(hgt, np.float32),
                   off=np.array(off, np.int64), mtime=np.array(mtime), header=np.array(header.decode("utf-8").strip()))
        out = _tree_index_file(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.stem + ".tmp.npz")
        np.savez(tmp, **idx)
        tmp.replace(out)
        with _TREE_LOCK:
            _TREE_INDEX[path] = (mtime, idx)
    except Exception as e:                       # leave a trace in the server log, the map shows "preparing"
        print(f"tree index for {path} failed: {e}", flush=True)
    finally:
        with _TREE_LOCK:
            _TREE_BUILDING.discard(path)


def tree_index(path: Path) -> dict | None:
    """The index of a trees_map.csv, or None while it is being built (started here if needed)."""
    mtime = path.stat().st_mtime
    with _TREE_LOCK:
        hit = _TREE_INDEX.get(path)
        if hit and hit[0] == mtime:
            return hit[1]
        if path in _TREE_BUILDING:
            return None
    f = _tree_index_file(path)
    if f.exists():
        try:
            z = np.load(f)
            if float(z["mtime"]) == mtime:
                idx = {k: z[k] for k in z.files}
                with _TREE_LOCK:
                    _TREE_INDEX[path] = (mtime, idx)
                return idx
        except Exception:
            pass
    with _TREE_LOCK:
        if path not in _TREE_BUILDING:
            _TREE_BUILDING.add(path)
            threading.Thread(target=_build_tree_index, args=(path,), daemon=True).start()
    return None


def tree_rows(path: Path, idx: dict, which: np.ndarray) -> list[dict]:
    """Full CSV rows of the trees at positions `which` of the index."""
    cols = str(idx["header"]).split(",")
    out = []
    with open(path, "rb") as f:
        for o in idx["off"][which]:
            f.seek(int(o))
            vals = next(csv.reader([f.readline().decode("utf-8")]))
            out.append(dict(zip(cols, vals)))
    return out


@app.on_event("startup")
def _index_trees_in_background():
    """Build missing tree indexes one after another, so the map is ready when a city is opened."""
    def work():
        for p in sorted(DATA.glob("*/*/trees_map.csv"), key=lambda q: q.stat().st_size):
            if tree_index(p) is None:
                while True:
                    with _TREE_LOCK:
                        if p not in _TREE_BUILDING:
                            break
                    threading.Event().wait(1)
    if DATA.exists():
        threading.Thread(target=work, daemon=True).start()


def _load_buildings(path: Path) -> list[tuple]:
    out = []
    for f in json.loads(path.read_text(encoding="utf-8"))["features"]:
        xs, ys = [], []

        def walk(c):
            if isinstance(c[0], (int, float)):
                xs.append(c[0]); ys.append(c[1])
            else:
                for k in c:
                    walk(k)
        walk(f["geometry"]["coordinates"])
        out.append((min(xs), min(ys), max(xs), max(ys), f))
    return out


@app.get("/api/city/{name}/maplayers")
def api_maplayers(name: str):
    """What the map buttons can show for this city: the NDVI picture, buildings, trees per run."""
    find_city(name)
    ndvi = None
    f = DATA / name / "layers" / "layers.json"
    if f.exists():
        info = json.loads(f.read_text())
        l = info.get("layers", {}).get("ndvi")
        if l and (f.parent / l["file"]).exists():
            ndvi = dict(url=f"/api/city/{name}/layer/{l['file']}?v={int((f.parent / l['file']).stat().st_mtime)}",
                        bounds=info["bounds"], cell_m=info.get("cell_m"), green_ndvi=info.get("green_ndvi"))
    return dict(ndvi=ndvi, buildings=(DATA / name / "map" / "buildings.geojson").exists(),
                tree_runs=sorted(p.parent.name for p in (DATA / name).glob("*/trees_map.csv")))


@app.get("/api/city/{name}/trees")
def api_trees(name: str, run: str, w: float, s: float, e: float, n: float):
    find_city(name)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", run):
        raise HTTPException(400, "bad run name")
    p = DATA / name / run / "trees_map.csv"
    if not p.exists():
        raise HTTPException(404, "no trees for this run")
    idx = tree_index(p)
    if idx is None:
        return dict(preparing=True, count=0, too_many=False, trees=[])
    m = (idx["lat"] >= s) & (idx["lat"] <= n) & (idx["lon"] >= w) & (idx["lon"] <= e)
    count = int(m.sum())
    if count > MAX_TREES:
        return dict(count=count, too_many=True, trees=[])
    rows = np.column_stack([idx["lat"][m].round(6), idx["lon"][m].round(6),
                            idx["d"][m].astype(float).round(1), idx["h"][m].astype(float).round(1)])
    return dict(count=count, too_many=False, trees=rows.tolist())


@app.get("/api/city/{name}/buildings")
def api_buildings(name: str, w: float, s: float, e: float, n: float):
    find_city(name)
    p = DATA / name / "map" / "buildings.geojson"
    if not p.exists():
        raise HTTPException(404, "no buildings for this city")
    feats = [b[4] for b in _cached(p, _load_buildings) if b[2] >= w and b[0] <= e and b[3] >= s and b[1] <= n]
    many = len(feats) > MAX_BUILDINGS
    return dict(count=len(feats), too_many=many, features=[] if many else feats)


# ----------------------------------------------------------------------------- one building: trees within a radius
SEL_MAX_R = 1000


def _csv_by(path: Path, key: str) -> dict:
    with open(path, newline="", encoding="utf-8") as f:
        return {r[key]: r for r in csv.DictReader(f)}


def _building_index(path: Path) -> dict:
    return {str(b[4]["properties"].get("id")): b[4] for b in _cached(path, _load_buildings)}


def _metres(lat0: float, lon0: float, lat: float, lon: float) -> float:
    dx = (lon - lon0) * 111320.0 * math.cos(math.radians(lat0))
    dy = (lat - lat0) * 110540.0
    return math.hypot(dx, dy)


def _circle(lat0: float, lon0: float, r: float, n: int = 72) -> list:
    k = 111320.0 * math.cos(math.radians(lat0))
    pts = [[round(lon0 + r * math.cos(2 * math.pi * i / n) / k, 7), round(lat0 + r * math.sin(2 * math.pi * i / n) / 110540.0, 7)]
           for i in range(n)]
    return [pts + [pts[0]]]


def selection(name: str, building: str, r: float, run: str | None) -> dict:
    """Everything about one building and the trees within r metres of its centre."""
    bp = DATA / name / "map" / "buildings.geojson"
    if not bp.exists():
        raise HTTPException(404, "no buildings for this city")
    feat = _cached(bp, _building_index).get(str(building))
    if feat is None:
        raise HTTPException(404, "building not found (run map_points.py again if the map file is old)")
    p = feat["properties"]
    lat0, lon0 = p.get("y"), p.get("x")
    if lat0 is None or lon0 is None:
        b = next(b for b in _cached(bp, _load_buildings) if b[4] is feat)
        lon0, lat0 = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    r = max(1.0, min(float(r), SEL_MAX_R))
    bld = {"building_id": p.get("id"), "building_use": p.get("u"), "building_type": p.get("t"),
           "building_address": p.get("a"), "building_zip": p.get("zip"), "building_lat": lat0, "building_lon": lon0,
           "building_height_m": p.get("h"), "building_footprint_m2": p.get("sq"), "building_floors_est": p.get("fl"),
           "building_floor_area_m2": p.get("fa"), "building_residents_est": p.get("r"),
           "building_residents_fallback": p.get("fb", 0), "building_pop_median_fema": p.get("pm")}
    block, bg = {}, {}
    if p.get("b"):
        kp = DATA / name / "map" / "blocks.csv"
        if kp.exists():
            k = _cached(kp, lambda q: _csv_by(q, "GEOID20")).get(p["b"]) or {}
            block = {"block_geoid": p["b"], "block_residents_2020": k.get("POP20"), "block_housing_units_2020": k.get("HOUSING20"),
                     "block_land_m2": k.get("ALAND20")}
        else:
            block = {"block_geoid": p["b"]}
        if run and re.fullmatch(r"[A-Za-z0-9_.-]+", run):
            np_ = DATA / name / run / "neighbourhoods.csv"
            if np_.exists():
                row = _cached(np_, lambda q: _csv_by(q, "GEOID")).get(p["b"][:12])
                if row:
                    bg = {"bg_" + k2: v for k2, v in row.items()}
        bg.setdefault("bg_GEOID", p["b"][:12])
    trees, have_trees, preparing = [], False, False
    if run and re.fullmatch(r"[A-Za-z0-9_.-]+", run):
        tp = DATA / name / run / "trees_map.csv"
        have_trees = tp.exists()
        idx = tree_index(tp) if have_trees else None
        preparing = have_trees and idx is None
        if idx is not None:
            dlat = r / 110540.0
            dlon = r / (111320.0 * math.cos(math.radians(lat0)))
            near = np.nonzero((np.abs(idx["lat"] - lat0) <= dlat) & (np.abs(idx["lon"] - lon0) <= dlon))[0]
            for row in tree_rows(tp, idx, near):
                d = _metres(lat0, lon0, float(row["lat"]), float(row["lon"]))
                if d <= r:
                    trees.append((d, row))
    trees.sort(key=lambda t: t[0])
    f = lambda row, k: float(row.get(k) or 0)
    hs = sorted(f(t[1], "h") for t in trees)
    summary = {"radius_m": r, "run": run or "", "trees_available": have_trees, "trees_preparing": preparing, "trees": len(trees),
               "crown_area_m2_sum": round(sum(f(t[1], "crown_area_m2") for t in trees), 1),
               "crown_volume_m3_sum": round(sum(f(t[1], "crown_volume_m3") for t in trees), 1),
               "height_m_mean": round(sum(hs) / len(hs), 2) if hs else None,
               "height_m_median": hs[len(hs) // 2] if hs else None,
               "circle_area_m2": round(math.pi * r * r, 1)}
    summary["crown_area_share_of_circle"] = round(summary["crown_area_m2_sum"] / summary["circle_area_m2"], 4)
    return dict(city=name, building=bld, block=block, block_group=bg, summary=summary, feature=feat,
                center=[lat0, lon0], trees=trees)


@app.get("/api/city/{name}/selection")
def api_selection(name: str, building: str, r: float = 50, run: str = ""):
    find_city(name)
    s = selection(name, building, r, run or None)
    s["trees"] = [[float(t["lat"]), float(t["lon"]), float(t.get("d") or 0), float(t.get("h") or 0), round(d, 1)]
                  for d, t in s["trees"]]
    return s


@app.get("/api/city/{name}/selection.{fmt}")
def api_selection_file(name: str, fmt: str, building: str, r: float = 50, run: str = ""):
    """The selection as a file: CSV (one row per tree, building and census columns repeated) or GeoJSON
    (the building, the circle and the trees)."""
    find_city(name)
    if fmt not in ("csv", "geojson"):
        raise HTTPException(400, "csv or geojson")
    s = selection(name, building, r, run or None)
    common = {"city": name, "run": s["summary"]["run"], "radius_m": s["summary"]["radius_m"],
              **s["building"], **s["block"], **s["block_group"]}
    fname = f"{name}_building{s['building']['building_id']}_r{int(s['summary']['radius_m'])}m{('_' + run) if run else ''}.{fmt}"
    headers = {"Content-Disposition": f'attachment; filename="{fname}"'}
    tree_cols = []
    for _, t in s["trees"]:
        for k in t:
            if k not in tree_cols and k != "city":
                tree_cols.append(k)
    rename = {"lat": "tree_lat", "lon": "tree_lon", "d": "crown_diameter_m_map", "h": "tree_height_m"}
    if fmt == "csv":
        import io
        buf = io.StringIO()
        cols = ["distance_m"] + [rename.get(c, c) for c in tree_cols] + list(common)
        w = csv.DictWriter(buf, fieldnames=cols)
        w.writeheader()
        for d, t in s["trees"]:
            w.writerow({"distance_m": round(d, 2), **{rename.get(k, k): v for k, v in t.items() if k != "city"}, **common})
        if not s["trees"]:
            w.writerow(common)                      # keep the building and census values even without trees
        return Response(buf.getvalue(), media_type="text/csv", headers=headers)
    feats = [
        {"type": "Feature", "properties": {"kind": "building", **common}, "geometry": s["feature"]["geometry"]},
        {"type": "Feature", "properties": {"kind": "selection", **s["summary"], "building_id": s["building"]["building_id"]},
         "geometry": {"type": "Polygon", "coordinates": _circle(s["center"][0], s["center"][1], s["summary"]["radius_m"])}},
    ] + [{"type": "Feature", "properties": {"kind": "tree", "distance_m": round(d, 2),
                                             **{rename.get(k, k): v for k, v in t.items() if k != "city"}, "building_id": s["building"]["building_id"]},
          "geometry": {"type": "Point", "coordinates": [float(t["lon"]), float(t["lat"])]}} for d, t in s["trees"]]
    return Response(json.dumps({"type": "FeatureCollection", "features": feats}), media_type="application/geo+json",
                    headers=headers)


@app.get("/api/city/{name}/layer/{file}")
def api_layer(name: str, file: str):
    find_city(name)
    if not re.fullmatch(r"[A-Za-z0-9_-]+\.png", file):
        raise HTTPException(400, "bad file name")
    p = DATA / name / "layers" / file
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="image/png")


@app.get("/api/city/{name}/densitymap")
def api_densitymap(name: str):
    """map.png of the density check: best density per tile and the survey chosen per tile."""
    find_city(name)
    p = DATA / name / "density_map.png"
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="image/png")


@app.get("/api/city/{name}/outline")
def api_outline(name: str):
    """The city's official limits (Census place outline), or null when not downloaded yet."""
    find_city(name)
    f = DATA / "_outlines" / f"{name}.geojson"
    return json.loads(f.read_text()) if f.exists() else None


class NewCity(BaseModel):
    label: str
    state: str
    place: str = ""
    lon: float
    lat: float


@app.post("/api/cities")
def api_add_city(c: NewCity):
    name = re.sub(r"[^a-z0-9]+", "_", c.label.lower()).strip("_")
    if not name:
        raise HTTPException(400, "The city needs a name")
    if not re.fullmatch(r"[A-Za-z]{2}", c.state):
        raise HTTPException(400, "State must be a two-letter code, e.g. TX")
    rows = read_cities()
    if any(r["name"] == name for r in rows):
        raise HTTPException(400, f"{name} is already in the list")
    with open(CITIES_CSV, "a", newline="", encoding="utf-8") as f:
        csv.DictWriter(f, fieldnames=CITY_FIELDS).writerow(
            dict(name=name, label=c.label.strip(), state=c.state.upper(), place=(c.place or c.label).strip(),
                 lon=round(c.lon, 4), lat=round(c.lat, 4), density_est="", survey=""))
    return dict(name=name)


def refresh_commands() -> dict:
    c = CONFIG["cluster"]
    # Where data/_dashboard is on this PC, as WSL sees it. Inside Docker the app only knows its
    # own /app/data, so the folder comes from DASHBOARD_HOST_DIR (set by docker compose) or config.json.
    host_dir = os.environ.get("DASHBOARD_HOST_DIR") or CONFIG.get("pc_folder_wsl")
    local = f"{host_dir.rstrip('/')}/data/_dashboard" if host_dir else str(DATA)
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", local)           # Windows path -> the same folder seen from WSL
    if m:
        local = f"/mnt/{m.group(1).lower()}/" + m.group(2).replace("\\", "/")
    return dict(
        cluster=f"cd {c['repo']}\npython src/city/status.py\npython src/city/people_status.py\npython src/city/map_points.py",
        pc=f"mkdir -p {local}\nrsync -av --delete \\\n  {c['user']}@{c['host']}:{c['data']}/cities/_dashboard/ \\\n  {local}/")


# ─── Dataset registry (the "Datasets" tab) ────────────────────────────────────
# The registry is its own small service (folder registry/, compose service "registry"). These routes pass
# /registry/... through to it, so its page, API and saving all work from this app's address.
REGISTRY_URL = os.environ.get("REGISTRY_URL", "http://registry:8080")


def _registry_call(url: str, method: str, body: bytes | None, headers: dict):
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:                      # 400 / 404 / 409 come back as they are
        return e.code, e.read(), dict(e.headers)


@app.get("/registry")
def registry_root():
    return RedirectResponse("/registry/")


@app.api_route("/registry/{path:path}", methods=["GET", "PUT"])
async def registry_proxy(request: Request, path: str):
    url = f"{REGISTRY_URL}/registry/{path}" + (f"?{request.url.query}" if request.url.query else "")
    fwd = {k: v for k, v in request.headers.items() if k.lower() in ("content-type", "if-match")}
    body = await request.body() if request.method == "PUT" else None
    try:
        code, data, h = await run_in_threadpool(_registry_call, url, request.method, body, fwd)
    except OSError:
        return Response("The dataset registry is not running. Start it with: docker compose up -d registry",
                        status_code=503, media_type="text/plain")
    keep = {k: v for k, v in h.items() if k.lower() in ("etag", "content-disposition", "cache-control")}
    return Response(data, status_code=code, media_type=h.get("Content-Type"), headers=keep)


app.mount("/vendor", StaticFiles(directory=ROOT / "frontend" / "vendor"), name="vendor")


NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate"}


@app.get("/")
def index():
    # The page asks for app.js and style.css with their modification time in the address,
    # so the browser can never show an old copy after the files change.
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    for f in ("app.js", "style.css"):
        html = html.replace(f'"/{f}"', f'"/{f}?v={int((ROOT / "frontend" / f).stat().st_mtime)}"')
    return HTMLResponse(html, headers=NO_CACHE)


@app.get("/{path}")
def static(path: str):
    p = ROOT / "frontend" / path
    if path in ("app.js", "style.css") and p.exists():
        return FileResponse(p, headers=NO_CACHE)
    raise HTTPException(404)
