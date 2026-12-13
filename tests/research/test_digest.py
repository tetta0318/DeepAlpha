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


class AcquisitionDigestTests(TestCase):
    """6A-09: digest instructions v2 (digest node with 0 and 3 inputs)."""

    E = "事実の根拠には添付か取得したページ、またはそれらに到達する子の結果を evidence に挙げる。brief、検索結果、失敗理由、前回の方針だけを事実の出典にしない。"
    C = "回答では主張ごとに claims を書く。取得資料か添付に書かれた事実は basis を fact にして資料を sources に挙げ、それ以外の推論・評価は inference にする。検索結果だけを事実の根拠にしない。"

    def node(self):
        fields = digest_fields("Root?", level=1, index=1, count=1, size=3, spec_version=2)
        return {"kind": "thought", "question": fields["question"], "completion": fields["completion"],
                "parent_slice_id": PARENT}

    def test_fields_v2_add_e_and_c_to_the_six(self):
        v1 = digest_fields("Root?", level=1, index=1, count=1, size=3)["completion"]
        v2 = digest_fields("Root?", level=1, index=1, count=1, size=3, spec_version=2)["completion"]
        self.assertEqual(len(v1), 6)
        self.assertEqual(v2, [*v1, self.E, self.C])

    def test_spec_v2_with_three_inputs_and_none(self):
        for count in (3, 0):
            items = inputs()[: 2 + count]
            spec = digest_spec(self.node(), items, task_id=TASK, cycle=1, slice_id=DIGEST, spec_version=2)
            self.assertEqual(spec["spec_version"], 2)
            self.assertEqual(spec["allowed_actions"], ["answer"])
            self.assertEqual(spec["allowed_child_kinds"], [])
            self.assertEqual(spec["completion"][-2:], [self.E, self.C])
            self.assertEqual(len(spec["completion"]), 8)

    def test_spec_v2_adds_e_and_c_to_a_v1_node_without_duplicates(self):
        node = self.node()
        node["completion"] = node["completion"][:6]
        spec = digest_spec(node, inputs(), task_id=TASK, cycle=1, slice_id=DIGEST, spec_version=2)
        self.assertEqual(spec["completion"][-2:], [self.E, self.C])
        self.assertEqual(spec["completion"].count(self.E), 1)
