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

## CLI Options

```text
python3 -m src.pipeline [--as-of-date YYYY-MM-DD] [--raw-dir PATH] [--output-dir PATH] [--db-path PATH] [--rules-path PATH] [--log-level INFO]
```
