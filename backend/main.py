import logging
import os
from contextlib import asynccontextmanager

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from api.routes import router as rest_router
from api.ws import router as ws_router
from db.database import engine, init_db

logger = logging.getLogger(__name__)

# Initialize Sentry as early as possible. Disabled (with a warning) when no DSN
# is configured so the app still runs locally / in environments without Sentry.
if os.getenv("SENTRY_DSN"):
    sentry_sdk.init(
        dsn=os.getenv("SENTRY_DSN"),
        environment=os.getenv("SENTRY_ENVIRONMENT", "production"),
        traces_sample_rate=float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.1")),
        data_collection={
            # SQL parameters and locals can hold chat text and reconnect tokens
            "database_query_data": False,
            "stack_frame_variables": {"mode": "denylist"},
        },
        # Not auto-enabled: report ERROR logs (uvicorn, asyncio tasks) as events
        integrations=[LoggingIntegration(level=None, event_level=logging.ERROR)],
    )
    logger.info(
        "Sentry initialized (environment=%s)",
        os.getenv("SENTRY_ENVIRONMENT", "production"),
    )
else:
    logger.warning("SENTRY_DSN not set — Sentry error reporting is disabled")

FRONTEND_DIR = os.path.join(os.path.dirname(__file__), "..", "frontend")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    yield
    # Close pooled aiosqlite connections; their threads are non-daemon and
    # otherwise keep the process alive after shutdown.
    await engine.dispose()


app = FastAPI(title="PokerNightCap", lifespan=lifespan)

app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")

app.include_router(rest_router)
app.include_router(ws_router)
