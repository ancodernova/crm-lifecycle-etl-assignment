"""Validate, clean, normalize, deduplicate, and quarantine CRM extract records."""

from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Dict, FrozenSet, List, Optional, Set, Tuple

from src.config import PipelineConfig
from src.extract import ExtractedData

logger = logging.getLogger(__name__)

EMAIL_REGEX = re.compile(
    r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$"
)


@dataclass(frozen=True)
class QuarantineRecord:
    """Audit record for any quarantined or deduplicated-away source row."""

    source_table: str
    record_id: str
    raw_lead_id: str
    canonical_lead_id: Optional[str]
    reason: str
    raw_payload: str


@dataclass(frozen=True)
class CleanLead:
    """Deduplicated, normalized canonical lead record."""

    lead_id: str
    first_name: Optional[str]
    last_name: Optional[str]
    email: str
    phone: Optional[str]
    phone_valid: bool
    company: Optional[str]
    company_size: Optional[int]
    industry: Optional[str]
    country: Optional[str]
    source: Optional[str]
    lead_status: str
    created_date: date
    owner: Optional[str]
    merged_duplicate_count: int = 0


@dataclass(frozen=True)
class CleanActivity:
    """Validated, deduplicated activity reattached to a canonical lead."""

    activity_id: str
    lead_id: str
    raw_lead_id: str
    activity_type: str
    activity_date: date


@dataclass(frozen=True)
class CleanOpportunity:
    """Validated opportunity reattached to a canonical lead."""

    opp_id: str
    lead_id: str
    raw_lead_id: str
    stage: str
    amount: float
    close_date: date


@dataclass(frozen=True)
class CleanOrder:
    """Validated order reattached to a canonical lead."""

    order_id: str
    lead_id: str
    raw_lead_id: str
    order_date: date
    amount: float
    contract_end_date: date


@dataclass(frozen=True)
class CleanTicket:
    """Validated support ticket reattached to a canonical lead."""

    ticket_id: str
    lead_id: str
    raw_lead_id: str
    opened_date: date
    status: str
    severity: str


@dataclass
class TransformedData:
    """Cleaned relational datasets, ID mapping, quarantine log, and stage row counts."""

    leads: List[CleanLead]
    activities: List[CleanActivity]
    opportunities: List[CleanOpportunity]
    orders: List[CleanOrder]
    tickets: List[CleanTicket]
    lead_id_mapping: Dict[str, str]
    quarantine: List[QuarantineRecord] = field(default_factory=list)
    stage_counts: Dict[str, Dict[str, int]] = field(default_factory=dict)


def parse_date(raw_value: str, date_formats: Tuple[str, ...]) -> Optional[date]:
    """Parse a date string using configured formats; return None if blank or invalid."""
    text = (raw_value or "").strip()
    if not text:
        return None
    for fmt in date_formats:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def parse_amount(raw_value: str) -> Optional[float]:
    """Parse currency string (e.g. '$60,000') to a non-negative float."""
    text = (raw_value or "").strip()
    if not text:
        return None
    cleaned = text.replace("$", "").replace(",", "").strip()
    try:
        value = round(float(cleaned), 2)
    except ValueError:
        return None
    if value < 0:
        return None
    return value


def parse_company_size(raw_value: str) -> Tuple[Optional[int], bool]:
    """Parse optional employee count; returns (value_or_none, is_valid)."""
    text = (raw_value or "").strip()
    if not text:
        return None, True
    try:
        value = int(text.replace(",", ""))
    except ValueError:
        return None, False
    if value < 0:
        return None, False
    return value, True


def normalize_email(raw_value: str) -> Tuple[Optional[str], Optional[str]]:
    """Validate and normalize email; returns (clean_email, reject_reason)."""
    cleaned = (raw_value or "").strip().lower()
    if not cleaned:
        return None, "missing_email"
    if not EMAIL_REGEX.match(cleaned):
        return None, "invalid_email"
    return cleaned, None


def clean_phone(raw_value: str) -> Tuple[Optional[str], bool]:
    """Normalize phone and filter placeholders like '12345' or <7-digit strings."""
    cleaned = " ".join((raw_value or "").strip().split())
    if not cleaned or cleaned == "12345":
        return None, False
    digits = "".join(ch for ch in cleaned if ch.isdigit())
    if len(digits) < 7 or len(set(digits)) == 1:
        return None, False
    return cleaned, True


def normalize_name(raw_value: str) -> Optional[str]:
    """Trim whitespace and normalize name casing while preserving diacritics."""
    cleaned = " ".join((raw_value or "").strip().split())
    if not cleaned:
        return None
    if cleaned.islower() or cleaned.isupper() or cleaned[0].islower():
        return cleaned.title()
    return cleaned


def normalize_text(raw_value: str) -> Optional[str]:
    """Trim and collapse internal whitespace; return None if blank."""
    cleaned = " ".join((raw_value or "").strip().split())
    return cleaned if cleaned else None


def normalize_country(raw_value: str, country_mapping: Dict[str, str]) -> Optional[str]:
    """Standardize country codes and spelling variations."""
    cleaned = normalize_text(raw_value)
    if cleaned is None:
        return None
    mapped = country_mapping.get(cleaned.lower())
    return mapped if mapped is not None else cleaned.title()


def normalize_enum(raw_value: str, valid_values: FrozenSet[str]) -> Optional[str]:
    """Case-insensitively match a text value against an allowed vocabulary."""
    cleaned = normalize_text(raw_value)
    if cleaned is None:
        return None
    lookup = {v.lower(): v for v in valid_values}
    return lookup.get(cleaned.lower())


def _quarantine(
    quarantine_log: List[QuarantineRecord],
    source_table: str,
    record_id: str,
    raw_lead_id: str,
    reason: str,
    raw_row: Dict[str, str],
    canonical_lead_id: Optional[str] = None,
) -> None:
    quarantine_log.append(
        QuarantineRecord(
            source_table=source_table,
            record_id=record_id,
            raw_lead_id=raw_lead_id,
            canonical_lead_id=canonical_lead_id,
            reason=reason,
            raw_payload=json.dumps(raw_row, ensure_ascii=False, sort_keys=True),
        )
    )


def _resolve_parent_lead(
    raw_lead_id: str,
    lead_id_mapping: Dict[str, str],
    quarantined_lead_ids: Set[str],
) -> Tuple[Optional[str], Optional[str]]:
    """Map a child record's raw_lead_id to a canonical lead or return a quarantine reason."""
    if raw_lead_id in quarantined_lead_ids:
        return None, "parent_lead_quarantined"
    canonical_id = lead_id_mapping.get(raw_lead_id)
    if canonical_id is None:
        return None, "orphan_lead_id"
    return canonical_id, None


def _clean_and_deduplicate_leads(
    raw_leads: List[Dict[str, str]],
    config: PipelineConfig,
    quarantine_log: List[QuarantineRecord],
) -> Tuple[List[CleanLead], Dict[str, str], Set[str]]:
    """Validate leads, quarantine bad rows, deduplicate on normalized email, and enrich."""
    valid_candidates_by_email: Dict[str, List[Tuple[CleanLead, Dict[str, str]]]] = defaultdict(list)
    quarantined_lead_ids: Set[str] = set()
    seen_raw_lead_ids: Set[str] = set()

    for row in raw_leads:
        raw_lead_id = normalize_text(row.get("lead_id", "")) or ""
        if not raw_lead_id:
            _quarantine(quarantine_log, "leads", "", "", "missing_lead_id", row)
            continue
        if raw_lead_id in seen_raw_lead_ids:
            _quarantine(quarantine_log, "leads", raw_lead_id, raw_lead_id, "duplicate_lead_id", row)
            continue
        seen_raw_lead_ids.add(raw_lead_id)

        email_clean, email_err = normalize_email(row.get("email", ""))
        if email_err is not None or email_clean is None:
            quarantined_lead_ids.add(raw_lead_id)
            _quarantine(
                quarantine_log,
                "leads",
                raw_lead_id,
                raw_lead_id,
                email_err or "invalid_email",
                row,
            )
            continue

        created_date = parse_date(row.get("created_date", ""), config.date_formats)
        if created_date is None:
            quarantined_lead_ids.add(raw_lead_id)
            _quarantine(quarantine_log, "leads", raw_lead_id, raw_lead_id, "invalid_created_date", row)
            continue
        if created_date > config.as_of_date:
            quarantined_lead_ids.add(raw_lead_id)
            _quarantine(quarantine_log, "leads", raw_lead_id, raw_lead_id, "future_created_date", row)
            continue

        lead_status = normalize_enum(row.get("lead_status", ""), config.lead_statuses)
        if lead_status is None:
            quarantined_lead_ids.add(raw_lead_id)
            _quarantine(quarantine_log, "leads", raw_lead_id, raw_lead_id, "invalid_lead_status", row)
            continue

        company_size, size_valid = parse_company_size(row.get("company_size", ""))
        if not size_valid:
            quarantined_lead_ids.add(raw_lead_id)
            _quarantine(quarantine_log, "leads", raw_lead_id, raw_lead_id, "invalid_company_size", row)
            continue

        phone_clean, phone_valid = clean_phone(row.get("phone", ""))
        candidate = CleanLead(
            lead_id=raw_lead_id,
            first_name=normalize_name(row.get("first_name", "")),
            last_name=normalize_name(row.get("last_name", "")),
            email=email_clean,
            phone=phone_clean,
            phone_valid=phone_valid,
            company=normalize_text(row.get("company", "")),
            company_size=company_size,
            industry=normalize_text(row.get("industry", "")),
            country=normalize_country(row.get("country", ""), config.country_mapping),
            source=normalize_text(row.get("source", "")),
            lead_status=lead_status,
            created_date=created_date,
            owner=normalize_text(row.get("owner", "")),
        )
        valid_candidates_by_email[email_clean].append((candidate, row))

    canonical_leads: List[CleanLead] = []
    lead_id_mapping: Dict[str, str] = {}

    for email_key in sorted(valid_candidates_by_email.keys()):
        group = sorted(
            valid_candidates_by_email[email_key],
            key=lambda item: (item[0].created_date, item[0].lead_id),
        )
        canon, _ = group[0]
        duplicates = group[1:]

        # Survivorship: backfill missing canonical fields from duplicates without overwriting valid values
        first_name = canon.first_name
        last_name = canon.last_name
        phone = canon.phone
        phone_valid = canon.phone_valid
        company = canon.company
        company_size = canon.company_size
        industry = canon.industry
        country = canon.country
        source = canon.source
        owner = canon.owner

        lead_id_mapping[canon.lead_id] = canon.lead_id
        for dup, dup_raw in duplicates:
            lead_id_mapping[dup.lead_id] = canon.lead_id
            if first_name is None:
                first_name = dup.first_name
            if last_name is None:
                last_name = dup.last_name
            if not phone_valid and dup.phone_valid:
                phone = dup.phone
                phone_valid = True
            if company is None:
                company = dup.company
            if company_size is None:
                company_size = dup.company_size
            if industry is None:
                industry = dup.industry
            if country is None:
                country = dup.country
            if source is None:
                source = dup.source
            if owner is None:
                owner = dup.owner

            _quarantine(
                quarantine_log,
                "leads",
                dup.lead_id,
                dup.lead_id,
                "duplicate_lead_merged",
                dup_raw,
                canonical_lead_id=canon.lead_id,
            )

        canonical_leads.append(
            CleanLead(
                lead_id=canon.lead_id,
                first_name=first_name,
                last_name=last_name,
                email=canon.email,
                phone=phone,
                phone_valid=phone_valid,
                company=company,
                company_size=company_size,
                industry=industry,
                country=country,
                source=source,
                lead_status=canon.lead_status,
                created_date=canon.created_date,
                owner=owner,
                merged_duplicate_count=len(duplicates),
            )
        )

    canonical_leads.sort(key=lambda lead: lead.lead_id)
    return canonical_leads, lead_id_mapping, quarantined_lead_ids


def _clean_activities(
    raw_activities: List[Dict[str, str]],
    config: PipelineConfig,
    lead_id_mapping: Dict[str, str],
    quarantined_lead_ids: Set[str],
    quarantine_log: List[QuarantineRecord],
) -> List[CleanActivity]:
    cleaned: List[CleanActivity] = []
    seen_ids: Set[str] = set()

    for row in raw_activities:
        act_id = normalize_text(row.get("activity_id", "")) or ""
        raw_lead_id = normalize_text(row.get("lead_id", "")) or ""
        if not act_id:
            _quarantine(quarantine_log, "activities", "", raw_lead_id, "missing_activity_id", row)
            continue
        if act_id in seen_ids:
            _quarantine(quarantine_log, "activities", act_id, raw_lead_id, "duplicate_activity_id", row)
            continue
        seen_ids.add(act_id)

        canonical_id, parent_err = _resolve_parent_lead(
            raw_lead_id, lead_id_mapping, quarantined_lead_ids
        )
        if parent_err is not None or canonical_id is None:
            _quarantine(
                quarantine_log, "activities", act_id, raw_lead_id, parent_err or "orphan_lead_id", row
            )
            continue

        act_type = normalize_enum(row.get("activity_type", ""), config.activity_types)
        if act_type is None:
            _quarantine(quarantine_log, "activities", act_id, raw_lead_id, "invalid_activity_type", row)
            continue

        act_date = parse_date(row.get("activity_date", ""), config.date_formats)
        if act_date is None:
            _quarantine(quarantine_log, "activities", act_id, raw_lead_id, "invalid_activity_date", row)
            continue
        if act_date > config.as_of_date:
            _quarantine(quarantine_log, "activities", act_id, raw_lead_id, "future_activity_date", row)
            continue

        cleaned.append(
            CleanActivity(
                activity_id=act_id,
                lead_id=canonical_id,
                raw_lead_id=raw_lead_id,
                activity_type=act_type,
                activity_date=act_date,
            )
        )

    return cleaned


def _clean_opportunities(
    raw_opps: List[Dict[str, str]],
    config: PipelineConfig,
    lead_id_mapping: Dict[str, str],
    quarantined_lead_ids: Set[str],
    quarantine_log: List[QuarantineRecord],
) -> List[CleanOpportunity]:
    cleaned: List[CleanOpportunity] = []
    seen_ids: Set[str] = set()

    for row in raw_opps:
        opp_id = normalize_text(row.get("opp_id", "")) or ""
        raw_lead_id = normalize_text(row.get("lead_id", "")) or ""
        if not opp_id:
            _quarantine(quarantine_log, "opportunities", "", raw_lead_id, "missing_opp_id", row)
            continue
        if opp_id in seen_ids:
            _quarantine(quarantine_log, "opportunities", opp_id, raw_lead_id, "duplicate_opp_id", row)
            continue
        seen_ids.add(opp_id)

        canonical_id, parent_err = _resolve_parent_lead(
            raw_lead_id, lead_id_mapping, quarantined_lead_ids
        )
        if parent_err is not None or canonical_id is None:
            _quarantine(
                quarantine_log, "opportunities", opp_id, raw_lead_id, parent_err or "orphan_lead_id", row
            )
            continue

        stage = normalize_enum(row.get("stage", ""), config.opportunity_stages)
        if stage is None:
            _quarantine(quarantine_log, "opportunities", opp_id, raw_lead_id, "invalid_opp_stage", row)
            continue

        amount = parse_amount(row.get("amount", ""))
        if amount is None:
            _quarantine(quarantine_log, "opportunities", opp_id, raw_lead_id, "invalid_amount", row)
            continue

        close_date = parse_date(row.get("close_date", ""), config.date_formats)
        if close_date is None:
            _quarantine(quarantine_log, "opportunities", opp_id, raw_lead_id, "invalid_close_date", row)
            continue

        cleaned.append(
            CleanOpportunity(
                opp_id=opp_id,
                lead_id=canonical_id,
                raw_lead_id=raw_lead_id,
                stage=stage,
                amount=amount,
                close_date=close_date,
            )
        )

    return cleaned


def _clean_orders(
    raw_orders: List[Dict[str, str]],
    config: PipelineConfig,
    lead_id_mapping: Dict[str, str],
    quarantined_lead_ids: Set[str],
    quarantine_log: List[QuarantineRecord],
) -> List[CleanOrder]:
    cleaned: List[CleanOrder] = []
    seen_ids: Set[str] = set()

    for row in raw_orders:
        order_id = normalize_text(row.get("order_id", "")) or ""
        raw_lead_id = normalize_text(row.get("lead_id", "")) or ""
        if not order_id:
            _quarantine(quarantine_log, "orders", "", raw_lead_id, "missing_order_id", row)
            continue
        if order_id in seen_ids:
            _quarantine(quarantine_log, "orders", order_id, raw_lead_id, "duplicate_order_id", row)
            continue
        seen_ids.add(order_id)

        canonical_id, parent_err = _resolve_parent_lead(
            raw_lead_id, lead_id_mapping, quarantined_lead_ids
        )
        if parent_err is not None or canonical_id is None:
            _quarantine(
                quarantine_log, "orders", order_id, raw_lead_id, parent_err or "orphan_lead_id", row
            )
            continue

        order_date = parse_date(row.get("order_date", ""), config.date_formats)
        if order_date is None:
            _quarantine(quarantine_log, "orders", order_id, raw_lead_id, "invalid_order_date", row)
            continue
        if order_date > config.as_of_date:
            _quarantine(quarantine_log, "orders", order_id, raw_lead_id, "future_order_date", row)
            continue

        contract_end_date = parse_date(row.get("contract_end_date", ""), config.date_formats)
        if contract_end_date is None:
            _quarantine(
                quarantine_log, "orders", order_id, raw_lead_id, "invalid_contract_end_date", row
            )
            continue
        if contract_end_date < order_date:
            _quarantine(
                quarantine_log, "orders", order_id, raw_lead_id, "contract_ends_before_order", row
            )
            continue

        amount = parse_amount(row.get("amount", ""))
        if amount is None:
            _quarantine(quarantine_log, "orders", order_id, raw_lead_id, "invalid_amount", row)
            continue

        cleaned.append(
            CleanOrder(
                order_id=order_id,
                lead_id=canonical_id,
                raw_lead_id=raw_lead_id,
                order_date=order_date,
                amount=amount,
                contract_end_date=contract_end_date,
            )
        )

    return cleaned


def _clean_tickets(
    raw_tickets: List[Dict[str, str]],
    config: PipelineConfig,
    lead_id_mapping: Dict[str, str],
    quarantined_lead_ids: Set[str],
    quarantine_log: List[QuarantineRecord],
) -> List[CleanTicket]:
    cleaned: List[CleanTicket] = []
    seen_ids: Set[str] = set()

    for row in raw_tickets:
        ticket_id = normalize_text(row.get("ticket_id", "")) or ""
        raw_lead_id = normalize_text(row.get("lead_id", "")) or ""
        if not ticket_id:
            _quarantine(quarantine_log, "tickets", "", raw_lead_id, "missing_ticket_id", row)
            continue
        if ticket_id in seen_ids:
            _quarantine(quarantine_log, "tickets", ticket_id, raw_lead_id, "duplicate_ticket_id", row)
            continue
        seen_ids.add(ticket_id)

        canonical_id, parent_err = _resolve_parent_lead(
            raw_lead_id, lead_id_mapping, quarantined_lead_ids
        )
        if parent_err is not None or canonical_id is None:
            _quarantine(
                quarantine_log, "tickets", ticket_id, raw_lead_id, parent_err or "orphan_lead_id", row
            )
            continue

        opened_date = parse_date(row.get("opened_date", ""), config.date_formats)
        if opened_date is None:
            _quarantine(quarantine_log, "tickets", ticket_id, raw_lead_id, "invalid_opened_date", row)
            continue
        if opened_date > config.as_of_date:
            _quarantine(quarantine_log, "tickets", ticket_id, raw_lead_id, "future_opened_date", row)
            continue

        status = normalize_enum(row.get("status", ""), config.ticket_statuses)
        if status is None:
            _quarantine(quarantine_log, "tickets", ticket_id, raw_lead_id, "invalid_ticket_status", row)
            continue

        severity = normalize_enum(row.get("severity", ""), config.ticket_severities)
        if severity is None:
            _quarantine(
                quarantine_log, "tickets", ticket_id, raw_lead_id, "invalid_ticket_severity", row
            )
            continue

        cleaned.append(
            CleanTicket(
                ticket_id=ticket_id,
                lead_id=canonical_id,
                raw_lead_id=raw_lead_id,
                opened_date=opened_date,
                status=status,
                severity=severity,
            )
        )

    return cleaned


def transform_all(extracted: ExtractedData, config: PipelineConfig) -> TransformedData:
    """Clean, validate, deduplicate, reattach child records, and quarantine rejects."""
    quarantine_log: List[QuarantineRecord] = []

    clean_leads, lead_id_mapping, quarantined_lead_ids = _clean_and_deduplicate_leads(
        extracted.leads, config, quarantine_log
    )
    clean_activities = _clean_activities(
        extracted.activities, config, lead_id_mapping, quarantined_lead_ids, quarantine_log
    )
    clean_opps = _clean_opportunities(
        extracted.opportunities, config, lead_id_mapping, quarantined_lead_ids, quarantine_log
    )
    clean_orders = _clean_orders(
        extracted.orders, config, lead_id_mapping, quarantined_lead_ids, quarantine_log
    )
    clean_tickets = _clean_tickets(
        extracted.tickets, config, lead_id_mapping, quarantined_lead_ids, quarantine_log
    )

    quarantine_by_table: Dict[str, int] = defaultdict(int)
    for rec in quarantine_log:
        quarantine_by_table[rec.source_table] += 1

    stage_counts: Dict[str, Dict[str, int]] = {
        "leads": {
            "raw": len(extracted.leads),
            "clean": len(clean_leads),
            "quarantined_or_merged": quarantine_by_table["leads"],
        },
        "activities": {
            "raw": len(extracted.activities),
            "clean": len(clean_activities),
            "quarantined": quarantine_by_table["activities"],
        },
        "opportunities": {
            "raw": len(extracted.opportunities),
            "clean": len(clean_opps),
            "quarantined": quarantine_by_table["opportunities"],
        },
        "orders": {
            "raw": len(extracted.orders),
            "clean": len(clean_orders),
            "quarantined": quarantine_by_table["orders"],
        },
        "tickets": {
            "raw": len(extracted.tickets),
            "clean": len(clean_tickets),
            "quarantined": quarantine_by_table["tickets"],
        },
    }

    for table_name, counts in stage_counts.items():
        logger.info("TRANSFORM %-14s %s", table_name, counts)

    return TransformedData(
        leads=clean_leads,
        activities=clean_activities,
        opportunities=clean_opps,
        orders=clean_orders,
        tickets=clean_tickets,
        lead_id_mapping=lead_id_mapping,
        quarantine=quarantine_log,
        stage_counts=stage_counts,
    )
