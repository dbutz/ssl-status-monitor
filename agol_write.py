"""
Write a status check run to the ArcGIS Online status tables.

Usage (after ssl_check.py):
    python ssl_check.py > status.json
    python agol_write.py status.json

Needs environment variables AGOL_USERNAME and AGOL_PASSWORD (GitHub secrets),
and ssl_status_agol.json (table URLs from setup_agol.py) next to this script.
Standard library only.

What it does each run:
  current_status   upsert one row per component; status_since resets on change
  daily_uptime     add this run to today's counts (Pacific day), keep 92 days
  response_times   one row per group with avg/max ms, keep 7 days
  incidents        open when a component is non-operational on two runs in a
                   row (filters one-off blips); close when it recovers
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import notify

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "ssl_status_agol.json")
TOKEN_URL = "https://www.arcgis.com/sharing/rest/generateToken"
REFERER = "https://www.arcgis.com"
LOCAL_TZ = ZoneInfo("America/Los_Angeles")   # "today" for the daily uptime bars
KEEP_RESPONSE_DAYS = 7
KEEP_UPTIME_DAYS = 92

# Public-facing group names and the check components they come from
GROUPS = {"Map service": "Maps and boundaries",
          "School lookup": "School lookup",
          "Web app": "Web app"}
PREFIX = {"Map service": "map", "School lookup": "lookup", "Web app": "web"}
# Optional friendly names for services, e.g. {"ssl_TZ": "Region TZ"}
DISPLAY_NAMES = {}
OK = "operational"
SEVERITY = {OK: 0, "degraded": 1, "outage": 2}
SUMMARY_GROUP = "Summary"   # group_name for the overall and per-group summary rows
BANNER = {0: "All systems operational", 1: "Some systems are degraded",
          2: "Service disruption"}


# ---------- REST helpers ----------

def post(url, params):
    data = urllib.parse.urlencode({**params, "f": "json"}).encode()
    req = urllib.request.Request(url, data=data, headers={"Referer": REFERER,
                                                          "User-Agent": "SSL-StatusCheck"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        out = json.loads(resp.read().decode("utf-8"))
    if isinstance(out, dict) and "error" in out:
        raise RuntimeError(f"{url}: {out['error'].get('message')} {out['error'].get('details', '')}")
    return out


def get_token():
    user, pw = os.environ.get("AGOL_USERNAME"), os.environ.get("AGOL_PASSWORD")
    if not user or not pw:
        sys.exit("AGOL_USERNAME and AGOL_PASSWORD must be set.")
    out = post(TOKEN_URL, {"username": user, "password": pw, "client": "referer",
                           "referer": REFERER, "expiration": 30})
    return out["token"]


def query(url, token, where="1=1"):
    rows, offset = [], 0
    while True:
        out = post(f"{url}/query", {"where": where, "outFields": "*", "token": token,
                                    "resultOffset": offset, "resultRecordCount": 2000})
        feats = out.get("features", [])
        rows += [f["attributes"] for f in feats]
        if not out.get("exceededTransferLimit"):
            return rows
        offset += len(feats)


def apply_edits(url, token, adds=None, updates=None):
    params = {"token": token, "rollbackOnFailure": "true"}
    if adds:
        params["adds"] = json.dumps([{"attributes": a} for a in adds])
    if updates:
        params["updates"] = json.dumps([{"attributes": u} for u in updates])
    if not adds and not updates:
        return
    out = post(f"{url}/applyEdits", params)
    failed = [r for key in ("addResults", "updateResults") for r in out.get(key, [])
              if not r.get("success")]
    if failed:
        raise RuntimeError(f"applyEdits failed on {url}: {failed[:3]}")


def delete_where(url, token, where):
    post(f"{url}/deleteFeatures", {"where": where, "token": token})


def ts(dt):
    """datetime -> epoch milliseconds (how ArcGIS stores dates)"""
    return int(dt.timestamp() * 1000)


def sql_time(dt):
    return dt.astimezone(timezone.utc).strftime("timestamp '%Y-%m-%d %H:%M:%S'")


# ---------- turning check results into components ----------

def components(results):
    """One record per component (map:ssl_TZ, lookup:ssl_TZ, web:ssl_TZ), plus
    summary rows the dashboard reads directly: one per group (group:<name>)
    and one overall (overall:all), each carrying the worst status inside it."""
    out = {}
    for c in results["checks"]:
        if c["component"] not in GROUPS or not c.get("service"):
            continue
        cid = f"{PREFIX[c['component']]}:{c['service']}"
        prev = out.get(cid)
        # if a service has more than one check of a kind, keep the worst
        if prev and SEVERITY.get(prev["status"], 2) >= SEVERITY.get(c["status"], 2):
            continue
        out[cid] = {"component_id": cid,
                    "group_name": GROUPS[c["component"]],
                    "display_name": DISPLAY_NAMES.get(c["service"], c["service"]),
                    "status": c["status"], "severity": SEVERITY.get(c["status"], 2),
                    "ms": c.get("ms"), "detail": (c.get("detail") or "")[:255],
                    "test_app": test_app(c)}
    if not out:
        return out

    def summary(cid, name, members):
        worst = max(m["severity"] for m in members)
        affected = sum(1 for m in members if m["severity"] > 0)
        status = next(k for k, v in SEVERITY.items() if v == worst)
        return {"component_id": cid, "group_name": SUMMARY_GROUP, "display_name": name,
                "status": status, "severity": worst, "ms": None,
                "detail": f"{affected} of {len(members)} components affected"}

    members = list(out.values())
    for group in GROUPS.values():
        in_group = [m for m in members if m["group_name"] == group]
        if in_group:
            out[f"group:{group}"] = summary(f"group:{group}", group, in_group)
    overall = summary("overall:all", "", members)
    overall["display_name"] = BANNER[overall["severity"]]
    out["overall:all"] = overall
    return out


def test_app(check):
    """Which representative app a check used, e.g. 'peoriapublicschools (widget_55)'."""
    app = (check.get("app") or "").rstrip("/").rsplit("/", 1)[-1]
    if not app:
        return None
    return f"{app} ({check['widgetId']})" if check.get("widgetId") else app


def has_field(url, token, name, _cache={}):
    """True if the table has this field (checked once per run)."""
    if url not in _cache:
        info = post(url, {"token": token})
        _cache[url] = {f["name"] for f in info.get("fields", [])}
    return name in _cache[url]


def is_summary(cid):
    return cid.startswith(("group:", "overall:"))


# ---------- the four tables ----------

def update_current(url, token, comps, now):
    existing = {r["component_id"]: r for r in query(url, token)}
    write_app = has_field(url, token, "test_app")   # added by setup_admin_view.py
    adds, updates, previous = [], [], {}
    for cid, c in comps.items():
        old = existing.get(cid)
        previous[cid] = old["status"] if old else None
        row = {"component_id": cid, "group_name": c["group_name"],
               "display_name": c["display_name"], "status": c["status"],
               "severity": c["severity"],
               "last_ms": c["ms"], "last_checked": ts(now), "detail": c["detail"]}
        if write_app:
            row["test_app"] = c.get("test_app")
        if is_summary(cid):
            # Summary rows have no response time of their own, so last_ms carries a
            # code the dashboard tiles can read with a single statistic (their
            # indicators only return one): minutes since 1970 * 10 + severity.
            # e.g. 299662730 = checked at minute 29966273, severity 0 (operational).
            row["last_ms"] = int(now.timestamp() // 60) * 10 + c["severity"]
        if old is None or old["status"] != c["status"]:
            row["status_since"] = ts(now)
        if old is None:
            adds.append(row)
        else:
            row["OBJECTID"] = old["OBJECTID"]
            updates.append(row)
    apply_edits(url, token, adds, updates)
    return previous


def update_incidents(url, token, comps, previous, now):
    open_rows = {r["component_id"]: r for r in query(url, token, "ended IS NULL")}
    write_app = has_field(url, token, "test_app")   # added by recreate_admin_view.py
    adds, updates, events = [], [], []
    for cid, c in comps.items():
        if is_summary(cid):
            continue  # incidents are recorded per component only
        inc = open_rows.get(cid)
        bad_now = c["status"] != OK
        bad_before = previous.get(cid) not in (None, OK)
        if bad_now and bad_before and inc is None:
            adds.append({"component_id": cid, "group_name": c["group_name"],
                         "display_name": c["display_name"], "status": c["status"],
                         "started": ts(now - timedelta(minutes=5)), "detail": c["detail"]})
            if write_app:
                adds[-1]["test_app"] = c.get("test_app")
            events.append(("down", c, None))
        elif bad_now and inc and c["status"] == "outage" and inc["status"] != "outage":
            updates.append({"OBJECTID": inc["OBJECTID"], "status": "outage",
                            "detail": c["detail"]})
            events.append(("worse", c, None))
        elif not bad_now and inc:
            minutes = round((ts(now) - inc["started"]) / 60000, 1)
            updates.append({"OBJECTID": inc["OBJECTID"], "ended": ts(now),
                            "duration_min": minutes})
            events.append(("up", {**c, "status": inc["status"]}, minutes))
    apply_edits(url, token, adds, updates)
    return adds, updates, events


def alert(events, now):
    """One email per run that opened, worsened or closed incidents."""
    if not events:
        return
    down = [e for e in events if e[0] in ("down", "worse")]
    up = [e for e in events if e[0] == "up"]
    if down and not up:
        worst = "outage" if any(c["status"] == "outage" for _, c, _ in down) else "degraded"
        subject = (f"🔴 SchoolSite Locator: {len(down)} component(s) "
                   f"{'down' if worst == 'outage' else 'degraded'}")
    elif up and not down:
        subject = f"✅ SchoolSite Locator: {len(up)} component(s) recovered"
    else:
        subject = "🟡 SchoolSite Locator: status changes"
    local = now.astimezone(LOCAL_TZ).strftime("%b %d, %Y %I:%M %p %Z")
    body = f"<p>Status changes detected at <b>{local}</b>.</p>"
    if down:
        body += "<h3 style='margin:12px 0 4px'>Problems</h3>" + notify.table(
            ["Component", "Group", "Status", "Detail"],
            [[c["display_name"], c["group_name"], c["status"].title(), c["detail"] or ""]
             for _, c, _ in down])
    if up:
        body += "<h3 style='margin:12px 0 4px'>Recovered</h3>" + notify.table(
            ["Component", "Group", "Was", "Lasted"],
            [[c["display_name"], c["group_name"], c["status"].title(), f"{m:g} min"]
             for _, c, m in up])
    body += ("<p>An incident opens after two failed checks in a row, so brief blips "
             "don't trigger an email.</p>")
    notify.send(subject, body)


def update_daily(url, token, comps, now):
    local = now.astimezone(LOCAL_TZ)
    day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    day_ms = ts(day)
    rows = query(url, token, f"day = {sql_time(day)}")
    existing = {r["component_id"]: r for r in rows}
    adds, updates = [], []
    for cid, c in comps.items():
        old = existing.get(cid) or {"checks": 0, OK: 0, "degraded": 0, "outage": 0,
                                    "avg_ms": None}
        n = (old["checks"] or 0) + 1
        counts = {k: (old.get(k) or 0) + (1 if c["status"] == k else 0)
                  for k in (OK, "degraded", "outage")}
        avg = old.get("avg_ms")
        if c["ms"] is not None:
            avg = c["ms"] if avg is None else round((avg * (n - 1) + c["ms"]) / n)
        row = {"day": day_ms, "component_id": cid, "group_name": c["group_name"],
               "display_name": c["display_name"], "checks": n, **counts,
               # degraded is slow but working, so it counts as "up"
               "uptime_pct": round(100 * (counts[OK] + counts["degraded"]) / n, 2),
               "avg_ms": avg}
        if cid in existing:
            row["OBJECTID"] = existing[cid]["OBJECTID"]
            updates.append(row)
        else:
            adds.append(row)
    apply_edits(url, token, adds, updates)
    delete_where(url, token, f"day < {sql_time(day - timedelta(days=KEEP_UPTIME_DAYS))}")


def update_response_times(url, token, comps, now):
    by_group = {}
    for cid, c in comps.items():
        if c["ms"] is not None and not is_summary(cid):
            by_group.setdefault(c["group_name"], []).append(c["ms"])
    adds = [{"checked_at": ts(now), "group_name": g,
             "avg_ms": round(sum(v) / len(v)), "max_ms": max(v)}
            for g, v in by_group.items()]
    apply_edits(url, token, adds)
    delete_where(url, token,
                 f"checked_at < {sql_time(now - timedelta(days=KEEP_RESPONSE_DAYS))}")


def main(status_file):
    with open(status_file, encoding="utf-8") as f:
        results = json.load(f)
    with open(CONFIG, encoding="utf-8") as f:
        tables = json.load(f)["status"]["tables"]
    comps = components(results)
    if not comps:
        sys.exit("No components found in the check results.")
    now = datetime.now(timezone.utc)
    token = get_token()

    previous = update_current(tables["current_status"], token, comps, now)
    opened, changed, events = update_incidents(tables["incidents"], token, comps, previous, now)
    update_daily(tables["daily_uptime"], token, comps, now)
    update_response_times(tables["response_times"], token, comps, now)

    alert(events, now)

    bad = [cid for cid, c in comps.items() if c["status"] != OK and not is_summary(cid)]
    print(f"Wrote {len(comps)} components; not operational: {bad or 'none'}; "
          f"incidents opened: {len(opened)}, updated/closed: {len(changed)}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "status.json")
