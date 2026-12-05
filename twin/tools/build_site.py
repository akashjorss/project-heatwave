"""Build twin/assets/site.json and the ground texture from OpenStreetMap and the IGN orthophoto.

Inputs (twin/assets): osm_geom.json (Overpass, out geom), loire_rel.json (Loire water multipolygon),
ortho_4k.jpg (IGN BD ORTHO, WMS, EPSG:4326, bbox below).
Outputs: site.json (local metres, x east, y north), ground.jpg (orthophoto with the pixelated
plant area replaced by a synthetic ground).
"""
import json
import math
import random
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box
from shapely.ops import linemerge, polygonize, unary_union

A = Path(__file__).resolve().parents[1] / "assets"
LAT0, LON0 = 47.7200, 1.5790
MLAT, MLON = 111195.0, 75056.0
S, W, N, E = 47.705, 1.555, 47.735, 1.600


def xy(p):
    return ((p["lon"] - LON0) * MLON, (p["lat"] - LAT0) * MLAT)


XMIN, YMIN = (W - LON0) * MLON, (S - LAT0) * MLAT
XMAX, YMAX = (E - LON0) * MLON, (N - LAT0) * MLAT
FRAME = box(XMIN, YMIN, XMAX, YMAX)


def ring(poly, nd=1):
    return [[round(x, nd), round(y, nd)] for x, y in poly.exterior.coords[:-1]]


def polys(geom):
    if geom.is_empty:
        return []
    if isinstance(geom, Polygon):
        return [geom]
    return [g for g in getattr(geom, "geoms", []) if isinstance(g, Polygon)]


els = json.load(open(A / "osm_geom.json"))["elements"]
ways = [e for e in els if e["type"] == "way" and e.get("geometry")]
for e in ways:
    # "out geom(bbox)" leaves None for nodes outside the box: mark and drop them
    e["clipped"] = any(p is None for p in e["geometry"])
    e["geometry"] = [p for p in e["geometry"] if p is not None]
ways = [e for e in ways if len(e["geometry"]) >= 2]

plant = None
for e in ways:
    if e.get("tags", {}).get("power") == "plant":
        plant = Polygon([xy(p) for p in e["geometry"]])
assert plant is not None

# ---------------------------------------------------------------- orthophoto
img = Image.open(A / "ortho_4k.jpg").convert("RGB")
IW, IH = img.size


def px(x, y):
    return ((x - XMIN) / (XMAX - XMIN) * IW, (YMAX - y) / (YMAX - YMIN) * IH)


def sample(x, y, r=2):
    u, v = px(x, y)
    u, v = int(min(max(u, r), IW - r - 1)), int(min(max(v, r), IH - r - 1))
    a = np.asarray(img.crop((u - r, v - r, u + r + 1, v + r + 1))).reshape(-1, 3).mean(0)
    return [int(c) for c in a]


# ---------------------------------------------------------------- buildings
buildings = []
for e in ways:
    t = e.get("tags", {})
    if "building" not in t or e["clipped"]:
        continue
    pts = [xy(p) for p in e["geometry"]]
    if len(pts) < 4:
        continue
    poly = Polygon(pts)
    if not poly.is_valid:
        poly = poly.buffer(0)
    ps = polys(poly)
    if not ps:
        continue
    poly = max(ps, key=lambda g: g.area)
    if poly.area < 12 or not FRAME.contains(poly.centroid):
        continue
    c = poly.centroid
    area, per = poly.area, poly.length
    circ = 4 * math.pi * area / (per * per)
    mrr = poly.minimum_rotated_rectangle
    xs, ys = mrr.exterior.coords.xy
    e1 = math.hypot(xs[1] - xs[0], ys[1] - ys[0])
    e2 = math.hypot(xs[2] - xs[1], ys[2] - ys[1])
    L, Wd = max(e1, e2), min(e1, e2)
    in_plant = plant.buffer(15).contains(c)
    name = t.get("name", "")
    cls, h = "house", 6.0
    if t.get("man_made") == "tower" and area > 3000:
        cls, h = "cooling_tower", 0
    elif "déconstruction" in name:
        cls, h = "ungg", 48
    elif in_plant and circ > 0.88 and 700 < area < 2200:
        cls, h = "containment", 0
    elif in_plant and circ > 0.85:
        cls, h = "tank", max(6, min(16, math.sqrt(area) * 0.55))
    elif in_plant and area > 4500 and L / max(Wd, 1) > 1.6:
        cls, h = "turbine_hall", 38
    elif in_plant:
        cls = "aux"
        h = 7 if area < 300 else 11 if area < 1200 else 17 if area < 4000 else 24
    else:
        h = 4.5 if area < 60 else 6.5 if area < 400 else 8.5
    buildings.append({
        "id": e["id"], "cls": cls, "name": name, "h": round(h, 1), "area": round(area),
        "circ": round(circ, 2), "L": round(L, 1), "W": round(Wd, 1),
        "c": [round(c.x, 1), round(c.y, 1)], "r": round(math.sqrt(area / math.pi), 1),
        "in_plant": in_plant, "ring": ring(poly.simplify(0.3)),
        "col": sample(c.x, c.y),
    })

# ---------------------------------------------------------------- water
rel = json.load(open(A / "loire_rel.json"))["elements"][0]
outer = [LineString([xy(p) for p in m["geometry"]]) for m in rel["members"] if m["role"] == "outer" and m.get("geometry")]
inner = [LineString([xy(p) for p in m["geometry"]]) for m in rel["members"] if m["role"] == "inner" and m.get("geometry")]
o = unary_union(list(polygonize(unary_union(outer))))
i = unary_union(list(polygonize(unary_union(inner))))
river = o.difference(i).intersection(FRAME.buffer(-1))
water = []
for g in polys(river):
    if g.area < 200:
        continue
    g = g.simplify(0.8)
    water.append({"kind": "river", "outer": ring(g), "holes": [[[round(x, 1), round(y, 1)] for x, y in h.coords[:-1]] for h in g.interiors]})
for e in ways:
    t = e.get("tags", {})
    if t.get("natural") == "water":
        pts = [xy(p) for p in e["geometry"]]
        if len(pts) >= 4 and pts[0] == pts[-1]:
            g = Polygon(pts).buffer(0).intersection(FRAME)
            for q in polys(g):
                if q.area > 150 and not river.buffer(2).contains(q):
                    water.append({"kind": t.get("water", "lake"), "outer": ring(q.simplify(0.5)), "holes": []})

# river centre lines, ordered upstream (east) to downstream (west)
cl = [LineString([xy(p) for p in e["geometry"]]) for e in ways if e.get("tags", {}).get("waterway") == "river" and e["tags"].get("name") == "La Loire"]
merged = linemerge(unary_union(cl))
lines = list(merged.geoms) if hasattr(merged, "geoms") else [merged]
center = []
for ln in sorted(lines, key=lambda l: -l.length):
    ln = ln.intersection(FRAME)
    for part in (list(ln.geoms) if hasattr(ln, "geoms") else [ln]):
        if part.is_empty or part.length < 50:
            continue
        c = [[round(x, 1), round(y, 1)] for x, y in part.coords]
        center.append(c)

weirs = [[[round(v, 1) for v in xy(p)] for p in e["geometry"]] for e in ways if e.get("tags", {}).get("waterway") in ("weir", "dam")]

# ---------------------------------------------------------------- roads, power
roads = []
for e in ways:
    t = e.get("tags", {})
    if "highway" in t:
        ln = LineString([xy(p) for p in e["geometry"]])
        if ln.intersects(plant.buffer(40)):
            part = ln.intersection(plant.buffer(60))
            for q in (list(part.geoms) if hasattr(part, "geoms") else [part]):
                if isinstance(q, LineString) and q.length > 8:
                    roads.append({"kind": t["highway"], "pts": [[round(x, 1), round(y, 1)] for x, y in q.coords]})
plines = []
for e in ways:
    t = e.get("tags", {})
    if t.get("power") in ("line", "minor_line"):
        ln = LineString([xy(p) for p in e["geometry"]])
        part = ln.intersection(FRAME)
        for q in (list(part.geoms) if hasattr(part, "geoms") else [part]):
            if isinstance(q, LineString) and q.length > 30:
                plines.append({"kind": t["power"], "v": t.get("voltage", ""), "len": round(q.length), "pts": [[round(x, 1), round(y, 1)] for x, y in q.coords]})
subs = []
for e in ways:
    t = e.get("tags", {})
    if t.get("power") == "substation" and "building" not in t:
        pts = [xy(p) for p in e["geometry"]]
        if len(pts) >= 4:
            subs.append(ring(Polygon(pts).buffer(0)))

# ---------------------------------------------------------------- ground texture
# The IGN photo is pixelated over the plant. Replace that area: blur the block colours,
# add grain, then draw service roads and building aprons from OSM.
mask = Image.new("L", (IW, IH), 0)
md = ImageDraw.Draw(mask)
water_u = unary_union([Polygon(w["outer"], w["holes"]).buffer(0) for w in water])
zone = plant.buffer(45).difference(water_u.buffer(-4))
zone = max(polys(zone), key=lambda g: g.area)
md.polygon([px(x, y) for x, y in zone.exterior.coords], fill=255)
mask = mask.filter(ImageFilter.GaussianBlur(5))
soft = img.filter(ImageFilter.GaussianBlur(26))
arr = np.asarray(soft).astype(np.float32)
# pull towards a gravel / concrete tone and flatten saturation a bit
tone = np.array([168, 165, 156], np.float32)
arr = arr * 0.55 + tone * 0.45
rng = np.random.default_rng(7)
grain = rng.normal(0, 7, (IH, IW, 1)).astype(np.float32)
coarse = np.asarray(Image.fromarray(rng.integers(0, 255, (IH // 24 + 1, IW // 24 + 1), dtype=np.uint8)).resize((IW, IH), Image.BICUBIC)).astype(np.float32)[..., None]
arr = np.clip(arr + grain + (coarse - 127) * 0.10, 0, 255).astype(np.uint8)
synth = Image.fromarray(arr)
sd = ImageDraw.Draw(synth, "RGBA")
scale = IW / (XMAX - XMIN)
bld_u = unary_union([Polygon(b["ring"]).buffer(9) for b in buildings if b["in_plant"]])
road_u = unary_union([LineString(r["pts"]).buffer(7) for r in roads])
shore = zone.intersection(water_u.buffer(42)).difference(bld_u).difference(road_u)
rings = unary_union([Point(b["c"]).buffer(b["r"] + 34).difference(Point(b["c"]).buffer(b["r"] + 2)) for b in buildings if b["cls"] == "cooling_tower"]).difference(road_u)
grass_layer = Image.new("RGBA", (IW, IH), (0, 0, 0, 0))
gd = ImageDraw.Draw(grass_layer)
for g in polys(shore) + polys(rings):
    if g.area > 30:
        gd.polygon([px(x, y) for x, y in g.exterior.coords], fill=(86, 98, 70, 190))
grass_layer = grass_layer.filter(ImageFilter.GaussianBlur(3))
synth = Image.alpha_composite(synth.convert("RGBA"), grass_layer).convert("RGB")
sd = ImageDraw.Draw(synth, "RGBA")
for r in roads:
    w = {"service": 6, "unclassified": 7, "tertiary": 8, "residential": 6, "footway": 2, "path": 2, "track": 4}.get(r["kind"], 5)
    pts = [px(x, y) for x, y in r["pts"]]
    sd.line(pts, fill=(96, 97, 99, 235), width=max(2, int(w * scale)), joint="curve")
for b in buildings:
    if b["in_plant"]:
        g = Polygon(b["ring"]).buffer(5)
        sd.polygon([px(x, y) for x, y in g.exterior.coords], fill=(150, 149, 146, 150))
from PIL import ImageEnhance
ground = Image.composite(synth, img, mask)
# the IGN photo is hazy and bluish: a mild grade so the scene does not look washed out
ground = ImageEnhance.Color(ground).enhance(1.16)
ground = ImageEnhance.Contrast(ground).enhance(1.08)
ga = np.asarray(ground).astype(np.float32) * np.array([1.03, 1.02, 0.95], np.float32)
ground = Image.fromarray(np.clip(ga, 0, 255).astype(np.uint8))
ground.save(A / "ground.jpg", quality=88)

random.seed(11)
trees = []
orig = np.asarray(img).astype(np.int32)
def add_tree(x, y, sc, c):
    trees.append([round(x, 1), round(y, 1), round(sc, 1), int(c[0]), int(c[1]), int(c[2])])
minx, miny, maxx, maxy = shore.bounds
tries = 0
while len(trees) < 1500 and tries < 60000:
    tries += 1
    x, y = random.uniform(minx, maxx), random.uniform(miny, maxy)
    if shore.contains(Point(x, y)) and random.random() < 0.55:
        add_tree(x, y, random.uniform(4.6, 8.2), (44 + random.randint(-8, 8), 60 + random.randint(-8, 10), 40 + random.randint(-6, 6)))
n_shore = len(trees)
step = 8.5
yy = YMIN + 20
while yy < YMAX - 20:
    xx = XMIN + 20
    while xx < XMAX - 20:
        x, y = xx + random.uniform(-3.5, 3.5), yy + random.uniform(-3.5, 3.5)
        xx += step
        u, v = px(x, y); u, v = int(u), int(v)
        r, g, b = orig[v, u]
        lum = (r + g + b) / 3
        if g - r >= 8 and lum < 76 and b - g <= 5 and random.random() < 0.7:
            pt = Point(x, y)
            if zone.contains(pt) or water_u.contains(pt):
                continue
            add_tree(x, y, random.uniform(4.2, 7.2), (r * 0.9, g * 0.98, b * 0.74))
    yy += step
print("trees", len(trees), "shore", n_shore)

site = {
    "origin": {"lat": LAT0, "lon": LON0, "mlat": MLAT, "mlon": MLON},
    "frame": [round(XMIN, 1), round(YMIN, 1), round(XMAX, 1), round(YMAX, 1)],
    "plant": ring(plant), "buildings": buildings, "water": water, "centerlines": center,
    "weirs": weirs, "trees": trees, "roads": roads, "power_lines": plines, "substations": subs,
    "credits": "Map data (c) OpenStreetMap contributors (ODbL). Orthophoto (c) IGN BD ORTHO (Licence Ouverte 2.0).",
}
json.dump(site, open(A / "site.json", "w"), separators=(",", ":"))

if "-v" in sys.argv:
    print("frame", site["frame"], "plant area", round(plant.area))
    print("water polys", len(water), [(w["kind"], len(w["outer"]), len(w["holes"])) for w in water][:12])
    print("centerlines", [(len(c), c[0], c[-1]) for c in center])
    print("weirs", len(weirs), "roads", len(roads), "power lines", len(plines), "subs", len(subs))
    import collections
    print(collections.Counter(b["cls"] for b in buildings))
    for b in sorted([b for b in buildings if b["in_plant"]], key=lambda b: -b["area"])[:45]:
        print(b["id"], b["cls"], b["name"][:28], "A", b["area"], "circ", b["circ"], "LxW", b["L"], b["W"], "c", b["c"], "h", b["h"])
