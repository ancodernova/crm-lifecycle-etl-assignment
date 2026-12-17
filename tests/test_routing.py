"""Unit tests for lead scoring, lifecycle stage precedence, and 9-team routing."""

from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import date

from src.config import load_config
from src.rules import ALL_TEAMS, classify_and_route_lead
from src.scoring import LeadFeatures
from src.transform import CleanLead


class LifecycleRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = load_config(as_of_date="2026-11-16")

    def _make_features(self, **overrides: object) -> LeadFeatures:
        lead = CleanLead(
            lead_id=str(overrides.pop("lead_id", "L0001")),
            first_name="Test",
            last_name="Lead",
            email="test@example.com",
            phone=None,
            phone_valid=False,
            company="Test Co",
            company_size=overrides.pop("company_size", 100),  # type: ignore[arg-type]
            industry="Software",
            country="United States",
            source="Website",
            lead_status=str(overrides.pop("lead_status", "New")),
            created_date=overrides.pop("created_date", date(2026, 11, 1)),  # type: ignore[arg-type]
            owner=None,
        )
        defaults = dict(
            lead=lead,
            lead_score=0,
            total_activities=0,
            web_visit_count=0,
            email_open_count=0,
            form_submit_count=0,
            call_count=0,
            meeting_count=0,
            demo_request_count=0,
            last_activity_date=None,
            last_engagement_date=date(2026, 11, 1),
            days_since_last_engagement=15,
            total_opps=0,
            open_opp_count=0,
            open_opp_id=None,
            open_opp_stage=None,
            open_opp_amount=None,
            open_opp_close_date=None,
            has_closed_lost_opp=False,
            is_customer=False,
            order_count=0,
            customer_ltv=0.0,
            first_order_date=None,
            latest_order_date=None,
            max_contract_end_date=None,
            days_since_last_order=None,
            days_to_contract_end=None,
            is_in_renewal_window=False,
            is_lapsed_customer=False,
            total_tickets=0,
            unresolved_ticket_count=0,
            blocking_ticket_count=0,
            has_escalated_ticket=False,
            has_high_severity_open_ticket=False,
            top_blocking_ticket_id=None,
            top_blocking_ticket_status=None,
            top_blocking_ticket_severity=None,
        )
        defaults.update(overrides)
        return LeadFeatures(**defaults)  # type: ignore[arg-type]

    def test_blocking_ticket_preempts_renewal_and_lapsed_and_onboarding(self) -> None:
        # Customer in renewal window WITH an Escalated High ticket -> Service (Urgent)
        feat = self._make_features(
            lead_status="Converted",
            is_customer=True,
            order_count=1,
            customer_ltv=60000.0,
            days_to_contract_end=12,
            is_in_renewal_window=True,
            unresolved_ticket_count=1,
            blocking_ticket_count=1,
            has_escalated_ticket=True,
            has_high_severity_open_ticket=True,
            top_blocking_ticket_id="T001",
            top_blocking_ticket_status="Escalated",
            top_blocking_ticket_severity="High",
        )
        routed = classify_and_route_lead(feat, self.config)
        self.assertEqual(routed.lifecycle_stage, "Customer - Support Escalation")
        self.assertEqual(routed.assigned_team, "Service")
        self.assertEqual(routed.priority, "Urgent")
        self.assertIn("T001", routed.routing_reason)

    def test_pending_medium_ticket_does_not_block_urgent_renewal(self) -> None:
        feat = self._make_features(
            lead_status="Converted",
            is_customer=True,
            order_count=1,
            customer_ltv=12000.0,
            max_contract_end_date=date(2026, 11, 24),
            days_to_contract_end=8,
            is_in_renewal_window=True,
            unresolved_ticket_count=1,
            blocking_ticket_count=0,
        )
        routed = classify_and_route_lead(feat, self.config)
        self.assertEqual(routed.lifecycle_stage, "Customer - Renewal Window")
        self.assertEqual(routed.assigned_team, "Renewals")
        self.assertEqual(routed.priority, "Urgent")
        self.assertIn("pending ticket(s) flagged", routed.routing_reason)

    def test_customer_lapsed_onboarding_and_active_routing(self) -> None:
        lapsed = self._make_features(
            lead_status="Converted",
            is_customer=True,
            order_count=1,
            customer_ltv=120000.0,
            max_contract_end_date=date(2026, 10, 6),
            days_to_contract_end=-41,
            is_lapsed_customer=True,
        )
        r_lapsed = classify_and_route_lead(lapsed, self.config)
        self.assertEqual(r_lapsed.lifecycle_stage, "Customer - Lapsed")
        self.assertEqual(r_lapsed.assigned_team, "Win-back")
        self.assertEqual(r_lapsed.priority, "Urgent")

        onboarding = self._make_features(
            lead_status="Converted",
            is_customer=True,
            order_count=1,
            customer_ltv=24000.0,
            latest_order_date=date(2026, 11, 9),
            days_since_last_order=7,
            max_contract_end_date=date(2027, 11, 9),
            days_to_contract_end=358,
        )
        r_onb = classify_and_route_lead(onboarding, self.config)
        self.assertEqual(r_onb.lifecycle_stage, "Customer - Onboarding")
        self.assertEqual(r_onb.assigned_team, "Customer Success (Onboarding)")
        self.assertEqual(r_onb.priority, "High")

        active = self._make_features(
            lead_status="Converted",
            is_customer=True,
            order_count=2,
            customer_ltv=48000.0,
            latest_order_date=date(2026, 7, 6),
            days_since_last_order=133,
            max_contract_end_date=date(2027, 7, 6),
            days_to_contract_end=232,
        )
        r_act = classify_and_route_lead(active, self.config)
        self.assertEqual(r_act.lifecycle_stage, "Customer - Active")
        self.assertEqual(r_act.assigned_team, "Account Management")
        self.assertEqual(r_act.priority, "Medium")

    def test_opportunity_segmentation_enterprise_vs_inside_sales(self) -> None:
        # Small company_size but >= $50k deal -> Enterprise Sales
        big_deal = self._make_features(
            lead_status="Qualified",
            company_size=25,
            open_opp_count=1,
            open_opp_id="P001",
            open_opp_stage="Negotiation",
            open_opp_amount=65000.0,
            open_opp_close_date=date(2026, 12, 15),
        )
        r_ent = classify_and_route_lead(big_deal, self.config)
        self.assertEqual(r_ent.lifecycle_stage, "Opportunity")
        self.assertEqual(r_ent.assigned_team, "Enterprise Sales")
        self.assertEqual(r_ent.priority, "High")

        # Blank company_size and < $50k deal -> Inside Sales
        smb_deal = self._make_features(
            lead_status="Qualified",
            company_size=None,
            open_opp_count=1,
            open_opp_id="P002",
            open_opp_stage="Qualification",
            open_opp_amount=15000.0,
            open_opp_close_date=date(2027, 1, 10),
        )
        r_smb = classify_and_route_lead(smb_deal, self.config)
        self.assertEqual(r_smb.lifecycle_stage, "Opportunity")
        self.assertEqual(r_smb.assigned_team, "Inside Sales")
        self.assertEqual(r_smb.priority, "Medium")

    def test_lost_disqualified_dormant_subscriber_and_rule_threshold_change(self) -> None:
        reengaged_lost = self._make_features(
            lead_status="Lost",
            has_closed_lost_opp=True,
            lead_score=50,
            last_activity_date=date(2026, 11, 15),
            days_since_last_engagement=1,
        )
        r_lost = classify_and_route_lead(reengaged_lost, self.config)
        self.assertEqual(r_lost.lifecycle_stage, "Lost")
        self.assertEqual(r_lost.assigned_team, "Reactivation")
        self.assertEqual(r_lost.priority, "High")

        disq = self._make_features(lead_status="Disqualified", lead_score=40)
        r_disq = classify_and_route_lead(disq, self.config)
        self.assertEqual(r_disq.lifecycle_stage, "Lost")
        self.assertEqual(r_disq.assigned_team, "Reactivation")
        self.assertEqual(r_disq.priority, "Low")
        self.assertIn("Disqualified", r_disq.routing_reason)

        dormant = self._make_features(lead_status="New", lead_score=5, days_since_last_engagement=200)
        r_dormant = classify_and_route_lead(dormant, self.config)
        self.assertEqual(r_dormant.lifecycle_stage, "Dormant")
        self.assertEqual(r_dormant.assigned_team, "Reactivation")

        subscriber = self._make_features(lead_status="New", lead_score=8, days_since_last_engagement=12)
        r_sub = classify_and_route_lead(subscriber, self.config)
        self.assertEqual(r_sub.lifecycle_stage, "Subscriber")
        self.assertEqual(r_sub.assigned_team, "Marketing Nurture")
        self.assertIn(r_sub.assigned_team, ALL_TEAMS)

        # Simulate Part D rule change: SQL threshold moves from 60 to 70
        score_64_working = self._make_features(lead_status="Working", lead_score=64, company_size=650)
        self.assertEqual(classify_and_route_lead(score_64_working, self.config).lifecycle_stage, "SQL")

        strict_thresholds = dict(self.config.thresholds)
        strict_thresholds["sql_score_min"] = 70.0
        strict_cfg = replace(self.config, thresholds=strict_thresholds)
        self.assertEqual(classify_and_route_lead(score_64_working, strict_cfg).lifecycle_stage, "MQL")


if __name__ == "__main__":
    unittest.main()
