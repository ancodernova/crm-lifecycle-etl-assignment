# Customer Lifecycle Design (Part A)

**Reference Date (`as_of_date`):** `2026-11-16` (parameterized; never derived from the system clock)  
**Scope:** Applies to all deduplicated, valid canonical leads (`240` leads from `259` raw rows after quarantining `9` uncontactable/invalid-email leads and merging `10` duplicate submissions).

---

## 1. Lifecycle Stages & Data-Driven Entry Conditions

Every clean lead maps to **exactly one** lifecycle stage using only attributes observed in `leads`, `activities` (`activity_date <= as_of_date`), `opportunities`, `orders`, and `tickets`. A lead with one or more valid rows in `orders` is classified as a **Customer** (`62` canonical leads); all others are **Pre-Customer** (`178` canonical leads).

### Activity-Based Lead Score
Activities (`activity_date <= as_of_date`, deduplicated by `activity_id`) are weighted by buying intent:

| Activity Type | Weight | Rationale |
|---|---:|---|
| `web_visit` | +2 | Passive top-of-funnel browsing |
| `email_open` | +3 | Opt-in content engagement |
| `form_submit` | +10 | Explicit inbound conversion / gated asset |
| `call` | +15 | Two-way qualification conversation |
| `meeting` | +20 | Scheduled discovery or stakeholder alignment |
| `demo_request` | +30 | Highest explicit product-evaluation intent |

*(Threshold calibration: passive `New` leads score `0–8`; multi-form `New`/`Working` leads score `30–58`; `Qualified` leads with demo + meeting score `64–98`.)*

### Stage Definitions & Team Ownership

| Precedence | Lifecycle Stage | Entry Condition (using extract data only) | Owning Team | Why This Team Owns It |
|---:|---|---|---|---|
| 1 | **Customer - Support Escalation** | `orders >= 1` AND at least one ticket with `status IN ('Open', 'Escalated')` OR (`status != 'Closed'` AND `severity = 'High'`) | **Service** | Unresolved `Open`/`Escalated` or `High`-severity issues must pause commercial pitches and resolve product friction first. |
| 2 | **Customer - Lapsed** | `orders >= 1`, no blocking ticket, AND `MAX(contract_end_date) < as_of_date` | **Win-back** | Subscription has expired; requires churn recovery, commercial win-back offer, and root-cause discovery rather than standard renewal. |
| 3 | **Customer - Renewal Window** | `orders >= 1`, no blocking ticket, AND `0 <= (MAX(contract_end_date) - as_of_date) <= 60 days` | **Renewals** | Contract expires within 60 days; dedicated renewal specialists protect retention and handle contract negotiation on schedule. |
| 4 | **Customer - Onboarding** | `orders >= 1`, no blocking ticket, `MAX(contract_end_date) > as_of_date + 60d`, AND `(as_of_date - MAX(order_date)) <= 30 days` | **Customer Success (Onboarding)** | First 30 days post-purchase require structured implementation, enablement, and time-to-value before steady-state handoff. |
| 5 | **Customer - Active** | `orders >= 1`, no blocking ticket, `MAX(contract_end_date) > as_of_date + 60d`, AND `(as_of_date - MAX(order_date)) > 30 days` | **Account Management** | Healthy, post-onboarding active subscribers focus on adoption reviews, multi-year expansion, and seat growth. |
| 6 | **Opportunity** | `orders = 0` AND has an open opportunity (`opportunities.stage IN ('Qualification', 'Proposal', 'Negotiation')`) | **Enterprise Sales** / **Inside Sales** | Active deal in pipeline requires dedicated AE closing execution; split by account tier (`company_size >= 500` or `opp.amount >= $50,000` -> Enterprise). |
| 7 | **Lost** | `orders = 0`, no open opportunity, AND (`lead_status IN ('Lost', 'Disqualified')` OR has a `Closed Lost` opportunity) | **Reactivation** | Closed-lost or disqualified accounts should exit active AE queues and enter structured timed re-engagement (with Disqualified held at Low priority). |
| 8 | **SQL** | `orders = 0`, not Opportunity/Lost, AND (`lead_status = 'Qualified'` OR `lead_score >= 60`) | **Enterprise Sales** / **Inside Sales** | Demonstrated high buying intent (`demo_request`/meeting or score >= 60) ready for discovery & opportunity creation. |
| 9 | **MQL** | `orders = 0`, not Opportunity/Lost/SQL, AND (`lead_score >= 30` OR `lead_status = 'Working'`) | **Enterprise Sales** / **Inside Sales** | Repeated form/content engagement (`score >= 30`) or active rep outreach (`Working`) needing qualification into SQL. |
| 10 | **Dormant** | `orders = 0`, `lead_status = 'New'`, `lead_score < 30`, AND `(as_of_date - MAX(created_date, last_activity_date)) > 90 days` | **Reactivation** | Cold leads with >90 days of inactivity need periodic re-awakening campaigns rather than standard nurture sequences. |
| 11 | **Subscriber** | `orders = 0`, `lead_status = 'New'`, `lead_score < 30`, AND `(as_of_date - MAX(created_date, last_activity_date)) <= 90 days` | **Marketing Nurture** | Recent, low-intent leads should receive automated educational drip campaigns until behavior lifts them to MQL (`score >= 30`). |

---

## 2. Conflict Resolution & Precedence Rules

Leads frequently satisfy multiple conditions simultaneously (e.g., an expiring or newly onboarded customer who opens a high-severity ticket, or a churned customer with an escalated ticket). Evaluating the table above strictly in **top-down precedence (`1 -> 11`)** guarantees deterministic, single-owner routing:

1. **Customer state overrides Pre-Customer state:** Even if a customer's `lead_status` wasn't updated or they have old activity scores, having >=1 valid order makes them a customer.
2. **Urgent Support preempts all Commercial Customer workflows (Rule 1 > Rules 2–5):** Customers like `L0118` (6d post-purchase, `Open High` ticket) or `L0139` / `L0175` (expiring in 12–29d, `Escalated`/`Open High` ticket) route to **Service** first, preventing tone-deaf renewal or onboarding emails while urgent issues remain unresolved. Commercial metadata (`days_to_contract_end`, LTV) stays visible in the Service queue for escalation prioritization.
3. **Contract lifecycle order (`Lapsed > Renewal > Onboarding > Active`):** Uses `MAX(contract_end_date)` and `MAX(order_date)` across all orders for a lead so renewed multi-order customers (e.g., `L0058`, `L0103`) are evaluated on their active term rather than an older expired order.
4. **Sales pipeline (`Opportunity`) overrides raw score/status:** An open opportunity always owns the lead ahead of activity score, and `Closed Lost` / `Lost` / `Disqualified` overrides raw score so closed-lost leads (even if a duplicate visit occurred recently, e.g., `L0134`) route to **Reactivation** rather than bouncing straight back to net-new AE queues.
5. **Enterprise vs. Inside Sales Segmentation:** Pre-sale leads in `MQL`, `SQL`, and `Opportunity` route to **Enterprise Sales** when `company_size >= 500` (or `opp.amount >= $50,000` for Opportunities), and **Inside Sales** otherwise (including blank `company_size`).

### Queue Priority Model
- **Urgent:** `Service` with `Escalated` or `High`-severity ticket; `Renewals` expiring within `<= 14 days`; `Win-back` with high LTV (`>= $50,000`).
- **High:** `Service` (`Medium`/`Low` Open); `Renewals` (`15–30 days`); `Opportunity` (`Negotiation`/`Proposal` or `>= $50,000`); `SQL` (`score >= 80` or Enterprise); `Onboarding` (`<= 14 days` or `LTV >= $50,000`); `Lost` re-engaged within `30 days`.
- **Medium:** Standard `Renewals` (`31–60 days`), `Onboarding`, `Account Management` (`LTV >= $25,000` or pending ticket), `Win-back`, `Opportunity` (`Qualification`), `SQL`, `MQL` (`score >= 45` or Enterprise), and non-disqualified `Lost`/`Dormant`.
- **Low:** Routine `Account Management`, lower-score `MQL`, cold `Dormant`, `Disqualified` (`Hold` note), and `Subscriber` (`Marketing Nurture`).

---

## 3. Assumed Business Rules & Stakeholder Confirmation Questions

1. **Support Preemption vs. `Pending` Tickets:** *Assumed* that `Open`, `Escalated`, and `High`-severity non-closed tickets route to **Service**, while `Low`/`Medium` `Pending` tickets (awaiting customer reply) remain with their commercial owner (`Renewals`, `Onboarding`, `Account Management`) with an open-ticket flag so urgent renewals (e.g., 8 days to expiry) are not blocked.  
   *Question for Business:* Should **every** non-closed ticket (including `Low`/`Medium` `Pending` tickets awaiting customer input) suppress commercial outreach and route to Service, or only `Open`/`Escalated`/`High` tickets?
2. **Enterprise Segment Threshold (`500` employees / `$50,000` deal):** *Assumed* `company_size >= 500` (or `opp.amount >= $50,000`) defines Enterprise Sales, and missing `company_size` defaults to Inside Sales.  
   *Question for Business:* What exact employee headcount and ACV thresholds separate Inside Sales from Enterprise Sales, and should unknown `company_size` undergo enrichment or route to Inside Sales by default?
3. **Renewal & Onboarding Windows (`60` days & `30` days):** *Assumed* renewals enter **Renewals** 60 days before `MAX(contract_end_date)` and onboarding lasts 30 days after `MAX(order_date)`.  
   *Question for Business:* Should the Renewals team take ownership 60 or 90 days before contract end, and if an existing customer buys an add-on or renewal order, should they stay with **Account Management** rather than re-entering **Onboarding**?
4. **Re-Engaged Lost & Disqualified Leads:** *Assumed* `Lost` or `Disqualified` leads remain in **Lost** -> **Reactivation** (flagged `High` priority if `Lost` with activity in the last 30 days; `Low` / Hold if `Disqualified`) rather than automatically reopening as MQL/SQL.  
   *Question for Business:* When a previously `Closed Lost` lead shows fresh engagement, should it trigger a high-priority Reactivation review or auto-route back to the original Opportunity owner, and are `Disqualified` leads strictly Do-Not-Contact?
5. **Lead Score Weights & Future/Pre-Capture Activities:** *Assumed* future-dated activities (`> as_of_date`) are data errors to quarantine, while valid activities dated before `created_date` reflect anonymous pre-capture touchpoints and count toward scoring and recency.  
   *Question for Business:* Do the activity point weights (especially `demo_request = 30`, `form_submit = 10`) match sales conversion value, and should engagement scores decay over time (e.g., 90-day half-life)?
