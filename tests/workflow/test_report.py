"""Close terminal single cycles built through real workflow entries with a fixed local fake."""

import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deepalpha.workflow import InvalidTaskRecord, close_cycle, create_task, run_cycle, submit_task
from deepalpha.workflow.evidence import Evidence
from deepalpha.workspace import ResultConflict

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_acquire as base
from support import FAKE, Scenario, put, read
from support.fake_web import html, reply


class ReportTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        case = self.case = Scenario(Path(tmp.name))
        self.data = case.root / "data"
        case.source.write_text("対象は中央館。表の単位は千円。人数・費用は未測定。")
        case.task = create_task(self.data, "採算の順位は？", scope="中央館", format="ranking",
                                attachments=[case.source])
        case.directory = self.data / "tasks" / case.task
        case.cycle = case.directory / "cycles/1"
        case.root_id = submit_task(self.data, case.task, kind="thought", purpose="single_cycle",
                                   config=case.config, project_id="test", command=FAKE)["slice_id"]
        self.path = case.cycle / "report.md"

    def root(self):
        return self.case.state["nodes"][self.case.root_id]["slice_id"]

    def close(self):
        return close_cycle(self.data, self.case.task)

    def edit(self, sid, **fields):
        external = self.case.submission(sid)["gleaner_task_id"]
        path = self.case.root / "artifacts" / external / "result.json"
        result = read(path)
        decision = json.loads(result["fields"]["decision_json"])
        result["fields"]["decision_json"] = json.dumps({**decision, **fields})
        put(path, result)

    def plan(self):
        c = self.case
        c.complete(c.root_id, "spawn", [("thought", "前調査", 1)])
        c.advance()
        sid = c.node("前調査")["slice_id"]
        c.complete(sid, "spawn", [("research", "対象は？", 1)])
        c.advance()
        c.complete(c.node("対象は？")["slice_id"], summary="中央館。")
        c.advance()
        c.complete(c.node("前調査")["slice_id"], "answer")
        c.advance()
        return self.root()

    def stop(self):
        self.case.complete(self.plan(), "stop", source=1)
        self.case.advance()
        self.assertFalse(self.path.exists())

    def branches(self):
        c = self.case
        c.complete(self.plan(), "spawn", [("thought", "甲", 1), ("thought", "乙", 1)])
        c.advance()
        first, second = [c.node(q)["slice_id"] for q in ("甲", "乙")]
        c.complete(first, "answer")
        self.edit(first, answer="単位は円。")
        return second

    def test_resolve_conflict(self):
        c = self.case
        second = self.branches()
        c.complete(second, "answer")
        self.edit(second, answer="単位は千円。")
        c.advance()
        c.complete(self.root(), "spawn", [("research", "表の単位は？", 1)])
        c.advance()
        leaf = c.node("表の単位は？")
        self.assertEqual(leaf["inputs"], ["attachments/1/report.md"])
        c.advance()
        self.assertEqual(c.state["nodes"][c.root_id]["status"], "waiting_children")
        c.complete(leaf["slice_id"], summary="表の単位は千円。")
        c.advance()
        sid = self.root()
        self.assertEqual(c.state["nodes"][c.root_id]["round"], 4)
        inputs = read(c.cycle / "slices" / sid / "spec.json")["inputs"]
        self.assertEqual(inputs[-1]["path"], c.node("表の単位は？")["result_path"])
        c.complete(sid, "answer")
        self.edit(sid, answer="表の単位は千円。円という解釈を訂正する。")
        c.advance()
        self.assertEqual(self.close()["kind"], "answered")
        text = self.path.read_text()
        for expected in ("円という解釈を訂正する。", "[表の単位は？](slices/",
                         "[report.md](../../attachments/1/report.md)"):
            self.assertIn(expected, text)

    def test_insufficient_ranking(self):
        c = self.case
        second = self.branches()
        c.status(second, "cancelled")
        c.advance()
        sid = self.root()
        c.complete(sid, "answer")
        refs = c.submission(sid)["submission"]["payload"]["sources"]
        answer = "人数と費用が未測定のため、採算は比較不能。"
        self.edit(sid, answer=answer, open_questions=["人数と費用の測定値が必要。"],
                  evidence=[{"source": refs[-2], "note": "甲の確認"},
                            {"source": refs[-1], "note": "乙の状態"}])
        c.advance()
        self.close()
        text = self.path.read_text()
        self.assertEqual(text.split("## 回答\n\n")[1].split("\n\n## 根拠")[0], answer)
        self.assertIn("[甲](slices/", text)
        self.assertIn("[report.md](../../attachments/1/report.md)", text)
        self.assertIn("乙の状態 — 裏付けなし（failed）\n", text)
        self.assertNotIn(c.node("乙")["result_path"].removeprefix("cycles/1/"), text)

    def test_stop_and_recovery(self):
        self.stop()
        with patch("deepalpha.workflow.report.save_state", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.close()
        data = self.path.read_bytes()
        self.assertIn("判定不能\n\nMissing evidence", data.decode())
        self.assertIn("対象範囲: 中央館", data.decode())
        self.assertEqual(self.case.state["single_cycle"]["status"], "active")
        self.path.write_text("different")
        with self.assertRaises(ResultConflict):
            self.close()
        self.path.write_bytes(data)
        expected = dict(kind="limited", path="cycles/1/report.md", sha256=hashlib.sha256(data).hexdigest())
        self.assertEqual(self.close(), expected)
        state = self.case.state
        self.assertEqual(state["single_cycle"]["report"], expected)
        self.assertEqual(state["single_cycle"]["status"], "closed")
        context = self.case.directory / "context.md"
        context.unlink()
        self.assertEqual(self.close(), expected)
        self.assertIn("[report.md](cycles/1/report.md)", context.read_text())
        self.assertEqual(self.path.read_bytes(), data)
        self.assertEqual(list(self.case.cycle.parent.iterdir()), [self.case.cycle])
        self.path.write_text("different")
        with self.assertRaises(ResultConflict):
            self.close()
        self.assertEqual(self.case.state, state)
        self.assertEqual(self.path.read_text(), "different")
        self.path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.close()
        self.assertFalse(self.path.exists())
        self.path.write_bytes(data)
        state["single_cycle"]["report"]["sha256"] = "0" * 64
        put(self.case.cycle / "state.json", state)
        with self.assertRaisesRegex(InvalidTaskRecord, "closed report"):
            self.close()
        self.assertEqual(self.case.state, state)

    def test_modified_decision(self):
        self.stop()
        (self.case.cycle / "slices" / self.root() / "decision.md").write_text("changed")
        self.assert_refused("decision.md")

    def assert_refused(self, reason):
        with self.assertRaisesRegex(InvalidTaskRecord, reason):
            self.close()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.case.state["single_cycle"]["status"], "active")

    def test_failed_root(self):
        self.case.status(self.case.root_id, "cancelled")
        self.case.advance()
        self.assert_refused("failed")

    def test_unreachable_answer(self):
        sid = self.branches()
        self.case.complete(sid, "answer")
        self.case.advance()
        self.case.complete(self.root(), "answer", source=0)
        self.case.advance()
        self.assert_refused("stalled.*cycle_evidence_unreachable")

    def test_stalled_tree(self):
        self.case.complete(self.case.root_id, "spawn", [("thought", "甲", 1), ("thought", "乙", 1)])
        self.case.advance()
        self.assert_refused("stalled.*cycle_phase_invalid")

    def pinned(self):
        """SHA-256 of the report with the random slice ids masked."""
        text = re.sub(r"slices/[0-9a-f-]{36}/", "slices/SID/", self.path.read_text())
        return hashlib.sha256(text.encode()).hexdigest()

    def test_v1_report_bytes_are_pinned(self):  # 6A-20: the version 1 report does not change
        c = self.case
        second = self.branches()
        c.complete(second, "answer")
        self.edit(second, answer="単位は千円。")
        c.advance()
        c.complete(self.root(), "spawn", [("research", "表の単位は？", 1)])
        c.advance()
        leaf = c.node("表の単位は？")
        c.advance()
        c.complete(leaf["slice_id"], summary="表の単位は千円。")
        c.advance()
        c.complete(self.root(), "answer")
        c.advance()
        self.close()
        self.assertEqual(self.pinned(), "83752fbe8ce1548ad5704bc6f715ba78e2336a535ff07a8acf0270b8cb596317")
        self.assertNotIn("取得", self.path.read_text())

    def test_v1_stop_report_bytes_are_pinned(self):  # 6A-20
        self.stop()
        self.close()
        self.assertEqual(self.pinned(), "366d85a0353b8ac82708bb667649e036a18b9218106f51b3983137a5813633a7")


HOST, SEARCH, SEARCH_URL = base.HOST, base.SEARCH, base.SEARCH_URL
GONE_TEXT = "ページが見つからない（acquire_not_found、HTTP 404、試行 1回）"


ROOT = "夜間開館を試行する条件は？"


class V2Cycle(base.AcquireBase):
    """A version 2 cycle: the preliminary thought reads the web, the root answers in round 3 or later."""

    def setUp(self):
        super().setUp()
        self.preliminary()
        self.path = self.case.cycle / "report.md"

    def until(self, question, rounds):
        for _ in range(5):
            if self.node(question)["round"] >= rounds:
                return
            self.advance()
        self.fail(f"{question} did not reach round {rounds}")

    def path_of(self, question):
        return self.node(question)["result_path"]

    def index(self, sid, path):
        entry = next(s for s in self.state["slices"] if s["slice_id"] == sid)
        return [i["path"] for i in entry["inputs"]].index(path)

    def read(self, *kids):
        """The preliminary thought spawns acquire children and resumes with their results."""
        self.spawn(*kids)
        self.until("背景", 2)

    def answer(self, question, evidence, claims):
        """A thought answers with (path, note) evidence and (statement, basis, [paths]) claims."""
        sid = self.node(question)["slice_id"]
        self.case.complete(sid, "answer")

        def edit(decision, refs):
            decision["evidence"] = [{"source": refs[self.index(sid, p)], "note": n} for p, n in evidence]
            decision["claims"] = [{"statement": t, "basis": b, "sources": [refs[self.index(sid, p)] for p in paths]}
                                  for t, b, paths in claims]
        self.case.edit_decision(sid, edit)
        self.advance()

    def plan_root(self):
        """The root plans one thought over the attachment, which answers, and resumes in round 3."""
        self.case.complete(self.node(ROOT)["slice_id"], "spawn", [("thought", "検討", 1)])
        self.advance()
        self.case.complete(self.node("検討")["slice_id"], "answer")
        self.advance()
        self.until(ROOT, 3)

    def pre_answer(self, evidence, claims):
        self.answer("背景", evidence, claims)
        self.plan_root()

    def finish(self, evidence, claims):
        self.answer(ROOT, evidence, claims)

    def stalled(self):
        self.assertEqual((self.state["tree"]["status"], self.state["tree"]["reason"]),
                         ("stalled", "cycle_evidence_unreachable"))
        with self.assertRaisesRegex(InvalidTaskRecord, "stalled.*cycle_evidence_unreachable"):
            close_cycle(self.case.root / "data", self.case.task)
        self.assertFalse(self.path.exists())

    def close(self):
        close_cycle(self.case.root / "data", self.case.task)
        return self.path.read_text()

    def link(self, question, title):
        return f"[取得「{title}」](fetches/{self.node(question)['fetch_id']}/result.md)"


class ReachabilityTests(V2Cycle):
    def test_6a19_a_search_result_only_stalls(self):  # 6A-19 (a)
        self.serve(SEARCH_URL, html("<p>検索結果の一覧</p>"))
        self.read(base.acquire("人口の資料は？", SEARCH))
        self.pre_answer([(self.path_of("人口の資料は？"), "検索")], [("結論", "inference", [])])
        self.finish([(self.path_of("背景"), "背景")], [("結論", "inference", [])])
        self.stalled()

    def test_6a19_c_failed_fetch_only_stalls(self):  # 6A-19 (c)
        self.serve(HOST + "gone", reply(404))
        self.read(base.acquire("無い資料は？", base.page("gone")))
        self.assertEqual(self.node("無い資料は？")["status"], "failed")
        self.pre_answer([(self.path_of("無い資料は？"), "取得できず")], [("結論", "inference", [])])
        self.finish([(self.path_of("背景"), "背景")], [("結論", "inference", [])])
        self.stalled()

    def test_6a19_b_research_leaf_that_read_a_page_closes(self):  # 6A-19 (b)
        self.serve(HOST + "table", html("<title>人口表</title><p>人口は100人</p>"))
        self.read(base.acquire("人口は？", base.page("table")))
        sid = self.node("背景")["slice_id"]
        self.case.complete(sid, "spawn", [("research", "表を読む", self.index(sid, self.path_of("人口は？")))])
        self.advance()
        self.advance()
        self.case.complete(self.node("表を読む")["slice_id"], summary="人口は100人。")
        self.advance()
        self.until("背景", 3)
        leaf = self.path_of("表を読む")
        self.answer("背景", [(leaf, "表を読んだ")], [("人口は100人", "fact", [leaf])])
        self.plan_root()
        self.finish([(self.path_of("背景"), "背景")], [("人口は100人", "fact", [self.path_of("背景")])])
        text = self.close()
        self.assertEqual(self.state["single_cycle"]["status"], "closed")
        self.assertIn(f"- [事実] 人口は100人 — {self.link('人口は？', '人口表')}\n", text)
        ev = Evidence(self.case.directory, self.state)
        self.assertEqual(ev.support([leaf]), [self.path_of("人口は？")])  # (2) a research result

    def test_6a19_d_fact_with_search_sources_only_has_no_support(self):  # 6A-19 (d)
        self.serve(HOST + "table", html("<title>人口表</title><p>人口は100人</p>"))
        self.serve(SEARCH_URL, html("<p>検索結果の一覧</p>"))
        self.read(base.acquire("人口は？", base.page("table")), base.acquire("人口の資料は？", SEARCH))
        page, found = self.path_of("人口は？"), self.path_of("人口の資料は？")
        self.pre_answer([(page, "表"), (found, "検索")], [("人口は100人", "fact", [found])])
        pre = self.path_of("背景")
        self.finish([(pre, "背景")], [("検索だけの主張", "fact", [pre])])
        text = self.close()
        self.assertIn("- [事実・裏付けなし] 検索だけの主張\n", text)
        self.assertNotIn(self.node("人口の資料は？")["fetch_id"], text.split("## 取得した資料")[0])
        self.assertIn("検索結果（根拠に使わない）", text)

    def branch(self):
        """The preliminary thought read pages A and B and a search result; it answers with a fact and an inference."""
        for name in ("a", "b"):
            self.serve(HOST + name, html(f"<title>ページ{name.upper()}</title><p>{name}の本文</p>"))
        self.serve(SEARCH_URL, html("<p>検索結果の一覧</p>"))
        self.read(base.acquire("A は？", base.page("a")), base.acquire("B は？", base.page("b")),
                  base.acquire("検索", SEARCH))
        a, b, s = (self.path_of(q) for q in ("A は？", "B は？", "検索"))
        self.pre_answer([(a, "A"), (b, "B"), (s, "検索")],
                        [("A による事実", "fact", [a]), ("検索による推定", "inference", [s])])
        return a, b, s

    def test_6a19_e_branch_claims_link_to_page_a_only(self):  # 6A-19 (e)
        a, b, s = self.branch()
        pre = self.path_of("背景")
        self.finish([(pre, "背景")], [("甲", "fact", [pre]), ("乙", "fact", [pre])])
        text = self.close()
        link = self.link("A は？", "ページA")
        self.assertIn(f"- [事実] 甲 — {link}\n- [事実] 乙 — {link}\n", text)
        part = text.split("## 主張と根拠")[1].split("## 根拠")[0]
        for other in (b, s):
            self.assertNotIn(other.removeprefix("cycles/1/"), part)

    def test_claim_support_follows_the_four_cases_and_survives_cycles(self):  # 6A-19
        a, b, s = self.branch()
        pre, sid = self.path_of("背景"), self.node("背景")["slice_id"]
        ev = lambda: Evidence(self.case.directory, self.state)
        self.assertEqual(ev().support([a]), [a])  # (1) an original is its own support
        self.assertEqual(ev().support([s]), [])  # a search result is no original
        first = next(e["slice_id"] for e in self.state["slices"] if e["node_id"] == self.node("背景")["node_id"])
        self.assertEqual(ev().support([f"cycles/1/slices/{first}/decision.md"]), ["attachments/1/a0.md"])  # (4)
        record = self.case.cycle / "slices" / sid / "decision.json"
        data = read(record)
        data["decision"]["claims"][0]["sources"] = [pre, a]  # the answer cites its own result: a cycle
        put(record, data)
        self.assertEqual(ev().support([pre]), [a])
        self.assertEqual(list(ev().reachable([pre, pre])), [a, b])


HEADINGS = ["# 調査報告", "## 依頼条件", "## 回答", "## 主張と根拠", "## 根拠", "## 取得した資料",
            "## 取得できなかった資料", "## 未確認点", "## 記録"]


class NoAcquisitionTests(V2Cycle):
    def test_cycle_that_fetched_nothing_closes(self):  # 6A-20: no acquire node, so no "fetches" key
        self.case.complete(self.node("背景")["slice_id"], "spawn", [("research", "添付を読む", 1)])
        self.advance()
        self.case.complete(self.node("添付を読む")["slice_id"], summary="読んだ。")
        self.advance()
        self.until("背景", 2)
        leaf = self.path_of("添付を読む")
        self.pre_answer([(leaf, "添付")], [("事実", "fact", [leaf])])
        self.finish([(self.path_of("背景"), "背景")], [("事実", "fact", [self.path_of("背景")])])
        self.assertNotIn("fetches", self.state)
        text = self.close()
        self.assertIn("## 取得した資料\n\nなし\n\n## 取得できなかった資料\n\nなし\n", text)
        self.assertNotIn("裏付けなし", text)


def headings(text):
    return [line for line in text.splitlines() if line.startswith("#")]


class ReportV2Tests(V2Cycle):
    def web(self, title="人口表"):
        self.serve(HOST + "p1", html(f"<title>{title}</title><p>人口は100人</p>"))
        self.serve(HOST + "p2", reply(503), html("<title>予備</title><p>予備の本文</p>"))
        self.serve(SEARCH_URL, html("<p>検索結果の一覧</p>"))
        self.serve(HOST + "gone", reply(404))
        self.serve(HOST + "robots.txt", reply(200, "User-agent: *\nDisallow: /secret\n", {"content-type": "text/plain"}))

    def closed_report(self, title="人口表"):
        self.web(title)
        self.read(base.acquire("P1", base.page("p1")), base.acquire("P2", base.page("p2")),
                  base.acquire("検索", SEARCH), base.acquire("無い", base.page("gone")),
                  base.acquire("禁止", base.page("secret")))
        p1, found = self.path_of("P1"), self.path_of("検索")
        self.pre_answer([(p1, "表"), (found, "検索")], [("人口は100人", "fact", [p1]), ("手掛かり", "inference", [found])])
        pre = self.path_of("背景")
        self.finish([(pre, "背景")], [("人口は100人", "fact", [pre]), ("さらに", "inference", [pre])])
        return self.close()

    def test_6a20_report_sections_and_rerun(self):  # 6A-20
        text = self.closed_report()
        self.assertEqual(headings(text), HEADINGS)
        cycle = self.state["single_cycle"]["acquisition"]
        self.assertIn(f"- 区分: answered\n- 資料の取得: 情報源一覧 {cycle['catalog_sha256']}、開始 {cycle['started_at']}\n", text)
        p1, p2, found = (self.node(q) for q in ("P1", "P2", "検索"))
        self.assertEqual(p2["attempt"], 2)
        rows = []
        for number, (node, used, title) in enumerate(((p1, "はい", "人口表"), (p2, "いいえ", "予備"), (found, None, None)), 1):
            fetch = self.fetch_json(node["fetch_id"])
            kind = "検索結果（根拠に使わない）" if used is None else f"根拠に使用: {used}"
            prior = "acquire_server_error" if node is p2 else "なし"
            shown = title or fetch["final_url"].replace("_", "%5F")
            rows.append(f"{number}. [{shown}](fetches/{node['fetch_id']}/result.md) — {fetch['final_url']}、"
                        f"取得 {fetch['retrieved_at']}、HTTP {fetch['http_status']}、本文 SHA-256 {fetch['text_sha256']}、"
                        f"{kind}" + ("" if prior == "なし" else f"、先の試行の失敗: {prior}"))
        got = text.split("## 取得した資料\n\n")[1].split("\n\n## 取得できなかった資料")[0].splitlines()
        self.assertEqual(len(got), 3)
        self.assertEqual(got[0], rows[0])
        self.assertEqual(got[1], rows[1])
        self.assertTrue(got[2].startswith("3. ") and got[2].endswith("検索結果（根拠に使わない）"), got[2])
        self.assertEqual(text.split("## 取得できなかった資料\n\n")[1].split("\n\n## 未確認点")[0].splitlines(), [
            f"- {HOST}gone — {GONE_TEXT}",
            f"- {HOST}secret — robots.txt で取得が許されていない（acquire_robots_disallowed、HTTP なし、試行 1回）"])
        claims = text.split("## 主張と根拠\n\n")[1].split("\n\n## 根拠")[0].splitlines()
        self.assertEqual(claims[0], f"- [事実] 人口は100人 — {self.link('P1', '人口表')}")
        self.assertEqual(claims[1], f"- [推定] さらに — 手掛かり: {self.link('P1', '人口表')}")
        self.assertIn(self.link("P1", "人口表"), text.split("## 根拠\n\n")[1].split("## 取得した資料")[0])
        first = self.path.read_bytes()
        self.assertEqual(close_cycle(self.case.root / "data", self.case.task)["sha256"], hashlib.sha256(first).hexdigest())
        self.assertEqual(self.path.read_bytes(), first)
        done = run_cycle(self.case.root / "data", self.case.task, config=self.case.config, project_id="test", command=FAKE)
        self.assertEqual((done["status"], done["retrieved"], done["unobtainable"]), ("closed", 3, 2))

    def test_hostile_title_cannot_add_markup(self):  # 6A-20: titles come from the web
        title = "x](http://evil.example/) &lt;http://evil.example/&gt; *b* `c` ![i](http://e/i.png) # H &#35; [y](z)"
        text = self.closed_report(title)
        self.assertEqual(headings(text), HEADINGS)
        self.assertNotIn("](http", text)
        self.assertIsNone(re.search(r"(?<!\\)<http", text))
        row = next(line for line in text.splitlines() if line.startswith("1. "))
        self.assertEqual(len(re.findall(r"(?<!\\)\]\(", row)), 1)
        self.assertIn("取得「x\\]\\(http", text)  # the title is escaped, not rendered
        for line in text.splitlines():  # no line was added: a bullet starts only with a claim label or text
            if line.startswith("- ["):
                self.assertRegex(line, r"^- \[(事実|推定)\] |^- \[(夜間開館を試行する条件は？|tree\.md)\]")


class RecordChangeTests(V2Cycle):
    """6A-21: any change of a fetch record refuses the report, even for a fetch the answer does not cite."""

    def setUp(self):
        super().setUp()
        self.serve(HOST + "p1", html("<title>人口表</title><p>人口は100人</p>"))
        self.serve(HOST + "gone", reply(404))
        self.read(base.acquire("P1", base.page("p1")), base.acquire("無い", base.page("gone")))
        p1 = self.path_of("P1")
        self.pre_answer([(p1, "表")], [("人口は100人", "fact", [p1])])
        self.finish([(self.path_of("背景"), "背景")], [("人口は100人", "fact", [self.path_of("背景")])])
        self.good, self.bad = self.node("P1")["fetch_id"], self.node("無い")["fetch_id"]

    def tamper(self, fetch_id, name, change):
        with TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            shutil.copytree(self.case.root / "data", data)
            path = data / "tasks" / self.case.task / "cycles/1/fetches" / fetch_id / name
            change(path)
            with self.assertRaisesRegex(InvalidTaskRecord, "fetch_record_changed"):
                close_cycle(data, self.case.task)
            cycle = data / "tasks" / self.case.task / "cycles/1"
            self.assertFalse((cycle / "report.md").exists())
            self.assertEqual(read(cycle / "state.json")["single_cycle"]["status"], "active")

    def edit(self, **changes):
        def apply(path):
            record = read(path)
            record.update(changes)
            put(path, record)
        return apply

    def test_6a21_each_change_is_refused(self):
        append = lambda path: path.write_bytes(path.read_bytes() + b"x")
        cases = [
            (self.good, "text.md", append), (self.good, "body.bin", append), (self.good, "result.md", append),
            (self.bad, "result.md", append),  # a failed fetch the answer does not cite
            (self.good, "fetch.json", self.edit(final_url="https://stats.example.go.jp/other")),
            (self.good, "fetch.json", self.edit(material_kind="search")),
            (self.good, "acquire.json", self.edit(request={"type": "page", "source": "gov-stats", "url": HOST + "x"})),
            (self.bad, "body.bin", lambda path: path.write_bytes(b"body")),  # a body on a failed fetch
        ]
        for fetch_id, name, change in cases:
            with self.subTest(fetch=fetch_id == self.good, file=name, change=change.__qualname__):
                self.tamper(fetch_id, name, change)

    def test_untouched_records_close(self):
        self.assertIn("## 取得した資料", self.close())
