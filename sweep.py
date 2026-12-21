"""
SchoolSite Locator nightly sweep

Checks every app in apps.txt (web app loads + school lookup with its sample
address), then picks one representative app per ssl_ service for the
5-minute status checks in ssl_check.py.

Usage:
    python sweep.py                 (reads apps.txt next to this script)
    python sweep.py path\\to\\apps.txt

Writes, next to this script:
    representatives.json   one app per service, used by ssl_check.py
    sweep_report.json      full results for every app
And prints a readable summary of anything that needs attention.
"""

import json
import os
import sys
import time

import ssl_check as sc

HERE = os.path.dirname(os.path.abspath(__file__))
REPORT_FILE = os.path.join(HERE, "sweep_report.json")
PAUSE = 0.5  # seconds between apps, to stay gentle on the server

# Apps never chosen as a representative (test, demo or copy folders).
# They are still swept and reported. Matched against the folder name.
NOT_REPRESENTATIVE = ("demo", "sample", "levelaccess")

# Folders left out of the sweep entirely (not apps).
IGNORE_FOLDERS = ("ssl",)


def folder_of(app_url):
    return app_url.rstrip("/").rsplit("/", 1)[-1]


def eligible(app_url):
    name = folder_of(app_url).lower()
    return name not in NOT_REPRESENTATIVE and "copy" not in name and "%20" not in name


def pick_representatives(lookups, previous):
    """Per service: keep last night's pick if it still passes, otherwise the
    fastest passing eligible app. Stable picks make uptime history meaningful."""
    passing, fallback = {}, {}
    for e in lookups:
        if e.get("service") and e["status"] == "operational":
            bucket = passing if eligible(e["app"]) else fallback
            bucket.setdefault(e["service"], []).append(e)
    # A test/demo app may represent a service only if nothing else uses it.
    for service, entries in fallback.items():
        passing.setdefault(service, entries)
    reps = {}
    for service, entries in passing.items():
        prev = previous.get(service)
        keep = prev and next((e for e in entries if e["app"] == prev["app"]
                              and e["widgetId"] == prev["widgetId"]), None)
        best = keep or min(entries, key=lambda e: e.get("ms", 1e9))
        reps[service] = {"app": best["app"], "widgetId": best["widgetId"],
                         "districtCode": best["districtCode"], "ms": best.get("ms"),
                         "chosenAt": prev["chosenAt"] if keep else time.strftime(
                             "%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    return reps


def main(apps_file):
    with open(apps_file, encoding="utf-8-sig") as f:
        apps = [line.strip() for line in f if line.strip()
                and folder_of(line.strip()).lower() not in IGNORE_FOLDERS]

    cache = sc.load_cache()
    entries = []
    for i, url in enumerate(apps, 1):
        print(f"[{i}/{len(apps)}] {folder_of(url)}", file=sys.stderr)
        entries.extend(sc.check_app(url, cache))
        time.sleep(PAUSE)
    sc.save_cache(cache)

    lookups = [e for e in entries if e["component"] == "School lookup"]
    previous = sc.load_representatives()
    reps = pick_representatives(lookups, previous)
    with open(sc.REPS_FILE, "w", encoding="utf-8") as f:
        json.dump(reps, f, indent=2)

    problems = [e for e in entries if e["status"] not in ("operational", "skipped")]
    skipped = [e for e in entries if e["status"] == "skipped"]
    services_seen = sorted({e["service"] for e in lookups if e.get("service")})
    no_rep = [s for s in sc.EXPECTED_SERVICES if s not in reps]
    report = {"sweptAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "appCount": len(apps), "representatives": reps,
              "servicesWithoutRepresentative": no_rep,
              "servicesUsedByApps": services_seen,
              "problems": problems, "skipped": skipped, "allResults": entries}
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)

    # Readable summary
    print(f"\nSwept {len(apps)} apps, {len(lookups)} Locator widgets.")
    print(f"\nRepresentatives ({len(reps)} services):")
    for s, r in sorted(reps.items()):
        print(f"  {s:<20} {folder_of(r['app'])}  ({r['ms']} ms)")
    if no_rep:
        print(f"\nNo passing app found for: {', '.join(no_rep)}")
    reasons = {}
    for e in skipped:
        reasons[e["detail"]] = reasons.get(e["detail"], 0) + 1
    print(f"\nSkipped widgets ({len(skipped)}): " +
          ", ".join(f"{n} {r}" for r, n in sorted(reasons.items())))
    print(f"\nProblems ({len(problems)}):")
    for e in problems:
        what = e["component"] + (f" [{e.get('widgetId')}]" if e.get("widgetId") else "")
        print(f"  {folder_of(e['app'])}: {what} - {e['status']}: {e.get('detail', 'slow')}")
    print(f"\nFull results: {REPORT_FILE}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "apps.txt"))
