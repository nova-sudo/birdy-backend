import json
from typing import Any

from ai.config import MAX_RESULT_CHARS


# Fields a tool works out over all its data for the answer to copy (ai/team/grounding.py reads them).
READY_FIELDS = ("answer_line", "bucket_line", "counted_line", "window_text", "table", "leak", "leak_text", "answer_note",
                "partial_day", "speed_table", "objection_line", "meta_access_line", "windows_moved", "label_a",
                "label_b")


def serialize_with_truncation(result: Any) -> str:
    """Serialize a tool result to JSON, truncating with an explicit marker if oversized."""
    serialized = json.dumps(result, default=str)
    if len(serialized) > MAX_RESULT_CHARS:
        # The ready answer lines were worked out over the whole result: they survive the cut, at the top, so the
        # answer and the server's format checks still have them (QA3 G1: a 31k health check lost its lines).
        ready = {k: result[k] for k in READY_FIELDS
                 if isinstance(result, dict) and result.get(k) not in (None, "", [], {})} if isinstance(result, dict) else {}
        ready_note = (" The ready fields at the top (answer_line, bucket_line, ...) cover the whole result: "
                      "copy them as given." if ready else "")
        preview_len = max(1000, MAX_RESULT_CHARS - 500 - len(json.dumps(ready, default=str)))
        # Wrap an explicit, VALID-JSON truncation marker so the model
        # can't silently work off half-cut data.
        return json.dumps({
            **ready,
            "_truncated": True,
            "_original_length": len(serialized),
            "_note": (
                "Tool response exceeded the size budget and was truncated. "
                "Re-call with narrower filters (fewer groups, shorter date range, "
                "or a specific level) before making any claim about the data. "
                "DO NOT fabricate values for what was cut off." + ready_note
            ),
            "preview": serialized[:preview_len],
        })
    return serialized


# compare_periods across a whole agency: ~1.3 KB a client in full, so anything over a handful of
# clients blew the budget and the agent could only say "too much data". Over budget, each client
# becomes one short row of the figures a media buyer reads first; the agency totals stay in full.
_COMPACT_METRICS = ("spend", "results", "cpl", "ctr", "cpm")


def _compact_compare(payload: dict) -> dict:
    def row(g: dict) -> dict:
        changes = g.get("changes") or {}
        out = {"group_id": g.get("group_id"), "group_name": g.get("group_name"), "currency": g.get("currency")}
        for m in _COMPACT_METRICS:
            c = changes.get(m) or {}
            out[m] = [c.get("value_a"), c.get("value_b"), c.get("pct_change")]
        return out

    groups = payload.get("groups") or []
    return {
        "overall": payload.get("overall"),
        "preset_a": payload.get("preset_a"), "preset_b": payload.get("preset_b"),
        **{k: payload[k] for k in ("window_a", "window_b", "warning", "errors") if payload.get(k)},
        "total_groups": payload.get("total_groups"),
        "groups": [row(g) for g in groups],
        "_note": (
            f"Compact view: one row per client for the {len(groups)} clients with the most spend, each metric as "
            "[period_a value, period_b value, percent change] (results = leads as Meta counts them). `overall` covers "
            "every client. This is enough to answer; for one client's full metrics call again with its group_ids."
        ),
    }


# get_account_summary across an agency: 20 rows, each with five GHL tags, came to over 8 KB, so the
# "biggest mover" question got "tool response too large" and called it again and again (O3). In chat
# each client is the figures an answer uses; the tags have their own tool (get_ghl_tag_breakdown).
_SUMMARY_ROW_KEYS = ("rank", "group_id", "group_name", "currency", "spend", "leads", "cpl", "ctr", "cpm",
                     "ghl_contacts")
_SUMMARY_TOTAL_KEYS = ("currency", "spend", "leads", "cpl", "ctr", "cpm", "clients", "ghl_contacts", "note")


# With vs_previous each row carries its change; ctr, cpm and contacts make room for it.
_SUMMARY_CHANGE_ROW_KEYS = ("rank", "group_id", "group_name", "currency", "spend", "leads", "cpl", "before",
                            "change", "bucket")


def _compact_summary(payload: dict) -> dict:
    def pick(d: dict, keys) -> dict:
        return {k: d.get(k) for k in keys if d.get(k) is not None}

    if payload.get("previous_window"):
        out = {k: v for k, v in payload.items() if k not in ("groups", "overall", "totals_by_currency")}
        out["totals_by_currency"] = {c: pick(t, ("spend", "leads", "cpl", "clients"))
                                     for c, t in (payload.get("totals_by_currency") or {}).items()}
        out["groups"] = [pick(g, _SUMMARY_CHANGE_ROW_KEYS) for g in payload.get("groups") or []]
        return out

    out = {k: v for k, v in payload.items() if k not in ("groups", "overall", "totals_by_currency")}
    out["overall"] = pick(payload.get("overall") or {}, _SUMMARY_TOTAL_KEYS)
    out["totals_by_currency"] = {c: pick(t, _SUMMARY_TOTAL_KEYS) for c, t in (payload.get("totals_by_currency") or {}).items()}
    out["groups"] = [pick(g, _SUMMARY_ROW_KEYS) for g in payload.get("groups") or []]
    out["_note"] = ("Compact view: per client the figures an answer needs. GHL tags are left out; "
                    "get_ghl_tag_breakdown has them. This is enough to answer — don't call it again with the "
                    "same arguments.")
    return out


def shape_for_chat(tool_name: str, result: Any) -> Any:
    """A smaller form of a result that would otherwise be truncated, for the tools that have one."""
    if tool_name == "compare_periods" and isinstance(result, dict) and isinstance(result.get("groups"), list):
        if len(json.dumps(result, default=str)) > MAX_RESULT_CHARS:
            return _compact_compare(result)
    if tool_name == "get_account_summary" and isinstance(result, dict) and isinstance(result.get("groups"), list):
        return _compact_summary(result)
    return result


# ── Repeated identical tool calls (O3) ─────────────────────────────────────────
# One "biggest mover" question ran get_account_summary ~6 times and get_client_groups ~5 times with the
# same arguments and burned 332 credits. A third identical call (same name, same arguments) in one reply
# is refused with a note to answer from what was already fetched.
MAX_IDENTICAL_CALLS = 2


def call_key(tool_name: str, args: Any) -> str:
    try:
        return tool_name + ":" + json.dumps(args, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return tool_name + ":" + repr(args)


def repeat_refusal(tool_name: str, times: int) -> str:
    return json.dumps({
        "error": "repeated_call",
        "tool": tool_name,
        "_note": (
            f"{tool_name} was already called {times} times in this reply with exactly these arguments, and "
            "the result does not change. It was not run again. Use the result you already have; if it was "
            "cut short, call with narrower arguments (fewer clients, another level) or a different tool, "
            "or answer and say what you could not check."
        ),
    })


def error_payload(tool_name: str, message: str) -> str:
    """Structured error JSON so the LLM recognizes 'the call failed' rather than 'the answer is empty'."""
    return json.dumps({
        "error": message,
        "tool": tool_name,
        "_note": (
            "This tool call failed. Tell the user the tool errored out "
            "and what you attempted — do not answer their question with "
            "fabricated data."
        ),
    })
