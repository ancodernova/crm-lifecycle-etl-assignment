"""Extract raw CRM CSV files as unmodified text records with schema validation."""

from __future__ import annotations

import csv
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Tuple

logger = logging.getLogger(__name__)

EXPECTED_SCHEMAS: Dict[str, Tuple[str, ...]] = {
    "leads": (
        "lead_id",
        "first_name",
        "last_name",
        "email",
        "phone",
        "company",
        "company_size",
        "industry",
        "country",
        "source",
        "lead_status",
        "created_date",
        "owner",
    ),
    "activities": ("activity_id", "lead_id", "activity_type", "activity_date"),
    "opportunities": ("opp_id", "lead_id", "stage", "amount", "close_date"),
    "orders": ("order_id", "lead_id", "order_date", "amount", "contract_end_date"),
    "tickets": ("ticket_id", "lead_id", "opened_date", "status", "severity"),
}


@dataclass(frozen=True)
class ExtractedData:
    """Raw string-typed records extracted from all five source CSV files."""

    leads: List[Dict[str, str]]
    activities: List[Dict[str, str]]
    opportunities: List[Dict[str, str]]
    orders: List[Dict[str, str]]
    tickets: List[Dict[str, str]]

    def row_counts(self) -> Dict[str, int]:
        return {
            "leads": len(self.leads),
            "activities": len(self.activities),
            "opportunities": len(self.opportunities),
            "orders": len(self.orders),
            "tickets": len(self.tickets),
        }


def _read_csv_table(csv_path: Path, expected_columns: Tuple[str, ...]) -> List[Dict[str, str]]:
    """Read a UTF-8 CSV file as raw strings and assert all expected columns exist."""
    if not csv_path.exists():
        raise FileNotFoundError(f"Missing required raw extract file: {csv_path}")

    with csv_path.open("r", newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames is None:
            raise ValueError(f"Extract file is empty or missing header row: {csv_path}")
        missing = [col for col in expected_columns if col not in reader.fieldnames]
        if missing:
            raise ValueError(f"Extract {csv_path.name} missing required columns: {missing}")

        rows: List[Dict[str, str]] = []
        for row in reader:
            # Normalize missing trailing CSV cells (None) to "" while keeping raw text untouched
            rows.append({k: ("" if v is None else v) for k, v in row.items() if k is not None})
        return rows


def extract_all(raw_dir: Path) -> ExtractedData:
    """Extract all five CRM CSV extracts and log raw row counts."""
    tables: Dict[str, List[Dict[str, str]]] = {}
    for table_name, columns in EXPECTED_SCHEMAS.items():
        csv_path = raw_dir / f"{table_name}.csv"
        rows = _read_csv_table(csv_path, columns)
        tables[table_name] = rows
        logger.info("EXTRACT %-14s raw_rows=%d (%s)", table_name, len(rows), csv_path.name)

    return ExtractedData(
        leads=tables["leads"],
        activities=tables["activities"],
        opportunities=tables["opportunities"],
        orders=tables["orders"],
        tickets=tables["tickets"],
    )
