"""Configuration loading and validation for the CRM Lifecycle ETL pipeline."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Dict, FrozenSet, Optional, Tuple, Union


PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent
DEFAULT_RULES_PATH = PACKAGE_DIR / "rules_config.json"


@dataclass(frozen=True)
class PipelineConfig:
    """Immutable configuration loaded from rules_config.json plus runtime paths."""

    as_of_date: date
    rule_version: str
    raw_dir: Path
    output_dir: Path
    db_path: Path
    date_formats: Tuple[str, ...]
    activity_weights: Dict[str, int]
    thresholds: Dict[str, float]
    lead_statuses: FrozenSet[str]
    activity_types: FrozenSet[str]
    opportunity_stages: FrozenSet[str]
    open_opportunity_stages: FrozenSet[str]
    ticket_statuses: FrozenSet[str]
    ticket_severities: FrozenSet[str]
    country_mapping: Dict[str, str]


def parse_iso_date(value: str) -> date:
    """Parse an ISO YYYY-MM-DD date string into a datetime.date."""
    return datetime.strptime(value.strip(), "%Y-%m-%d").date()


def load_config(
    as_of_date: Optional[Union[str, date]] = None,
    raw_dir: Optional[Path] = None,
    output_dir: Optional[Path] = None,
    db_path: Optional[Path] = None,
    rules_path: Path = DEFAULT_RULES_PATH,
) -> PipelineConfig:
    """Load declarative pipeline rules and bind parameterized execution settings."""
    with rules_path.open("r", encoding="utf-8") as fh:
        raw_rules = json.load(fh)

    if as_of_date is None:
        resolved_as_of = parse_iso_date(raw_rules["default_as_of_date"])
    elif isinstance(as_of_date, date) and not isinstance(as_of_date, datetime):
        resolved_as_of = as_of_date
    elif isinstance(as_of_date, datetime):
        resolved_as_of = as_of_date.date()
    else:
        resolved_as_of = parse_iso_date(str(as_of_date))

    resolved_raw_dir = Path(raw_dir) if raw_dir is not None else PROJECT_ROOT / "data" / "raw"
    resolved_output_dir = Path(output_dir) if output_dir is not None else PROJECT_ROOT / "output"
    resolved_db_path = (
        Path(db_path) if db_path is not None else resolved_output_dir / "crm_warehouse.db"
    )

    valid_values = raw_rules["valid_values"]
    return PipelineConfig(
        as_of_date=resolved_as_of,
        rule_version=str(raw_rules["rule_version"]),
        raw_dir=resolved_raw_dir,
        output_dir=resolved_output_dir,
        db_path=resolved_db_path,
        date_formats=tuple(raw_rules["date_formats"]),
        activity_weights={k: int(v) for k, v in raw_rules["activity_weights"].items()},
        thresholds={k: float(v) for k, v in raw_rules["thresholds"].items()},
        lead_statuses=frozenset(valid_values["lead_statuses"]),
        activity_types=frozenset(valid_values["activity_types"]),
        opportunity_stages=frozenset(valid_values["opportunity_stages"]),
        open_opportunity_stages=frozenset(valid_values["open_opportunity_stages"]),
        ticket_statuses=frozenset(valid_values["ticket_statuses"]),
        ticket_severities=frozenset(valid_values["ticket_severities"]),
        country_mapping={k.lower(): v for k, v in raw_rules["country_mapping"].items()},
    )
