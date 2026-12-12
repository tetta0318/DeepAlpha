"""Verify single-cycle specs through the public research contract with fixed inputs."""

from copy import deepcopy
import json
from unittest import TestCase

from deepalpha.research import (
    DecisionError, SliceSpecError, child_spec, cycle_spec, parse_decision, render_brief,
    resume_spec, thought_goal, validate_spec,
)
from support import CONDITIONS, REQUEST, SLICE_ID, TASK_ID, fixture, path_map, thought_spec, visible


def child(kind):
    source = fixture("spawn")["children"][0]
    return child_spec({
        **source, "kind": kind, "inputs": thought_spec()["child_inputs"],
        "slice_id": "33333333-3333-4333-8333-333333333333", "parent_slice_id": SLICE_ID,
    }, task_id=TASK_ID, cycle=1)


def resumed(base):
    return resume_spec(base, base["inputs"], task_id=TASK_ID, cycle=1,
                       slice_id="44444444-4444-4444-8444-444444444444")


def adapt(base, role):
    return cycle_spec(base, role=role, effort="standard", output_format="report")


class CycleTests(TestCase):
    def test_role_contracts(self):
        root, preliminary, leaf = thought_spec(), child("thought"), child("research")
        all_actions, all_kinds = ["spawn", "answer", "stop"], ["research", "thought"]
        self.assertEqual(validate_spec(root)["allowed_actions"], all_actions)
        self.assertEqual(root["allowed_child_kinds"], all_kinds)
        branch = adapt(preliminary, "branch")
        for role, base, actions, kinds, cue in [
            ("root_preliminary", root, ["spawn"], ["thought"], "全添付"),
            ("preliminary_start", preliminary, ["spawn"], ["research"], "調査の葉"),
            ("preliminary_resume", resumed(preliminary), ["answer", "stop"], [], "open_questions"),
            ("root_planning", resumed(root), ["spawn", "stop"], ["thought"], "比較軸"),
            ("root_summary", resumed(root), all_actions, all_kinds, "反対の証拠"),
            ("branch", preliminary, all_actions, all_kinds, "反証とその影響"),
            ("branch", resumed(branch), all_actions, all_kinds, "反証とその影響"),
            ("research_leaf", leaf, [], [], leaf["completion"][0]),
        ]:
            with self.subTest(role=role):
                original = deepcopy(base)
                spec = adapt(base, role)
                self.assertEqual(original, base)
                self.assertEqual(spec, {**base, "allowed_actions": actions,
                                        "allowed_child_kinds": kinds, "completion": spec["completion"]})
                self.assertEqual(validate_spec(spec), spec)
                self.assertTrue(1 <= len(spec["completion"]) <= 10)
                self.assertTrue(all(0 < len(line) <= 500 for line in spec["completion"]))
                self.assertIn(cue, "".join(spec["completion"]))
                if role == "branch":
                    self.assertEqual(spec["completion"], [
                        *preliminary["completion"], "回答に結論、反証とその影響、根拠、未確認点を入れる。"])
                if role == "research_leaf":
                    self.assertEqual(spec, leaf)
                    self.assertEqual(spec["outputs"], ["summary", "source_references"])
                    continue
                self.assertEqual(spec["outputs"], ["summary", "decision_json", "source_references"])
                paths = path_map(spec)
                brief = render_brief(spec, request=REQUEST, conditions=CONDITIONS, paths=paths)
                goal = thought_goal(spec, paths[spec["inputs"][0]["path"]])
                for action in all_actions:
                    self.assertEqual(f"（{action}）" in brief, action in actions)
                    self.assertEqual(f"\n{action}:" in goal, action in actions)

    def test_decision_contract(self):
        for role, action, kind, inputs, reason in [
            ("root_preliminary", "answer", None, None, "decision_action_not_allowed"),
            ("root_planning", "spawn", "research", None, "decision_child_invalid"),
            ("preliminary_resume", "spawn", "research", None, "decision_action_not_allowed"),
            ("preliminary_start", "spawn", "research", [], "decision_child_invalid"),
            ("preliminary_start", "spawn", "research", ["outside"], "decision_reference_out_of_scope"),
            ("preliminary_start", "spawn", "research", None, None),
            ("root_preliminary", "spawn", "thought", None, None),
            ("preliminary_resume", "answer", None, None, None),
        ]:
            with self.subTest(role=role, action=action, reason=reason):
                spec = adapt(thought_spec(), role)
                data = fixture(action)
                if action == "spawn":
                    item = data["children"][0]
                    data["children"] = [{**item, "kind": kind,
                                         "inputs": item["inputs"] if inputs is None else inputs}]
                if reason:
                    with self.assertRaises(DecisionError) as raised:
                        parse_decision(json.dumps(data), spec, visible(spec))
                    self.assertEqual(raised.exception.code, reason)
                else:
                    accepted = parse_decision(json.dumps(data), spec, visible(spec))
                    self.assertEqual(accepted["action"], action)

    def test_effort_and_format_in_root_rounds(self):
        efforts = {"overview": "最大の留保", "standard": "代替説明", "detailed": "原資料間で照合"}
        formats = {"report": "要旨", "list": "項目ごとに対象", "ranking": "同点は同順位"}
        for effort, effort_text in efforts.items():
            for fmt, format_text in formats.items():
                for role in ("root_preliminary", "root_planning", "root_summary"):
                    with self.subTest(role=role, effort=effort, fmt=fmt):
                        spec = cycle_spec(thought_spec(), role=role, effort=effort, output_format=fmt)
                        brief = render_brief(spec, request=REQUEST, conditions={"effort": effort, "format": fmt},
                                             paths=path_map(spec))
                        for cue in (*efforts.values(), *formats.values(), "添付に到達する子の結果"):
                            expected = role != "root_preliminary" and cue in (
                                effort_text, format_text, "添付に到達する子の結果")
                            self.assertEqual(cue in "".join(spec["completion"]), expected)
                            self.assertEqual(cue in brief, expected)

    def test_final_validation(self):
        with self.assertRaises(SliceSpecError):
            adapt(thought_spec(attachments=[]), "preliminary_start")
        base = {**child("thought"), "completion": ["条" * 500] * 9}
        self.assertEqual(len(adapt(base, "branch")["completion"]), 10)
        base["completion"].append("条件")
        with self.assertRaises(SliceSpecError):
            adapt(base, "branch")
