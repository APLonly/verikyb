"""The customer views over the real pipeline offline: the profile and the concentration measures
for demo companies of every shape, each citing only evidence its case holds."""

from collections.abc import Callable
from typing import Any

import pytest
from fastapi import FastAPI

from verikyb.case import CaseState

from .test_api import ANALYST, REVIEWER, _finished

COMPANIES = [
    {"customer_name": "Quillon Trade Finance Ltd", "jurisdiction": "GB", "company_number": "99000102"},  # circular ownership
    {"customer_name": "Starling Bank Limited", "jurisdiction": "GB", "company_number": "09092149"},  # real, with GLEIF parents
    {"customer_name": "Deccan Polymer Works Private Limited", "jurisdiction": "IN", "company_number": "U22209MH2017PTC990110"},
    {"customer_name": "Nonexistent Widgets Ltd", "jurisdiction": "GB"},  # not in the registers
]


def _cited(view: Any) -> set[str]:
    """Every evidence ID anywhere in a JSON view."""
    if isinstance(view, dict):
        return set(view.get("evidence_ids", [])) | {i for value in view.values() for i in _cited(value)}
    if isinstance(view, list):
        return {i for item in view for i in _cited(item)}
    return set()


@pytest.mark.anyio
async def test_the_profile_and_concentration_of_every_shape_of_company_cite_only_what_the_case_holds(open_api: Callable[..., Any]) -> None:
    client = open_api()
    async with client as http:
        for form in COMPANIES:
            assert (await http.post("/requests", data=form, headers=ANALYST)).status_code == 202
        app: FastAPI = client.app
        ids = [f"KYB-0{n}" for n in range(1, len(COMPANIES) + 1)]
        for request_id in ids:
            await _finished(app, request_id)

        for request_id, form in zip(ids, COMPANIES, strict=True):
            case = CaseState.model_validate((await http.get(f"/requests/{request_id}", headers=REVIEWER)).json()["case"])
            held = {e.evidence_id for e in case.evidence}
            profile = (await http.get(f"/requests/{request_id}/profile", headers=REVIEWER)).json()
            measures = (await http.get(f"/requests/{request_id}/concentration", headers=ANALYST)).json()

            assert _cited(profile) <= held, request_id
            assert _cited(measures) <= held, request_id
            assert {p["total"] for p in measures["portfolio"]} == {len(COMPANIES)}
            assert request_id in next(p["request_ids"] for p in measures["portfolio"] if p["dimension"] == "country")
            assert measures["not_computed"]  # revenue concentration is said not to be computed
            if case.registry is None:
                assert profile == {"nodes": [], "links": [], "officers": []}
                assert measures["countries"] == []
                continue
            assert profile["nodes"][0]["kind"] == "customer"
            assert {n["id"] for n in profile["nodes"]} >= {k for link in profile["links"] for k in (link["owner"], link["owned"])}  # every link joins two drawn nodes
            assert form["jurisdiction"] in {c["code"] for c in measures["countries"]}
            edges = case.ownership.edges if case.ownership else []
            assert [(k["owner"], k["owned"]) for k in profile["links"]] == [(e.owner_id, e.owned_id) for e in edges]  # no GLEIF parents in these: the links are the ownership graph's, a cycle included


@pytest.mark.anyio
@pytest.mark.parametrize("view", ["profile", "concentration"])
async def test_a_request_that_does_not_exist_is_a_404(open_api: Callable[..., Any], view: str) -> None:
    async with open_api() as http:
        missing = await http.get(f"/requests/KYB-99/{view}", headers=REVIEWER)

    assert (missing.status_code, missing.json()) == (404, {"detail": "no request KYB-99"})
