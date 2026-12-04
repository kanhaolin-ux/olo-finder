import json, re, requests, time, collections
from remotezip import RemoteZip
s = requests.Session(); s.headers["User-Agent"] = "olo-finder (github.com/kanhaolin-ux/olo-finder)"
info = s.get("https://data.alltheplaces.xyz/runs/latest.json", timeout=60).json()
t = time.time()
try:
    rz = RemoteZip(info["output_url"], headers={"User-Agent": s.headers["User-Agent"]}, support_suffix_range=False)
    print("MODE range reads")
except Exception as e:
    print("MODE full download because", type(e).__name__, e)
    import zipfile
    with s.get(info["output_url"], stream=True, timeout=1800) as r, open("atp.zip", "wb") as f:
        for c in r.iter_content(8 << 20): f.write(c)
    rz = zipfile.ZipFile("atp.zip")
names = [n for n in rz.namelist() if n.endswith(".geojson")]
print("FILES", len(names), names[:5], "listed in", int(time.time() - t), "s")
norm = lambda x: re.sub(r"[^a-z0-9]", "", (x or "").lower())
spiders = {}
for n in names:
    base = n.rsplit("/", 1)[-1][:-8]
    key = re.sub(r"_(us|usa|ca|us_ca|ca_us|pr)$", "", base)
    spiders.setdefault(norm(key), []).append(n)
d = json.load(open("public/data.json"))
ACTIVE = {"Active ordering site", "Redirects to brand site", "Active (blocks automated checks)"}
brands = [r for r in d["rows"] if r.get("category") in ACTIVE]
hit, miss = [], []
for r in brands:
    cands = {norm(r["brand_guess"]), norm(re.sub(r"(?i)\bcatering\b", "", r.get("site_name") or "")),
             norm(r["brand_guess"]).replace("catering", "")}
    m = next((spiders[c] for c in cands if c in spiders), None)
    (hit if m else miss).append((r["host"], r.get("site_name"), m))
print("COVERAGE", len(hit), "of", len(brands))
print("HITS", [(h, n, m[0].rsplit('/',1)[-1]) for h, n, m in hit][:60])
print("MISS", [n or h for h, n, _ in miss][:80])
if hit:
    f = hit[0][2][0]
    with rz.open(f) as fh:
        lines = fh.read().decode().splitlines()
    print("SAMPLEFILE", f, len(lines), "lines; first:", lines[0][:300])
    feat = json.loads(lines[1]) if not lines[0].lstrip().startswith('{"type": "FeatureCollection"') else json.loads("\n".join(lines))["features"][0]
    print("PROPS", json.dumps(feat.get("properties"))[:1500])
