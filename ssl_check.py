"""
SchoolSite Locator status check (prototype)

Discovers each SchoolSite Locator widget in an Experience Builder app, reads its
sample address, geocodes it with the widget's own locator, then runs the same
SSL_API locationQuery the widget runs and confirms schools come back.

Also checks every map service in the services root whose name starts with
"ssl_": the service must answer its metadata request AND draw a small map image
(the draw step proves the service can actually reach its data, not just respond).

Usage:
    python ssl_check.py                      (representative apps from sweep.py)
    python ssl_check.py <app url> [<app url> ...]   (specific apps)

No third-party packages needed (standard library only).
"""

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

WIDGET_URI = "SchoolSiteLocator_ExB_Widget"
TIMEOUT = 20          # seconds before a request counts as failed
SLOW_MS = 3000        # slower than this = "degraded"
HEADERS = {"User-Agent": "SSL-StatusCheck/0.2"}
# Geocoded sample-address points are cached here so scheduled checks don't wake
# the geocode services (min instances 0). Re-geocoded only when the address changes.
CACHE_FILE = os.environ.get("SSL_CHECK_CACHE",
                            os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                         "ssl_check_cache.json"))
WORLD_GEOCODER = ("https://geocode-api.arcgis.com/arcgis/rest/services/World/"
                  "GeocodeServer/findAddressCandidates")
# Optional: an Esri API key just for the checker. If unset, each app's own key
# (esriAPI in the widget config) is used, as the widget itself does.
CHECKER_ESRI_KEY = os.environ.get("SSL_CHECK_ESRI_KEY", "")
# Widgets with these district codes are skipped entirely (e.g. Crandall template
# leftovers - no longer a client). Matched as a prefix, case-insensitive.
SKIP_DISTRICT_PREFIXES = ("crandall",)
SERVICES_ROOT = "https://www.schoolsitelocator.com/server/rest/services"
SERVICE_PREFIX = "ssl_"
# Services we expect to exist. If one vanishes from the directory (deleted or
# unpublished) it is reported as an outage instead of silently dropping off.
EXPECTED_SERVICES = [
    "ssl_AB", "ssl_CC", "ssl_DE", "ssl_Demo", "ssl_FH", "ssl_IM",
    "ssl_NR", "ssl_rivKernCounty", "ssl_SS", "ssl_texas", "ssl_TZ",
]


def get(url, params=None, headers=None):
    """GET a URL, return (body_text, elapsed_ms). Raises on HTTP/network errors."""
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    start = time.perf_counter()
    req = urllib.request.Request(url, headers={**HEADERS, **(headers or {})})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    return body, round((time.perf_counter() - start) * 1000)


def load_app_config(app_url):
    """Read index.html, follow its <base href> (e.g. ./cdn/2/), load config.json."""
    app_url = app_url.rstrip("/") + "/"
    html, ms = get(app_url)
    m = re.search(r'<base\s+href="([^"]+)"', html)
    base = urllib.parse.urljoin(app_url, m.group(1) if m else "./")
    body, _ = get(urllib.parse.urljoin(base, "config.json"))
    return json.loads(body), ms


def _page_widgets(config, page_id):
    """Widget ids placed on one page, including ones nested in containers
    (sidebars, accordions, sections/views) and the header/footer if shown."""
    layouts = config.get("layouts") or {}
    widgets = config.get("widgets") or {}
    sections = config.get("sections") or {}
    views = config.get("views") or {}
    page = (config.get("pages") or {}).get(page_id) or {}
    todo = list((page.get("layout") or {}).values())
    for part in ("header", "footer"):
        if page.get(part):
            todo += list(((config.get(part) or {}).get("layout") or {}).values())
    seen_layouts, found = set(), set()
    while todo:
        lid = todo.pop()
        if lid in seen_layouts:
            continue
        seen_layouts.add(lid)
        for el in ((layouts.get(lid) or {}).get("content") or {}).values():
            if el.get("isPending"):
                continue
            wid = el.get("widgetId")
            if wid and wid not in found:
                found.add(wid)
                for sizes in ((widgets.get(wid) or {}).get("layouts") or {}).values():
                    todo += list(sizes.values())
            sid = el.get("sectionId")
            if sid:
                for vid in (sections.get(sid) or {}).get("views", []):
                    todo += list(((views.get(vid) or {}).get("layout") or {}).values())
    return found


def _default_page(config):
    pages = config.get("pages") or {}
    for pid, p in pages.items():
        if p.get("isDefault"):
            return pid
    for entry in config.get("pageStructure") or []:     # first page in the page list
        pid = next(iter(entry), None) if isinstance(entry, dict) else entry
        if pid in pages:
            return pid
    return next(iter(pages), None)


def _pages_linked_from(config, widget_id, visible_pages):
    """Pages a family can navigate to from this widget: a navigation menu lists
    every visible page; buttons/links can point at one specific page."""
    w = (config.get("widgets") or {}).get(widget_id) or {}
    cfg = w.get("config") or {}
    if "/menu" in w.get("uri", "") and cfg.get("type", "nav") == "nav":
        return set(visible_pages)
    text = json.dumps(cfg)
    if "PAGE" not in text:
        return set()
    return {pid for pid in visible_pages
            if f'"{pid}"' in text or f"%22{pid}%22" in text or f'\\"{pid}\\"' in text}


def reachable_pages(config):
    """Pages a family can actually get to: the default (home) page, plus any
    visible page reachable through a menu or page link on a reachable page."""
    pages = config.get("pages") or {}
    start = _default_page(config)
    if not start:
        return set()
    visible = [pid for pid, p in pages.items() if p.get("isVisible", True)]
    reached, todo = set(), [start]
    while todo:
        pid = todo.pop()
        if pid in reached:
            continue
        reached.add(pid)
        for wid in _page_widgets(config, pid):
            todo += list(_pages_linked_from(config, wid, visible) - reached)
    return reached


def reachable_widget_ids(config):
    """Widget ids a family can reach: on the home page or pages navigable from it,
    plus dialogs. Returns None if the structure isn't recognized."""
    if not config.get("pages") or not config.get("layouts"):
        return None
    found = set()
    for pid in reachable_pages(config):
        found |= _page_widgets(config, pid)
    dialog_layouts = [l for d in (config.get("dialogs") or {}).values()
                      for l in (d.get("layout") or {}).values()]
    if dialog_layouts:
        fake = {**config, "pages": {"__dialogs": {"layout": dict(enumerate(dialog_layouts))}}}
        found |= _page_widgets(fake, "__dialogs")
    return found


def find_ssl_widgets(config):
    """Unique SSL widget settings (one per url/district/address/locator combo),
    each flagged with whether it sits on a page users can reach and whether a
    skip rule applies."""
    reachable = reachable_widget_ids(config)
    seen, found = set(), []
    for wid, w in config.get("widgets", {}).items():
        if WIDGET_URI not in w.get("uri", ""):
            continue
        c = w.get("config", {})
        key = (c.get("url"), c.get("districtCode"), c.get("sampleAddress"), c.get("locatorURL"))
        if key in seen:
            continue
        seen.add(key)
        district = (c.get("districtCode") or "").lower()
        found.append({"widgetId": wid,
                      "visible": reachable is None or wid in reachable,
                      "skipRule": next((p for p in SKIP_DISTRICT_PREFIXES
                                        if district.startswith(p)), None),
                      **{k: c.get(k) for k in ("url", "apiKey", "esriAPI", "districtCode",
                                               "sampleAddress", "locatorURL")}})
    return found


def geocode_local(locator_url, address):
    """Geocode with the app's own locator, output in Web Mercator like the widget."""
    data, ms = get_json(f"{locator_url.rstrip('/')}/findAddressCandidates", {
        "SingleLine": address, "outSR": 102100, "maxLocations": 1})
    cands = data.get("candidates") or []
    if not cands:
        raise RuntimeError(f"no local match for '{address}'")
    return cands[0]["location"], cands[0].get("score"), ms, cands[0].get("address")


def geocode_world(w, app_url, address):
    """Fallback the widget also uses: Esri World Geocoding Service."""
    key = CHECKER_ESRI_KEY or w.get("esriAPI")
    if not key:
        raise RuntimeError("no Esri API key for World Geocoder fallback")
    data, ms = get_json(WORLD_GEOCODER, {
        "SingleLine": address, "outSR": 102100, "maxLocations": 1,
        "category": "Point Address,Street Address", "token": key},
        headers={"Referer": app_url})  # app keys are usually referrer-restricted
    cands = data.get("candidates") or []
    if not cands:
        raise RuntimeError(f"no World Geocoder match for '{address}'")
    return cands[0]["location"], cands[0].get("score"), ms, cands[0].get("address")


def geocode(w, app_url):
    """Local locator first; fall back to World if it's missing, secured or
    finds nothing - the same order the widget uses."""
    address = w["sampleAddress"]
    local_err = None
    if w.get("locatorURL"):
        try:
            pt, score, ms, matched = geocode_local(w["locatorURL"], address)
            return pt, score, ms, "local", matched
        except Exception as e:
            local_err = str(e)
    try:
        pt, score, ms, matched = geocode_world(w, app_url, address)
        return pt, score, ms, "world", matched
    except Exception as e:
        raise RuntimeError(f"{local_err or 'no local locator'}; {e}")


def load_cache():
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_cache(cache):
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2)
    except OSError:
        pass  # caching is best-effort; the check still ran


def cached_point(cache, w, app_url):
    """Return (point, info). Geocodes only if this locator+address isn't cached yet."""
    key = f"{w['locatorURL']}|{w['sampleAddress']}"
    if key in cache:
        hit = cache[key]
        return hit["point"], {"geocode": "cached", "geocoder": hit.get("source", "local"),
                              "matchedAddress": hit.get("matched")}
    point, score, ms, source, matched = geocode(w, app_url)
    cache[key] = {"point": {"x": point["x"], "y": point["y"]}, "score": score,
                  "source": source, "matched": matched,
                  "geocodedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    return cache[key]["point"], {"geocode": "fresh", "geocoder": source,
                                 "matchedAddress": matched,
                                 "geocodeScore": score, "geocodeMs": ms}


def school_lookup(w, point):
    """Same request the widget builds: url?apiKey=&districtID=&location=&f=json"""
    location = json.dumps({"x": point["x"], "y": point["y"],
                           "spatialReference": {"wkid": 102100}})
    body, ms = get(w["url"], {"apiKey": w["apiKey"], "districtID": w["districtCode"],
                              "location": location, "f": "json"})
    data = json.loads(body)
    if "error" in data:
        raise RuntimeError(f"SOE error: {data['error'].get('message')}")
    schools = data.get("schoolResults") or []
    return schools, ms


def get_json(url, params=None, headers=None):
    """GET as JSON. ArcGIS often returns HTTP 200 with an {"error": ...} body,
    so treat that as a failure too."""
    body, ms = get(url, {**(params or {}), "f": "json"}, headers)
    data = json.loads(body)
    if isinstance(data, dict) and "error" in data:
        err = data["error"]
        raise RuntimeError(f"{err.get('code', '')} {err.get('message', 'error')}".strip())
    return data, ms


def list_ssl_services(root=SERVICES_ROOT, prefix=SERVICE_PREFIX):
    """Names of MapServer services in the root folder starting with the prefix."""
    data, _ = get_json(root)
    return sorted(s["name"] for s in data.get("services", [])
                  if s.get("type") == "MapServer"
                  and s.get("name", "").lower().startswith(prefix.lower()))


def check_map_service(name, root=SERVICES_ROOT):
    """1) metadata responds, 2) a 200x200 image draws at the service's extent."""
    url = f"{root}/{name}/MapServer"
    entry = {"component": "Map service", "service": name}
    try:
        meta, meta_ms = get_json(url)
        ext = meta.get("initialExtent") or meta.get("fullExtent")
        sr = ext.get("spatialReference", {})
        wkid = sr.get("latestWkid") or sr.get("wkid")
        img, draw_ms = get_json(f"{url}/export", {
            "bbox": f"{ext['xmin']},{ext['ymin']},{ext['xmax']},{ext['ymax']}",
            "bboxSR": wkid, "size": "200,200", "format": "png", "transparent": "true"})
        if not img.get("href"):
            raise RuntimeError("export returned no image")
        entry.update(metaMs=meta_ms, ms=draw_ms, status=status_for(max(meta_ms, draw_ms)))
    except Exception as e:
        entry.update(status="outage", detail=str(e))
    return entry


def check_map_services(root=SERVICES_ROOT):
    """Check every ssl_ service, plus any expected service missing from the list."""
    try:
        found = list_ssl_services(root)
    except Exception as e:
        return [{"component": "Map service", "service": "(services directory)",
                 "status": "outage", "detail": str(e)}]
    checks = [check_map_service(n, root) for n in found]
    for n in EXPECTED_SERVICES:
        if n not in found:
            checks.append({"component": "Map service", "service": n, "status": "outage",
                           "detail": "not listed in the services directory"})
    return checks


SEVERITY = {"operational": 0, "degraded": 1, "outage": 2}


def summarize(checks):
    """Worst status per component, for the status page's top-level rows."""
    summary = {}
    for c in checks:
        if c["status"] not in SEVERITY:
            continue  # skipped widgets don't affect status
        cur = summary.get(c["component"], "operational")
        if SEVERITY[c["status"]] > SEVERITY[cur]:
            cur = c["status"]
        summary[c["component"]] = cur
    return summary


def status_for(ms):
    return "degraded" if ms > SLOW_MS else "operational"


SERVICE_RE = re.compile(r"/services/(?:[^/]+/)?([^/]+)/MapServer", re.I)
REPS_FILE = os.environ.get("SSL_CHECK_REPS",
                           os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                        "representatives.json"))


def service_of(widget_url):
    """ssl_TZ from .../services/ssl_TZ/MapServer/exts/SSL_API/locationQuery"""
    m = SERVICE_RE.search(widget_url or "")
    return m.group(1) if m else None


def safe_url(app_url):
    """Encode odd folder names (e.g. spaces) so the request is valid."""
    parts = urllib.parse.urlsplit(app_url.strip())
    return urllib.parse.urlunsplit(parts._replace(path=urllib.parse.quote(parts.path)))


def check_app(app_url, cache, widget_ids=None):
    """Web app + school lookup checks for one app. widget_ids limits which
    Locator widgets are tested (used for representative apps)."""
    app_url = safe_url(app_url)
    entries = []
    try:
        config, ms = load_app_config(app_url)
        entries.append({"component": "Web app", "app": app_url,
                        "status": status_for(ms), "ms": ms})
    except Exception as e:
        entries.append({"component": "Web app", "app": app_url,
                        "status": "outage", "detail": str(e)})
        return entries

    widgets = find_ssl_widgets(config)
    if widget_ids:
        widgets = [w for w in widgets if w["widgetId"] in widget_ids]
    for w in [w for w in widgets if w["skipRule"] or not w["visible"]]:
        entries.append({"component": "Skipped widget", "app": app_url,
                        "widgetId": w["widgetId"], "districtCode": w["districtCode"],
                        "status": "skipped",
                        "detail": f"skip rule: {w['skipRule']}" if w["skipRule"]
                                  else "not on a page reachable from the home page"})
    tested = [w for w in widgets if not w["skipRule"] and w["visible"]]
    if not tested and not widgets:
        entries.append({"component": "School lookup", "app": app_url, "status": "outage",
                        "detail": "no SchoolSite Locator widget found in app config"})
    for w in tested:
        entry = {"component": "School lookup", "app": app_url, "widgetId": w["widgetId"],
                 "service": service_of(w["url"]), "districtCode": w["districtCode"],
                 "sampleAddress": w["sampleAddress"]}
        try:
            point, geo_info = cached_point(cache, w, app_url)
            entry.update(**geo_info)  # keep geocoder info even if the SOE fails
            schools, soe_ms = school_lookup(w, point)
            entry.update(ms=soe_ms, schoolCount=len(schools))
            # Zero schools = the sample point fell in a 9999 / unassigned area, or the
            # SOE answered but returned nothing useful. Either way, flag it.
            entry["status"] = status_for(soe_ms) if schools else "outage"
            if not schools:
                entry["detail"] = "SOE responded but returned no schools"
        except Exception as e:
            entry.update(status="outage", detail=str(e))
        entries.append(entry)
    return entries


def load_representatives():
    try:
        with open(REPS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def check(app_urls=None):
    """Status check. With no app URLs, tests the representative app for each
    ssl_ service (chosen by sweep.py); otherwise tests the given apps."""
    results = {"checkedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "checks": []}
    cache = load_cache()
    if app_urls:
        for url in app_urls:
            results["checks"].extend(check_app(url, cache))
    else:
        reps = load_representatives()
        if not reps:
            raise SystemExit("No app URL given and no representatives.json yet - run sweep.py first.")
        for service, rep in sorted(reps.items()):
            for e in check_app(rep["app"], cache, {rep["widgetId"]}):
                e.setdefault("service", service)   # tag web app checks with their service
                if e.get("service") is None:
                    e["service"] = service
                results["checks"].append(e)
    save_cache(cache)

    # Every ssl_ map service
    results["checks"].extend(check_map_services())
    results["summary"] = summarize(results["checks"])
    return results


if __name__ == "__main__":
    print(json.dumps(check(sys.argv[1:]), indent=2))
