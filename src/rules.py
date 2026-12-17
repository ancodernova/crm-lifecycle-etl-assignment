"""Classify clean leads into lifecycle stages and route each to one team with priority."""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass
from typing import Dict, List, Tuple

from src.config import PipelineConfig
from src.scoring import LeadFeatures

logger = logging.getLogger(__name__)

ALL_TEAMS: Tuple[str, ...] = (
    "Service",
    "Win-back",
    "Renewals",
    "Customer Success (Onboarding)",
    "Account Management",
    "Enterprise Sales",
    "Inside Sales",
    "Reactivation",
    "Marketing Nurture",
)

TEAM_FILE_SLUGS: Dict[str, str] = {
    "Service": "service",
    "Win-back": "win_back",
    "Renewals": "renewals",
    "Customer Success (Onboarding)": "customer_success_onboarding",
    "Account Management": "account_management",
    "Enterprise Sales": "enterprise_sales",
    "Inside Sales": "inside_sales",
    "Reactivation": "reactivation",
    "Marketing Nurture": "marketing_nurture",
}

PRIORITY_RANK: Dict[str, int] = {
    "Urgent": 1,
    "High": 2,
    "Medium": 3,
    "Low": 4,
}


@dataclass(frozen=True)
class RoutedLead:
    """Single-stage, single-team routing decision paired with lead features."""

    features: LeadFeatures
    lifecycle_stage: str
    assigned_team: str
    priority: str
    priority_rank: int
    routing_reason: str

    @property
    def lead_id(self) -> str:
        return self.features.lead_id


def _sales_team_for_lead(features: LeadFeatures, config: PipelineConfig) -> str:
    """Segment pre-sale MQL/SQL/Opportunity leads into Enterprise vs Inside Sales."""
    min_size = int(config.thresholds["enterprise_company_size_min"])
    min_amt = float(config.thresholds["enterprise_amount_min"])
    size = features.lead.company_size
    opp_amt = features.open_opp_amount
    if (size is not None and size >= min_size) or (opp_amt is not None and opp_amt >= min_amt):
        return "Enterprise Sales"
    return "Inside Sales"


def _pending_ticket_note(features: LeadFeatures) -> str:
    if features.unresolved_ticket_count > 0:
        return f"; {features.unresolved_ticket_count} pending ticket(s) flagged"
    return ""


def _classify_customer(
    features: LeadFeatures, config: PipelineConfig
) -> Tuple[str, str, str, str]:
    """Apply customer precedence rules (Rules 1-5) and return (stage, team, priority, reason)."""
    ltv = features.customer_ltv
    t = config.thresholds

    # Rule 1: Urgent / active blocking support preempts commercial customer outreach
    if features.blocking_ticket_count > 0:
        t_id = features.top_blocking_ticket_id or "UNKNOWN"
        t_status = features.top_blocking_ticket_status or "Open"
        t_sev = features.top_blocking_ticket_severity or "Medium"
        priority = (
            "Urgent"
            if (features.has_escalated_ticket or t_sev == "High")
            else "High"
        )
        context_parts = [f"LTV ${ltv:,.0f}"]
        if features.is_in_renewal_window and features.days_to_contract_end is not None:
            context_parts.append(f"renewal in {features.days_to_contract_end}d")
        elif features.is_lapsed_customer and features.days_to_contract_end is not None:
            context_parts.append(f"lapsed {abs(features.days_to_contract_end)}d")
        elif (
            features.days_since_last_order is not None
            and features.days_since_last_order <= int(t["onboarding_window_days"])
        ):
            context_parts.append(f"onboarding day {features.days_since_last_order}")
        return (
            "Customer - Support Escalation",
            "Service",
            priority,
            f"Customer has blocking {t_status} {t_sev} ticket {t_id} ({', '.join(context_parts)})",
        )

    days_to_end = features.days_to_contract_end
    days_since_ord = features.days_since_last_order
    pending_note = _pending_ticket_note(features)

    # Rule 2: Lapsed / churned subscription
    if days_to_end is not None and days_to_end < 0:
        priority = "Urgent" if ltv >= float(t["high_ltv_min"]) else "Medium"
        return (
            "Customer - Lapsed",
            "Win-back",
            priority,
            (
                f"Contract expired {abs(days_to_end)}d ago on {features.max_contract_end_date} "
                f"(LTV ${ltv:,.0f}{pending_note})"
            ),
        )

    # Rule 3: Renewal window (0..60 days to contract end)
    if days_to_end is not None and 0 <= days_to_end <= int(t["renewal_window_days"]):
        if days_to_end <= int(t["renewal_urgent_days"]):
            priority = "Urgent"
        elif days_to_end <= int(t["renewal_high_days"]):
            priority = "High"
        else:
            priority = "Medium"
        return (
            "Customer - Renewal Window",
            "Renewals",
            priority,
            (
                f"Contract expires in {days_to_end}d on {features.max_contract_end_date} "
                f"(LTV ${ltv:,.0f}{pending_note})"
            ),
        )

    # Rule 4: Onboarding (<= 30 days since latest order)
    if days_since_ord is not None and days_since_ord <= int(t["onboarding_window_days"]):
        priority = (
            "High"
            if (
                days_since_ord <= int(t["onboarding_high_days"])
                or ltv >= float(t["high_ltv_min"])
            )
            else "Medium"
        )
        return (
            "Customer - Onboarding",
            "Customer Success (Onboarding)",
            priority,
            (
                f"Order placed {days_since_ord}d ago on {features.latest_order_date} "
                f"(LTV ${ltv:,.0f}{pending_note})"
            ),
        )

    # Rule 5: Established active customer
    priority = (
        "Medium"
        if (ltv >= float(t["medium_ltv_min"]) or features.unresolved_ticket_count > 0)
        else "Low"
    )
    return (
        "Customer - Active",
        "Account Management",
        priority,
        (
            f"Active customer with {days_to_end}d until contract end "
            f"(LTV ${ltv:,.0f}{pending_note})"
        ),
    )


def _classify_pre_customer(
    features: LeadFeatures, config: PipelineConfig
) -> Tuple[str, str, str, str]:
    """Apply pre-customer precedence rules (Rules 6-11) and return (stage, team, priority, reason)."""
    lead = features.lead
    t = config.thresholds

    # Rule 6: Open opportunity overrides raw score or lead_status
    if features.open_opp_count > 0:
        team = _sales_team_for_lead(features, config)
        amt = features.open_opp_amount or 0.0
        opp_stage = features.open_opp_stage or "Qualification"
        priority = (
            "High"
            if (
                opp_stage in ("Negotiation", "Proposal")
                or amt >= float(t["enterprise_amount_min"])
            )
            else "Medium"
        )
        return (
            "Opportunity",
            team,
            priority,
            (
                f"Open {opp_stage} opportunity {features.open_opp_id} "
                f"(${amt:,.0f}, close {features.open_opp_close_date})"
            ),
        )

    # Rule 7: Lost / Disqualified / Closed-Lost opportunity
    if lead.lead_status in ("Lost", "Disqualified") or features.has_closed_lost_opp:
        if lead.lead_status == "Disqualified":
            return (
                "Lost",
                "Reactivation",
                "Low",
                (
                    f"Disqualified - Hold / Do Not Cold-Pitch "
                    f"(last engagement {features.days_since_last_engagement}d ago)"
                ),
            )
        if features.last_activity_date is not None:
            days_since_act = (config.as_of_date - features.last_activity_date).days
            if days_since_act <= int(t["lost_reengaged_days"]):
                return (
                    "Lost",
                    "Reactivation",
                    "High",
                    (
                        f"Closed-lost lead re-engaged {days_since_act}d ago on "
                        f"{features.last_activity_date} (score={features.lead_score})"
                    ),
                )
        return (
            "Lost",
            "Reactivation",
            "Medium",
            (
                f"Closed-lost / Lost lead idle {features.days_since_last_engagement}d "
                f"(score={features.lead_score})"
            ),
        )

    # Rule 8: Sales Qualified Lead (SQL)
    if lead.lead_status == "Qualified" or features.lead_score >= int(t["sql_score_min"]):
        team = _sales_team_for_lead(features, config)
        priority = (
            "High"
            if (
                features.lead_score >= int(t["sql_high_score_min"])
                or team == "Enterprise Sales"
            )
            else "Medium"
        )
        return (
            "SQL",
            team,
            priority,
            (
                f"Sales-qualified lead (status={lead.lead_status}, score={features.lead_score}, "
                f"demos={features.demo_request_count}, meetings={features.meeting_count})"
            ),
        )

    # Rule 9: Marketing Qualified Lead (MQL)
    if features.lead_score >= int(t["mql_score_min"]) or lead.lead_status == "Working":
        team = _sales_team_for_lead(features, config)
        priority = (
            "Medium"
            if (
                features.lead_score >= int(t["mql_high_score_min"])
                or team == "Enterprise Sales"
            )
            else "Low"
        )
        return (
            "MQL",
            team,
            priority,
            (
                f"Marketing-qualified lead (status={lead.lead_status}, score={features.lead_score}, "
                f"forms={features.form_submit_count})"
            ),
        )

    # Rule 10: Dormant (> 90 days since last engagement)
    if features.days_since_last_engagement > int(t["dormant_idle_days"]):
        size = lead.company_size
        priority = (
            "Medium"
            if (
                (size is not None and size >= int(t["enterprise_company_size_min"]))
                or features.days_since_last_engagement <= 180
            )
            else "Low"
        )
        return (
            "Dormant",
            "Reactivation",
            priority,
            (
                f"Inactive for {features.days_since_last_engagement}d "
                f"(last engagement {features.last_engagement_date}, score={features.lead_score})"
            ),
        )

    # Rule 11: Subscriber (recent low-intent lead)
    return (
        "Subscriber",
        "Marketing Nurture",
        "Low",
        (
            f"Recent subscriber (score={features.lead_score}, "
            f"last engagement {features.days_since_last_engagement}d ago); enroll in nurture drip"
        ),
    )


def classify_and_route_lead(features: LeadFeatures, config: PipelineConfig) -> RoutedLead:
    """Assign exactly one lifecycle stage, owning team, priority, and readable reason."""
    if features.is_customer:
        stage, team, priority, reason = _classify_customer(features, config)
    else:
        stage, team, priority, reason = _classify_pre_customer(features, config)

    if team not in ALL_TEAMS:
        raise ValueError(f"Unknown routed team: {team}")
    priority_rank = PRIORITY_RANK[priority]
    return RoutedLead(
        features=features,
        lifecycle_stage=stage,
        assigned_team=team,
        priority=priority,
        priority_rank=priority_rank,
        routing_reason=reason,
    )


def route_all_leads(
    features_list: List[LeadFeatures], config: PipelineConfig
) -> List[RoutedLead]:
    """Classify and route all canonical clean leads, sorted deterministically by urgency."""
    routed = [classify_and_route_lead(feat, config) for feat in features_list]

    stage_counts = Counter(r.lifecycle_stage for r in routed)
    team_counts = Counter(r.assigned_team for r in routed)
    priority_counts = Counter(r.priority for r in routed)

    logger.info("ROUTE    total=%d stages=%s", len(routed), dict(stage_counts))
    logger.info("ROUTE    teams=%s", dict(team_counts))
    logger.info("ROUTE    priorities=%s", dict(priority_counts))

    routed.sort(
        key=lambda r: (
            r.priority_rank,
            -r.features.customer_ltv,
            -(r.features.open_opp_amount or 0.0),
            -r.features.lead_score,
            r.lead_id,
        )
    )
    return routed
