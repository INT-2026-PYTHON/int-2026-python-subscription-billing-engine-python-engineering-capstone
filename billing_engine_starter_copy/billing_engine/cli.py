"""
CLI entrypoint — SOLUTION.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import sys
import tempfile
from datetime import date, datetime

from billing_engine.db.database import Database
from billing_engine.models import Invoice


def format_invoice_text(invoice: Invoice, customer_name: str, plan_name: str) -> str:
    """Render an invoice as a plain-text receipt. Pure function."""
    sep = "=" * 60
    thin = "-" * 60
    lines = [
        sep,
        f"  INVOICE #{invoice.id}",
        sep,
        f"  Customer: {customer_name}",
        f"  Plan:     {plan_name}",
        f"  Period:   {invoice.period_start} to {invoice.period_end}",
        thin,
    ]
    for li in invoice.line_items:
        lines.append(f"  {li.description:<46} {li.amount}")
    lines += [
        thin,
        f"  {'TOTAL':<46} {invoice.total}",
        f"  Status: {invoice.status.value}",
        sep,
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="billing", description="Subscription Billing CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="initialize the database")
    sub.add_parser("demo", help="run the demo scenario")

    args = parser.parse_args(argv)

    db_path = "billing.db"
    if args.cmd == "init":
        db = Database(db_path)
        db.init_schema()
        print("Database initialised.")
        return 0
    if args.cmd == "demo":
        return run_demo()
    print(f"Unknown command: {args.cmd}", file=sys.stderr)
    return 2


def run_demo() -> int:
    """Scripted end-to-end scenario."""
    from decimal import Decimal

    from billing_engine.billing.cycle import BillingCycle
    from billing_engine.billing.dunning import DunningProcess
    from billing_engine.db.repository import (
        CustomerRepository, PlanRepository, SubscriptionRepository,
        UsageRecordRepository, InvoiceRepository, InvoiceLineItemRepository,
        LedgerRepository, PaymentAttemptRepository,
    )
    from billing_engine.models import (
        Customer, Plan, PricingType, BillingPeriod, Subscription, SubscriptionStatus,
        LedgerDirection,
    )
    from billing_engine.money import Money
    from billing_engine.payments.gateway import ScriptedGateway, PaymentResult
    from tests.conftest import make_flat_strategy_factory, make_discount_factory, make_no_tax_factory

    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db = Database(path)
    db.init_schema()

    customers = CustomerRepository(db)
    plans = PlanRepository(db)
    subscriptions = SubscriptionRepository(db)
    usage = UsageRecordRepository(db)
    invoices = InvoiceRepository(db)
    line_items = InvoiceLineItemRepository(db)
    ledger = LedgerRepository(db)
    attempts = PaymentAttemptRepository(db)

    cust = customers.add(Customer(None, "Alice", "alice@demo.com", "AE"))
    plan = plans.add(Plan(None, "Pro", PricingType.FLAT, BillingPeriod.MONTHLY, "INR"))
    sub = subscriptions.add(Subscription(
        None, cust.id, plan.id, SubscriptionStatus.ACTIVE,
        date(2026, 1, 1), date(2026, 2, 1),
    ))
    print(f"[demo] Created customer {cust.name!r} on plan {plan.name!r}")

    cycle = BillingCycle(
        db=db,
        customer_repo=customers,
        plan_repo=plans,
        subscription_repo=subscriptions,
        usage_repo=usage,
        invoice_repo=invoices,
        line_item_repo=line_items,
        ledger_repo=ledger,
        strategy_factory=make_flat_strategy_factory({"Pro": Money("1000", "INR")}),
        discount_factory=make_discount_factory({}),
        tax_factory=make_no_tax_factory(),
    )
    result = cycle.run(as_of=date(2026, 2, 1))
    print(f"[demo] Billing: {result.invoices_created} created, {result.invoices_skipped_duplicate} skipped")

    with db.connect() as conn:
        row = conn.execute("SELECT * FROM invoices WHERE subscription_id=?", (sub.id,)).fetchone()
    invoice = invoices.get(row["id"])
    print(f"[demo] Invoice #{invoice.id} — {invoice.total} — {invoice.status.value}")
    print(format_invoice_text(invoice, cust.name, plan.name))

    dunning = DunningProcess(
        gateway=ScriptedGateway([PaymentResult(True)]),
        invoice_repo=invoices,
        ledger_repo=ledger,
        subscription_repo=subscriptions,
        attempt_repo=attempts,
    )
    outcome = dunning.attempt(invoice, cust.id, datetime(2026, 2, 1, 10, 0))
    print(f"[demo] Payment: {outcome.state.value} (attempt {outcome.attempt_no})")

    entries = ledger.list_for_customer(cust.id)
    net = sum(
        (e.amount.amount if e.direction == LedgerDirection.DEBIT else -e.amount.amount)
        for e in entries
    )
    print(f"[demo] Ledger: {len(entries)} entries | net balance: {net}")
    print("[demo] Complete.")

    pathlib.Path(path).unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
