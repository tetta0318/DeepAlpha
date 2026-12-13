"""Probe the sources behind the last closed cycle of a version 2 continuous task, without the model or Gleaner.

Public: probe_step. Fetches at most 20 earlier page and search URLs again through the cycle's Fetcher, compares the
text hashes, saves review/probes/<cycle>-<n>.json once and, on a change, reserves the next cycle. The caller holds
.ops.lock; no page text is stored.
"""

from datetime import datetime, timezone
from uuid import uuid4

from ..failpoint import failpoint
from ..workspace import InitialSubmission, probe_records, save_ops, save_probe
from .acquire import cycle_fetcher
from .evidence import evidence_attachments
from .handoff import MAX_CHANGED

_ORDER = {"basis": 0, "search": 1, "other": 2}


def _candidates(directory, state):
    """Return the answered fetch nodes to probe: basis pages, searches, other pages; one per type and URL; first 20."""
    root = state["nodes"][state["tree"]["root_node_id"]]
    decision = InitialSubmission(directory, cycle=state["cycle"]).read_slice_file(root["slice_id"], "decision.json")["decision"]
    basis = set(evidence_attachments(directory, state, [item["source"] for item in decision["evidence"]]))
    ranked, seen = [], set()
    for node in state["nodes"].values():
        if node["kind"] != "acquire" or node["status"] != "answered":
            continue
        request = node["request"]
        key = (request["type"], request.get("url"))
        if key in seen:
            continue
        seen.add(key)
        group = "search" if request["type"] == "search" else "basis" if node["result_path"] in basis else "other"
        ranked.append((_ORDER[group], len(ranked), node))
    return [node for *_, node in sorted(ranked, key=lambda item: item[:2])][:MAX_CHANGED]


def _previous(directory, state, records, node):
    """Return the last known text hash: the latest successful probe of this cycle, else the cycle's fetch.json."""
    request = node["request"]
    value = InitialSubmission(directory, cycle=state["cycle"]).read_fetch_file(node["fetch_id"], "fetch.json")["text_sha256"]
    for record in records:
        for item in record["urls"]:
            if (item["type"], item["url"]) == (request["type"], request.get("url")) and item["current_sha256"]:
                value = item["current_sha256"]
    return value


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def probe_step(directory, ops: dict, now: datetime, fetcher=None) -> str | None:
    """Probe once for the waiting task ``ops``; return None (nothing to probe), unchanged, probe_failed or changed.

    ``now`` stamps the record. A saved changed record that no cycle has used yet is taken
    again instead of probing, so a stop between the record and the transition loses nothing. The changed case saves
    ops itself (the transition); the other cases leave ops to the caller.
    """
    last = ops["last_closed_cycle"]
    if (ops["status"] != "waiting_review" or last is None or ops["pending_source"] is not None
            or ops["transition"] is not None):
        return None
    state = InitialSubmission(directory, cycle=last).cycle_state()
    if state.get("single_cycle", {}).get("version") != 2:
        return None
    records = probe_records(directory, last)
    if records and records[-1]["result"] == "changed":
        record = records[-1]
    else:
        nodes = _candidates(directory, state)
        if not nodes:
            return None
        fetcher = fetcher or cycle_fetcher(directory, state)
        items = []
        for node in nodes:
            request = node["request"]
            outcome = fetcher.fetch(request)
            current = outcome.record["text_sha256"] if outcome.record["outcome"] == "retrieved" else None
            previous = _previous(directory, state, records, node)
            status = "failed" if current is None else "changed" if current != previous else "unchanged"
            items.append({"type": request["type"], "url": request.get("url"), "previous_sha256": previous,
                          "current_sha256": current, "status": status, "reason": outcome.record["reason"],
                          "at": _stamp(now)})
        statuses = {item["status"] for item in items}
        result = "changed" if "changed" in statuses else "probe_failed" if statuses == {"failed"} else "unchanged"
        record = {"version": 1, "cycle": last, "serial": len(records) + 1, "at": _stamp(now), "urls": items,
                  "changed": [item["url"] for item in items if item["status"] == "changed"], "result": result}
        save_probe(directory, record)
    if record["result"] != "changed":
        return record["result"]
    ref = save_probe(directory, record)  # idempotent: the same bytes give the same reference
    ops["transition"] = {"cycle": last + 1, "root_slice_id": str(uuid4()), "previous_report_sha256":
                         state["single_cycle"]["report"]["sha256"], "source": None, "trigger": "new_information",
                         "provenance": None, "probe": ref}
    save_ops(directory, ops)
    failpoint("ops.transition_saved")
    return "changed"
