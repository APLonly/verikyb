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
from verikyb.api.routes import customers, health, requests
from verikyb.api.worker import Worker
from verikyb.llm.gateway import LLM
from verikyb.services import Services
from verikyb.settings import Settings, get_settings
from verikyb.sources.news import NewsSearch


def create_app(settings: Settings | None = None, *, llm: LLM | None = None, services: Services | None = None, news: NewsSearch | None = None, today: date | None = None) -> FastAPI:
    """Tests pass their own settings, model, services, news search and date; the rest comes
    from the environment."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with open_pipeline(settings or get_settings(), llm=llm, services=services, news=news, today=today) as pipeline:
            app.state.pipeline, app.state.worker = pipeline, Worker(pipeline.load)
            try:
                yield
            finally:
                await app.state.worker.stop()

    app = FastAPI(title="VeriKYB API", version=__version__, lifespan=lifespan)
    if settings is not None:  # the routes read these settings too, not the environment's
        app.dependency_overrides[get_settings] = lambda: settings
    app.include_router(health.router)
    app.include_router(requests.router)
    app.include_router(customers.router)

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
