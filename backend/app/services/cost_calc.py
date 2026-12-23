"""Material-only cost calculator for PrintHub (CHF, rounded to 2 decimal places).

Explicitly excludes electricity, wear, labor, service fees, markups, budgets, or user tariffs.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal


@dataclass
class FilamentCostInput:
    slot_index: int
    spool_id: int | None
    material: str
    color_name: str
    color_hex: str
    price_per_kg_chf: float | None
    # Total filament grams per single unit INCLUDING support/purge when known
    total_grams_per_unit: float
    # Optional explicit breakdown (informational only unless total_grams_per_unit excludes them)
    model_grams_per_unit: float | None = None
    support_grams_per_unit: float | None = None
    purge_grams_per_unit: float | None = None
    breakdown_already_included: bool = True


@dataclass
class FilamentCostItem:
    slot_index: int
    spool_id: int | None
    material: str
    color_name: str
    color_hex: str
    grams_per_unit: float
    total_grams: float
    price_per_kg_chf: float | None
    cost_chf: float | None
    breakdown_already_included: bool
    support_grams_per_unit: float | None = None
    purge_grams_per_unit: float | None = None


@dataclass
class CostCalculationResult:
    quantity: int
    total_grams: float
    total_cost_chf: float | None
    currency: str
    is_estimate: bool
    missing_price_slots: list[int]
    items: list[FilamentCostItem]


def _round_chf(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _round_grams(value: float) -> float:
    return float(Decimal(str(max(0.0, value))).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def calculate_material_cost(
    inputs: list[FilamentCostInput],
    quantity: int = 1,
    currency: str = "CHF",
) -> CostCalculationResult:
    """Calculate exact material-only cost: grams * (price_per_kg / 1000) * quantity.

    Avoids double counting support/purge material when already included in total_grams_per_unit.
    """
    qty = max(1, int(quantity))
    items: list[FilamentCostItem] = []
    missing_price_slots: list[int] = []
    total_grams_dec = Decimal("0")
    total_cost_dec = Decimal("0")
    has_any_price = False

    for inp in inputs:
        per_unit = max(0.0, float(inp.total_grams_per_unit or 0.0))
        if not inp.breakdown_already_included:
            # Only add support/purge if explicitly flagged as NOT yet included in total_grams_per_unit
            extra = float(inp.support_grams_per_unit or 0.0) + float(inp.purge_grams_per_unit or 0.0)
            per_unit += max(0.0, extra)

        line_grams = Decimal(str(per_unit)) * Decimal(qty)
        total_grams_dec += line_grams

        line_cost: float | None = None
        if inp.price_per_kg_chf is not None and inp.price_per_kg_chf >= 0:
            has_any_price = True
            price_dec = Decimal(str(inp.price_per_kg_chf))
            # grams * price_per_kg / 1000
            raw_cost = (line_grams * price_dec) / Decimal("1000")
            line_cost = _round_chf(raw_cost)
            total_cost_dec += Decimal(str(line_cost))
        else:
            missing_price_slots.append(inp.slot_index)

        items.append(
            FilamentCostItem(
                slot_index=inp.slot_index,
                spool_id=inp.spool_id,
                material=inp.material,
                color_name=inp.color_name,
                color_hex=inp.color_hex,
                grams_per_unit=_round_grams(per_unit),
                total_grams=_round_grams(float(line_grams)),
                price_per_kg_chf=round(float(inp.price_per_kg_chf), 2) if inp.price_per_kg_chf is not None else None,
                cost_chf=line_cost,
                breakdown_already_included=inp.breakdown_already_included,
                support_grams_per_unit=inp.support_grams_per_unit,
                purge_grams_per_unit=inp.purge_grams_per_unit,
            )
        )

    final_cost: float | None = None
    if has_any_price and not missing_price_slots:
        final_cost = _round_chf(total_cost_dec)
    elif has_any_price and inputs:
        final_cost = _round_chf(total_cost_dec)

    return CostCalculationResult(
        quantity=qty,
        total_grams=_round_grams(float(total_grams_dec)),
        total_cost_chf=final_cost,
        currency=currency,
        is_estimate=True,
        missing_price_slots=missing_price_slots,
        items=items,
    )
