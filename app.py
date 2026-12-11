"""Web service: manage competitors, start checks, read reports."""

import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt
from markupsafe import Markup
from render import Render

from monitor import db

FLOW_NAME = "check_competitors"
WORKFLOW_SLUG = os.environ.get("WORKFLOW_SLUG", "")
USE_LOCAL_DEV = os.environ.get("RENDER_USE_LOCAL_DEV") == "true"
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_schema()
    yield


HERE = Path(__file__).parent
app = FastAPI(title="AI Competitor Monitor", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=str(HERE / "templates"))
basic_auth = HTTPBasic(auto_error=False)

# Briefings are Markdown from Claude. Raw HTML stays disabled, so page text can't inject markup.
_markdown = MarkdownIt("commonmark", {"html": False})
templates.env.filters["markdown"] = lambda text: Markup(_markdown.render(text or ""))
templates.env.filters["when"] = lambda dt: dt.strftime("%a %d %b, %H:%M") if dt else ""
templates.env.filters["short_url"] = lambda url: (
    (urlparse(url).netloc + urlparse(url).path).rstrip("/") if url else ""
)


def require_password(credentials: HTTPBasicCredentials | None = Depends(basic_auth)) -> None:
    """If APP_PASSWORD is set, ask for it (any username) before showing the app."""
    if not APP_PASSWORD:
        return
    if credentials is None or not secrets.compare_digest(
        credentials.password.encode(), APP_PASSWORD.encode()
    ):
        raise HTTPException(status_code=401, headers={"WWW-Authenticate": "Basic"})


protected = [Depends(require_password)]


# --- Talking to Render Workflows ---------------------------------------------

def start_flow_run(check_id: int) -> str:
    render = Render()  # reads RENDER_API_KEY from the environment
    if USE_LOCAL_DEV:
        # The local dev server starts flows through its task-run endpoint.
        run = render.workflows.start_task(FLOW_NAME, [check_id])
    else:
        run = render.workflows.start_flow(f"{WORKFLOW_SLUG}/{FLOW_NAME}", [check_id])
    return run.id


def refresh_from_render(check: dict) -> dict:
    """If the flow run failed or was canceled, record that on the check."""
    if check["status"] in db.TERMINAL_STATUSES or not check["flow_run_id"]:
        return check
    try:
        render = Render()
        if USE_LOCAL_DEV:
            details = render.workflows.get_task_run(check["flow_run_id"])
        else:
            details = render.workflows.get_flow_run(check["flow_run_id"])
    except Exception:  # status refresh is best effort
        return check
    status = details.status.value
    if status in ("failed", "canceled"):
        error = details.error if isinstance(details.error, str) else ""
        db.finish_check(check["id"], status, error=error or f"Flow run {status}.")
        return db.get_check(check["id"])
    return check


# --- Pages -------------------------------------------------------------------

@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


def page_context(**extra) -> dict:
    """Values every page uses for the masthead."""
    return {
        "today": datetime.now(timezone.utc).strftime("%A %d %B %Y"),
        "watch_count": len(db.list_competitors()),
        **extra,
    }


@app.get("/", response_class=HTMLResponse, dependencies=protected)
def index(request: Request):
    return templates.TemplateResponse(request, "index.html", page_context(
        competitors=db.list_competitors(),
        checks=db.list_checks(),
        latest=db.latest_briefing(),
        demo_version=db.demo_version(),
        workflow_ready=bool(WORKFLOW_SLUG) or USE_LOCAL_DEV,
    ))


@app.post("/competitors", dependencies=protected)
def add_competitor(name: str = Form(...), url: str = Form(...)):
    db.add_competitor(name.strip(), url.strip())
    return RedirectResponse("/", status_code=303)


@app.post("/competitors/demo", dependencies=protected)
def add_demo_competitor(request: Request):
    base = os.environ.get("RENDER_EXTERNAL_URL") or str(request.base_url).rstrip("/")
    db.add_competitor("Acme Cloud (demo)", f"{base}/demo/acme-pricing")
    return RedirectResponse("/", status_code=303)


@app.post("/competitors/{competitor_id}/delete", dependencies=protected)
def delete_competitor(competitor_id: int):
    db.delete_competitor(competitor_id)
    return RedirectResponse("/", status_code=303)


@app.post("/checks", dependencies=protected)
def start_check(simulate_failure: bool = Form(False), simulate_crash: bool = Form(False)):
    check_id = db.create_check(simulate_failure, simulate_crash)
    try:
        run_id = start_flow_run(check_id)
    except Exception as exc:
        db.finish_check(check_id, "failed", error=f"Could not start the workflow: {exc}")
    else:
        db.set_check_started(check_id, run_id)
    return RedirectResponse(f"/checks/{check_id}", status_code=303)


@app.get("/checks/{check_id}", response_class=HTMLResponse, dependencies=protected)
def show_check(request: Request, check_id: int):
    check = db.get_check(check_id)
    if check is None:
        raise HTTPException(status_code=404)
    check = refresh_from_render(check)
    running = check["status"] not in db.TERMINAL_STATUSES
    return templates.TemplateResponse(request, "check.html", page_context(
        check=check,
        running=running,
        progress=db.check_progress(check_id) if running else None,
    ))


# --- Demo competitor page (public, so the workflow can fetch it) -------------

@app.get("/demo/acme-pricing", response_class=HTMLResponse)
def demo_pricing(request: Request):
    return templates.TemplateResponse(request, "demo_pricing.html", {"version": db.demo_version()})


@app.post("/demo/toggle", dependencies=protected)
def toggle_demo():
    db.toggle_demo_version()
    return RedirectResponse("/", status_code=303)
