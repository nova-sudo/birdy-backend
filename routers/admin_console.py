"""
routers/admin_console.py
------------------------
Internal Admin console API. All endpoints are gated by `require_admin`
(dependencies.py) EXCEPT `/api/admin/impersonate/stop`, which by design runs
while the caller holds an impersonation token (see its docstring).

Two headline capabilities:
  1. Impersonate an agency owner — mint a short-lived token as that user so
     every existing product endpoint transparently runs as them. Fully
     audited to `admin_audit`.
  2. Read the durable conversation archive (`ai_conversation_log`) + platform
     analytics that power the three console views.

Kept separate from the existing routers/admin.py (ops/backfill endpoints,
which are NOT role-gated and predate this console).
"""

import logging
from datetime import datetime, timedelta

import jwt as pyjwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from core.config import JWT_SECRET, JWT_ALGORITHM
from core.database import DB_NAME
from core.utils import set_cookie
from dependencies import (
    get_mongo_client,
    get_current_claims,
    generate_tokens,
    require_admin,
)
from services import intake_files
from services.query_classifier import CATEGORY_LABELS
from credits import (
    get_credits_settings,
    set_credits_settings,
    grant_credits,
    _effective_credits,
    _available,
    MARKUP_MIN,
    MARKUP_MAX,
    DEFAULT_MODEL,
    MODEL_PRICING,
)
from billing_middleware import MAX_CLIENT_LIMIT_OVERRIDE, override_limit, plan_client_limit
from billing import (
    ACTIVE_STATUSES,
    cancel_membership,
    _membership_ids,
    _targetable_plans,
    list_promo_codes,
    create_promo_code,
    delete_promo_code,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# Impersonation sessions are deliberately short — long enough to debug, short
# enough that a forgotten session auto-reverts to the admin's own account
# (the admin's untouched refresh_token cookie restores them on expiry).
IMPERSONATION_TTL_MINUTES = 45


# ── Plan resolution ────────────────────────────────────────────────────────────
def _resolve_plan(subscription: dict | None) -> str:
    """Human plan name for a user's subscription doc. The billing webhook stores
    the resolved plan name on the subscription, so read it straight off the doc."""
    if not subscription:
        return "Free"
    return subscription.get("plan_name") or "Unknown"


async def _names_for(db, user_ids: list[str]) -> dict[str, str]:
    """Bulk email -> display-name lookup for building feeds/tables."""
    if not user_ids:
        return {}
    docs = await db["users"].find(
        {"user_id": {"$in": list(set(user_ids))}}, {"user_id": 1, "name": 1}
    ).to_list(None)
    return {d["user_id"]: (d.get("name") or d["user_id"]) for d in docs}


# ══════════════════════════════════════════════════════════════════════════════
# Impersonation
# ══════════════════════════════════════════════════════════════════════════════

class ImpersonateRequest(BaseModel):
    target_email: str


@router.post("/api/admin/impersonate")
async def impersonate(
    body: ImpersonateRequest,
    response: Response,
    admin_email: str = Depends(require_admin),
):
    """
    Start impersonating `target_email`. Mints a short-lived access token whose
    `sub` is the target (so every product endpoint runs as them) carrying
    `act`=admin and `imp`=True (so require_admin can reject it and /api/me can
    render the banner). Only the auth_token cookie is overwritten — the admin's
    refresh_token is left intact so the session cleanly reverts to the admin on
    TTL expiry.
    """
    target_email = body.target_email.strip().lower()
    if target_email == admin_email.lower():
        raise HTTPException(status_code=400, detail="You cannot impersonate yourself")

    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        target = await db["users"].find_one({"user_id": target_email}, {"user_id": 1, "name": 1})
        if not target:
            raise HTTPException(status_code=404, detail="Target user not found")

        exp = int((datetime.utcnow() + timedelta(minutes=IMPERSONATION_TTL_MINUTES)).timestamp())
        token = pyjwt.encode(
            {
                "sub": target_email,
                "act": admin_email,
                "imp": True,
                "type": "access",
                "exp": exp,
            },
            JWT_SECRET,
            algorithm=JWT_ALGORITHM,
        )
        set_cookie(response, "auth_token", token, IMPERSONATION_TTL_MINUTES * 60)

        await db["admin_audit"].insert_one({
            "admin": admin_email,
            "target": target_email,
            "action": "impersonate_start",
            "ts": datetime.utcnow(),
        })

    logger.info(f"[admin] {admin_email} started impersonating {target_email}")
    return {
        "impersonating": target_email,
        "name": target.get("name"),
        "expires_in": IMPERSONATION_TTL_MINUTES * 60,
    }


@router.post("/api/admin/impersonate/stop")
async def impersonate_stop(request: Request, response: Response):
    """
    End an impersonation session and restore the acting admin. This runs while
    the caller holds the *impersonation* token (not an admin token), so it does
    NOT use require_admin. It reads `act` off the current token — tolerating an
    already-expired one (verify_exp=False) so a lapsed session can still be
    reverted — verifies it is genuinely an impersonation token, then mints fresh
    admin tokens for `act`.
    """
    claims = await get_current_claims(request, verify_exp=False)
    if not claims.get("imp") or not claims.get("act"):
        raise HTTPException(status_code=400, detail="Not an impersonation session")

    admin_email = claims["act"]
    target_email = claims.get("sub")

    access_token, refresh_token = await generate_tokens(admin_email)
    from core.config import JWT_EXPIRY_MINUTES, JWT_REFRESH_EXPIRY_DAYS
    set_cookie(response, "auth_token", access_token, JWT_EXPIRY_MINUTES * 60)
    set_cookie(response, "refresh_token", refresh_token, JWT_REFRESH_EXPIRY_DAYS * 24 * 60 * 60)

    async with get_mongo_client() as mongo_client:
        await mongo_client[DB_NAME]["admin_audit"].insert_one({
            "admin": admin_email,
            "target": target_email,
            "action": "impersonate_stop",
            "ts": datetime.utcnow(),
        })

    logger.info(f"[admin] {admin_email} stopped impersonating {target_email}")
    return {"restored": admin_email}


# ══════════════════════════════════════════════════════════════════════════════
# View 1a — Agency owners table
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/api/admin/agencies")
async def list_agencies(
    search: str = "",
    skip: int = 0,
    limit: int = 50,
    admin_email: str = Depends(require_admin),
):
    """Owner/agency table with per-owner sub-account, lead, and AI-query counts."""
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]

        user_query = {}
        if search:
            user_query = {"$or": [
                {"user_id": {"$regex": search, "$options": "i"}},
                {"name": {"$regex": search, "$options": "i"}},
            ]}
        users = await db["users"].find(
            user_query,
            {"user_id": 1, "name": 1, "subscription": 1, "created_at": 1, "updated_at": 1, "role": 1,
             "client_limit_override": 1},
        ).to_list(None)

        # Three aggregations (not per-user) then joined in Python — cheap at
        # internal-console scale (tens of accounts).
        subs = {d["_id"]: d["n"] for d in await db["client_groups"].aggregate(
            [{"$group": {"_id": "$user_id", "n": {"$sum": 1}}}]
        ).to_list(None)}
        # The hint is load-bearing, not a micro-optimisation. Left to itself the
        # planner COLLSCANs facebook_leads for this roll-up and FETCHes every lead
        # document just to read one field off each (~30,700 docs scanned per call
        # here, ~182,000 in the shape $queryStats recorded). Pinned to the user_id
        # prefix of user_account_lead_unique it becomes
        # GROUP -> PROJECTION_COVERED -> IXSCAN and examines ZERO documents.
        # Depends on that index existing; it is the collection's unique key, so it
        # is not going anywhere, but rename it and this call must be updated too.
        leads = {d["_id"]: d["n"] for d in await db["facebook_leads"].aggregate(
            [{"$group": {"_id": "$user_id", "n": {"$sum": 1}}}],
            hint="user_account_lead_unique",
        ).to_list(None)}
        queries = {d["_id"]: d for d in await db["ai_conversation_log"].aggregate([
            {"$match": {"role": "user"}},
            {"$group": {"_id": "$user_id", "n": {"$sum": 1}, "last": {"$max": "$created_at"}}},
        ]).to_list(None)}

        rows = []
        for u in users:
            uid = u["user_id"]
            q = queries.get(uid, {})
            rows.append({
                "email": uid,
                "owner": u.get("name") or uid,
                "role": u.get("role", "user"),
                "plan": _resolve_plan(u.get("subscription")),
                "sub_accounts": subs.get(uid, 0),
                # What the subscription allows, the admin override if any, and
                # the one that applies — check_client_limit enforces the last.
                "plan_client_limit": plan_client_limit(u.get("subscription")),
                "client_limit_override": override_limit(u),
                "client_limit_override_note": (u.get("client_limit_override") or {}).get("note"),
                "client_limit": (
                    override_limit(u) if override_limit(u) is not None
                    else plan_client_limit(u.get("subscription"))
                ),
                "leads": leads.get(uid, 0),
                "ai_queries": q.get("n", 0),
                "last_active": q.get("last") or u.get("updated_at") or u.get("created_at"),
            })

        rows.sort(key=lambda r: (r["last_active"] or datetime.min), reverse=True)
        total = len(rows)
        return {"total": total, "agencies": rows[skip: skip + limit]}


# ══════════════════════════════════════════════════════════════════════════════
# Client limit override
# ══════════════════════════════════════════════════════════════════════════════

class ClientLimitOverride(BaseModel):
    # None removes the override and puts the account back on its plan's limit.
    limit: int | None = None
    note: str | None = None


@router.put("/api/admin/agencies/{email}/client-limit")
async def set_client_limit(
    email: str,
    body: ClientLimitOverride,
    admin_email: str = Depends(require_admin),
):
    """
    Give an account a different number of clients than its plan allows — a
    pilot, a partner deal, a plan Whop does not sell.

    The override replaces the plan's limit outright and applies with or
    without a subscription; billing_middleware.check_client_limit enforces it
    and /api/billing/status reports it. Setting `limit` to null removes it.
    Lowering it below the account's current client count deletes nothing — it
    only stops new clients being added. Audited to admin_audit.
    """
    target = email.strip().lower()
    if body.limit is not None and not (0 <= body.limit <= MAX_CLIENT_LIMIT_OVERRIDE):
        raise HTTPException(
            status_code=400,
            detail=f"limit must be between 0 and {MAX_CLIENT_LIMIT_OVERRIDE}, or null to remove it",
        )
    note = (body.note or "").strip()[:280] or None

    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        user = await db["users"].find_one(
            {"user_id": target}, {"role": 1, "subscription": 1, "client_limit_override": 1}
        )
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        if user.get("role") == "admin":
            raise HTTPException(status_code=400, detail="Admin accounts don't hold clients")

        previous = override_limit(user)
        if body.limit is None:
            await db["users"].update_one({"user_id": target}, {"$unset": {"client_limit_override": ""}})
        else:
            await db["users"].update_one({"user_id": target}, {"$set": {"client_limit_override": {
                "limit": body.limit, "note": note, "set_by": admin_email, "set_at": datetime.utcnow(),
            }}})

        await db["admin_audit"].insert_one({
            "admin": admin_email,
            "target": target,
            "action": "client_limit_override" if body.limit is not None else "client_limit_override_removed",
            "previous": previous,
            "limit": body.limit,
            "note": note,
            "ts": datetime.utcnow(),
        })
        client_count = await db["client_groups"].count_documents({"user_id": target})

    logger.info(f"[admin] {admin_email} set client limit for {target}: {previous} -> {body.limit}")
    plan_limit = plan_client_limit(user.get("subscription"))
    return {
        "email": target,
        "client_limit_override": body.limit,
        "plan_client_limit": plan_limit,
        "client_limit": body.limit if body.limit is not None else plan_limit,
        "client_count": client_count,
    }


# Collections holding per-user data keyed by a plain `user_id` field —
# verified against every writer in routers/services before listing here.
# (Deliberately excludes admin_audit, promo_codes_meta, waitlist, and the
# Slack team/channel-scoped caches, none of which are this account's own data.)
#
# Lived in routers/settings.py behind a self-service DELETE /api/account until
# account deletion became an admin-only process; the cascade itself is
# unchanged, only who is allowed to trigger it.
ACCOUNT_DATA_COLLECTIONS = [
    "client_groups",
    "ghl_contacts",
    "hotprospector_leads",
    "facebook_leads",
    "facebook_ad_insights",
    "facebook_adset_insights",
    "facebook_campaign_insights",
    "call_logs",
    "alerts",
    "alert_notifications",
    "ai_chat_sessions",
    "ai_conversation_log",
    "ai_usage",
    "mcp_tokens",
    "meta_refresh_jobs",
    "agent_ad_days",
    "onboarding_intakes",
    "agency_context",
]


@router.delete("/api/admin/users/{user_id}")
async def delete_user_account(user_id: str, admin_email: str = Depends(require_admin)):
    """
    Permanently delete an account and everything Birdy stored for it. This is
    the ONLY deletion path — users cannot delete themselves; support does it
    from the console on request.

    Three refusals, all deliberate:

      * Deleting yourself. An admin nuking their own account through the
        console is the self-service path wearing a different hat, and it would
        also destroy the session mid-request. Removing an admin is a
        database-side job done with intent, not a button.
      * Deleting another admin. The console has no demote action, so an admin
        row can only have been made deliberately; requiring the role to be
        dropped in the database first makes the removal of a colleague's access
        a two-person-shaped act rather than one misclick in a table.
    A live Whop subscription used to be a third refusal. It is now handled
    instead: any active/trialing/past_due/canceling membership is cancelled
    immediately, through Whop, *before* a single document is deleted. Both
    memberships are cancelled — the base plan and the extra-client-slot add-on
    are separate Whop memberships, and cancelling only the first would leave
    the add-on quietly billing a customer who no longer has an account.

    Ordering is the safety property, and it is deliberate: if Whop refuses the
    cancellation — most likely because WHOP_API_KEY is missing the
    `membership:cancel` scope — the request aborts with Whop's own reason and
    nothing is deleted. Deleting first and cancelling afterwards would risk
    exactly the orphaned subscription this used to refuse outright: a
    membership billing an account that no longer exists, with no record left of
    whose it was.

    Audited to `admin_audit` like every other console mutation, including the
    per-collection document counts and the memberships cancelled, because after
    this runs there is nothing left to reconstruct what was removed.
    """
    target = user_id.strip().lower()
    if target == admin_email.lower():
        raise HTTPException(
            status_code=400, detail="You cannot delete your own account"
        )

    async with get_mongo_client() as mongo_client:
        try:
            db = mongo_client[DB_NAME]
            user = await db["users"].find_one(
                {"user_id": target}, {"subscription": 1, "role": 1}
            )
            if not user:
                raise HTTPException(status_code=404, detail="User not found")

            if user.get("role") == "admin":
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "This is an admin account. Remove the admin role in the "
                        "database before deleting it."
                    ),
                )

            # ── Cancel the subscription before deleting anything ───────────
            sub = user.get("subscription") or {}
            sub_status = sub.get("status")
            cancelled: list[str] = []

            if sub_status in ACTIVE_STATUSES:
                # The base plan and the extra-client add-on are two separate
                # Whop memberships against one Birdy account. Both bill.
                membership_ids = _membership_ids(sub)
                if not membership_ids:
                    # Subscribed according to our mirror, but with nothing to
                    # cancel against. Refusing beats deleting blind: the
                    # membership exists at Whop's end and we'd be throwing away
                    # the only record of whose it is.
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"{target} has a {sub_status} subscription but no Whop "
                            "membership id on file, so it cannot be cancelled "
                            "automatically. Cancel it in Whop, then delete."
                        ),
                    )

                for membership_id in membership_ids:
                    try:
                        await cancel_membership(membership_id, immediate=True)
                    except HTTPException as e:
                        reason = e.detail if isinstance(e.detail, str) else "Whop rejected the cancellation."
                        already = (
                            f" Already cancelled before this failed: {', '.join(cancelled)}."
                            if cancelled else ""
                        )
                        raise HTTPException(
                            status_code=e.status_code,
                            detail=(
                                f"Could not cancel {target}'s Whop membership "
                                f"{membership_id}, so the account was NOT deleted and "
                                f"no data was touched. {reason}{already}"
                            ),
                        ) from e
                    cancelled.append(membership_id)

                logger.info(
                    f"[admin] {admin_email} cancelled Whop memberships {cancelled} "
                    f"for {target} ahead of deletion"
                )

            # The sign-up intake's files live in the private Blob store, outside Mongo.
            intake = await db["onboarding_intakes"].find_one({"user_id": target}, {"sources.blob_url": 1})
            await intake_files.delete_blobs(
                [s["blob_url"] for s in (intake or {}).get("sources") or [] if s.get("blob_url")])

            deleted = {}
            for collection in ACCOUNT_DATA_COLLECTIONS:
                result = await db[collection].delete_many({"user_id": target})
                if result.deleted_count:
                    deleted[collection] = result.deleted_count

            await db["users"].delete_one({"user_id": target})

            await db["admin_audit"].insert_one({
                "admin": admin_email,
                "target": target,
                "action": "account_delete",
                "deleted": deleted,
                # Which Whop memberships this cancelled. The only surviving
                # record: the subscription document went with the user doc.
                "cancelled_memberships": cancelled,
                "ts": datetime.utcnow(),
            })

            logger.info(
                f"[admin] {admin_email} deleted account {target} and all its data: {deleted}"
            )
            return {
                "deleted": True,
                "email": target,
                "collections": deleted,
                "cancelled_memberships": cancelled,
            }
        except HTTPException:
            raise
        except Exception as e:
            logger.error(
                f"[admin] {admin_email} failed deleting account {target}: {e}",
                exc_info=True,
            )
            raise HTTPException(status_code=500, detail="Failed to delete account")


# ══════════════════════════════════════════════════════════════════════════════
# View 1c — Platform stats dashboard
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/api/admin/stats")
async def platform_stats(admin_email: str = Depends(require_admin)):
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        now = datetime.utcnow()
        week_ago = now - timedelta(days=7)
        six_weeks_ago = now - timedelta(weeks=6)

        # estimated_document_count() reads the collection's stored metadata and
        # examines ZERO documents; count_documents({}) makes Mongo walk every doc.
        # On facebook_leads that was ~182,000 documents scanned to produce one
        # number — 30,450 scanned per document returned, the worst ratio on the
        # cluster ($queryStats). For a headline total tile the estimate is exactly
        # as useful; it can lag slightly after an unclean shutdown, which does not
        # matter for a dashboard counter.
        agencies_total = await db["users"].estimated_document_count()
        sub_accounts_total = await db["client_groups"].estimated_document_count()
        leads_total = await db["facebook_leads"].estimated_document_count()
        ai_queries_total = await db["ai_conversation_log"].count_documents({"role": "user"})
        ai_queries_7d = await db["ai_conversation_log"].count_documents(
            {"role": "user", "created_at": {"$gte": week_ago}}
        )
        weekly_active = len(await db["ai_conversation_log"].distinct(
            "user_id", {"created_at": {"$gte": week_ago}}
        ))

        # Weekly growth (new agencies + sub-accounts per ISO week, last 6 weeks)
        def _weekly(coll):
            return db[coll].aggregate([
                {"$match": {"created_at": {"$gte": six_weeks_ago}}},
                {"$group": {
                    "_id": {"$isoWeek": "$created_at"},
                    "n": {"$sum": 1},
                    "wk": {"$min": {"$isoWeek": "$created_at"}},
                }},
                {"$sort": {"_id": 1}},
            ]).to_list(None)

        agencies_by_week = {d["_id"]: d["n"] for d in await _weekly("users")}
        subs_by_week = {d["_id"]: d["n"] for d in await _weekly("client_groups")}
        weeks = sorted(set(list(agencies_by_week.keys()) + list(subs_by_week.keys())))
        growth = [
            {"week": f"Wk {i + 1}", "agencies": agencies_by_week.get(w, 0), "sub_accounts": subs_by_week.get(w, 0)}
            for i, w in enumerate(weeks)
        ]

        # Top agencies by leads
        top = await db["facebook_leads"].aggregate(
            [
                {"$group": {"_id": "$user_id", "leads": {"$sum": 1}}},
                {"$sort": {"leads": -1}},
                {"$limit": 5},
            ],
            hint="user_account_lead_unique",  # keeps the roll-up index-covered, see above
        ).to_list(None)
        names = await _names_for(db, [t["_id"] for t in top])
        top_agencies = [
            {"email": t["_id"], "owner": names.get(t["_id"], t["_id"]), "leads": t["leads"]}
            for t in top
        ]

        # Live activity feed — merge recent signups, sub-accounts, AI queries
        activity = []
        for u in await db["users"].find({}, {"user_id": 1, "name": 1, "created_at": 1}).sort("created_at", -1).limit(5).to_list(None):
            if u.get("created_at"):
                activity.append({"type": "signup", "label": f"New agency signed up · {u.get('name') or u['user_id']}", "ts": u["created_at"]})
        for g in await db["client_groups"].find({}, {"user_id": 1, "name": 1, "created_at": 1}).sort("created_at", -1).limit(5).to_list(None):
            if g.get("created_at"):
                activity.append({"type": "sub_account", "label": f"New sub-account added · {g.get('name') or g['user_id']}", "ts": g["created_at"]})
        recent_q = await db["ai_conversation_log"].find(
            {"role": "user"}, {"user_id": 1, "created_at": 1}
        ).sort("created_at", -1).limit(5).to_list(None)
        q_names = await _names_for(db, [q["user_id"] for q in recent_q])
        for q in recent_q:
            activity.append({"type": "ai_query", "label": f"{q_names.get(q['user_id'], q['user_id'])} asked Birdy", "ts": q["created_at"]})
        activity.sort(key=lambda a: a["ts"], reverse=True)

        return {
            "kpis": {
                "agencies": agencies_total,
                "weekly_active": weekly_active,
                "sub_accounts": sub_accounts_total,
                "leads": leads_total,
                "ai_queries_total": ai_queries_total,
                "ai_queries_7d": ai_queries_7d,
            },
            "growth": growth,
            "top_agencies": top_agencies,
            "activity": activity[:12],
        }


# ══════════════════════════════════════════════════════════════════════════════
# View 1b — AI query analytics
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/api/admin/ai-queries")
async def ai_query_analytics(days: int = 7, admin_email: str = Depends(require_admin)):
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        now = datetime.utcnow()
        window_start = now - timedelta(days=days)

        # Theme clusters over the window
        cluster_rows = await db["ai_conversation_log"].aggregate([
            {"$match": {"role": "user", "created_at": {"$gte": window_start}}},
            {"$group": {"_id": "$category", "n": {"$sum": 1}}},
        ]).to_list(None)
        total = sum(r["n"] for r in cluster_rows) or 1
        clusters = sorted(
            [
                {
                    "category": (r["_id"] or "other"),
                    "label": CATEGORY_LABELS.get(r["_id"] or "other", "Other"),
                    "count": r["n"],
                    "pct": round(r["n"] * 100 / total),
                }
                for r in cluster_rows
            ],
            key=lambda c: c["count"], reverse=True,
        )

        # Roadmap signal — top two themes drive the callout
        roadmap_signal = None
        if clusters:
            top_two = clusters[:2]
            pct_sum = sum(c["pct"] for c in top_two)
            labels = " and ".join(c["label"].lower() for c in top_two)
            roadmap_signal = f"{pct_sum}% of queries are about {labels} — a strong signal for where to invest next."

        # Volume series — daily counts over last 14 days
        vol_rows = await db["ai_conversation_log"].aggregate([
            {"$match": {"role": "user", "created_at": {"$gte": now - timedelta(days=14)}}},
            {"$group": {"_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$created_at"}}, "n": {"$sum": 1}}},
            {"$sort": {"_id": 1}},
        ]).to_list(None)
        volume = [{"date": r["_id"], "count": r["n"]} for r in vol_rows]

        # Recent queries feed
        recent = await db["ai_conversation_log"].find(
            {"role": "user"},
            {"user_id": 1, "content": 1, "category": 1, "source": 1, "created_at": 1, "session_id": 1},
        ).sort("created_at", -1).limit(20).to_list(None)
        names = await _names_for(db, [r["user_id"] for r in recent])
        recent_queries = [
            {
                "email": r["user_id"],
                "owner": names.get(r["user_id"], r["user_id"]),
                "category": r.get("category") or "other",
                "category_label": CATEGORY_LABELS.get(r.get("category") or "other", "Other"),
                "source": r.get("source", "birdy"),
                "content": r.get("content", ""),
                "session_id": r.get("session_id"),
                "created_at": r.get("created_at"),
            }
            for r in recent
        ]

        return {
            "window_days": days,
            "total": sum(r["n"] for r in cluster_rows),
            "clusters": clusters,
            "roadmap_signal": roadmap_signal,
            "volume": volume,
            "recent_queries": recent_queries,
        }


# ══════════════════════════════════════════════════════════════════════════════
# Conversation review
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/api/admin/users/{email}/conversations")
async def user_conversations(email: str, admin_email: str = Depends(require_admin)):
    """List a user's conversation sessions (grouped) for the review picker."""
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        sessions = await db["ai_conversation_log"].aggregate([
            {"$match": {"user_id": email}},
            {"$sort": {"created_at": 1}},
            {"$group": {
                "_id": "$session_id",
                "source": {"$first": "$source"},
                "started_at": {"$first": "$created_at"},
                "last_at": {"$last": "$created_at"},
                "messages": {"$sum": 1},
                "first_user_msg": {"$first": "$content"},
                "first_category": {"$first": "$category"},
            }},
            {"$sort": {"last_at": -1}},
        ]).to_list(None)

        return {
            "email": email,
            "sessions": [
                {
                    "session_id": s["_id"],
                    "source": s.get("source", "birdy"),
                    "started_at": s.get("started_at"),
                    "last_at": s.get("last_at"),
                    "message_count": s.get("messages", 0),
                    "preview": s.get("first_user_msg", ""),
                    "category": s.get("first_category") or "other",
                    "category_label": CATEGORY_LABELS.get(s.get("first_category") or "other", "Other"),
                }
                for s in sessions
            ],
        }


@router.get("/api/admin/conversations/{session_id}")
async def conversation_detail(session_id: str, admin_email: str = Depends(require_admin)):
    """Full ordered thread for one conversation session."""
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        msgs = await db["ai_conversation_log"].find(
            {"session_id": session_id}
        ).sort("created_at", 1).to_list(None)
        if not msgs:
            raise HTTPException(status_code=404, detail="Conversation not found")

        owner_id = msgs[0].get("user_id")
        names = await _names_for(db, [owner_id])
        return {
            "session_id": session_id,
            "email": owner_id,
            "owner": names.get(owner_id, owner_id),
            "source": msgs[0].get("source", "birdy"),
            "messages": [
                {
                    "role": m.get("role"),
                    "content": m.get("content", ""),
                    "tools_used": m.get("tools_used", []),
                    "category": m.get("category"),
                    "created_at": m.get("created_at"),
                }
                for m in msgs
            ],
        }


# ══════════════════════════════════════════════════════════════════════════════
# View 4 — Birdy Credits: pricing controls + per-account balances
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/api/admin/credits/config")
async def credits_config(admin_email: str = Depends(require_admin)):
    """Current Managed markup + active rate mode, plus the model rate card the
    markup multiplies (so the console can preview what a question costs)."""
    async with get_mongo_client() as mongo_client:
        s = await get_credits_settings(mongo_client[DB_NAME], fresh=True)
    return {
        "markup": s["markup"],
        "rate_mode": s["rate_mode"],
        "enforce": s["enforce"],
        "mcp_base_fee": s["mcp_base_fee"],
        "mcp_per_10k_chars": s["mcp_per_10k_chars"],
        "mcp_live_fee": s["mcp_live_fee"],
        "mcp_max_per_call": s["mcp_max_per_call"],
        "markup_min": MARKUP_MIN,
        "markup_max": MARKUP_MAX,
        "model": DEFAULT_MODEL,
        "model_pricing": MODEL_PRICING.get(DEFAULT_MODEL),
        "updated_at": s.get("updated_at"),
        "updated_by": s.get("updated_by"),
    }


class CreditsConfigUpdate(BaseModel):
    markup: float | None = None
    rate_mode: str | None = None
    enforce: bool | None = None
    mcp_base_fee: float | None = Field(default=None, ge=0, le=100)
    mcp_per_10k_chars: float | None = Field(default=None, ge=0, le=100)
    mcp_live_fee: float | None = Field(default=None, ge=0, le=100)
    mcp_max_per_call: float | None = Field(default=None, ge=0, le=100)


@router.put("/api/admin/credits/config")
async def update_credits_config(body: CreditsConfigUpdate, admin_email: str = Depends(require_admin)):
    """Set the Managed markup (clamped to a sane range), the active rate mode,
    and/or enforcement (the hard stopper). Takes effect on the next
    charge/check; audited to admin_audit."""
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        try:
            s = await set_credits_settings(
                db, markup=body.markup, rate_mode=body.rate_mode, enforce=body.enforce, admin=admin_email,
                mcp_base_fee=body.mcp_base_fee, mcp_per_10k_chars=body.mcp_per_10k_chars,
                mcp_live_fee=body.mcp_live_fee, mcp_max_per_call=body.mcp_max_per_call,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        await db["admin_audit"].insert_one({
            "admin": admin_email,
            "action": "credits_config_update",
            "markup": s["markup"],
            "rate_mode": s["rate_mode"],
            "enforce": s["enforce"],
            "mcp_base_fee": s["mcp_base_fee"],
            "mcp_per_10k_chars": s["mcp_per_10k_chars"],
            "mcp_live_fee": s["mcp_live_fee"],
            "mcp_max_per_call": s["mcp_max_per_call"],
            "ts": datetime.utcnow(),
        })
    logger.info(f"[admin] {admin_email} set credits config → markup={s['markup']} mode={s['rate_mode']} enforce={s['enforce']}")
    return s


@router.get("/api/admin/credits")
async def credits_accounts(
    search: str = "",
    skip: int = 0,
    limit: int = 50,
    admin_email: str = Depends(require_admin),
):
    """Per-account credit view: current balance, this period's usage, and
    all-time credits used vs. purchased (from the ai_usage ledger)."""
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]

        user_query = {}
        if search:
            user_query = {"$or": [
                {"user_id": {"$regex": search, "$options": "i"}},
                {"name": {"$regex": search, "$options": "i"}},
            ]}
        users = await db["users"].find(
            user_query,
            {"user_id": 1, "name": 1, "subscription": 1, "credits": 1},
        ).to_list(None)

        # One ledger aggregation → all-time used / purchased / counts per user.
        # Usage rows carry a positive charge; top-ups a negative "topup" charge.
        agg = {d["_id"]: d for d in await db["ai_usage"].aggregate([
            {"$group": {
                "_id": "$user_id",
                "used_total": {"$sum": {"$cond": [{"$gt": ["$credits", 0]}, "$credits", 0]}},
                # Where the credits went, by source: internal app, Slack, or the cron.
                "used_internal": {"$sum": {"$cond": [{"$and": [{"$gt": ["$credits", 0]}, {"$eq": ["$source", "birdy"]}]}, "$credits", 0]}},
                "used_slack": {"$sum": {"$cond": [{"$and": [{"$gt": ["$credits", 0]}, {"$eq": ["$source", "slack"]}]}, "$credits", 0]}},
                "used_cron": {"$sum": {"$cond": [{"$and": [{"$gt": ["$credits", 0]}, {"$eq": ["$source", "cron"]}]}, "$credits", 0]}},
                # Call-recording analysis (Whisper + per-call summaries) — a
                # feature-level split, orthogonal to the source split above.
                # audio_seconds only exists on whisper rows; $ifNull covers the rest.
                "used_call_analysis": {"$sum": {"$cond": [{"$and": [{"$gt": ["$credits", 0]}, {"$eq": ["$feature", "call_analysis"]}]}, "$credits", 0]}},
                "audio_seconds": {"$sum": {"$ifNull": ["$audio_seconds", 0]}},
                "purchased_total": {"$sum": {"$cond": [{"$eq": ["$feature", "topup"]}, {"$abs": "$credits"}, 0]}},
                "granted_total": {"$sum": {"$cond": [{"$eq": ["$feature", "admin_grant"]}, {"$abs": "$credits"}, 0]}},
                "topups": {"$sum": {"$cond": [{"$eq": ["$feature", "topup"]}, 1, 0]}},
                # Chat questions only — grants aren't questions, and one call
                # analysis writes up to two ledger rows (whisper + summary), so
                # counting those here would inflate the number.
                "questions": {"$sum": {"$cond": [{"$in": ["$feature", ["topup", "admin_grant", "call_analysis"]]}, 0, 1]}},
                "last_used": {"$max": "$created_at"},
            }},
        ]).to_list(None)}

        rows = []
        totals = {"balance": 0.0, "used_total": 0.0, "purchased_total": 0.0, "granted_total": 0.0, "topup_balance": 0.0,
                  "used_internal": 0.0, "used_slack": 0.0, "used_cron": 0.0,
                  "used_call_analysis": 0.0, "audio_minutes": 0.0}
        for u in users:
            uid = u["user_id"]
            credits, _ = _effective_credits(u)  # in-memory period rollover; no write
            a = agg.get(uid, {})
            balance = _available(credits)
            topup_balance = float(credits.get("topup_balance", 0.0) or 0.0)
            row = {
                "email": uid,
                "name": u.get("name") or uid,
                "plan": _resolve_plan(u.get("subscription")),
                "allowance": int(credits.get("allowance", 0) or 0),
                "used_period": round(float(credits.get("used", 0.0) or 0.0), 2),
                "topup_balance": round(topup_balance, 2),
                "balance": round(balance, 2),
                "used_total": round(float(a.get("used_total", 0.0) or 0.0), 2),
                # Credit consumption split by where it came from.
                "used_internal": round(float(a.get("used_internal", 0.0) or 0.0), 2),
                "used_slack": round(float(a.get("used_slack", 0.0) or 0.0), 2),
                "used_cron": round(float(a.get("used_cron", 0.0) or 0.0), 2),
                "used_call_analysis": round(float(a.get("used_call_analysis", 0.0) or 0.0), 2),
                "audio_minutes": round(float(a.get("audio_seconds", 0.0) or 0.0) / 60.0, 1),
                "purchased_total": round(float(a.get("purchased_total", 0.0) or 0.0), 2),
                "granted_total": round(float(a.get("granted_total", 0.0) or 0.0), 2),
                "topups": int(a.get("topups", 0) or 0),
                "questions": int(a.get("questions", 0) or 0),
                "last_used": a.get("last_used"),
            }
            rows.append(row)
            totals["balance"] += balance
            totals["used_total"] += row["used_total"]
            totals["purchased_total"] += row["purchased_total"]
            totals["granted_total"] += row["granted_total"]
            totals["topup_balance"] += topup_balance
            totals["used_internal"] += row["used_internal"]
            totals["used_slack"] += row["used_slack"]
            totals["used_cron"] += row["used_cron"]
            totals["used_call_analysis"] += row["used_call_analysis"]
            totals["audio_minutes"] += row["audio_minutes"]

        # Most-active first (all-time consumption, then purchases).
        rows.sort(key=lambda r: (r["used_total"], r["purchased_total"]), reverse=True)
        return {
            "total": len(rows),
            "accounts": rows[skip: skip + limit],
            "totals": {k: round(v, 2) for k, v in totals.items()},
        }


class CreditsGrantRequest(BaseModel):
    email: str
    amount: float
    note: str | None = None


@router.post("/api/admin/credits/grant")
async def credits_grant(body: CreditsGrantRequest, admin_email: str = Depends(require_admin)):
    """Grant free Birdy Credits to a user, outside of any Whop purchase."""
    if body.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")

    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        target = body.email.strip().lower()
        granted = await grant_credits(db, target, body.amount, admin_email, note=body.note)
        if not granted:
            raise HTTPException(status_code=404, detail="User not found")

        await db["admin_audit"].insert_one({
            "admin": admin_email,
            "action": "credits_grant",
            "target": target,
            "amount": body.amount,
            "note": body.note,
            "ts": datetime.utcnow(),
        })
    logger.info(f"[admin] {admin_email} granted {body.amount} credits to {target}")
    return {"granted": True, "email": target, "amount": body.amount}


# ══════════════════════════════════════════════════════════════════════════════
# View 5 — Whop promo codes
# ══════════════════════════════════════════════════════════════════════════════
# Whop's read model (list/retrieve) only echoes back a single `product` scope,
# not the `plan_ids` a code was created with — so the plan-level targeting an
# admin picked would be unrecoverable from Whop alone. We keep our own small
# side record (promo_codes_meta, keyed by the Whop-assigned id) purely for
# display; Whop itself remains the source of truth for the code's validity,
# discount, and usage.

@router.get("/api/admin/promo-codes")
async def promo_codes_list(admin_email: str = Depends(require_admin)):
    codes = await list_promo_codes()
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        meta_docs = await db["promo_codes_meta"].find(
            {"_id": {"$in": [c.id for c in codes]}}
        ).to_list(None)
    meta_by_id = {m["_id"]: m for m in meta_docs}

    rows = []
    for c in codes:
        meta = meta_by_id.get(c.id, {})
        rows.append({
            "id": c.id,
            "code": c.code,
            "promo_type": c.promo_type,
            "amount_off": c.amount_off,
            "currency": c.currency,
            "status": c.status,
            "uses": c.uses,
            "stock": c.stock,
            "unlimited_stock": c.unlimited_stock,
            "expires_at": c.expires_at,
            "promo_duration_months": c.promo_duration_months,
            "new_users_only": c.new_users_only,
            "existing_memberships_only": c.existing_memberships_only,
            "churned_users_only": c.churned_users_only,
            "one_per_customer": c.one_per_customer,
            "created_at": c.created_at,
            "target_labels": meta.get("labels", []),
            "created_by": meta.get("admin"),
        })
    return {"targets": _targetable_plans(), "codes": rows}


class PromoCodeCreateRequest(BaseModel):
    code: str
    promo_type: str  # "percentage" | "flat_amount"
    amount_off: float
    plan_ids: list[str]
    new_users_only: bool = False
    existing_memberships_only: bool | None = None
    churned_users_only: bool | None = None
    one_per_customer: bool | None = None
    unlimited_stock: bool = True
    stock: int | None = None
    expires_at: str | None = None
    promo_duration_months: int = 1


@router.post("/api/admin/promo-codes")
async def promo_codes_create(body: PromoCodeCreateRequest, admin_email: str = Depends(require_admin)):
    if body.promo_type not in ("percentage", "flat_amount"):
        raise HTTPException(status_code=400, detail="promo_type must be 'percentage' or 'flat_amount'")
    if not body.plan_ids:
        raise HTTPException(status_code=400, detail="Select at least one plan to target")

    targets = {t["plan_id"]: t["label"] for t in _targetable_plans()}
    unknown = [p for p in body.plan_ids if p not in targets]
    if unknown:
        raise HTTPException(status_code=400, detail=f"Unknown plan id(s): {', '.join(unknown)}")

    code = await create_promo_code(
        code=body.code.strip().upper(),
        promo_type=body.promo_type,
        amount_off=body.amount_off,
        base_currency="usd",
        new_users_only=body.new_users_only,
        promo_duration_months=body.promo_duration_months,
        plan_ids=body.plan_ids,
        existing_memberships_only=body.existing_memberships_only,
        churned_users_only=body.churned_users_only,
        one_per_customer=body.one_per_customer,
        unlimited_stock=body.unlimited_stock,
        stock=body.stock,
        expires_at=body.expires_at,
    )

    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        await db["promo_codes_meta"].update_one(
            {"_id": code.id},
            {"$set": {
                "plan_ids": body.plan_ids,
                "labels": [targets[p] for p in body.plan_ids],
                "admin": admin_email,
                "created_at": datetime.utcnow(),
            }},
            upsert=True,
        )
        await db["admin_audit"].insert_one({
            "admin": admin_email,
            "action": "promo_code_create",
            "promo_id": code.id,
            "code": code.code,
            "plan_ids": body.plan_ids,
            "ts": datetime.utcnow(),
        })
    logger.info(f"[admin] {admin_email} created promo code {code.code} ({code.id}) → {body.plan_ids}")
    return {"id": code.id, "code": code.code}


@router.delete("/api/admin/promo-codes/{promo_id}")
async def promo_codes_delete(promo_id: str, admin_email: str = Depends(require_admin)):
    await delete_promo_code(promo_id)
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        await db["promo_codes_meta"].delete_one({"_id": promo_id})
        await db["admin_audit"].insert_one({
            "admin": admin_email,
            "action": "promo_code_delete",
            "promo_id": promo_id,
            "ts": datetime.utcnow(),
        })
    logger.info(f"[admin] {admin_email} deleted promo code {promo_id}")
    return {"deleted": True}
