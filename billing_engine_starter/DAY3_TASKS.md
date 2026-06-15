# Day 3 — Payments, Dunning, Proration, and the CLI Demo

> **Goal by end of Day 3:** A scripted end-to-end demo runs through trial → invoice → failed payments → retry → success → mid-cycle upgrade with correct proration. All tests in `test_dunning.py`, `test_proration.py`, and `test_demo_scenario.py` are green.

Today is about WORKFLOWS: a mock payment gateway, a state-machine for retries, the headline **proration** feature, and gluing everything together in a CLI.

**PDF generation is OUT of scope.** Invoices print as plain text. (If you finish very early, see the bonus section at the bottom.)

You will learn:
- Mocking external services (`PaymentGateway`)
- Implementing a finite state machine (`DunningProcess`)
- Date math with proportional credit/charge calculations
- Wrapping multi-step operations in a transaction
- Building a CLI with `argparse`

---

## Step 1 — Reconnect
`pytest -v` should show ~80 passing tests (Day 1 + Day 2). Today's targets:
- `tests/test_dunning.py` (≈ 7 tests)
- `tests/test_proration.py` (≈ 7 tests)
- `tests/test_demo_scenario.py` (≈ 1 big end-to-end)

## Step 2 — Implement `PaymentGateway` mocks

File: `billing_engine/payments/gateway.py`

**`ScriptedGateway`** — used by tests for deterministic results.
```python
class ScriptedGateway(PaymentGateway):
    def __init__(self, results: list[PaymentResult]) -> None:
        self._results = list(results)
        self._index = 0

    def charge(self, invoice: Invoice) -> PaymentResult:
        if self._index >= len(self._results):
            raise IndexError("ScriptedGateway exhausted")
        result = self._results[self._index]
        self._index += 1
        return result
```

**`FakeRandomGateway`** — used by the CLI demo.
```python
import random

class FakeRandomGateway(PaymentGateway):
    REASONS = ["INSUFFICIENT_FUNDS", "CARD_EXPIRED", "BANK_DECLINED"]

    def __init__(self, success_rate: float = 0.7, seed: int | None = None) -> None:
        if not (0.0 <= success_rate <= 1.0):
            raise ValueError(f"success_rate must be in [0,1], got {success_rate}")
        self.success_rate = success_rate
        self._random = random.Random(seed)

    def charge(self, invoice: Invoice) -> PaymentResult:
        if self._random.random() < self.success_rate:
            return PaymentResult(True)
        return PaymentResult(False, self._random.choice(self.REASONS))
```

## Step 3 — Implement `DunningProcess`

File: `billing_engine/billing/dunning.py`

State machine in one method, plus a helper:

```python
def attempt(self, invoice: Invoice, customer_id: int, now: datetime) -> DunningOutcome:
    attempt_no = self.attempt_repo.count_for_invoice(invoice.id) + 1
    result = self.gateway.charge(invoice)

    if result.success:
        # Success path
        self.invoice_repo.mark_paid(invoice.id)
        self.ledger_repo.add(LedgerEntry(
            id=None, invoice_id=invoice.id, customer_id=customer_id,
            amount=invoice.total, direction=LedgerDirection.CREDIT,
            reason=f"Payment for invoice {invoice.id}",
        ))
        self.attempt_repo.add(invoice.id, attempt_no, "SUCCESS", None, None)
        return DunningOutcome(DunningState.SUCCEEDED, attempt_no, None)

    # Failure path
    if attempt_no >= MAX_ATTEMPTS:
        self.invoice_repo.mark_failed(invoice.id)
        # Look up subscription id from invoice
        from billing_engine.models import SubscriptionStatus
        self.subscription_repo.update_status(
            invoice.subscription_id, SubscriptionStatus.PAST_DUE,
            past_due_since=now.date(),
        )
        self.attempt_repo.add(invoice.id, attempt_no, "FAILED", result.failure_reason, None)
        return DunningOutcome(DunningState.FAILED_FINAL, attempt_no, None)
    else:
        delay = RETRY_DELAYS_DAYS[attempt_no]
        next_retry = now + timedelta(days=delay)
        self.attempt_repo.add(invoice.id, attempt_no, "FAILED", result.failure_reason, next_retry)
        return DunningOutcome(DunningState.RETRYING, attempt_no, next_retry)
```

And the helper:
```python
@staticmethod
def should_cancel(past_due_since: date, today: date, grace_days: int = 7) -> bool:
    return (today - past_due_since).days >= grace_days
```

Don't forget to implement `PaymentAttemptRepository.add / list_for_invoice / count_for_invoice` in `db/repository.py` if you didn't yesterday.

Run `pytest tests/test_dunning.py -v` → all green.

---

## Step 4 — Implement `compute_proration`

File: `billing_engine/billing/proration.py`

This is the **headline algorithm** of the whole project. Get it right and you've shipped a billing system better than most companies' v1.

```python
def compute_proration(
    old_plan_price: Money,
    new_plan_price: Money,
    period_start: date,
    period_end: date,
    switch_date: date,
    tax_calc: TaxCalculator,
    tax_context: TaxContext,
) -> ProrationResult:
    if not (period_start <= switch_date <= period_end):
        raise ValueError(f"switch_date {switch_date} outside period [{period_start}, {period_end}]")
    if old_plan_price.currency != new_plan_price.currency:
        raise ValueError("Cannot prorate across currencies")

    total_days = (period_end - period_start).days
    if total_days <= 0:
        raise ValueError("Period must be positive")

    remaining_days = (period_end - switch_date).days
    ratio = Decimal(remaining_days) / Decimal(total_days)

    credit_amount = old_plan_price * ratio
    charge_amount = new_plan_price * ratio

    credit_tax = tax_calc.apply(credit_amount, tax_context).total
    charge_tax = tax_calc.apply(charge_amount, tax_context).total

    return ProrationResult(credit_amount, charge_amount, credit_tax, charge_tax)
```

Run `pytest tests/test_proration.py -v` → all green.

### Step 5 — Wire `upgrade_subscription` (45 min)

Fi Step 5 — Wire `upgrade_subscription`

```python
def upgrade_subscription(self, subscription_id: int, new_plan_id: int, switch_date: date) -> None:
    sub = self.subscription_repo.get(subscription_id)
    old_plan = self.plan_repo.get(sub.plan_id)
    new_plan = self.plan_repo.get(new_plan_id)
    customer = self.customer_repo.get(sub.customer_id)

    # We need a "plan price" — for FLAT plans this is easy; for others, treat the
    # period's typical charge as the price. To keep this simple, require FLAT plans
    # for upgrades in this project. (Real systems handle more.)
    old_strategy = self.strategy_factory(old_plan)
    new_strategy = self.strategy_factory(new_plan)
    old_price = old_strategy.calculate(0)
    new_price = new_strategy.calculate(0)

    tax_calc, tax_context = self.tax_factory(customer)

    result = compute_proration(
        old_price, new_price,
        sub.current_period_start, sub.current_period_end, switch_date,
        tax_calc, tax_context,
    )

    # Build proration invoice
    credit_total = result.credit_amount + result.credit_tax
    charge_total = result.charge_amount + result.charge_tax
    net_total = charge_total - credit_total

    invoice = Invoice(
        id=None, subscription_id=sub.id,
        period_start=switch_date, period_end=sub.current_period_end,
        subtotal=Money.zero(old_price.currency),
        discount_total=Money.zero(old_price.currency),
        tax_total=result.charge_tax - result.credit_tax,
        total=net_total,
        status=InvoiceStatus.ISSUED,
    )

    # One transaction for the whole upgrade
    saved = self.invoice_repo.add(invoice)
    self.line_item_repo.add(InvoiceLineItem(
        id=None, invoice_id=saved.id,
        description=f"Proration credit ({old_plan.name})",
        amount=-credit_total, kind=LineItemKind.PRORATION_CREDIT,
    ))
    self.line_item_repo.add(InvoiceLineItem(
        id=None, invoice_id=saved.id,
        description=f"Proration charge ({new_plan.name})",
        amount=charge_total, kind=LineItemKind.PRORATION_CHARGE,
    ))
    # Net ledger entry
    self.ledger_repo.add(LedgerEntry(
        id=None, invoice_id=saved.id, customer_id=customer.id,
        amount=net_total, direction=LedgerDirection.DEBIT,
        reason=f"Upgrade {old_plan.name} → {new_plan.name}",
    ))
    # Switch plan
    # (You'll need a small new repo method: update_plan(subscription_id, new_plan_id))
```

### Step 6 — Build the CLI (45 min)

Fi Step 6 — Build the CLI

Implement these subcommands:
```
billing init                       # create the DB
billing customer add NAME EMAIL COUNTRY [--state CODE]
billing plan list
billing subscribe CUSTOMER_ID PLAN_ID [--trial-days N] [--discount CODE]
billing bill run [--date YYYY-MM-DD]
billing invoice show INVOICE_ID    # prints invoice as plain text (NOT PDF)
billing upgrade SUBSCRIPTION_ID NEW_PLAN_ID [--date YYYY-MM-DD]
billing demo                       # runs the end-to-end scenario
```

Plain-text invoice format (use this in `invoice show`):
```
================================
       INVOICE INV-{id}
================================
Customer: {name} ({email})
Period:   {period_start} → {period_end}
Status:   {status}
--------------------------------
{kind: BASE / USAGE / ...}
  {description}              {amount}
--------------------------------
Subtotal:                    {subtotal}
Discount:                    {discount_total}
Tax:                         {tax_total}
TOTAL:                       {total}
================================
```

### Step 7 — End-to-end scenario (30 min)

Fi Step 7 — End-to-end scenario()`

This is the showpiece. The test `test_demo_scenario.py::test_full_lifecycle` describes what should happen step by step — read it, then implement `run_demo()` to perform the same actions and print human-readable output.

Run `pytest tests/test_demo_scenario.py -v` → should be green (you may need to unskip it).

---

## End-of-Day Demo

```bash
billing init
billing demo
```

Expected: prints a play-by-play of customer creation, trial, invoices, failed-then-successful payments, mid-cycle upgrade, proration invoice, final ledger. No tracebacks.

```bash
billing invoice show 1
billing invoice show 4
```

Should print formatted text invoices.

---

## Done-for-the-day checklist
- [ ] All `PaymentGateway` implementations work
- [ ] `DunningProcess` correctly handles success / retry / final-failure paths
- [ ] `compute_proration` is correct for day-1, last-day, downgrade, and tax-on-both-legs
- [ ] `upgrade_subscription` creates a proration invoice and switches the plan
- [ ] CLI has all subcommands working
- [ ] `billing demo` runs end-to-end with no errors
- [ ] `pytest --cov=billing_engine` shows ≥ 75% coverage
- [ ] Code committed and pushed

---

## Bonus (only if you finish early — NOT required)

### Bonus 1 — Real PDF invoices with `reportlab`

File: `billing_engine/pdf/renderer.py`

Read [the reportlab user guide](https://www.reportlab.com/docs/reportlab-userguide.pdf) chapters 1–3. Build a "Hello PDF" first in a scratch file. Then implement `InvoiceRenderer.render(invoice, customer, line_items) → Path`:
1. Create the `invoices/` folder if it doesn't exist.
2. Open a `Canvas` with A4 page size.
3. Draw header, customer block, period, line-items table, totals, footer.
4. Save to `invoices/INV-{id}.pdf`.
5. Update `invoice.pdf_path` via `InvoiceRepository.set_pdf_path`.

Add a `--pdf` flag to `billing invoice show` to render instead of print.

### Bonus 2 — Streamlit dashboard

Build a tiny `streamlit_app.py` that shows MRR (monthly recurring revenue), churn rate, and a customer's ledger as a table. Read directly from your SQLite DB.

### Bonus 3 — Webhook emitter

When an invoice becomes PAID or FAILED, POST a JSON payload to a configurable URL. Use `requests`. Useful for integrating with Slack/Discord.

---

## If you fall behind

Skip in this order; do **not** skip the test suite:

1. **Skip proration** — keep only the BillingCycle.run from Day 2. Don't implement `upgrade_subscription` or `compute_proration`. Mark proration tests with `@pytest.mark.skip`.
2. **Skip dunning retries** — make payments single-attempt. If charge fails, mark FAILED immediately.
3. **Skip the CLI** — call your demo function directly from `python -m billing_engine.demo` or from a notebook.

Shipping Day 1 + Day 2 + dunning (no proration, no CLI) with all tests green is a **passing project**.
