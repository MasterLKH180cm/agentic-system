"""Business rules for stateless, self-contained office calculations over JSON inputs."""

from copy import deepcopy

import pytest
from pydantic import ValidationError, validate_call

from agentic import business_operations as ops


pytestmark = pytest.mark.unit


def invoke(fn, **arguments):
    # Mirror the conversion of JSON tool parameters to the annotated Python types.
    return validate_call(fn)(**arguments)


def test_invoice_rounding_applies_to_each_line_and_to_post_discount_amounts():
    result = invoke(ops.calculate_invoice_totals, currency="USD", lines=[
        {"description": "Sample", "quantity": 1, "unit_price_minor": 5, "discount_bps": 1000, "tax_bps": 1250},
        {"description": "Sample", "quantity": 1, "unit_price_minor": 5, "discount_bps": 1000, "tax_bps": 1250},
        {"description": "Waived", "quantity": 1, "unit_price_minor": 400, "discount_bps": 10000, "tax_bps": 500},
    ])
    assert result["currency"] == "USD"
    assert [line["total_minor"] for line in result["lines"]] == [5, 5, 0]
    assert result["subtotal_minor"] == 410
    assert result["discount_minor"] == 402
    assert result["tax_minor"] == 2
    assert result["total_minor"] == 10


def test_multi_account_journal_balancing_reports_direction_of_difference():
    entries = [{"account": "B", "side": "credit", "amount_minor": 60},
               {"account": "B", "side": "credit", "amount_minor": 40},
               {"account": "A", "side": "debit", "amount_minor": 100}]
    result = invoke(ops.check_journal_balance, currency="EUR", entries=entries)
    assert result["balanced"]
    assert result["debit_minor"] == result["credit_minor"] == 100
    assert result["accounts"] == [
        {"account": "A", "debit_minor": 100, "credit_minor": 0},
        {"account": "B", "debit_minor": 0, "credit_minor": 100},
    ]
    entries[2]["amount_minor"] = 99
    result = invoke(ops.check_journal_balance, currency="EUR", entries=entries)
    assert not result["balanced"] and result["debit_minus_credit_minor"] == -1


def test_aging_at_cutoff_assigns_each_open_balance_to_one_bucket():
    # March 1 follows a leap day. These dates straddle every interval boundary.
    due_dates = ["2024-03-02", "2024-03-01", "2024-02-29", "2024-01-31", "2024-01-30",
                 "2024-01-01", "2023-12-31", "2023-12-02", "2023-12-01"]
    invoices = [{"invoice_id": str(index), "due_date": day, "balance_minor": 100}
                for index, day in enumerate(due_dates)]
    result = invoke(ops.age_receivables, currency="USD", as_of="2024-03-01", invoices=invoices)
    assert result["buckets_minor"] == {"current": 200, "1_30": 200, "31_60": 200, "61_90": 200, "over_90": 100}
    assert result["total_minor"] == 900
    assert [row["days_overdue"] for row in result["invoices"]] == [0, 0, 1, 30, 31, 60, 61, 90, 91]
    with pytest.raises(ValueError, match="unique"):
        invoke(ops.age_receivables, currency="USD", as_of="2024-03-01", invoices=invoices + [invoices[0]])


def test_three_way_match_distinguishes_open_receipts_from_overbilling():
    result = invoke(ops.match_purchase_documents, currency="USD", lines=[
        {"sku": "A", "ordered": 9, "received": 5, "invoiced": 3,
         "order_unit_price_minor": 40, "invoice_unit_price_minor": 40},
        {"sku": "B", "ordered": 9, "received": 10, "invoiced": 11,
         "order_unit_price_minor": 40, "invoice_unit_price_minor": 35},
        {"sku": "C", "ordered": 9, "received": 0, "invoiced": 0,
         "order_unit_price_minor": 40, "invoice_unit_price_minor": 0},
    ])
    assert result["has_exceptions"]
    a, b, c = result["lines"]
    assert a["exceptions"] == [] and a["outstanding_receipt"] == 4 and a["received_not_invoiced"] == 2
    assert b["exceptions"] == ["received_over_order", "invoiced_over_receipt",
                               "invoiced_over_order", "unit_price_difference"]
    assert b["invoice_price_variance_minor"] == -55 and c["exceptions"] == []


def test_supplier_ranking_uses_supply_pack_sizes_order_minimum_and_freight_then_stable_ties():
    result = invoke(ops.compare_supplier_offers, currency="USD", required_units=12, offers=[
        {"supplier": "Bulk", "unit_price_minor": 8, "freight_minor": 8, "minimum_units": 14, "pack_size": 7},
        {"supplier": "Zulu", "unit_price_minor": 8, "freight_minor": 24},
        {"supplier": "Alpha", "unit_price_minor": 10, "freight_minor": 0},
        {"supplier": "Pack", "unit_price_minor": 9, "freight_minor": 0, "pack_size": 5},
    ])
    assert [(row["supplier"], row["order_units"], row["total_minor"]) for row in result["offers"]] == [
        ("Alpha", 12, 120), ("Zulu", 12, 120), ("Bulk", 14, 120), ("Pack", 15, 135)]


@pytest.mark.parametrize("on_hand,reserved,incoming,expected", [(12, 2, 0, 8), (0, 5, 0, 24), (5, 0, 12, 0)])
def test_reorder_includes_reservations_inbound_and_complete_packs(on_hand, reserved, incoming, expected):
    result = invoke(ops.plan_stock_reorder, sku="A", on_hand=on_hand, reserved=reserved, incoming=incoming,
                    daily_demand=3, lead_days=5, safety_stock=2, pack_size=4)
    assert result["order_quantity"] == expected == 4 * result["packs"]
    assert result["inventory_position"] + expected >= result["target_stock"]


def test_fulfillment_is_stable_for_duplicate_due_dates_and_preserves_available_stock():
    orders = [{"order_id": name, "due_date": due, "requested_units": 5}
              for name, due in (("SO2", "2026-12-05"), ("SO1", "2026-12-05"), ("SO3", "2026-12-06"))]
    result = invoke(ops.allocate_order_stock, sku="件", available_units=7, orders=orders)
    assert [row["order_id"] for row in result["allocations"]] == ["SO1", "SO2", "SO3"]
    assert [row["allocated_units"] for row in result["allocations"]] == [5, 2, 0]
    assert [row["backorder_units"] for row in result["allocations"]] == [0, 3, 5]
    assert result["available_after"] == 0
    assert result == invoke(ops.allocate_order_stock, sku="件", available_units=7, orders=orders[::-1])


def test_component_shortage_and_pack_rounding_do_not_reorder_covered_items():
    components = [{"sku": "Bolt", "units_per_parent": 4, "available": 12, "incoming": 5, "pack_size": 10},
                  {"sku": "Nut", "units_per_parent": 2, "available": 20}]
    result = invoke(ops.plan_material_requirements, parent_sku="Kit", planned_units=10, components=components)
    assert result["components"] == [{"sku": "Bolt", "gross_units": 40, "short_units": 23, "order_units": 30},
                                    {"sku": "Nut", "gross_units": 20, "short_units": 0, "order_units": 0}]
    with pytest.raises(ValueError, match="parent"):
        invoke(ops.plan_material_requirements, parent_sku="Bolt", planned_units=10, components=components)


def test_weighted_pipeline_rounds_each_deal_and_groups_by_stage():
    deals = [{"deal_id": name, "stage": stage, "amount_minor": amount, "probability_bps": probability}
             for name, stage, amount, probability in (("A", "Offer", 5, 1000), ("B", "Offer", 5, 1000),
                                                        ("C", "Won", 23, 10000), ("D", "New", 700, 0))]
    result = invoke(ops.forecast_sales_pipeline, currency="TWD", opportunities=deals)
    assert result["gross_minor"] == 733 and result["weighted_minor"] == 25
    assert [row["stage"] for row in result["stages"]] == ["New", "Offer", "Won"]
    assert result["stages"][1] == {"stage": "Offer", "deals": 2, "gross_minor": 10, "weighted_minor": 2}


@pytest.mark.parametrize("updates", [
    {"quantity": False}, {"quantity": -1}, {"quantity": 1_000_001}, {"quantity": "1"}, {"quantity": 1.5},
    {"unit_price_minor": -1}, {"tax_bps": 10001}, {"discount_bps": -100},
    {"description": " SKU"}, {"description": "x\ny"}, {"description": ""}, {"posted": True},
])
def test_invoice_rejects_ambiguous_or_out_of_range_inputs(updates):
    line = {"description": "A", "quantity": 1, "unit_price_minor": 10, **updates}
    with pytest.raises(ValidationError):
        invoke(ops.calculate_invoice_totals, currency="USD", lines=[line])


@pytest.mark.parametrize("code", ["usd", "NT", "１２３", "12A", "USDD"])
def test_monetary_contract_requires_explicit_three_letter_currency(code):
    with pytest.raises(ValidationError):
        invoke(ops.check_journal_balance, currency=code, entries=[{"account": "Income", "side": "debit",
                                                                   "amount_minor": 10}])


@pytest.mark.parametrize("day", ["2023-02-29", "2025-W01-2", "12/02/2026", ""])
def test_due_dates_are_valid_canonical_calendar_dates(day):
    with pytest.raises(ValidationError):
        invoke(ops.allocate_order_stock, sku="A", available_units=1,
               orders=[{"order_id": "1", "due_date": day, "requested_units": 1}])


@pytest.mark.parametrize("size", [0, 25])
def test_line_arrays_reject_empty_or_oversized_requests(size):
    with pytest.raises(ValidationError):
        invoke(ops.calculate_invoice_totals, currency="EUR",
               lines=[{"description": "1", "quantity": 1, "unit_price_minor": 10}] * size)


@pytest.mark.parametrize("domain,fn,args", ops.TOOLS, ids=[fn.__name__ for _, fn, _ in ops.TOOLS])
def test_published_examples_repeat_without_mutating_inputs(domain, fn, args):
    before = deepcopy(args)
    assert invoke(fn, **args) == invoke(fn, **args)
    assert before == args
