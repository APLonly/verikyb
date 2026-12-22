"""HTTP client for the FastAPI service: one method per route the workspace uses. The UI holds no
AI logic, and decides nothing about who may do what: the API validates every input and enforces
every persona rule. The client says who is acting, and turns the API's answers back into the
shared models.

Errors come in two kinds, so a page needs to catch only `ApiError`: `ApiUnavailableError` when the
API cannot be reached or fails on its side, `ApiRejectedError` when it refuses the call, with its
reason in words a person can act on. An answer that does not fit the shared models is a bug in
one side or the other and fails loudly, as a ValidationError.
"""

import json
import re
from collections.abc import Callable, Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Self, cast
from urllib.parse import quote

import httpx
from flask import current_app
from pydantic import TypeAdapter

from verikyb.accounts.models import Account, AccountList, Issued
from verikyb.api.schemas import ChatThread, HealthResponse, ProgressEvent, QuestionView, RequestDetail, RequestList
from verikyb.finance.concentration import Concentration
from verikyb.graph.profile import Profile
from verikyb.library import LibraryDocument
from verikyb.limits import RunLimitsView
from verikyb.llm.health import ModelCheck, ModelStatus
from verikyb.models import AuditEvent, ChatMessage, DecisionOutcome, KYBRequest, Persona, RequestStatus, RiskLevel, Tab, Thinking, Workspace
from verikyb.observability.spend import Price, SpendReport
from verikyb.overview import Overview
from verikyb.reports.render import ReportView
from verikyb.settings import Settings

EXTENSION_KEY = "verikyb_api"
QUESTIONS: TypeAdapter[list[QuestionView]] = TypeAdapter(list[QuestionView])  # a list is not a model class
AUDIT_EVENTS: TypeAdapter[list[AuditEvent]] = TypeAdapter(list[AuditEvent])
ACCOUNTS: TypeAdapter[list[Account]] = TypeAdapter(list[Account])
PRICES: TypeAdapter[list[Price]] = TypeAdapter(list[Price])
CHECKS: TypeAdapter[list[ModelCheck]] = TypeAdapter(list[ModelCheck])
LIBRARY: TypeAdapter[list[LibraryDocument]] = TypeAdapter(list[LibraryDocument])
Document = tuple[str, bytes]  # file name, content


_THREADS = ThreadPoolExecutor(16, thread_name_prefix="api")


def at_once[A, B](first: Callable[[], A], second: Callable[[], B]) -> tuple[A, B]:
    """Both calls' results, made at the same time: a page that needs two things waits for the slower,
    not for one after the other. An error of the first is raised first."""
    other = _THREADS.submit(second)
    try:
        return first(), other.result()
    finally:
        other.cancel()


class ApiError(Exception):
    """Base of the two errors a page catches."""


class ApiUnavailableError(ApiError):
    """The API could not be reached or failed on its side; pages render an error state."""


class ApiRejectedError(ApiError):
    """The API refused the call (a 4xx); `reason` is the API's own explanation."""

    def __init__(self, status_code: int, reason: str) -> None:
        super().__init__(f"{status_code}: {reason}")
        self.status_code = status_code
        self.reason = reason


class ApiClient:
    def __init__(self, http: httpx.Client, headers: dict[str, str] | None = None) -> None:
        self._http = http
        self._headers = headers or {}

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        """With `VERIKYB_API_TOKEN` set, every call carries it: the connection's own headers go with
        each request, also with each user's, so none can be made without it."""
        token = settings.api_token
        headers = {"Authorization": f"Bearer {token.get_secret_value()}"} if token else {}
        return cls(httpx.Client(base_url=str(settings.api_url), timeout=settings.api_timeout_seconds, headers=headers))

    def acting_as(self, user_id: str, persona: Persona) -> Self:
        """The same connection, telling the API who is acting. Each call makes its own, so two
        people never share identity headers."""
        return type(self)(self._http, {"X-User-Id": user_id, "X-Persona": persona})

    # Reading

    def health(self) -> HealthResponse:
        return HealthResponse.model_validate_json(self._call("GET", "/health").content)

    def questionnaire(self) -> list[QuestionView]:
        return QUESTIONS.validate_json(self._call("GET", "/questionnaire").content)

    def requests(self, *, status: RequestStatus | None = None, risk_tier: RiskLevel | None = None, assignee: str | None = None, q: str | None = None) -> list[KYBRequest]:
        """Newest first; a filter left empty is not sent, so it does not narrow the list."""
        filters = {"status": status, "risk_tier": risk_tier, "assignee": assignee, "q": q}
        params = {name: str(value) for name, value in filters.items() if value}
        return RequestList.model_validate_json(self._call("GET", "/requests", params=params).content).requests

    def request(self, request_id: str) -> RequestDetail:
        return self._detail("GET", _path("requests", request_id))

    def events(self, request_id: str) -> Generator[ProgressEvent]:
        """The run's progress as it happens: the steps so far, the live ones, then the done event
        that ends every stream. A stream cut off before it is ApiUnavailableError, never a
        quiet end that looks like a finished run. Closing it early closes the stream from the API."""
        path = _path("requests", request_id, "events")
        for _, data in self._stream(path):
            event = ProgressEvent.model_validate_json(data)
            yield event
            if event.kind == "done":
                return
        raise ApiUnavailableError(f"GET {path} ended before the run's done event")

    def audit(self, request_id: str) -> list[AuditEvent]:
        return AUDIT_EVENTS.validate_json(self._call("GET", _path("requests", request_id, "audit")).content)

    def report(self, request_id: str) -> ReportView:
        return ReportView.model_validate_json(self._call("GET", _path("requests", request_id, "report")).content)

    def profile(self, request_id: str) -> Profile:
        return Profile.model_validate_json(self._call("GET", _path("requests", request_id, "profile")).content)

    def concentration(self, request_id: str) -> Concentration:
        return Concentration.model_validate_json(self._call("GET", _path("requests", request_id, "concentration")).content)

    def report_pdf(self, request_id: str) -> tuple[bytes, str]:
        """The PDF, and the file name the API gives it (KYB-01-due-diligence-v1-draft.pdf)."""
        response = self._call("GET", _path("requests", request_id, "report.pdf"))
        named = re.search(r'filename="([^"]+)"', response.headers.get("content-disposition", ""))
        return response.content, named.group(1) if named else f"{request_id}-due-diligence.pdf"

    def chat_thread(self, request_id: str, workspace: Workspace, tab: Tab) -> ChatThread:
        return ChatThread.model_validate_json(self._call("GET", _path("requests", request_id, "chat", workspace, tab)).content)

    def answer(self, request_id: str, workspace: Workspace, tab: Tab, message_id: str) -> Iterator[str | Thinking | ChatMessage]:
        """Each stage as it begins, the answer's pieces as they are written, then the answer as stored,
        which ends the stream and can differ from the pieces. A stream that fails, or ends before the stored
        answer, is ApiUnavailableError."""
        path = _path("requests", request_id, "chat", workspace, tab, message_id, "answer")
        for event, data in self._stream(path):
            if event == "token":
                yield str(json.loads(data))
            elif event == "thinking":
                yield Thinking.model_validate_json(data)
            elif event == "answer":
                yield ChatMessage.model_validate_json(data)
                return
            elif event == "error":
                raise ApiUnavailableError(f"GET {path}: {json.loads(data)}")
        raise ApiUnavailableError(f"GET {path} ended before the stored answer")

    # Acting

    def create_request(self, customer_name: str, jurisdiction: str, company_number: str | None = None, documents: list[Document] | None = None) -> RequestDetail:
        """Sent as a multipart form, like a browser's file upload; the company number only if given."""
        form = {"customer_name": customer_name, "jurisdiction": jurisdiction} | ({"company_number": company_number} if company_number else {})
        files = [("documents", document) for document in documents or []]
        return self._detail("POST", "/requests", data=form, files=files)

    def edit_answer(self, request_id: str, question_id: str, value: str, reason: str) -> RequestDetail:
        return self._detail("PUT", _path("requests", request_id, "answers", question_id), json={"value": value, "reason": reason})

    def decide(self, request_id: str, outcome: DecisionOutcome, risk_level: RiskLevel, override_reason: str | None = None) -> RequestDetail:
        """Who decided is whoever is acting: never a field the client sends."""
        form = {"outcome": outcome, "risk_level": risk_level} | ({"override_reason": override_reason} if override_reason else {})
        return self._detail("POST", _path("requests", request_id, "decision"), json=form)

    def second_review(self, request_id: str, *, approve: bool = True, reason: str | None = None) -> RequestDetail:
        """Sign off a high-risk approval, or send it back with a reason."""
        form: dict[str, Any] = {"approve": approve} | ({"reason": reason} if reason else {})
        return self._detail("POST", _path("requests", request_id, "second-review"), json=form)

    def clear_flag(self, request_id: str, flag_id: str, reason: str) -> RequestDetail:
        return self._detail("POST", _path("requests", request_id, "flags", flag_id, "clear"), json={"reason": reason})

    def confirm_entity(self, request_id: str, company_number: str | None) -> RequestDetail:
        """One of the companies offered, or None for none of them; the agents then carry on."""
        return self._detail("POST", _path("requests", request_id, "entity"), json={"company_number": company_number})

    def ask(self, request_id: str, workspace: Workspace, tab: Tab, question: str) -> ChatMessage:
        """Saves the question; its answer streams from `answer`."""
        return ChatMessage.model_validate_json(self._call("POST", _path("requests", request_id, "chat", workspace, tab), json={"question": question}).content)

    def retry(self, request_id: str) -> RequestDetail:
        return self._detail("POST", _path("requests", request_id, "retry"))

    # Accounts: signing in (nobody is acting yet), then the admin's console

    def sign_in(self, username: str, password: str) -> Account:
        return Account.model_validate_json(self._call("POST", "/auth/sign-in", json={"username": username, "password": password}).content)

    def change_password(self, username: str, current_password: str, new_password: str) -> Account:
        form = {"username": username, "current_password": current_password, "new_password": new_password}
        return Account.model_validate_json(self._call("POST", "/auth/password", json=form).content)

    def account(self, username: str) -> Account | None:
        """The account as it is now, or None if there is none (deleted, or never was)."""
        try:
            return Account.model_validate_json(self._call("GET", _path("auth", "accounts", username)).content)
        except ApiRejectedError as error:
            if error.status_code == 404:
                return None
            raise

    def analysts(self) -> list[str]:
        names: list[str] = self._call("GET", "/accounts/analysts").json()
        return names

    def demo_accounts(self) -> list[Account]:
        return ACCOUNTS.validate_json(self._call("GET", "/auth/demo-accounts").content)

    def demo_sign_in(self, username: str) -> Account:
        return Account.model_validate_json(self._call("POST", _path("auth", "demo-sign-in", username)).content)

    def accounts(self, *, q: str | None = None, role: Persona | None = None, active: bool | None = None, offset: int = 0, limit: int = 50) -> AccountList:
        params: dict[str, str | int] = {"offset": offset, "limit": limit} | {name: value for name, value in (("q", q), ("role", role)) if value}
        if active is not None:
            params["active"] = "true" if active else "false"
        return AccountList.model_validate_json(self._call("GET", "/admin/accounts", params=params).content)

    def create_account(self, username: str, email: str, full_name: str, role: Persona | str) -> Issued:
        form = {"username": username, "email": email, "full_name": full_name, "role": role}
        return Issued.model_validate_json(self._call("POST", "/admin/accounts", json=form).content)

    def admin_account(self, username: str) -> Account:
        return Account.model_validate_json(self._call("GET", _path("admin", "accounts", username)).content)

    def account_events(self, username: str) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = self._call("GET", _path("admin", "accounts", username, "events")).json()
        return events

    def change_account(self, username: str, **change: Any) -> Account:
        return Account.model_validate_json(self._call("PATCH", _path("admin", "accounts", username), json=change).content)

    def reset_password(self, username: str) -> Issued:
        return Issued.model_validate_json(self._call("POST", _path("admin", "accounts", username, "reset-password")).content)

    def delete_account(self, username: str) -> None:
        self._call("DELETE", _path("admin", "accounts", username))

    def spend(self, days: int = 30) -> SpendReport:
        return SpendReport.model_validate_json(self._call("GET", "/admin/spend", params={"days": days}).content)

    def prices(self) -> list[Price]:
        return PRICES.validate_json(self._call("GET", "/admin/prices").content)

    def overview(self, days: int = 30) -> Overview:
        return Overview.model_validate_json(self._call("GET", "/admin/overview", params={"days": days}).content)

    def requests_csv(self, days: int = 30) -> bytes:
        return self._call("GET", "/admin/exports/requests.csv", params={"days": days}).content

    def chat_export(self, days: int = 30) -> Iterator[bytes]:
        """The export as it streams from the API: a year of conversations is never held in memory."""
        timeout = httpx.Timeout(self._http.timeout.connect, read=None)
        try:
            with self._http.stream("GET", "/admin/exports/chat.jsonl", params={"days": days}, headers=self._headers, timeout=timeout) as stream:
                if stream.is_error:
                    stream.read()
                _check(stream, "GET", "/admin/exports/chat.jsonl")
                yield from stream.iter_bytes()
        except httpx.HTTPError as exc:
            raise ApiUnavailableError(f"GET /admin/exports/chat.jsonl failed: {exc}") from exc

    def library(self) -> list[LibraryDocument]:
        return LIBRARY.validate_json(self._call("GET", "/library").content)

    def library_file(self, document_id: str) -> tuple[bytes, str, str]:
        """The file, its content type and its name (from the API's download header)."""
        response = self._call("GET", _path("library", document_id, "file"))
        named = re.search(r'filename="([^"]*)"', response.headers.get("content-disposition", ""))
        return response.content, response.headers.get("content-type", "application/octet-stream"), named.group(1) if named else "document"

    def upload_library(self, filename: str, content: bytes, jurisdictions: list[str], title: str = "", description: str = "") -> LibraryDocument:
        form = {"title": title, "description": description, "jurisdictions": jurisdictions}
        return LibraryDocument.model_validate_json(self._call("POST", "/admin/library", data=form, files={"file": (filename, content)}).content)

    def reindex_library(self, document_id: str) -> LibraryDocument:
        return LibraryDocument.model_validate_json(self._call("POST", _path("admin", "library", document_id, "reindex")).content)

    def delete_library(self, document_id: str) -> None:
        self._call("DELETE", _path("admin", "library", document_id))

    def run_limits(self) -> RunLimitsView:
        return RunLimitsView.model_validate_json(self._call("GET", "/admin/run-limits").content)

    def set_run_limits(self, run_tokens: int, run_llm_calls: int) -> RunLimitsView:
        return RunLimitsView.model_validate_json(self._call("PUT", "/admin/run-limits", json={"run_tokens": run_tokens, "run_llm_calls": run_llm_calls}).content)

    def model_status(self) -> ModelStatus:
        return ModelStatus.model_validate_json(self._call("GET", "/admin/models").content)

    def check_models(self) -> list[ModelCheck]:
        return CHECKS.validate_json(self._call("POST", "/admin/models/check").content)

    def set_price(self, model: str, input_usd_per_million: float, output_usd_per_million: float, effective_from: str | None = None) -> Price:
        form = {"model": model, "input_usd_per_million": input_usd_per_million, "output_usd_per_million": output_usd_per_million, "effective_from": effective_from or None}
        return Price.model_validate_json(self._call("POST", "/admin/prices", json=form).content)

    # The calls

    def _detail(self, method: str, path: str, **kwargs: Any) -> RequestDetail:
        return RequestDetail.model_validate_json(self._call(method, path, **kwargs).content)

    def _call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = self._http.request(method, path, headers=self._headers, **kwargs)
        except httpx.HTTPError as exc:
            raise ApiUnavailableError(f"{method} {path} failed: {exc}") from exc
        _check(response, method, path)
        return response

    def _stream(self, path: str) -> Iterator[tuple[str, str]]:
        """A server-sent event stream, as (event, data) pairs. An event is dispatched at the blank
        line that ends it; its data lines are joined with newlines; comment lines are skipped."""
        # A step can take minutes, so there is no read limit between events; connecting still has one.
        timeout = httpx.Timeout(self._http.timeout.connect, read=None)
        try:
            with self._http.stream("GET", path, headers=self._headers, timeout=timeout) as stream:
                if stream.is_error:
                    stream.read()  # a streamed body is not read on its own, and the reason is in it
                _check(stream, "GET", path)
                event, data = "message", list[str]()
                for line in stream.iter_lines():
                    if not line:
                        if data:
                            yield event, "\n".join(data)
                        event, data = "message", []
                    elif line.startswith(":"):
                        continue
                    else:
                        name, _, value = line.partition(":")
                        value = value.removeprefix(" ")
                        if name == "event":
                            event = value
                        elif name == "data":
                            data.append(value)
                if data:  # the last event, when the stream did not end it with a blank line
                    yield event, "\n".join(data)
        except httpx.HTTPError as exc:
            raise ApiUnavailableError(f"GET {path} failed: {exc}") from exc


def _path(*segments: str) -> str:
    """Each segment encoded, so an ID such as "KYB-01/../x" stays one segment of this route."""
    return "/" + "/".join(quote(segment, safe="") for segment in segments)


def _check(response: httpx.Response, method: str, path: str) -> None:
    if response.is_success:
        return
    if response.is_client_error:
        raise ApiRejectedError(response.status_code, _reason(response))
    # A 5xx, or a redirect: the API is down or the URL points somewhere else.
    raise ApiUnavailableError(f"{method} {path} answered {response.status_code}")


def _reason(response: httpx.Response) -> str:
    """FastAPI puts its reason in `detail`: a sentence, or a list of field errors for a 422,
    given here as "field: message" so the person knows which field to fix."""
    try:
        detail: Any = response.json().get("detail")
    except ValueError, AttributeError:
        detail = None
    if isinstance(detail, str) and detail:
        return detail
    if isinstance(detail, list) and detail:
        return "; ".join(_field_error(error) for error in detail)
    return response.reason_phrase or f"HTTP {response.status_code}"


def _field_error(error: Any) -> str:
    if not isinstance(error, dict):
        return str(error)
    message = str(error.get("msg", error)).removeprefix("Value error, ")
    field = (error.get("loc") or [None])[-1]
    return f"{field}: {message}" if isinstance(field, str) and field != "body" else message


def get_api_client() -> ApiClient:
    """The client that `create_app` registered on the current Flask app."""
    return cast(ApiClient, current_app.extensions[EXTENSION_KEY])
