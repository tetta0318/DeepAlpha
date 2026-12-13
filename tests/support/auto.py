"""Stateful fake Gleaner driver: each call moves every registered slice one step.

A slice goes queued (waiting), then active with a checkpoint (partial), then succeeded
with an artifact chosen by a script from the attached material (or action "fail" marks the
attempt failed). A script returns (action, children, summary, answer[, source[, open_questions]]); ``source`` is
the position of the material cited as evidence (default -1). Usable as an injected sleep.
"""

import fcntl
import json


class Responder:
    def __init__(self, case, respond, material="", frozen=False, follow=False):
        self.case, self.respond, self.material, self.frozen = case, respond, material, frozen
        self.follow = follow  # a counted run: track the cycle that ops.json publishes
        self.stage, self.sleeps = {}, []

    def __call__(self, seconds=0):
        self.sleeps.append(seconds)
        if self.follow and (self.case.directory / "ops.json").exists():
            self.case.use_cycle(json.loads((self.case.directory / "ops.json").read_text())["current_cycle"])
        with (self.case.cycle / ".submit.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if a run holds the lock
        if self.frozen:
            return
        state = self.case.state
        for entry in state["slices"]:
            sid = entry["slice_id"]
            if entry.get("status") != "submitted" or self.stage.get(sid, 0) >= 2:
                continue
            stage = self.stage[sid] = self.stage.get(sid, 0) + 1
            if stage == 1:
                self.case.status(sid, "active", 1)
                continue
            self.case.root_id = state["tree"]["root_node_id"]
            action, children, summary, answer, *rest = self.respond(
                state, state["nodes"][entry["node_id"]], self.material)
            if action == "fail":
                self.case.status(sid, "failed")
                continue
            self.case.complete(sid, action, children, summary=summary or "Verified.",
                               answer=answer or "Final answer", source=rest[0] if rest else -1,
                               **({"open_questions": rest[1]} if len(rest) > 1 else {}))

    def enqueued(self):
        queue = self.case.root / "queue.json"
        return json.loads(queue.read_text()) if queue.exists() else {}


def script(state, node, material):
    """Choose a response from the attached material, as a real model would."""
    question = "必要人数の確認は？" if "未定" in material else "2名配置の負担は？"
    if node["node_id"] == state["tree"]["root_node_id"]:
        if node["round"] == 1:
            return "spawn", [("thought", "前調査", 1)], "", None
        if node["round"] == 2:
            return "spawn", [("thought", question, 1)], "", None
        return "answer", (), "", "結論: 人数未定" if "未定" in material else "結論: 2名配置"
    if node["question"] == "前調査":
        if node["round"] == 1:
            return "spawn", [("research", "対象は？", 1)], "", None
        return "answer", (), "", "対象は中央館。"
    if node["kind"] == "thought":
        return "answer", (), "", "検討した。"
    return None, (), "中央館。", None


def reference_script():
    """Scenario R: root round 2 spawns two branches, each spawns two leaves; one leaf fails once."""
    failed = []

    def respond(state, node, material):
        # Reject the first preliminary thought response; its retry produces the normal plan.
        if node["question"] == "前調査" and node["round"] == 1 and node["attempt"] == 1:
            return "invalid", (), "", None
        if node["node_id"] == state["tree"]["root_node_id"] and node["round"] == 2:
            return "spawn", [("thought", "枝A", 1), ("thought", "枝B", 1)], "", None
        if node["kind"] == "thought" and node["question"] in ("枝A", "枝B"):
            if node["round"] == 1:
                return "spawn", [("research", f"{node['question']}の葉1", 1),
                                 ("research", f"{node['question']}の葉2", 1)], "", None
            return "answer", (), "", "検討した。"
        if node["kind"] == "research" and not failed and node["attempt"] == 1:
            failed.append(node["node_id"])
            return "fail", (), "", None
        return script(state, node, material)
    return respond


def multi_script(questions=(), stop=False, fail=False):
    """Script of a counted task: preliminary, one branch, then the root answers with ``questions[cycle - 1]``
    (the last entry repeats). With ``stop`` the root stops at planning; with ``fail`` its first slice fails."""
    def respond(state, node, material):
        if node["node_id"] == state["tree"]["root_node_id"]:
            if fail:
                return "fail", (), "", None
            if node["round"] == 1:
                return "spawn", [("thought", "前調査", tuple(range(1, 1 + len(node["inputs"]))))], "", None
            if stop:
                return "stop", (), "", None
            if node["round"] == 2:
                return "spawn", [("thought", "枝", 1)], "", None
            cycle = min(state["cycle"], len(questions) or 1) - 1
            return "answer", (), "", "結論", -1, list(questions[cycle]) if questions else []
        if node["question"] == "前調査":
            return ("spawn", [("research", "対象は？", 1)], "", None) if node["round"] == 1 else ("answer", (), "", "背景を確認した。")
        if node["kind"] == "thought":
            return "answer", (), "", "検討した。"
        return None, (), "中央館。", None
    return respond
