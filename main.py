"""
main.py — FastAPI application entrypoint (Vercel deployment target).

All business logic lives in routers/, services/, and jobs/.
This file only wires them together.
"""

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv

load_dotenv()

# Sandbox accounts: provider requests carrying an sbx_ credential are answered in-process
# (sandbox/routing.py). A no-op for every other request.
import sandbox

sandbox.install()

from core.config import CORS_ORIGINS, CORS_ORIGIN_REGEX
from middleware.etag import ETagMiddleware
from middleware.token_refresh import TokenRefreshMiddleware
from jobs.scheduler import start_background_jobs, stop_background_jobs
from jobs.cache_jobs import populate_cache_for_existing_groups
from dependencies import get_mongo_client
from core.mongo_client import get_shared_mongo_client, close_shared_mongo_client

from routers import auth, ghl, meta, hotprospector, client_groups, leads, settings, alerts, admin, admin_console, chat, metrics, cron, webhooks, call_logs, call_analysis, mcp_tokens, mcp_activity, mcp_oauth, ai_credentials, slack, slack_events, slack_interactions, waitlist, dashboard, onboarding, client_notes, tracking, attribution, report_designer, dashboards, agents, slack_reports, creatives, agent_stock, sub_agents, context, team, team_setup
from routers import affiliates
from routers import intake as intake_router
from routers import admin_intake as admin_intake_router
from billing import router as billing_router
from credits import router as credits_router
from routers import sandbox as sandbox_router

from ai.mcp import mcp, mcp_app

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# ── Lifespan ─────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Startup.

    On Vercel this runs on every cold container, in front of the request that
    woke it — so it does as close to nothing as possible. Index creation and
    the cache backfill both moved out to crons; what's left is warming the
    Mongo client, which is the one thing the first request genuinely needs.
    """
    on_vercel = bool(os.getenv("VERCEL"))

    get_shared_mongo_client()  # warm the process-wide client every request shares

    if not on_vercel:
        # One long-lived process serves everything locally, so the few seconds
        # this costs are paid once at boot rather than on every cold start,
        # and it saves remembering to run the script after adding an index.
        # On Vercel the daily /api/cron/ensure-indexes does it instead.
        from core.indexes import ensure_indexes

        async with get_mongo_client() as client:
            await ensure_indexes(client)

        # Fills in groups that have no cache yet. On Vercel the per-minute
        # meta/ghl/hp ticks already claim them — schedule_stale_groups treats
        # a missing last_*_refresh as infinitely stale — so running this here
        # would only duplicate that work inside a container that may be frozen
        # mid-flight anyway.
        asyncio.create_task(populate_cache_for_existing_groups())
    else:
        # APScheduler is only suitable for long-lived processes (Azure App
        # Service, bare VM, Docker, etc.). On Vercel's serverless runtime it's
        # unreliable because containers are recycled — Vercel cron endpoints in
        # routers/cron.py take over scheduling there.
        logger.info("Detected VERCEL runtime — skipping APScheduler (Vercel crons drive refreshes)")

    logger.info("Server started")

    yield

    await close_shared_mongo_client()
    if not os.getenv("VERCEL"):
        stop_background_jobs()
    logger.info("Server stopped")


@asynccontextmanager
async def combined_lifespan(app: FastAPI):
    """Runs both the app's own lifespan and the mounted FastMCP app's lifespan.

    FastMCP's Streamable HTTP session manager only starts inside its own
    lifespan context — mounting mcp_app without wiring this in raises
    "Task group is not initialized" on the first request to /mcp.
    """
    async with lifespan(app):
        async with mcp_app.lifespan(app):
            yield


# ── App ──────────────────────────────────────────────────────────────────────

app = FastAPI(lifespan=combined_lifespan)

# Middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_origin_regex=CORS_ORIGIN_REGEX or None,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # GETs no longer preflight at all (the dashboard stopped sending headers
    # that made them non-simple), but mutations still must: PUT/PATCH/DELETE
    # are never simple, and a JSON body is never a safelisted content type.
    # Starlette caches those for 600s by default. 7200 is the ceiling Chromium
    # honours, and the answer doesn't change between deploys.
    max_age=7200,
)
app.add_middleware(TokenRefreshMiddleware)

# Registered last, so it is the outermost: Starlette runs user middleware in
# reverse of registration order. That is the right place for it — it sees the
# finished response, cookies and all, after TokenRefreshMiddleware has had its
# say, and rebuilds the headers without losing any of them.
app.add_middleware(ETagMiddleware)


class _McpNoSlashRedirect:
    """Serve the connector link `/mcp` itself instead of a 307 to `/mcp/`.

    The MCP app is mounted at /mcp, so Starlette would redirect the bare path; Claude's
    "Add custom connector" check does not follow that redirect and reports the server as
    not found. Rewriting the path before routing answers /mcp exactly like /mcp/."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") == "/mcp":
            scope = {**scope, "path": "/mcp/", "raw_path": b"/mcp/"}
        await self.app(scope, receive, send)


# Outermost, so the rewrite happens before any routing.
app.add_middleware(_McpNoSlashRedirect)

# Routers
app.include_router(auth.router)
app.include_router(ghl.router)
app.include_router(meta.router)
app.include_router(hotprospector.router)
app.include_router(client_groups.router)
app.include_router(leads.router)
app.include_router(settings.router)
app.include_router(alerts.router)
app.include_router(admin.router)
app.include_router(admin_console.router)
app.include_router(billing_router)
app.include_router(credits_router)
app.include_router(chat.router)
app.include_router(metrics.router)
app.include_router(cron.router)
app.include_router(webhooks.router)
app.include_router(call_logs.router)
app.include_router(call_analysis.router)
app.include_router(mcp_tokens.router)
app.include_router(mcp_activity.router)
app.include_router(mcp_oauth.router)
app.include_router(ai_credentials.router)
app.include_router(slack.router)
app.include_router(slack_events.router)
app.include_router(slack_interactions.router)
app.include_router(waitlist.router)
app.include_router(dashboard.router)
app.include_router(onboarding.router)
app.include_router(report_designer.router)
app.include_router(slack_reports.router)
app.include_router(dashboards.router)
app.include_router(sub_agents.router)  # before agents: /api/agents/sub is not an agent id
app.include_router(agents.router)
app.include_router(agent_stock.router)
app.include_router(creatives.router)
app.include_router(client_notes.router)
app.include_router(context.router)
app.include_router(team_setup.router)  # before team: /api/team/setup is not an agent key
app.include_router(team.router)
app.include_router(attribution.router)
app.include_router(affiliates.router)
app.include_router(intake_router.router)
app.include_router(admin_intake_router.router)
# Public, unauthenticated tracker edge — see routers/tracking.py for why it
# sits outside the CORS allowlist rather than inside it.
app.include_router(tracking.router)
# Public placeholder media for sandbox accounts (routers/sandbox.py).
app.include_router(sandbox_router.router)

# MCP server — all migrated tools live in ai/mcp/*.py, registered onto the
# shared FastMCP instance in ai/mcp/server.py
@app.get("/birdy-mcp-icon.png", include_in_schema=False)
async def birdy_mcp_icon():
    """The connector icon AI apps show next to Birdy (listed in the MCP server's `icons`)."""
    from fastapi import Response
    from ai.mcp.icon_png import ICON_PNG
    return Response(ICON_PNG, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


app.mount("/mcp", mcp_app)
# OAuth discovery must sit at the root (RFC 9728 / RFC 8414): clients probe
# /.well-known/oauth-protected-resource/mcp and /.well-known/oauth-authorization-server.
for _route in mcp.auth.get_well_known_routes(mcp_path="/mcp"):
    app.router.routes.append(_route)
