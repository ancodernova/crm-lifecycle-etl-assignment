"""Unit tests for field cleaning, deduplication, quarantine, and child reattachment."""

from __future__ import annotations

import unittest
from datetime import date

from src.config import load_config
from src.extract import ExtractedData
from src.transform import (
    clean_phone,
    normalize_country,
    normalize_email,
    normalize_enum,
    normalize_name,
    parse_amount,
    parse_company_size,
    parse_date,
    transform_all,
)


class FieldCleaningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = load_config(as_of_date="2026-11-16")

    def test_parse_date_supported_formats(self) -> None:
        self.assertEqual(parse_date("2026-11-16", self.config.date_formats), date(2026, 11, 16))
        self.assertEqual(parse_date("21/12/2025", self.config.date_formats), date(2025, 12, 21))
        self.assertEqual(parse_date("30-Mar-2026", self.config.date_formats), date(2026, 3, 30))
        self.assertIsNone(parse_date("", self.config.date_formats))
        self.assertIsNone(parse_date("2026/99/99", self.config.date_formats))

    def test_parse_amount_currency_strings(self) -> None:
        self.assertEqual(parse_amount("5000"), 5000.0)
        self.assertEqual(parse_amount("$60,000"), 60000.0)
        self.assertEqual(parse_amount(" $12,345.50 "), 12345.5)
        self.assertIsNone(parse_amount("-500"))
        self.assertIsNone(parse_amount("abc"))
        self.assertIsNone(parse_amount(""))

    def test_parse_company_size(self) -> None:
        self.assertEqual(parse_company_size(""), (None, True))
        self.assertEqual(parse_company_size("1,200"), (1200, True))
        self.assertEqual(parse_company_size("-5"), (None, False))
        self.assertEqual(parse_company_size("large"), (None, False))

    def test_normalize_email_validation(self) -> None:
        self.assertEqual(
            normalize_email("  HANA.PATEL@Example.COM "),
            ("hana.patel@example.com", None),
        )
        self.assertEqual(normalize_email("   "), (None, "missing_email"))
        for bad in ("john.doe@@mail.com", "no-at-sign.com", "a@b", "x y@z.com"):
            email, reason = normalize_email(bad)
            self.assertIsNone(email)
            self.assertEqual(reason, "invalid_email")

    def test_clean_phone_placeholders_and_valid_formats(self) -> None:
        self.assertEqual(clean_phone(""), (None, False))
        self.assertEqual(clean_phone("12345"), (None, False))
        self.assertEqual(clean_phone("99999999"), (None, False))
        self.assertEqual(clean_phone("(885) 555-6147"), ("(885) 555-6147", True))
        self.assertEqual(clean_phone("  +91  9877834855 "), ("+91 9877834855", True))

    def test_normalize_country_and_name_and_enum(self) -> None:
        self.assertEqual(normalize_country("USA", self.config.country_mapping), "United States")
        self.assertEqual(normalize_country("us", self.config.country_mapping), "United States")
        self.assertEqual(normalize_country("india", self.config.country_mapping), "India")
        self.assertEqual(normalize_country("UK", self.config.country_mapping), "United Kingdom")
        self.assertIsNone(normalize_country("", self.config.country_mapping))

        self.assertEqual(normalize_name("  emma "), "Emma")
        self.assertEqual(normalize_name("MÜLLER"), "Müller")
        self.assertEqual(normalize_enum("QUALIFIED", self.config.lead_statuses), "Qualified")
        self.assertIsNone(normalize_enum("UnknownStatus", self.config.lead_statuses))


class DeduplicationAndQuarantineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = load_config(as_of_date="2026-11-16")

    def _base_lead(self, **overrides: str) -> dict[str, str]:
        row = {
            "lead_id": "L0001",
            "first_name": "Emma",
            "last_name": "Roy",
            "email": "emma@example.com",
            "phone": "(885) 555-6147",
            "company": "Zen Studio",
            "company_size": "150",
            "industry": "Software",
            "country": "USA",
            "source": "Website",
            "lead_status": "New",
            "created_date": "2026-10-01",
            "owner": "a.rao",
        }
        row.update(overrides)
        return row

    def test_deduplication_survivor_enrichment_and_child_reattachment(self) -> None:
        extracted = ExtractedData(
            leads=[
                self._base_lead(lead_id="L9001", email="  EMMA@EXAMPLE.COM ", phone="", created_date="2026-11-10"),
                self._base_lead(lead_id="L0001", email="emma@example.com", phone="12345", company="", created_date="01/10/2026"),
                self._base_lead(lead_id="L0001_COPY", email="emma@example.com", phone="+91 9876543210", company="Zen Co", created_date="2026-11-12"),
                self._base_lead(lead_id="L8000", email="", company=""),
                self._base_lead(lead_id="L8500", email="bad@@email.com"),
            ],
            activities=[
                {"activity_id": "A1", "lead_id": "L9001", "activity_type": "web_visit", "activity_date": "13-Nov-2026"},
                {"activity_id": "A1", "lead_id": "L9001", "activity_type": "web_visit", "activity_date": "13-Nov-2026"},
                {"activity_id": "A2", "lead_id": "L0001", "activity_type": "demo_request", "activity_date": "2026-12-01"},
                {"activity_id": "A3", "lead_id": "L8000", "activity_type": "web_visit", "activity_date": "2026-11-10"},
                {"activity_id": "A4", "lead_id": "L7771", "activity_type": "web_visit", "activity_date": "2026-11-10"},
            ],
            opportunities=[
                {"opp_id": "P1", "lead_id": "L9001", "stage": "Proposal", "amount": "$25,000", "close_date": "2026-12-10"}
            ],
            orders=[
                {"order_id": "O1", "lead_id": "L7771", "order_date": "2026-10-01", "amount": "$9,000", "contract_end_date": "2027-10-01"}
            ],
            tickets=[
                {"ticket_id": "T1", "lead_id": "L7773", "opened_date": "2026-11-12", "status": "Open", "severity": "High"}
            ],
        )

        tx = transform_all(extracted, self.config)

        # Canonical lead L0001 survives and gets backfilled phone & company (earliest duplicate wins)
        self.assertEqual(len(tx.leads), 1)
        canon = tx.leads[0]
        self.assertEqual(canon.lead_id, "L0001")
        self.assertEqual(canon.phone, "+91 9876543210")
        self.assertTrue(canon.phone_valid)
        self.assertEqual(canon.company, "Zen Studio")
        self.assertEqual(canon.country, "United States")
        self.assertEqual(canon.merged_duplicate_count, 2)

        # Child records reattached from L9001 to canonical L0001
        self.assertEqual(len(tx.activities), 1)
        self.assertEqual(tx.activities[0].lead_id, "L0001")
        self.assertEqual(len(tx.opportunities), 1)
        self.assertEqual(tx.opportunities[0].lead_id, "L0001")
        self.assertEqual(tx.opportunities[0].amount, 25000.0)

        # Every dropped row appears in quarantine with an explicit reason
        reasons = {(q.source_table, q.record_id): q.reason for q in tx.quarantine}
        self.assertEqual(reasons[("leads", "L8000")], "missing_email")
        self.assertEqual(reasons[("leads", "L8500")], "invalid_email")
        self.assertEqual(reasons[("leads", "L9001")], "duplicate_lead_merged")
        self.assertEqual(reasons[("leads", "L0001_COPY")], "duplicate_lead_merged")
        self.assertEqual(reasons[("activities", "A1")], "duplicate_activity_id")
        self.assertEqual(reasons[("activities", "A2")], "future_activity_date")
        self.assertEqual(reasons[("activities", "A3")], "parent_lead_quarantined")
        self.assertEqual(reasons[("activities", "A4")], "orphan_lead_id")
        self.assertEqual(reasons[("orders", "O1")], "orphan_lead_id")
        self.assertEqual(reasons[("tickets", "T1")], "orphan_lead_id")


if __name__ == "__main__":
    unittest.main()
