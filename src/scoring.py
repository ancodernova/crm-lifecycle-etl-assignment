"""Compute activity-based lead scores and per-lead lifecycle features."""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Dict, List, Optional

from src.config import PipelineConfig
from src.transform import (
    CleanActivity,
    CleanLead,
    CleanOpportunity,
    CleanOrder,
    CleanTicket,
    TransformedData,
)

logger = logging.getLogger(__name__)

_TICKET_STATUS_RANK = {"Escalated": 3, "Open": 2, "Pending": 1, "Closed": 0}
_TICKET_SEVERITY_RANK = {"High": 3, "Medium": 2, "Low": 1}


@dataclass(frozen=True)
class LeadFeatures:
    """Scored canonical lead enriched with activity, opportunity, order, and ticket aggregates."""

    lead: CleanLead
    lead_score: int
    total_activities: int
    web_visit_count: int
    email_open_count: int
    form_submit_count: int
    call_count: int
    meeting_count: int
    demo_request_count: int
    last_activity_date: Optional[date]
    last_engagement_date: date
    days_since_last_engagement: int
    total_opps: int
    open_opp_count: int
    open_opp_id: Optional[str]
    open_opp_stage: Optional[str]
    open_opp_amount: Optional[float]
    open_opp_close_date: Optional[date]
    has_closed_lost_opp: bool
    is_customer: bool
    order_count: int
    customer_ltv: float
    first_order_date: Optional[date]
    latest_order_date: Optional[date]
    max_contract_end_date: Optional[date]
    days_since_last_order: Optional[int]
    days_to_contract_end: Optional[int]
    is_in_renewal_window: bool
    is_lapsed_customer: bool
    total_tickets: int
    unresolved_ticket_count: int
    blocking_ticket_count: int
    has_escalated_ticket: bool
    has_high_severity_open_ticket: bool
    top_blocking_ticket_id: Optional[str]
    top_blocking_ticket_status: Optional[str]
    top_blocking_ticket_severity: Optional[str]

    @property
    def lead_id(self) -> str:
        return self.lead.lead_id


def compute_lead_score(activity_counts: Counter, weights: Dict[str, int]) -> int:
    """Calculate weighted behavioral lead score from deduplicated activity counts."""
    return sum(activity_counts.get(act_type, 0) * weight for act_type, weight in weights.items())


def build_lead_features(transformed: TransformedData, config: PipelineConfig) -> List[LeadFeatures]:
    """Score every clean canonical lead and aggregate child-table lifecycle signals."""
    acts_by_lead: Dict[str, List[CleanActivity]] = defaultdict(list)
    for act in transformed.activities:
        acts_by_lead[act.lead_id].append(act)

    opps_by_lead: Dict[str, List[CleanOpportunity]] = defaultdict(list)
    for opp in transformed.opportunities:
        opps_by_lead[opp.lead_id].append(opp)

    orders_by_lead: Dict[str, List[CleanOrder]] = defaultdict(list)
    for order in transformed.orders:
        orders_by_lead[order.lead_id].append(order)

    tickets_by_lead: Dict[str, List[CleanTicket]] = defaultdict(list)
    for ticket in transformed.tickets:
        tickets_by_lead[ticket.lead_id].append(ticket)

    renewal_horizon = int(config.thresholds["renewal_window_days"])
    features: List[LeadFeatures] = []

    for lead in transformed.leads:
        lid = lead.lead_id
        lead_acts = acts_by_lead[lid]
        act_counts = Counter(a.activity_type for a in lead_acts)
        score = compute_lead_score(act_counts, config.activity_weights)

        last_act_date = max((a.activity_date for a in lead_acts), default=None)
        last_engagement = (
            max(lead.created_date, last_act_date)
            if last_act_date is not None
            else lead.created_date
        )
        days_idle = (config.as_of_date - last_engagement).days

        lead_opps = opps_by_lead[lid]
        open_opps = [o for o in lead_opps if o.stage in config.open_opportunity_stages]
        open_opps_sorted = sorted(open_opps, key=lambda o: (-o.amount, o.close_date, o.opp_id))
        primary_opp = open_opps_sorted[0] if open_opps_sorted else None
        has_closed_lost = any(o.stage == "Closed Lost" for o in lead_opps)

        lead_orders = orders_by_lead[lid]
        is_customer = len(lead_orders) > 0
        customer_ltv = round(sum(o.amount for o in lead_orders), 2)
        first_ord = min((o.order_date for o in lead_orders), default=None)
        latest_ord = max((o.order_date for o in lead_orders), default=None)
        max_end = max((o.contract_end_date for o in lead_orders), default=None)
        days_since_order = (config.as_of_date - latest_ord).days if latest_ord else None
        days_to_end = (max_end - config.as_of_date).days if max_end else None
        in_renewal = days_to_end is not None and 0 <= days_to_end <= renewal_horizon
        is_lapsed = days_to_end is not None and days_to_end < 0

        lead_tickets = tickets_by_lead[lid]
        unresolved = [t for t in lead_tickets if t.status != "Closed"]
        blocking = [
            t
            for t in unresolved
            if t.status in ("Open", "Escalated") or t.severity == "High"
        ]
        blocking_sorted = sorted(
            blocking,
            key=lambda t: (
                -_TICKET_STATUS_RANK.get(t.status, 0),
                -_TICKET_SEVERITY_RANK.get(t.severity, 0),
                -t.opened_date.toordinal(),
                t.ticket_id,
            ),
        )
        top_blocking = blocking_sorted[0] if blocking_sorted else None

        features.append(
            LeadFeatures(
                lead=lead,
                lead_score=score,
                total_activities=len(lead_acts),
                web_visit_count=act_counts.get("web_visit", 0),
                email_open_count=act_counts.get("email_open", 0),
                form_submit_count=act_counts.get("form_submit", 0),
                call_count=act_counts.get("call", 0),
                meeting_count=act_counts.get("meeting", 0),
                demo_request_count=act_counts.get("demo_request", 0),
                last_activity_date=last_act_date,
                last_engagement_date=last_engagement,
                days_since_last_engagement=days_idle,
                total_opps=len(lead_opps),
                open_opp_count=len(open_opps),
                open_opp_id=primary_opp.opp_id if primary_opp else None,
                open_opp_stage=primary_opp.stage if primary_opp else None,
                open_opp_amount=primary_opp.amount if primary_opp else None,
                open_opp_close_date=primary_opp.close_date if primary_opp else None,
                has_closed_lost_opp=has_closed_lost,
                is_customer=is_customer,
                order_count=len(lead_orders),
                customer_ltv=customer_ltv,
                first_order_date=first_ord,
                latest_order_date=latest_ord,
                max_contract_end_date=max_end,
                days_since_last_order=days_since_order,
                days_to_contract_end=days_to_end,
                is_in_renewal_window=in_renewal,
                is_lapsed_customer=is_lapsed,
                total_tickets=len(lead_tickets),
                unresolved_ticket_count=len(unresolved),
                blocking_ticket_count=len(blocking),
                has_escalated_ticket=any(t.status == "Escalated" for t in unresolved),
                has_high_severity_open_ticket=any(t.severity == "High" for t in unresolved),
                top_blocking_ticket_id=top_blocking.ticket_id if top_blocking else None,
                top_blocking_ticket_status=top_blocking.status if top_blocking else None,
                top_blocking_ticket_severity=top_blocking.severity if top_blocking else None,
            )
        )

    scores = sorted(f.lead_score for f in features)
    median_score = scores[len(scores) // 2] if scores else 0
    logger.info(
        "SCORE    leads=%d min_score=%d median_score=%d max_score=%d customers=%d open_opps=%d blocking_tickets=%d",
        len(features),
        scores[0] if scores else 0,
        median_score,
        scores[-1] if scores else 0,
        sum(1 for f in features if f.is_customer),
        sum(1 for f in features if f.open_opp_count > 0),
        sum(1 for f in features if f.blocking_ticket_count > 0),
    )
    return features
