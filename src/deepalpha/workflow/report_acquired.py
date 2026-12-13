"""Verify the acquisition records of a version 2 cycle and gather its report sections.

Entries: verify_records, page_labels, acquired_view. Reads records only; imports no report writer.
"""

from ..research import page_label, reason_text
from ..workspace import InvalidTaskRecord
from .acquire_verify import verify_fetch
from .catalog import load_catalog
from .evidence import Evidence


def verify_records(directory, state):
    """Check the catalog and every fetch before a report is made; return {fetch_id: fetch.json}."""
    load_catalog(directory, state)
    return {entry["fetch_id"]: verify_fetch(directory, state, entry["fetch_id"]) for entry in state["fetches"]}


def _answered(state):
    return [n for n in state["nodes"].values() if n["kind"] == "acquire" and n["status"] == "answered"]


def page_labels(state, fetches):
    """Map the result.md of every answered page to its link text, 取得「title or final_url」."""
    return {n["result_path"]: page_label(fetches[n["fetch_id"]]["title"], fetches[n["fetch_id"]]["final_url"])
            for n in _answered(state) if n["request"]["type"] == "page"}


def _claims(ev, claims, labels):
    rows = []
    for claim in claims:
        links = [(labels[path], path) for path in ev.support(claim["sources"])]
        rows.append({"statement": claim["statement"], "basis": claim["basis"], "links": links})
    return rows


def acquired_view(directory, state, decision, fetches, labels):
    """Return the version 2 sections (labels map every original path to its link text): acquisition record, claims, retrieved and unobtainable materials."""
    ev = Evidence(directory, state)
    claims = decision.get("claims", []) if decision["action"] == "answer" else []
    used = set(ev.reachable([e["source"] for e in decision["evidence"]]
                            + [s for c in claims for s in c["sources"]]))
    pages = []
    for node in _answered(state):
        fetch = fetches[node["fetch_id"]]
        earlier = [f["reason"] for f in state["fetches"]
                   if f["node_id"] == node["node_id"] and f["fetch_id"] != node["fetch_id"] and f["status"] == "failed"]
        pages.append({
            "title": fetch["title"], "final_url": fetch["final_url"], "retrieved_at": fetch["retrieved_at"],
            "http_status": fetch["http_status"], "text_sha256": fetch["text_sha256"],
            "path": node["result_path"], "search": node["request"]["type"] == "search",
            "used": node["result_path"] in used, "prior": "、".join(earlier)})
    failed = []
    for node in state["nodes"].values():
        if node["kind"] != "acquire" or node["status"] != "failed":
            continue
        fetch, request = fetches[node["fetch_id"]], node["request"]
        try:
            description = reason_text(fetch["reason"])
        except ValueError as exc:
            raise InvalidTaskRecord(f"fetch_record_changed: {exc}") from None
        failed.append({
            "url": request["url"] if request["type"] == "page" else None,
            "query": request.get("query"), "source": request["source"], "description": description,
            "reason": fetch["reason"], "http_status": fetch["http_status"], "attempt": fetch["attempt"]})
    acquisition = state["single_cycle"]["acquisition"]
    return {"catalog_sha256": acquisition["catalog_sha256"], "started_at": acquisition["started_at"],
            "claims": _claims(ev, claims, labels),
            "pages": pages, "failed": failed}
