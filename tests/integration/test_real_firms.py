"""The real demo firms (config/demo_set.yaml), replayed through the pipeline from what `make record`
recorded: every answer the pipeline asks for is in data/fixtures, so the demo and the tests show
each firm's registry, FCA and ownership facts, never a "no recorded response" in their place. A
recording that misses something the pipeline asks for fails here, not in front of a user."""

from collections.abc import Callable
from typing import Any

import pytest

from verikyb.config import RealFirm, load_demo_set

from .conftest import ROOT

FIRMS = load_demo_set(ROOT / "config").real_firms
MISSING = "no recorded response"


@pytest.mark.anyio
@pytest.mark.parametrize("firm", FIRMS, ids=lambda firm: firm.name)
async def test_everything_the_pipeline_asks_about_a_real_firm_was_recorded(firm: RealFirm, assess: Callable[..., Any]) -> None:
    case = await assess(firm.name, firm.company_number)

    assert [gap for gap in case.unavailable if MISSING in gap] == []
    assert case.registry is not None
    assert case.registry.number == firm.company_number
    assert case.customer is not None
    assert not case.customer.is_synthetic
    assert case.customer.frn, "every demo firm is on the FCA register"
    assert case.ownership is not None


@pytest.mark.anyio
@pytest.mark.parametrize(("name", "frn", "others"), [("PayPal UK Ltd", "996405", ["FRN 994790 (Registered)", "FRN 1000741 (Registered)"]), ("Wise Payments Limited", "900507", ["FRN 975773 (Appointed representative"])])
async def test_a_firm_listed_under_several_frns_is_its_strongest_record_and_names_the_others(name: str, frn: str, others: list[str], assess: Callable[..., Any]) -> None:
    firm = next(firm for firm in FIRMS if firm.name == name)

    case = await assess(firm.name, firm.company_number)

    assert case.customer is not None
    assert case.customer.frn == frn
    [excerpt] = [e.excerpt for e in case.evidence if e.evidence_id.endswith(f"fca:{frn}:firm")]
    assert all(other in excerpt for other in others), excerpt
