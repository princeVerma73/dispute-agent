"""main.py — Lightweight FastAPI entrypoint mounting routers, static UI, and lifespan hooks."""

from __future__ import annotations

from dotenv import load_dotenv

load_dotenv(override=False)

import logging
import os
import urllib.request
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.agent.core import process_dispute_message  # noqa: F401 - re-exported for test/eval monkeypatching
from app.agent.services import get_payswift_url
from app.db.seed import seed_database
from app.db.session import SessionLocal  # noqa: F401 - re-exported for test monkeypatching
from app.routers.chat import receive_message, router as chat_router  # noqa: F401
from app.routers.demo import router as demo_router
from app.routers.ops import router as ops_router
from app.services.streaming import MessageRequest  # noqa: F401

logger = logging.getLogger(__name__)


def _ensure_local_payswift_running() -> None:
    """If PAYSWIFT_BASE_URL points to local port 8081 and isn't running, start it in a daemon thread."""
    url = get_payswift_url()
    probe_url = url.replace("://localhost:", "://127.0.0.1:")
    if not (probe_url.startswith("http://127.0.0.1:8081") or probe_url.startswith("http://0.0.0.0:8081")):
        return
    try:
        with urllib.request.urlopen("http://127.0.0.1:8081/health", timeout=0.5) as resp:
            if resp.status == 200:
                return
    except Exception:
        pass
    try:
        from payswift.main import start_payswift_background

        start_payswift_background(host="127.0.0.1", port=8081)
    except Exception as e:
        logger.warning(f"Could not start embedded PaySwift background server: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Ensures database tables are created/seeded and local PaySwift fallback is active on startup."""
    try:
        seed_database()
    except Exception as e:
        logger.warning(f"Database auto-seeding notice: {e}")
    _ensure_local_payswift_running()
    yield


app = FastAPI(title="DisputeAgent API", lifespan=lifespan)

ui_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "ops-ui")
if os.path.exists(ui_dir):
    app.mount("/ui", StaticFiles(directory=ui_dir, html=True), name="ui")


@app.get("/", include_in_schema=False)
def root_redirect():
    return RedirectResponse(url="/ui/")


app.include_router(demo_router)
app.include_router(chat_router)
app.include_router(ops_router)
