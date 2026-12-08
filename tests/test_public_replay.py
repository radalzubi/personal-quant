"""Exercise the distributed public-data path from initialization through the dashboard."""
import json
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
            with sqlite3.connect(db) as ledger:
                cpi = json.loads(ledger.execute("select result from attempt where program='First-release CPI distribution'").fetchone()[0])
                self.assertEqual(cpi["walk_forward_releases"], 27)
                self.assertAlmostEqual(cpi["ridge_MAE_pp"], 0.1661747, places=6)
                self.assertEqual(ledger.execute("select count(*) from paper_order").fetchone()[0], 0)
