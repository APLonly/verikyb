"""The shared document library: everyone signed in lists and downloads its documents; admins upload,
index again and delete them. Uploads are indexed in the background (library.py)."""

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile, status

from verikyb.api.dependencies import Admin, Anyone, SettingsDep
from verikyb.api.schemas import ErrorResponse
from verikyb.library import LibraryDocument, LibraryError, LibraryIndexer, LibraryStore

router = APIRouter(
    tags=["library"],
    responses={
        401: {"model": ErrorResponse, "description": "No valid API token (when one is set), or no active account acting"},
        403: {"model": ErrorResponse, "description": "The persona may not do this"},
    },
)
NOT_IN_LIBRARY: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse, "description": "No such document in the library"}}
UPLOAD_REFUSED: dict[int | str, dict[str, Any]] = {
    413: {"model": ErrorResponse, "description": "The file is larger than the library takes"},
    422: {"model": ErrorResponse, "description": "Not a file the library takes, or no jurisdiction given"},
}


def _store(request: Request) -> LibraryStore:
    store: LibraryStore = request.app.state.library
    return store


def _indexer(request: Request) -> LibraryIndexer:
    indexer: LibraryIndexer = request.app.state.indexer
    return indexer


@router.get("/library", response_model=list[LibraryDocument], summary="Every document in the library, newest first")
def documents(_: Anyone, request: Request) -> list[LibraryDocument]:
    return _store(request).all()


@router.get("/library/{document_id}/file", summary="A library document's file", response_class=Response, responses={200: {"content": {"application/pdf": {}, "text/plain": {}}}, **NOT_IN_LIBRARY})
def document_file(_: Anyone, document_id: str, request: Request) -> Response:
    """Always as an attachment, never shown in the page: an uploaded file must not run as this site."""
    try:
        document, content = _store(request).file(document_id)
    except LibraryError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
    headers = {"Content-Disposition": f'attachment; filename="{_safe_name(document.filename)}"', "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"}
    return Response(content, media_type=document.content_type, headers=headers)


@router.post("/admin/library", response_model=LibraryDocument, status_code=status.HTTP_202_ACCEPTED, responses=UPLOAD_REFUSED, summary="Upload a document, indexed in the background")
async def upload(
    actor: Admin,
    request: Request,
    settings: SettingsDep,
    file: Annotated[UploadFile, File(description="PDF, Markdown (.md) or text (.txt)")],
    jurisdictions: Annotated[list[str], Form(description="GB, IN or international (one or more)")],
    title: Annotated[str, Form(max_length=300)] = "",
    description: Annotated[str, Form(max_length=2000)] = "",
) -> LibraryDocument:
    limit = int(settings.library_max_mb * 1_048_576)
    content = await file.read(limit + 1)  # one byte past the limit is enough to know: never the whole of a huge file
    if len(content) > limit:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, f"{file.filename} is over {settings.library_max_mb:g} MB, the most the library takes")
    try:
        document = await asyncio.to_thread(_store(request).add, title=title, description=description, filename=file.filename or "upload", content=content, jurisdictions=jurisdictions, by=actor.user_id, max_bytes=limit)
    except LibraryError as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error)) from error
    _indexer(request).start(document.document_id)
    return document


@router.post("/admin/library/{document_id}/reindex", response_model=LibraryDocument, status_code=status.HTTP_202_ACCEPTED, responses=NOT_IN_LIBRARY, summary="Index a document again (after a failure, say)")
async def reindex(_: Admin, document_id: str, request: Request) -> LibraryDocument:
    """An async route: indexing starts on the API's event loop. The quick database calls go to a
    thread, so they never hold the loop up."""
    try:
        document = await asyncio.to_thread(_store(request).mark_indexing, document_id)
    except LibraryError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
    _indexer(request).start(document_id)
    return document  # as this request left it: indexing


@router.delete("/admin/library/{document_id}", status_code=status.HTTP_204_NO_CONTENT, responses=NOT_IN_LIBRARY, summary="Take a document out of the library and of search")
def remove(actor: Admin, document_id: str, request: Request) -> Response:
    try:
        _store(request).delete(document_id, by=actor.user_id)
    except LibraryError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _safe_name(filename: str) -> str:
    """The file name for the download header: no quotes, slashes or control characters."""
    return "".join(c for c in filename if c.isprintable() and c not in '"\\/') or "document"
