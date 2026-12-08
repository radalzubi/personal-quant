"""Independent catalog pagination, each with its own completeness and cursor trail."""

from .collect import Collector
from .store import now


def audit(db):
    c = Collector(db)
    reports = []
    for path, params, limit in [
        ("series", {"category": "Climate and Weather"}, 1),
        ("events", {"series_ticker": "KXHIGHNY", "status": "open", "limit": 100}, 3),
        ("markets", {"series_ticker": "KXHIGHNY", "status": "open", "limit": 100}, 3),
        ("historical/markets", {"series_ticker": "KXHIGHNY", "limit": 100}, 1),
    ]:
        try:
            items, complete = c.pages(path, params, limit)
            reports.append(
                {
                    "route": path,
                    "scope": params,
                    "rows": len(items),
                    "scope_complete": complete,
                }
            )
        except (OSError, ValueError, KeyError) as exc:
            reports.append({"route": path, "blocked": str(exc)[:180]})
            db.execute(
                "INSERT INTO incident VALUES(?,?,?)", (now(), path, str(exc)[:180])
            )
    return reports
