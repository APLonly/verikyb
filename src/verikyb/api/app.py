"""The FastAPI service: the pipeline behind HTTP, for the web UI.

Run with `uvicorn verikyb.api.app:create_app --factory`. The pipeline is opened once, for the life
of the process, and requests run on the background worker.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from verikyb import __version__
from verikyb.agents.runner import InvalidAnswerError, NotFoundError, WrongStepError, open_pipeline
from verikyb.api.auth import RequireToken
from verikyb.api.routes import chat, customers, health, requests
from verikyb.api.worker import Worker
from verikyb.chat.assistant import ChatAssistant
from verikyb.chat.history import ChatHistory
from verikyb.ingestion.pii import mask_logs
from verikyb.llm.gateway import LLM, StreamingLLM
from verikyb.observability.tracing import configure_tracing, reset_tracing
from verikyb.services import Services
from verikyb.settings import Settings, get_settings
from verikyb.sources.news import NewsSearch


def create_app(settings: Settings | None = None, *, llm: LLM | None = None, services: Services | None = None, news: NewsSearch | None = None, today: date | None = None) -> FastAPI:
    """Tests pass their own settings, model, services, news search and date; the rest comes
    from the environment."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        resolved = settings or get_settings()
        shared = services or Services.from_settings(resolved)  # the chat's evidence search shares the pipeline's models
        mask_logs(shared.pii)  # every log line, uvicorn's included, at any level
        configure_tracing(resolved)  # to Langfuse with both keys; nowhere without them
        try:
            async with open_pipeline(resolved, llm=llm, services=shared, news=news, today=today) as pipeline:
                history = ChatHistory(shared.engine)  # the same database as the pipeline
                chat_model = pipeline.deps.llm if isinstance(pipeline.deps.llm, StreamingLLM) else None  # one that cannot stream: answers list the closest evidence
                app.state.pipeline, app.state.worker = pipeline, Worker(pipeline.load)
                app.state.assistant = ChatAssistant(chat_model, shared.evidence, history, shared.injection, shared.thresholds.guardrails.injection_score)
                try:
                    yield
                finally:
                    await app.state.worker.stop()
                    history.close()
        finally:
            reset_tracing()  # sends what is pending
            if services is None:  # what this opened, it closes; the caller closes its own
                await shared.aclose()

    app = FastAPI(title="VeriKYB API", version=__version__, lifespan=lifespan)
    if settings is not None:  # the routes read these settings too, not the environment's
        app.dependency_overrides[get_settings] = lambda: settings
    if token := (settings or get_settings()).api_token:  # the UI's token, in front of everything else
        app.add_middleware(RequireToken, token=token.get_secret_value())
    app.include_router(health.router)
    app.include_router(requests.router)
    app.include_router(customers.router)
    app.include_router(chat.router)

    @app.exception_handler(NotFoundError)
    async def not_found(_: Request, error: NotFoundError) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=status.HTTP_404_NOT_FOUND)

    @app.exception_handler(WrongStepError)
    async def wrong_step(_: Request, error: WrongStepError) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=status.HTTP_409_CONFLICT)

    @app.exception_handler(InvalidAnswerError)
    async def invalid_answer(_: Request, error: InvalidAnswerError) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=status.HTTP_422_UNPROCESSABLE_CONTENT)

    return app
