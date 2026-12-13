"""Check the records of one fetch against the state (記録の照合). Entry: verify_fetch, expected_record.

Every mismatch is InvalidTaskRecord with the code fetch_record_changed. Imports no other workflow module.
"""

import hashlib

from ..research import render_material
from ..workspace import InitialSubmission, InvalidTaskRecord

CODE = "fetch_record_changed"
_TERMINAL = ("answered", "failed")


def _fail(why):
    raise InvalidTaskRecord(f"{CODE}: {why}")


def fetch_entry(state, fetch_id):
    """Return the state record of a fetch, or raise fetch_record_changed."""
    entry = next((f for f in state.get("fetches", []) if f["fetch_id"] == fetch_id), None)
    if entry is None:
        _fail(f"unknown fetch {fetch_id}")
    return entry


def expected_record(state, entry):
    """Return the deterministic acquire.json of a fetch, derived from the state alone."""
    node = state["nodes"][entry["node_id"]]
    return {"acquire_version": 1, "task_id": state["task_id"], "fetch_id": entry["fetch_id"],
            "node_id": entry["node_id"], "attempt": entry["attempt"], "request": node["request"],
            "catalog_sha256": state["single_cycle"]["acquisition"]["catalog_sha256"]}


def _read(workspace, fetch_id, name, required=True):
    try:
        return workspace.read_fetch_file(fetch_id, name)
    except FileNotFoundError:
        if required:
            _fail(f"{name} of {fetch_id} is missing")
        return None


def _check_files(workspace, fetch_id, fetch):
    """Step 4: the body and text of a retrieved fetch match fetch.json; a failed one has neither."""
    body, text = _read(workspace, fetch_id, "body.bin", False), _read(workspace, fetch_id, "text.md", False)
    if fetch["outcome"] == "failed":
        if body is not None or text is not None:
            _fail(f"failed fetch {fetch_id} has body files")
        return None
    if fetch["outcome"] != "retrieved" or body is None or text is None:
        _fail(f"retrieved fetch {fetch_id} lacks body.bin or text.md")
    raw = text.encode("utf-8")
    if (hashlib.sha256(body).hexdigest(), len(body)) != (fetch["body_sha256"], fetch["body_bytes"]) or (
            hashlib.sha256(raw).hexdigest(), len(text)) != (fetch["text_sha256"], fetch["text_chars"]):
        _fail(f"body files of {fetch_id} differ from fetch.json")
    return text


def verify_fetch(directory, state, fetch_id, *, result=True):
    """Run the five checks for one fetch and return its fetch.json (None while it is not fetched).

    With ``result=False`` the result.md check (5) is skipped, for use before result.md is written.
    """
    workspace = InitialSubmission(directory, cycle=state["cycle"])
    entry = fetch_entry(state, fetch_id)
    try:
        if _read(workspace, fetch_id, "acquire.json") != expected_record(state, entry):  # 1
            _fail(f"acquire.json of {fetch_id} differs from the state")
        fetch = _read(workspace, fetch_id, "fetch.json", False)
        if fetch is None:
            if entry["fetch_sha256"] is not None:
                _fail(f"fetch.json of {fetch_id} is missing")
            return None
        acquire = expected_record(state, entry)
        if fetch.get("fetch_version") != 1 or any(
                fetch.get(k) != acquire[k] for k in ("fetch_id", "node_id", "attempt", "request", "catalog_sha256")):  # 2
            _fail(f"fetch.json of {fetch_id} differs from acquire.json")
        digest = hashlib.sha256(workspace.fetch_file(fetch_id, "fetch.json").read_bytes()).hexdigest()
        if entry["fetch_sha256"] is not None and digest != entry["fetch_sha256"]:  # 3
            _fail(f"fetch.json of {fetch_id} differs from the recorded SHA-256")
        if entry["status"] in ("retrieved", "failed") and entry["fetch_sha256"] is None:
            _fail(f"finalized fetch {fetch_id} has no recorded SHA-256")
        text = _check_files(workspace, fetch_id, fetch)  # 4
        node = state["nodes"][entry["node_id"]]
        if result and node["status"] in _TERMINAL and node["fetch_id"] == fetch_id:  # 5
            expected = render_material(node, fetch, text).encode("utf-8")
            actual = _read(workspace, fetch_id, "result.md")
            if actual.encode("utf-8") != expected or hashlib.sha256(expected).hexdigest() != node["result_sha256"]:
                _fail(f"result.md of {fetch_id} differs from the rendered material")
        return fetch
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        if isinstance(exc, InvalidTaskRecord):
            raise
        raise InvalidTaskRecord(f"{CODE}: malformed record of {fetch_id}: {exc!r}") from None
