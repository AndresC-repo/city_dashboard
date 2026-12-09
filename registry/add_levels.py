"""Adds analysis levels (what each dataset can be used for) to a registry.json, in place."""
import json, sys, shutil, os, datetime
path = sys.argv[1]; bump = "--bump" in sys.argv
d = json.load(open(path, encoding="utf-8"))
P = d["project"]
P["ingredients"] = [{"key": "trees", "label": "Trees"}, {"key": "units", "label": "Area units"},
                    {"key": "people", "label": "Residents"}, {"key": "socio", "label": "Socioeconomics"},
                    {"key": "buildings", "label": "Buildings"}, {"key": "check", "label": "Check data"}]
P["levels"] = [
 {"key": "country", "label": "Across cities", "hint": "city totals compared between cities",
  "rules": {"required": ["trees", "units", "people", "socio"], "not_published": {"buildings": ""},
            "note": "Only as many cities as are processed (see the Cities tab)."}},
 {"key": "city", "label": "City", "hint": "one city as a whole",
  "rules": {"required": ["trees", "units", "people", "socio"], "not_published": {"buildings": ""}}},
 {"key": "bg", "label": "Neighbourhood", "hint": "census block group, ~600–3,000 people",
  "rules": {"required": ["trees", "units", "people", "socio"], "not_published": {"buildings": ""}}},
 {"key": "block", "label": "Block", "hint": "census block, often tens of people",
  "rules": {"required": ["trees", "units", "people"],
            "not_published": {"socio": "Income etc. are not published below block group; use the block group's values", "buildings": ""},
            "note": "Block counts carry privacy noise: sum blocks, don't read single ones."}},
 {"key": "building", "label": "Building", "hint": "trees around each residential building",
  "rules": {"required": ["trees", "buildings", "people"],
            "not_published": {"units": "The building is the unit",
                              "socio": "Not published per building; parcels (later) or the block group's values"}}},
]
M = {  # id: (levels, provides)
 "3dep-city-lidar": (["country", "city", "bg", "block", "building"], ["trees"]),
 "tiger-places-2020": (["country", "city"], ["units"]),
 "tiger-bg-2020": (["bg"], ["units"]),
 "decennial-2020-bg": (["country", "city", "bg"], ["people"]),
 "acs-2022-5yr": (["country", "city", "bg"], ["socio"]),
 "tiger-blocks-2020": (["block", "building"], ["units", "people"]),
 "dhc-2020-blocks": (["block", "building"], ["people"]),
 "usa-structures": (["building"], ["buildings"]),
 "ms-footprints": (["building"], ["buildings"]),
 "lidar-buildings": (["building"], ["buildings"]),
 "county-parcels": (["building"], ["socio"]),
 "enviroatlas-dasymetric": (["block", "building"], ["people"]),
 "meta-hrsl": (["block", "building"], ["people"]),
 "naip": (["country", "city", "bg", "block", "building"], ["check"]),
 "ventura-sfanet": (["building"], ["check"]),
 "arcgis-ndvi": (["city", "bg", "block"], ["check"]),
}
for x in d["datasets"]:
    lv, pr = M.get(x["id"], ([], []))
    x["levels"], x["provides"] = lv, pr
if bump:
    hist = os.path.join(os.path.dirname(path), "history"); os.makedirs(hist, exist_ok=True)
    shutil.copy2(path, os.path.join(hist, f"registry_r{d.get('revision', 0):05d}.json"))
    d["revision"] = d.get("revision", 0) + 1
    d["saved_at"] = datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
tmp = path + ".tmp"; open(tmp, "w", encoding="utf-8").write(json.dumps(d, indent=2, ensure_ascii=False)); os.replace(tmp, path)
print("ok", path, d.get("revision"))
