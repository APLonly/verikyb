"""Flask UI: server-rendered pages that call the FastAPI service and hold no AI logic.

Run with `uv run flask --app verikyb.web.app:create_app run --port 5000`.
"""

import json
import re
import secrets
from datetime import UTC, datetime, timedelta
from itertools import groupby
from pathlib import Path
from typing import Any

from flask import Flask, current_app, render_template, request
from flask.typing import ResponseReturnValue
from flask_wtf.csrf import CSRFError, CSRFProtect
from jinja2 import ChoiceLoader, PackageLoader, PrefixLoader, StrictUndefined
from markupsafe import Markup, escape
from werkzeug.exceptions import Forbidden, NotFound, RequestEntityTooLarge

from verikyb.api.auth import TOKEN_NEEDED
from verikyb.settings import Settings, get_settings
from verikyb.web.api_client import EXTENSION_KEY, ApiClient, ApiRejectedError, ApiUnavailableError
from verikyb.web.blueprints import admin, auth, chat, customers, due_diligence, home, library
from verikyb.web.progress import duration
from verikyb.web.users import login_manager
from verikyb.wording import EVIDENCE, LISTS, by_source, legal_form, percent, plain_note, policy_section

SETTINGS_KEY = "verikyb_settings"
STATIC = Path(__file__).with_name("static")
FORM_ALLOWANCE = 1024 * 1024  # the form's other fields and the multipart framing, beside the documents
_ITEM = re.compile(r"\s*(?:[-*•]|(\d{1,2})[.)])\s+")  # how a line of a list begins, and its number if it has one


def create_app(settings: Settings | None = None, *, api_client: ApiClient | None = None) -> Flask:
    """Tests pass their own settings, or an ApiClient wired straight to the FastAPI app instead of over the network; otherwise both come from the environment."""
    settings = settings or get_settings()
    app = Flask(__name__)
    app.jinja_env.undefined = StrictUndefined  # a field a template names that the data lacks fails loudly, never renders blank
    app.jinja_env.filters |= {"run_usage": run_usage, "plain_note": plain_note, "as_answer": as_answer, "duration": duration, "by_source": by_source, "legal_form": legal_form, "policy_section": policy_section, "utc": utc}
    app.jinja_env.globals |= {"EVIDENCE": EVIDENCE, "LISTS": LISTS, "percent": percent}
    assert app.jinja_env.loader is not None
    # The report document lives with the PDF that shares its view model: "reports/report.html".
    app.jinja_env.loader = ChoiceLoader([app.jinja_env.loader, PrefixLoader({"reports": PackageLoader("verikyb.reports", "templates")})])
    app.config.update(
        SECRET_KEY=_secret_key(app, settings),  # signs the session cookie and the CSRF tokens
        SEND_FILE_MAX_AGE_DEFAULT=timedelta(days=30),  # a browser keeps the static files; see _static_version
        SESSION_COOKIE_HTTPONLY=True,  # out of reach of page scripts
        SESSION_COOKIE_SAMESITE="Lax",  # not sent with posts from other sites
        SESSION_COOKIE_SECURE=settings.web_secure_cookies,  # HTTPS only, unless turned off for local HTTP
        # The API checks each document; Flask refuses a body bigger than a full set of them with
        # 413 before reading it, so an upload cannot fill the UI's memory on the way.
        MAX_DOCUMENTS=due_diligence.MAX_DOCUMENTS,
        MAX_UPLOAD_MB=settings.max_upload_mb,
        MAX_CONTENT_LENGTH=int(due_diligence.MAX_DOCUMENTS * settings.max_upload_mb * 1024 * 1024) + FORM_ALLOWANCE,
    )
    app.url_map.converters["request_id"] = due_diligence.RequestIdConverter
    app.extensions[SETTINGS_KEY] = settings
    app.extensions[EXTENSION_KEY] = api_client or ApiClient.from_settings(settings)
    app.url_defaults(_static_version)
    app.before_request(_library_upload_limit)  # before the CSRF check, which reads the form
    CSRFProtect(app)  # every POST, PUT, PATCH and DELETE needs the token, as a form field or the X-CSRFToken header
    login_manager.init_app(app)
    for blueprint in (home.bp, auth.bp, due_diligence.bp, customers.bp, chat.bp, admin.bp, library.bp):
        app.register_blueprint(blueprint)
    app.register_error_handler(CSRFError, _csrf_failed)
    app.register_error_handler(ApiUnavailableError, _api_unavailable)
    app.register_error_handler(ApiRejectedError, _api_rejected)
    app.register_error_handler(RequestEntityTooLarge, _too_large)
    app.register_error_handler(NotFound, _not_found)
    app.register_error_handler(Forbidden, _forbidden)
    return app


def _static_version(endpoint: str, values: dict[str, Any]) -> None:
    """A static file's address says when the file last changed, so a changed one is fetched at once
    however long browsers keep the old. Not the fonts: the stylesheet names them itself, and the
    page must ask for the same address, or each would be fetched twice."""
    if endpoint == "static" and not values["filename"].startswith("fonts/"):
        values["v"] = int((STATIC / values["filename"]).stat().st_mtime)


def _library_upload_limit() -> None:
    """A library upload may be as big as the library takes; every other request keeps the site's
    limit, so a due diligence upload is still refused unread past a full set of documents. Set
    before the CSRF check reads the form, which is when the limit applies."""
    if request.endpoint == "library.upload":
        settings: Settings = current_app.extensions[SETTINGS_KEY]
        request.max_content_length = int(settings.library_max_mb * 1024 * 1024) + FORM_ALLOWANCE


def _secret_key(app: Flask, settings: Settings) -> str:
    """From the settings, so sessions survive a restart and every UI process accepts them; without
    one, a random key for this process only."""
    if settings.web_secret_key:
        return settings.web_secret_key.get_secret_value()
    app.logger.warning("VERIKYB_WEB_SECRET_KEY is not set: sessions end when the UI restarts")
    return secrets.token_hex(32)


def _error(title: str, message: str, status: int) -> ResponseReturnValue:
    return render_template("error.html", title=title, message=message), status


def _csrf_failed(_: CSRFError) -> ResponseReturnValue:
    return _error("Form not accepted", "This form has expired or did not come from this site. Go back, reload the page and try again.", 400)


def _api_unavailable(error: ApiUnavailableError) -> ResponseReturnValue:
    """A view needs no try/except around the API: when it cannot be reached, the page says so."""
    current_app.logger.warning("API call failed: %s", error)
    return _error("API unavailable", "The workbench cannot reach the VeriKYB API service. Try again shortly.", 503)


def _api_rejected(error: ApiRejectedError) -> ResponseReturnValue:
    """The API's own reason and status: a request that does not exist is a real 404 here too. A
    refused token is the deployment's fault, not the person's: the page says so, and the log how
    to fix it."""
    if error.status_code == 401 and error.reason == TOKEN_NEEDED:
        current_app.logger.error("the API refused this UI's token: set VERIKYB_API_TOKEN to the same value for the API and the UI")
        return _error("API not connected", "The workbench is not set up to use the API service. Tell whoever runs it; nothing was changed.", 502)
    return _error("Not possible", error.reason, error.status_code)


def _too_large(_: RequestEntityTooLarge) -> ResponseReturnValue:
    limit = current_app.config
    return _error("Upload too large", f"Send up to {limit['MAX_DOCUMENTS']} documents of up to {limit['MAX_UPLOAD_MB']:g} MB each. Go back and choose fewer or smaller files.", 413)


def _forbidden(_: Forbidden) -> ResponseReturnValue:
    return _error("Not allowed", "Your role does not open this page. Ask an admin if you need it.", 403)


def _not_found(_: NotFound) -> ResponseReturnValue:
    return _error("Page not found", "There is no page at this address.", 404)


def utc(moment: datetime | str, form: str = "%d %b %Y %H:%M") -> str:
    """A moment in UTC, as the pages say it is. A database gives it in its own server's time zone, which is
    UTC in the cloud but seldom on a developer's machine."""
    return (datetime.fromisoformat(moment) if isinstance(moment, str) else moment).astimezone(UTC).strftime(form)


def as_answer(text: str, evidence_ids: list[str]) -> Markup:
    """A chat answer in paragraphs and lists, its citations numbered. Models, and the answers worked out
    in code, mark a list with "- " or "1. ", and models what matters with "**": those are drawn as such.
    Whatever else a model writes stays text."""

    def shown(line: str) -> str:
        parts = re.split(r"\*\*(\S.*?)\*\*", line)  # every second one stood between asterisks
        return "".join(f"<strong>{with_refs(part, evidence_ids)}</strong>" if n % 2 else with_refs(part, evidence_ids) for n, part in enumerate(parts))

    def kind(line: str) -> str:
        found = _ITEM.match(line)
        return "p" if found is None else "ol" if found[1] else "ul"

    html = list[str]()
    for tag, group in groupby((line for line in text.splitlines() if line.strip()), key=kind):
        lines = list(group)
        if tag == "p":
            html += [f"<p>{shown(line)}</p>" for line in lines]
        else:
            first = _ITEM.match(lines[0])
            start = f' start="{int(first[1])}"' if first and first[1] else ""  # a list a sentence interrupts goes on where it was
            html.append(f"<{tag}{start}>{''.join(f'<li>{shown(_ITEM.sub("", line, count=1))}</li>' for line in lines)}</{tag}>")
    return Markup("".join(html))


def with_refs(text: str, evidence_ids: list[str]) -> Markup:
    """An answer with each evidence ID it cites in brackets as a small number: the bubble lists what
    the numbers stand for. A bracket that holds anything else stays as it is. Escaped: a model wrote it."""
    numbers = {evidence_id: number for number, evidence_id in enumerate(evidence_ids, 1)}

    def numbered(found: re.Match[str]) -> str:
        cited = [part.strip() for part in re.split(r"[,;]", found[1])]
        if not all(part in numbers for part in cited):
            return str(escape(found[0]))
        return "".join(f'<sup class="chat-ref" title="{escape(part)}">{numbers[part]}</sup>' for part in cited)

    pieces, end = [], 0
    for found in re.finditer(r"\s*\[([^\[\]\n]+)\]", text):
        pieces += [str(escape(text[end : found.start()])), numbered(found)]
        end = found.end()
    return Markup("".join([*pieces, str(escape(text[end:]))]))


def run_usage(summary: str | None) -> str:
    """A run's usage, as the audit log keeps it (JSON), in words: what is unknown is said, not
    shown as nothing."""
    try:
        usage = json.loads(summary or "")
        calls, tools = usage["llm_calls"], usage["tool_calls"]
    except ValueError, KeyError, TypeError:
        return (summary or "")[:80]
    text = f"{calls} model call{'' if calls == 1 else 's'}"
    if calls:
        tokens = usage["input_tokens"] + usage["output_tokens"]
        text += f" ({tokens:,} tokens, ${usage['cost_usd']:.4f}"
        unknown = [f"{usage[key]} without {what}" for key, what in (("calls_without_token_counts", "token counts"), ("calls_without_cost", "a cost")) if usage.get(key)]
        text += "".join(f"; {note}" for note in unknown) + ")"
    return f"{text}, {tools} tool call{'' if tools == 1 else 's'}, {usage['seconds']:g} s"
