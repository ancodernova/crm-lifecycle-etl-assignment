"""End-to-end integration tests for idempotency, queue completeness, and rule history."""

from __future__ import annotations

import csv
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from src.config import PROJECT_ROOT
from src.pipeline import run_pipeline
from src.rules import ALL_TEAMS, TEAM_FILE_SLUGS


class EndToEndPipelineTests(unittest.TestCase):
    def test_end_to_end_idempotency_and_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir) / "output"
            db_path = out_dir / "crm_warehouse.db"

            res1 = run_pipeline(
                as_of_date="2026-11-16",
                raw_dir=PROJECT_ROOT / "data" / "raw",
                output_dir=out_dir,
                db_path=db_path,
            )
            res2 = run_pipeline(
                as_of_date="2026-11-16",
                raw_dir=PROJECT_ROOT / "data" / "raw",
                output_dir=out_dir,
                db_path=db_path,
            )

            self.assertEqual(len(res1.routed_leads), 240)
            self.assertEqual(len(res2.routed_leads), 240)
            self.assertEqual(res1.db_counts, res2.db_counts)

            conn = sqlite3.connect(str(db_path))
            try:
                expected_counts = {
                    "dim_leads": 240,
                    "lead_id_map": 250,
                    "fact_activities": 942,
                    "fact_opportunities": 99,
                    "fact_orders": 66,
                    "fact_tickets": 81,
                    "quarantine_records": 43,
                    "lead_lifecycle_current": 240,
                    "lead_lifecycle_snapshots": 240,
                    "etl_rule_versions": 1,
                    "etl_run_log": 1,
                }
                for table, expected in expected_counts.items():
                    actual = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    self.assertEqual(actual, expected, f"Mismatch in {table} after re-run")
            finally:
                conn.close()

            # Verify every team queue CSV exists and sums cleanly to 240 unique leads
            queued_ids = []
            for team in ALL_TEAMS:
                q_path = out_dir / "queues" / f"{TEAM_FILE_SLUGS[team]}.csv"
                self.assertTrue(q_path.exists(), f"Missing queue file {q_path}")
                with q_path.open("r", newline="", encoding="utf-8") as fh:
                    rows = list(csv.DictReader(fh))
                queued_ids.extend(row["lead_id"] for row in rows)
                self.assertTrue(all(row["assigned_team"] == team for row in rows))

            self.assertEqual(len(queued_ids), 240)
            self.assertEqual(len(set(queued_ids)), 240)

            with (out_dir / "rejects.csv").open("r", newline="", encoding="utf-8") as fh:
                reject_rows = list(csv.DictReader(fh))
            self.assertEqual(len(reject_rows), 43)

    def test_rule_change_preserves_prior_daily_snapshot_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            out_dir = tmp / "output"
            db_path = out_dir / "crm_warehouse.db"

            # Day 1 with baseline v1.0.0 rules (sql_score_min = 60)
            run_pipeline(
                as_of_date="2026-11-16",
                raw_dir=PROJECT_ROOT / "data" / "raw",
                output_dir=out_dir,
                db_path=db_path,
            )

            # Day 2 with updated v1.1.0 rules (sql_score_min = 70)
            with (PROJECT_ROOT / "src" / "rules_config.json").open("r", encoding="utf-8") as fh:
                updated_rules = json.load(fh)
            updated_rules["rule_version"] = "1.1.0"
            updated_rules["thresholds"]["sql_score_min"] = 70
            custom_rules_path = tmp / "rules_v1_1.json"
            with custom_rules_path.open("w", encoding="utf-8") as fh:
                json.dump(updated_rules, fh)

            run_pipeline(
                as_of_date="2026-11-17",
                raw_dir=PROJECT_ROOT / "data" / "raw",
                output_dir=out_dir,
                db_path=db_path,
                rules_path=custom_rules_path,
            )

            conn = sqlite3.connect(str(db_path))
            try:
                snap_summary = conn.execute(
                    """
                    SELECT as_of_date, rule_version, COUNT(*)
                    FROM lead_lifecycle_snapshots
                    GROUP BY as_of_date, rule_version
                    ORDER BY as_of_date
                    """
                ).fetchall()
                self.assertEqual(
                    snap_summary,
                    [("2026-11-16", "1.0.0", 240), ("2026-11-17", "1.1.0", 240)],
                )
                versions = conn.execute(
                    "SELECT rule_version FROM etl_rule_versions ORDER BY rule_version"
                ).fetchall()
                self.assertEqual(versions, [("1.0.0",), ("1.1.0",)])
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
