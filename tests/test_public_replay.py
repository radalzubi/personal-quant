"""Exercise the distributed public-data path from initialization through the dashboard."""
import json
from contextlib import closing
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class PublicReplay(unittest.TestCase):
    def test_frozen_research_and_offline_dashboard(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "research.sqlite"
            dashboard = Path(folder) / "Dashboard.html"
            def run(*args):
                return subprocess.run([sys.executable, "-m", *args], check=True,
                                      capture_output=True, text=True).stdout

            run("quant.bootstrap", str(db))
            args = ("quant", "replay", "--db", str(db), "--as-of", "2026-12-07T21:36:05.671Z")
            self.assertEqual(run(*args), run(*args))
            run("quant", "verify", "--db", str(db))
            run("quant", "dashboard", "--db", str(db), "--out", str(dashboard))
            self.assertIn("First-release CPI distribution", dashboard.read_text())
            with closing(sqlite3.connect(db)) as ledger:
                cpi = json.loads(ledger.execute("select result from attempt where program='First-release CPI distribution'").fetchone()[0])
                self.assertEqual(cpi["walk_forward_releases"], 27)
                self.assertAlmostEqual(cpi["ridge_MAE_pp"], 0.1661747, places=6)
                self.assertEqual(ledger.execute("select count(*) from paper_order").fetchone()[0], 0)

            run("quant", "replay", "--db", str(db))
            with closing(sqlite3.connect(db)) as ledger:
                notice = json.loads(ledger.execute(
                    "SELECT result FROM attempt WHERE program='FOMC notice to overnight funding rate' ORDER BY asof DESC LIMIT 1"
                ).fetchone()[0])
                self.assertEqual(notice["scored"], 4)
                self.assertEqual(notice["missing_notices"], [])
                self.assertEqual(notice["model_worse_than_persistence"], ["2025-01-30"])
