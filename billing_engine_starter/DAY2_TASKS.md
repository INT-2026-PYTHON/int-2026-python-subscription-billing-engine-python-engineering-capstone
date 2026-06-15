# Day 2 — Storage: SQLite, Repositories, the Billing Pipeline

> **Goal by end of Day 2:** `BillingCycle.run(some_date)` produces correct, persisted invoices and ledger entries. All tests in `test_repositories.py`, `test_pipeline.py`, and `test_billing_cycle.py` are green.

Today you connect yesterday's pure math to a real SQLite database. You will learn:
- Designing repository classes that hide SQL from business logic
- Writing parameterized SQL queries (NEVER f-string SQL)
- Storing `Money` as TEXT (`"1234.56"`), not REAL
- Storing dates as ISO strings
- Idempotency via UNIQUE constraints
- Building a pure-function invoicing pipeline
- The append-only ledger pattern

---

## Step 1 — Reconnect
Run `pytest -v`. You should still see all of yesterday's tests passing (≈ 60 from Day 1 + 20 money). Today's work will be in:
- `tests/test_repositories.py` (≈ 12 tests)
- `tests/test_pipeline.py` (≈ 6 tests)
- `tests/test_billing_cycle.py` (≈ 8 tests)

## Step 2 — Understand the schema
Open `billing_engine/db/schema.sql` and read it slowly.

For each table, answer for yourself:
- What does it represent in the business?
- What are its foreign keys?
- What CHECK constraints exist? Why?
- What UNIQUE constraints exist? Why?

Pay special attention to:
- `invoices.UNIQUE(subscription_id, period_start)` — this is what makes `BillingCycle.run` idempotent.
- `ledger_entries` — has NO update/delete rules in SQL (we enforce that in Python).
- All monetary columns are `TEXT NOT NULL` — because we store `Decimal.to_storage()` strings, never floats.

## Step 3 — Read the Database helper
Open `billing_engine/db/database.py`. Understand:
- `self.connect()` returns a fresh connection with `foreign_keys=ON` and `row_factory=sqlite3.Row` (so rows behave like dicts).
- `with db.transaction() as conn:` opens a `BEGIN IMMEDIATE` transaction, commits on success, rolls back on exception. Use this whenever you need atomicity across multiple statements.

## Step 4 — Implement repositories

File: `billing_engine/db/repository.py`. There are ten repositories. Implement them in the order below. After each one, run its tests.

#### 4a. `CustomerRepository`

Example for `add`:
```python
def add(self, customer: Customer) -> Customer:
    with self.db.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO customers (name, email, country_code, state_code) "
            "VALUES (?, ?, ?, ?)",
            (customer.name, customer.email, customer.country_code, customer.state_code),
        )
        new_id = cur.lastrowid
    # Return a NEW Customer (the dataclass is frozen)
    return Customer(
        id=new_id, name=customer.name, email=customer.email,
        country_code=customer.country_code, state_code=customer.state_code,
    )
```

Implement `get`, `find_by_email`, `list_all` similarly. Use `SELECT * FROM customers WHERE id = ?` and `cur.fetchone()`. If `row is None`, return `None`. To build a Customer from a row: `Customer(id=row["id"], name=row["name"], ...)`.

Run `pytest tests/test_repositories.py::TestCustomerRepository -v`.

#### 4b. `PlanRepository` + `PlanTierRepository`
- `PlanRepository.add` inserts into `plans` with the enum's `.value` (e.g. `customer.pricing_type.value`).
- `PlanTierRepository.add` stores `unit_price.to_storage()` (the string form).
- `PlanTierRepository.list_for_plan` returns `[(from_units, to_units, Money)]` ordered by `from_units ASC`. Build Money from `(row["unit_price"], plan.currency)` — but list_for_plan doesn't know currency, so pass it in OR look it up. Simplest: pass plan currency in.

Actually let me simplify the contract — change `list_for_plan` to take currency as a parameter:
```python
def list_for_plan(self, plan_id: int, currency: str) -> list[tuple[int, Optional[int], Money]]:
    ...
```

#### 4c. `DiscountRepository`
- `add(code, discount_type, value, currency)` stores those fields.
- `get_by_code(code)` returns a dict like `{"id": ..., "code": ..., "discount_type": ..., "value": ..., "currency": ...}` or `None`.

#### 4d. `SubscriptionRepository` — the biggest one
- `add` stores ISO dates: `subscription.current_period_start.isoformat()`.
- `get_due_for_billing(as_of)`:
  ```sql
  SELECT * FROM subscriptions
  WHERE status = 'ACTIVE'
    AND current_period_end <= ?
  ```
  Parse rows back into `Subscription` dataclasses (use `date.fromisoformat`).
- `update_period(sub_id, new_start, new_end)` updates two columns.
- `update_status(sub_id, new_status, past_due_since=None)` updates status (and past_due_since if given).

#### 4e. `UsageRecordRepository`
- `add` straightforward.
- `sum_for_period`:
  ```sql
  SELECT COALESCE(SUM(quantity), 0) AS qty
  FROM usage_records
  WHERE subscription_id = ? AND metric = ?
    AND recorded_at >= ? AND recorded_at < ?
  ```

#### 4f. `InvoiceRepository` + `InvoiceLineItemRepository`
- `InvoiceRepository.add` writes ALL Money fields as strings (`to_storage`).
- The `UNIQUE(subscription_id, period_start)` will naturally raise `sqlite3.IntegrityError` on duplicate — let it bubble up.
- `count_for_subscription(sub_id)` returns an int (used by FirstMonthFree).
- `mark_paid`, `mark_failed`, `set_pdf_path` are simple UPDATEs.
- Line items store `amount.to_storage()` and `kind.value`.

#### 4g. `LedgerRepository`
- ONLY `add` and `list_for_customer` — `update` and `delete` are already implemented to raise.
- `add` inserts amount + currency + direction value + reason.

#### 4h. `PaymentAttemptRepository`
- Day-3 work, but you can implement now if the test file forces collection. (Tests for it are in `test_dunning.py`, marked Day 3.)

**Checkpoint:** `pytest tests/test_repositories.py -v` → all green.

---

## Step 5 — Build the invoicing pipeline

File: `billing_engine/billing/pipeline.py`

This is a **pure function**. No DB calls. No `datetime.now()`. The whole thing is ~30 lines.

```python
def build_invoice(...) -> Invoice:
    # 1. base charge
    base = strategy.calculate(usage_quantity)

    # 2. discount (zero if none)
    if discount is None:
        discount_amount = Money.zero(base.currency)
    else:
        discount_amount = discount.apply(base, DiscountContext(invoice_count_so_far))

    # 3. apply discount before tax
    taxable = base - discount_amount

    # 4. tax breakdown
    breakdown = tax_calc.apply(taxable, tax_context)

    # 5. total
    total = taxable + breakdown.total

    # Build line items
    line_items = [
        InvoiceLineItem(id=None, invoice_id=None,
                        description=f"{plan.name} ({period_start} to {period_end})",
                        amount=base, kind=LineItemKind.BASE),
    ]
    if discount_amount.is_positive():
        line_items.append(InvoiceLineItem(
            id=None, invoice_id=None, description="Discount",
            amount=-discount_amount, kind=LineItemKind.DISCOUNT,
        ))
    for label, amount in breakdown.components:
        line_items.append(InvoiceLineItem(
            id=None, invoice_id=None, description=label,
            amount=amount, kind=LineItemKind.TAX,
        ))

    return Invoice(
        id=None, subscription_id=subscription.id,
        period_start=period_start, period_end=period_end,
        subtotal=base, discount_total=discount_amount,
        tax_total=breakdown.total, total=total,
        status=InvoiceStatus.DRAFT,
        line_items=line_items,
    )
```

Run `pytest tests/test_pipeline.py -v` → all green.

### Step 6 — Implement `BillingCycle.run` (2.5 hours)

Fi Step 6 — Implement `BillingCycle.run`

This is the most complex method in the project. Take your time.

```python
def run(self, as_of: date) -> BillingResult:
    invoices_created = 0
    invoices_skipped = 0
    trials_activated = 0

    # 1. Promote trials whose trial_end has passed
    for sub in self.subscription_repo.list_all():        # you may need to add this method
        if sub.status == SubscriptionStatus.TRIAL and sub.trial_end and sub.trial_end <= as_of:
            self.subscription_repo.update_status(sub.id, SubscriptionStatus.ACTIVE)
            trials_activated += 1

    # 2. Bill every due ACTIVE subscription
    due = self.subscription_repo.get_due_for_billing(as_of)
    for sub in due:
        plan = self.plan_repo.get(sub.plan_id)
        customer = self.customer_repo.get(sub.customer_id)

        strategy = self.strategy_factory(plan)
        discount = self.discount_factory(sub.discount_id)
        tax_calc, tax_context = self.tax_factory(customer)

        usage = self.usage_repo.sum_for_period(
            sub.id, "default",
            sub.current_period_start, sub.current_period_end,
        )

        invoice_count = self.invoice_repo.count_for_subscription(sub.id)

        invoice = build_invoice(
            subscription=sub, plan=plan, strategy=strategy,
            discount=discount, tax_calc=tax_calc, tax_context=tax_context,
            usage_quantity=usage,
            period_start=sub.current_period_start,
            period_end=sub.current_period_end,
            invoice_count_so_far=invoice_count,
        )

        try:
            saved = self.invoice_repo.add(invoice)        # gets id assigned
            for li in invoice.line_items:
                self.line_item_repo.add(InvoiceLineItem(
                    id=None, invoice_id=saved.id,
                    description=li.description, amount=li.amount, kind=li.kind,
                ))
            # post DEBIT
            self.ledger_repo.add(LedgerEntry(
                id=None, invoice_id=saved.id, customer_id=customer.id,
                amount=invoice.total, direction=LedgerDirection.DEBIT,
                reason=f"Invoice {saved.id}",
            ))
            # advance period
            new_start = sub.current_period_end
            new_end = _next_period_end(new_start, plan.billing_period)
            self.subscription_repo.update_period(sub.id, new_start, new_end)

            invoices_created += 1
        except sqlite3.IntegrityError:
            # Duplicate (subscription_id, period_start) — already billed.
            invoices_skipped += 1

    return BillingResult(invoices_created, invoices_skipped, trials_activated)
```

Helper:
```python
def _next_period_end(start: date, period: BillingPeriod) -> date:
    if period == BillingPeriod.MONTHLY:
        # add one month — be careful at month boundaries
        year = start.year + (start.month // 12)
        month = (start.month % 12) + 1
        return start.replace(year=year, month=month)
    else:   # YEARLY
        return start.replace(year=start.year + 1)
```

**Caveats**:
- You may need to add `SubscriptionRepository.list_all()` for the trial scan.
- The `month` rollover logic above is naive — January 31 + 1 month is undefined. For this project, use start-of-month dates (e.g. period_start=2026-01-01) so the issue doesn't bite you.

Run `pytest tests/test_billing_cycle.py -v` → all green (≈ 8 tests).

---.

---

## End-of-Day Demo
import tempfile, os
from datetime import date
from decimal import Decimal
from billing_engine.db.database import Database
from billing_engine.db.repository import *
from billing_engine.billing.cycle import BillingCycle
from billing_engine.pricing import FlatRate
from billing_engine.discounts import PercentageDiscount
from billing_engine.taxes import GSTCalculator, TaxContext
from billing_engine.money import Money
from billing_engine.models import *

# Setup
db = Database("/tmp/demo.db"); db.init_schema()
cust = CustomerRepository(db).add(Customer(None, "Aarav", "a@x.com", "IN", "MH"))
plan = PlanRepository(db).add(Plan(None, "Pro", PricingType.FLAT, BillingPeriod.MONTHLY, "INR"))
disc_id = DiscountRepository(db).add("HALF", "PERCENT", "0.50")
sub_repo = SubscriptionRepository(db)
sub = sub_repo.add(Subscription(
    None, cust.id, plan.id, SubscriptionStatus.ACTIVE,
    date(2026, 1, 1), date(2026, 2, 1), discount_id=disc_id,
))

cycle = BillingCycle(
    db=db,
    customer_repo=CustomerRepository(db),
    plan_repo=PlanRepository(db),
    subscription_repo=sub_repo,
    usage_repo=UsageRecordRepository(db),
    invoice_repo=InvoiceRepository(db),
    line_item_repo=InvoiceLineItemRepository(db),
    ledger_repo=LedgerRepository(db),
    strategy_factory=lambda p: FlatRate(Money("999", "INR")),
    discount_factory=lambda did: PercentageDiscount(Decimal("0.50")) if did else None,
    tax_factory=lambda c: (
        GSTCalculator(Decimal("0.09"), Decimal("0.09"), Decimal("0.18")),
        TaxContext("IN", "MH", "MH"),
    ),
)

# Bill three months in a row
for month_end in [date(2026, 2, 1), date(2026, 3, 1), date(2026, 4, 1)]:
    print(month_end, cycle.run(month_end))

# Now run idempotency check
print("idempotent:", cycle.run(date(2026, 4, 1)))   # 0 new, 1 skipped

# Inspect the ledger
ledger = LedgerRepository(db).list_for_customer(cust.id)
for entry in ledger:
    print(entry.direction.value, entry.amount, entry.reason)
```

Expected output: 3 invoices created, then 1 skipped, then 3 DEBIT entries totaling ~₹1768.

---

## Done-for-the-day checklist
- [ ] All repository methods implemented
- [ ] `build_invoice` pipeline pure function works
- [ ] `BillingCycle.run` produces invoices, posts ledger DEBITs, advances periods
- [ ] Running `BillingCycle.run` twice on same date does NOT create duplicate invoices
- [ ] Trial subscriptions transition to ACTIVE on `trial_end`
- [ ] `pytest tests/test_repositories.py tests/test_pipeline.py tests/test_billing_cycle.py -v` all green
- [ ] Code committed and pushed

## If you finish early
Start on `PaymentAttemptRepository` and read `test_dunning.py` to understand tomorrow's work.

## If you fall behind
Skip in this order:
1. Skip the trial-promotion logic — assume all subscriptions start ACTIVE.
2. Skip `count_for_subscription` (always pass 0 for invoice_count_so_far — disables FirstMonthFree).
3. Skip idempotency — accept that running twice creates duplicates (don't catch IntegrityError).

A team that ships `BillingCycle.run` for a simple FlatRate + NoTax case with green tests for the **happy path** is in good shape.
