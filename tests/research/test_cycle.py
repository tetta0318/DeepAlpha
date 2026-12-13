"""Verify single-cycle specs through the public research contract with fixed inputs."""

from copy import deepcopy
import json
from unittest import TestCase

from deepalpha.research import (
    DecisionError, SliceSpecError, child_spec, cycle_spec, parse_decision, render_brief,
    resume_spec, root_research_spec, root_thought_spec, thought_goal, validate_spec,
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


E2 = "事実の根拠には添付か取得したページ、またはそれらに到達する子の結果を evidence に挙げる。brief、検索結果、失敗理由、前回の方針だけを事実の出典にしない。"
A2 = "資料が足りなければ、種類 acquire の子で情報源から1件ずつ取得する。手掛かりがなければ検索か起点の URL から始め、取得したページのリンクをたどる。取得したページの内容を確かめるには、そのページを inputs に持つ調査の葉を作る。取得できなかった資料は理由とともに未確認点に残す。"
C2 = "回答では主張ごとに claims を書く。取得資料か添付に書かれた事実は basis を fact にして資料を sources に挙げ、それ以外の推論・評価は inference にする。検索結果だけを事実の根拠にしない。"
STAGE4_PLANNING = [
    "順序、比較軸、使える資料、結果で何を判断するかを reasoning に書く。",
    "主要な問いごとに枝の思考を作り、各子に問い、期待する成果、完了条件、必要な原資料を指定する。同じ回の兄弟に順序依存を作らず、後段は結果を読んだ次の回で作る。",
    "前調査が失敗・停止しても計画できるなら不足を最初の問いに含め、続行できなければ理由を示す。",
]
STAGE4_SUMMARY = [
    "主要な問いごとに枝の答えと反対の証拠を突き合わせ、指定形式の回答を作る。失敗した試行や枝は反証・否定の根拠に使わない。",
    "主要な結論・候補の採否・順位が変わり得る不足に、読める資料と具体的な問いがあれば子を作る。解決したときの判定を子の完了条件に書き、結果を再統合する。",
    "測定値自体がなければ影響と必要な追加資料を未確認点に書く。続行できなければ確認範囲と終了理由を残す。",
]
EFFORT_STD = "各主要な問いに答えまたは判定不能の理由があり、代替説明・反証を検討して採否と影響を示す。"
FORMAT_REPORT = "要旨、主要な問い別の結論、根拠、反証・限界の順で読める。"
BRANCH = "回答に結論、反証とその影響、根拠、未確認点を入れる。"


class AcquisitionRoleTests(TestCase):
    """6A-09: version 2 roles, in the stated order."""

    def base(self, count):
        from support import attachments
        return root_thought_spec(task_id=TASK_ID, slice_id=SLICE_ID, question=REQUEST,
                                 attachments=attachments(count), spec_version=2)

    def apply(self, role, count):
        return cycle_spec(self.base(count), role=role, effort="standard", output_format="report")

    def check(self, spec, actions, kinds, completion):
        self.assertEqual(spec["spec_version"], 2)
        self.assertEqual(spec["allowed_actions"], actions)
        self.assertEqual(spec["allowed_child_kinds"], kinds)
        self.assertEqual(spec["completion"], completion)
        self.assertLessEqual(len(spec["completion"]), 10)
        self.assertTrue(all(len(c) <= 500 for c in spec["completion"]))

    def test_every_role_with_and_without_attachments(self):
        for count in (0, 3):
            research = ["research"] if count else []
            with self.subTest(count=count):
                self.check(self.apply("root_preliminary", count), ["spawn"], ["thought"], [
                    "前調査の思考を1件だけ作り、inputs に全添付を同じ順で渡す（添付がなければ空）。その子には、背景（対象・範囲・用語・前提）を添付と情報源から確かめ、未確認点とともに出典付きで短く返すよう指定する。"])
                self.check(self.apply("preliminary_start", count), ["spawn"], [*research, "acquire"], [
                    "背景（対象・範囲・用語・前提）を確かめる子を1件以上作る。添付で確かめられる問いは調査の葉にし、資料が足りなければ acquire の子で取得する。", A2])
                self.check(self.apply("preliminary_resume", count), ["spawn", "answer", "stop"], [*research, "acquire"], [
                    "確認できた対象・範囲・用語・方法選択の前提を短い回答にし、出典を evidence、持越しを open_questions に置く。",
                    A2, C2, E2, "続行できなければ確認できた範囲と終了理由を示す。"])
                self.check(self.apply("root_planning", count), ["spawn", "stop"], ["thought"], [
                    *STAGE4_PLANNING, "各枝の完了条件に、必要な資料を情報源から取得して調べることを含める。",
                    EFFORT_STD, FORMAT_REPORT, E2])
                summary = self.apply("root_summary", count)
                self.check(summary, ["spawn", "answer", "stop"], [*research, "thought", "acquire"],
                           [*STAGE4_SUMMARY, EFFORT_STD, FORMAT_REPORT, E2, A2, C2])
                self.assertEqual(len(summary["completion"]), 8)  # the design says 9; its own list sums to 8

    def test_branch_keeps_base_completion_then_b_e_a_c(self):
        for count in (0, 3):
            base = self.base(count)
            branch = cycle_spec(base, role="branch", effort="standard", output_format="report")
            with self.subTest(count=count):
                self.check(branch, base["allowed_actions"],
                           [*(["research"] if count else []), "thought", "acquire"],
                           [*base["completion"], BRANCH, E2, A2, C2])

    def test_branch_with_existing_b_is_not_duplicated(self):
        base = self.base(3)
        base["completion"] = [*base["completion"], BRANCH]
        branch = cycle_spec(base, role="branch", effort="standard", output_format="report")
        self.assertEqual(branch["completion"].count(BRANCH), 1)
        self.assertEqual(branch["completion"][-3:], [E2, A2, C2])

    def test_leaf_is_unchanged(self):
        from support import attachments
        leaf = root_research_spec(task_id=TASK_ID, slice_id=SLICE_ID, question=REQUEST,
                                  attachments=attachments(1), spec_version=2)
        self.assertEqual(cycle_spec(leaf, role="research_leaf", effort="standard", output_format="report"), leaf)

    def test_no_stage4_attachment_only_sentence_remains(self):
        old = ("全添付を渡す前調査", "添付に到達する子の結果を evidence", "調査の葉を1件以上作る")
        for role in ("root_preliminary", "preliminary_start", "preliminary_resume", "root_planning", "root_summary", "branch"):
            joined = "".join(self.apply(role, 3)["completion"])
            for text in old:
                self.assertNotIn(text, joined, role)

    def test_unknown_effort_is_rejected_and_v1_unchanged(self):
        with self.assertRaises(SliceSpecError):
            cycle_spec(self.base(1), role="root_planning", effort="bogus", output_format="report")
        v1 = cycle_spec(thought_spec(), role="root_preliminary", effort="standard", output_format="report")
        self.assertEqual(v1["spec_version"], 1)
        self.assertEqual(v1["allowed_child_kinds"], ["thought"])
        self.assertTrue(v1["completion"][0].startswith("全添付を渡す前調査の思考を1件だけ作り"))
