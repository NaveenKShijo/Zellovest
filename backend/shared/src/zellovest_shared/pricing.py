"""Deterministic commercial arithmetic shared by MCP-1 and the AP-audit worker.

Every function here uses :class:`decimal.Decimal`; floats never participate in
financial math. Keeping the implementation in ``shared`` guarantees the agent's
invoice comparison and the asynchronous reconciliation engine cannot diverge.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping, Sequence

PRICE_TOLERANCE = Decimal("0.01")
RECOVERABLE_RULE_VALUES = frozenset(
    {"price", "discount", "tax", "freight", "line_amount", "subtotal", "invoice_total"}
)

_NET_DAYS = re.compile(r"\bnet\s+(\d{1,3})\b", re.IGNORECASE)
_PERCENT_RATE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_FREIGHT_LINE_KEYWORDS = (
    "freight",
    "shipping",
    "delivery",
    "postage",
    "carrier",
    "handling fee",
    "transportation",
)
_FREIGHT_INCLUDED_TERMS = (
    "fob destination",
    "included",
    "prepaid",
    "free shipping",
    "zero",
    "exempt",
    "no charge",
)
_FREIGHT_BUYER_PAID_TERMS = (
    "fob origin",
    "freight collect",
    "buyer pays freight",
    "buyer is responsible for freight",
    "shipping charged separately",
    "freight billed separately",
    "ex works",
)


def to_decimal(value: Any) -> Decimal:
    """Convert a database or wire numeric value to Decimal without float math."""
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value if value not in (None, "") else 0))


def optional_decimal(value: Any) -> Decimal | None:
    """Return a Decimal for a present value, or None when absent/invalid."""
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def monetary_recoverable_exposure(findings: Iterable[tuple[Any, Any]]) -> Decimal:
    """Return net positive cash exposure from supported monetary findings.

    Findings are signed components in the invoice amount reconciliation
    chain. Summing them before clamping prevents an internal subtotal/header
    inconsistency from being counted as cash recovery when the invoice total
    itself nets the discrepancy out.
    """
    net_amount = Decimal("0")
    for rule, amount in findings:
        rule_value = getattr(rule, "value", rule)
        if rule_value in RECOVERABLE_RULE_VALUES and amount is not None:
            net_amount += to_decimal(amount)
    return max(Decimal("0"), net_amount).quantize(Decimal("0.01"))


def normalize_text(value: str | None) -> str:
    """Normalize identifiers and descriptions for exact matching."""
    return " ".join((value or "").split()).casefold()


def is_freight_line(description: str | None, product_code: str | None = None) -> bool:
    """Return whether an invoice line describes a freight or delivery charge."""
    normalized = f"{normalize_text(description)} {normalize_text(product_code)}"
    return any(keyword in normalized for keyword in _FREIGHT_LINE_KEYWORDS)


def evaluate_freight_terms(terms: Sequence[str | None], billed_amount: Any) -> dict[str, Any]:
    """Evaluate a billed freight line using only effective agreement language.

    Conflicting or unrecognized clauses require review instead of silently
    passing the surcharge. A positive surcharge fails only when the effective
    terms clearly include freight in the contracted price.
    """
    normalized_terms = [normalize_text(value) for value in terms if normalize_text(value)]
    if not normalized_terms:
        return {"status": "requires_review", "expected_amount": "0.00"}
    classes: set[str] = set()
    for value in normalized_terms:
        included = any(keyword in value for keyword in _FREIGHT_INCLUDED_TERMS)
        buyer_paid = any(keyword in value for keyword in _FREIGHT_BUYER_PAID_TERMS)
        if included == buyer_paid:
            return {"status": "requires_review", "expected_amount": "0.00"}
        classes.add("included" if included else "buyer_paid")
    if len(classes) != 1:
        return {"status": "requires_review", "expected_amount": "0.00"}
    amount = to_decimal(billed_amount).quantize(Decimal("0.01"))
    if "included" in classes and amount > PRICE_TOLERANCE:
        return {
            "status": "failed",
            "expected_amount": "0.00",
            "billed_amount": str(amount),
            "variance_amount": str(amount),
        }
    return {"status": "passed", "expected_amount": "0.00"}


def compare_unit_price(
    contract_price: Decimal,
    invoice_price: Decimal,
    *,
    tolerance: Decimal = PRICE_TOLERANCE,
) -> dict[str, Any]:
    """Return deterministic unit-price variance values for one invoice line.

    Args:
        contract_price: Effective contract unit price.
        invoice_price: Billed unit price.
        tolerance: Absolute difference treated as compliant.

    Returns:
        Dictionary with both prices, variance percentage (None when the
        contract price is zero), absolute variance, and an exception flag.
    """
    variance_amount = invoice_price - contract_price
    variance_pct: float | None
    if contract_price == 0:
        variance_pct = None
    else:
        variance_pct = float((variance_amount / contract_price) * Decimal("100"))
    return {
        "contract_price": str(contract_price),
        "invoice_price": str(invoice_price),
        "variance_amount": str(variance_amount),
        "variance_pct": variance_pct,
        "exception": abs(variance_amount) > tolerance,
    }


def compute_escalated_price(
    base_price: Decimal,
    escalation_pct: Decimal | None,
    start_date: date,
    invoice_date: date,
) -> Decimal:
    """Calculate the escalation-cap ceiling using exact Decimal math.

    Args:
        base_price: Contract base unit price.
        escalation_pct: Maximum annual escalation percentage (e.g. ``5`` = 5%).
        start_date: Effective contract/term start.
        invoice_date: Invoice date.

    Returns:
        Base price compounded once per elapsed calendar-year anniversary,
        rounded to cents. A February 29 start uses February 28 in non-leap years.
    """
    if not escalation_pct or escalation_pct <= Decimal("0"):
        return base_price
    years_elapsed = calendar_anniversaries_elapsed(start_date, invoice_date)
    if years_elapsed == 0:
        return base_price
    multiplier = (Decimal("1") + (escalation_pct / Decimal("100"))) ** years_elapsed
    return (base_price * multiplier).quantize(Decimal("0.01"))


def calendar_anniversaries_elapsed(start_date: date, invoice_date: date) -> int:
    """Count completed calendar-year anniversaries between two dates."""
    years = max(0, invoice_date.year - start_date.year)
    try:
        anniversary = start_date.replace(year=start_date.year + years)
    except ValueError:
        # A February 29 contract anniversary falls on February 28 in a
        # non-leap year, matching common commercial anniversary practice.
        anniversary = start_date.replace(year=start_date.year + years, day=28)
    if invoice_date < anniversary:
        years -= 1
    return max(0, years)


def term_effective_on(
    term: Any,
    invoice_date: date,
    *,
    version: Any | None = None,
    contract: Any | None = None,
) -> bool:
    """Check the term, version, and agreement header date boundaries together."""
    starts = [getattr(term, "effective_from", None)]
    ends = [getattr(term, "effective_to", None)]
    if version is not None:
        starts.append(getattr(version, "effective_from", None))
        version_start = getattr(version, "contract_start_date", None)
        if version_start is None and contract is not None:
            version_start = getattr(contract, "start_date", None)
        starts.append(version_start)
        ends.extend(
            [getattr(version, "effective_to", None)]
        )
        version_end = getattr(version, "contract_end_date", None)
        if version_end is None and contract is not None:
            version_end = getattr(contract, "end_date", None)
        ends.append(version_end)
    elif contract is not None:
        starts.append(getattr(contract, "start_date", None))
        ends.append(getattr(contract, "end_date", None))
    starts = [value for value in starts if value is not None]
    ends = [value for value in ends if value is not None]
    return (not starts or max(starts) <= invoice_date) and (not ends or min(ends) >= invoice_date)


def _term_value(term: Any, name: str, default: Any = None) -> Any:
    """Read a commercial term from either an ORM row or a mapping."""
    if isinstance(term, Mapping):
        return term.get(name, default)
    return getattr(term, name, default)


def evaluate_invoice_line(
    *,
    quantity: Any,
    billed_unit_price: Any,
    billed_line_total: Any,
    term: Any,
    invoice_date: date,
    contract_start_date: date | None = None,
) -> dict[str, Any]:
    """Evaluate line price, escalation cap, discount, quantity, and arithmetic.

    Escalation percentages are authorization ceilings by default. An optional
    ``escalation_mode='fixed'`` term requires the escalated amount exactly.
    Line arithmetic always checks the invoice's own quantity and billed price,
    independently of contractual price and quantity checks.
    """
    quantity_value = to_decimal(quantity)
    billed_price = to_decimal(billed_unit_price)
    billed_total = to_decimal(billed_line_total)
    base_price = to_decimal(_term_value(term, "unit_price", 0))
    discount_pct = optional_decimal(_term_value(term, "discount_pct")) or Decimal("0")
    escalation_pct = optional_decimal(_term_value(term, "escalation_pct"))
    start_date = contract_start_date or _term_value(term, "effective_from") or invoice_date
    escalated_list_price = compute_escalated_price(
        base_price, escalation_pct, start_date, invoice_date
    )
    expected_price = (base_price * (Decimal("100") - discount_pct) / Decimal("100")).quantize(
        Decimal("0.01")
    )
    authorized_price = (
        (escalated_list_price * (Decimal("100") - discount_pct) / Decimal("100")).quantize(
            Decimal("0.01")
        )
        if escalation_pct and escalation_pct > 0
        else expected_price
    )
    escalation_mode = str(_term_value(term, "escalation_mode", "cap") or "cap").casefold()
    if escalation_pct and escalation_pct > 0 and escalation_mode != "fixed":
        price_exception = billed_price > authorized_price + PRICE_TOLERANCE
    else:
        price_exception = abs(billed_price - authorized_price) > PRICE_TOLERANCE

    variance_pct = (
        float((billed_price - authorized_price) / authorized_price * Decimal("100"))
        if authorized_price
        else None
    )
    quantity_within_bounds = within_quantity(
        _term_value(term, "qty_min"), _term_value(term, "qty_max"), quantity_value
    )
    calculated_line_total = (quantity_value * billed_price).quantize(Decimal("0.01"))
    line_total_variance = (billed_total - calculated_line_total).quantize(Decimal("0.01"))
    discount_omitted = (
        discount_pct > 0
        and abs(billed_price - escalated_list_price) <= PRICE_TOLERANCE
        and abs(billed_price - authorized_price) > PRICE_TOLERANCE
    )
    return {
        "base_price": str(base_price),
        "expected_unit_price": str(expected_price),
        "authorized_unit_price": str(authorized_price),
        "escalated_list_price": str(escalated_list_price),
        "escalation_mode": escalation_mode,
        "discount_pct": str(discount_pct),
        "quantity_within_bounds": quantity_within_bounds,
        "price_exception": price_exception,
        "discount_omitted": discount_omitted,
        # Use the authorized amount so an allowed escalation is not reported as
        # recoverable exposure against the original base price.
        "variance_amount": str((billed_price - authorized_price) * quantity_value),
        "variance_pct": variance_pct,
        "calculated_line_total": str(calculated_line_total),
        "line_total_variance": str(line_total_variance),
        "line_total_exception": abs(line_total_variance) > PRICE_TOLERANCE,
    }


def invoice_amount_reconciliation(
    *,
    lines: Sequence[Any],
    subtotal: Any,
    tax_amount: Any,
    total_amount: Any,
    adjustments: Any = None,
) -> dict[str, Any]:
    """Compare line math, subtotal, and total using cents-rounded components.

    Structured adjustments may be a scalar net amount, a mapping containing
    ``amount``, or a list of mappings. Credits and discounts should be negative
    amounts; named discount/credit adjustments are normalized to negative.
    Unknown prose is not used in financial arithmetic.
    """
    line_total_sum = sum(
        (to_decimal(getattr(line, "total", 0)).quantize(Decimal("0.01")) for line in lines),
        Decimal("0"),
    ).quantize(Decimal("0.01"))
    billed_subtotal = to_decimal(subtotal).quantize(Decimal("0.01"))
    billed_tax = to_decimal(tax_amount).quantize(Decimal("0.01"))
    billed_total = to_decimal(total_amount).quantize(Decimal("0.01"))
    adjustment_items = adjustments if isinstance(adjustments, list) else [adjustments]
    adjustment_total = Decimal("0")
    for adjustment in adjustment_items:
        if adjustment in (None, ""):
            continue
        if isinstance(adjustment, Mapping):
            amount = optional_decimal(adjustment.get("amount"))
            label = normalize_text(str(adjustment.get("type") or adjustment.get("description") or ""))
            if amount is None:
                continue
            if any(word in label for word in ("discount", "credit", "rebate")):
                amount = -abs(amount)
        else:
            amount = optional_decimal(adjustment)
        if amount is not None:
            adjustment_total += amount
    adjustment_total = adjustment_total.quantize(Decimal("0.01"))
    expected_total = (billed_subtotal + billed_tax + adjustment_total).quantize(Decimal("0.01"))
    return {
        "line_total_sum": str(line_total_sum),
        "billed_subtotal": str(billed_subtotal),
        "subtotal_variance": str((billed_subtotal - line_total_sum).quantize(Decimal("0.01"))),
        "billed_tax": str(billed_tax),
        "adjustment_total": str(adjustment_total),
        "expected_total": str(expected_total),
        "billed_total": str(billed_total),
        "invoice_total_variance": str((billed_total - expected_total).quantize(Decimal("0.01"))),
        "subtotal_exception": abs(billed_subtotal - line_total_sum) > PRICE_TOLERANCE,
        "invoice_total_exception": abs(billed_total - expected_total) > PRICE_TOLERANCE,
    }


def invoice_adjustments_from_metadata(metadata: Mapping[str, Any] | None) -> Any:
    """Normalize recorded invoice adjustments for the header amount evaluator."""
    values = metadata or {}
    if "adjustments" in values:
        return values["adjustments"]
    entries: list[dict[str, Any]] = []
    if values.get("adjustment_amount") is not None:
        entries.append({"amount": values["adjustment_amount"], "type": "adjustment"})
    for name in ("discount_amount", "credit_amount"):
        if values.get(name) is not None:
            entries.append({"amount": values[name], "type": name})
    return entries


def within_quantity(minimum: Any, maximum: Any, quantity: Decimal) -> bool:
    """Return True when quantity is inside the optional tier bounds."""
    lower = optional_decimal(minimum)
    upper = optional_decimal(maximum)
    return (lower is None or quantity >= lower) and (upper is None or quantity <= upper)


def payment_term_days(value: str | None) -> int | None:
    """Extract a simple Net-N payment period from contract text."""
    match = _NET_DAYS.search(value or "")
    return int(match.group(1)) if match else None


def tax_rate(value: str | None) -> Decimal | None:
    """Parse an explicit tax percentage or recognized exempt rule as a fraction."""
    normalized = normalize_text(value).replace("-", " ")
    if "exempt" in normalized or "zero rated" in normalized or "tax free" in normalized:
        return Decimal("0")
    matches = _PERCENT_RATE.findall(value or "")
    if len(matches) != 1:
        return None
    rate = Decimal(matches[0]) / Decimal("100")
    return rate if Decimal("0") <= rate <= Decimal("1") else None


def severity_for_variance(variance_pct: float | None) -> str:
    """Classify a variance magnitude as high, medium, or low severity."""
    magnitude = abs(variance_pct or 0)
    if magnitude >= 10:
        return "high"
    if magnitude >= 2:
        return "medium"
    return "low"
