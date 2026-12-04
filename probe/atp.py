import json, re, requests
from remotezip import RemoteZip
s = requests.Session(); UA = "olo-finder (github.com/kanhaolin-ux/olo-finder)"; s.headers["User-Agent"] = UA
info = s.get("https://data.alltheplaces.xyz/runs/latest.json", timeout=60).json()
st = s.get(info["stats_url"], timeout=120)
print("STATS", st.status_code, len(st.content), st.text[:1500])
rz = RemoteZip(info["output_url"], headers={"User-Agent": UA}, support_suffix_range=False)
for f in ["output/mod_pizza.geojson", "output/wetzels_pretzels_ca_us.geojson"]:
    fc = json.loads(rz.read(f))
    feats = fc["features"]
    print("FILE", f, len(feats))
    print("PROPS", json.dumps(feats[0]["properties"])[:1200])
    import collections
    print("STATES", collections.Counter((x["properties"].get("addr:country"), x["properties"].get("addr:state")) for x in feats).most_common(8))
