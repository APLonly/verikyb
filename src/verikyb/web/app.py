"""Flask UI: server-rendered pages that call the FastAPI service and hold no AI logic.

Run with `uv run flask --app verikyb.web.app:create_app run --port 5000`.
"""

import secrets

from flask import Flask, render_template
from flask.typing import ResponseReturnValue
from flask_wtf.csrf import CSRFError, CSRFProtect
from jinja2 import ChoiceLoader, PackageLoader, PrefixLoader, StrictUndefined

from verikyb.settings import Settings, get_settings
from verikyb.web.api_client import EXTENSION_KEY, ApiClient
from verikyb.web.blueprints import auth, home
from verikyb.web.users import login_manager

SETTINGS_KEY = "verikyb_settings"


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
    )
    app.extensions[SETTINGS_KEY] = settings
    app.extensions[EXTENSION_KEY] = api_client or ApiClient.from_settings(settings)
    CSRFProtect(app)  # every POST, PUT, PATCH and DELETE needs the token, as a form field or the X-CSRFToken header
    login_manager.init_app(app)
    app.register_blueprint(home.bp)
    app.register_blueprint(auth.bp)
    app.register_error_handler(CSRFError, _csrf_failed)
    return app


def _secret_key(app: Flask, settings: Settings) -> str:
    """From the settings, so sessions survive a restart and every UI process accepts them; without
    one, a random key for this process only."""
    if settings.web_secret_key:
        return settings.web_secret_key.get_secret_value()
    app.logger.warning("VERIKYB_WEB_SECRET_KEY is not set: sessions end when the UI restarts")
    return secrets.token_hex(32)


def _csrf_failed(error: CSRFError) -> ResponseReturnValue:
    message = "This form has expired or did not come from this site. Go back, reload the page and try again."
    return render_template("error.html", title="Form not accepted", message=message), 400
