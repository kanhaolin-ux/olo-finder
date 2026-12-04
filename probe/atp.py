import json, re, requests, duckdb, os, time, collections
s = requests.Session(); s.headers["User-Agent"] = "olo-finder (github.com/kanhaolin-ux/olo-finder)"
info = s.get("https://data.alltheplaces.xyz/runs/latest.json", timeout=60).json()
for k in ("parquet_url", "output_url"):
    h = s.head(info[k], timeout=60, allow_redirects=True)
    print("HEAD", k, info[k], h.status_code, h.headers.get("content-length"), h.headers.get("content-type"))
url = info["parquet_url"]; t = time.time()
with s.get(url, stream=True, timeout=600) as r, open("atp.parquet", "wb") as f:
    for c in r.iter_content(1 << 20): f.write(c)
print("DL", os.path.getsize("atp.parquet") // 2**20, "MB in", int(time.time() - t), "s")
con = duckdb.connect()
print("SCHEMA", con.sql("DESCRIBE SELECT * FROM 'atp.parquet'").fetchall()[:40])
print("SAMPLE", con.sql("SELECT * FROM 'atp.parquet' LIMIT 1").fetchall())
