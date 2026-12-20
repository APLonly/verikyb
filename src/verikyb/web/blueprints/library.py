"""The shared document library: every signed-in user reads and downloads its documents; admins
upload, index again and delete them. The agents and the chat search the documents beside the policy
corpus (library.py)."""

from flask import Blueprint, abort, flash, make_response, redirect, render_template, request, url_for
from flask.typing import ResponseReturnValue
from flask_login import current_user

from verikyb.library import JURISDICTIONS
from verikyb.models import Persona
from verikyb.web.api_client import ApiRejectedError
from verikyb.web.users import require_sign_in, user_api

bp = Blueprint("library", __name__, url_prefix="/library")
bp.before_request(require_sign_in)


@bp.get("/")
def index() -> str:
    return render_template("library/index.html", documents=user_api().library(), jurisdictions=JURISDICTIONS)


@bp.get("/<document_id>/file")
def download(document_id: str) -> ResponseReturnValue:
    """Through the UI (the browser never talks to the API), always as an attachment."""
    content, content_type, filename = user_api().library_file(document_id)
    name = "".join(c for c in filename if c.isprintable() and c not in '"\\/') or "document"
    response = make_response(content)
    response.headers.update({"Content-Type": content_type, "Content-Disposition": f'attachment; filename="{name}"', "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})
    return response


@bp.post("/")
def upload() -> ResponseReturnValue:
    _admins_only()
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        flash("Not uploaded: choose a file.", "danger")
        return redirect(url_for(".index"))
    try:
        document = user_api().upload_library(upload.filename, upload.read(), request.form.getlist("jurisdictions"), request.form.get("title", ""), request.form.get("description", ""))
    except ApiRejectedError as error:
        flash(f"Not uploaded: {error.reason}", "danger")
    else:
        flash(f"{document.title} was uploaded and is being indexed; the agents and the chat can use it once it says indexed.", "success")
    return redirect(url_for(".index"))


@bp.post("/<document_id>/reindex")
def reindex(document_id: str) -> ResponseReturnValue:
    _admins_only()
    try:
        user_api().reindex_library(document_id)
    except ApiRejectedError as error:
        flash(f"Not done: {error.reason}", "danger")
    else:
        flash("Being indexed again.", "success")
    return redirect(url_for(".index"))


@bp.post("/<document_id>/delete")
def delete(document_id: str) -> ResponseReturnValue:
    """Needs the confirming box ticked: a deleted document is gone from search at once."""
    _admins_only()
    if request.form.get("confirm") != "yes":
        flash("Not deleted: tick the box to confirm.", "danger")
        return redirect(url_for(".index"))
    try:
        user_api().delete_library(document_id)
    except ApiRejectedError as error:
        flash(f"Not deleted: {error.reason}", "danger")
    else:
        flash("Deleted: the agents and the chat no longer find it.", "success")
    return redirect(url_for(".index"))


def _admins_only() -> None:
    if current_user.persona != Persona.ADMIN:
        abort(403)
