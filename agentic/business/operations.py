"""Offline business calculations. Quantities are whole units and money is in minor units."""

from datetime import date
from typing import Annotated, Literal, TypeVar

from pydantic import AfterValidator, BaseModel, ConfigDict, Field


def _identifier(value: str) -> str:
    if value.strip() != value or not value or not value.isprintable():
        raise ValueError("Use a nonblank printable identifier without surrounding whitespace")
    return value


def _currency(value: str) -> str:
    if not (value.isascii() and value.isalpha() and value.isupper()):
        raise ValueError("Supply a three-letter uppercase currency code")
    return value


def _calendar_date(value: str) -> str:
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("Use an ISO calendar date (YYYY-MM-DD)")
    return value


Identifier = Annotated[str, Field(strict=True, min_length=1, max_length=48), AfterValidator(_identifier)]
Currency = Annotated[str, Field(strict=True, min_length=3, max_length=3), AfterValidator(_currency)]
CalendarDate = Annotated[str, Field(strict=True, min_length=10, max_length=10), AfterValidator(_calendar_date)]
Count = Annotated[int, Field(strict=True, ge=0, le=1_000_000)]
PositiveCount = Annotated[int, Field(strict=True, ge=1, le=1_000_000)]
Money = Annotated[int, Field(strict=True, ge=0, le=100_000_000)]
BasisPoints = Annotated[int, Field(strict=True, ge=0, le=10_000)]
LeadDays = Annotated[int, Field(strict=True, ge=0, le=366)]
Row = TypeVar("Row")
Rows = Annotated[list[Row], Field(min_length=1, max_length=24)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class InvoiceLine(Record):
    description: Identifier
    quantity: PositiveCount
    unit_price_minor: Money
    discount_bps: BasisPoints = 0
    tax_bps: BasisPoints = 0


def _proportion(amount: int, basis_points: int) -> int:
    """Round a nonnegative amount to the nearest minor unit, with half rounded up."""
    return (amount * basis_points + 5000) // 10_000


def calculate_invoice_totals(currency: Currency, lines: Rows[InvoiceLine]) -> dict:
    """Total one currency's invoice. Round discounts and then supplied tax per line, half up."""
    breakdown = []
    gross = discounts = taxes = 0
    for line in lines:
        subtotal = line.quantity * line.unit_price_minor
        discount = _proportion(subtotal, line.discount_bps)
        net = subtotal - discount
        tax = _proportion(net, line.tax_bps)
        breakdown.append({"description": line.description, "subtotal_minor": subtotal,
                          "discount_minor": discount, "net_minor": net,
                          "tax_minor": tax, "total_minor": net + tax})
        gross += subtotal
        discounts += discount
        taxes += tax
    return {"currency": currency, "lines": breakdown, "subtotal_minor": gross, "discount_minor": discounts,
            "net_minor": gross - discounts, "tax_minor": taxes, "total_minor": gross - discounts + taxes}


class JournalLine(Record):
    account: Identifier
    side: Literal["debit", "credit"]
    amount_minor: Annotated[int, Field(strict=True, ge=1, le=100_000_000)]


def check_journal_balance(currency: Currency, entries: Rows[JournalLine]) -> dict:
    """Check debit/credit equality for one proposed journal, including per-account subtotals."""
    by_account = {}
    totals = {"debit": 0, "credit": 0}
    for entry in entries:
        account = by_account.setdefault(entry.account, {"debit": 0, "credit": 0})
        account[entry.side] += entry.amount_minor
        totals[entry.side] += entry.amount_minor
    difference = totals["debit"] - totals["credit"]
    return {"currency": currency, "debit_minor": totals["debit"], "credit_minor": totals["credit"],
            "debit_minus_credit_minor": difference, "balanced": difference == 0,
            "accounts": [{"account": name, "debit_minor": amounts["debit"], "credit_minor": amounts["credit"]}
                         for name, amounts in sorted(by_account.items())]}


class OpenInvoice(Record):
    invoice_id: Identifier
    due_date: CalendarDate
    balance_minor: Money


def _unique(identifiers) -> None:
    items = list(identifiers)
    if len(items) != len(set(items)):
        raise ValueError("Identifiers in this request must be unique")


def age_receivables(currency: Currency, as_of: CalendarDate, invoices: Rows[OpenInvoice]) -> dict:
    """Bucket the supplied open balances at an explicit date. Due today counts as current."""
    _unique(invoice.invoice_id for invoice in invoices)
    day = date.fromisoformat(as_of)
    totals = dict.fromkeys(("current", "1_30", "31_60", "61_90", "over_90"), 0)
    details = []
    for invoice in invoices:
        days = max(0, (day - date.fromisoformat(invoice.due_date)).days)
        bucket = next((name for limit, name in ((0, "current"), (30, "1_30"), (60, "31_60"), (90, "61_90"))
                       if days <= limit), "over_90")
        totals[bucket] += invoice.balance_minor
        details.append({"invoice_id": invoice.invoice_id, "days_overdue": days,
                        "bucket": bucket, "balance_minor": invoice.balance_minor})
    return {"currency": currency, "as_of": as_of, "buckets_minor": totals,
            "total_minor": sum(totals.values()), "invoices": details}


class PurchaseMatchLine(Record):
    sku: Identifier
    ordered: PositiveCount
    received: Count
    invoiced: Count
    order_unit_price_minor: Money
    invoice_unit_price_minor: Money


def match_purchase_documents(currency: Currency, lines: Rows[PurchaseMatchLine]) -> dict:
    """Compare purchase order, receipt and invoice quantities/prices by SKU at zero tolerance."""
    _unique(line.sku for line in lines)
    checked = []
    for line in lines:
        flags = []
        if line.received > line.ordered:
            flags.append("received_over_order")
        if line.invoiced > line.received:
            flags.append("invoiced_over_receipt")
        if line.invoiced > line.ordered:
            flags.append("invoiced_over_order")
        if line.invoiced and line.invoice_unit_price_minor != line.order_unit_price_minor:
            flags.append("unit_price_difference")
        checked.append({"sku": line.sku, "exceptions": flags, "outstanding_receipt": max(0, line.ordered - line.received),
                        "received_not_invoiced": max(0, line.received - line.invoiced),
                        "invoice_price_variance_minor": line.invoiced * (line.invoice_unit_price_minor -
                                                                         line.order_unit_price_minor)})
    return {"currency": currency, "lines": checked,
            "has_exceptions": any(item["exceptions"] for item in checked)}


def _round_to_pack(quantity: int, pack: int) -> int:
    return (quantity + pack - 1) // pack * pack


class SupplierOffer(Record):
    supplier: Identifier
    unit_price_minor: Money
    freight_minor: Money
    minimum_units: PositiveCount = 1
    pack_size: PositiveCount = 1


def compare_supplier_offers(currency: Currency, required_units: PositiveCount, offers: Rows[SupplierOffer]) -> dict:
    """Rank comparable offers by payable cost including pack sizes, minimum orders and fixed freight."""
    _unique(offer.supplier for offer in offers)
    ranking = []
    for offer in offers:
        quantity = _round_to_pack(max(required_units, offer.minimum_units), offer.pack_size)
        total = quantity * offer.unit_price_minor + offer.freight_minor
        ranking.append({"supplier": offer.supplier, "order_units": quantity, "extra_units": quantity - required_units,
                        "total_minor": total})
    ranking.sort(key=lambda item: (item["total_minor"], item["extra_units"], item["supplier"]))
    return {"currency": currency, "required_units": required_units, "offers": ranking}


def plan_stock_reorder(sku: Identifier, on_hand: Count, reserved: Count, incoming: Count,
                       daily_demand: Count, lead_days: LeadDays, safety_stock: Count, pack_size: PositiveCount) -> dict:
    """Plan replenishment to cover lead-time demand plus safety stock. Incoming counts by the horizon."""
    position = on_hand - reserved + incoming
    target = daily_demand * lead_days + safety_stock
    shortage = max(0, target - position)
    quantity = _round_to_pack(shortage, pack_size)
    return {"sku": sku, "inventory_position": position, "target_stock": target,
            "shortfall": shortage, "order_quantity": quantity, "packs": quantity // pack_size}


class CustomerOrder(Record):
    order_id: Identifier
    due_date: CalendarDate
    requested_units: PositiveCount


def allocate_order_stock(sku: Identifier, available_units: Count, orders: Rows[CustomerOrder]) -> dict:
    """Allocate one SKU's available stock by earliest due date, breaking ties by order ID."""
    _unique(order.order_id for order in orders)
    remaining = available_units
    allocations = []
    for order in sorted(orders, key=lambda item: (item.due_date, item.order_id)):
        allocated = min(remaining, order.requested_units)
        remaining -= allocated
        allocations.append({"order_id": order.order_id, "due_date": order.due_date,
                            "allocated_units": allocated, "backorder_units": order.requested_units - allocated})
    return {"sku": sku, "allocations": allocations, "available_after": remaining}


class Component(Record):
    sku: Identifier
    units_per_parent: PositiveCount
    available: Count
    incoming: Count = 0
    pack_size: PositiveCount = 1


def plan_material_requirements(parent_sku: Identifier, planned_units: PositiveCount,
                               components: Rows[Component]) -> dict:
    """Explode one BOM level into gross requirements, net shortages and whole-pack order quantities."""
    _unique(item.sku for item in components)
    requirements = []
    for item in components:
        if item.sku == parent_sku:
            raise ValueError("A component cannot be its own parent")
        gross = item.units_per_parent * planned_units
        net = max(0, gross - item.available - item.incoming)
        requirements.append({"sku": item.sku, "gross_units": gross, "short_units": net,
                             "order_units": _round_to_pack(net, item.pack_size)})
    return {"parent_sku": parent_sku, "planned_units": planned_units, "components": requirements}


class Opportunity(Record):
    deal_id: Identifier
    stage: Identifier
    amount_minor: Money
    probability_bps: BasisPoints


def forecast_sales_pipeline(currency: Currency, opportunities: Rows[Opportunity]) -> dict:
    """Summarize open opportunities by stage using supplied probabilities and half-up rounding per deal."""
    _unique(deal.deal_id for deal in opportunities)
    stages = {}
    for deal in opportunities:
        stage = stages.setdefault(deal.stage, {"deals": 0, "gross_minor": 0, "weighted_minor": 0})
        stage["deals"] += 1
        stage["gross_minor"] += deal.amount_minor
        stage["weighted_minor"] += _proportion(deal.amount_minor, deal.probability_bps)
    return {"currency": currency, "stages": [{"stage": stage, **values} for stage, values in sorted(stages.items())],
            "gross_minor": sum(v["gross_minor"] for v in stages.values()),
            "weighted_minor": sum(v["weighted_minor"] for v in stages.values())}


TOOLS = (
    ("accounting", calculate_invoice_totals, {"currency": "USD", "lines": [
        {"description": "Desk mat", "quantity": 3, "unit_price_minor": 2500, "discount_bps": 1000, "tax_bps": 500}]}),
    ("accounting", check_journal_balance, {"currency": "TWD", "entries": [
        {"account": "Cash", "side": "debit", "amount_minor": 2400},
        {"account": "Sales", "side": "credit", "amount_minor": 2400}]}),
    ("accounting", age_receivables, {"currency": "EUR", "as_of": "2026-12-01", "invoices": [
        {"invoice_id": "INV-18", "due_date": "2026-10-31", "balance_minor": 12000}]}),
    ("procurement", match_purchase_documents, {"currency": "USD", "lines": [
        {"sku": "MAT-1", "ordered": 12, "received": 10, "invoiced": 11,
         "order_unit_price_minor": 300, "invoice_unit_price_minor": 310}]}),
    ("procurement", compare_supplier_offers, {"currency": "USD", "required_units": 12, "offers": [
        {"supplier": "North", "unit_price_minor": 500, "freight_minor": 0, "pack_size": 6},
        {"supplier": "West", "unit_price_minor": 460, "freight_minor": 250, "pack_size": 10}]}),
    ("warehouse", plan_stock_reorder, {"sku": "A1", "on_hand": 12, "reserved": 2, "incoming": 0,
                                       "daily_demand": 3, "lead_days": 5, "safety_stock": 2, "pack_size": 4}),
    ("logistics", allocate_order_stock, {"sku": "A1", "available_units": 10, "orders": [
        {"order_id": "SO-2", "due_date": "2026-12-04", "requested_units": 7},
        {"order_id": "SO-1", "due_date": "2026-12-03", "requested_units": 6}]}),
    ("erp", plan_material_requirements, {"parent_sku": "KIT", "planned_units": 10, "components": [
        {"sku": "BOLT", "units_per_parent": 4, "available": 12, "incoming": 0, "pack_size": 10}]}),
    ("sales", forecast_sales_pipeline, {"currency": "USD", "opportunities": [
        {"deal_id": "D7", "stage": "Proposal", "amount_minor": 200000, "probability_bps": 6500}]}),
)
