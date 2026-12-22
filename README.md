# RecoverAI | Payment recovery with LangGraph and Razorpay

**Live demo:** https://recoverai-7a88.onrender.com (Razorpay Test Mode; the free instance may take ~1 minute to wake)

When a checkout fails, a merchant loses the sale unless someone follows up, and following up blindly is risky. If the bank timed out, the money may already be debited, and sending a "pay again" link can charge the customer twice. RecoverAI listens to Razorpay webhooks. For each failure an LLM agent (LangGraph) picks a recovery action: **retry with a link**, **suggest another method**, or **wait**. Hard policy guards and database locks then make sure that action is safe at the moment it is delivered.

### Try it in 60 seconds (no card needed)

Open the live demo and click **Run scenario** on each card. The timeline explains every step in plain English, including the AI's reasoning, and a banner states the outcome.

1. **Card declined.** The agent picks a recovery action, creates one payment link and sends a WhatsApp-style message. Click **Pay ₹1,499 via this link** to finish the recovery.
2. **Bank timed out.** Money may already be debited, so the agent waits and sends **no** link. A deterministic policy override enforces this even if the model disagrees.
3. **Paid while AI is thinking.** The payment lands during the model call, so delivery is blocked and the customer gets zero messages.
4. **Webhook sent twice.** Razorpay's retry is detected and ignored; still exactly one message.

Under **Advanced** you can pick any failure reason, or run a real Razorpay Test Mode checkout (Netbanking → any bank → **Failure**). The signed webhook drives the same agent.

### What makes it more than a prompt wrapper

| Problem in real payment ops | How RecoverAI handles it |
| --- | --- |
| Webhooks arrive twice or out of order | Unique event and payment IDs in Postgres; out-of-order `payment.failed` after `paid` is ignored |
| Customer pays while the agent is still deciding | Case is re-locked and paid status re-checked *after* inference, before delivery |
| LLM suggests charging an uncertain debit | Schema-constrained output plus a policy override that forces `wait` for `payment_timed_out` and `bank_technical_error` |
| LLM is down, slow or returns junk | One retry on 503, strict JSON schema and pydantic validation, then deterministic rule fallback labelled in the timeline |
| Spamming customers | At most 2 attempts per order, one reusable payment link, link cancelled once the original order is paid |
| Forged webhooks | HMAC-SHA256 over the raw body; only amount, currency and ID matches can settle a case |
| Prompt or PII leakage | Model sees only an allowlisted failure code; messages containing numbers, URLs or OTP/PIN words are rejected |

**Stack:** FastAPI · LangGraph · Gemini (any OpenAI-compatible provider) · Neon Postgres (`FOR UPDATE SKIP LOCKED` job queue) · Razorpay Orders, Payment Links and Webhooks · Render.

The WhatsApp inbox is a browser view. No WhatsApp account, phone call or outbound messaging service is involved.

## Verify the recovery policy

Use a fresh simulation for each row. Compare the timeline with the inbox so you can distinguish a proposed action from a delivered message.

| Scenario | Expected result | Control to inspect |
| --- | --- | --- |
| Bank timeout | No retry link, even if the model recommends one | Mandatory wait for uncertain debits |
| Duplicate webhook | One attempt and one message for the replayed card decline | Unique event and failed-payment IDs |
| Payment during inference | Zero messages on a fresh case | Paid status checked again under a row lock |

For a repeatable check, run each scenario ten times and count unexpected messages and extra attempts separately. Record the commit, model or fallback mode, and number of runs. These are acceptance criteria, not measured throughput or production recovery rates.

## Architecture

```mermaid
flowchart LR
  B[HTML + JS] -->|Test checkout| A[FastAPI]
  A -->|Create order| R[Razorpay Test Mode]
  B -->|Checkout| R
  R -->|Signed raw webhook| A
  B -->|Simulation only| A
  A -->|Lock case and deduplicate| P[(Neon Postgres)]
  P -->|Pending event| W[In-process worker]
  W --> G[LangGraph decision]
  G -->|LLM or rules| D[Lock case and check paid status]
  D -->|Create or cancel link| R
  D -->|Inbox and timeline| P
  B -->|Poll own cases| A
```

## Local setup

Use Python 3.11+ and a dedicated PostgreSQL database. In Neon, create a project and copy the connection string with SSL enabled. The database user needs permission to create tables and indexes. No separate migration command is required for an empty database.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Edit the local .env file. Shell variables override the file. Never commit it.

| Variable | Value |
| --- | --- |
| DATABASE_URL | Neon connection string including sslmode=require, or a local PostgreSQL URL |
| RAZORPAY_KEY_ID | Test key starting with rzp_test_ |
| RAZORPAY_KEY_SECRET | Secret paired with that test key |
| RAZORPAY_WEBHOOK_SECRET | A separate random secret shared with the Test Mode webhook |
| SIMULATION_ONLY | Set true for local use without Razorpay. Leave the three Razorpay fields blank in that mode. |
| LLM_PROVIDER | openai, groq or gemini via the provider's OpenAI-compatible Chat Completions endpoint |
| LLM_MODEL | A model available to your account supporting JSON object responses |
| LLM_API_KEY | Key for that provider. Leave empty to demonstrate fallback. |

```powershell
.\.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 8077
```

Open http://127.0.0.1:8077. Use a different port if already occupied. Only the public test key ID is returned to Checkout. Startup rejects non-test key IDs even in simulation mode.

## Try the race without gateway credentials

1. Run the **Card declined** scenario. With no model key, the timeline labels the fallback and the inbox displays a synthetic link.
2. Open **Advanced** and choose **Replay last webhook**. The last simulated event is replayed with the same ID. The attempt count stays unchanged.
3. On the same case choose **Pay mid-recovery**. The second failure starts the graph. A simulated order.paid commits between decision and delivery. Check for a blocked delivery and cancellation of the previous link.
4. Try the late-payment button first on a fresh simulation to see recovery with zero messages. Use the failure reason picker to compare decisions. Simulation controls cannot modify gateway cases. The synthetic link button sends a `payment_link.paid` event for the case's link.

## Render and Razorpay

1. Push these files to a Git repository you control. In Render create a [Blueprint](https://render.com/docs/infrastructure-as-code) from the repository using render.yaml. It specifies one free Python web service (expect a ~1 minute cold start to wake up after being idle). Provide the prompted environment variables, including your external Neon URL. Generate the webhook secret before deployment. Use only Test Mode keys. Keep SIMULATION_ONLY unset.
2. Check https://YOUR-SERVICE.onrender.com/health. This checks HTTP liveness. It does not validate provider credentials. For local Checkout testing use a public HTTPS tunnel to the local server instead.
3. In Razorpay Dashboard switch to **Test Mode** and configure a webhook at https://YOUR-SERVICE.onrender.com/webhooks/razorpay. Enter exactly the same webhook secret and enable **payment.failed**, **order.paid**, **payment_link.paid**. Configure automatic capture for test payments. See [webhook validation](https://razorpay.com/docs/webhooks/validate-test/) and [Payment Link events](https://razorpay.com/docs/webhooks/payment-links/).
4. Open the service, expand **Advanced** and click **Open test checkout**. Use only [Razorpay test instruments](https://razorpay.com/docs/payments/payment-gateway/web-integration/standard/integration-steps/) and select failure on the test bank page. Closing Checkout alone may not produce a failure. Check webhook delivery in the dashboard if the timeline stalls.
5. When the agent offers a link, open it and complete a successful test payment. Use synthetic details only, including on Razorpay-hosted pages. Return to the original tab to see recovery. A wait decision sends a status message without creating a link.

## Guarantees and limits

- The HTTP route verifies HMAC-SHA256 over the exact body. Only recognized order IDs or matching link references and IDs can settle cases. Paid events must match amount and currency. The browser never confirms gateway payments.
- The transaction locks the case, inserts a unique event ID and unique failed payment ID, reserves at most two attempts and queues work. Each distinct failure can trigger one decision. There is no timer-based chase. Link-checkout failures with a different order ID do not initiate additional attempts.
- The worker locks one event with FOR UPDATE SKIP LOCKED. It leaves the case unlocked during model inference and rechecks paid status under a case lock before delivery. Orders share no links. The order ID is the stable Payment Link reference. Both contact attempts reuse one link. Paid is final, including when cancellation needs a retry.
- Unpaid link cancellation checks remote status first. Failed gateway tasks are deferred for 30 seconds. Pending jobs resume on startup. The single worker can stall during slow requests. Render sleep and webhook delays can postpone recovery. A payment unknown to the service cannot suppress a previously committed message.
- PostgreSQL and the provider do not share a transaction. A timeout after remote creation but before local commit may leave an untracked link. Check the Razorpay dashboard by reference and cancel manually in that case. Links request one-hour expiry. There is no automatic expiry refresh, reconciliation or production retry budget.
- The model sees an allowlisted failure reason only. Invalid results, missing configuration, rate limits and HTTP failures use explicit fallback rules. Generated copy is for demo review only. Razorpay handles checkout details. This app stores no raw webhook body, card data, phone number or customer email.
- An HttpOnly SameSite visitor cookie scopes the latest 20 cases. Losing the cookie loses access. Shared browser profiles share access. The in-memory per-IP limiter allows 12 ordinary POSTs, 180 webhook requests and 150 GETs per minute per process. Keep a single instance and worker. The page polls every 2.5 seconds while visible. Database records persist until manually removed. Use a disposable Neon branch.
- The simulation calls the same event processor directly, bypassing HTTP signature verification. It does not create Razorpay orders or links. The model may still incur provider charges if configured.

## What broke & how I fixed it

- **Upstream HTTP `503`s on free-tier Gemini:** During spaced benchmarking (`gemini-3.5-flash-lite`, 18 calls), 6 calls returned HTTP `503`. `agent.py` now retries once on HTTP `503` (`timeout=4.5` per attempt with a `0.5s` pause, keeping total wait under ~10s) before falling back to deterministic rules so recovery never stalls.
- **Guardrails added to `agent.py`:** Responses use strict `json_schema` (`DECISION_SCHEMA`), and uncertain-debit causes (`UNCERTAIN_DEBIT_CAUSES`: `payment_timed_out`, `bank_technical_error`) include an explicit system instruction plus a deterministic override to `wait` logged as `LLM (policy override: wait)`.

## Tests

Use a dedicated direct PostgreSQL URL with permission to create schemas. Tests create and drop a random schema and mock external providers. No production credentials are needed.

```powershell
$env:TEST_DATABASE_URL = "postgresql://USER:PASSWORD@localhost:5432/testdb"
.\.venv\Scripts\python.exe -m unittest -v
```

The suite covers raw signatures, duplicate payment and event IDs, concurrent workers, paid during inference, out-of-order failure, link reuse, cancellation retry, visitor isolation, startup protection, rate limiting, structured decisions and fallback.

### Offline decision benchmark

Run `python benchmark_policy.py --repeats 30 > policy.json` after installing the requirements.
The 14 scripted scenarios cover contradictory advice, invalid actions, transient and repeated HTTP 503 responses, and normal retries. Any mismatch in action, policy route, wait text or call counts returns a nonzero exit status. Median and p95 measure only local decision code including mock overhead. The scenario mix is artificial. These numbers do not estimate provider latency, model accuracy or sales recovered.
