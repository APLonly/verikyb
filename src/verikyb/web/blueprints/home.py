"""The first page: what VeriKYB is, to a visitor; to someone signed in, where the work stands and what
is theirs to do next."""

from collections import Counter

from flask import Blueprint, current_app, render_template
from flask_login import current_user

from verikyb.models import KYBRequest, RequestStatus, RiskLevel
from verikyb.web.api_client import ApiError
from verikyb.web.users import user_api

bp = Blueprint("home", __name__)
LATEST = 25  # requests listed as the latest; the rest are under Due diligence
SEVERITY = {RiskLevel.HIGH: 0, RiskLevel.MEDIUM: 1, RiskLevel.LOW: 2, None: 3}


@bp.get("/")
def index() -> str:
    """The page always renders: when the requests cannot be read, it says so and the rest stands."""
    if not current_user.is_authenticated:
        return render_template("home.html", requests=None)
    requests: list[KYBRequest] | None = None
    if not current_user.must_change_password:  # until then, the API answers nothing else
        try:
            requests = user_api().requests()
        except ApiError as error:
            current_app.logger.warning("the first page could not read the requests: %s", error)
    listed = requests or []
    waiting = sorted((r for r in listed if r.status is RequestStatus.READY_FOR_REVIEW), key=lambda r: (SEVERITY[r.risk_tier], r.created_at))
    return render_template(
        "home.html",
        requests=requests,
        by_status=Counter(r.status for r in listed),
        high=sum(r.risk_tier is RiskLevel.HIGH and r.status is not RequestStatus.SUBMITTED for r in listed),
        waiting=waiting,
        recent=listed[:LATEST],
        RequestStatus=RequestStatus,
    )


@bp.get("/health")
def health() -> dict[str, str]:
    """For the platform's probes: this process is up. Not whether the API is: restarting the UI would
    not bring the API back."""
    return {"status": "ok"}
