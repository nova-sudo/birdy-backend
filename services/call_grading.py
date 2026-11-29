"""
services/call_grading.py
------------------------
Grading calls against the agency's rubric, from transcripts Birdy already holds.

  rubric        one per owner (`call_rubrics`, _id = user_id): criteria with a key, a label and what a good
                call does. DEFAULT_RUBRIC until the owner changes it in chat (set_call_rubric). Each change
                bumps `version`; grades keep the version they were made with.
  eligible      a call is graded only when it has a cached transcript (nothing is transcribed here), lasted
                at least MIN_GRADE_SECONDS, and reached a person (an earlier analysis did not mark it voicemail,
                no answer or wrong number, and the transcript is long enough to be a conversation). A 64-second
                "can't talk now" call is skipped, not scored 3/10.
  grade         one model call per call (CALL_ANALYSIS_SUMMARY_MODEL, Birdy's key, metered like the call
                analysis). Every score must cite the lead's or rep's own words: a quote that is not in the
                transcript drops that score to null ("no evidence") rather than keep an unsupported number.
  stored        `call_grades`, _id = "<user>|<call>|v<version>", so a call is graded once per rubric version
                and every chat (and the coaching sub-agent) reads the same grades back for free.
  cost          estimate_credits gives the cost before anything runs; the chat tool needs the owner's choice of
                how many calls (ai/team/user_turn.py), the same rule as analyze_call_recordings.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime

from ai.config import CALL_ANALYSIS_SUMMARY_MODEL, OPENAI_API_KEY

logger = logging.getLogger(__name__)

RUBRICS = "call_rubrics"
GRADES = "call_grades"

MIN_GRADE_SECONDS = 120
MIN_TRANSCRIPT_CHARS = 400            # about a minute of two people talking
MAX_GRADE_CALLS = 15
MAX_TRANSCRIPT_CHARS = 16000
SCORE_MAX = 10
# Estimate only: a grade reads the whole transcript and writes a short JSON. gpt-4o-mini, ~4k tokens in and ~400
# out, is well under a tenth of a credit; rounded up to stay conservative.
GRADE_CREDITS_PER_CALL = 0.1
NOT_REACHED = frozenset({"voicemail", "no_answer", "wrong_number"})

DEFAULT_RUBRIC = [
    {"key": "opening", "label": "Opening",
     "good": "Greets by name, says who they are and why they are calling, and checks it is a good time."},
    {"key": "discovery", "label": "Discovery",
     "good": "Asks open questions about what the lead wants, why now, and what stopped them before."},
    {"key": "objection_handling", "label": "Objection handling",
     "good": "Acknowledges each objection, answers it, and checks it is resolved before moving on."},
    {"key": "booking_attempt", "label": "Booking attempt",
     "good": "Asks for the appointment with a specific day and time, and asks again after an objection."},
    {"key": "compliance", "label": "Compliance",
     "good": "No pressure or false claims, no promises of results, respects a no, and follows the script's rules."},
]
CRITERIA_MAX = 8
KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,30}$")


class GradingError(ValueError):
    pass


# ── the rubric ────────────────────────────────────────────────────────────────

async def get_rubric(db, user_id: str) -> dict:
    """{criteria, version, is_default}."""
    doc = await db[RUBRICS].find_one({"_id": user_id})
    if not doc or not doc.get("criteria"):
        return {"criteria": DEFAULT_RUBRIC, "version": 0, "is_default": True}
    return {"criteria": doc["criteria"], "version": int(doc.get("version") or 1), "is_default": False}


def clean_criteria(criteria) -> list[dict]:
    if not isinstance(criteria, list) or not criteria:
        raise GradingError("criteria must be a non-empty list of {key, label, good}")
    if len(criteria) > CRITERIA_MAX:
        raise GradingError(f"At most {CRITERIA_MAX} criteria")
    out, seen = [], set()
    for c in criteria:
        if not isinstance(c, dict):
            raise GradingError("each criterion is {key, label, good}")
        label = " ".join(str(c.get("label") or "").split())[:40]
        key = str(c.get("key") or re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_"))[:31]
        good = " ".join(str(c.get("good") or c.get("description") or "").split())[:300]
        if not KEY_RE.match(key) or not label or not good:
            raise GradingError(f"criterion {c!r} needs a label and what a good call does ('good')")
        if key in seen:
            raise GradingError(f"criterion key {key!r} is used twice")
        seen.add(key)
        out.append({"key": key, "label": label, "good": good})
    return out


async def set_rubric(db, user_id: str, criteria) -> dict:
    clean = clean_criteria(criteria)
    current = await get_rubric(db, user_id)
    version = (current["version"] or 0) + 1
    await db[RUBRICS].update_one({"_id": user_id}, {"$set": {
        "user_id": user_id, "criteria": clean, "version": version, "updated_at": datetime.utcnow()}}, upsert=True)
    return {"criteria": clean, "version": version, "is_default": False}


# ── which calls can be graded ─────────────────────────────────────────────────

def skip_reason(doc: dict) -> str | None:
    """Why a call is not graded, or None when it can be. Whether it reached the lead is checked against the
    transcript (call_analysis_service.classify_outcome), not taken from an earlier summary's word alone."""
    from services.call_analysis_service import classify_outcome
    if (doc.get("duration_seconds") or 0) < MIN_GRADE_SECONDS:
        return f"shorter than {MIN_GRADE_SECONDS // 60} minutes"
    text = doc.get("transcript")
    outcome = ((doc.get("batch_analysis") or {}).get("outcome"))
    if outcome or isinstance(text, str):
        outcome = classify_outcome(outcome, text if isinstance(text, str) and text.strip() else None,
                                   doc.get("duration_seconds"))
    if outcome in NOT_REACHED:
        return "did not reach the lead (" + outcome.replace("_", " ") + ")"
    if not isinstance(text, str) or not text.strip():
        return "not transcribed yet"
    if len(text.strip()) < MIN_TRANSCRIPT_CHARS:
        return "too little was said to grade"
    return None


def estimate_credits(n_calls: int, transcribe_seconds: float = 0.0, markup: float = 1.0) -> float:
    """Grading n calls, plus transcribing `transcribe_seconds` of audio first (Whisper, per minute, x markup)."""
    from credits import WHISPER_CENTS_PER_MINUTE
    whisper = (max(0.0, transcribe_seconds) / 60.0) * WHISPER_CENTS_PER_MINUTE * markup
    return round(n_calls * GRADE_CREDITS_PER_CALL + whisper, 2)


# ── one grade ─────────────────────────────────────────────────────────────────

def _system(criteria: list[dict]) -> str:
    lines = "\n".join(f'- "{c["key"]}" ({c["label"]}): {c["good"]}' for c in criteria)
    return (
        "You grade one sales call for a marketing agency's call centre against its rubric. Score each criterion "
        f"0-{SCORE_MAX} (0 = not done at all, {SCORE_MAX} = done as well as it can be). For EVERY score, quote the "
        "words from the transcript that justify it, copied exactly (at most 25 words). If the call gives no "
        "evidence for a criterion (e.g. no objection was raised), give null and no quote. Never invent words.\n"
        f"Rubric:\n{lines}\n"
        'Reply with JSON only: {"scores": {"<key>": {"score": <int|null>, "quote": "<exact words|null>", '
        '"note": "<one short sentence>"}}, "booked": <true|false>, "objections": [{"label": "<short lowercase>", '
        '"quote": "<exact words>"}], "coaching": "<the one thing the rep should do differently>"}'
    )


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", " ".join(str(text or "").lower().split()))


def check_quotes(grade: dict, transcript: str, criteria: list[dict]) -> dict:
    """Keep a score only when its quote is really in the transcript; otherwise null with 'no evidence'."""
    hay = _norm(transcript)
    scores_in = grade.get("scores") if isinstance(grade.get("scores"), dict) else {}
    scores = {}
    for c in criteria:
        s = scores_in.get(c["key"]) if isinstance(scores_in.get(c["key"]), dict) else {}
        score, quote = s.get("score"), s.get("quote")
        ok_score = isinstance(score, (int, float)) and not isinstance(score, bool) and 0 <= score <= SCORE_MAX
        ok_quote = isinstance(quote, str) and len(_norm(quote)) >= 4 and _norm(quote) in hay
        if ok_score and ok_quote:
            scores[c["key"]] = {"score": int(round(score)), "quote": quote.strip()[:240],
                                "note": str(s.get("note") or "")[:200]}
        else:
            scores[c["key"]] = {"score": None, "quote": None,
                                "note": "no evidence in the call" if ok_score and not ok_quote
                                else str(s.get("note") or "not applicable on this call")[:200]}
    objections = []
    for o in grade.get("objections") or []:
        if isinstance(o, dict) and o.get("label") and isinstance(o.get("quote"), str) and _norm(o["quote"]) in hay:
            objections.append({"label": str(o["label"]).lower()[:60], "quote": o["quote"].strip()[:200]})
    scored = [v["score"] for v in scores.values() if v["score"] is not None]
    return {"scores": scores, "overall": round(sum(scored) / len(scored), 1) if scored else None,
            "booked": bool(grade.get("booked")), "objections": objections[:5],
            "coaching": str(grade.get("coaching") or "")[:300]}


async def _grade_one(openai_client, doc: dict, criteria: list[dict]) -> tuple[dict, int, int]:
    raw = doc.get("raw_payload") or {}
    header = (f"Call: rep={raw.get('caller_name') or 'unknown'}, direction={doc.get('direction') or 'unknown'}, "
              f"duration={doc.get('duration_seconds') or 0}s\n\nTranscript:\n")
    resp = await openai_client.chat.completions.create(
        model=CALL_ANALYSIS_SUMMARY_MODEL,
        messages=[{"role": "system", "content": _system(criteria)},
                  {"role": "user", "content": header + doc["transcript"][:MAX_TRANSCRIPT_CHARS]}],
        temperature=0.1, max_tokens=700, response_format={"type": "json_object"},
    )
    u = getattr(resp, "usage", None)
    try:
        parsed = json.loads(resp.choices[0].message.content or "{}")
    except (TypeError, ValueError):
        parsed = {}
    return (check_quotes(parsed if isinstance(parsed, dict) else {}, doc["transcript"], criteria),
            getattr(u, "prompt_tokens", 0) or 0, getattr(u, "completion_tokens", 0) or 0)


def grade_id(user_id: str, call_id, version: int) -> str:
    return f"{user_id}|{call_id}|v{version}"


async def grade_calls(db, user_id: str, docs: list[dict], *, group: dict, session_id: str | None = None,
                      openai_client=None) -> dict:
    """Grade the given call_logs docs (already filtered to eligible ones) with the owner's rubric. Calls graded
    before with this rubric version are read back, not paid for again. Charges the model tokens once."""
    rubric = await get_rubric(db, user_id)
    criteria, version = rubric["criteria"], rubric["version"]
    if openai_client is None:
        if not OPENAI_API_KEY:
            raise GradingError("OPENAI_API_KEY is not configured — grading needs it.")
        from openai import AsyncOpenAI
        openai_client = AsyncOpenAI(api_key=OPENAI_API_KEY)
    rows, tok_in, tok_out, graded_now = [], 0, 0, 0
    for doc in docs:
        gid = grade_id(user_id, doc["_id"], version)
        existing = await db[GRADES].find_one({"_id": gid})
        if existing:
            rows.append(existing)
            continue
        try:
            grade, tin, tout = await _grade_one(openai_client, doc, criteria)
        except Exception as e:  # noqa: BLE001 — one failed call is a row, not a failed batch
            logger.warning("grading failed for call %s: %s", doc.get("_id"), e)
            rows.append({"call_id": str(doc["_id"]), "error": str(e)[:200]})
            continue
        tok_in, tok_out, graded_now = tok_in + tin, tok_out + tout, graded_now + 1
        raw = doc.get("raw_payload") or {}
        started = doc.get("started_at")
        row = {"_id": gid, "user_id": user_id, "call_id": str(doc["_id"]), "client_group_id": group.get("id"),
               "client_name": group.get("name"), "rep": raw.get("caller_name"), "lead_name": raw.get("lead_name"),
               "started_at": started, "duration_seconds": doc.get("duration_seconds"),
               "rubric_version": version, **grade, "graded_at": datetime.utcnow(), "session_id": session_id}
        await db[GRADES].replace_one({"_id": gid}, row, upsert=True)
        rows.append(row)
    if tok_in or tok_out:
        try:
            from credits import record_usage
            await record_usage(db, user_id, model=CALL_ANALYSIS_SUMMARY_MODEL, prompt_tokens=tok_in,
                               completion_tokens=tok_out, model_calls=graded_now, mode="managed",
                               feature="call_grading", session_id=session_id)
        except Exception:
            logger.debug("call grading credit metering skipped", exc_info=True)
    return {"rows": rows, "graded_now": graded_now, "rubric": rubric}


# ── reading grades back ───────────────────────────────────────────────────────

def summarize(rows: list[dict], criteria: list[dict]) -> dict:
    """Per-rep averages per criterion and overall, plus a weekly trend of the overall score."""
    reps: dict = {}
    for r in rows:
        if r.get("error"):
            continue
        rep = r.get("rep") or "unknown"
        b = reps.setdefault(rep, {"calls": 0, "overall": [], "booked": 0, **{c["key"]: [] for c in criteria},
                                  "weeks": {}})
        b["calls"] += 1
        b["booked"] += 1 if r.get("booked") else 0
        if r.get("overall") is not None:
            b["overall"].append(r["overall"])
            started = r.get("started_at")
            if isinstance(started, datetime):
                week = started.date().isocalendar()
                b["weeks"].setdefault(f"{week[0]}-W{week[1]:02d}", []).append(r["overall"])
        for c in criteria:
            s = ((r.get("scores") or {}).get(c["key"]) or {}).get("score")
            if s is not None:
                b[c["key"]].append(s)
    avg = lambda xs: round(sum(xs) / len(xs), 1) if xs else None  # noqa: E731
    out = []
    for rep, b in reps.items():
        out.append({"rep": rep, "calls_graded": b["calls"], "booked": b["booked"], "overall": avg(b["overall"]),
                    "by_criterion": {c["key"]: avg(b[c["key"]]) for c in criteria},
                    "trend": [{"week": w, "overall": avg(v), "calls": len(v)} for w, v in sorted(b["weeks"].items())]})
    out.sort(key=lambda r: (r["overall"] is None, r["overall"] or 0))
    return {"by_rep": out}
