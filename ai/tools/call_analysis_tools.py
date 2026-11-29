"""
ai/tools/call_analysis_tools.py
-------------------------------
Chat tools for AI call-recording analysis (Whisper transcription).

Two-step flow, enforced twice (system prompt + the `confirmed` gate here):

  1. `get_call_recordings_summary` — cheap scoping pass, no audio touched.
     The agent reports what an analysis would cover (how many calls, minutes,
     which agents) and asks the user how many calls to analyze.
  2. `analyze_call_recordings` — only after the user explicitly confirms.
     Transcribes up to CALL_ANALYSIS_MAX_CALLS recordings and returns
     condensed per-call summaries for the chat model to diagnose from.

Heavy lifting lives in services/call_analysis_service.py.
"""

from ai.tools.registry import registry
from ai.config import CALL_ANALYSIS_MAX_CALLS
from services import call_analysis_service


SUMMARY_CLIENTS_MAX = 20


async def _summary_all_clients(db, user_id, group_ids, **scope) -> dict:
    """The scoping pass for several clients (or every client with a call log), one compact row each."""
    from ai.tools.coach_tools import call_centre_groups   # the one client set Sales Coach counts (QA S12)
    groups = await call_centre_groups(db, user_id, group_ids)
    rows, errors = [], []
    for g in groups:
        try:
            one = await call_analysis_service.summarize_analyzable_calls(db, user_id, g["id"], **scope)
        except ValueError as e:
            errors.append({"client_group_id": g["id"], "error": str(e)})
            continue
        rows.append({k: one.get(k) for k in ("group_id", "group_name", "matching_calls", "with_recording",
                                              "already_transcribed", "total_recorded_minutes",
                                              "dashboard_total_calls", "gap_note") if one.get(k) is not None})
        window = one.get("window")
    rows.sort(key=lambda r: r.get("with_recording") or 0, reverse=True)
    if not rows:
        return {"error": "None of these clients has a call log Birdy can read.", "errors": errors[:5]}
    return {
        "window": window, "clients": rows[:SUMMARY_CLIENTS_MAX], "total_clients": len(rows),
        "shown_clients": min(len(rows), SUMMARY_CLIENTS_MAX),
        "totals": {k: round(sum(r.get(k) or 0 for r in rows), 1)
                   for k in ("matching_calls", "with_recording", "already_transcribed", "total_recorded_minutes")},
        "counts_line": (lambda t: f"{t['matching_calls']:g} calls of the minimum length or more are in the call log "
                                  f"across {len(rows)} clients; {t['with_recording']:g} of them have a recording and "
                                  f"{t['already_transcribed']:g} of those are transcribed.")(
            {k: round(sum(r.get(k) or 0 for r in rows), 1)
             for k in ("matching_calls", "with_recording", "already_transcribed")}),
        "counts_note": ("Quote counts_line as it is: matching_calls are call log rows of at least the minimum "
                        "duration and with_recording the subset with a recording ('recorded calls'), not every "
                        "call. For call totals use get_call_center_stats or get_call_trend. Analysis itself is one "
                        "client at a time."),
        **({"errors": errors[:5]} if errors else {}),
    }


async def get_call_recordings_summary(
    db,
    user_id,
    group_id=None,
    preset=None,
    start_date=None,
    end_date=None,
    direction=None,
    agent_name=None,
    min_duration_seconds=None,
    group_ids=None,
    **_,
):
    if not group_id:
        # Several clients, or every client: "why did calls halve?" across the agency used to fail here.
        return await _summary_all_clients(db, user_id, group_ids, preset=preset, start_date=start_date,
                                          end_date=end_date, direction=direction, agent_name=agent_name,
                                          min_duration_seconds=min_duration_seconds)
    return await call_analysis_service.summarize_analyzable_calls(
        db,
        user_id,
        group_id,
        preset=preset,
        start_date=start_date,
        end_date=end_date,
        direction=direction,
        agent_name=agent_name,
        min_duration_seconds=min_duration_seconds,
    )


async def analyze_call_recordings(
    db,
    user_id,
    group_id,
    focus,
    confirmed=False,
    limit=10,
    preset=None,
    start_date=None,
    end_date=None,
    direction=None,
    agent_name=None,
    min_duration_seconds=None,
    **_,
):
    # Hard gate, independent of the system prompt: transcription costs real
    # money and time, so it never runs until the user has said yes to a
    # concrete scope ("analyze 10 calls from last week").
    if confirmed is not True:
        return {
            "error": "confirmation_required",
            "message": (
                "Do NOT run this tool yet. First call get_call_recordings_summary, "
                "tell the user how many calls/minutes the analysis would cover and that it costs "
                "credits, ask how many calls to analyze with a :::ui form (a radio with id "
                "\"call_count\", options e.g. 5 / 10 / 15, and \"confirm\": true so the owner presses "
                "a button), and only after their answer arrives call this tool again with confirmed=true. "
                "If the owner wants only what is already transcribed, use get_call_transcripts (free)."
            ),
        }
    result = await call_analysis_service.analyze_calls(
        db,
        user_id,
        group_id,
        focus or "What is going wrong on these calls?",
        limit=limit,
        preset=preset,
        start_date=start_date,
        end_date=end_date,
        direction=direction,
        agent_name=agent_name,
        min_duration_seconds=min_duration_seconds,
    )
    if not (isinstance(result, dict) and result.get("error")):
        from ai.team import proposals as team_proposals
        team_proposals.record({"op": team_proposals.CALLS_ANALYZED, "group_id": group_id})
    return result


async def chat_analyze_call_recordings(db, user_id, group_id, focus, confirmed=False, limit=10, **kwargs):
    """analyze_call_recordings as the chat offers it: besides the model's `confirmed`, the owner's latest message
    must have chosen how many calls (a form answer, an approved card or a typed number). The batch is that
    number, whatever limit the model passed. The MCP server has its own confirm code and calls
    analyze_call_recordings directly."""
    from ai.team import user_turn
    if confirmed is not True:
        return await analyze_call_recordings(db, user_id, group_id, focus, confirmed=False)
    count, trigger = user_turn.chosen_call_count(CALL_ANALYSIS_MAX_CALLS)
    user_turn.log_trigger("analyze_call_recordings", user_id, trigger, count, accepted=count is not None)
    if count is None:
        return user_turn.refusal("analyze_call_recordings", trigger, "transcription costs credits")
    out = await analyze_call_recordings(db, user_id, group_id, focus, confirmed=True, limit=count, **kwargs)
    if isinstance(out, dict):
        out["confirmed_by"] = {"how": trigger, "calls": count}
    return out


# ── Cached transcripts and stored analyses (free: nothing is transcribed or charged) ─────────────────────

TRANSCRIPTS_MAX = 10
TRANSCRIPT_BUDGET_CHARS = 6000


def _has_transcript():
    return {"$exists": True, "$nin": [None, ""]}


def _meta(doc: dict) -> dict:
    from datetime import datetime
    started = doc.get("started_at")
    raw = doc.get("raw_payload") or {}
    return {"call_id": str(doc.get("_id")),
            "started_at": started.isoformat() if isinstance(started, datetime) else started,
            "agent": raw.get("caller_name"), "lead_name": raw.get("lead_name"),
            "direction": doc.get("direction"), "duration_seconds": doc.get("duration_seconds")}


async def _scoped_match(db, user_id, group_id, *, preset, start_date, end_date, direction, agent_name,
                        min_duration_seconds) -> tuple[dict, str, dict]:
    """(call_logs match, window label, group) for one client, or every client when group_id is None."""
    s = call_analysis_service
    start_dt, end_dt, label = s._window_bounds(preset, start_date, end_date)
    if group_id:
        group = await s._resolve_group(db, user_id, group_id)
        match = s._build_match(user_id, group["ghl_location_id"], start_dt=start_dt, end_dt=end_dt,
                               direction=direction, agent_name=agent_name, min_duration_seconds=min_duration_seconds)
        return match, label, group
    locations = [g["ghl_location_id"] async for g in db["client_groups"].find(
        {"user_id": user_id, "ghl_location_id": {"$nin": [None, ""]}}, {"ghl_location_id": 1})]
    match = s._build_match(user_id, "", start_dt=start_dt, end_dt=end_dt, direction=direction,
                           agent_name=agent_name, min_duration_seconds=min_duration_seconds)
    match["location_id"] = {"$in": sorted(set(locations))}
    return match, label, {}


async def get_call_transcripts(db, user_id, group_id, preset=None, start_date=None, end_date=None, direction=None,
                               agent_name=None, min_duration_seconds=None, call_ids=None, limit=5, **_):
    """Calls that are already transcribed, with their transcripts (cut to fit), newest first. Reads only
    what earlier analyses cached: nothing is transcribed and no credits are used."""
    from bson import ObjectId
    from bson.errors import InvalidId
    limit = max(1, min(int(limit or 5), TRANSCRIPTS_MAX))
    match, label, group = await _scoped_match(db, user_id, group_id, preset=preset, start_date=start_date,
                                              end_date=end_date, direction=direction, agent_name=agent_name,
                                              min_duration_seconds=min_duration_seconds)
    match["transcript"] = _has_transcript()
    if call_ids:
        try:
            match = {"user_id": user_id, "location_id": match["location_id"], "transcript": _has_transcript(),
                     "_id": {"$in": [ObjectId(c) for c in call_ids]}}
        except (InvalidId, TypeError):
            return {"error": "call_ids must be the call_id values a call tool returned."}
    coll = db["call_logs"]
    available = await coll.count_documents(match)
    docs = await coll.find(match, {"started_at": 1, "direction": 1, "duration_seconds": 1, "transcript": 1,
                                   "raw_payload.caller_name": 1, "raw_payload.lead_name": 1}
                           ).sort("started_at", -1).limit(limit).to_list(limit)
    per_call = TRANSCRIPT_BUDGET_CHARS // max(1, len(docs))
    calls = []
    for d in docs:
        text = " ".join(str(d.get("transcript") or "").split())
        calls.append({**_meta(d), "transcript": text[:per_call], "transcript_chars": len(text),
                      **({"cut": True} if len(text) > per_call else {})})
    untranscribed = await coll.count_documents({**{k: v for k, v in match.items() if k not in ("transcript", "_id")},
                                                "recording_url": {"$exists": True, "$nin": [None, ""]},
                                                "transcript": {"$in": [None, ""]}}) if not call_ids else None
    return {
        "group_name": group.get("name"), "window": label, "calls": calls,
        "transcribed_in_window": available, "shown": len(calls),
        **({"recorded_not_transcribed": untranscribed} if untranscribed is not None else {}),
        "cost": "none: these transcripts were already paid for",
        "note": ("Only calls an earlier analysis transcribed are here; nothing new was transcribed. Long "
                 "transcripts are cut (cut: true); pass call_ids to read fewer calls in full. To cover the "
                 "recorded calls not yet transcribed, analyze_call_recordings costs credits and needs the "
                 "owner's choice of how many."),
    }


def checked_analysis(doc: dict) -> dict:
    """A stored batch_analysis with its summary and outcome re-read: OUTCOME/OBJECTIONS run into the summary text
    are split out, and the outcome is checked against the call's transcript and duration (voicemail only when the
    call sounds like one). Rows stored before that check are corrected on read; nothing is rewritten."""
    s = call_analysis_service
    a = dict(doc.get("batch_analysis") or {})
    if not a:
        return a
    raw = a.get("summary") or ""
    if "OUTCOME" in raw.upper() or "OBJECTIONS" in raw.upper():
        p = s.parse_summary(raw)
        a["summary"] = p["summary"]
        a["outcome"] = a.get("outcome") or p["outcome"]
        a["objections"] = a.get("objections") or p["objections"]
    a["outcome"] = s.classify_outcome(a.get("outcome"), doc.get("transcript"), doc.get("duration_seconds"),
                                      summary=a.get("summary") or "", objections=a.get("objections") or [])
    return a


async def get_call_analyses(db, user_id, group_id=None, preset=None, start_date=None, end_date=None,
                            direction=None, agent_name=None, outcome=None, limit=15, **_):
    """The analyses Birdy already ran on calls (in any chat, or from the Sales Hub), newest first: summary,
    outcome and objections per call. Free."""
    limit = max(1, min(int(limit or 15), 30))
    match, label, group = await _scoped_match(db, user_id, group_id, preset=preset, start_date=start_date,
                                              end_date=end_date, direction=direction, agent_name=agent_name,
                                              min_duration_seconds=0)
    match["$or"] = [{"batch_analysis": {"$exists": True}}, {"ai_analysis": {"$exists": True, "$nin": [None, ""]}}]
    want = str(outcome).strip().lower() if outcome else None
    coll = db["call_logs"]
    proj = {"started_at": 1, "direction": 1, "duration_seconds": 1, "batch_analysis": 1, "transcript": 1,
            "ai_analysis": 1, "raw_payload.caller_name": 1, "raw_payload.lead_name": 1}
    # Outcomes are re-checked against the transcript on read (QA round 2, C4), so an outcome filter is applied
    # after that check, over a bounded scan.
    found = await coll.find(match, proj).sort("started_at", -1).limit(limit if not want else 500).to_list(None)
    docs = []
    for d in found:
        a = d.get("batch_analysis")
        if a:
            d["batch_analysis"] = checked_analysis(d)
        if want and (d.get("batch_analysis") or {}).get("outcome") != want:
            continue
        docs.append(d)
    total = len(docs) if want else await coll.count_documents(match)
    docs = docs[:limit]
    rows, outcomes = [], {}
    for d in docs:
        a = d.get("batch_analysis") or {}
        row = {**_meta(d)}
        if a:
            row.update(summary=(a.get("summary") or "")[:400], outcome=a.get("outcome"),
                       objections=[o.get("label") for o in a.get("objections") or [] if isinstance(o, dict)],
                       asked=a.get("focus"))
            outcomes[a.get("outcome") or "unknown"] = outcomes.get(a.get("outcome") or "unknown", 0) + 1
        else:
            row["analysis"] = str(d.get("ai_analysis"))[:500]
        rows.append(row)
    if not rows:
        return {"window": label, "calls": [], "total": 0,
                "note": "No call in this scope has been analyzed yet. get_call_transcripts shows what is already "
                        "transcribed (free); analyze_call_recordings costs credits and needs the owner's yes."}
    return {"group_name": group.get("name"), "window": label, "calls": rows, "total": total, "shown": len(rows),
            "outcomes_shown": outcomes, "cost": "none: stored analyses",
            "note": "These were analyzed earlier, each against the question asked then (asked)."}


# ── Schemas ─────────────────────────────────────────────────────────────────

_SCOPE_PROPS = {
    "group_id": {
        "type": "string",
        "description": "Client group id (from get_client_groups). Required — analysis is always scoped to one client.",
    },
    "preset": {
        "type": "string",
        "description": (
            "Date-window preset. One of: today, yesterday, last_7d, last_14d, last_30d, "
            "this_month, last_month, this_quarter, last_quarter, this_year, last_year, "
            "maximum. Default last_7d. Ignored when start_date/end_date are given."
        ),
    },
    "start_date": {"type": "string", "description": "Optional explicit window start, YYYY-MM-DD."},
    "end_date": {"type": "string", "description": "Optional explicit window end (inclusive), YYYY-MM-DD."},
    "direction": {
        "type": "string",
        "description": "Optional filter: 'inbound' or 'outbound'.",
    },
    "agent_name": {
        "type": "string",
        "description": "Optional case-insensitive filter on the calling agent's name (e.g. when the user asks about one rep's calls).",
    },
    "min_duration_seconds": {
        "type": "integer",
        "description": "Skip calls shorter than this (default 20s — filters out no-connects). Set 0 to include everything.",
    },
}


def register_call_analysis_tools():
    registry.register(
        name="get_call_recordings_summary",
        description=(
            "Step 1 of call-recording analysis (cheap, no audio processed): count the call "
            "recordings available for one client in a date window — total calls, how many "
            "have recordings, total recorded minutes, breakdown by agent and direction, and "
            "how many are already transcribed. ALWAYS call this first when the user wants "
            "calls listened to / analyzed / diagnosed, then report the scope and ask the "
            "user how many calls to analyze before calling analyze_call_recordings."
        ),
        parameters={
            "type": "object",
            "properties": {
                **_SCOPE_PROPS,
                "group_id": {"type": "string", "description": "One client's group id. Leave it out (or pass "
                             "group_ids) for several clients or every client: one row each."},
                "group_ids": {"type": "array", "items": {"type": "string"},
                              "description": "Several clients at once. Default with no group_id: every client."},
            },
            "required": [],
        },
        executor=get_call_recordings_summary,
    )

    _READ_SCOPE = {**{k: v for k, v in _SCOPE_PROPS.items() if k != "min_duration_seconds"}}
    registry.register(
        name="get_call_transcripts",
        description=(
            "Read calls that are ALREADY transcribed, with their transcripts (cut to fit), newest first. Free: "
            "nothing is transcribed and no credits are used. Use it whenever the owner says to use only what is "
            "already transcribed, or to quote what was said; never start a paid analysis for that. Says how many "
            "recorded calls in the window are not transcribed yet."),
        parameters={"type": "object", "properties": {
            **_READ_SCOPE,
            "min_duration_seconds": _SCOPE_PROPS["min_duration_seconds"],
            "call_ids": {"type": "array", "items": {"type": "string"},
                         "description": "Read these calls (call_id from another call tool) instead of the newest."},
            "limit": {"type": "integer", "description": f"How many calls, 1-{TRANSCRIPTS_MAX}. Default 5."},
        }, "required": ["group_id"]},
        executor=get_call_transcripts,
    )
    registry.register(
        name="get_call_analyses",
        description=(
            "The call analyses Birdy already ran, in this chat, another chat or the Sales Hub: per call the summary, "
            "outcome (appointment_set, voicemail, not_interested...) and objections, newest first. Free. Use it "
            "first when the owner asks about calls analyzed before ('the calls you looked at', 'that analysis')."),
        parameters={"type": "object", "properties": {
            **_READ_SCOPE,
            "group_id": {"type": "string", "description": "One client. Default: every client."},
            "outcome": {"type": "string", "description": "Only calls with this outcome, e.g. appointment_set."},
            "limit": {"type": "integer", "description": "How many calls, 1-30. Default 15."},
        }, "required": []},
        executor=get_call_analyses,
    )

    registry.register(
        name="analyze_call_recordings",
        description=(
            "Step 2 of call-recording analysis (slow, costs credits): download, transcribe "
            f"(Whisper) and summarize up to {CALL_ANALYSIS_MAX_CALLS} call recordings, newest first, and "
            "return a condensed per-call summary + outcome for each so you can diagnose "
            "what's going wrong (agent performance, lead quality, objections, no-answers). "
            "NEVER call this until the user has explicitly confirmed how many calls to "
            "analyze — run get_call_recordings_summary and ask first. If more calls remain "
            "afterwards, offer the user the next batch."
        ),
        parameters={
            "type": "object",
            "properties": {
                **_SCOPE_PROPS,
                "focus": {
                    "type": "string",
                    "description": (
                        "What the user wants diagnosed, in one sentence — steers every "
                        "per-call summary (e.g. 'why are calls not converting to appointments', "
                        "'is agent John handling objections properly')."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": f"How many calls to analyze this run (1-{CALL_ANALYSIS_MAX_CALLS}). Use exactly the number the user confirmed.",
                },
                "confirmed": {
                    "type": "boolean",
                    "description": (
                        "Set true ONLY in the turn that answers your question with the number of calls "
                        "(the owner's form answer or typed number). The server checks the owner's latest "
                        "message chose a number and refuses otherwise; the batch is that number."
                    ),
                },
            },
            "required": ["group_id", "focus", "confirmed"],
        },
        executor=chat_analyze_call_recordings,
    )
