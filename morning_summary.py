"""
Morning summary email, sent after the nightly sweep.

Covers:
  - yesterday's uptime per group (from daily_uptime)
  - incidents in the last 24 hours, plus any still open (from incidents)
  - app problems found by the sweep, grouped by likely fix (sweep_report.json)

Usage (after sweep.py):
    python morning_summary.py sweep_report.json

Needs AGOL_USERNAME / AGOL_PASSWORD for the status tables (skipped if missing)
and EMAIL_WEBHOOK_URL to send (prints instead if missing).
"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone

import agol_write as aw
import notify

HERE = os.path.dirname(os.path.abspath(__file__))

# Sweep problems, grouped by the fix they usually need (checked in this order)
CATEGORIES = [
    ("Slow but working", lambda e: e["status"] == "degraded"),
    ("App didn't load", lambda e: e["component"] == "Web app"),
    ("Locator requires a sign-in (token)", lambda e: "Token" in e.get("detail", "")),
    ("Sample address falls outside the district",
     lambda e: "outside" in e.get("detail", "").lower()),
    ("Study area missing (old school year?)", lambda e: "Study Areas" in e.get("detail", "")),
    ("Sample address not found (add city, state and ZIP)",
     lambda e: "match" in e.get("detail", "").lower()),
    ("Other", lambda e: True),
]


def folder(url):
    return url.rstrip("/").rsplit("/", 1)[-1]


def fmt_time(ms):
    if not ms:
        return ""
    return datetime.fromtimestamp(ms / 1000, aw.LOCAL_TZ).strftime("%b %d %I:%M %p")


def status_section(now):
    """Yesterday's uptime and recent incidents, read from ArcGIS Online."""
    if not os.environ.get("AGOL_USERNAME"):
        return "<p><i>Status tables skipped (no ArcGIS Online credentials).</i></p>", 0
    with open(aw.CONFIG, encoding="utf-8") as f:
        tables = json.load(f)["status"]["tables"]
    token = aw.get_token()

    today = now.astimezone(aw.LOCAL_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = today - timedelta(days=1)
    rows = aw.query(tables["daily_uptime"], token, f"day = {aw.sql_time(yesterday)}")
    summary = [r for r in rows if r["component_id"].startswith(("group:", "overall:"))]
    parts = [r for r in rows if not r["component_id"].startswith(("group:", "overall:"))]
    week_start = yesterday - timedelta(days=7)
    week = [r for r in aw.query(tables["daily_uptime"], token,
                                f"day >= {aw.sql_time(week_start)} AND "
                                f"day < {aw.sql_time(yesterday)}")
            if not r["component_id"].startswith(("group:", "overall:"))]

    def weighted_ms(members):
        pairs = [(r["avg_ms"], r["checks"]) for r in members if r.get("avg_ms") and r.get("checks")]
        total = sum(n for _, n in pairs)
        return round(sum(ms * n for ms, n in pairs) / total) if total else None

    def compare(ms, base):
        """'515 ms' vs 7-day baseline -> '480 ms (▲ 7%)'; arrows show slower/faster."""
        if not base:
            return "not enough history"
        if not ms:
            return f"{base} ms"
        change = round(100 * (ms - base) / base)
        if abs(change) < 5:
            return f"{base} ms (about the same)"
        arrow = "▲ slower" if change > 0 else "▼ faster"
        return f"{base} ms ({arrow} {abs(change)}%)"

    summary.sort(key=lambda r: (r["component_id"] != "overall:all", r["display_name"]))
    html = f"<h3 style='margin:16px 0 4px'>Uptime for {yesterday:%A, %b %d}</h3>"
    if summary:
        table_rows = []
        for r in summary:
            if r["component_id"] == "overall:all":
                # mixes map draws, lookups and page loads, so no response time
                table_rows.append(["Overall", f"{r['uptime_pct']:.2f}%", r["checks"],
                                   r["degraded"], r["outage"], "", ""])
                continue
            name = r["display_name"]
            ms = weighted_ms([p for p in parts if p["group_name"] == name])
            base = weighted_ms([w for w in week if w["group_name"] == name])
            table_rows.append([name, f"{r['uptime_pct']:.2f}%", r["checks"], r["degraded"],
                               r["outage"], f"{ms} ms" if ms else "", compare(ms, base)])
        html += notify.table(["", "Uptime", "Checks", "Degraded", "Outage", "Avg response",
                              "Previous 7-day avg"], table_rows)
    else:
        html += "<p>No uptime data for yesterday.</p>"

    # Which components had trouble, and which app each check used
    trouble = sorted((r for r in parts if (r.get("degraded") or 0) + (r.get("outage") or 0)),
                     key=lambda r: (-(r.get("outage") or 0), -(r.get("degraded") or 0)))
    if trouble:
        apps = {}
        try:
            apps = {r["component_id"]: r.get("test_app")
                    for r in aw.query(tables["current_status"], token)}
        except Exception:
            pass
        html += ("<p style='margin:10px 0 2px'><b>Components with slow or failed checks</b> "
                 "(degraded = slower than 3 seconds; each check covers about 5 minutes)</p>"
                 + notify.table(["Component", "Group", "Test app", "Degraded", "Outage",
                                 "Avg response", "Previous 7-day avg"],
                                [[r["display_name"], r["group_name"],
                                  apps.get(r["component_id"]) or "",
                                  r.get("degraded") or 0, r.get("outage") or 0,
                                  f"{r['avg_ms']} ms" if r.get("avg_ms") else "",
                                  compare(r.get("avg_ms"),
                                          weighted_ms([w for w in week
                                                       if w["component_id"] == r["component_id"]]))]
                                 for r in trouble]))

    since = now - timedelta(hours=24)
    t = aw.sql_time(since)
    incidents = aw.query(tables["incidents"], token,
                         f"started >= {t} OR ended >= {t} OR ended IS NULL")
    incidents.sort(key=lambda r: r["started"] or 0, reverse=True)
    still_open = sum(1 for r in incidents if not r.get("ended"))
    html += "<h3 style='margin:16px 0 4px'>Incidents in the last 24 hours</h3>"
    if incidents:
        html += notify.table(["Component", "Group", "Status", "Started", "Ended", "Minutes"],
                             [[r["display_name"], r["group_name"], (r["status"] or "").title(),
                               fmt_time(r["started"]),
                               fmt_time(r.get("ended")) or "<b>still open</b>",
                               f"{r['duration_min']:g}" if r.get("duration_min") else ""]
                              for r in incidents])
    else:
        html += "<p>None. 🎉</p>"
    return html, still_open


def sweep_section(report):
    problems = [e for e in report.get("problems", []) if e["status"] != "skipped"]
    apps = {folder(e["app"]) for e in report.get("allResults", [])}
    bad_apps = {folder(e["app"]) for e in problems}
    html = (f"<h3 style='margin:16px 0 4px'>Nightly sweep</h3>"
            f"<p>{len(apps) - len(bad_apps)} of {len(apps)} apps passed. "
            f"{len(report.get('skipped', []))} widgets skipped by rule "
            f"(Crandall leftovers or pages families can't reach).</p>")
    grouped = {}
    for e in problems:
        name = next(n for n, test in CATEGORIES if test(e))
        grouped.setdefault(name, []).append(e)
    for name, _ in CATEGORIES:
        items = grouped.get(name)
        if not items:
            continue
        html += f"<p style='margin:10px 0 2px'><b>{name}</b> ({len(items)})</p>" + notify.table(
            ["App", "Widget", "Sample address", "Detail"],
            [[folder(e["app"]), e.get("widgetId", ""), e.get("sampleAddress", ""),
              (e.get("detail") or (f"{e['ms']} ms" if e.get("ms") else ""))[:160]]
             for e in items])
    reps = report.get("representatives", {})
    missing = report.get("servicesWithoutRepresentative", [])
    html += (f"<p>{len(reps)} services have a representative app"
             + (f"; <b>no passing app for: {', '.join(missing)}</b>" if missing else "") + ".</p>")
    return html, len(bad_apps)


def main(report_file):
    now = datetime.now(timezone.utc)
    with open(report_file, encoding="utf-8") as f:
        report = json.load(f)
    status_html, still_open = status_section(now)
    sweep_html, bad_apps = sweep_section(report)

    if still_open:
        subject = f"🔴 SchoolSite Locator morning summary: {still_open} open incident(s)"
    elif bad_apps:
        subject = f"🟡 SchoolSite Locator morning summary: {bad_apps} app(s) need attention"
    else:
        subject = "✅ SchoolSite Locator morning summary: all clear"
    notify.send(subject, status_html + sweep_html)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "sweep_report.json"))
