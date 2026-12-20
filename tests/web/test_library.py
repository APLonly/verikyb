"""The library's page, on the real API: everyone signed in reads and downloads its documents;
admins upload, index again and delete, and anyone else is refused before the API is asked."""

import time
from io import BytesIO

import pytest
from flask.testing import FlaskClient

from verikyb.web.api_client import ApiClient

from .conftest import csrf_token, sign_in

GUIDANCE = b"# Charges\n\nA charge over the shares must be reported to the reviewer within 21 days."


def _upload(web: FlaskClient, content: bytes = GUIDANCE, filename: str = "charges.md", jurisdictions: tuple[str, ...] = ("GB",)) -> str:
    answered = web.post("/library/", data={"file": (BytesIO(content), filename), "title": "Charges", "jurisdictions": list(jurisdictions), "csrf_token": csrf_token(web)}, content_type="multipart/form-data", follow_redirects=True)
    return answered.text


def _indexed(api: ApiClient, title: str = "Charges") -> str:
    """Waits for the background indexing; returns the document's ID."""
    reader = api.acting_as("analyst-1", "analyst")  # type: ignore[arg-type]
    for _ in range(100):
        documents = {d.title: d for d in reader.library()}
        if title in documents and documents[title].status != "indexing":
            return documents[title].document_id
        time.sleep(0.05)
    raise AssertionError(f"{title} was never indexed")


def test_an_admin_uploads_and_everyone_reads_and_downloads(web: FlaskClient, api: ApiClient) -> None:
    uploaded = _upload(sign_in(web, "admin-1"))
    document_id = _indexed(api)

    page = sign_in(web, "analyst-1").get("/library/").text
    downloaded = web.get(f"/library/{document_id}/file")

    assert "Charges was uploaded and is being indexed" in uploaded
    assert "Indexed</span> 1 passage" in page
    assert "Upload a document" not in page  # an analyst reads, never uploads
    assert downloaded.data == GUIDANCE
    assert downloaded.headers["Content-Disposition"] == 'attachment; filename="charges.md"'
    assert downloaded.headers["X-Content-Type-Options"] == "nosniff"


def test_an_upload_the_library_refuses_comes_back_with_the_reason(web: FlaskClient) -> None:
    refused = _upload(sign_in(web, "admin-1"), filename="notes.docx")

    assert "Not uploaded: notes.docx: the library takes PDF, Markdown (.md) or text (.txt) files" in refused


def test_an_admin_indexes_again_and_deletes_only_once_confirmed(web: FlaskClient, api: ApiClient) -> None:
    _upload(sign_in(web, "admin-1"))
    document_id = _indexed(api)

    again = web.post(f"/library/{document_id}/reindex", data={"csrf_token": csrf_token(web)}, follow_redirects=True)
    _indexed(api)
    kept = web.post(f"/library/{document_id}/delete", data={"csrf_token": csrf_token(web)}, follow_redirects=True)
    deleted = web.post(f"/library/{document_id}/delete", data={"confirm": "yes", "csrf_token": csrf_token(web)}, follow_redirects=True)

    assert "Being indexed again." in again.text
    assert "Not deleted: tick the box to confirm." in kept.text
    assert "Deleted: the agents and the chat no longer find it." in deleted.text
    assert "The library is empty." in deleted.text


@pytest.mark.parametrize(("path", "form"), [("/library/", {}), ("/library/library-x/reindex", {}), ("/library/library-x/delete", {"confirm": "yes"})])
def test_anyone_but_an_admin_is_refused_before_the_api_is_asked(web: FlaskClient, path: str, form: dict[str, str]) -> None:
    refused = sign_in(web, "reviewer-1").post(path, data=form | {"csrf_token": csrf_token(web)})

    assert refused.status_code == 403


def test_every_signed_in_user_sees_the_library_in_the_header(web: FlaskClient) -> None:
    assert 'href="/library/"' in sign_in(web, "reviewer-1").get("/").text
    assert web.get("/library/").status_code == 200


def test_a_visitor_is_sent_to_sign_in_first(web: FlaskClient) -> None:
    assert web.get("/library/").status_code == 302


def test_a_library_upload_has_its_own_size_limit_and_every_other_form_keeps_the_sites(api: ApiClient) -> None:
    from verikyb.web.app import create_app

    from .conftest import WEB_SETTINGS

    app = create_app(WEB_SETTINGS.model_copy(update={"max_upload_mb": 0.1, "library_max_mb": 3}), api_client=api)
    two_mb = b"# Big\n\n" + b"A sentence about charges. " * 80_000
    with app.test_client() as web:
        sign_in(web, "admin-1")
        taken = _upload(web, content=two_mb, filename="big.md")
        too_big = web.post("/library/", data={"file": (BytesIO(two_mb * 3), "bigger.md"), "jurisdictions": ["GB"], "csrf_token": csrf_token(web)}, content_type="multipart/form-data")
        elsewhere = web.post("/due-diligence/", data={"customer_name": "X", "jurisdiction": "GB", "documents": (BytesIO(two_mb), "a.pdf"), "csrf_token": csrf_token(web)}, content_type="multipart/form-data")

    assert "was uploaded and is being indexed" in taken  # 2 MB: within the library's 3 MB
    assert too_big.status_code == 413  # 6 MB, past the 3 MB and the form's 1 MB allowance: refused unread
    assert elsewhere.status_code == 413  # the due diligence form keeps its 0.5 MB, whatever the library takes
