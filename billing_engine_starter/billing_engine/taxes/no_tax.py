"""
NoTax — for jurisdictions where you don't charge tax (or the customer is tax-exempt).
"""

from billing_engine.money import Money
from billing_engine.taxes.base import TaxCalculator, TaxContext, TaxBreakdown


class NoTax(TaxCalculator):
   
    def apply(self, taxable: Money, context: TaxContext) -> TaxBreakdown:
        zero_tax = Money.zero(taxable.currency)
        return TaxBreakdown(
            components=[],
            total=zero_tax
        )