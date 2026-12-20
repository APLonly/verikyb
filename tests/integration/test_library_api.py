"""The shared library through the real API: an admin uploads, the document is indexed in the
background and found by policy search, everyone signed in lists and downloads it (always as an
attachment), and only an admin uploads, indexes again or deletes."""

from collections.abc import Callable
from typing import Any

import pytest

from verikyb.api.routes.library import _safe_name
from verikyb.rag.retriever import PolicyIndex
from verikyb.services import Services

from ..Unit.test_policy_search import FakeEncoders

ADMIN = {"X-User-Id": "admin-1", "X-Persona": "admin"}
ANALYST = {"X-User-Id": "analyst-1", "X-Persona": "analyst"}
GUIDANCE = b"# Charges\n\nA charge over the shares must be reported to the reviewer within 21 days."


@pytest.fixture
def library_api(open_api: Callable[..., Any], services: Services) -> Any:
    services.encoders = FakeEncoders()  # type: ignore[misc]  # no model download
    return open_api()


def _upload(http: Any, content: bytes = GUIDANCE, filename: str = "charges.md", jurisdictions: tuple[str, ...] = ("GB",), headers: dict[str, str] = ADMIN) -> Any:
    return http.post("/admin/library", headers=headers, files={"file": (filename, content)}, data={"title": "Charges", "jurisdictions": list(jurisdictions)})


@pytest.mark.anyio
async def test_an_upload_is_indexed_in_the_background_and_found_by_policy_search(library_api: Any, services: Services) -> None:
    async with library_api as http:
        uploaded = await _upload(http)
        await library_api.app.state.indexer.wait()
        listed = (await http.get("/library", headers=ANALYST)).json()

    assert (uploaded.status_code, uploaded.json()["status"]) == (202, "indexing")  # the upload does not wait for it
    assert [(d["title"], d["status"], d["passages"]) for d in listed] == [("Charges", "indexed", 1)]
    hits = await PolicyIndex([], services.encoders, services.engine).search("charge over the shares", "GB")
    assert hits[0].chunk.document_id == listed[0]["document_id"]


@pytest.mark.anyio
async def test_everyone_signed_in_downloads_a_document_as_an_attachment(library_api: Any) -> None:
    async with library_api as http:
        document_id = (await _upload(http, filename="../evil/charges.md")).json()["document_id"]  # a path in the name is dropped
        downloaded = await http.get(f"/library/{document_id}/file", headers={"X-User-Id": "reviewer-1", "X-Persona": "reviewer"})

    assert downloaded.content == GUIDANCE
    assert downloaded.headers["content-disposition"] == 'attachment; filename="charges.md"'
    assert downloaded.headers["x-content-type-options"] == "nosniff"
    assert downloaded.headers["content-type"].startswith("text/markdown")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("content", "filename", "jurisdictions", "status", "detail"),
    [
        (b"x" * (26 * 1_048_576), "big.txt", ("GB",), 413, "over 25 MB"),
        (b"%PDF-1.7", "fine.docx", ("GB",), 422, "takes PDF, Markdown"),
        (GUIDANCE, "charges.md", ("FR",), 422, "say where the document applies"),
    ],
)
async def test_an_upload_the_library_cannot_take_is_refused_with_the_reason(library_api: Any, content: bytes, filename: str, jurisdictions: tuple[str, ...], status: int, detail: str) -> None:
    async with library_api as http:
        refused = await _upload(http, content, filename, jurisdictions)
        listed = (await http.get("/library", headers=ANALYST)).json()

    assert refused.status_code == status
    assert detail in refused.json()["detail"]
    assert listed == []


@pytest.mark.anyio
async def test_an_admin_indexes_again_and_deletes_and_a_deleted_document_is_gone(library_api: Any) -> None:
    async with library_api as http:
        document_id = (await _upload(http)).json()["document_id"]
        await library_api.app.state.indexer.wait()
        again = await http.post(f"/admin/library/{document_id}/reindex", headers=ADMIN)
        await library_api.app.state.indexer.wait()
        deleted = await http.delete(f"/admin/library/{document_id}", headers=ADMIN)
        gone = await http.get(f"/library/{document_id}/file", headers=ANALYST)
        listed = (await http.get("/library", headers=ANALYST)).json()

    assert (again.status_code, again.json()["status"]) == (202, "indexing")
    assert deleted.status_code == 204
    assert gone.status_code == 404
    assert listed == []


@pytest.mark.anyio
@pytest.mark.parametrize(("method", "path"), [("POST", "/admin/library"), ("POST", "/admin/library/library-x/reindex"), ("DELETE", "/admin/library/library-x")])
async def test_only_an_admin_changes_the_library(library_api: Any, method: str, path: str) -> None:
    async with library_api as http:
        refused = await http.request(method, path, headers=ANALYST)

    assert refused.status_code == 403


@pytest.mark.parametrize(("name", "safe"), [('odd "name".md', "odd name.md"), ("tab\there.txt", "tabhere.txt"), ("a\\b/c.pdf", "abc.pdf"), ('""', "document")])
def test_a_download_name_carries_no_quote_slash_or_control_character(name: str, safe: str) -> None:
    assert _safe_name(name) == safe
