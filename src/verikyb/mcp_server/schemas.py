"""The MCP tools' names and result types, shared by the server and the agents' client."""

from enum import StrEnum

from verikyb.models import DomainModel
from verikyb.sources.companies_house import Appointment
from verikyb.sources.fca import FcaFirm
from verikyb.sources.gleif import LeiRecord
from verikyb.sources.registry import RegistryOfficer
from verikyb.sources.sanctions import ScreeningCandidate


class Tool(StrEnum):
    """The ten tools. Callers name them through this enum, so a typo is a type error, not a
    runtime "unknown tool"."""

    SEARCH_FCA_FIRM = "search_fca_firm"
    GET_FCA_FIRM = "get_fca_firm"
    LOOKUP_COMPANY = "lookup_company"
    GET_OFFICERS = "get_officers"
    GET_PSC = "get_psc"
    GLEIF_PARENTS = "gleif_parents"
    GET_FINANCIALS = "get_financials"
    SCREEN_NAME = "screen_name"
    OWNERSHIP_PATHS = "ownership_paths"
    SEARCH_POLICY = "search_policy"


class FcaFirmDetails(DomainModel):
    firm: FcaFirm
    permissions: list[str]


class OfficerRecord(DomainModel):
    officer: RegistryOfficer
    other_appointments: list[Appointment] = []  # other companies this officer serves


class GleifParents(DomainModel):
    record: LeiRecord | None
    direct_parent: LeiRecord | None
    ultimate_parent: LeiRecord | None


class ScreeningResult(DomainModel):
    """The candidates, and which lists they were searched in: a list that is configured but not
    downloaded is named, so "no candidates" never hides a list that was not checked."""

    candidates: list[ScreeningCandidate]
    lists_searched: list[str]
    lists_missing: list[str]
