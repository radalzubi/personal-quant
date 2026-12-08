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
        correction_notice=bool(
            re.search(
                r"\b(?:reissued|re-issued|corrected release|corrected version)\b",
                s,
                re.I,
            )
        ),
    )


def official_single_month(row, fields):
    from decimal import Decimal
    from .store import instant

    value = fields.get("pct")
    interval = fields.get("interval_months")
    # The original nine archival extracts recorded the monthly interval in their receipt metadata.
    if (
        interval is None
        and row["representation"]
        == "extracted headline CPI-U seasonally adjusted monthly percent and official embargo timestamp"
    ):
        interval = 1
    if type(value) not in (int, float) or interval != 1:
        return False
    published = datetime.fromisoformat(fields["published"].replace("Z", "+00:00"))
    archive = published.astimezone(ZoneInfo("America/New_York")).strftime(
        "cpi_%m%d%Y.htm"
    )
    return (
        row["url"]
        in (
            "https://www.bls.gov/news.release/cpi.nr0.htm",
            "https://www.bls.gov/news.release/archives/" + archive,
        )
        and row["name"] == fields.get("release")
        and re.fullmatch(r"USDL-\d{2}-\d+", row["name"]) is not None
        and row["valid"] == instant(fields["published"])
        and Decimal(str(value)).is_finite()
        and Decimal(str(value)) * 10 == (Decimal(str(value)) * 10).to_integral_value()
    )


def original_headlines(db, clock, names=None, *, official_only=False):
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
        fields = unpack(row)
        if official_only and not official_single_month(row, fields):
            continue
        period = fields["period"].upper()
        period_rows.setdefault(period, dict(row))
    return period_rows
