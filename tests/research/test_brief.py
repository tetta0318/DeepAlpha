"""Verify brief.md and goal generation (3A-04) and the research-root submission (3A-01)."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deepalpha.gleaner import build_document_submission
from deepalpha.research import SliceSpecError, render_brief, root_thought_spec, thought_goal
from deepalpha.research import root_research_spec
from deepalpha.workflow import create_task, submit_task
from deepalpha.workspace import load_task

from support import (
    ATTACHMENTS, CONDITIONS, FIXTURES, REQUEST, SLICE_ID, SOURCE_NAME, TASK_ID, gleaner_path,
    path_map, research_spec, thought_spec,
)

HEADINGS = [
    "# 思考スライスの資料", "## タスクの目的", "## 依頼条件", "## 今回の問い", "## 使える資料",
    "## 子に渡せる資料", "## 返す成果", "## 完了条件",
]


def brief_for(spec):
    return render_brief(spec, request=REQUEST, conditions=CONDITIONS, paths=path_map(spec))


class BriefTests(TestCase):
    def test_deterministic_with_headings_and_paths(self):  # 3A-04
        spec = thought_spec()
        text = brief_for(spec)
        self.assertEqual(text, brief_for(thought_spec()))
        self.assertTrue(text.endswith("\n") and "\r" not in text)
        positions = [text.index(f"\n{h}\n" if h[1] == "#" else h) for h in HEADINGS]
        self.assertEqual(positions, sorted(positions))
        source = gleaner_path(f"attachments/1/{SOURCE_NAME}")
        self.assertIn(f"- {source}: 添付「{SOURCE_NAME}」", text)
        self.assertNotIn(gleaner_path(spec["inputs"][0]["path"]), text)
        self.assertIn("- 対象範囲: 指定なし", text)
        self.assertIn(REQUEST, text)

    def test_without_attachments(self):  # 3A-04
        text = brief_for(thought_spec([]))
        self.assertIn("この資料のみ", text)
        self.assertIn("なし（調査の子は作れない）", text)
        self.assertIn("思考（thought）", text)
        self.assertNotIn("調査（research）", text)

    def test_missing_path_and_wrong_kind_rejected(self):
        spec = thought_spec()
        with self.assertRaises(SliceSpecError):
            render_brief(spec, request=REQUEST, conditions=CONDITIONS, paths={})
        with self.assertRaises(SliceSpecError):
            brief_for(research_spec())


class GoalTests(TestCase):
    def test_goal_has_only_brief_path_and_allowed_actions(self):  # 3A-04
        spec = thought_spec()
        brief = gleaner_path(spec["inputs"][0]["path"])
        goal = thought_goal(spec, brief)
        self.assertIn(brief, goal)
        self.assertNotIn(gleaner_path(ATTACHMENTS[0]["path"]), goal)
        for marker in ("spawn:", "answer:", "stop:", "research|thought"):
            self.assertIn(marker, goal)
        limited = thought_goal({**spec, "allowed_actions": ["answer"]}, brief)
        self.assertIn('"action": "answer"', limited)
        for marker in ("spawn", "stop:", "children"):
            self.assertNotIn(marker, limited)

    def test_longest_goal_fits(self):  # 3A-04
        names = [{"name": f"{'あ' * 100}{n}.md", "path": f"attachments/1/{n:02d}"} for n in range(49)]
        spec = root_thought_spec(
            task_id=TASK_ID, slice_id=SLICE_ID, question=REQUEST, attachments=names, cycle=99999)
        goal = thought_goal(spec, gleaner_path(spec["inputs"][0]["path"], cycle=99999))
        self.assertLessEqual(len(goal), 2000)
        self.assertEqual(len(spec["inputs"]), 50)


class ResearchRootSubmissionTests(TestCase):
    def test_matches_submit_task(self):  # 3A-01
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / SOURCE_NAME
            source.write_bytes((FIXTURES / SOURCE_NAME).read_bytes())
            workspace = root / "workspace"
            workspace.mkdir()
            config = root / "config.json"
            config.write_text(
                '{"paths": {"workspace_roots": {"document-synthesis": "workspace"}}}',
                encoding="utf-8")
            task_id = create_task(root / "data", REQUEST, attachments=[source])
            captured = []

            def fake_enqueue(command, config_path, digest, submission):
                captured.append(submission)
                return "a" * 32, False

            with patch("deepalpha.workflow.submit.enqueue_document", fake_enqueue):
                result = submit_task(root / "data", task_id, config=config, project_id="test")
            task = load_task(root / "data", task_id)
            spec = root_research_spec(
                task_id=task_id, slice_id=result["slice_id"], question=task["request"],
                attachments=task["attachments"])
            sources = [
                f"deepalpha/{task_id}/1/{result['slice_id']}/{item['path']}" for item in spec["inputs"]]
            built = build_document_submission(
                project_id="test", task_id=task_id, cycle=1, slice_id=result["slice_id"],
                question=spec["question"], source_root=workspace, sources=sources)
            self.assertEqual(built, captured[0])


class AcquisitionBriefTests(TestCase):
    """6A-09: brief sources section and goal v2."""

    NOTE = ("取得は種類 acquire の子で1件ずつ要求する。page は下の領域の https URL、search は検索がある情報源だけに使える。"
            "取得した本文は子の結果として次の回に届く。検索結果は資料を探す手掛かりで、事実の根拠にしない。")

    def spec(self, count=1, **kw):
        from support import attachments
        return root_thought_spec(task_id=TASK_ID, slice_id=SLICE_ID, question=REQUEST,
                                 attachments=attachments(count), spec_version=2, **kw)

    def render(self, spec):
        from support import catalog_v2
        return render_brief(spec, request=REQUEST, conditions=CONDITIONS, paths=path_map(spec),
                            catalog=catalog_v2())

    def test_sources_section_after_children_before_results(self):
        text = self.render(self.spec())
        lines = text.splitlines()
        at = lines.index("## 情報源")
        self.assertEqual(lines[at - 2].startswith("- "), True)
        self.assertEqual(lines[at - 4], "## 子に渡せる資料")
        self.assertEqual(lines[at + 2], self.NOTE)
        self.assertEqual(lines[at + 4], "- `gov-stats`：政府統計の公開ページ。領域：stats.example.go.jp、data.example.go.jp。検索：あり。起点：https://stats.example.go.jp/、https://data.example.go.jp/top")
        self.assertEqual(lines[at + 5], "- `lib-docs`：図書館の案内。領域：lib.example.org。検索：なし。起点：なし")
        self.assertEqual(lines[at + 7], "## 返す成果")
        self.assertIn("- 子の種類: 調査（research）、思考（thought）、取得（acquire）", lines)

    def test_zero_attachments_lists_sources_without_research(self):
        text = self.render(self.spec(0))
        self.assertIn("## 情報源", text)
        self.assertIn("- 子の種類: 思考（thought）、取得（acquire）", text)

    def test_digest_has_no_sources_and_needs_no_catalog(self):
        spec = self.spec()
        spec.update(allowed_actions=["answer"], allowed_child_kinds=[])
        text = render_brief(spec, request=REQUEST, conditions=CONDITIONS, paths=path_map(spec))
        self.assertNotIn("## 情報源", text)

    def test_v2_without_catalog_is_rejected_and_v1_ignores_it(self):
        spec = self.spec()
        with self.assertRaises(ValueError):
            render_brief(spec, request=REQUEST, conditions=CONDITIONS, paths=path_map(spec))
        v1 = thought_spec()
        self.assertEqual(brief_for(v1), brief_for(v1))
        self.assertNotIn("## 情報源", brief_for(v1))

    def test_goal_v2_lines(self):
        goal = thought_goal(self.spec(), "brief.md")
        self.assertIn('decision_json v2: {"decision_version": 2, "action": "spawn|answer|stop"', goal)
        self.assertNotIn("decision_json v1", goal)
        lines = goal.splitlines()
        spawn = next(i for i, x in enumerate(lines) if x.startswith("spawn:"))
        self.assertEqual(lines[spawn + 1], 'acquire の子は inputs を [] にし、"request": {"type": "page", "source": 情報源ID, "url": https URL} または {"type": "search", "source": 情報源ID, "query": 検索語（200字以内）} を加える。')
        self.assertIn('"kind": "research|thought|acquire"', lines[spawn])
        self.assertIn('answer: "answer": 問いへの回答（evidence 1件以上）, "claims": [{"statement": 主張（500字以内）, "basis": "fact" または "inference", "sources": [evidence の資料パス]}]（1〜30件。取得資料か添付に書かれた事実は fact で sources 1件以上、それ以外は inference）', lines)

    def test_goal_v2_without_acquire_has_no_acquire_line(self):
        spec = self.spec()
        spec.update(allowed_actions=["answer"], allowed_child_kinds=[])
        goal = thought_goal(spec, "brief.md")
        self.assertNotIn("acquire の子は", goal)
        self.assertIn('"claims"', goal)

    def test_goal_limit_at_largest_combination(self):
        spec = self.spec()
        spec["allowed_actions"] = ["spawn", "answer", "stop"]
        path = "deepalpha/" + "x" * 60 + "/brief.md"
        self.assertLessEqual(len(thought_goal(spec, path)), 2000)

    def test_goal_v1_unchanged(self):
        goal = thought_goal(thought_spec(), "brief.md")
        self.assertIn('decision_json v1: {"decision_version": 1,', goal)
        self.assertIn('answer: "answer": 問いへの回答（evidence 1件以上）', goal.splitlines())
        self.assertNotIn("claims", goal)
