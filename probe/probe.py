import re, requests, json
s = requests.Session(); s.headers["User-Agent"] = "Mozilla/5.0 (compatible; OloFinder/1.0)"
hosts = ["modpizza.olo.com", "deltaco.olo.com", "order.cpk.com", "twinpeaks.olo.com", "originaltommys.olo.com"]
paths = ["/robots.txt", "/sitemap.xml", "/locations", "/locations/ca"]
for h in hosts:
    for p in paths:
        try:
            r = s.get(f"https://{h}{p}", timeout=20)
            t = r.text
            links = sorted(set(re.findall(r'href="(/[^"]{0,80})"', t)))[:25]
            print(f"\n=== {h}{p} -> {r.status_code} {r.url} len={len(t)} ctype={r.headers.get('content-type')}")
            print("LINKS:", links)
            print("SNIP:", re.sub(r"\s+", " ", t[:1500]))
            for m in re.findall(r'(https?://[^"\'\s]*api[^"\'\s]{0,80})', t)[:8]: print("API?", m)
        except Exception as e:
            print(f"=== {h}{p} ERROR {e}")
