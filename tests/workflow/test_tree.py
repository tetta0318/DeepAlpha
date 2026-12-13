"""Exercise question tree transitions with 3A specs, plans and synthetic collection records."""

from copy import deepcopy
from unittest import TestCase
from uuid import UUID

from deepalpha.research import plan_next, root_thought_spec
from deepalpha.workflow import tree


def uid(n):
    return str(UUID(int=n, version=4))


ROOT, TASK = uid(1), uid(2)
SOURCE = "attachments/1/source"
DIGEST = "0" * 64


def initial(count=1):
    paths = [SOURCE] + [f"attachments/1/{i}" for i in range(1, count)]
    spec = root_thought_spec(task_id=TASK, slice_id=ROOT, question="Root?",
                             attachments=[{"name": p.split("/")[-1], "path": p} for p in paths])
    return tree.new_tree(spec)


def collection(sid, status="completed", **fields):
    return {"task_id": TASK, "cycle": 1, "slice_id": sid, "status": status,
            "artifact": {"sha256": DIGEST}, **fields}


def child(n, kind="research", question=None, inputs=None):
    return {"slice_id": uid(n), "key": f"q{n}", "kind": kind, "question": question or f"Q{n}?",
            "inputs": [SOURCE] if inputs is None else inputs, "expected_output": "Summary",
            "completion_criteria": "Cite a source"}


def plan(state, node_id, action, **fields):
    node = state["nodes"][node_id]
    spec = {"task_id": TASK, "cycle": 1, "slice_id": node["slice_id"],
            "parent_slice_id": node["parent_slice_id"]}
    ids = [c["slice_id"] for c in fields.get("children", [])]
    return plan_next(spec, {"action": action, **fields}, artifact_sha256=DIGEST, child_slice_ids=ids)


def decide(state, node_id, action, **fields):
    record = plan(state, node_id, action, **fields)
    return tree.apply_next(state, record, collection(record["slice_id"]))


def start(state, node, sid=None):
    sid = sid or node
    return tree.mark_submitted(tree.prepare_slice(state, node, sid), sid)


def path(sid):
    return f"cycles/1/slices/{sid}/result.md"


class TreeTests(TestCase):
    def test_research_leaf(self):  # 3B-02
        state = start(decide(initial(), ROOT, "spawn", children=[child(3)]), uid(3))
        forged = decide(state, uid(3), "spawn", children=[child(4)])
        self.assertEqual(forged, state)
        state = tree.collect_node(forged, collection(uid(3), fields={"decision_json": {"action": "spawn"}}))
        self.assertEqual(state["nodes"][uid(3)]["status"], "answered")
        state = start(state, ROOT, uid(5))
        state = decide(state, ROOT, "answer", answer="Done")
        self.assertEqual(state["tree"]["status"], "answered")
        self.assertEqual(state["nodes"][uid(3)]["children"], [])

    def test_spawn_cannot_name_a_research_parent(self):  # 3B-02
        state = decide(initial(), ROOT, "spawn", children=[child(3, "thought"), child(4)])
        state = start(start(state, uid(3)), uid(4))
        record = plan(state, uid(3), "spawn", children=[child(5)])
        record["children"][0]["parent_slice_id"] = uid(4)
        result = tree.apply_next(state, record, collection(uid(3)))
        self.assertEqual(result["nodes"][uid(3)]["reason"], "tree_parent_not_thought")
        self.assertEqual(set(result["nodes"]), set(state["nodes"]))
        self.assertEqual(len(result["slices"]), len(state["slices"]))

    def test_dependency_is_separate_from_parent(self):  # 3B-05
        state = start(decide(initial(), ROOT, "spawn", children=[child(3)]), uid(3))
        state = tree.collect_node(state, collection(uid(3), "failed"))
        state = tree.collect_node(start(state, uid(3), uid(4)), collection(uid(4)))
        state = start(state, ROOT, uid(5))
        state = decide(state, ROOT, "spawn", children=[child(6, inputs=[path(uid(4))])])
        node = state["nodes"][uid(6)]
        self.assertEqual((node["parent_node_id"], node["parent_slice_id"], node["parent_round"]),
                         (ROOT, uid(5), 2))
        self.assertEqual(node["depends_on"], [uid(3)])
        self.assertTrue(tree.executable(state, uid(6)))

    def test_invalid_dependencies_are_atomic(self):  # 3B-05
        state = decide(initial(), ROOT, "spawn", children=[child(3, "thought"), child(4)])
        state = start(state, uid(3))
        state = tree.collect_node(start(state, uid(4)), collection(uid(4), "failed", gleaner_state="cancelled"))
        for ref in (uid(99), uid(4), ROOT):
            with self.subTest(ref=ref):
                base = deepcopy(state)
                if ref == ROOT:
                    # Isolate the ancestor guard even if a damaged record claims success.
                    base["nodes"][ROOT].update(status="answered", result_path=path(ROOT))
                result = decide(base, uid(3), "spawn", children=[child(5), child(6, inputs=[path(ref)])])
                self.assertEqual(result["nodes"][uid(3)]["reason"], "tree_dependency_invalid")
                self.assertEqual(result["nodes"][uid(3)]["status"], "stalled")
                self.assertEqual(len(result["nodes"]), 3)
                self.assertEqual(result["applied_decisions"], [ROOT])

    def test_abandoned_child_in_resume(self):  # 3B-06
        state = decide(initial(), ROOT, "spawn", children=[child(3), child(4)])
        state["nodes"][uid(4)]["depends_on"] = [uid(3)]
        state = tree.collect_node(start(state, uid(3)), collection(uid(3), "failed", gleaner_state="cancelled"))
        self.assertFalse(tree.executable(state, uid(4)))
        state = tree.abandon_blocked(state)
        node = state["nodes"][uid(4)]
        self.assertEqual((node["status"], node["reason"]), ("abandoned", {"depends_on": uid(3), "status": "failed"}))
        self.assertEqual(len(state["slices"]), 2)
        state = tree.prepare_slice(state, ROOT, uid(5))
        inputs = state["slices"][-1]["inputs"]
        self.assertEqual([i["role"] for i in inputs], ["brief", "attachment", "material", "child_result", "child_result"])
        self.assertEqual([i["path"] for i in inputs[1:]],
                         [SOURCE, f"cycles/1/slices/{ROOT}/decision.md", path(uid(3)), path(uid(4))])

    def test_stopped_child_and_root(self):  # 3B-09
        state = start(decide(initial(), ROOT, "spawn", children=[child(3, "thought")]), uid(3))
        state = decide(state, uid(3), "stop", stop_reason="Missing source")
        node = state["nodes"][uid(3)]
        self.assertEqual((node["status"], node["reason"]), ("stopped", "Missing source"))
        state = start(state, ROOT, uid(4))
        self.assertEqual(state["slices"][-1]["inputs"][-1]["path"], path(uid(3)))
        state = decide(state, ROOT, "stop", stop_reason="Insufficient evidence")
        self.assertEqual(state["tree"], {"root_node_id": ROOT, "status": "stopped", "reason": "Insufficient evidence"})

    def test_no_progress_only_for_answered_children(self):  # 3B-12
        for status in ("completed", "failed"):
            with self.subTest(status=status):
                state = start(decide(initial(), ROOT, "spawn", children=[child(3)]), uid(3))
                state = tree.collect_node(state, collection(uid(3), status, gleaner_state="cancelled" if status == "failed" else "completed"))
                state = start(state, ROOT, uid(4))
                repeated = child(5, question=" Q3? ")
                mixed = decide(state, ROOT, "spawn", children=[repeated, child(6)])
                self.assertEqual(mixed["nodes"][ROOT]["children"], [uid(3), uid(5), uid(6)])
                state = decide(state, ROOT, "spawn", children=[repeated])
                if status == "completed":
                    self.assertEqual(state["tree"]["reason"], "no_progress")
                    self.assertEqual(state["tree"]["status"], "stalled")
                    self.assertNotIn(uid(5), state["nodes"])
                else:
                    self.assertTrue(tree.executable(state, uid(5)))

    def test_resume_input_limit(self):  # 3B-12
        for count in (47, 48):
            state = start(decide(initial(count), ROOT, "spawn", children=[child(3)]), uid(3))
            state = tree.collect_node(state, collection(uid(3)))
            state = tree.prepare_slice(state, ROOT, uid(4))
            if count == 47:
                self.assertEqual(len(state["slices"][-1]["inputs"]), 50)
            else:
                self.assertEqual((state["tree"]["status"], state["tree"]["reason"]), ("stalled", "input_limit"))
                self.assertEqual(len(state["slices"]), 2)

    def test_decision_replay_and_collection_identity(self):
        state = initial()
        original = deepcopy(state)
        record = plan(state, ROOT, "spawn", children=[child(3)])
        for wrong in ({"status": "partial"}, {"artifact": {"sha256": "f" * 64}}, {"task_id": uid(9)}):
            self.assertEqual(tree.apply_next(state, record, {**collection(ROOT), **wrong}), original)
        spawned = tree.apply_next(state, record, collection(ROOT))
        self.assertEqual(state, original)
        self.assertEqual(spawned["applied_decisions"], [ROOT])
        self.assertEqual(tree.apply_next(spawned, record, collection(ROOT)), spawned)
        prepared = tree.prepare_slice(spawned, uid(3), uid(3))
        self.assertEqual(tree.prepare_slice(prepared, uid(3), uid(3)), prepared)
        self.assertFalse(tree.executable(prepared, ROOT))
        wrong = {**plan(state, ROOT, "answer", answer="Done"), "answer_to": uid(3)}
        self.assertEqual(tree.apply_next(state, wrong, collection(ROOT))["tree"]["reason"], "tree_answer_to_invalid")

    def test_retry_reuses_inputs_and_ignores_stale_collections(self):
        state = initial()
        for status in ("partial", "waiting", "collection_error"):
            self.assertEqual(tree.collect_node(state, collection(ROOT, status)), state)
        failed = collection(ROOT, "rejected", decision_error={"code": "bad_json"})
        state = tree.collect_node(state, failed)
        state = start(state, ROOT, uid(3))
        first, retry = state["slices"]
        self.assertEqual((retry["attempt"], retry["round"]), (2, 1))
        self.assertEqual(retry["inputs"], first["inputs"])
        self.assertEqual(tree.collect_node(state, failed), state)
        state = tree.collect_node(state, collection(uid(3), "rejected", decision_error={"code": "bad_json"}))
        self.assertEqual(state["tree"]["status"], "failed")
        self.assertEqual(state["tree"]["reason"]["decision_error"]["code"], "bad_json")
        self.assertFalse(tree.executable(state, ROOT))

    def test_digest_uses_order_role_and_content(self):
        inputs = initial()["slices"][0]["inputs"]
        digests = {i["path"]: DIGEST for i in inputs}
        digest = tree.input_sha256(inputs, digests)
        self.assertEqual(len(digest), 64)
        self.assertNotEqual(digest, tree.input_sha256(inputs[::-1], digests))
        self.assertNotEqual(digest, tree.input_sha256(inputs, {**digests, SOURCE: "a" * 64}))
        self.assertNotEqual(digest, tree.input_sha256([inputs[0], {**inputs[1], "role": "material"}], digests))


class DigestRecordTests(TestCase):
    def test_executable_includes_digests_and_stall(self):  # 5B-02
        state = decide(initial(), ROOT, "spawn", children=[child(3)])
        state = start(state, uid(3))
        state = tree.collect_node(state, collection(uid(3)))
        self.assertTrue(tree.executable(state, ROOT))
        state["nodes"][ROOT]["digests"] = [uid(9)]
        state["nodes"][uid(9)] = tree.new_node(uid(9), "thought", "D?", [], ["c"], ROOT, ROOT, 1)
        state["nodes"][uid(9)].update(digest_of=dict(level=1, index=1, count=1, members=[uid(3)]))
        self.assertFalse(tree.executable(state, ROOT))
        self.assertEqual(tree.resume_items(state, ROOT), [uid(9)])
        stalled = tree.stall(state, ROOT, "input_limit")
        self.assertEqual((stalled["tree"]["status"], stalled["nodes"][ROOT]["reason"]), ("stalled", "input_limit"))
        self.assertEqual(state["nodes"][ROOT]["status"], "waiting_children")
        self.assertEqual(tree.INPUT_LIMIT, 50)
