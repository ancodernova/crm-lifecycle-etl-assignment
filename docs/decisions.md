# Architectural & Data-Quality Decisions

This document records the raw data audit findings, cleaning/deduplication/quarantine specifications, lifecycle assumptions, and trade-offs. *(Operational runbook, bad-run detection, and rule-versioning strategy for Part D will be appended once the pipeline and test suite are implemented.)*

---

## 1. Raw Data Profile (`data/raw/`, `as_of_date = 2026-11-16`)

| File | Raw Rows | Key Anomalies Identified | Clean Rows Retained | Quarantined / Merged |
|---|---:|---|---:|---:|
| `leads.csv` | 259 | 5 missing emails (`L8000`–`L8004`), 4 malformed emails (`L8500`–`L8503`), 10 duplicate normalized emails (`L9000`–`L9009`), 66 placeholder phones (`12345`), 82 blank phones, mixed country names/cases, mixed status casing, 3 date formats (`YYYY-MM-DD`, `DD/MM/YYYY`, `DD-Mon-YYYY`), 87 blank owners | **240** canonical leads | 9 quarantined (`missing_email` / `invalid_email`), 10 merged (`duplicate_lead_merged`) |
| `activities.csv` | 963 | 6 exact duplicate `activity_id`s, 4 future-dated (`2026-11-26` to `2026-12-23`), 6 orphan `lead_id`s (`L7771`–`L7776`), 5 linked to quarantined leads (`L8000`–`L8004`), 20 linked to duplicate `L9000`–`L9009`, 3 date formats | **942** valid activities (20 reattached to canonical leads) | 21 quarantined (6 duplicate, 4 future, 6 orphan, 5 parent quarantined) |
| `opportunities.csv` | 99 | Currency formatting (`$60,000`), 3 date formats, 0 orphans | **99** | 0 |
| `orders.csv` | 68 | Currency formatting (`$24,000`), 3 date formats on both date columns, 2 orphan `lead_id`s (`O00067` -> `L7771`, `O00068` -> `L7772`), 4 customers with 2 renewal orders | **66** (62 unique customers) | 2 quarantined (`orphan_lead_id`) |
| `tickets.csv` | 82 | 3 date formats, 1 orphan `lead_id` (`T00082` -> `L7773`, `Open`/`High`), 17 customers with non-closed tickets | **81** | 1 quarantined (`orphan_lead_id`) |

---

## 2. Cleaning, Deduplication & Quarantine Rules

### A. Zero Silent Drops (Quarantine Policy)
Every record that cannot be safely processed or joined is written to `output/rejects.csv` (and a warehouse `quarantine_records` table) with:
- `source_table`, `record_id`, `raw_lead_id`, `reason`, `raw_payload` (JSON/summary).

Quarantine reasons:
1. `missing_email`: Lead has blank email (`L8000`–`L8004`). Because email is the person-level deduplication key and outreach contact channel, anonymous records without email or company are unroutable.
2. `invalid_email`: Lead fails structural email validation (`^[^@\s]+@[^@\s]+\.[^@\s]{2,}$`, rejecting `john.doe@@mail.com`, `no-at-sign.com`, `a@b`, `x y@z.com`).
3. `duplicate_lead_merged`: Duplicate normalized email (`strip().lower()`). Logged in `rejects.csv` referencing `canonical_lead_id` so the 10 dropped IDs are 100% traceable while their child records move to the canonical record.
4. `duplicate_activity_id`: Repeated `activity_id` rows (`A00317`, `A00586`, `A00646`, `A00725`, `A00791`, `A00816`). First occurrence kept (exact duplicate rows confirmed); duplicate logged.
5. `future_activity_date`: `activity_date > as_of_date` (`2026-11-16`). Prevented from inflating lead scores (`L0189`, `L0072`, `L0166`, `L0023`).
6. `orphan_lead_id`: Child record references a `lead_id` absent from `leads.csv` (`L7771`–`L7776`). Notably flags `O00067`/`O00068` (`$9,000` each) and `T00082` (`Open High` ticket) for upstream CRM/billing reconciliation.
7. `parent_lead_quarantined`: Child record belongs to a quarantined lead (`L8000`–`L8004`).

### B. Lead Deduplication & Canonical Selection
- **Match Key:** Normalized email (`email.strip().lower()`).
- **Survivor Rule:** Select the record with the earliest valid `created_date` (tie-breaking on lowest `lead_id`, preserving original `L0xxx` IDs linked by existing opportunities/orders/tickets).
- **Survivorship / Enrichment:** Non-empty attributes from duplicate rows (e.g., `phone` if missing on canonical) fill blank canonical attributes without overwriting existing valid canonical values. On the observed 10 pairs, canonical `L0xxx` rows are strictly as complete or more complete (especially `phone`) than `L9xxx` re-submissions.
- **Child Reattachment:** A `lead_id_mapping` lookup maps every duplicate `lead_id` (`L9000`–`L9009`) to its `canonical_lead_id` (`L0xxx`) before aggregating `activities`, `opportunities`, `orders`, and `tickets`.

### C. Field Normalization Standards
- **Strings / Names:** Trim leading/trailing whitespace; title-case names; preserve diacritics (e.g., `Müller`).
- **Phone:** Treat blank or known placeholder `'12345'` (or strings with `< 7` digits) as `NULL` with `phone_valid = False`. Do **not** quarantine leads solely for missing/placeholder phone since email is valid; flag phone quality for sales ops.
- **Country:** Normalize variants to canonical names:
  - `US`, `USA`, `United States` -> `United States`
  - `UK`, `United Kingdom` -> `United Kingdom`
  - `IN`, `india`, `India` -> `India`
  - `Germany` -> `Germany`; `UAE` -> `UAE`
- **Dates:** Strictly parse `%Y-%m-%d`, `%d/%m/%Y`, and `%d-%b-%Y` into ISO `YYYY-MM-DD`. (Ambiguity note: `DD/MM/YYYY` matches the data dictionary specification, e.g., `21/12/2025`, `30/10/2026`, `25/05/2026`, and avoids US `MM/DD` ambiguity.)
- **Amounts:** Strip `$`, `,`, whitespace and parse to numeric (`REAL` / `DECIMAL(12,2)`). Validate non-negative values.
- **Lead Status:** Case-normalize to `New`, `Working`, `Qualified`, `Converted`, `Lost`, `Disqualified`.
- **Company Size:** Parse integer employee count when present (`NULL` when blank).

---

## 3. Lifecycle & Scoring Trade-Offs (Summary)

- **Customer Term Evaluation via `MAX(contract_end_date)`:** Multi-order customers (`L0058`, `L0103`, `L0148`, `L0218`) have both a historical expired term and a renewed active term. Evaluating `MAX(contract_end_date)` prevents falsely routing renewed customers to Win-back.
- **Pre-Capture Activities Allowed:** Nine leads have valid activities dated slightly before `leads.created_date` (e.g., `L0017`, `L0161`). Retaining these captures pre-signup web/email intent, while `last_engagement_date = MAX(created_date, last_activity_date)` prevents newly created leads from appearing dormant.
- **Activity Scoring Without Time-Decay (Current Version):** Additive point weights (`web_visit=2`, `email_open=3`, `form_submit=10`, `call=15`, `meeting=20`, `demo_request=30`) cleanly separate passive leads (`0–8`), MQLs (`30–58`), and SQLs (`64–98`), while `days_since_last_engagement > 90` handles dormancy. Adding exponential recency decay is noted as a future enhancement.
- **Support Preemption Scope:** `Open`, `Escalated`, and `High`-severity non-closed tickets route to `Service`; `Low`/`Medium` `Pending` tickets remain with their commercial owner with an `open_ticket_count` alert so time-critical renewals (`L0138`, 8 days left) are not stalled waiting on a customer reply.
- **Disqualified Leads in Reactivation:** Rather than silently dropping `Disqualified` leads or mixing them into active Sales queues, they are classified in `Lost` and queued in `Reactivation` with `Low` priority and an explicit `Disqualified - Hold / Do Not Cold-Pitch` reason.
