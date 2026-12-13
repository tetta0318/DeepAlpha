"""Exercise digest planning and digest node insertion on synthetic question trees (5B-01..03)."""

from copy import deepcopy
from unittest import TestCase
from uuid import UUID

from deepalpha.research import root_thought_spec
from deepalpha.workflow import digest, tree

ROOT, TASK = str(UUID(int=1, version=4)), str(UUID(int=2, version=4))


def uid(n):
    return str(UUID(int=n, version=4))


def parent_state(attachments, children, status="answered"):
    """A root waiting for `children` terminal research children; A = attachments."""
    paths = [f"attachments/1/{i}" for i in range(attachments)]
    spec = root_thought_spec(task_id=TASK, slice_id=ROOT, question="Root?",
                             attachments=[{"name": p.split("/")[-1], "path": p} for p in paths])
    state = tree.new_tree(spec)
    root = state["nodes"][ROOT]
    for n in range(children):
        node = tree.new_node(uid(100 + n), "research", f"Q{n}?", paths[:1], ["c"], ROOT, ROOT, 1)
        node.update(status=status, result_path=f"cycles/1/slices/{uid(100 + n)}/result.md")
        state["nodes"][node["node_id"]] = node
        root["children"].append(node["node_id"])
    root["status"] = "waiting_children"
    return state


def sizes(plan):
    return [len(g["members"]) for g in plan["groups"]]


def build(state, plan, first_id):
    ids = [uid(first_id + i) for i in range(len(plan["groups"]))]
    fields = [{"question": f"D{g['level']}-{g['index']}", "completion": ["x"]} for g in plan["groups"]]
    return digest.add_digests(state, ROOT, plan["groups"], ids, fields), ids


def finish(state, ids):
    state = deepcopy(state)
    for i in ids:
        state["nodes"][i].update(status="answered", result_path=f"cycles/1/slices/{i}/result.md")
    return state


class PlanTests(TestCase):
    def test_group_sizes_and_decisions(self):  # 5B-01
        cases = {(0, 49): [10, 10, 10, 10, 9], (0, 50): [10] * 5, (38, 11): [6, 5], (47, 2): [2]}
        for (a, n), expected in cases.items():
            with self.subTest(a=a, n=n):
                state = parent_state(a, n)
                plan = digest.plan_digests(state, ROOT)
                self.assertEqual((plan["decision"], plan["stall"], sizes(plan)), ("digest", None, expected))
                self.assertEqual(plan, digest.plan_digests(deepcopy(state), ROOT))
                members = [m for g in plan["groups"] for m in g["members"]]
                self.assertEqual(members, state["nodes"][ROOT]["children"])
                self.assertEqual([(g["level"], g["index"], g["count"]) for g in plan["groups"]],
                                 [(1, i, len(expected)) for i in range(1, len(expected) + 1)])
        for a, n in ((0, 48), (38, 10)):
            plan = digest.plan_digests(parent_state(a, n), ROOT)
            self.assertEqual(plan, {"decision": "resume", "stall": None, "groups": []})

    def test_not_resumable_waits(self):  # 5B-01
        state = parent_state(0, 49, status="running")
        self.assertEqual(digest.plan_digests(state, ROOT)["decision"], "wait")
        state = parent_state(0, 3)
        state["nodes"][ROOT]["status"] = "running"
        self.assertEqual(digest.plan_digests(state, ROOT)["decision"], "wait")

    def test_pending_digest_blocks(self):  # 5B-01
        state = parent_state(0, 49)
        state, _ = build(state, digest.plan_digests(state, ROOT), 500)
        self.assertEqual(digest.plan_digests(state, ROOT)["decision"], "wait")

    def test_input_limit_and_last_room(self):  # 5B-02
        plan = digest.plan_digests(parent_state(48, 1), ROOT)
        self.assertEqual(plan, {"decision": "stall", "stall": "input_limit", "groups": []})
        plan = digest.plan_digests(parent_state(47, 10), ROOT)
        self.assertEqual((plan["decision"], sizes(plan)), ("digest", [10]))
        state, ids = build(parent_state(47, 10), plan, 500)
        self.assertEqual(digest.plan_digests(state, ROOT)["decision"], "wait")
        state = finish(state, ids)
        self.assertEqual(digest.plan_digests(state, ROOT)["decision"], "resume")
        inputs = tree.slice_inputs(state, state["nodes"][ROOT], uid(900), state["slices"][0])
        self.assertEqual(len(inputs), 50)

    def test_failed_digest_stalls(self):  # 5B-02
        state = parent_state(0, 49)
        state, ids = build(state, digest.plan_digests(state, ROOT), 500)
        state = finish(state, ids)
        state["nodes"][ids[0]]["status"] = "failed"
        plan = digest.plan_digests(state, ROOT)
        self.assertEqual((plan["decision"], plan["stall"]), ("stall", "digest_failed"))
        stalled = tree.stall(state, ROOT, "digest_failed")
        node = stalled["nodes"][ROOT]
        self.assertEqual((node["status"], node["reason"]), ("stalled", "digest_failed"))
        self.assertEqual((stalled["tree"]["status"], state["nodes"][ROOT]["status"]),
                         ("stalled", "waiting_children"))
        self.assertTrue(node["result_path"].endswith("/result.md"))

    def test_levels_chain(self):  # 5B-03
        state = parent_state(47, 10)
        state, first = build(state, digest.plan_digests(state, ROOT), 500)
        state = finish(state, first)
        # Ten new children arrive after the first digest.
        root = state["nodes"][ROOT]
        for n in range(10):
            node = tree.new_node(uid(200 + n), "research", "Q?", [], ["c"], ROOT, ROOT, 1)
            node.update(status="answered", result_path=f"cycles/1/slices/{uid(200 + n)}/result.md")
            state["nodes"][node["node_id"]] = node
            root["children"].append(node["node_id"])
        self.assertEqual(tree.resume_items(state, ROOT), [first[0]] + [uid(200 + n) for n in range(10)])
        plan = digest.plan_digests(state, ROOT)
        self.assertEqual((plan["decision"], sizes(plan)), ("digest", [10]))
        self.assertEqual(plan["groups"][0]["level"], 1)
        self.assertEqual(plan["groups"][0]["index"], 1)
        state, second = build(state, plan, 600)
        state = finish(state, second)
        self.assertEqual(tree.resume_items(state, ROOT), [first[0], second[0]])
        plan = digest.plan_digests(state, ROOT)
        group = plan["groups"][0]
        self.assertEqual((plan["decision"], group["level"], group["members"]), ("digest", 2, [first[0], second[0]]))
        state, third = build(state, plan, 700)
        state = finish(state, third)
        self.assertEqual(tree.resume_items(state, ROOT), [third[0]])
        self.assertEqual(digest.plan_digests(state, ROOT)["decision"], "resume")
        inputs = tree.slice_inputs(state, state["nodes"][ROOT], uid(900), state["slices"][0])
        self.assertEqual(inputs[-1]["role"], "child_result")
        self.assertEqual(inputs[-1]["label"], "中間まとめ（第2段 1/1）")
        self.assertEqual(inputs[-1]["path"], f"cycles/1/slices/{third[0]}/result.md")

    def test_mixed_levels_with_one_child(self):  # 5B-03
        state = parent_state(47, 10)
        state, first = build(state, digest.plan_digests(state, ROOT), 500)
        state = finish(state, first)
        node = tree.new_node(uid(200), "research", "Q?", [], ["c"], ROOT, ROOT, 1)
        node.update(status="answered", result_path=f"cycles/1/slices/{uid(200)}/result.md")
        state["nodes"][uid(200)] = node
        state["nodes"][ROOT]["children"].append(uid(200))
        plan = digest.plan_digests(state, ROOT)
        group = plan["groups"][0]
        self.assertEqual((plan["decision"], len(plan["groups"]), group["level"], group["members"]),
                         ("digest", 1, 2, [first[0], uid(200)]))
        self.assertEqual((group["index"], group["count"]), (1, 1))


class AddTests(TestCase):
    def test_add_digests_builds_nodes_without_mutation(self):  # 5B-01
        state = parent_state(0, 49)
        before = deepcopy(state)
        plan = digest.plan_digests(state, ROOT)
        new, ids = build(state, plan, 500)
        self.assertEqual(state, before)
        parent = new["nodes"][ROOT]
        self.assertEqual(parent["digests"], ids)
        self.assertEqual(parent["children"], before["nodes"][ROOT]["children"])
        node = new["nodes"][ids[1]]
        self.assertEqual((node["kind"], node["status"], node["parent_node_id"], node["parent_slice_id"],
                          node["parent_round"], node["digest_of"], node["question"]),
                         ("thought", "pending", ROOT, ROOT, 1, ROOT, "D1-2"))
        self.assertEqual((node["level"], node["index"], node["count"]), (1, 2, 5))
        self.assertEqual(node["members"], plan["groups"][1]["members"])
        with self.assertRaises(ValueError):
            digest.add_digests(new, ROOT, plan["groups"][:1], ids[:1],
                                                              [{"question": "q", "completion": ["x"]}])
        with self.assertRaises(ValueError):
            digest.add_digests(state, ROOT, plan["groups"], ids[:1], [])

    def test_digest_inputs_and_prepare(self):  # 5B-04
        state = parent_state(0, 49)
        state["nodes"][ROOT]["slice_id"] = uid(50)
        state["nodes"][uid(100)].update(status="failed")
        plan = digest.plan_digests(state, ROOT)
        state, ids = build(state, plan, 500)
        prepared = tree.prepare_slice(state, ids[0], ids[0])
        inputs = prepared["slices"][-1]["inputs"]
        self.assertEqual([i["role"] for i in inputs], ["brief"] + ["material"] * 11)
        self.assertEqual(inputs[1], {"path": f"cycles/1/slices/{uid(50)}/decision.md",
                                     "role": "material", "label": "親の判断記録"})
        self.assertEqual(inputs[2]["label"], "result.md")
        self.assertEqual(inputs[2]["path"], f"cycles/1/slices/{uid(100)}/result.md")
        self.assertNotIn("child_result", [i["role"] for i in inputs])
        again = tree.mark_submitted(prepared, ids[0])
        self.assertEqual(again["nodes"][ids[0]]["status"], "running")
