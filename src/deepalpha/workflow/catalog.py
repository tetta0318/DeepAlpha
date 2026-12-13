"""Freeze, verify and load the source catalog of a version 2 single cycle.
Entries: load_catalog, spec_version, reserve_acquisition, check_sources. Callers hold the cycle lock.
"""

from datetime import datetime, timezone
from hashlib import sha256

from ..gleaner import SubmissionError
from ..research import CatalogError, parse_catalog
from ..workspace import InvalidTaskRecord, save_state

CATALOG_PATH = "sources/catalog.json"


def spec_version(state: dict) -> int:
    """Return the instruction version used by every thought of this cycle."""
    return 2 if state.get("single_cycle", {}).get("version") == 2 else 1


def load_catalog(directory, state: dict) -> dict | None:
    """Return the verified frozen catalog of a version 2 cycle, or None for any other cycle.

    A missing, altered or unparsable file is InvalidTaskRecord("catalog_changed").
    """
    cycle = state.get("single_cycle")
    if not cycle or cycle.get("version") != 2:
        return None
    acquisition = cycle.get("acquisition")
    if (not isinstance(acquisition, dict) or acquisition.get("catalog_path") != CATALOG_PATH
            or not isinstance(acquisition.get("catalog_sha256"), str)):
        raise InvalidTaskRecord("catalog_changed: invalid acquisition record")
    try:
        data = (directory / CATALOG_PATH).read_bytes()
    except OSError:
        raise InvalidTaskRecord("catalog_changed: sources/catalog.json is not readable") from None
    if sha256(data).hexdigest() != acquisition["catalog_sha256"]:
        raise InvalidTaskRecord("catalog_changed: sources/catalog.json differs from the frozen SHA-256")
    try:
        return parse_catalog(data)
    except CatalogError as exc:
        raise InvalidTaskRecord(f"catalog_changed: {exc}") from None


def check_sources(workspace, state: dict, data: bytes | None) -> None:
    """Check an existing reservation against the optional --sources bytes; write nothing."""
    cycle = state["single_cycle"]
    if cycle.get("version") != 2:
        if data is not None:
            raise SubmissionError("A version 1 cycle cannot take a source catalog.")
        return
    load_catalog(workspace.directory, state)
    if data is not None and sha256(data).hexdigest() != cycle["acquisition"]["catalog_sha256"]:
        raise SubmissionError("The source catalog differs from the frozen one.")


def reserve_acquisition(workspace, state: dict, data: bytes) -> None:
    """Freeze the catalog once, then record the version 2 reservation; call after every check."""
    try:
        workspace.freeze_catalog(data)
    except InvalidTaskRecord as exc:
        raise SubmissionError(str(exc)) from None
    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state["single_cycle"] = {
        "version": 2, "status": "active", "preliminary_node_id": None, "report": None,
        "acquisition": {"catalog_path": CATALOG_PATH, "catalog_sha256": sha256(data).hexdigest(),
                        "started_at": started},
    }
    save_state(workspace.directory, state)
