"""Bundle the dashboard into one offline HTML file: twin/dist/heatwave-control-room.html.

Inlines the styles, the scripts (three.js and its add-ons as data URLs in the import map),
every JSON data file and the ground texture. Run again whenever data or code changes.
"""
import base64
import json
import re
from pathlib import Path

R = Path(__file__).resolve().parents[1]


def b64(path, mime):
    return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode()


def load(path):
    return json.loads(path.read_text()) if path.exists() else None


html = (R / "src/index.html").read_text()
css = (R / "src/style.css").read_text()
imports = {
    "three": b64(R / "vendor/three.module.min.js", "text/javascript"),
    "three/addons/OrbitControls.js": b64(R / "vendor/OrbitControls.js", "text/javascript"),
    "three/addons/Sky.js": b64(R / "vendor/Sky.js", "text/javascript"),
    "three/addons/BufferGeometryUtils.js": b64(R / "vendor/BufferGeometryUtils.js", "text/javascript"),
}
data = {
    "site": load(R / "assets/site.json"), "france": load(R / "assets/france.json"),
    "replay": load(R / "data/replay.json"), "model": load(R / "data/model.json"), "specs": load(R / "data/specs.json"),
    "national": load(R / "data/national.json"), "forecasts": load(R / "data/forecasts.json"),
    "advisories": load(R / "data/advisories.json"),
    "weather": load(R / "data/weather.json"),
    "ground": b64(R / "assets/ground.jpg", "image/jpeg"),
}
missing = [k for k, v in data.items() if v is None]
html = html.replace('<link rel="stylesheet" href="style.css">', f"<style>\n{css}\n</style>")
html = re.sub(r'<script type="importmap">.*?</script>', lambda m: '<script type="importmap">' + json.dumps({"imports": imports}) + "</script>\n<script>window.__TWIN_DATA__ = "
              + json.dumps(data, separators=(",", ":")).replace("</", "<\\/") + ";</script>", html, flags=re.S)
for name in ("app.js", "dash.js"):
    js = (R / "src" / name).read_text().replace("</script", "<\\/script")
    html = html.replace(f'<script type="module" src="{name}"></script>', '<script type="module">\n' + js + '\n</script>')
out = R / "dist/heatwave-control-room.html"
out.parent.mkdir(exist_ok=True)
out.write_text(html)
print(f"wrote {out} ({out.stat().st_size / 1e6:.1f} MB)", "| missing data:", missing or "none")
