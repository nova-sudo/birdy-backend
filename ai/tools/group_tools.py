from ai.tools.registry import registry
from core.utils import mongo_to_dict


def hotprospector_connected(group: dict) -> bool:
    """HotProspector is linked through the client's GHL location and its call_log_provider;
    hotprospector_group_id is the old link and is empty on every client set up since."""
    if group.get("hotprospector_group_id"):
        return True
    return ((group.get("call_log_provider") or "").strip().lower() == "hotprospector"
            and bool(group.get("ghl_location_id")))


def _norm(text) -> str:
    return " ".join("".join(ch if ch.isalnum() else " " for ch in str(text or "").lower()).split())


def match_groups(groups: list, query) -> list:
    """The groups whose name matches `query`, best first: exact, then contains the query, then every
    query word is in the name, then close spellings (difflib). Case and punctuation are ignored."""
    import difflib
    q = _norm(query)
    if not q:
        return list(groups)
    names = {id(g): _norm(g.get("name")) for g in groups}
    exact = [g for g in groups if names[id(g)] == q]
    if exact:
        return exact
    contains = [g for g in groups if q in names[id(g)]]
    words = q.split()
    every_word = [g for g in groups if g not in contains and all(w in names[id(g)].split() or w in names[id(g)]
                                                                  for w in words)]
    found = contains + every_word
    if found:
        return found
    close = set(difflib.get_close_matches(q, list(names.values()), n=5, cutoff=0.6))
    # also a close match on any single word of the name ("lizzy" -> "Lizzie Jayne")
    for g in groups:
        if any(difflib.get_close_matches(w, names[id(g)].split(), n=1, cutoff=0.7) for w in words):
            close.add(names[id(g)])
    return [g for g in groups if names[id(g)] in close]


async def get_client_groups(db, user_id, query=None, **kwargs):
    """Every client (or those matching `query`), without the free-text notes: with notes, 49 clients came
    to more than the 8 KB result budget and every client past ~20 alphabetically was cut off (O1).
    get_client has one client's notes."""
    cursor = db["client_groups"].find(
        {"user_id": user_id},
        {
            "id": 1,
            "name": 1,
            "meta_ad_account_id": 1,
            "ghl_location_id": 1,
            "hotprospector_group_id": 1,
            "call_log_provider": 1,
            "ad_account_currency": 1,
            "status": 1,
            "client_status": 1,
        },
    )
    docs = await cursor.to_list(length=None)
    total = len(docs)
    if query:
        docs = match_groups(docs, query)
    groups = []
    for doc in sorted(docs, key=lambda d: (d.get("name") or "").lower()) if not query else docs:
        row = {
            "id": doc.get("id"),
            "name": doc.get("name"),
            "meta_ad_account_id": doc.get("meta_ad_account_id"),
            "ghl_location_id": doc.get("ghl_location_id"),
            "hotprospector_connected": hotprospector_connected(doc),
            "currency": doc.get("ad_account_currency"),
            "status": doc.get("status"),
            "client_status": doc.get("client_status"),
        }
        # Empty fields left out: 49 rows of nulls alone came to the budget.
        groups.append({k: v for k, v in row.items() if v not in (None, "") or k in ("id", "name")})
    out = {"client_groups": groups, "total": len(groups)}
    if query:
        out["query"] = query
        out["all_clients"] = total
        if not groups:
            out["note"] = f"No client name matches {query!r}. Call without query to list all {total}."
    return out


def register_group_tools():
    registry.register(
        name="get_client_groups",
        description=("List the user's client groups (business clients): ids, names, currency and which "
                     "integrations are linked. Pass `query` with a client's name (or part of it, any case, "
                     "small typos ok) to find one client's id. Notes are not included: get_client has them."),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string",
                          "description": "Optional client name to search for. Omit to list every client."},
            },
            "required": [],
        },
        executor=get_client_groups,
    )
