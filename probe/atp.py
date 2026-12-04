import re, json, requests, zipfile, io, os, collections, sys
s = requests.Session(); s.headers["User-Agent"] = "olo-finder (github.com/kanhaolin-ux/olo-finder)"
home = s.get("https://www.alltheplaces.xyz/", timeout=60).text
links = sorted(set(re.findall(r'(?:href|src)="([^"]+)"', home)))
print("HOME LINKS:", [l for l in links if re.search(r"json|zip|run|data|build", l, re.I)][:40])
for js in [l for l in links if l.endswith(".js")][:5]:
    t = s.get(js if js.startswith("http") else "https://www.alltheplaces.xyz/" + js.lstrip("/"), timeout=60).text
    print("JS", js, re.findall(r'https?://[^"\'\s]*(?:json|zip)', t)[:10])
for u in ["https://alltheplaces-data.openaddresses.io/runs/latest.json",
          "https://alltheplaces-data.openaddresses.io/runs/history.json",
          "https://data.alltheplaces.xyz/runs/latest.json",
          "https://data.alltheplaces.xyz/runs/history.json"]:
    try:
        r = s.get(u, timeout=60); print("TRY", u, r.status_code, r.text[:600])
    except Exception as e: print("TRY", u, e)
