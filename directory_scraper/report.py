"""The run report: what was collected, whether it matches the sitemap, and what went wrong."""
from collections import Counter
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Any

from .export import replace_file, write_csv, write_json

CSS = """
:root{--bg:#f1f4f8;--card:#fff;--ink:#14213a;--soft:#55617a;--line:#d7dee8;--good:#0b6b47;--goodbg:#e2f1ea;
--bad:#a3341f;--badbg:#f9e7e2}
@media(prefers-color-scheme:dark){:root{--bg:#0f1626;--card:#182236;--ink:#edf1f8;--soft:#a3b0c6;--line:#2e3b55;
--good:#7ed3ad;--goodbg:#173529;--bad:#f0a08f;--badbg:#40221b}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:16px/1.5 "Segoe UI",system-ui,-apple-system,Roboto,"Noto Sans",sans-serif}
main{max-width:1080px;margin:0 auto;padding:40px 24px 64px}
h1{font-size:32px;line-height:1.2;margin:0 0 4px;letter-spacing:-.01em}h2{font-size:20px;margin:40px 0 12px}
.meta{color:var(--soft);margin:0 0 12px}.verdict{margin:24px 0 0;padding:16px 20px;border-radius:10px;
background:var(--goodbg);color:var(--good);font-weight:600;font-size:18px}
.verdict.bad{background:var(--badbg);color:var(--bad)}.verdict span{display:block;font-weight:400;font-size:16px;
color:var(--ink)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-top:12px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px 20px}
.tile b{display:block;font-size:32px;line-height:1.2;font-weight:650}.tile span{color:var(--soft)}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:0 32px}@media(max-width:760px){.cols{grid-template-columns:1fr}}
.wrap{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:10px 16px;border-top:1px solid var(--line);
vertical-align:top}thead th{border-top:0;color:var(--soft);font-weight:600}tbody tr:first-child td{border-top:0}
thead+tbody tr:first-child td{border-top:1px solid var(--line)}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}td.url{word-break:break-all}
"""


def size(count: float) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if count < 1000 or unit == "GB":
            return f"{count:,.0f} {unit}" if unit == "bytes" else f"{count:,.1f} {unit}"
        count /= 1000
    raise AssertionError("unreachable")


def duration(seconds: float) -> str:
    minutes, rest = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    parts = [(hours, "h"), (minutes, "min"), (rest, "s")]
    return " ".join(f"{value} {unit}" for value, unit in parts if value) or "under 1 s"


def when(stamp: str) -> str:
    moment = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return f"{moment.day} {moment:%B %Y at %H:%M} UTC"


def tile(value: str, label: str) -> str:
    return f'<div class="tile"><b>{value}</b><span>{escape(label)}</span></div>'


def table(head: list[str], rows: list[tuple[Any, ...]]) -> str:
    """Cells that are numbers line up on the right."""
    if not rows:
        return "<p class=meta>Nothing to show.</p>"
    numeric = [all(isinstance(row[i], (int, float)) for row in rows) for i in range(len(rows[0]))]

    def cell(value: Any, i: int, tag: str = "td") -> str:
        text = f"{value:,}" if isinstance(value, (int, float)) else escape(str(value))
        kind = "n" if numeric[i] else "url" if str(value).startswith("http") else ""
        return f'<{tag} class="{kind}">{text}</{tag}>'
    top = f"<thead><tr>{''.join(cell(h, i, 'th') for i, h in enumerate(head))}</tr></thead>" if head else ""
    body = "".join("<tr>" + "".join(cell(v, i) for i, v in enumerate(row)) + "</tr>" for row in rows)
    return f'<div class="wrap"><table>{top}<tbody>{body}</tbody></table></div>'


def verdict(report: dict[str, Any]) -> tuple[str, str, str]:
    p = report["profiles"]
    if report["outcome"] != "finished":
        return "bad", "The run stopped early", report["warning"]
    if report.get("sitemap_problems"):
        return "bad", "Part of the sitemap couldn't be read", report["warning"]
    if not p["all_accounted_for"]:
        return "bad", "The counts don't match the sitemap", f"{p['not_reached']:,} profiles were not reached."
    asked = "This sample covers" if report.get("limit") else "The sitemap lists"
    text = f"{asked} {p['in_sitemap']:,} profiles. {p['collected']:,} were collected"
    text += f" and {p['failed']:,} couldn't be, for the reasons listed below." if p["failed"] else "."
    if p.get("older_copies"):
        text += (f" {p['older_copies']:,} of those are still in the files, as copies from an earlier run."
                 " The last_scraped column shows how old they are.")
    if report["warning"]:
        text += " " + report["warning"]
    return "", f"Every profile in the {'sample' if report.get('limit') else 'sitemap'} is accounted for", text


def page(report: dict[str, Any]) -> str:
    p, ph, ch, rq = report["profiles"], report["photos"], report["changes"], report["requests"]
    kind, title, text = verdict(report)
    label = "First full run" if report["first_run"] else "Update run"
    if report.get("limit"):
        label = f"Sample run of {p['in_sitemap']:,} profiles"
    html = [(f"<!DOCTYPE html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width'>"
             f"<title>{escape(report['name'])}: run report</title><style>{CSS}</style><main>"
             f"<h1>{escape(report['name'])}</h1><p class=meta>{label}, started {when(report['started'])}, "
             f"took {duration(report['seconds'])}</p>"
             f'<div class="verdict {kind}">{escape(title)}<span>{escape(text)}</span></div>')]
    if not report["first_run"]:
        html.append("<h2>What changed since the last run</h2><div class=tiles>" + tile(f"{ch['added']:,}", "added") +
                    tile(f"{ch['changed']:,}", "changed") + tile(f"{ch['removed']:,}", "removed from the site") +
                    tile(f"{rq.get('requests', 0):,}", "requests needed") + "</div>")
    html.append(f"<h2>{'Collected' if report['first_run'] else 'In this sample' if report.get('limit') else 'In the files now'}</h2><div class=tiles>" +
                tile(f"{p['collected']:,}", "profiles") + tile(f"{ph['downloaded']:,}", "photos") +
                tile(size(ph["bytes"]), "of photos") +
                tile(f"{len(report['problems']):,}", "problems to look at") + "</div>")
    html.append("<div class=cols><section><h2>Files</h2>" +
                ("<p class=meta>The files also keep anything collected by earlier runs.</p>"
                 if report.get("limit") and not report["first_run"] else "") +
                table(["Table", "Rows"], [(n, c) for n, c in report["entities"].items()]) + "</section>")
    traffic = [("Requests sent", rq.get("requests", 0)), ("Retried after a fault", rq.get("retries", 0)),
               ("Site was busy or down (5xx)", sum(v for k, v in rq.items() if k.startswith("http_5"))),
               ("Asked to slow down (429)", rq.get("http_429", 0)), ("Connection dropped", rq.get("connection_errors", 0)),
               ("Refused (403)", rq.get("http_403", 0)), ("Missing pages (404)", rq.get("http_404", 0)),
               ("Not allowed by robots.txt", rq.get("robots_disallowed", 0))]
    html.append("<section><h2>Requests</h2>" + table(["What happened", "Count"], traffic) + "</section></div>")
    if report["problems"]:
        shown = report["problems"][:50]
        html.append("<h2>Problems</h2>")
        reasons = Counter((x["kind"], x["error"]) for x in report["problems"])
        if len(report["problems"]) > len(shown):
            html.append(f"<p class=meta>Showing {len(shown)} of {len(report['problems']):,}. "
                        "The full list is in failures.csv.</p>")
        html.append(table(["Type", "Reason", "How many"], [(k.capitalize(), e, n) for (k, e), n in reasons.most_common()]))
        html.append("<p></p>" + table(["Type", "Address", "Reason"],
                                      [(x["kind"].capitalize(), x["url"], x["error"]) for x in shown]))
    return "".join(html) + "</main></html>"


def write_report(report: dict[str, Any], out: Path) -> None:
    write_json(out / "report.json", report)
    replace_file(out / "report.html", lambda h: h.write(page(report)))
    write_csv(out / "failures.csv", ["kind", "profile_id", "url", "error"], report["problems"])
