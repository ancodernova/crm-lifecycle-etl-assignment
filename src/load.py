"""Load cleaned CRM entities, routing decisions, snapshots, and CSV queues idempotently."""

from __future__ import annotations

import csv
import json
import logging
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from src.config import PipelineConfig
from src.rules import ALL_TEAMS, TEAM_FILE_SLUGS, RoutedLead
from src.transform import QuarantineRecord, TransformedData

logger = logging.getLogger(__name__)

QUEUE_CSV_COLUMNS: List[str] = [
    "lead_id",
    "first_name",
    "last_name",
    "email",
    "phone",
    "phone_valid",
    "company",
    "company_size",
    "industry",
    "country",
    "source",
    "owner",
    "lifecycle_stage",
    "assigned_team",
    "priority",
    "routing_reason",
    "lead_score",
    "last_activity_date",
    "last_engagement_date",
    "days_since_last_engagement",
    "open_opp_id",
    "open_opp_stage",
    "open_opp_amount",
    "order_count",
    "customer_ltv",
    "latest_order_date",
    "max_contract_end_date",
    "days_to_contract_end",
    "unresolved_ticket_count",
    "blocking_ticket_count",
    "top_blocking_ticket_id",
    "as_of_date",
]

REJECTS_CSV_COLUMNS: List[str] = [
    "source_table",
    "record_id",
    "raw_lead_id",
    "canonical_lead_id",
    "reason",
    "raw_payload",
]

DDL_STATEMENTS: str = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS dim_leads (
    lead_id TEXT PRIMARY KEY,
    first_name TEXT,
    last_name TEXT,
    email TEXT NOT NULL UNIQUE,
    phone TEXT,
    phone_valid INTEGER NOT NULL,
    company TEXT,
    company_size INTEGER,
    industry TEXT,
    country TEXT,
    source TEXT,
    lead_status TEXT NOT NULL,
    created_date TEXT NOT NULL,
    owner TEXT,
    merged_duplicate_count INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS lead_id_map (
    raw_lead_id TEXT PRIMARY KEY,
    canonical_lead_id TEXT NOT NULL REFERENCES dim_leads(lead_id)
);

CREATE TABLE IF NOT EXISTS fact_activities (
    activity_id TEXT PRIMARY KEY,
    lead_id TEXT NOT NULL REFERENCES dim_leads(lead_id),
    raw_lead_id TEXT NOT NULL,
    activity_type TEXT NOT NULL,
    activity_date TEXT NOT NULL,
    points INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS fact_opportunities (
    opp_id TEXT PRIMARY KEY,
    lead_id TEXT NOT NULL REFERENCES dim_leads(lead_id),
    raw_lead_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    amount REAL NOT NULL,
    close_date TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fact_orders (
    order_id TEXT PRIMARY KEY,
    lead_id TEXT NOT NULL REFERENCES dim_leads(lead_id),
    raw_lead_id TEXT NOT NULL,
    order_date TEXT NOT NULL,
    amount REAL NOT NULL,
    contract_end_date TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fact_tickets (
    ticket_id TEXT PRIMARY KEY,
    lead_id TEXT NOT NULL REFERENCES dim_leads(lead_id),
    raw_lead_id TEXT NOT NULL,
    opened_date TEXT NOT NULL,
    status TEXT NOT NULL,
    severity TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quarantine_records (
    as_of_date TEXT NOT NULL,
    source_table TEXT NOT NULL,
    record_id TEXT NOT NULL,
    raw_lead_id TEXT NOT NULL,
    canonical_lead_id TEXT,
    reason TEXT NOT NULL,
    raw_payload TEXT NOT NULL,
    PRIMARY KEY (as_of_date, source_table, record_id, reason)
);

CREATE TABLE IF NOT EXISTS lead_lifecycle_current (
    lead_id TEXT PRIMARY KEY REFERENCES dim_leads(lead_id),
    as_of_date TEXT NOT NULL,
    rule_version TEXT NOT NULL,
    lifecycle_stage TEXT NOT NULL,
    assigned_team TEXT NOT NULL,
    priority TEXT NOT NULL,
    priority_rank INTEGER NOT NULL,
    routing_reason TEXT NOT NULL,
    lead_score INTEGER NOT NULL,
    total_activities INTEGER NOT NULL,
    last_activity_date TEXT,
    last_engagement_date TEXT NOT NULL,
    days_since_last_engagement INTEGER NOT NULL,
    is_customer INTEGER NOT NULL,
    order_count INTEGER NOT NULL,
    customer_ltv REAL NOT NULL,
    latest_order_date TEXT,
    max_contract_end_date TEXT,
    days_to_contract_end INTEGER,
    is_in_renewal_window INTEGER NOT NULL,
    is_lapsed_customer INTEGER NOT NULL,
    open_opp_id TEXT,
    open_opp_stage TEXT,
    open_opp_amount REAL,
    has_closed_lost_opp INTEGER NOT NULL,
    total_tickets INTEGER NOT NULL,
    unresolved_ticket_count INTEGER NOT NULL,
    blocking_ticket_count INTEGER NOT NULL,
    has_escalated_ticket INTEGER NOT NULL,
    has_high_severity_open_ticket INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS lead_lifecycle_snapshots (
    as_of_date TEXT NOT NULL,
    lead_id TEXT NOT NULL REFERENCES dim_leads(lead_id),
    rule_version TEXT NOT NULL,
    lifecycle_stage TEXT NOT NULL,
    assigned_team TEXT NOT NULL,
    priority TEXT NOT NULL,
    priority_rank INTEGER NOT NULL,
    lead_score INTEGER NOT NULL,
    customer_ltv REAL NOT NULL,
    routing_reason TEXT NOT NULL,
    loaded_at_utc TEXT NOT NULL,
    PRIMARY KEY (as_of_date, lead_id)
);

CREATE TABLE IF NOT EXISTS etl_rule_versions (
    rule_version TEXT PRIMARY KEY,
    activity_weights_json TEXT NOT NULL,
    thresholds_json TEXT NOT NULL,
    loaded_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS etl_run_log (
    as_of_date TEXT PRIMARY KEY,
    rule_version TEXT NOT NULL,
    status TEXT NOT NULL,
    raw_leads INTEGER NOT NULL,
    clean_leads INTEGER NOT NULL,
    quarantined_rows INTEGER NOT NULL,
    routed_leads INTEGER NOT NULL,
    stage_counts_json TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_lifecycle_stage ON lead_lifecycle_current(lifecycle_stage);
CREATE INDEX IF NOT EXISTS idx_lifecycle_team_prio ON lead_lifecycle_current(assigned_team, priority_rank);
CREATE INDEX IF NOT EXISTS idx_orders_lead ON fact_orders(lead_id);
CREATE INDEX IF NOT EXISTS idx_tickets_lead_status ON fact_tickets(lead_id, status, severity);
"""


def _iso(value: Optional[object]) -> Optional[str]:
    return value.isoformat() if value is not None else None


def load_warehouse(
    transformed: TransformedData,
    routed_leads: List[RoutedLead],
    config: PipelineConfig,
) -> Dict[str, int]:
    """Load all normalized tables, routing state, and daily snapshots into SQLite idempotently."""
    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    as_of_str = config.as_of_date.isoformat()
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    conn = sqlite3.connect(str(config.db_path))
    try:
        conn.executescript(DDL_STATEMENTS)
        with conn:
            # Replace current-state tables atomically in child-to-parent FK order
            for table_name in (
                "lead_lifecycle_current",
                "fact_tickets",
                "fact_orders",
                "fact_opportunities",
                "fact_activities",
                "lead_id_map",
            ):
                conn.execute(f"DELETE FROM {table_name}")

            # Remove snapshot/quarantine rows only for this as_of_date (preserving other days)
            conn.execute(
                "DELETE FROM lead_lifecycle_snapshots WHERE as_of_date = ?", (as_of_str,)
            )
            conn.execute(
                "DELETE FROM quarantine_records WHERE as_of_date = ?", (as_of_str,)
            )
            # Prune orphaned dim_leads no longer referenced by any historical snapshot
            conn.execute(
                """
                DELETE FROM dim_leads
                WHERE lead_id NOT IN (SELECT DISTINCT lead_id FROM lead_lifecycle_snapshots)
                """
            )

            conn.executemany(
                """
                INSERT INTO dim_leads (
                    lead_id, first_name, last_name, email, phone, phone_valid,
                    company, company_size, industry, country, source, lead_status,
                    created_date, owner, merged_duplicate_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(lead_id) DO UPDATE SET
                    first_name = excluded.first_name,
                    last_name = excluded.last_name,
                    email = excluded.email,
                    phone = excluded.phone,
                    phone_valid = excluded.phone_valid,
                    company = excluded.company,
                    company_size = excluded.company_size,
                    industry = excluded.industry,
                    country = excluded.country,
                    source = excluded.source,
                    lead_status = excluded.lead_status,
                    created_date = excluded.created_date,
                    owner = excluded.owner,
                    merged_duplicate_count = excluded.merged_duplicate_count
                """,
                [
                    (
                        l.lead_id,
                        l.first_name,
                        l.last_name,
                        l.email,
                        l.phone,
                        1 if l.phone_valid else 0,
                        l.company,
                        l.company_size,
                        l.industry,
                        l.country,
                        l.source,
                        l.lead_status,
                        l.created_date.isoformat(),
                        l.owner,
                        l.merged_duplicate_count,
                    )
                    for l in transformed.leads
                ],
            )

            conn.executemany(
                "INSERT INTO lead_id_map (raw_lead_id, canonical_lead_id) VALUES (?, ?)",
                sorted(transformed.lead_id_mapping.items()),
            )

            conn.executemany(
                """
                INSERT INTO fact_activities (
                    activity_id, lead_id, raw_lead_id, activity_type, activity_date, points
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        a.activity_id,
                        a.lead_id,
                        a.raw_lead_id,
                        a.activity_type,
                        a.activity_date.isoformat(),
                        config.activity_weights.get(a.activity_type, 0),
                    )
                    for a in transformed.activities
                ],
            )

            conn.executemany(
                """
                INSERT INTO fact_opportunities (
                    opp_id, lead_id, raw_lead_id, stage, amount, close_date
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        o.opp_id,
                        o.lead_id,
                        o.raw_lead_id,
                        o.stage,
                        o.amount,
                        o.close_date.isoformat(),
                    )
                    for o in transformed.opportunities
                ],
            )

            conn.executemany(
                """
                INSERT INTO fact_orders (
                    order_id, lead_id, raw_lead_id, order_date, amount, contract_end_date
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        o.order_id,
                        o.lead_id,
                        o.raw_lead_id,
                        o.order_date.isoformat(),
                        o.amount,
                        o.contract_end_date.isoformat(),
                    )
                    for o in transformed.orders
                ],
            )

            conn.executemany(
                """
                INSERT INTO fact_tickets (
                    ticket_id, lead_id, raw_lead_id, opened_date, status, severity
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        t.ticket_id,
                        t.lead_id,
                        t.raw_lead_id,
                        t.opened_date.isoformat(),
                        t.status,
                        t.severity,
                    )
                    for t in transformed.tickets
                ],
            )

            conn.executemany(
                """
                INSERT INTO quarantine_records (
                    as_of_date, source_table, record_id, raw_lead_id, canonical_lead_id, reason, raw_payload
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        as_of_str,
                        q.source_table,
                        q.record_id,
                        q.raw_lead_id,
                        q.canonical_lead_id,
                        q.reason,
                        q.raw_payload,
                    )
                    for q in transformed.quarantine
                ],
            )

            conn.executemany(
                """
                INSERT INTO lead_lifecycle_current (
                    lead_id, as_of_date, rule_version, lifecycle_stage, assigned_team,
                    priority, priority_rank, routing_reason, lead_score, total_activities,
                    last_activity_date, last_engagement_date, days_since_last_engagement,
                    is_customer, order_count, customer_ltv, latest_order_date,
                    max_contract_end_date, days_to_contract_end, is_in_renewal_window,
                    is_lapsed_customer, open_opp_id, open_opp_stage, open_opp_amount,
                    has_closed_lost_opp, total_tickets, unresolved_ticket_count,
                    blocking_ticket_count, has_escalated_ticket, has_high_severity_open_ticket
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        r.lead_id,
                        as_of_str,
                        config.rule_version,
                        r.lifecycle_stage,
                        r.assigned_team,
                        r.priority,
                        r.priority_rank,
                        r.routing_reason,
                        r.features.lead_score,
                        r.features.total_activities,
                        _iso(r.features.last_activity_date),
                        r.features.last_engagement_date.isoformat(),
                        r.features.days_since_last_engagement,
                        1 if r.features.is_customer else 0,
                        r.features.order_count,
                        r.features.customer_ltv,
                        _iso(r.features.latest_order_date),
                        _iso(r.features.max_contract_end_date),
                        r.features.days_to_contract_end,
                        1 if r.features.is_in_renewal_window else 0,
                        1 if r.features.is_lapsed_customer else 0,
                        r.features.open_opp_id,
                        r.features.open_opp_stage,
                        r.features.open_opp_amount,
                        1 if r.features.has_closed_lost_opp else 0,
                        r.features.total_tickets,
                        r.features.unresolved_ticket_count,
                        r.features.blocking_ticket_count,
                        1 if r.features.has_escalated_ticket else 0,
                        1 if r.features.has_high_severity_open_ticket else 0,
                    )
                    for r in routed_leads
                ],
            )

            conn.executemany(
                """
                INSERT INTO lead_lifecycle_snapshots (
                    as_of_date, lead_id, rule_version, lifecycle_stage, assigned_team,
                    priority, priority_rank, lead_score, customer_ltv, routing_reason, loaded_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        as_of_str,
                        r.lead_id,
                        config.rule_version,
                        r.lifecycle_stage,
                        r.assigned_team,
                        r.priority,
                        r.priority_rank,
                        r.features.lead_score,
                        r.features.customer_ltv,
                        r.routing_reason,
                        now_utc,
                    )
                    for r in routed_leads
                ],
            )

            conn.execute(
                """
                INSERT INTO etl_rule_versions (
                    rule_version, activity_weights_json, thresholds_json, loaded_at_utc
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(rule_version) DO UPDATE SET
                    activity_weights_json = excluded.activity_weights_json,
                    thresholds_json = excluded.thresholds_json,
                    loaded_at_utc = excluded.loaded_at_utc
                """,
                (
                    config.rule_version,
                    json.dumps(config.activity_weights, sort_keys=True),
                    json.dumps(config.thresholds, sort_keys=True),
                    now_utc,
                ),
            )

            conn.execute(
                """
                INSERT INTO etl_run_log (
                    as_of_date, rule_version, status, raw_leads, clean_leads,
                    quarantined_rows, routed_leads, stage_counts_json, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(as_of_date) DO UPDATE SET
                    rule_version = excluded.rule_version,
                    status = excluded.status,
                    raw_leads = excluded.raw_leads,
                    clean_leads = excluded.clean_leads,
                    quarantined_rows = excluded.quarantined_rows,
                    routed_leads = excluded.routed_leads,
                    stage_counts_json = excluded.stage_counts_json,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (
                    as_of_str,
                    config.rule_version,
                    "SUCCESS",
                    transformed.stage_counts["leads"]["raw"],
                    len(transformed.leads),
                    len(transformed.quarantine),
                    len(routed_leads),
                    json.dumps(transformed.stage_counts, sort_keys=True),
                    now_utc,
                ),
            )

        db_counts = {
            "dim_leads": len(transformed.leads),
            "lead_id_map": len(transformed.lead_id_mapping),
            "fact_activities": len(transformed.activities),
            "fact_opportunities": len(transformed.opportunities),
            "fact_orders": len(transformed.orders),
            "fact_tickets": len(transformed.tickets),
            "quarantine_records": len(transformed.quarantine),
            "lead_lifecycle_current": len(routed_leads),
            "lead_lifecycle_snapshots": len(routed_leads),
        }
        logger.info("LOAD_DB  path=%s counts=%s", config.db_path, db_counts)
        return db_counts
    finally:
        conn.close()


def _routed_to_csv_row(routed: RoutedLead, as_of_str: str) -> Dict[str, object]:
    feat = routed.features
    lead = feat.lead
    return {
        "lead_id": lead.lead_id,
        "first_name": lead.first_name or "",
        "last_name": lead.last_name or "",
        "email": lead.email,
        "phone": lead.phone or "",
        "phone_valid": "true" if lead.phone_valid else "false",
        "company": lead.company or "",
        "company_size": "" if lead.company_size is None else lead.company_size,
        "industry": lead.industry or "",
        "country": lead.country or "",
        "source": lead.source or "",
        "owner": lead.owner or "",
        "lifecycle_stage": routed.lifecycle_stage,
        "assigned_team": routed.assigned_team,
        "priority": routed.priority,
        "routing_reason": routed.routing_reason,
        "lead_score": feat.lead_score,
        "last_activity_date": _iso(feat.last_activity_date) or "",
        "last_engagement_date": feat.last_engagement_date.isoformat(),
        "days_since_last_engagement": feat.days_since_last_engagement,
        "open_opp_id": feat.open_opp_id or "",
        "open_opp_stage": feat.open_opp_stage or "",
        "open_opp_amount": "" if feat.open_opp_amount is None else f"{feat.open_opp_amount:.2f}",
        "order_count": feat.order_count,
        "customer_ltv": f"{feat.customer_ltv:.2f}",
        "latest_order_date": _iso(feat.latest_order_date) or "",
        "max_contract_end_date": _iso(feat.max_contract_end_date) or "",
        "days_to_contract_end": "" if feat.days_to_contract_end is None else feat.days_to_contract_end,
        "unresolved_ticket_count": feat.unresolved_ticket_count,
        "blocking_ticket_count": feat.blocking_ticket_count,
        "top_blocking_ticket_id": feat.top_blocking_ticket_id or "",
        "as_of_date": as_of_str,
    }


def write_output_csvs(
    routed_leads: List[RoutedLead],
    quarantine_records: List[QuarantineRecord],
    config: PipelineConfig,
) -> Dict[str, Path]:
    """Write one sorted queue CSV per team and output/rejects.csv atomically."""
    queues_dir = config.output_dir / "queues"
    queues_dir.mkdir(parents=True, exist_ok=True)
    as_of_str = config.as_of_date.isoformat()

    # Remove stale queue CSVs from prior rule configurations
    expected_filenames = {f"{TEAM_FILE_SLUGS[team]}.csv" for team in ALL_TEAMS}
    for existing_csv in queues_dir.glob("*.csv"):
        if existing_csv.name not in expected_filenames:
            existing_csv.unlink()

    by_team: Dict[str, List[RoutedLead]] = defaultdict(list)
    for item in routed_leads:
        by_team[item.assigned_team].append(item)

    written_paths: Dict[str, Path] = {}
    for team in ALL_TEAMS:
        slug = TEAM_FILE_SLUGS[team]
        out_path = queues_dir / f"{slug}.csv"
        rows = by_team[team]
        with out_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=QUEUE_CSV_COLUMNS)
            writer.writeheader()
            for item in rows:
                writer.writerow(_routed_to_csv_row(item, as_of_str))
        written_paths[team] = out_path
        logger.info("WRITE_QUEUE %-30s rows=%d path=%s", team, len(rows), out_path.name)

    rejects_path = config.output_dir / "rejects.csv"
    sorted_rejects = sorted(
        quarantine_records,
        key=lambda q: (q.source_table, q.record_id, q.reason),
    )
    with rejects_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=REJECTS_CSV_COLUMNS)
        writer.writeheader()
        for rec in sorted_rejects:
            writer.writerow(
                {
                    "source_table": rec.source_table,
                    "record_id": rec.record_id,
                    "raw_lead_id": rec.raw_lead_id,
                    "canonical_lead_id": rec.canonical_lead_id or "",
                    "reason": rec.reason,
                    "raw_payload": rec.raw_payload,
                }
            )
    written_paths["rejects"] = rejects_path
    logger.info("WRITE_REJECTS rows=%d path=%s", len(sorted_rejects), rejects_path.name)

    return written_paths
