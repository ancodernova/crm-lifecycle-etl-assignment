-- =============================================================================
-- Part C: CRM Lifecycle Warehouse Analytics (SQLite)
-- Warehouse: output/crm_warehouse.db
-- Reference date (as_of_date): 2026-11-16
-- Run: sqlite3 -header -column output/crm_warehouse.db < sql/analytics.sql
-- =============================================================================

-- -----------------------------------------------------------------------------
-- Question 1: How many leads sit in each lifecycle stage?
-- -----------------------------------------------------------------------------
SELECT
    lifecycle_stage,
    COUNT(*) AS lead_count,
    ROUND(100.0 * COUNT(*) / SUM(COUNT(*)) OVER (), 1) AS pct_of_leads
FROM lead_lifecycle_current
GROUP BY lifecycle_stage
ORDER BY lead_count DESC, lifecycle_stage ASC;

/*
Observed Result (240 canonical clean leads):
lifecycle_stage               | lead_count | pct_of_leads
------------------------------+------------+-------------
Subscriber                    |         70 |         29.2
MQL                           |         31 |         12.9
SQL                           |         26 |         10.8
Opportunity                   |         23 |          9.6
Lost                          |         18 |          7.5
Customer - Onboarding         |         15 |          6.3
Customer - Active             |         14 |          5.8
Customer - Lapsed             |         14 |          5.8
Customer - Support Escalation |         10 |          4.2
Dormant                       |         10 |          4.2
Customer - Renewal Window     |          9 |          3.8
*/


-- -----------------------------------------------------------------------------
-- Question 2: What is the workload (lead count) per team and priority?
-- -----------------------------------------------------------------------------
SELECT
    assigned_team,
    priority,
    COUNT(*) AS lead_count
FROM lead_lifecycle_current
GROUP BY assigned_team, priority, priority_rank
ORDER BY assigned_team ASC, priority_rank ASC;

/*
Observed Result (240 canonical clean leads across all 9 teams):
assigned_team                 | priority | lead_count
------------------------------+----------+-----------
Account Management            | Medium   |         10
Account Management            | Low      |          4
Customer Success (Onboarding) | High     |         12
Customer Success (Onboarding) | Medium   |          3
Enterprise Sales              | High     |         13
Enterprise Sales              | Medium   |         12
Inside Sales                  | High     |         21
Inside Sales                  | Medium   |         21
Inside Sales                  | Low      |         13
Marketing Nurture             | Low      |         70
Reactivation                  | High     |          1
Reactivation                  | Medium   |         10
Reactivation                  | Low      |         17
Renewals                      | Urgent   |          5
Renewals                      | Medium   |          4
Service                       | Urgent   |          7
Service                       | High     |          3
Win-back                      | Urgent   |          4
Win-back                      | Medium   |         10
*/


-- -----------------------------------------------------------------------------
-- Question 3: How much customer lifetime value is in the renewal window?
-- Renewal window = active customers whose MAX(contract_end_date) falls within
-- 0 to 60 days after as_of_date (2026-11-16 through 2027-01-15).
-- Breaks down clear Renewals-queued CLV vs. Service-held CLV (blocked by
-- Open/Escalated High-severity tickets) plus the combined renewal-window total.
-- -----------------------------------------------------------------------------
WITH customer_terms AS (
    SELECT
        o.lead_id,
        lc.assigned_team,
        SUM(o.amount) AS customer_ltv,
        CAST(julianday(MAX(o.contract_end_date)) - julianday(lc.as_of_date) AS INTEGER) AS days_to_end
    FROM fact_orders o
    JOIN lead_lifecycle_current lc ON lc.lead_id = o.lead_id
    GROUP BY o.lead_id, lc.assigned_team, lc.as_of_date
    HAVING days_to_end BETWEEN 0 AND 60
)
SELECT
    assigned_team AS queue_bucket,
    COUNT(*) AS customer_count,
    ROUND(SUM(customer_ltv), 2) AS renewal_clv
FROM customer_terms
GROUP BY assigned_team
UNION ALL
SELECT
    'TOTAL_RENEWAL_WINDOW' AS queue_bucket,
    COUNT(*) AS customer_count,
    ROUND(SUM(customer_ltv), 2) AS renewal_clv
FROM customer_terms;

/*
Observed Result:
queue_bucket         | customer_count | renewal_clv
---------------------+----------------+------------
Renewals             |              9 |   298000.00
Service              |              3 |   125000.00
TOTAL_RENEWAL_WINDOW |             12 |   423000.00

Answer: $423,000.00 in total CLV across 12 customers sits in the 60-day renewal
window ($298,000.00 across 9 accounts queued with Renewals, and $125,000.00
across 3 accounts temporarily preempted by Service for urgent support tickets).
*/


-- -----------------------------------------------------------------------------
-- Question 4: Which lead source produces the best share of SQL-or-better leads?
-- "SQL-or-better" = currently in SQL, Opportunity, or Customer (is_customer = 1).
-- -----------------------------------------------------------------------------
SELECT
    d.source,
    COUNT(*) AS total_leads,
    SUM(
        CASE
            WHEN lc.lifecycle_stage IN ('SQL', 'Opportunity') OR lc.is_customer = 1 THEN 1
            ELSE 0
        END
    ) AS sql_or_better_leads,
    ROUND(
        100.0 * SUM(
            CASE
                WHEN lc.lifecycle_stage IN ('SQL', 'Opportunity') OR lc.is_customer = 1 THEN 1
                ELSE 0
            END
        ) / COUNT(*),
        1
    ) AS sql_or_better_pct
FROM dim_leads d
JOIN lead_lifecycle_current lc ON lc.lead_id = d.lead_id
GROUP BY d.source
ORDER BY sql_or_better_pct DESC, sql_or_better_leads DESC, d.source ASC;

/*
Observed Result:
source      | total_leads | sql_or_better_leads | sql_or_better_pct
------------+-------------+---------------------+------------------
Paid Search |          34 |                  19 |              55.9
Trade Show  |          30 |                  16 |              53.3
Referral    |          34 |                  17 |              50.0
Website     |          40 |                  19 |              47.5
Webinar     |          34 |                  15 |              44.1
Outbound    |          32 |                  12 |              37.5
Partner     |          36 |                  13 |              36.1

Answer: Paid Search produces the highest share of SQL-or-better leads at 55.9%
(19 of 34 canonical leads), followed by Trade Show at 53.3% (16 of 30).
*/


-- -----------------------------------------------------------------------------
-- Question 5: Which customers have a high-severity open ticket, ranked by value?
-- Includes all unresolved High-severity customer tickets (status != 'Closed',
-- covering both 'Open' and 'Escalated' tickets; 0 'Pending' tickets are High).
-- Note: Orphan ticket T00082 (L7773, Open/High) is quarantined in rejects.csv
-- because L7773 has no lead or order record.
-- -----------------------------------------------------------------------------
SELECT
    d.lead_id,
    d.first_name || ' ' || d.last_name AS contact_name,
    d.company,
    lc.customer_ltv,
    t.ticket_id,
    t.status AS ticket_status,
    t.severity,
    t.opened_date,
    lc.lifecycle_stage,
    lc.assigned_team
FROM fact_tickets t
JOIN dim_leads d ON d.lead_id = t.lead_id
JOIN lead_lifecycle_current lc ON lc.lead_id = t.lead_id
WHERE t.severity = 'High'
  AND t.status != 'Closed'
  AND lc.is_customer = 1
ORDER BY lc.customer_ltv DESC, t.opened_date ASC, d.lead_id ASC;

/*
Observed Result (7 customers ranked by LTV descending):
lead_id | contact_name | company              | customer_ltv | ticket_id | ticket_status | severity | opened_date | lifecycle_stage               | assigned_team
--------+--------------+----------------------+--------------+-----------+---------------+----------+-------------+-------------------------------+--------------
L0118   | Isha Kapoor  | Pioneer Finance 91   |    120000.00 | T00042    | Open          | High     | 2026-11-11  | Customer - Support Escalation | Service
L0175   | Nina Mehta   | Summit Labs 79       |     60000.00 | T00065    | Open          | High     | 2026-11-06  | Customer - Support Escalation | Service
L0139   | Emma Singh   | Apex Foods 36        |     60000.00 | T00053    | Escalated     | High     | 2026-11-11  | Customer - Support Escalation | Service
L0228   | Hana Khan    | Apex Health 48       |     24000.00 | T00079    | Escalated     | High     | 2026-11-11  | Customer - Support Escalation | Service
L0133   | Rohan Brown  | Cedar Studio 72      |     12000.00 | T00049    | Escalated     | High     | 2026-11-09  | Customer - Support Escalation | Service
L0037   | Kabir Roy    | Pioneer Logistics 58 |      5000.00 | T00017    | Open          | High     | 2026-11-09  | Customer - Support Escalation | Service
L0123   | Dev Patel    | North Finance 65     |      5000.00 | T00044    | Open          | High     | 2026-11-14  | Customer - Support Escalation | Service
*/
