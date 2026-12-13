"""Prepare, execute, reuse, finalize and settle acquire nodes of the question tree.

Entries: step (prepare and execute), settle (write missing results), cycle_fetcher, verify_fetch.
Order of durable writes: state "prepared" -> acquire.json -> body.bin/text.md -> fetch.json (commit
point) -> state "finalized" -> result.md -> result_sha256 in the state. Never imports tree.
"""

from copy import deepcopy
import hashlib
import json
import os
from uuid import uuid4

from ..acquire import Fetcher, FixtureTransport, HttpsTransport, SystemClock, VirtualClock
from ..failpoint import failpoint
from ..research import render_material
from ..workspace import (
    HostRecords, InitialSubmission, InvalidTaskRecord, ResultConflict, save_state, write_result,
)
from .acquire_verify import CODE, expected_record, fetch_entry, verify_fetch
from .catalog import load_catalog
from .inputs import fetch_path

__all__ = ["MAX_PER_ADVANCE", "cycle_fetcher", "settle", "step", "verify_fetch"]
MAX_PER_ADVANCE = 4
_TERMINAL = ("answered", "failed")


def web_environment():
    """Return (transport, clock): the fixture web when DEEPALPHA_WEB_FIXTURE is set, else the real ones."""
    fixture = os.environ.get("DEEPALPHA_WEB_FIXTURE")
    return (FixtureTransport(fixture), VirtualClock(fixture)) if fixture else (HttpsTransport(), SystemClock())


def cycle_fetcher(directory, state, catalog=None):
    """Return the Fetcher of a version 2 cycle (fixture web when DEEPALPHA_WEB_FIXTURE is set), or None."""
    catalog = catalog or load_catalog(directory, state)
    if catalog is None:
        return None
    return Fetcher(catalog, *web_environment(), HostRecords(directory))


def request_sha256(request):
    data = json.dumps(request, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def prepare(directory, state):
    """Add a prepared fetch for every pending acquire node, then save the state (before any file)."""
    pending = [n["node_id"] for n in state["nodes"].values() if n["kind"] == "acquire" and n["status"] == "pending"]
    if not pending:
        return state
    state = deepcopy(state)
    fetches = state.setdefault("fetches", [])
    for node_id in pending:
        node = state["nodes"][node_id]
        previous = next((f for f in fetches if f["fetch_id"] == node["fetch_id"]), None)
        if previous is None:
            fetch_id, attempt = node["fetch_id"], 1
        elif previous["status"] == "failed" and previous["transient"] and previous["attempt"] == 1:
            fetch_id, attempt = str(uuid4()), 2
        else:
            raise InvalidTaskRecord(f"{CODE}: acquire node {node_id} cannot be prepared again")
        fetches.append({"fetch_id": fetch_id, "node_id": node_id, "attempt": attempt, "status": "prepared",
                        "reason": None, "transient": None, "input_sha256": request_sha256(node["request"]),
                        "fetch_sha256": None})
        node.update(status="running", fetch_id=fetch_id, attempt=attempt, reason=None)
    save_state(directory, state)
    failpoint("acquire.prepared")
    return state


def _reusable(workspace, directory, state, entry):
    """Return (fetch.json, source id) of the first finalized fetch that answers the same request."""
    request = state["nodes"][entry["node_id"]]["request"]
    for other in state["fetches"]:
        if other["fetch_id"] == entry["fetch_id"] or other["fetch_sha256"] is None:
            continue
        fetch = workspace.read_fetch_file(other["fetch_id"], "fetch.json")
        old = fetch["request"]
        if (old["type"], old["url"]) == (request["type"], request["url"]) and (
                fetch["outcome"] == "retrieved" or (fetch["outcome"] == "failed" and not fetch["transient"])):
            verify_fetch(directory, state, other["fetch_id"], result=False)
            return fetch, other["fetch_id"]
    return None, None


def _fetch_once(workspace, directory, state, entry, fetcher):
    """Write body files and fetch.json for a prepared fetch that has no fetch.json yet."""
    fetch_id = entry["fetch_id"]
    node = state["nodes"][entry["node_id"]]
    for name in ("body.bin", "text.md"):
        workspace.remove_fetch_file(fetch_id, name)
    source, source_id = _reusable(workspace, directory, state, entry)
    if source is not None:
        body = workspace.read_fetch_file(source_id, "body.bin") if source["outcome"] == "retrieved" else None
        text = workspace.read_fetch_file(source_id, "text.md") if body is not None else None
        record = {**source, "requests": [], "reused_from": source_id}
    else:
        outcome = fetcher.fetch(node["request"])
        body, text = outcome.body, outcome.text
        record = {**outcome.record, "reused_from": None}
    record.update(fetch_version=1, fetch_id=fetch_id, node_id=entry["node_id"], attempt=entry["attempt"],
                  request=node["request"], catalog_sha256=expected_record(state, entry)["catalog_sha256"])
    if body is not None:
        workspace.write_fetch_file(fetch_id, "body.bin", body, immutable=False)
        workspace.write_fetch_file(fetch_id, "text.md", text, immutable=False)
        failpoint("acquire.body_written")
    workspace.write_fetch_file(fetch_id, "fetch.json", record, immutable=True)
    failpoint("acquire.fetched")


def _write_result(directory, state, node_id):
    """Write result.md once from fetch.json and text.md, then record its hash in the state."""
    node = state["nodes"][node_id]
    if node["status"] not in _TERMINAL or node["result_sha256"] is not None:
        return state
    workspace = InitialSubmission(directory, cycle=state["cycle"])
    fetch = verify_fetch(directory, state, node["fetch_id"], result=False)
    text = workspace.read_fetch_file(node["fetch_id"], "text.md") if fetch["outcome"] == "retrieved" else None
    try:
        digest = write_result(directory, node, render_material(node, fetch, text))
    except ResultConflict:
        raise InvalidTaskRecord(f"{CODE}: result.md of {node['fetch_id']} differs from the rendered material") from None
    failpoint("acquire.result_written")
    state = deepcopy(state)
    state["nodes"][node_id]["result_sha256"] = digest
    save_state(directory, state)
    return state


def _finalize(directory, state, fetch_id):
    workspace = InitialSubmission(directory, cycle=state["cycle"])
    fetch = workspace.read_fetch_file(fetch_id, "fetch.json")
    state = deepcopy(state)
    entry = fetch_entry(state, fetch_id)
    node = state["nodes"][entry["node_id"]]
    entry.update(fetch_sha256=hashlib.sha256(workspace.fetch_file(fetch_id, "fetch.json").read_bytes()).hexdigest(),
                 reason=fetch["reason"], transient=fetch["transient"])
    path = fetch_path(state, fetch_id, "result.md")
    if fetch["outcome"] == "retrieved":
        entry["status"] = "retrieved"
        node.update(status="answered", reason=None, result_path=path)
    elif fetch["transient"] and entry["attempt"] == 1:
        entry["status"] = "failed"
        node.update(status="pending", reason=fetch["reason"])
    else:
        entry["status"] = "failed"
        node.update(status="failed", reason=fetch["reason"], result_path=path)
    save_state(directory, state)
    failpoint("acquire.finalized")
    return _write_result(directory, state, node["node_id"])


def _execute(directory, state, fetch_id, fetcher):
    workspace = InitialSubmission(directory, cycle=state["cycle"])
    entry = fetch_entry(state, fetch_id)
    workspace.write_fetch_file(fetch_id, "acquire.json", expected_record(state, entry), immutable=True)
    if not workspace.fetch_file(fetch_id, "fetch.json").exists():
        _fetch_once(workspace, directory, state, entry, fetcher())
    verify_fetch(directory, state, fetch_id, result=False)
    return _finalize(directory, state, fetch_id)


def settle(directory, state):
    """Write the result.md of terminal acquire nodes whose hash is not recorded yet (restart after a stop)."""
    for node_id, node in list(state["nodes"].items()):
        if node["kind"] == "acquire":
            state = _write_result(directory, state, node_id)
    return state


def step(directory, state, catalog, fetcher=None):
    """Prepare pending acquire nodes and execute up to MAX_PER_ADVANCE prepared fetches in record order."""
    state = prepare(directory, state)
    prepared = [f["fetch_id"] for f in state.get("fetches", []) if f["status"] == "prepared"]
    workspace = InitialSubmission(directory, cycle=state["cycle"])
    for fetch_id in prepared:
        workspace.write_fetch_file(fetch_id, "acquire.json", expected_record(state, fetch_entry(state, fetch_id)),
                                   immutable=True)
    cache = [fetcher]

    def lazy():
        if cache[0] is None:
            if catalog is None:
                raise InvalidTaskRecord("catalog_changed: acquire nodes need a source catalog")
            cache[0] = cycle_fetcher(directory, state, catalog)
        return cache[0]

    for fetch_id in prepared[:MAX_PER_ADVANCE]:
        state = _execute(directory, state, fetch_id, lazy)
    return state
