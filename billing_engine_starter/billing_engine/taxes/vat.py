"""
VATCalculator — single-rate VAT (e.g. 19% in Germany).
"""

from decimal import Decimal

from billing_engine.money import Money
from billing_engine.taxes.base import TaxCalculator, TaxContext, TaxBreakdown


class VATCalculator(TaxCalculator):
    
    def __init__(self, rate: Decimal) -> None:
        if isinstance(rate, float):
            raise TypeError("rate must be provided as Decimal")
        if rate < Decimal("0") or rate > Decimal("1"):
            raise ValueError("rate must lie between 0 and 1")
        self._rate = rate


    def apply(self, taxable: Money, context: TaxContext) -> TaxBreakdown:
        tax_amount = taxable * self._rate
        description = f"VAT {self._rate * 100}%"
        return TaxBreakdown(
            components=[(description, tax_amount)],
            total=tax_amount
        )
