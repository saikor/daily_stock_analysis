"""On-demand, loopback-only runner for the local notebook and its archived reports."""

import argparse
import asyncio
from contextlib import asynccontextmanager
from time import monotonic
import webbrowser

from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware
import uvicorn

from api.middlewares.auth import add_auth_middleware
from api.middlewares.error_handler import add_error_handlers
from api.middlewares.security_guard import add_guard_middleware
from api.v1.endpoints import board_practice, board_review

PATH = "/api/v1/board-practice/book"


def create_app(lifespan=None):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.include_router(board_practice.router, prefix="/api/v1/board-practice")
    app.include_router(board_review.router, prefix="/api/v1/board-review")
    add_auth_middleware(app)
    add_guard_middleware(app)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
    add_error_handlers(app)
    app.state.last_request = monotonic()

    @app.middleware("http")
    async def activity(request, call_next):
        app.state.last_request = monotonic()
        return await call_next(request)

    @app.get("/")
    def home():
        return RedirectResponse(PATH)

    return app


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--open", action="store_true", help="Open the notebook in your browser after startup")
    parser.add_argument("--idle-minutes", type=int, default=60, help="Exit after this many idle minutes, 0 disables")
    args = parser.parse_args(argv)
    if args.idle_minutes < 0:
        parser.error("Expected a non-negative idle timeout")
    url = f"http://127.0.0.1:8765{PATH}"

    async def supervise(app):
        while not server.started:
            await asyncio.sleep(0.1)
        print(f"Practice notebook: {url}", flush=True)
        if args.open:
            await asyncio.to_thread(webbrowser.open, url)
        while args.idle_minutes:
            await asyncio.sleep(10)
            if monotonic() - app.state.last_request >= args.idle_minutes * 60:
                server.should_exit = True
                return

    @asynccontextmanager
    async def lifespan(app):
        timer = asyncio.create_task(supervise(app))
        try:
            yield
        finally:
            timer.cancel()

    server = uvicorn.Server(uvicorn.Config(
        create_app(lifespan), host="127.0.0.1", port=8765, proxy_headers=False, access_log=False,
    ))
    server.run()


if __name__ == "__main__":
    main()
