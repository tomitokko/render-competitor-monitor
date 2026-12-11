"""Render Workflows definitions for the AI Competitor Monitor.

On Render:   python workflow.py
Locally:     render workflows dev -- python workflow.py
"""

import logging
import os

from render import FlowContext, Retry, TaskContext, Workflows
from render.client.errors import StepError

from monitor import compare, db, scrape, summarize

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("competitor-monitor")

app = Workflows()


# --- Tasks: each run gets its own instance and its own retries ---------------

@app.task(retry=Retry(max_retries=3, wait_duration_ms=2000, backoff_scaling=2), timeout_seconds=120)
def fetch_page(ctx: TaskContext, check_id: int, competitor: dict) -> dict:
    """Fetch one competitor page and store it as a snapshot."""
    result = {"competitor_id": competitor["id"], "name": competitor["name"], "url": competitor["url"]}
    log.info("[fetch_page] %s: fetching %s", competitor["name"], competitor["url"])

    if db.claim_simulated_failure(check_id):
        log.warning("[fetch_page] Simulated network failure. Render will retry this task on a fresh instance.")
        raise ConnectionError(f"Simulated network failure while fetching {competitor['url']}")

    try:
        if not scrape.is_allowed(competitor["url"]):
            return {**result, "status": "skipped", "reason": "robots.txt does not allow this page"}
        text = scrape.fetch_text(competitor["url"])
    except scrape.SkipPage as exc:  # not worth retrying
        log.info("[fetch_page] %s: skipped (%s)", competitor["name"], exc)
        return {**result, "status": "skipped", "reason": str(exc)}

    db.save_snapshot(check_id, competitor["id"], text, scrape.content_hash(text))
    log.info("[fetch_page] %s: saved snapshot (%d characters)", competitor["name"], len(text))
    return {**result, "status": "fetched"}


@app.task(retry=Retry(max_retries=2, wait_duration_ms=3000, backoff_scaling=2), timeout_seconds=300)
def summarize_changes(ctx: TaskContext, changes: list[dict]) -> dict:
    """Ask Claude for a short briefing on what changed."""
    log.info("[summarize_changes] summarizing %d changed page(s)",
             sum(1 for c in changes if c["status"] == "changed"))
    return summarize.summarize(changes)


# --- Steps: plain functions that run inside the flow's own instance ----------

def compare_snapshots(check_id: int, fetched: list[dict]) -> list[dict]:
    if db.claim_simulated_crash(check_id):
        log.warning("[compare_snapshots] Simulated crash: killing this instance mid-flow.")
        os._exit(1)

    changes = []
    for item in fetched:
        base = {"name": item["name"], "url": item["url"]}
        if item["status"] != "fetched":
            changes.append({**base, "status": "skipped", "reason": item.get("reason", ""),
                            "added": [], "removed": [], "truncated": False})
            continue
        previous, current = db.snapshot_pair(check_id, item["competitor_id"])
        changes.append({**base, **compare.diff_texts(previous, current)})
    log.info("[compare_snapshots] compared %d page(s)", len(changes))
    return changes


# --- The flow: a durable sequence of steps and task runs ---------------------

@app.flow(timeout_seconds=1800)
async def check_competitors(ctx: FlowContext, check_id: int) -> dict:
    # Code out here runs again on every replay. Work inside ctx.step() and
    # ctx.invoke() runs once: Render records the result and reuses it.
    log.info("[flow] Check #%s: attempt started. Finished steps come from Render's record.", check_id)

    targets = await ctx.step("load_targets", db.load_targets)

    fetched = []
    for competitor in targets:
        fetched.append(await ctx.invoke(fetch_page, check_id, competitor))

    changes = await ctx.step(
        "compare_snapshots", compare_snapshots, check_id, fetched,
        retry=Retry(max_retries=2, wait_duration_ms=1000),
    )

    try:
        result = await ctx.invoke(summarize_changes, changes)
    except StepError:
        log.warning("[flow] AI summary failed after all retries. Saving a plain diff instead.")
        result = await ctx.step("plain_summary", summarize.plain_summary, changes)

    await ctx.step("save_report", db.finish_check, check_id, "succeeded",
                   result["summary"], result["source"], changes)

    changed = sum(1 for c in changes if c["status"] == "changed")
    log.info("[flow] Check #%s done: %d page(s), %d changed.", check_id, len(targets), changed)
    return {"check_id": check_id, "pages": len(targets), "changed": changed}


if __name__ == "__main__":
    app.start()
