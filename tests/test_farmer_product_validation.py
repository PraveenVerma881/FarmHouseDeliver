from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException

from app.ui import parse_farmer_product_form


def _form(**overrides):
    values = {
        "name": "Tomatoes",
        "category": "Vegetable",
        "unit": "kg",
        "quantity": "2",
        "price": "45.50",
        "harvest_date": date.today().isoformat(),
    }
    values.update(overrides)
    return values


def test_farmer_product_form_parses_valid_values():
    assert parse_farmer_product_form(_form()) == (
        "Tomatoes",
        "Vegetable",
        "kg",
        Decimal("2"),
        Decimal("45.50"),
        date.today(),
    )


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"quantity": ""}, "quantity must be a number"),
        ({"quantity": "0"}, "at least 0.001"),
        ({"price": "0"}, "greater than"),
        ({"harvest_date": ""}, "valid harvest date"),
        ({"harvest_date": (date.today() - timedelta(days=1)).isoformat()}, "cannot be before today"),
        ({"name": " "}, "product name"),
    ],
)
def test_farmer_product_form_reports_the_invalid_field(overrides, message):
    with pytest.raises(HTTPException) as error:
        parse_farmer_product_form(_form(**overrides))

    assert error.value.status_code == 422
    assert message in error.value.detail.lower()
