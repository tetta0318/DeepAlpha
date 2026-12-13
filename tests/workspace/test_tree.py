"""Check tree state storage, result.md immutability and deterministic index files."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deepalpha.workspace import (
    InvalidTreeRecord, ResultConflict, load_state, lock_tree, regenerate_index, save_state, write_result,
)
from deepalpha.workspace.tree import render_result

ROOT, A, B, C = "r0", "a1", "b2", "c3"


def _node(node_id, kind, question, status, **extra):
    node = {"node_id": node_id, "kind": kind, "question": question, "status": status, "round": 1,
            "children": [], "depends_on": [], "result_path": None, "reason": None, "slice_id": node_id}
    return {**node, **extra}


def _path(slice_id):
    return f"cycles/1/slices/{slice_id}/result.md"


def make_state():
    nodes = {
        ROOT: _node(ROOT, "thought", "Root?", "answered", children=[A, B, C], result_path=_path(ROOT), round=2),
        A: _node(A, "research", "Fact A?", "answered", expected_output="A facts", result_path=_path(A)),
        B: _node(B, "research", "Fact B?", "failed", result_path=_path(B), depends_on=[A],
                 reason={"status": "failed", "gleaner_state": "failed"}),
        C: _node(C, "thought", "Sub?", "stopped", result_path=_path(C), reason="no data"),
    }
    slices = [{"slice_id": ROOT, "node_id": ROOT, "status": "completed", "round": 1},
              {"slice_id": "r9", "node_id": ROOT, "status": "completed", "round": 2}]
    return {"cycle": 1, "slices": slices, "nodes": nodes, "applied_decisions": [ROOT, "r9"],
            "tree": {"root_node_id": ROOT, "status": "answered", "reason": None}}


FACTS = {
    A: {"summary": "Verified A.", "sources": ["attachments/1/a.txt"]},
    B: None,
    C: {"title": "Stop", "stop_reason": "no data", "open_questions": ["Why?"]},
    ROOT: {"title": "Final", "answer": "The answer.", "open_questions": [], "evidence": ["cycles/1/slices/a1/result.md"]},
}


def populate(directory):
    state = make_state()
    for node_id, node in state["nodes"].items():
        write_result(directory, node, FACTS[node_id])
    for slice_id, title in ((ROOT, "First"), ("r9", "Final")):
        path = directory / f"cycles/1/slices/{slice_id}/decision.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {title}\n\nbody\n", encoding="utf-8")
    save_state(directory, state)
    return state


class TreeStoreTests(TestCase):
    def test_result_sections_per_state(self):
        state = make_state()
        expect = {A: ("## 要約", "## 出典", "- attachments/1/a.txt"), B: ("## 理由コード", "成果はありません。"),
                  C: ("## 停止理由", "## 未確認点", "- Why?"), ROOT: ("## 判断", "## 結論", "## 根拠")}
        for node_id, markers in expect.items():
            text = render_result(state["nodes"][node_id], FACTS[node_id])
            for marker in markers:
                self.assertIn(marker, text, node_id)
            self.assertEqual(text, render_result(state["nodes"][node_id], FACTS[node_id]))
        self.assertIn("failed", render_result(state["nodes"][B], None))

    def test_result_is_written_once_and_conflicts_are_rejected(self):
        with TemporaryDirectory() as name:
            directory = Path(name)
            node = make_state()["nodes"][A]
            first = write_result(directory, node, FACTS[A])
            self.assertEqual(write_result(directory, node, FACTS[A]), first)
            before = (directory / node["result_path"]).read_bytes()
            with self.assertRaises(ResultConflict):
                write_result(directory, node, {"summary": "Other", "sources": []})
            self.assertEqual((directory / node["result_path"]).read_bytes(), before)
            self.assertEqual(sorted(p.name for p in (directory / node["result_path"]).parent.iterdir()),
                             ["result.md"])

    def test_state_roundtrip_and_validation(self):
        with TemporaryDirectory() as name:
            directory = Path(name)
            state = make_state()
            save_state(directory, state)
            self.assertEqual(load_state(directory, 1), state)
            path = directory / "cycles/1/state.json"
            for text in ("{", "[]", '{"cycle": 1, "slices": []}'):
                path.write_text(text, encoding="utf-8")
                with self.assertRaises(InvalidTreeRecord):
                    load_state(directory, 1)

    def test_failed_replace_keeps_previous_state(self):
        with TemporaryDirectory() as name:
            directory = Path(name)
            state = make_state()
            save_state(directory, state)
            newer = {**state, "applied_decisions": []}
            with patch.object(Path, "replace", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    save_state(directory, newer)
            self.assertEqual(load_state(directory, 1), state)
            self.assertEqual(sorted(p.name for p in (directory / "cycles/1").iterdir()), ["state.json"])

    def test_index_is_deterministic_and_regenerable(self):
        with TemporaryDirectory() as name:
            directory = Path(name)
            state = populate(directory)
            regenerate_index(directory, state)
            files = [directory / "cycles/1/summaries" / f"{n}.md" for n in (ROOT, C)]
            files += [directory / "cycles/1/tree.md", directory / "context.md"]
            before = [p.read_bytes() for p in files]
            self.assertFalse((directory / "cycles/1/summaries" / f"{A}.md").exists())
            for path in files:
                path.unlink()
            regenerate_index(directory, load_state(directory, 1))
            self.assertEqual([p.read_bytes() for p in files], before)
            tree, context, root = (p.read_text(encoding="utf-8") for p in (files[2], files[3], files[0]))
            self.assertIn("  - [調査: Fact B?](slices/b2/result.md) [failed] 依存: Fact A?", tree)
            self.assertIn("(summaries/r0.md)", tree)
            self.assertIn("[Final](cycles/1/slices/r9/decision.md)", context)
            self.assertIn("failed: [Fact B?]", context)
            self.assertIn("The answer.", root)
            self.assertIn("[Final](../slices/r9/decision.md)", root)
            self.assertIn("[First](../slices/r0/decision.md)", root)
            self.assertIn("(../slices/b2/result.md)", root)

    def test_index_failure_keeps_advanced_state(self):
        with TemporaryDirectory() as name:
            directory = Path(name)
            with lock_tree(directory, 1) as task:
                state = populate(task)
                state["applied_decisions"].append("later")
                save_state(task, state)
                with patch("deepalpha.workspace.tree._replace_bytes", side_effect=OSError("index")):
                    with self.assertRaises(OSError):
                        regenerate_index(task, state)
            self.assertEqual(load_state(directory, 1)["applied_decisions"][-1], "later")
            regenerate_index(directory, load_state(directory, 1))
            self.assertTrue((directory / "context.md").exists())

    def test_digest_node_rendering(self):  # 5B-06, 5B-13
        with TemporaryDirectory() as name:
            directory = Path(name)
            state = populate(directory)
            digest = "d4"
            inputs = [f"cycles/1/slices/{ROOT}/decision.md", _path(A), _path(B)]
            state["nodes"][digest] = _node(
                digest, "thought", "中間まとめ", "answered", result_path=_path(digest), parent_node_id=ROOT,
                inputs=inputs, digest_of=dict(level=1, index=1, count=2, members=[A, B]))
            state["nodes"][ROOT]["digests"] = [digest]
            state["slices"] += [{"slice_id": digest, "node_id": digest, "status": "completed", "round": 1,
                                 "attempt": 1, "inputs": inputs, "input_bytes": 1234},
                                {"slice_id": ROOT + "x", "node_id": ROOT, "status": "completed", "round": 3,
                                 "attempt": 2, "inputs": [1, 2]}]
            facts = {"title": "T", "answer": "Common.", "open_questions": [], "evidence": [_path(A)]}
            text = render_result(state["nodes"][digest], facts)
            self.assertTrue(text.endswith(f"## まとめた結果\n- {_path(A)}\n- {_path(B)}\n"))
            self.assertEqual(render_result(state["nodes"][A], FACTS[A]).count("## まとめた結果"), 0)
            write_result(directory, state["nodes"][digest], facts)
            save_state(directory, state)
            regenerate_index(directory, state)
            summaries = directory / "cycles/1/summaries"
            root = (summaries / f"{ROOT}.md").read_text(encoding="utf-8")
            self.assertIn("## 中間まとめ\n- [第1段 1/2（2件）](../slices/d4/result.md) [answered]", root)
            self.assertIn("回3・試行2: 2件、不明（completed）", root)
            own = (summaries / f"{digest}.md").read_text(encoding="utf-8")
            self.assertNotIn("## 直接の子", own)
            self.assertNotIn("## 中間まとめ", own)
            self.assertIn("## まとめた結果\n- [調査: Fact A?", own)
            self.assertIn("(../slices/b2/result.md)", own)
            self.assertIn("回1・試行1: 3件、1234 B（completed）", own)
            tree = (directory / "cycles/1/tree.md").read_text(encoding="utf-8")
            self.assertIn("\n  - [中間まとめ（第1段 1/2、2件）](summaries/d4.md) [answered]", tree)
            none = (summaries / f"{C}.md").read_text(encoding="utf-8")
            self.assertIn("## 中間まとめ\n- なし", none)
