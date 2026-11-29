"""
services/cpl_targets.py
-----------------------
Which cost-per-lead target a client is judged against, and how far to trust it (QA M4).

A client's `targets.cpl` is one of three things:
  own             the owner set it for this client
  agency_default  it was copied from the agency's "default for new clients" (users.default_targets.cpl,
                  seeded by services/client_targets.defaults_for), so it says nothing about this client
  none            nothing is set

A default target made everyone look fine (a £50 default against clients whose ads cost £4 a lead) and
drove stale "turn back on" suggestions. So when the client has no own target, its own recent cost per
lead gives a derived band: the median CPL of its ads with enough leads over the last 30 days (falling back
to the client's overall CPL), with a band of 0.8x to 1.25x around it. A default target more than 3x above
or below that median is flagged implausible.

Pure functions plus one async read; no Meta call (the cached last_30d preset only).
"""

from __future__ import annotations

from statistics import median

from services.facebook_cache_shape import read_preset

OWN, DEFAULT, DERIVED, NONE = "own", "agency_default", "derived", "none"
PRESET = "last_30d"
MIN_AD_LEADS = 2           # an ad's CPL counts toward the median only with this many leads
MIN_ADS = 3                # fewer ads than this: the client's overall CPL is the median
MIN_TOTAL_LEADS = 5        # fewer leads than this in the window: no derived band at all
BAND_LOW, BAND_HIGH = 0.8, 1.25
IMPLAUSIBLE_RATIO = 3.0


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def _leads(row: dict) -> float:
    for k in ("results", "total_leads", "leads"):
        v = row.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
        try:
            return float(v)
        except (TypeError, ValueError):
            continue
    return 0.0


def derived_band(ads: list[dict]) -> dict | None:
    """{median, low, high, basis, ads, leads} from cached ad rows (spend, results), or None when there is
    too little data to say."""
    spend = sum(_num(a.get("spend")) or 0.0 for a in ads)
    leads = sum(_leads(a) for a in ads)
    if leads < MIN_TOTAL_LEADS or spend <= 0:
        return None
    cpls = [(_num(a.get("spend")) or 0.0) / _leads(a) for a in ads if _leads(a) >= MIN_AD_LEADS and _num(a.get("spend"))]
    if len(cpls) >= MIN_ADS:
        mid, basis = median(cpls), f"median CPL of {len(cpls)} ads with {MIN_AD_LEADS}+ leads, last 30 days"
    else:
        mid, basis = spend / leads, "the client's overall CPL, last 30 days (too few ads for a median)"
    return {"median": round(mid, 2), "low": round(mid * BAND_LOW, 2), "high": round(mid * BAND_HIGH, 2),
            "basis": basis, "ads": len(cpls), "leads": int(leads)}


def classify(own_value, default_value) -> str:
    """own | agency_default | none for a stored targets.cpl, given the agency default."""
    own = _num(own_value)
    if own is None:
        return NONE
    default = _num(default_value)
    if default is not None and abs(own - default) < 0.005:
        return DEFAULT
    return OWN


def resolve(stored_cpl, default_cpl, band: dict | None) -> dict:
    """What a client is judged against. `target` is the number to compare a CPL with: the own target,
    else the derived band's top, else None. `trusted` is True only for an own target."""
    source = classify(stored_cpl, default_cpl)
    stored = _num(stored_cpl)
    out = {"source": source, "stored_target": stored, "derived": band, "trusted": source == OWN,
           "target": stored if source == OWN else (band or {}).get("high"), "implausible": False, "note": None}
    if source != OWN:
        out["source_used"] = DERIVED if band else NONE
    else:
        out["source_used"] = OWN
    if source == DEFAULT:
        out["note"] = ("This CPL target is the agency's default for new clients, not one set for this client: "
                       "judge it against the derived band instead.")
        if band and stored and (stored >= band["median"] * IMPLAUSIBLE_RATIO or stored <= band["median"] / IMPLAUSIBLE_RATIO):
            out["implausible"] = True
            out["note"] = (f"The agency default CPL target ({stored:g}) is {stored / band['median']:.1f}x this client's "
                           f"own median CPL ({band['median']:g}): it is not a meaningful target here. Use the derived "
                           "band and suggest the owner sets a real target.")
    elif source == NONE:
        out["note"] = "No CPL target is set for this client." + (" Using the derived band." if band else "")
    return out


async def agency_default_cpl(db, user_id: str):
    user = await db["users"].find_one({"user_id": user_id}, {"default_targets.cpl": 1, "_id": 0}) or {}
    return (user.get("default_targets") or {}).get("cpl")


def band_for_group(group: dict) -> dict | None:
    ads = read_preset(group.get("facebook_cache") or {}, PRESET).get("ads") or []
    return derived_band(ads)


async def targets_for(db, user_id: str, group_ids: list[str] | None = None) -> list[dict]:
    """One row per client: name, currency and the resolved target (resolve())."""
    q = {"user_id": user_id}
    if group_ids:
        q["id"] = {"$in": list(group_ids)}
    else:
        q["client_status"] = {"$ne": "Inactive"}
    default = await agency_default_cpl(db, user_id)
    rows = []
    async for g in db["client_groups"].find(q, {"_id": 0, "id": 1, "name": 1, "targets.cpl": 1, "ad_account_currency": 1,
                                                 "facebook_cache.entities": 1, f"facebook_cache.presets.{PRESET}": 1,
                                                 f"facebook_cache.{PRESET}": 1}):
        res = resolve((g.get("targets") or {}).get("cpl"), default, band_for_group(g))
        rows.append({"client_group_id": g.get("id"), "name": g.get("name"),
                     "currency": g.get("ad_account_currency"), **res})
    return sorted(rows, key=lambda r: (r["source"] == OWN, (r.get("name") or "").lower()))


def default_check(default_cpl, bands: list) -> dict:
    """{implausible_default, clients_median_cpl, ratio, note} for the agency's "default for new clients" CPL
    against its clients' own median CPLs (QA3 W10: a £50 default against clients whose leads cost about £5). The
    flag is set when the default is IMPLAUSIBLE_RATIO times the clients' median or more (or that far below)."""
    default = _num(default_cpl)
    medians = [b["median"] for b in bands if b and b.get("median")]
    if default is None or not medians:
        return {"implausible_default": False, "clients_median_cpl": None, "ratio": None, "note": None}
    mid = round(median(medians), 2)
    ratio = round(default / mid, 1)
    bad = ratio >= IMPLAUSIBLE_RATIO or ratio <= 1 / IMPLAUSIBLE_RATIO
    note = (f"The default CPL target for new clients ({default:g}) is {ratio:g}x the clients' own median CPL "
            f"({mid:g}): it is only a starting default. The agents judge each client on its own target, or its own "
            "recent CPL when it has none.") if bad else None
    return {"implausible_default": bad, "clients_median_cpl": mid, "ratio": ratio, "note": note}


async def agency_default_check(db, user_id: str) -> dict:
    default = await agency_default_cpl(db, user_id)
    if _num(default) is None:
        return default_check(None, [])
    bands = []
    async for g in db["client_groups"].find({"user_id": user_id, "client_status": {"$ne": "Inactive"}},
                                            {"_id": 0, "facebook_cache.entities": 1,
                                             f"facebook_cache.presets.{PRESET}": 1, f"facebook_cache.{PRESET}": 1}):
        bands.append(band_for_group(g))
    return default_check(default, bands)


def api_target(res: dict, agency_default: dict | None = None) -> dict:
    """The cpl_target a client row serves (/api/client-groups), from resolve(). Backward compatible: `target` is
    what chat judges the client against, the derived band's top included, `source` stays the stored
    classification (own | agency_default | none) and `source_used` says what `target` is (own | derived | none).
    QA3 W10 adds `target_label` (the caption for the FE) and `implausible_default`: the stored target is the agency
    default and it is implausible for this client, or the agency default is implausible across the clients."""
    out = {k: res.get(k) for k in ("target", "source", "source_used", "trusted", "implausible", "stored_target")}
    out["target_label"] = {OWN: "client target", DERIVED: "from its own history"}.get(res.get("source_used"))
    out["implausible_default"] = bool(res.get("source") == DEFAULT and (
        res.get("implausible") or (agency_default or {}).get("implausible_default")))
    if res.get("derived"):
        out["band"] = {k: res["derived"].get(k) for k in ("median", "low", "high")}
    return out
