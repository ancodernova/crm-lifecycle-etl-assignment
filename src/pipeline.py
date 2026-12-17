"""End-to-end CRM Lifecycle ETL pipeline runner and CLI entrypoint."""

from __future__ import annotations

import argparse
import logging
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Union

from src.config import DEFAULT_RULES_PATH, PipelineConfig, load_config
from src.extract import extract_all
from src.load import load_warehouse, write_output_csvs
from src.rules import RoutedLead, route_all_leads
from src.scoring import build_lead_features
from src.transform import TransformedData, transform_all

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PipelineResult:
    """Summary returned by a completed pipeline run."""

    config: PipelineConfig
    transformed: TransformedData
    routed_leads: List[RoutedLead]
    db_counts: Dict[str, int]
    written_paths: Dict[str, Path]


def _validate_invariants(transformed: TransformedData, routed: List[RoutedLead]) -> None:
    """Verify strict end-to-end accounting with zero drops or duplicate routing."""
    clean_ids = [lead.lead_id for lead in transformed.leads]
    routed_ids = [item.lead_id for item in routed]
    if len(clean_ids) != len(routed_ids) or set(clean_ids) != set(routed_ids):
        raise RuntimeError(
            f"Routing mismatch: clean_leads={len(clean_ids)} routed={len(routed_ids)}"
        )
    if len(set(routed_ids)) != len(routed_ids):
        raise RuntimeError("Duplicate canonical lead_id detected in routed output")


def run_pipeline(
    as_of_date: Optional[Union[str, date]] = None,
    raw_dir: Optional[Path] = None,
    output_dir: Optional[Path] = None,
    db_path: Optional[Path] = None,
    rules_path: Path = DEFAULT_RULES_PATH,
) -> PipelineResult:
    """Run Extract -> Transform -> Score -> Route -> Load -> Output CSVs."""
    config = load_config(
        as_of_date=as_of_date,
        raw_dir=raw_dir,
        output_dir=output_dir,
        db_path=db_path,
        rules_path=rules_path,
    )
    logger.info(
        "PIPELINE START as_of_date=%s rule_version=%s raw_dir=%s output_dir=%s",
        config.as_of_date.isoformat(),
        config.rule_version,
        config.raw_dir,
        config.output_dir,
    )

    extracted = extract_all(config.raw_dir)
    transformed = transform_all(extracted, config)
    features = build_lead_features(transformed, config)
    routed = route_all_leads(features, config)
    _validate_invariants(transformed, routed)

    db_counts = load_warehouse(transformed, routed, config)
    written_paths = write_output_csvs(routed, transformed.quarantine, config)

    logger.info(
        "PIPELINE DONE as_of_date=%s clean_leads=%d routed=%d quarantined=%d",
        config.as_of_date.isoformat(),
        len(transformed.leads),
        len(routed),
        len(transformed.quarantine),
    )
    return PipelineResult(
        config=config,
        transformed=transformed,
        routed_leads=routed,
        db_counts=db_counts,
        written_paths=written_paths,
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the CRM Lifecycle ETL pipeline for a deterministic as-of date."
    )
    parser.add_argument(
        "--as-of-date",
        default=None,
        help="Reference date in YYYY-MM-DD format (defaults to rules_config.json default_as_of_date).",
    )
    parser.add_argument(
        "--raw-dir",
        type=Path,
        default=None,
        help="Directory containing the 5 raw CRM CSV files (defaults to data/raw).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directory for output queues and rejects.csv (defaults to output).",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=None,
        help="SQLite warehouse path (defaults to <output-dir>/crm_warehouse.db).",
    )
    parser.add_argument(
        "--rules-path",
        type=Path,
        default=DEFAULT_RULES_PATH,
        help="Path to rules_config.json.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Logging verbosity level.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)-7s %(name)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    run_pipeline(
        as_of_date=args.as_of_date,
        raw_dir=args.raw_dir,
        output_dir=args.output_dir,
        db_path=args.db_path,
        rules_path=args.rules_path,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
