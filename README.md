<div align="center">

<img src="./logo.png" alt="ARIV logo" width="132" />

<<<<<<< HEAD
# ARIV — Revenue Assurance & Recovery for Stripe
=======
# ARIV — Revenue Recovery & Outcome Billing for Subscription Businesses
>>>>>>> f900e16 (feat: complete ARIV Stripe billing and revenue recovery integration)

**Recover what went unpaid. Find what was billed incorrectly. Make every adjustment auditable.**

![Stripe](https://img.shields.io/badge/Stripe-Billing%20%26%20Sandbox-635BFF?style=for-the-badge&logo=stripe&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-Python-009688?style=for-the-badge&logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-Authoritative%20Ledger-4169E1?style=for-the-badge&logo=postgresql&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-Coordination-DC382D?style=for-the-badge&logo=redis&logoColor=white)
![Qdrant](https://img.shields.io/badge/Qdrant-Context%20Retrieval-7B42BC?style=for-the-badge)
![MCP](https://img.shields.io/badge/MCP-Governed%20Tool%20Runtime-087F70?style=for-the-badge)
![Next.js](https://img.shields.io/badge/Next.js-Operator%20Console-111827?style=for-the-badge&logo=next.js&logoColor=white)

<<<<<<< HEAD
**Detect → Diagnose → Decide → Govern → Recover → Reconcile → Discover Credits → Measure → Bill**
=======
**ARIV is a revenue recovery and outcome-billing control plane for global subscription businesses.** Recovery execution currently uses the Razorpay adapter; Stripe Billing Meters support ARIV's SaaS usage billing for eligible outcomes.
>>>>>>> f900e16 (feat: complete ARIV Stripe billing and revenue recovery integration)

</div>

---

## 1. What is ARIV?

ARIV is a **revenue assurance and recovery control plane for subscription businesses using Stripe**.

Subscription businesses lose money in two directions:

1. **Under-collection:** recurring invoices fail, payment methods need attention, or recovery actions are poorly coordinated.
2. **Billing leakage and customer overcharging:** invoices can diverge from an agreed contract because of incorrect quantities, proration, discounts, credits or renewal terms.

ARIV brings these problems into one operational workflow. It helps teams investigate failed payments, evaluate governed recovery actions, compare expected billing terms with observed invoice evidence, identify potential missing or misapplied credits, and preserve an audit trail for every financial outcome.

<<<<<<< HEAD
ARIV is not a payment processor and does not replace Stripe Billing. Stripe remains the payment and billing system of record. ARIV provides the intelligence, controls, evidence and workflow around it.
=======
- ✅ Real Razorpay Test API integration
- ✅ Deterministic financial safety — AI proposes; `PolicyEngine` authorizes
- ✅ No single AI component can independently move money
- ✅ Real MCP / Tool Runtime with `MCPToolGateway`
- ✅ 302 tests passing, 0 failed
- ✅ 100% decision coverage in both reported Test-Mode benchmark cohorts
- ✅ Honest recovery accounting — benchmark cohorts report **0 verified recoveries**
- ✅ Separate provider-confirmed customer recovery demonstrated in Razorpay Test Mode
- ✅ Economic optimization through ENR ranking
- ✅ Systemic / route-aware recovery intelligence
- ✅ Durable execution with transactional outbox and worker leases
- ✅ Attribution only after provider confirmation
- ✅ Stripe outcome billing from eligible provider-confirmed USD recoveries
- ✅ Tenant-isolated semantic recovery memory
- ✅ ASK ARIV conversational recovery control
- ✅ Structured operational auditability
>>>>>>> f900e16 (feat: complete ARIV Stripe billing and revenue recovery integration)

### The product in one sentence

> **ARIV protects subscription revenue by coordinating payment recovery and finding billing discrepancies or credit opportunities—with every financial action tied to evidence and policy.**

### Who is it for?

| Audience | Problem ARIV addresses |
|---|---|
| SaaS founders and operators | Failed renewals, avoidable churn and limited visibility into subscription revenue leakage. |
| Revenue Operations teams | Recovery queues, attribution, operational prioritisation and measurable outcomes. |
| Billing and Finance teams | Contract-versus-invoice discrepancies, missed credits, proration issues and adjustments that need audit evidence. |
| Billing and Platform Engineering teams | Reliable event processing, idempotency, reconciliation, tenant isolation and controlled financial operations. |

**Initial customer profile:** globally operating, Stripe-based SaaS and subscription businesses that need both recovery operations and stronger billing controls.

---

## 2. One product, three connected capabilities

ARIV is organised around one financial lifecycle rather than separate point solutions.

### A. Revenue Recovery Intelligence

When a subscription payment fails, ARIV is designed to:

- Ingest and normalise billing failure events.
- Associate events with the relevant customer, invoice and recovery case.
- Classify the failure and distinguish retryable failures from customer-action, payment-method, provider or non-retriable issues.
- Retrieve relevant operational context and prior cases.
- Generate recovery proposals and rank eligible actions economically.
- Apply deterministic policy and execution controls before a financial operation.
- Wait for provider confirmation before recording a recovered payment.
- Attribute the outcome to the relevant recovery action and preserve evidence.

A retry, payment-link creation or successful API response is **not** itself recovered revenue.

### B. Billing Assurance & Credit Discovery

ARIV compares an approved billing contract and expected billing behaviour with the invoice and subscription evidence observed from Stripe.

The workflow is designed to identify discrepancies such as:

- A billed amount that does not match the approved contract.
- Unexpected or incorrect proration.
- Incorrect subscription quantities or price/plan changes.
- Discounts or credits that appear to be missing, expired or incorrectly applied.
- Invoice line items that need review against the contract and billing period.
- A potential customer credit or invoice adjustment that requires an operator decision.

A finding is an **evidence-backed candidate**, not automatic permission to change an invoice. The proposed action, source invoice, contract version, amount, currency and approval state should remain linked in the audit trail.

Where the Stripe integration and invoice lifecycle permit it, an approved adjustment can be implemented using the appropriate Stripe billing primitive, such as a credit note or customer balance adjustment. ARIV must not silently rewrite a finalised invoice or apply a credit without the required authorisation.

### C. Outcome-Based ARIV Billing

ARIV can use Stripe Billing Meters to calculate its own usage-based performance fee from eligible, verified recovery outcomes.

The current proposed commercial model combines:

- A predictable monthly platform subscription.
- A graduated performance fee on eligible recovered revenue.
- A transparent cap on the performance component.

**Credit discovery is included as a billing-assurance capability in this product model; the current recovery meter is not a meter for the face value of credits found or issued.** This avoids incentivising unnecessary customer credits. Any future fee for invoice audit volume or credit discovery would require a separate, explicit rate card and usage definition.

---

## 3. How the product works

### Recovery workflow

```text
Stripe billing/payment event
          │
          ▼
Webhook / event ingestion
          │
          ▼
Normalisation + deduplication
          │
          ▼
Recovery case + failure diagnosis
          │
          ▼
Context retrieval + AI proposal
          │
          ▼
Economic ranking (ENR)
          │
          ▼
Deterministic PolicyEngine
          │
          ▼
MCP / tool capability controls
          │
          ▼
Transactional execution outbox
          │
          ▼
Worker + provider execution
          │
          ▼
Stripe/provider reconciliation
          │
          ▼
RecoveryOutcome + attribution evidence
          │
          ▼
Eligible usage ledger → Stripe Billing Meter
```

### Billing assurance and credit-discovery workflow

```text
Approved billing contract + version
                │
                ▼
       Scenario compilation
                │
                ▼
    Stripe subscription / invoice evidence
                │
                ▼
       Expected vs observed comparison
                │
                ▼
       Variance / credit candidate
                │
                ▼
     Evidence + policy + human review
                │
                ▼
   Approved Stripe billing adjustment
                │
                ▼
       Reconciliation + audit record
```

The existing Billing Reliability subsystem provides contract definitions, versioned scenarios, durable runs, Stripe Test Clock execution and evidence/reconciliation components. A Test Clock simulation proves behaviour in a Stripe sandbox; it is not by itself proof that a live merchant invoice has been continuously monitored or that a production credit has been issued.

### The core financial invariant

```text
Action attempted
      ≠
Payment succeeded
      ≠
Recovery attributed
      ≠
Incremental recovery proven
```

ARIV keeps these states separate. Provider-confirmed, action-attributed recovery can be recorded as such. It must not be described as statistically incremental recovery unless a valid baseline or controlled experiment establishes the lift.

---

## 4. Architecture

```mermaid
flowchart TB
    subgraph INPUTS[STRIPE INPUTS]
        WH[Stripe events / webhooks]
        INV[Subscriptions, invoices and invoice lines]
        CLK[Test Clocks and sandbox lifecycle]
        CONTRACT[Approved billing contracts]
    end

    subgraph RECOVERY[REVENUE RECOVERY]
        ING[Verified event ingestion]
        CASE[Recovery cases and failure classification]
        CTX[Decision context and historical retrieval]
        AI[AI / agentic proposal]
        ECON[Economic Optimizer - ENR]
        POLICY[Deterministic PolicyEngine]
        MCP[MCP Tool Gateway and validation]
        OUT[Recovery execution outbox]
        WORKER[Execution worker]
        PROVIDER[Provider adapter / reconciliation]
        OUTCOME[Provider-confirmed RecoveryOutcome]
        ATTR[Attribution and measurement]
    end

    subgraph ASSURANCE[BILLING ASSURANCE & CREDIT DISCOVERY]
        COMPILE[Contract and scenario compiler]
        RUN[Durable billing run]
        COMPARE[Expected vs observed invoice comparison]
        FIND[Discrepancy and credit candidate]
        REVIEW[Evidence, policy and operator approval]
        ADJUST[Approved billing adjustment]
    end

    subgraph MONETIZATION[ARIV USAGE BILLING]
        ELIGIBLE[Eligibility validation]
        LEDGER[PostgreSQL recovery usage ledger]
        UOUT[Durable usage outbox]
        METER[Stripe Billing Meter Event]
        ARIVINVOICE[ARIV customer invoice]
    end

    subgraph PLATFORM[PLATFORM SERVICES]
        PG[(PostgreSQL - source of truth)]
        REDIS[(Redis - coordination)]
        QDRANT[(Qdrant - contextual retrieval)]
        UI[Next.js operator console]
    end

    WH --> ING --> CASE --> CTX --> AI --> ECON --> POLICY --> MCP --> OUT --> WORKER --> PROVIDER --> OUTCOME --> ATTR
    CONTRACT --> COMPILE --> RUN
    CLK --> RUN
    INV --> COMPARE
    RUN --> COMPARE --> FIND --> REVIEW --> ADJUST
    ATTR --> ELIGIBLE --> LEDGER --> UOUT --> METER --> ARIVINVOICE
    CASE -.-> PG
    OUT -.-> PG
    OUTCOME -.-> PG
    RUN -.-> PG
    LEDGER -.-> PG
    UOUT -.-> PG
    WORKER -.-> REDIS
    CTX -.-> QDRANT
    ATTR -.-> UI
    FIND -.-> UI
    RUN -.-> UI
    METER -.-> UI
```

### Architectural boundaries

| Component | Authority |
|---|---|
| PostgreSQL | Operational records, contracts, recovery outcomes, evidence references, usage ledger and outbox state. |
| Stripe | Provider-side billing objects, invoices, payment status, test clocks and ARIV's own usage-based invoicing. |
| Redis | Coordination and runtime support; not the financial source of truth. |
| Qdrant | Contextual and semantic retrieval; never the authority for money movement or billable amounts. |
| AI / LLM | Diagnosis and proposals only. It cannot authorise or directly perform a financial operation. |
| PolicyEngine | Deterministic authorisation and risk constraints. |
| Outbox workers | Durable, retryable execution/reporting with idempotent operation identities. |

### Decisioning model

ARIV separates reasoning, financial ranking, authorisation and execution.

| Layer | Responsibility |
|---|---|
| AI / agentic reasoning | Diagnose failures, retrieve context and suggest candidate actions. |
| Economic Optimizer | Rank eligible actions using expected net recovery (ENR). |
| PolicyEngine | Deterministically approve, reject or require human review. |
| MCPToolGateway | Validate tool schema, capability, tenant/case ownership and risk. |
| ExecutionControl | Validate runtime constraints before execution. |
| Outbox + worker | Persist and execute authorised operations safely. |
| Provider reconciliation | Establish provider truth before an outcome is marked recovered. |
| Attribution | Link a verified outcome to an action and preserve provenance. |

A useful decisioning objective is:

```text
ENR = P(recovery) × recoverable_amount − execution_cost − expected_risk
```

The probability estimate must come from a documented source or model. LLM confidence is not a substitute for a calibrated recovery probability.

---

## 5. Stripe integration

Stripe is the billing and sandbox integration target for the current product direction.

### Stripe Billing Reliability

The repository contains a Stripe billing-reliability subsystem with:

- Versioned billing contracts and scenarios.
- Scenario compilation into a deterministic plan.
- Durable billing runs and run outbox commands.
- A Stripe gateway using the official Python SDK.
- Test Clock, customer, payment-method, subscription and invoice operations.
- Evidence snapshots and reconciliation logic.
- Explicit sandbox-key validation and live-mode rejection in the Stripe gateway.

The executor is designed to run the compiled billing scenario against a Stripe sandbox and persist observed evidence for comparison with the approved contract.

### Stripe recovery event model

The intended Stripe recovery integration should normalise relevant events such as:

- `invoice.payment_failed`
- `invoice.payment_action_required`
- `invoice.paid`
- `invoice.payment_succeeded`
- `payment_intent.payment_failed`
- `payment_intent.succeeded`
- `customer.subscription.updated`
- `payment_method.attached`

Webhook processing should verify the raw request body, persist a unique provider event identity, acknowledge only after durable acceptance, and process through a retryable worker. Invoice and PaymentIntent events must be correlated to avoid duplicate recovery cases or duplicate financial outcomes.

**Implementation status:** the repository's recovery domain and orchestration are reusable, but the Stripe-native merchant recovery webhook and provider execution path must be verified before describing the full recovery lifecycle as Stripe-native. The existing Stripe Billing Reliability/Test Clock path is a separate capability and must not be presented as a completed merchant recovery adapter.

### Stripe usage-based billing

The recovery monetization path uses a separate usage ledger and outbox. The intended meter configuration is:

| Setting | Value |
|---|---|
| Meter display name | `ARIV Recovered Revenue` |
| Event name | `ariv_recovered_usd` |
| Aggregation | `sum` |
| Customer payload key | `stripe_customer_id` |
| Usage payload key | `value` |
| Usage unit | USD dollars of eligible recovered revenue |

A meter event is expected to include:

```json
{
  "event_name": "ariv_recovered_usd",
  "identifier": "stable-usage-ledger-identity",
  "payload": {
    "stripe_customer_id": "cus_ARIV_BILLING_CUSTOMER",
    "value": "1000.00"
  }
}
```

The identifier must originate from a durable internal usage-ledger identity. Stripe-side deduplication is useful, but the database must also enforce uniqueness and preserve retry state.

**Important customer boundary:**

- The **merchant's Stripe customer** is the merchant's end customer whose subscription payment is being recovered or whose invoice is being reviewed.
- The **ARIV billing customer** is the SaaS business that pays ARIV for the platform.
- Meter events for ARIV's usage-based invoice must reference the ARIV billing customer, not the merchant's end customer.

The current meter demonstration is scoped to USD. Multi-currency billing requires currency-specific meters/prices or a documented, auditable FX conversion policy. Do not sum different currencies as if they were the same unit.

Stripe meter event acceptance is not the same as completed meter aggregation or a finalised invoice. ARIV should expose reporting and reconciliation states separately, for example:

```text
ELIGIBLE → LEDGERED → REPORT_PENDING → REPORTED → RECONCILED
                                  └────→ BILLING_EXCEPTION
```

### Why use Stripe Billing Meters?

For the current MVP, the performance unit is one-dimensional: eligible recovered USD. Stripe Billing Meters provide the usage-reporting and subscription-billing primitive without requiring ARIV to implement its own invoicing system. More complex usage dimensions, enterprise rating, contract commitments or advanced monetisation can be evaluated separately as the product evolves.

---

## 6. Credit discovery and adjustment controls

Credit discovery is a core part of ARIV's revenue-assurance proposition. It addresses the customer side of billing correctness: businesses should collect what is owed, but they should not charge customers incorrectly.

### What ARIV should detect

- A contractual discount or credit absent from an invoice.
- A credit that was applied to the wrong billing period or customer.
- An invoice line that conflicts with the approved price, quantity or contract version.
- A proration amount that does not match the expected plan-change treatment.
- A credit balance that appears inconsistent with the customer's billing history.
- A potential refund or billing adjustment that needs human review.

### Evidence required for a credit finding

A credit candidate should include:

1. Tenant and Stripe account context.
2. Customer, subscription and invoice identifiers.
3. Contract ID and exact contract version.
4. Invoice currency and billing period.
5. Expected amount and observed amount.
6. Relevant invoice line items, discounts and applied credit evidence.
7. Difference calculation and reason code.
8. Confidence/validation state and required approval.
9. Proposed adjustment type and immutable reference to the source invoice.

### Approval and execution policy

A credit recommendation must not automatically become a financial mutation. The intended controlled flow is:

```text
Credit candidate
      ↓
Evidence validation
      ↓
Policy and approval check
      ↓
Operator approval
      ↓
Stripe credit / balance adjustment
      ↓
Provider confirmation
      ↓
Reconciliation and audit record
```

The appropriate Stripe operation depends on invoice state and the commercial meaning of the adjustment. A credit note, customer balance transaction or credit grant is not interchangeable in every billing situation.

<<<<<<< HEAD
**Status boundary:** contract/scenario and invoice-evidence infrastructure exists in the Billing Reliability subsystem. End-to-end automated credit discovery across live merchant invoices and automatic issuance of all adjustment types must be validated separately. Do not describe a suggested credit as an issued Stripe credit unless the provider confirms it.
=======
## Stripe Usage Billing Evidence

The Usage Billing view (`/usage`) follows the outcome billing trail:

```text
Provider-confirmed recovery
  → action attribution checks
  → PostgreSQL usage ledger + durable outbox (same transaction)
  → Stripe Billing Meter Event (ARIV billing customer)
  → accepted / pending aggregation evidence
```

Only positive, provider-referenced, action-attributed USD outcomes with an existing action and the configured ARIV billing customer are eligible. Organic, baseline, unknown, unsupported-currency, and counterfactual incremental-recovery amounts are excluded. Stripe API acceptance is not invoice proof; reporting remains `ACCEPTED` until separate aggregation or invoice evidence is available. The current baseline is labelled **Not experimentally validated**.

This integrates Stripe **monetization**, not Stripe-native recovery execution. The recovery execution path and provider confirmation remain on the existing Razorpay adapter. The demo does not fabricate payment or recovery evidence.

### Run the usage billing view

1. Start PostgreSQL, Redis, and Qdrant, then apply migrations with `python -m alembic upgrade head`.
2. Configure the existing ARIV platform Stripe **test** customer ID as `tenant.config["ariv_billing_customer_id"]`. In the organiser-approved Stripe sandbox, configure one Billing Meter with event name `ariv_recovered_usd`, customer payload key `stripe_customer_id`, value key `value`, and USD pricing. Do not put Stripe credentials in `NEXT_PUBLIC_*` variables.
3. Set `STRIPE_SECRET_KEY` server-side in `.env` and run the read-only `python -m app.services.billing_reliability.stripe_preflight`.
4. Start the API (`python -m uvicorn app.main:app --host 127.0.0.1 --port 8000`), the background worker (`python -m app.worker`), and the frontend (`cd frontend; $env:API_BASE='http://127.0.0.1:8000'; npm run dev`).
5. Open `http://127.0.0.1:3000/usage`. A meter event is queued only by a real provider-confirmed eligible recovery; the usage worker sends it after the outcome/ledger/outbox transaction commits.

The current Stripe preflight verifies the configured sandbox account and Test Clock API. It does not establish meter or invoice evidence. Verify aggregation/invoice inclusion separately in the Stripe sandbox before describing a usage amount as invoiced.

```text
Action Success
      ≠
Payment Success
      ≠
Attributed Recovery
```

This prevents:

- counting payment-link creation as revenue
- counting execution success as payment success
- claiming gross recovery when causality is unknown
- mixing Test-Mode demonstration results into batch benchmark denominators
>>>>>>> f900e16 (feat: complete ARIV Stripe billing and revenue recovery integration)

---

## 7. Commercial model

The following is an **illustrative MVP rate card**, not a production price commitment.

| Component | Illustrative pricing |
|---|---:|
| Monthly platform subscription | `$49 / month` |
| First `$5,000` of eligible recovered revenue | `2%` |
| Next `$20,000` of eligible recovered revenue | `1%` |
| Above `$25,000` | `0%` additional performance fee |
| Maximum performance fee | `$300 / month` |
| Maximum monthly invoice | `$349` |

Examples:

| Eligible recovered revenue | Platform fee | Performance fee | Total |
|---:|---:|---:|---:|
| `$0` | `$49` | `$0` | `$49` |
| `$1,000` | `$49` | `$20` | `$69` |
| `$5,000` | `$49` | `$100` | `$149` |
| `$15,000` | `$49` | `$200` | `$249` |
| `$30,000` | `$49` | `$300` | `$349` |

The meter reports the **eligible recovered revenue amount**, not the fee amount. Stripe's graduated pricing calculates the fee from that usage.

ARIV does not charge a percentage of the face value of a customer credit finding in this MVP. Credit discovery is a trust and billing-assurance capability; charging more when a customer is owed a credit would create the wrong incentive.

### What counts as eligible recovery?

A usage record should only be created when all configured eligibility checks pass. The intended minimum is:

- An authoritative provider-confirmed `RECOVERED` or eligible `PARTIALLY_RECOVERED` outcome.
- A positive recovered amount.
- A valid recovery action identity.
- A provider reference that can be reconciled.
- Explicit `ACTION_ATTRIBUTED` provenance.
- A supported currency and correct ARIV billing-customer mapping.
- No duplicate usage record for the same outcome.

Organic, baseline, unknown, estimated or counterfactual recovery must not be silently converted into billable usage.

**Attribution is not causation.** An action-attributed payment is not automatically proof that ARIV caused an incremental recovery. A production performance contract should define an attribution window, treatment of payments already scheduled by the billing provider, and a controlled baseline/holdout methodology before charging for incremental lift.

---

## 8. Financial integrity and reliability

Financial correctness takes precedence over automation convenience.

### Durable usage reporting

```text
RecoveryOutcome
      │
      ▼
Billability and attribution validation
      │
      ▼
PostgreSQL UsageLedger + UsageOutbox
      │  (same database transaction)
      ▼
Independent usage worker
      │
      ├── claim / lease
      ├── send with stable identifier
      ├── retry ambiguous/transient failure
      └── reconcile provider state
      ▼
Stripe meter event
      │
      ▼
Asynchronous aggregation / invoice evidence
```

Key safeguards:

- Database uniqueness prevents the same recovery outcome from creating multiple billable usage records.
- The usage ledger and outbox are persisted atomically with the eligible outcome transaction.
- No external Stripe API call is made before the database transaction commits.
- Workers use stable identities, bounded retry behaviour and persisted reporting state.
- An ambiguous timeout is not treated as proof that Stripe rejected or accepted the event; reconciliation resolves uncertainty.
- A successful meter-event API response is not presented as proof of a finalised invoice.
- Usage reporting is separate from the recovery execution outbox and the Billing Reliability run outbox.

### Refunds, disputes and reversals

A payment can be refunded or disputed after it was initially recovered. ARIV must preserve the original outcome and record a separate linked adjustment. The adjustment policy must define whether and how prior performance fees are corrected, and must account for Stripe invoice finalisation state and the capabilities of the selected billing primitive.

The MVP must not claim automatic reversal handling unless the adjustment workflow is implemented and verified.

### AI and money movement

```text
AI proposes
   ↓
Economic layer ranks
   ↓
PolicyEngine authorises
   ↓
Tool gateway validates
   ↓
Execution control checks
   ↓
Outbox persists
   ↓
Worker executes
   ↓
Stripe/provider confirms
   ↓
ARIV attributes and reconciles
```

No LLM has direct authority to move money, create customer credits or mark a payment recovered.

---

## 9. Implementation status and evidence boundaries

ARIV includes an existing recovery and decisioning foundation alongside newer Stripe billing work. The status below distinguishes source-level implementation from end-to-end acceptance.

| Capability | Current status / evidence boundary |
|---|---|
| Recovery cases, decisioning, ENR ranking and deterministic policy | Existing application foundation. |
| MCP/tool governance and durable execution primitives | Existing application foundation. |
| Recovery outcomes, attribution and measurement models | Existing application foundation. |
| Versioned billing contracts and scenarios | Implemented in the Billing Reliability subsystem. |
| Durable billing runs and run outbox | Implemented in the Billing Reliability subsystem. |
| Stripe SDK gateway and Test Clock executor | Implemented in source; current sandbox acceptance must be verified with the configured test account. |
| Stripe invoice evidence and reconciliation | Implemented in the Billing Reliability subsystem; verify the exact scenario and evidence before demo claims. |
| Recovery usage ledger and usage outbox | Added in the current development work; confirm migration and test results on the working branch. |
| Stripe Billing Meter Event reporting | Added in the current development work; confirm a real sandbox event and reconciliation state before claiming success. |
| Usage Billing operator view | Current frontend work; confirm production build and live API data before presenting it as complete. |
| Stripe-native merchant recovery webhook and execution adapter | Not established as fully end-to-end in the published branch. Do not claim complete Stripe recovery execution until it is implemented and tested. |
| Credit opportunity detection across live merchant invoices | Product capability and integration target; validate the exact live-invoice path before claiming automated coverage. |
| Automatic credit-note / customer-balance issuance and reversal handling | Not claimed as complete without provider-confirmed integration tests. |
| Incremental recovery lift | Not claimed without a controlled baseline or holdout experiment. |

### Evidence principles

- Sandbox evidence is labelled as sandbox evidence.
- Synthetic fixtures are labelled as synthetic fixtures.
- A scenario run is not a production merchant outcome.
- A successful action is not necessarily a successful payment.
- An action-attributed payment is not automatically incremental lift.
- A suggested credit is not an issued credit.
- An accepted meter event is not necessarily an aggregated or invoiced usage amount.

No production recovery rate, GMV lift or causal performance claim is made by this README.

---

## 10. Operator experience

The Next.js console is designed to expose operational state rather than hide financial decisions behind a chat interface.

| Surface | Purpose |
|---|---|
| Overview / Command Center | High-level recovery and billing operations. |
| Cases | Investigate payment failures and recovery actions. |
| Impact | Review observed recovery and measurement evidence. |
| Billing Reliability / Test Lab | Inspect contracts, scenarios, runs, expected-versus-observed invoice evidence and defects. |
| Credit Discovery | Review potential missing/misapplied credits and their supporting invoice/contract evidence. |
| Usage Billing | Inspect billable eligibility, ledger state, outbox/reporting state and Stripe meter evidence. |
| System Health | Inspect service and dependency health. |
| Settings | Review integration configuration and safe connection status. |

Only display information returned by the authenticated backend. Do not place Stripe secret keys, webhook secrets or signing credentials in browser-side environment variables.

---

## 11. API surface

The repository includes a tenant-authenticated durable billing-run API under `/v1/billing-reliability`.

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/billing-reliability/runs` | Create or idempotently retrieve a durable scenario run using exact scenario/contract version references. |
| `GET` | `/v1/billing-reliability/runs/{run_id}` | Retrieve run state, compiled plan, steps, attempts and outbox details. |
| `GET` | `/v1/billing-reliability/runs/{run_id}/evidence` | Retrieve persisted evidence for a run. |
| `POST` | `/v1/billing-reliability/runs/{run_id}/retry` | Request a controlled retry of an eligible run. |

The run-creation request is server-authoritative: the client supplies scenario and version references, while contract approval, commercial terms and the compiled plan are derived by the backend. Tenant identity is taken from the authenticated request context.

Recovery and usage-meter API routes should be read from the current application router registration rather than inferred from this README. Do not assume an endpoint exists merely because a frontend view has been created for it.

---

## 12. Technology stack

### Backend

- Python
- FastAPI
- SQLAlchemy 2.x async
- PostgreSQL
- Alembic migrations
- Redis
- Qdrant
- MCP / governed tool runtime
- Stripe Python SDK

### Frontend

- Next.js
- React
- TypeScript
- Tailwind CSS
- shadcn/ui components
- TanStack React Query
- Recharts
- Lucide icons

### Platform and engineering

- Docker Compose
- Durable transactional outboxes
- Worker leases and retry handling
- Idempotency and reconciliation
- Optimistic locking and state-machine guards
- HMAC-based tenant authentication
- Evidence snapshots and audit trails
- Deterministic policy enforcement

---

## 13. Run locally

The exact environment requirements depend on the selected deployment profile. Use sandbox credentials only.

### 1. Clone the working branch

```bash
git clone --branch feat/billing-contract-engine https://github.com/praveen0767/ARIV-1.git
cd ARIV-1
```

If the current working implementation is on a different branch, use that branch instead. Do not assume the public branch contains unpushed local changes.

### 2. Configure environment

```bash
cp .env.example .env
```

Configure the required database, Redis, Qdrant and application authentication settings. For Stripe sandbox billing, configure the server-side `STRIPE_SECRET_KEY` with a test-mode secret and the selected `STRIPE_API_VERSION`.

To run the Stripe executor, configure:

```dotenv
BILLING_RELIABILITY_EXECUTOR=stripe
```

The default/local executor must not be confused with a real Stripe sandbox run. Keep secrets in the backend environment; never use a `NEXT_PUBLIC_` variable for a Stripe secret key.

### 3. Start the application

```bash
docker compose up --build -d
```

Check the service names and health in the local Compose configuration before using container-specific commands.

### 4. Run Stripe sandbox preflight

From the backend environment:

```bash
python -m app.services.billing_reliability.stripe_preflight
```

For an explicit create/retrieve/advance permission probe:

```bash
python -m app.services.billing_reliability.stripe_preflight --probe
```

The probe creates a sandbox Test Clock. It must only be run against an approved test account.

### 5. Run the frontend separately, if needed

```bash
cd frontend
npm ci
npm run dev
```

Use the configured local frontend URL and make sure the backend proxy/authentication configuration is correct.

---

## 14. Test and verification

Run focused tests first, then the wider regression suite when the environment permits.

### Billing Reliability and Stripe tests

```bash
python -m pytest \
  tests/test_billing_reliability.py \
  tests/test_billing_runs.py \
  tests/test_stripe_gateway.py \
  tests/test_stripe_executor.py \
  tests/test_stripe_fixtures.py \
  tests/test_stripe_preflight_diagnostics.py -q
```

### Usage-meter tests

If these modules are present in the current working branch:

```bash
python -m pytest \
  tests/test_usage_meter_billing.py \
  tests/test_usage_postgres.py \
  tests/test_usage_stripe_integration.py -q
```

PostgreSQL integration tests may require a running PostgreSQL service or Testcontainers. A skipped integration test is not a passing PostgreSQL verification.

### Frontend checks

```bash
cd frontend
npm run build
```

### Repository checks

```bash
cd ..
git diff --check
git status --short
```

Record the exact pass, fail and skip counts. A test suite that was not run must not be described as passing.

---

## 15. Demo walkthrough

A clear demonstration should show the product as one revenue-assurance lifecycle.

### Part 1 — Recover revenue

1. Open a failed subscription/payment case or clearly labelled sandbox scenario.
2. Show the failure diagnosis and recovery context.
3. Show the proposed action and the deterministic policy decision.
4. Show the execution state and provider evidence.
5. Show the provider-confirmed outcome and attribution, if that path is genuinely wired and verified.

### Part 2 — Find billing discrepancies and credit opportunities

1. Select an approved billing contract and version.
2. Run a billing scenario in the Stripe sandbox using a Test Clock.
3. Inspect the resulting subscription and invoice evidence.
4. Compare expected and observed billing terms.
5. Show any discrepancy or credit candidate with the source line items and calculation.
6. Show the approval state. Do not say a credit was issued unless Stripe confirms the adjustment.

### Part 3 — Bill ARIV for verified outcomes

1. Open the eligible recovery outcome.
2. Show why it passed the billability checks.
3. Show its usage-ledger identity and outbox record.
4. Show the Stripe meter event and its reporting state.
5. Inspect the later aggregation or invoice evidence when available.

The demo must distinguish three different Stripe objects/contexts: the merchant's subscriber, the merchant's invoice, and the ARIV customer's subscription/invoice for ARIV's own service.

---

## 16. Product roadmap

### Immediate product hardening

- Complete and independently verify the Stripe-native merchant recovery webhook and provider adapter.
- Validate usage-ledger transactionality, uniqueness, retry behaviour and tenant isolation.
- Verify the usage-meter event in Stripe sandbox and reconcile aggregation/invoice evidence.
- Complete the live-invoice evidence path for credit discovery.
- Add policy-controlled, auditable credit adjustment execution and reversal handling.

### Measurement integrity

- Define an attribution window and treatment of scheduled retries.
- Distinguish action-attributed recovery from incremental recovery.
- Run controlled holdout experiments to estimate recovery lift above the billing provider's existing recovery baseline.
- Track refunds, disputes and reversals against the original outcome and related usage record.

### Global readiness

- Support currency-aware money types and currency-specific pricing.
- Define an auditable FX policy before converting and aggregating cross-currency recovery amounts.
- Add tenant-specific Stripe account connections and explicit account scoping.
- Expand operational controls, audit export and finance reconciliation.

---

## 17. Design principles

1. **Provider truth over action optimism.** Never call an attempted action a recovered payment.
2. **Evidence before credits.** A credit finding must trace to a contract, invoice and calculation.
3. **Human approval for financial adjustments.** Recommendations do not automatically mutate billing records.
4. **AI is advisory.** Deterministic policy and runtime controls authorise financial actions.
5. **PostgreSQL is authoritative.** Vector memory and caches do not determine financial state.
6. **Durability over best-effort delivery.** Use transactional outboxes, stable identities, retries and reconciliation.
7. **Attribution is not causation.** Incremental lift requires a baseline or controlled experiment.
8. **Currency is part of the value.** Never add amounts from different currencies without an explicit conversion policy.
9. **No silent financial mutation.** Preserve original records and append adjustments with references.
10. **Evidence-based claims.** Separate sandbox, synthetic, offline-modelled and production evidence.

---

## 18. Further reading

- [Stripe Billing](https://docs.stripe.com/billing)
- [Stripe usage-based billing](https://docs.stripe.com/billing/subscriptions/usage-based)
- [Stripe Test Clocks](https://docs.stripe.com/billing/testing/test-clocks)
- [Stripe revenue recovery](https://docs.stripe.com/billing/revenue-recovery)
- [Stripe invoice API](https://docs.stripe.com/api/invoices)
- [Stripe credit notes API](https://docs.stripe.com/api/credit_notes)
- [Stripe customer balance transactions API](https://docs.stripe.com/api/customer_balance_transactions)

---

<div align="center">

## ARIV

**Revenue assurance for subscription businesses.**

**Recover what was unpaid · Find what was misbilled · Credit with evidence · Bill on verified outcomes**

</div>
