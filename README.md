# CRM Lifecycle ETL Pipeline

An idempotent Python + SQLite ETL pipeline that extracts raw CRM CSV exports, cleans and deduplicates leads, reattaches child records, quarantines unusable rows with explicit reasons, computes behavioral lead scores, routes every clean lead to one lifecycle stage and one owning team, and produces warehouse tables, per-team work queues, and SQL analytics.

**Reference date (`as_of_date`):** `2026-11-16` (passed as `--as-of-date`, never read from the system clock).

---

## Requirements

- **Python 3.9+** (uses Python standard library only; no external `pip` dependencies required)
- **SQLite CLI (`sqlite3`)** (optional, for running `sql/analytics.sql` directly from the shell)

---

## Quick Start (from a clean checkout)

1. **Run the ETL pipeline:**
   ```bash
   python3 -m src.pipeline --as-of-date 2026-11-16
   ```
   This reads `data/raw/*.csv`, logs row counts at every stage, builds `output/crm_warehouse.db`, and writes:
   - `output/queues/*.csv` (one prioritized queue file for each of the 9 teams)
   - `output/rejects.csv` (all quarantined and merged-duplicate records with reasons)

2. **Run Part C analytics against the SQLite warehouse:**
   ```bash
   sqlite3 -header -column output/crm_warehouse.db < sql/analytics.sql
   ```

3. **Run the automated test suite:**
   ```bash
   python3 -m unittest discover -s tests -v
   ```

4. **Verify idempotency:** Re-run step 1 multiple times — warehouse table row counts, `lead_lifecycle_snapshots` for `2026-11-16`, `output/rejects.csv`, and all `output/queues/*.csv` files remain identical with zero duplicates.

---

## Repository Layout

```text
.
├── README.md                  Setup, usage commands, and architecture overview
├── docs/
│   ├── lifecycle_design.md    Part A: stages, entry rules, precedence, and stakeholder questions
│   └── decisions.md           Data audit, cleaning/dedup rules, Part D ops & rule versioning
├── data/
│   └── raw/                   Provided synthetic CRM CSV extracts (unmodified)
├── src/
│   ├── rules_config.json      Declarative weights, thresholds, country mappings, rule_version
│   ├── config.py              Typed PipelineConfig loader
│   ├── extract.py             Schema-validated UTF-8 CSV text extraction
│   ├── transform.py           Cleaning, email deduplication, child reattachment, quarantine
│   ├── scoring.py             Behavioral lead scoring and lifecycle feature rollups
│   ├── rules.py               Top-down precedence classification and 9-team routing
│   ├── load.py                Atomic SQLite warehouse load, daily snapshots, and CSV writers
│   └── pipeline.py            End-to-end orchestrator and CLI entrypoint
├── sql/
│   └── analytics.sql          Part C SQL answers and verified results
├── tests/
│   ├── test_transform.py      Field normalization, deduplication, and quarantine tests
│   ├── test_routing.py        Scoring, stage precedence, team routing, and rule-change tests
│   └── test_pipeline.py       End-to-end idempotency and multi-day rule history tests
└── output/
    ├── queues/                Prioritized work-queue CSVs (one per team)
    └── rejects.csv            Quarantined and merged-duplicate audit log
```

---

## Pipeline Summary (`as_of_date = 2026-11-16`)

- **Cleaning & Deduplication:** `259` raw leads yield `240` canonical clean leads (`5` quarantined for `missing_email`, `4` for `invalid_email`, and `10` merged via `duplicate_lead_merged`). Child records (`activities`, `opportunities`, `orders`, `tickets`) on merged leads reattach to their canonical `lead_id`, while `6` duplicate activities, `4` future-dated activities, `5` activities on quarantined leads, and `9` orphan child records (`6` activities, `2` orders, `1` ticket) are quarantined in `output/rejects.csv` (`43` total reject/merge audit rows).
- **Lifecycle Stages & Teams:** Every clean lead maps deterministically to one stage and one team (`Service`, `Win-back`, `Renewals`, `Customer Success (Onboarding)`, `Account Management`, `Enterprise Sales`, `Inside Sales`, `Reactivation`, `Marketing Nurture`). See [docs/lifecycle_design.md](docs/lifecycle_design.md) for entry criteria, precedence, and priority tiers.
- **Operations & Rule Changes:** Declarative config (`src/rules_config.json`) + `rule_version` + daily `lead_lifecycle_snapshots` preserve point-in-time history across threshold updates. See [docs/decisions.md](docs/decisions.md) for the nightly runbook and data-quality gates.

---

## Outputs Reference

All pipeline outputs are written under `output/` (`*.db` is git-ignored and rebuilt deterministically on run, while sample CSVs are included in the repository):

### 1. Team Work-Queue Files (`output/queues/`, 240 routed leads total)
Each queue CSV is sorted by priority (`Urgent` -> `High` -> `Medium` -> `Low`), customer LTV, open opportunity amount, lead score, and `lead_id`:

| Team | Queue File | Leads | Lifecycle Stage(s) Covered |
|---|---|---:|---|
| Service | [`output/queues/service.csv`](output/queues/service.csv) | 10 | `Customer - Support Escalation` |
| Win-back | [`output/queues/win_back.csv`](output/queues/win_back.csv) | 14 | `Customer - Lapsed` |
| Renewals | [`output/queues/renewals.csv`](output/queues/renewals.csv) | 9 | `Customer - Renewal Window` |
| Customer Success (Onboarding) | [`output/queues/customer_success_onboarding.csv`](output/queues/customer_success_onboarding.csv) | 15 | `Customer - Onboarding` |
| Account Management | [`output/queues/account_management.csv`](output/queues/account_management.csv) | 14 | `Customer - Active` |
| Enterprise Sales | [`output/queues/enterprise_sales.csv`](output/queues/enterprise_sales.csv) | 25 | `Opportunity`, `SQL`, `MQL` (`company_size >= 500` or `opp.amount >= $50k`) |
| Inside Sales | [`output/queues/inside_sales.csv`](output/queues/inside_sales.csv) | 55 | `Opportunity`, `SQL`, `MQL` (`< 500` employees / `< $50k` or blank size) |
| Reactivation | [`output/queues/reactivation.csv`](output/queues/reactivation.csv) | 28 | `Lost`, `Dormant` |
| Marketing Nurture | [`output/queues/marketing_nurture.csv`](output/queues/marketing_nurture.csv) | 70 | `Subscriber` |

### 2. Quarantine & Deduplication Log
- [`output/rejects.csv`](output/rejects.csv) (`43` rows): Every unusable, orphaned, future-dated, or merged-duplicate record with `source_table`, `record_id`, `raw_lead_id`, `canonical_lead_id`, `reason`, and `raw_payload`.

### 3. Warehouse & Analytics Outputs
- `output/crm_warehouse.db` *(generated locally by `python3 -m src.pipeline`)*: SQLite relational warehouse with `dim_leads` (`240`), `lead_id_map` (`250`), `fact_activities` (`942`), `fact_opportunities` (`99`), `fact_orders` (`66`), `fact_tickets` (`81`), `quarantine_records` (`43`), `lead_lifecycle_current` (`240`), `lead_lifecycle_snapshots` (`240` per `as_of_date`), `etl_rule_versions`, and `etl_run_log`.
- [`sql/analytics.sql`](sql/analytics.sql): Executable Part C SQL queries and observed result tables against `output/crm_warehouse.db`.

---

## CLI Options

```text
python3 -m src.pipeline [--as-of-date YYYY-MM-DD] [--raw-dir PATH] [--output-dir PATH] [--db-path PATH] [--rules-path PATH] [--log-level INFO]
```

---

Aniket Atole  
UID 2023300006  
aniketatole20@gmail.com

