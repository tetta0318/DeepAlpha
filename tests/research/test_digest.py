"""Exercise digest wording and spec (5B-04)."""

from unittest import TestCase
from uuid import UUID

from deepalpha.research import (
    SliceSpecError, digest_fields, digest_spec, render_brief, root_thought_spec, thought_goal,
    validate_spec)

TASK, PARENT, DIGEST = (str(UUID(int=n, version=4)) for n in (1, 2, 3))
RESULTS = [f"cycles/1/slices/{UUID(int=10 + n, version=4)}/result.md" for n in range(3)]


def digest_node():
    fields = digest_fields("Root?", level=1, index=2, count=5, size=3)
    return {"kind": "thought", "question": fields["question"], "completion": fields["completion"],
            "parent_slice_id": PARENT}


def inputs():
    items = [{"path": f"cycles/1/slices/{DIGEST}/brief.md", "role": "brief", "label": "目的・問いの資料"},
             {"path": f"cycles/1/slices/{PARENT}/decision.md", "role": "material", "label": "親の判断記録"}]
    return items + [{"path": p, "role": "material", "label": "result.md"} for p in RESULTS]


class DigestTests(TestCase):
    def test_fields(self):  # 5B-04
        fields = digest_fields("Root?", level=1, index=2, count=5, size=3)
        self.assertEqual(fields["question"], "中間まとめ（第1段 2/5）：問い「Root?」に向けて、3件の結果をまとめる。")
        self.assertEqual(len(fields["completion"]), 6)
        self.assertTrue(all(0 < len(t) <= 500 for t in fields["completion"]))
        self.assertTrue(fields["completion"][0].startswith("問いと親の判断記録を読み"))
        self.assertTrue(fields["completion"][5].startswith("新しい問いは作らない"))

    def test_spec_and_brief(self):  # 5B-04
        spec = digest_spec(digest_node(), inputs(), task_id=TASK, cycle=1, slice_id=DIGEST)
        self.assertIs(validate_spec(spec), spec)
        self.assertEqual((spec["spec_version"], spec["kind"], spec["parent_slice_id"]), (1, "thought", PARENT))
        self.assertEqual((spec["allowed_actions"], spec["allowed_child_kinds"]), (["answer"], []))
        self.assertEqual(spec["completion"], digest_node()["completion"])
        self.assertEqual([i["role"] for i in spec["inputs"]], ["brief", "material", "material", "material", "material"])
        self.assertEqual(spec["inputs"][1]["label"], "親の判断記録")
        self.assertNotIn("child_result", [i["role"] for i in spec["inputs"]])
        self.assertEqual(spec["child_inputs"], [i["path"] for i in spec["inputs"][1:]])
        self.assertEqual(spec["outputs"], ["summary", "decision_json", "source_references"])
        goal = thought_goal(spec, "gleaner/brief")
        self.assertIn("answer:", goal)
        self.assertNotIn("spawn", goal)
        self.assertNotIn("stop", goal)
        paths = {i["path"]: f"g/{n}" for n, i in enumerate(spec["inputs"])}
        brief = render_brief(spec, request="Req", conditions={"effort": "low", "format": "md"}, paths=paths)
        self.assertIn("問いに答える（answer）", brief)
        self.assertNotIn("子の種類", brief)

    def test_requires_thought_and_valid_inputs(self):  # 5B-04
        node = {**digest_node(), "kind": "research"}
        with self.assertRaises(SliceSpecError):
            digest_spec(node, inputs(), task_id=TASK, cycle=1, slice_id=DIGEST)
        root = root_thought_spec(task_id=TASK, slice_id=PARENT, question="Q?", attachments=[])
        self.assertEqual(root["allowed_actions"], ["spawn", "answer", "stop"])
