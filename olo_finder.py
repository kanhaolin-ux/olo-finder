#!/usr/bin/env python3
"""
olo_finder.py - Discover restaurant ordering sites powered by Olo.

Discovery sources (each optional):
  1. crt.sh certificate-transparency logs  -> every public hostname ending in .olo.com
  2. Common Crawl URL index               -> URLs crawled under *.olo.com
  3. Your own list of restaurant domains  -> checks order./online. subdomains whose
                                             DNS CNAME points at Olo, plus the page HTML
                                             (catches white-label sites with no "olo" in the URL)

Every candidate is then verified by fetching the page and looking for Olo fingerprints.
Results go to a CSV.

Usage:
  pip install requests dnspython
  python olo_finder.py                          # crt.sh + Common Crawl
  python olo_finder.py --domains brands.txt     # also check your own domain list
  python olo_finder.py --no-verify              # discovery only, no page fetches
  python olo_finder.py --out olo_sites.csv --workers 8 --delay 0.5
"""
import argparse
import csv
import json
import re
import sys
import io
import os
import time
import urllib.robotparser
from datetime import date, datetime, timezone
import html as html_lib
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse

import requests

try:
    import dns.resolver  # optional, for CNAME checks
except ImportError:
    dns = None

BOT_NAME = "OloFinder"
UA = f"Mozilla/5.0 (compatible; {BOT_NAME}/1.1; +https://github.com/kanhaolin-ux/olo-finder)"
OLO_SUFFIXES = ["olo.com"]

# Hostnames that belong to Olo itself rather than to a restaurant.
OLO_CORPORATE = {
    "olo.com", "www.olo.com", "www2.olo.com", "blog.olo.com", "status.olo.com",
    "support.olo.com", "developer.olo.com", "investors.olo.com", "careers.olo.com",
    "api.olo.com", "docs.olo.com", "help.olo.com", "partners.olo.com",
}
CORPORATE_PATTERNS = re.compile(
    r"^(www\d*|api|cdn|static|assets|mail|email|smtp|vpn|sso|auth|login|admin|dev|"
    r"staging|stage|qa|test|sandbox|uat|internal|status|docs|support|help|blog|"
    r"jira|wiki|git|ci|grafana|kibana)[\.-]", re.I)

# Page markers that indicate an Olo-powered ordering site. Edit to taste.
FINGERPRINTS = [
    r"olo\.com", r"olocdn", r"powered by olo", r"olo-serve", r"olopay",
    r"\bOlo\b.{0,40}ordering", r"/menu/[a-z0-9-]+",
]
FP_RE = re.compile("|".join(FINGERPRINTS), re.I)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
OG_SITE_RE = re.compile(r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=(["\'])(?P<v>.*?)\1', re.I)
MENU_SLUG_RE = re.compile(r"/menu/([a-z0-9][a-z0-9-]+)", re.I)

session = requests.Session()
session.headers["User-Agent"] = UA


# ---------------------------------------------------------------- discovery
def from_crtsh(suffix):
    """All hostnames on certificates issued for *.suffix."""
    url = f"https://crt.sh/?q=%25.{suffix}&output=json"
    hosts = set()
    for attempt in range(3):
        try:
            r = session.get(url, timeout=120)
            r.raise_for_status()
            for row in r.json():
                for name in row.get("name_value", "").split("\n"):
                    name = name.strip().lower().lstrip("*.")
                    if name.endswith(suffix):
                        hosts.add(name)
            break
        except Exception as e:
            print(f"  crt.sh attempt {attempt + 1} failed: {e}", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
    print(f"[crt.sh] {len(hosts)} hostnames under {suffix}")
    return hosts


def from_commoncrawl(suffix, max_indexes=3, limit=50000):
    """Hostnames and /menu/ slugs from the latest Common Crawl indexes."""
    hosts, urls = set(), set()
    try:
        idx = session.get("https://index.commoncrawl.org/collinfo.json", timeout=30).json()
    except Exception as e:
        print(f"[commoncrawl] could not list indexes: {e}", file=sys.stderr)
        return hosts, urls
    for coll in idx[:max_indexes]:
        api = coll["cdx-api"]
        r = None
        for attempt in range(3):
            try:
                r = session.get(api, params={"url": f"*.{suffix}", "output": "json",
                                             "fl": "url", "limit": limit}, timeout=180)
                if r.status_code == 200:
                    break
                print(f"  commoncrawl {coll['id']} HTTP {r.status_code}, retrying", file=sys.stderr)
            except Exception as e:
                print(f"  commoncrawl {coll['id']} attempt {attempt + 1}: {e}", file=sys.stderr)
            time.sleep(10 * (attempt + 1))
        try:
            if r is None or r.status_code != 200:
                continue
            for line in r.text.splitlines():
                try:
                    u = json.loads(line)["url"]
                except Exception:
                    continue
                h = urlparse(u).hostname
                if h:
                    hosts.add(h.lower())
                    urls.add(u)
        except Exception as e:
            print(f"[commoncrawl] {coll['id']} failed: {e}", file=sys.stderr)
    print(f"[commoncrawl] {len(hosts)} hostnames, {len(urls)} URLs under {suffix}")
    return hosts, urls


def cname_chain(host):
    if dns is None:
        return []
    chain, cur = [], host
    for _ in range(5):
        try:
            ans = dns.resolver.resolve(cur, "CNAME")
            cur = str(ans[0].target).rstrip(".").lower()
            chain.append(cur)
        except Exception:
            break
    return chain


def from_domain_list(path):
    """For each brand domain, try common ordering subdomains."""
    prefixes = ["order", "online", "orders", "ordering", "order-online", "eat", "www"]
    out = {}
    domains = [l.strip().lower() for l in open(path) if l.strip() and not l.startswith("#")]
    for d in domains:
        d = re.sub(r"^https?://", "", d).split("/")[0]
        for p in prefixes:
            host = f"{p}.{d}"
            chain = cname_chain(host)
            if any("olo" in c for c in chain):
                out[host] = "cname:" + " > ".join(chain)
            else:
                out.setdefault(host, "domain-list")
    print(f"[domains] {len(domains)} brands -> {len(out)} hostnames to check")
    return out


# ------------------------------------------------------------- filtering
INTERNAL_LABEL_RE = re.compile(
    r"(^|-)(api|apis|eks|live|dispatch|dispatchmock|checkout|app|apps|vpn|openvpn|sslvpn|sftp|"
    r"sms|webhook|webhooks|callback|tableau|looker|cms|trust|webinars|partners|success|serve|"
    r"whitelabel|delivery|core|ops|conductor|shortlink|examples|rails|rms|print|fallback|"
    r"parked|legacy|pos|invoice|config|configapi|mcp|groove|ai|assist|voice|teamtest|"
    r"switchboard|kitchen|menuintegration|faxcallback|ivrcallback|smscallback|expo|olo|olopay|"
    r"admin|dashboard|portal|internal|demo|"
    r"gomobo)(-|$)", re.I)
SHORT_INTERNAL = {"m", "my", "sl", "new"}


def is_restaurant_candidate(host):
    if host in OLO_CORPORATE:
        return False
    if host.endswith(".olo.com"):
        labels = host[:-len(".olo.com")].split(".")
        if len(labels) > 1:            # x.api.olo.com, x.apps.olo.com ... are infrastructure
            return False
        label = labels[0]
        if label in SHORT_INTERNAL or INTERNAL_LABEL_RE.search(label):
            return False
        return True
    label = host.split(".")[0]
    if CORPORATE_PATTERNS.match(host) or CORPORATE_PATTERNS.match(label + "."):
        return False
    return True


def brand_from_host(host):
    """'chuys.olo.com' -> 'chuys'; 'order.chuys.com' -> 'chuys'."""
    parts = host.split(".")
    if host.endswith(".olo.com") and len(parts) >= 3:
        return parts[0] if parts[0] not in ("order", "online") else parts[1]
    return parts[-2] if len(parts) >= 2 else host


# ---------------------------------------------------------------- verify
def robots_allows(host):
    """True if the site's robots.txt lets this tool fetch its home page."""
    rp = urllib.robotparser.RobotFileParser()
    try:
        r = session.get(f"https://{host}/robots.txt", timeout=15)
        if r.status_code in (401, 403):
            return False
        if r.status_code >= 400:
            return True          # no robots.txt means no restrictions
        rp.parse(r.text.splitlines())
        return rp.can_fetch(BOT_NAME, f"https://{host}/")
    except Exception:
        return False             # can't read the rules: stay away


def verify(host, delay, cached=None):
    time.sleep(delay)
    row = {"host": host, "url": f"https://{host}/", "status": "", "final_url": "",
           "olo_confirmed": False, "evidence": "", "site_name": "", "title": "",
           "menu_locations": 0, "category": "Unreachable", "brand_site": ""}
    if not robots_allows(host):
        if cached:
            keep = {k: v for k, v in cached.items() if k in row or k == "last_checked"}
            keep["checked"] = "cached (robots.txt)"
            if (urlparse(keep.get("final_url") or "").hostname or "") == "parked.olo.com":
                keep["category"] = "Inactive (Olo placeholder)"
            return {**row, **keep}
        row.update(category="Not checked", checked="skipped (robots.txt)")
        return row
    row["checked"] = "live"
    row["last_checked"] = date.today().isoformat()
    try:
        r = session.get(row["url"], timeout=20, allow_redirects=True)
        row["status"] = r.status_code
        row["final_url"] = r.url
        html = r.text[:400000]
        hits = sorted({m.group(0).lower()[:60] for m in FP_RE.finditer(html)})[:5]
        redirected_to_olo = "olo.com" in urlparse(r.url).netloc
        row["olo_confirmed"] = bool(hits) or redirected_to_olo
        row["evidence"] = "; ".join(hits) or ("redirect to olo" if redirected_to_olo else "")
        if (m := OG_SITE_RE.search(html)):
            row["site_name"] = m.group("v").strip()
        if (m := TITLE_RE.search(html)):
            row["title"] = re.sub(r"\s+", " ", m.group(1)).strip()[:150]
        row["menu_locations"] = len(set(MENU_SLUG_RE.findall(html)))
        row["site_name"] = html_lib.unescape(row["site_name"])
        row["title"] = html_lib.unescape(row["title"])
        row["category"] = classify(host, r.status_code, r.url, row["title"], html, row["olo_confirmed"])
        final_host = (urlparse(r.url).hostname or "").lower()
        if final_host and not final_host.endswith("olo.com") and final_host != host:
            row["brand_site"] = final_host
    except Exception as e:
        row["status"] = f"error: {type(e).__name__}"
    return row


PLACEHOLDER = "nothing to see here"
BOT_WALL = ("just a moment", "attention required", "access denied")


def classify(host, status, final_url, title, html, olo_hit):
    t = (title or "").lower()
    final_host = (urlparse(final_url).hostname or "").lower()
    if status in (403, 429, 503) or any(b in t for b in BOT_WALL):
        return "Active (blocks automated checks)"
    if status >= 400:
        return "Unreachable"
    if final_host == "parked.olo.com" or PLACEHOLDER in t or PLACEHOLDER in html[:5000].lower():
        return "Inactive (Olo placeholder)"
    if final_host and not final_host.endswith("olo.com") and final_host != host:
        return "Redirects to brand site"
    if host.endswith(".olo.com"):
        return "Active ordering site" if t else "Unclear"
    return "Active ordering site" if olo_hit else "Not Olo"


# ------------------------------------------------------- location data
US_STATES = set("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV "
                "NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY PR".split())
norm = lambda x: re.sub(r"[^a-z0-9]", "", (x or "").lower())
NAME_NOISE = re.compile(r"(?i)\b(catering|online ordering|ordering|order online|restaurants?|usa|us)\b|\(.*?\)")


FOOD_AMENITY = {"restaurant", "fast_food", "cafe", "ice_cream", "bar", "pub", "food_court", "biergarten"}
FOOD_SHOP = {"bakery", "pastry", "confectionery", "coffee", "tea", "deli", "ice_cream", "beverages", "chocolate"}


def is_food_place(p):
    return p.get("amenity") in FOOD_AMENITY or p.get("shop") in FOOD_SHOP or bool(p.get("cuisine"))


def _keys_for(row):
    keys = set()
    for raw in (row.get("brand_guess"), row.get("site_name")):
        k = norm(NAME_NOISE.sub(" ", raw or ""))
        k = re.sub(r"(catering\d*|cater|online|ordering|order|usa)$", "", k)
        if len(k) >= 4:
            keys.add(k)
    return keys


def add_locations(rows):
    """Location counts and states from All The Places (open data, CC0)."""
    try:
        info = session.get("https://data.alltheplaces.xyz/runs/latest.json", timeout=60).json()
    except Exception as e:
        print(f"[locations] All The Places unavailable: {e}", file=sys.stderr)
        return None
    rz = None
    from remotezip import RemoteZip
    for attempt in range(3):  # partial downloads first: only the files we need
        try:
            rz = RemoteZip(info["output_url"], headers={"User-Agent": UA}, support_suffix_range=False)
            break
        except Exception as e:
            print(f"  partial download attempt {attempt + 1} failed: {e}", file=sys.stderr)
            time.sleep(20 * (attempt + 1))
    if rz is None:  # fall back to downloading the whole archive (~3-4 GB)
        import tempfile, zipfile
        try:
            path = os.path.join(tempfile.gettempdir(), "alltheplaces.zip")
            print("  downloading the full All The Places archive...", file=sys.stderr)
            with session.get(info["output_url"], stream=True, timeout=1800) as r, open(path, "wb") as f:
                r.raise_for_status()
                for chunk in r.iter_content(8 << 20):
                    f.write(chunk)
            rz = zipfile.ZipFile(path)
        except Exception as e:
            print(f"[locations] All The Places unavailable: {e}", file=sys.stderr)
            return None
    files = [n for n in rz.namelist() if n.endswith(".geojson")]
    spiders = {}
    for n in files:
        base = n.rsplit("/", 1)[-1][:-len(".geojson")]
        key = base
        while re.search(r"_[a-z]{2}$", key):
            key = key[:-3]
        spiders.setdefault(norm(key), []).append(n)
    cache = {}

    def read(fname):
        if fname not in cache:
            try:
                cache[fname] = json.loads(rz.read(fname)).get("features", [])
            except Exception as e:
                print(f"  could not read {fname}: {e}", file=sys.stderr)
                cache[fname] = []
        return cache[fname]

    matched = 0
    groups = {}  # dataset name -> [[lat, lon, city, state, zip], ...]
    for r in rows:
        keys = _keys_for(r)
        if any("canada" in k for k in keys):
            continue  # Canadian brand sites: US counts would be wrong
        exact = next((k for k in keys if k in spiders), None)
        loose = [] if exact else [sk for k in keys if len(k) >= 6 for sk in spiders
                                  if len(sk) >= 6 and (sk.startswith(k) or k.startswith(sk))]
        hit, states, brand = None, {}, ""
        for cand in ([exact] if exact else sorted(set(loose), key=len)):
            feats = [f for fname in spiders[cand] for f in read(fname)]
            food = [f for f in feats if is_food_place(f.get("properties") or {})]
            if not feats or len(food) < 0.5 * len(feats):
                continue  # not a restaurant dataset (e.g. a city's tree inventory)
            b = norm(next(((f.get("properties") or {}).get("brand") for f in food
                           if (f.get("properties") or {}).get("brand")), ""))
            if not exact and b and not any(b.startswith(k) or k.startswith(b) for k in keys):
                continue  # loose name match, but the brand inside the data disagrees
            hit = cand
            break
        if not hit:
            continue
        pts = []
        for fname in spiders[hit]:
            for f in read(fname):
                p = f.get("properties") or {}
                st = (p.get("addr:state") or "").upper().strip()
                country = (p.get("addr:country") or "").upper()
                if country not in ("", "US") or (country == "" and st not in US_STATES):
                    continue
                if st not in US_STATES:
                    st = "?"
                states[st] = states.get(st, 0) + 1
                brand = brand or p.get("brand") or ""
                lat = lon = None
                g = f.get("geometry") or {}
                if g.get("type") == "Point" and len(g.get("coordinates") or []) >= 2:
                    lon, lat = g["coordinates"][:2]
                    lat, lon = round(float(lat), 4), round(float(lon), 4)
                city = re.sub(r"\s+", " ", (p.get("addr:city") or "").strip()).title()
                zipc = re.sub(r"[^0-9]", "", p.get("addr:postcode") or "")[:5]
                pts.append([lat, lon, city, st, zipc])
        if not states:
            continue
        matched += 1
        r["locations"] = sum(states.values())
        r["state_counts"] = dict(sorted(states.items(), key=lambda kv: -kv[1]))
        r["states"] = "; ".join(f"{k} {v}" for k, v in r["state_counts"].items())
        r["location_brand"] = brand
        r["location_source"] = f"All The Places ({hit})"
        r["location_group"] = hit
        groups[hit] = pts
    print(f"[locations] US location data for {matched} of {len(rows)} brands "
          f"from All The Places run {info.get('run_id')}")
    return info.get("run_id"), groups


def zip_county_map(path):
    """ZIP -> county FIPS (the county holding most of the ZIP's land), from the Census Bureau's
    2020 ZCTA-to-county relationship file (public domain). Cached in `path`."""
    if os.path.exists(path):
        return json.load(open(path))
    url = "https://www2.census.gov/geo/docs/maps-data/data/rel2020/zcta520/tab20_zcta520_county20_natl.txt"
    try:
        r = session.get(url, timeout=300)
        r.raise_for_status()
        lines = r.text.splitlines()
        head = [h.strip().upper() for h in lines[0].lstrip("\ufeff").split("|")]
        i_zip = next(i for i, h in enumerate(head) if h.startswith("GEOID_ZCTA5"))
        i_cty = next(i for i, h in enumerate(head) if h.startswith("GEOID_COUNTY"))
        i_area = next(i for i, h in enumerate(head) if h.startswith("AREALAND_PART"))
        best = {}
        for line in lines[1:]:
            c = line.split("|")
            z, cty = c[i_zip].strip(), c[i_cty].strip()
            if not z or not cty:
                continue
            area = float(c[i_area] or 0)
            if z not in best or area > best[z][1]:
                best[z] = (cty, area)
        out = {z: v[0] for z, v in best.items()}
        with open(path, "w") as f:
            json.dump(out, f, separators=(",", ":"))
        print(f"[counties] {len(out)} ZIPs mapped to counties")
        return out
    except Exception as e:
        print(f"[counties] could not build ZIP-to-county map: {e}", file=sys.stderr)
        return {}


def tag_counties(groups, zip_county, zip_points):
    """Add each location's county FIPS. Uses its ZIP, or the nearest ZIP centre when it has none."""
    grid = {}
    for z, (la, lo) in zip_points.items():
        if z in zip_county:
            grid.setdefault((int(la * 4), int(lo * 4)), []).append((la, lo, z))

    def nearest_zip(la, lo):
        gx, gy = int(la * 4), int(lo * 4)
        cands = [p for dx in (-1, 0, 1) for dy in (-1, 0, 1) for p in grid.get((gx + dx, gy + dy), [])]
        if not cands:
            return None
        return min(cands, key=lambda p: (p[0] - la) ** 2 + ((p[1] - lo) * 0.8) ** 2)[2]

    tagged = total = 0
    for pts in groups.values():
        for pt in pts:
            total += 1
            z = pt[4] if len(pt) > 4 else ""
            cty = zip_county.get(z, "")
            if not cty and pt[0] is not None:
                nz = nearest_zip(pt[0], pt[1])
                cty = zip_county.get(nz, "") if nz else ""
            pt[5:] = [cty]
            tagged += bool(cty)
    print(f"[counties] {tagged} of {total} locations tagged with a county")


def write_zip_centroids(path):
    """US ZIP code centre points from the Census Bureau gazetteer (public domain)."""
    if os.path.exists(path):
        return
    import zipfile
    url = "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2020_Gazetteer/2020_Gaz_zcta_national.zip"
    try:
        r = session.get(url, timeout=300)
        r.raise_for_status()
        z = zipfile.ZipFile(io.BytesIO(r.content))
        text = z.read(z.namelist()[0]).decode("utf-8", "replace").splitlines()
        head = [h.strip() for h in text[0].split("\t")]
        i_zip, i_lat, i_lon = head.index("GEOID"), head.index("INTPTLAT"), head.index("INTPTLONG")
        out = {}
        for line in text[1:]:
            c = line.split("\t")
            out[c[i_zip].strip()] = [round(float(c[i_lat]), 3), round(float(c[i_lon]), 3)]
        with open(path, "w") as f:
            json.dump(out, f, separators=(",", ":"))
        print(f"[zips] {len(out)} ZIP centre points written")
    except Exception as e:
        print(f"[zips] could not build ZIP file: {e}", file=sys.stderr)


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="olo_restaurants.csv")
    ap.add_argument("--domains", help="text file of restaurant brand domains, one per line")
    ap.add_argument("--no-crtsh", action="store_true")
    ap.add_argument("--no-commoncrawl", action="store_true")
    ap.add_argument("--no-verify", action="store_true", help="skip fetching pages")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--delay", type=float, default=0.5, help="seconds between requests per worker")
    ap.add_argument("--max", type=int, default=0, help="cap hosts to verify (0 = all)")
    ap.add_argument("--json", help="also write results as JSON (for the web page)")
    ap.add_argument("--known", help="file of every hostname found so far; read and updated each run")
    ap.add_argument("--previous", help="earlier JSON results, reused for sites whose robots.txt asks bots to stay out")
    ap.add_argument("--no-locations", action="store_true", help="skip All The Places location data")
    ap.add_argument("--locations-json", help="write every location (city, state, ZIP, coordinates) here")
    ap.add_argument("--zips-json", help="write US ZIP centre points here (once) for nearby search")
    ap.add_argument("--county-map", help="cache file for the Census ZIP-to-county map; tags locations with counties")
    args = ap.parse_args()

    found = {}  # host -> source
    menu_slugs = {}  # host -> set of /menu/ slugs seen in Common Crawl
    for suffix in OLO_SUFFIXES:
        if not args.no_crtsh:
            for h in from_crtsh(suffix):
                found.setdefault(h, "crt.sh")
        if not args.no_commoncrawl:
            hosts, urls = from_commoncrawl(suffix)
            for h in hosts:
                found.setdefault(h, "commoncrawl")
            for u in urls:
                p = urlparse(u)
                if (m := MENU_SLUG_RE.search(p.path)):
                    menu_slugs.setdefault(p.hostname.lower(), set()).add(m.group(1).lower())
    if args.domains:
        for h, src in from_domain_list(args.domains).items():
            found.setdefault(h, src)
    if args.known:
        try:
            prev = [l.strip() for l in open(args.known) if l.strip() and not l.startswith("#")]
        except FileNotFoundError:
            prev = []
        for h in prev:
            found.setdefault(h, "earlier run")
        print(f"[known] {len(prev)} hostnames from earlier runs")
        with open(args.known, "w") as f:
            f.write("# Every hostname found so far. Rechecked on each run; safe to edit.\n")
            f.write("\n".join(sorted(found)) + "\n")

    candidates = sorted(h for h in found if is_restaurant_candidate(h))
    print(f"\n{len(found)} hostnames found, {len(candidates)} look like restaurant sites")
    if args.max:
        candidates = candidates[:args.max]

    previous, prev_date = {}, ""
    if args.previous:
        try:
            pj = json.load(open(args.previous))
            prev_date = (pj.get("generated_at") or "")[:10]
            for r in pj.get("rows", []):
                r.setdefault("last_checked", r.get("last_checked") or prev_date)
                previous[r["host"]] = r
            print(f"[previous] {len(previous)} earlier results loaded")
        except FileNotFoundError:
            pass

    rows = []
    if args.no_verify:
        rows = [{"host": h, "url": f"https://{h}/"} for h in candidates]
    else:
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futs = {ex.submit(verify, h, args.delay, previous.get(h)): h for h in candidates}
            for i, f in enumerate(as_completed(futs), 1):
                rows.append(f.result())
                if i % 50 == 0:
                    print(f"  verified {i}/{len(candidates)}")

    for r in rows:
        h = r["host"]
        r["source"] = found[h]
        r["brand_guess"] = brand_from_host(h)
        r["cc_menu_locations"] = len(menu_slugs.get(h, ()))
        r["sample_location_slugs"] = ", ".join(sorted(menu_slugs.get(h, ()))[:5])

    atp_run, groups = (None, {}) if args.no_locations else (add_locations(rows) or (None, {}))
    if not args.no_locations and atp_run is None and previous:
        keep = ("locations", "states", "state_counts", "location_brand", "location_source", "location_group")
        for r in rows:
            old = previous.get(r["host"]) or {}
            for k in keep:
                if old.get(k) and not r.get(k):
                    r[k] = old[k]
        print("[locations] source unavailable; kept location data from the previous run")
    if args.zips_json:
        write_zip_centroids(args.zips_json)
    if groups and args.county_map:
        zc = zip_county_map(args.county_map)
        zp = json.load(open(args.zips_json)) if args.zips_json and os.path.exists(args.zips_json) else {}
        if zc:
            tag_counties(groups, zc, zp)
    if args.locations_json and groups:
        with open(args.locations_json, "w", encoding="utf-8") as f:
            json.dump({"run": atp_run, "groups": groups}, f, separators=(",", ":"))
        print(f"[locations] {sum(len(v) for v in groups.values())} locations written to {args.locations_json}")
    checked = {}
    for r in rows:
        checked[r.get("checked", "")] = checked.get(r.get("checked", ""), 0) + 1
    print(f"[checks] {checked}")

    order = ["Active ordering site", "Redirects to brand site", "Active (blocks automated checks)",
             "Not checked", "Inactive (Olo placeholder)", "Unclear", "Unreachable", "Not Olo"]
    rows = [r for r in rows if r.get("category") != "Not Olo"]
    rows.sort(key=lambda r: (order.index(r.get("category", "Unclear")) if r.get("category") in order else 9, r["host"]))
    fields = ["brand_guess", "site_name", "category", "host", "url", "brand_site", "final_url", "source", "status",
              "olo_confirmed", "evidence", "title", "locations", "states", "location_brand",
              "location_source", "location_group", "checked", "last_checked", "menu_locations",
              "cc_menu_locations", "sample_location_slugs"]
    with open(args.out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    ACTIVE = {"Active ordering site", "Redirects to brand site", "Active (blocks automated checks)"}
    confirmed = sum(1 for r in rows if r.get("category") in ACTIVE)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"generated_at": datetime.now(timezone.utc).isoformat(timespec="minutes"),
                       "total": len(rows), "confirmed": confirmed, "active": confirmed,
                       "locations_run": atp_run,
                       "rows": [{**{k: r.get(k, "") for k in fields},
                                 "state_counts": r.get("state_counts", {})} for r in rows]}, f)
    print(f"\nWrote {len(rows)} rows to {args.out} ({confirmed} active Olo brands)")


if __name__ == "__main__":
    main()
