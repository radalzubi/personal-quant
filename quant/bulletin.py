"""Restrict the BLS release parser to the actual embargo, title and opening headline."""

import re
from datetime import datetime
from html.parser import HTMLParser
from zoneinfo import ZoneInfo


class Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, value):
        self.parts.append(value)


def extract(raw):
    parser = Text()
    parser.feed(raw.decode("utf-8", errors="strict"))
    s = " ".join(" ".join(parser.parts).split())
    dt = re.search(
        r"8:30 a\.m\. \(ET\) (\w+, \w+ \d{1,2}, \d{4})\s+(USDL-\d\d-\d+)", s, re.I
    )
    title = re.search(r"CONSUMER PRICE INDEX\s*[-–]\s*([A-Z]+ \d{4})", s)
    h = re.search(
        r"The Consumer Price Index for All Urban Consumers \(CPI-U\) (increased|rose|decreased|fell|declined|was unchanged)(?: ([0-9.]+) percent)?([^.]*(?:\.[0-9][^.]*|))",
        s,
        re.I,
    )
    if not dt or not title or not h or "seasonally adjusted" not in h.group(0).lower():
        raise ValueError("unrecognized monthly release header")
    if "over the 2 months" in h.group(0).lower():
        raise ValueError("multi-month headline; excluded")
    stamp = datetime.strptime(dt[1], "%A, %B %d, %Y").replace(
        hour=8, minute=30, tzinfo=ZoneInfo("America/New_York")
    )
    value = 0 if h[1].lower() == "was unchanged" else float(h[2])
    if h[1].lower() in ("declined", "decreased", "fell"):
        value = -value
    return dict(
        release=dt[2],
        period=title[1],
        pct=value,
        published=stamp.isoformat(),
        interval_months=1,
    )


def original_headlines(db, clock, names=None):
    """Earliest published issue and first captured version; preserve subsequent revisions separately."""
    from .store import instant, unpack

    t = instant(clock)
    period_rows = {}
    for row in db.execute(
        """SELECT r.*, b.data FROM receipt r JOIN blob b USING(hash)
             WHERE kind='cpi_release' AND valid<=? AND seen<=?
             ORDER BY valid,seen,r.rowid""",
        (t, t),
    ):
        if names is not None and row["name"] not in names:
            continue
        period = unpack(row)["period"].upper()
        period_rows.setdefault(period, dict(row))
    return period_rows
