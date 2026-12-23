"""The customer workspace: one customer per request, and its six tabs, each at its own URL.

Everything shown comes from the API, acting as the signed-in user: the case, and the profile and
concentration measures the API computes. The views only choose what each tab needs and put it in
the order people read it: the newest period first, the most severe risk first.
"""

from typing import Any

from flask import Blueprint, redirect, render_template, request, url_for
from flask.typing import ResponseReturnValue

from verikyb.models import FIGURES, WORKSPACE_TABS, FlagStatus, Tab, Workspace, most_severe_first
from verikyb.web.api_client import at_once
from verikyb.web.blueprints.chat import chat_panel
from verikyb.web.blueprints.due_diligence import JURISDICTIONS
from verikyb.web.charts import figures_chart, ratios_charts
from verikyb.web.users import require_sign_in, user_api

bp = Blueprint("customers", __name__, url_prefix="/customers")
bp.before_request(require_sign_in)

TABS = WORKSPACE_TABS[Workspace.CUSTOMER]
TOP_RISKS = 3  # open flags on the summary; the Risks tab lists them all
PERIODS = 5  # financial periods in a table


@bp.get("/")
def index() -> str:
    """Every customer, one per request, newest first; the search matches the customer name, the
    company number or the request ID, as the API does."""
    q = request.args.get("q", "").strip()
    return render_template("customers/index.html", requests=user_api().requests(q=q or None), q=q, jurisdictions=JURISDICTIONS)


@bp.get("/<request_id:request_id>")
def request_home(request_id: str) -> ResponseReturnValue:
    return redirect(url_for(".workspace", request_id=request_id, tab=Tab.SUMMARY))


@bp.get(f"/<request_id:request_id>/<any({', '.join(TABS)}):tab>")
def workspace(request_id: str, tab: str) -> str:
    api = user_api()
    detail, chat = at_once(lambda: api.request(request_id), lambda: chat_panel(api, request_id, Workspace.CUSTOMER, Tab(tab)))
    case = detail.case
    context: dict[str, Any] = {}
    if tab == Tab.SUMMARY:
        open_flags = [f for f in most_severe_first(case.flags) if f.status is FlagStatus.OPEN]
        context = {"top_risks": open_flags[:TOP_RISKS], "more_risks": len(open_flags) - len(open_flags[:TOP_RISKS]), "latest": max(case.financials, key=lambda year: year.period_end, default=None)}
    elif tab == Tab.PROFILE:
        profile = api.profile(request_id)
        customer_id = next((node.id for node in profile.nodes if node.kind == "customer"), None)
        context = {"profile": profile, "names": {node.id: node.label for node in profile.nodes}, "direct": [link for link in profile.links if link.owned == customer_id]}
    elif tab == Tab.FINANCES:
        years = sorted(case.financials, key=lambda year: year.period_end, reverse=True)[:PERIODS]
        ratios = sorted(case.ratios, key=lambda ratio: ratio.period_end, reverse=True)[:PERIODS]
        context = {
            "years": years,
            "parent_years": sorted(case.parent_financials, key=lambda year: year.period_end, reverse=True)[:PERIODS],
            "ratios": ratios,
            "figures": FIGURES,
            "figures_chart": figures_chart(years),
            "ratios_charts": ratios_charts(ratios),
        }
    elif tab == Tab.RISKS:
        context = {"flags": most_severe_first(case.flags)}
    elif tab == Tab.CONCENTRATION:
        context = {"concentration": api.concentration(request_id)}
    return render_template("customers/workspace.html", detail=detail, tab=tab, tabs=TABS, chat=chat, **context)
