# AI Competitor Monitor (Render Workflows + Python + Postgres)

Add your competitors' public pricing or product pages. Each check fetches every page, compares it with the last snapshot, and has Claude write a short briefing on what changed.

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/tomitokko/render-competitor-monitor)

This project accompanies a video sponsored by Render.

## How it works

```
Web service (FastAPI)  --start_flow-->  Workflow: check_competitors (flow)
        |                                   |- step   load_targets        (reads Postgres)
        |                                   |- task   fetch_page x N      (own instance, retries)
        |                                   |- step   compare_snapshots   (line diff)
        |                                   |- task   summarize_changes   (Claude, own instance)
        |                                   '- step   save_report         (writes Postgres)
        '------------ reads reports ----------------> Postgres
```

Everything is defined in [`render.yaml`](render.yaml): one web service, one workflow and one Postgres database on a private network.

- **Tasks** (`@app.task`) run on their own instance with their own retry settings. `fetch_page` retries up to 3 times with backoff.
- **Steps** (`ctx.step`) run inside the flow, and Render records each result.
- **The flow** (`@app.flow`) is durable. If its instance is interrupted, or while it waits on a task, Render replays it from the top on a new instance and reuses every recorded step and task result, so finished work is not done twice.

The "Run a check" panel has two drills to watch this happen:

- **Failure drill**: the first page fetch raises an error, and Render retries the task on a fresh instance.
- **Crash drill**: the instance running the flow exits during `compare_snapshots`. The flow replays without fetching any page again.

## Deploy

1. Fork or push this repo to GitHub.
2. In the Render Dashboard, click **New > Blueprint** and pick the repo (or use the button above).
3. Fill in the secrets Render asks for:
   - `RENDER_API_KEY`: an API key from **Account Settings > API Keys**. The web service uses it to start workflow runs.
   - `ANTHROPIC_API_KEY`: for the AI briefing. Without it, reports show a plain diff.
   - `APP_PASSWORD` (optional): protects the dashboard with a password (any username).
4. Open the web service URL, click **Or add the demo competitor, Acme Cloud**, and run a check.

## Try it

1. Run a check. The first one saves a baseline.
2. Click **Change Acme's prices**, then run another check. The briefing explains the price change.
3. Tick the simulation boxes and watch the runs in your workflow's **Runs** tab in the Render Dashboard.

## Local development

You need Python 3.11+, a Postgres database and the [Render CLI](https://render.com/docs/cli) (2.42.0 or later).

```bash
pip install -r requirements.txt
cp .env.example .env   # then edit DATABASE_URL
set -a; source .env; set +a

# Terminal 1: run the workflow on Render's local dev server
render workflows dev -- python workflow.py

# Terminal 2: run the web service
uvicorn app:app --reload --port 8000
```

## Notes

- Pages are fetched only from public hosts, and `robots.txt` is respected.
- The demo competitor page (`/demo/acme-pricing`) is served by this app, so you can change it on cue.
- Claude model: `claude-opus-5-5` (set `CLAUDE_MODEL` to change it).
