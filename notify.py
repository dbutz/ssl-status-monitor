"""
Send an email through a Power Automate flow.

The flow's webhook URL is read from the EMAIL_WEBHOOK_URL environment variable
(a GitHub secret). The flow receives {"subject": ..., "html": ...} and sends
an Outlook email. If the variable isn't set, messages are printed instead,
which is handy for testing on your own machine.
"""

import json
import os
import urllib.request

PAGE = """<div style="font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#222;
max-width:720px">{body}<p style="color:#777;font-size:12px;margin-top:24px">
Sent by the SchoolSite Locator status monitor (github.com/dbutz/ssl-status-monitor).</p></div>"""


def send(subject, html_body):
    url = os.environ.get("EMAIL_WEBHOOK_URL")
    html = PAGE.format(body=html_body)
    if not url:
        print(f"[email not configured] {subject}\n{html_body}")
        return False
    data = json.dumps({"subject": subject, "html": html}).encode("utf-8")
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            ok = 200 <= resp.status < 300
    except Exception as e:  # an email problem must never stop the checks
        print(f"Email failed: {e}")
        return False
    print(f"Email sent: {subject}" if ok else f"Email webhook returned {resp.status}")
    return ok


def table(headers, rows):
    """Simple HTML table with inline styles (email clients ignore stylesheets)."""
    th = "".join(f'<th style="text-align:left;padding:4px 10px;border-bottom:1px solid #ccc">'
                 f"{h}</th>" for h in headers)
    trs = "".join("<tr>" + "".join(f'<td style="padding:4px 10px;border-bottom:1px solid #eee;'
                                    f'vertical-align:top">{c}</td>' for c in r) + "</tr>"
                  for r in rows)
    return f'<table style="border-collapse:collapse;margin:6px 0 14px">{th and "<tr>"+th+"</tr>"}{trs}</table>'


if __name__ == "__main__":
    # python notify.py "Subject" "<p>HTML body</p>"
    import sys
    send(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "")
