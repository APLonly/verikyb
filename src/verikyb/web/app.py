"""Flask UI: server-rendered pages that call the FastAPI service and hold no AI logic.

Run with `uv run flask --app verikyb.web.app:create_app run --port 5000`.
"""

import secrets

from flask import Flask, current_app, render_template
from flask.typing import ResponseReturnValue
from flask_wtf.csrf import CSRFError, CSRFProtect
from jinja2 import ChoiceLoader, PackageLoader, PrefixLoader, StrictUndefined
from werkzeug.exceptions import NotFound, RequestEntityTooLarge

from verikyb.settings import Settings, get_settings
from verikyb.web.api_client import EXTENSION_KEY, ApiClient, ApiRejectedError, ApiUnavailableError
from verikyb.web.blueprints import auth, chat, customers, due_diligence, home
from verikyb.web.users import login_manager

SETTINGS_KEY = "verikyb_settings"
FORM_ALLOWANCE = 1024 * 1024  # the form's other fields and the multipart framing, beside the documents


def create_app(settings: Settings | None = None, *, api_client: ApiClient | None = None) -> Flask:
    """Tests pass their own settings, or an ApiClient wired straight to the FastAPI app instead of over the network; otherwise both come from the environment."""
    settings = settings or get_settings()
    app = Flask(__name__)
    app.jinja_env.undefined = StrictUndefined  # a field a template names that the data lacks fails loudly, never renders blank
    assert app.jinja_env.loader is not None
    # The report document lives with the PDF that shares its view model: "reports/report.html".
    app.jinja_env.loader = ChoiceLoader([app.jinja_env.loader, PrefixLoader({"reports": PackageLoader("verikyb.reports", "templates")})])
    app.config.update(
        SECRET_KEY=_secret_key(app, settings),  # signs the session cookie and the CSRF tokens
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
    CSRFProtect(app)  # every POST, PUT, PATCH and DELETE needs the token, as a form field or the X-CSRFToken header
    login_manager.init_app(app)
    for blueprint in (home.bp, auth.bp, due_diligence.bp, customers.bp, chat.bp):
        app.register_blueprint(blueprint)
    app.register_error_handler(CSRFError, _csrf_failed)
    app.register_error_handler(ApiUnavailableError, _api_unavailable)
    app.register_error_handler(ApiRejectedError, _api_rejected)
    app.register_error_handler(RequestEntityTooLarge, _too_large)
    app.register_error_handler(NotFound, _not_found)
    return app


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
    """The API's own reason and status: a request that does not exist is a real 404 here too."""
    return _error("Not possible", error.reason, error.status_code)


def _too_large(_: RequestEntityTooLarge) -> ResponseReturnValue:
    limit = current_app.config
    return _error("Upload too large", f"Send up to {limit['MAX_DOCUMENTS']} documents of up to {limit['MAX_UPLOAD_MB']:g} MB each. Go back and choose fewer or smaller files.", 413)


def _not_found(_: NotFound) -> ResponseReturnValue:
    return _error("Page not found", "There is no page at this address.", 404)
