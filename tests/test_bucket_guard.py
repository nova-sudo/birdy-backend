from ai.orchestrator import strip_ungrounded_buckets


def test_strips_made_up_bucket_lines_and_empty_summary_heading():
    reply = ("**Lizzie Jayne's Beauty** saw fewer leads.\n\n### Summary\n- **Act · 1**: Lizzie\n- **Watch · 0**\n"
             "- **Fine · 32**: Other clients\n\n### Checklist\n☐ Today · review the ads")
    out = strip_ungrounded_buckets(reply)
    assert "Act ·" not in out and "Watch ·" not in out and "Fine ·" not in out
    assert "### Summary" not in out
    assert "☐ Today · review the ads" in out and "Lizzie Jayne's Beauty" in out


def test_plain_bucket_line_and_untouched_reply():
    assert "Act" not in strip_ungrounded_buckets("Answer.\nAct · 3 / Watch · 8 / Fine · 22\nDone.")
    text = "Nothing needs attention this week."
    assert strip_ungrounded_buckets(text) == text


def test_change_asks_get_the_previous_window():
    from ai.team.delegation import change_text
    w = {"start_date": "2026-11-16", "end_date": "2026-11-22"}
    t = change_text(w, "Why did Lizzie's leads fall?")
    assert "start_a=2026-11-09" in t and "end_a=2026-11-15" in t and "end_b=2026-11-22" in t
    assert change_text(w, "What is Aura's CPL?") == ""
    assert change_text(None, "why did it fall") == ""


def test_only_a_real_bucket_line_value_counts_as_grounded():
    from ai.orchestrator import _REAL_BUCKET_LINE
    assert _REAL_BUCKET_LINE.search('{"bucket_line": "Act · 2 / Watch · 1 / Fine · 9"}')
    assert not _REAL_BUCKET_LINE.search('{"grounding": "leave it out unless a tool returned bucket_line"}')
    assert not _REAL_BUCKET_LINE.search('{"bucket_line": ""}')
