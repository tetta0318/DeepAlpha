"""Evidence rules of a single cycle: original material, reachability and claim support.

Entries: Evidence (reachable, support), evidence_attachments, fetch_counts. Reads records only.
"""

from ..workspace import InitialSubmission


class Evidence:
    """Resolve paths of a cycle to the original material behind them, through verified records."""

    def __init__(self, directory, state):
        nodes = state["nodes"]
        self.workspace = InitialSubmission(directory, cycle=state["cycle"])
        self.originals = {p for p in nodes[state["tree"]["root_node_id"]]["inputs"]  # explicit original material:
                          if p.startswith("attachments/") or p.endswith("/review-source.md")}  # never handoff.md
        self.originals.update(
            n["result_path"] for n in nodes.values()
            if n["kind"] == "acquire" and n["status"] == "answered" and n["request"]["type"] == "page")
        self.results = {n["result_path"]: n for n in nodes.values() if n["status"] == "answered" and n["result_path"]}
        self.decisions = {f"cycles/{state['cycle']}/slices/{sid}/decision.md": sid
                          for sid in state["applied_decisions"]}

    def _decision(self, sid):
        return self.workspace.read_slice_file(sid, "decision.json")["decision"]

    def _collected(self, node):
        """Originals among the verified sources of an answered research node."""
        record = self.workspace.read_slice_file(node["slice_id"], "collection.json")
        return [s["attachment"] for s in record["sources"] if s["attachment"] in self.originals]

    def reachable(self, sources):
        """Yield distinct originals reached from the sources through evidence (the answer check)."""
        pending, seen = list(reversed(list(sources))), set()
        while pending:
            path = pending.pop()
            if path in seen:
                continue
            seen.add(path)
            if path in self.originals:
                yield path
                continue
            node = self.results.get(path)
            if node and node["kind"] == "research":
                pending.extend(reversed(self._collected(node)))
            elif node and node["kind"] == "acquire":
                continue  # a search result is a lead, never an original
            else:
                sid = node["slice_id"] if node else self.decisions.get(path)
                if sid:
                    pending.extend(e["source"] for e in reversed(self._decision(sid)["evidence"]))

    def support(self, sources):
        """Return the distinct originals that back a claim, in collected order (the claim-support rule).

        Unlike ``reachable`` it follows only the fact claims of the answers of child thoughts, and every
        evidence entry of a spawn decision; inference claims and unlisted evidence are not followed.
        """
        pending, seen, found = list(reversed(list(sources))), set(), []
        while pending:
            path = pending.pop()
            if path in seen:
                continue
            seen.add(path)
            node = self.results.get(path)
            if path in self.originals:  # (1) an original is its own support
                found.append(path)
            elif node and node["kind"] == "research":  # (2) the verified sources that are originals
                pending.extend(reversed(self._collected(node)))
            elif node and node["kind"] == "thought":  # (3) the fact claims of its answer
                pending.extend(reversed(self._fact_sources(node["slice_id"])))
            elif not node and path in self.decisions:
                decision = self._decision(self.decisions[path])
                if decision["action"] == "answer":  # (3)
                    pending.extend(reversed(self._fact_sources(self.decisions[path])))
                elif decision["action"] == "spawn":  # (4) all its evidence
                    pending.extend(e["source"] for e in reversed(decision["evidence"]))
        return list(dict.fromkeys(found))

    def _fact_sources(self, sid):
        decision = self._decision(sid)
        if decision["action"] != "answer":
            return []
        return [p for c in decision.get("claims", []) if c["basis"] == "fact" for p in c["sources"]]


def evidence_attachments(directory, state, sources):
    """Yield distinct reachable original paths (attachments, and answered page results of version 2)."""
    return Evidence(directory, state).reachable(sources)


def fetch_counts(state):
    """Return (retrieved, unobtainable): the answered and the failed acquire nodes."""
    kinds = [n["status"] for n in state["nodes"].values() if n["kind"] == "acquire"]
    return kinds.count("answered"), kinds.count("failed")
