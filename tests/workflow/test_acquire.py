"""Acquire nodes of the question tree: execution, retry, reuse, limits, digests (6A-13, 6A-14, 6A-16 to 6A-18).

Everything runs in process against a scripted transport; the network is forbidden.
"""

from copy import deepcopy
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deepalpha.acquire import Fetcher, TransportError
from deepalpha.research import parse_catalog, render_material
from deepalpha.research.digest import CLAIMS_V2, EVIDENCE_V2
from deepalpha.workflow import advance_tree, create_task, run_cycle, submit_task, verify_fetch
from deepalpha.workflow.acquire import _reusable as reusable
from deepalpha.workspace import InitialSubmission, InvalidTaskRecord

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE, Scenario, catalog_bytes, read
from support.fake_web import FakeClock, FakeTransport, MemoryHosts, forbid_network, html, reply
from support.invariants import acquire_violations

HOST = "https://stats.example.go.jp/"
FILES = ["acquire.json", "body.bin", "fetch.json", "result.md", "text.md"]
SEARCH = {"type": "search", "source": "gov-stats", "query": "人口"}
SEARCH_URL = HOST + "search?q=%E4%BA%BA%E5%8F%A3"


def page(name):
    return {"type": "page", "source": "gov-stats", "url": HOST + name}


def acquire(question, request):
    return ("acquire", question, None, request)


class AcquireBase(TestCase):
    attachments = 1

    def setUp(self):
        guard = forbid_network()
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        case = self.case = Scenario(Path(tmp.name))
        case.v2 = True
        files = []
        for number in range(self.attachments):
            files.append(case.root / f"a{number}.md")
            files[-1].write_text(f"添付{number}")
        case.task = create_task(case.root / "data", "夜間開館を試行する条件は？", attachments=files)
        case.directory = case.root / "data/tasks" / case.task
        case.cycle = case.directory / "cycles/1"
        case.root_id = submit_task(
            case.root / "data", case.task, config=case.config, project_id="test", command=FAKE,
            kind="thought", purpose="single_cycle", catalog=catalog_bytes())["slice_id"]
        environment = patch.dict(os.environ, {"LOCK_TASK": case.task, "STOP_AFTER": ""})
        environment.start()
        self.addCleanup(environment.stop)
        self.transport = FakeTransport()
        self.fetcher = Fetcher(parse_catalog(catalog_bytes()), self.transport, FakeClock(), MemoryHosts())
        self.workspace = InitialSubmission(case.directory)

    def advance(self):
        return advance_tree(self.case.root / "data", self.case.task, command=FAKE, fetcher=self.fetcher)

    def preliminary(self):
        case = self.case
        case.complete(case.root_id, "spawn", [("thought", "背景", 1)])
        if self.attachments > 1:
            case.edit_decision(case.root_id, lambda d, refs: d["children"][0].update(inputs=refs[1:]))
        self.advance()
        self.pre = case.node("背景")["slice_id"]
        return self.pre

    def spawn(self, *children):
        """The preliminary thought spawns acquire children; the same advance applies and runs them."""
        self.case.complete(self.pre, "spawn", list(children))
        self.advance()

    def serve(self, url, *replies):
        self.transport.script[url] = list(replies) if len(replies) > 1 else replies[0]

    def targets(self, name):
        return [u for u in self.transport.urls() if u == HOST + name]

    @property
    def state(self):
        return self.case.state

    def fetches(self):
        return self.state["fetches"]

    def node(self, question):
        return self.case.node(question)

    def fetch_json(self, fetch_id):
        return read(self.case.cycle / "fetches" / fetch_id / "fetch.json")

    def result(self, fetch_id):
        return (self.case.cycle / "fetches" / fetch_id / "result.md").read_text()

    def resume_inputs(self, question="背景"):
        """Placed (role, text) inputs of the current slice of a thought."""
        sid = self.node(question)["slice_id"]
        return [(role, text) for _, role, text in self.case.inputs(sid)], sid

    def clean(self):
        self.assertEqual(acquire_violations(self.case.root, self.case.directory), [])


class NodeTests(AcquireBase):
    def test_6a13_nodes_files_and_inputs(self):  # 6A-13
        case = self.case
        self.serve(HOST + "table", html("<p>人口は100人</p>"))
        self.serve(SEARCH_URL, html("<p>検索結果の一覧</p>"))
        self.preliminary()
        queued = len(json.loads((case.root / "queue.json").read_text()))
        self.spawn(acquire("人口は？", page("table")), acquire("人口の資料は？", SEARCH))
        state = self.state
        nodes = [state["nodes"][c] for c in state["nodes"][case.node("背景")["node_id"]]["children"]]
        self.assertEqual([n["kind"] for n in nodes], ["acquire", "acquire"])
        self.assertEqual([n["status"] for n in nodes], ["answered", "answered"])
        self.assertEqual(len(json.loads((case.root / "queue.json").read_text())), queued)
        self.assertFalse({n["node_id"] for n in nodes} & {s["node_id"] for s in state["slices"]})
        self.assertEqual([(f["node_id"], f["attempt"], f["status"]) for f in state["fetches"]],
                         [(n["node_id"], 1, "retrieved") for n in nodes])
        for node in nodes:
            self.assertEqual((node["slice_id"], node["round"], node["inputs"], node["depends_on"]), (None, None, [], []))
            self.assertEqual(node["result_path"], f"cycles/1/fetches/{node['fetch_id']}/result.md")
            files = sorted(p.name for p in (case.cycle / "fetches" / node["fetch_id"]).iterdir())
            self.assertEqual(files, FILES)
            verify_fetch(case.directory, state, node["fetch_id"])
        self.clean()

        self.advance()  # the preliminary thought resumes with both results as child_result inputs
        inputs, sid = self.resume_inputs()
        children = [(r, t) for r, t in inputs if r == "child_result"]
        self.assertEqual(children, [("child_result", self.result(n["fetch_id"])) for n in nodes])
        entry = next(s for s in self.state["slices"] if s["slice_id"] == sid)
        self.assertEqual([i["path"] for i in entry["inputs"] if i["role"] == "child_result"],
                         [n["result_path"] for n in nodes])

        index = [i["role"] for i in entry["inputs"]].index("child_result")
        case.complete(sid, "spawn", [("research", "表を読む", index)])
        self.advance()
        leaf = self.node("表を読む")
        self.assertEqual(leaf["depends_on"], [nodes[0]["node_id"]])
        placed = [t for _, role, t in case.inputs(leaf["slice_id"]) if role == "material"]
        self.assertEqual(placed, [self.result(nodes[0]["fetch_id"])])
        fetch_id = nodes[0]["fetch_id"]
        self.assertTrue(self.workspace.input_file(f"cycles/1/fetches/{fetch_id}/result.md").is_file())
        for name in ("fetch.json", "body.bin", "text.md", "acquire.json"):
            with self.assertRaises(InvalidTaskRecord):
                self.workspace.input_file(f"cycles/1/fetches/{fetch_id}/{name}")
        self.clean()


class RetryTests(AcquireBase):
    def test_6a14_transient_error_then_success(self):  # 6A-14
        self.serve(HOST + "a", reply(503), html("<p>二度目で取得</p>"))
        self.preliminary()
        self.spawn(acquire("a は？", page("a")))
        node = self.node("a は？")
        self.assertEqual((node["status"], node["reason"], len(self.fetches())), ("pending", "acquire_server_error", 1))
        self.assertEqual(self.fetches()[0]["status"], "failed")
        self.assertFalse((self.case.cycle / "fetches" / node["node_id"] / "result.md").exists())
        self.advance()
        node, fetches = self.node("a は？"), self.fetches()
        self.assertEqual((node["status"], node["attempt"], [f["attempt"] for f in fetches]), ("answered", 2, [1, 2]))
        self.assertEqual(fetches[0]["fetch_id"], node["node_id"])
        self.assertNotEqual(fetches[1]["fetch_id"], fetches[0]["fetch_id"])
        self.assertEqual(fetches[1]["input_sha256"], fetches[0]["input_sha256"])
        self.assertEqual(node["fetch_id"], fetches[1]["fetch_id"])
        self.assertIn("二度目で取得", self.result(node["fetch_id"]))
        for f in fetches:
            verify_fetch(self.case.directory, self.state, f["fetch_id"])
        self.clean()

    def test_6a14_two_timeouts_fail(self):  # 6A-14
        self.serve(HOST + "b", TransportError("acquire_timeout"))
        self.preliminary()
        self.spawn(acquire("b は？", page("b")))
        self.advance()
        node = self.node("b は？")
        self.assertEqual((node["status"], node["reason"], node["attempt"]), ("failed", "acquire_timeout", 2))
        self.assertEqual([(f["attempt"], f["status"], f["reason"]) for f in self.fetches()],
                         [(1, "failed", "acquire_timeout"), (2, "failed", "acquire_timeout")])
        text = self.result(node["fetch_id"])
        self.assertEqual(text, render_material(node, self.fetch_json(node["fetch_id"])))
        self.assertTrue(text.startswith("# 取得資料（取得できなかった）\n"))
        for part in ("- 状態：failed", "acquire_timeout（時間内に応答がなかった）", "- HTTP 状態：なし", "- 試行：2回"):
            self.assertIn(part, text)
        self.assertIn("成果はない。この資料の内容を補って述べない。", text)
        self.clean()

    def test_6a14_not_found_is_final_and_parent_resumes_with_the_reason(self):  # 6A-14
        self.serve(HOST + "c", reply(404))
        self.preliminary()
        self.spawn(acquire("c は？", page("c")))
        node = self.node("c は？")
        self.assertEqual((node["status"], node["reason"], node["attempt"], len(self.fetches())),
                         ("failed", "acquire_not_found", 1, 1))
        self.advance()
        self.assertEqual(len(self.fetches()), 1)
        inputs, _ = self.resume_inputs()
        failed = [t for r, t in inputs if r == "child_result"]
        self.assertEqual(failed, [self.result(node["fetch_id"])])
        self.assertIn("acquire_not_found", failed[0])
        self.assertEqual(self.targets("c"), [HOST + "c"])
        self.clean()


class ReuseTests(AcquireBase):
    def reused(self, name):
        return [self.fetch_json(f["fetch_id"]) for f in self.fetches() if f["fetch_id"] != name]

    def test_6a16_same_url_pair_in_one_advance_reuses_a_success(self):  # 6A-16
        self.serve(HOST + "t", html("<p>共有する本文</p>"))
        self.preliminary()
        self.spawn(acquire("一つ目", page("t")), acquire("二つ目", page("t")))
        first, second = (self.fetch_json(f["fetch_id"]) for f in self.fetches())
        self.assertEqual(self.targets("t"), [HOST + "t"])
        self.assertEqual((first["reused_from"], second["reused_from"]), (None, first["fetch_id"]))
        self.assertEqual(second["requests"], [])
        self.assertTrue(first["requests"])
        keep = {k: v for k, v in first.items() if k not in ("fetch_id", "node_id", "attempt", "reused_from", "requests")}
        self.assertEqual({k: v for k, v in second.items() if k not in (
            "fetch_id", "node_id", "attempt", "reused_from", "requests")}, keep)
        directory = self.case.cycle / "fetches"
        for name in ("body.bin", "text.md"):
            self.assertEqual((directory / first["fetch_id"] / name).read_bytes(),
                             (directory / second["fetch_id"] / name).read_bytes())
        self.assertEqual(second["node_id"], self.node("二つ目")["node_id"])
        for f in self.fetches():
            verify_fetch(self.case.directory, self.state, f["fetch_id"])
        self.clean()

    def test_6a16_permanent_failure_is_reused(self):  # 6A-16
        self.serve(HOST + "gone", reply(404))
        self.preliminary()
        self.spawn(acquire("一つ目", page("gone")), acquire("二つ目", page("gone")))
        first, second = (self.fetch_json(f["fetch_id"]) for f in self.fetches())
        self.assertEqual(self.targets("gone"), [HOST + "gone"])
        self.assertEqual((second["outcome"], second["reason"], second["reused_from"]),
                         ("failed", "acquire_not_found", first["fetch_id"]))
        directory = self.case.cycle / "fetches" / second["fetch_id"]
        self.assertEqual(sorted(p.name for p in directory.iterdir()), ["acquire.json", "fetch.json", "result.md"])
        self.assertEqual(self.node("二つ目")["status"], "failed")
        self.clean()

    def test_6a16_transient_failure_is_fetched_again(self):  # 6A-16
        self.serve(HOST + "slow", TransportError("acquire_timeout"))
        self.preliminary()
        self.spawn(acquire("一つ目", page("slow")), acquire("二つ目", page("slow")))
        self.assertEqual(len(self.targets("slow")), 2)
        self.assertTrue(all(self.fetch_json(f["fetch_id"])["reused_from"] is None for f in self.fetches()))
        self.clean()

    def test_6a16_search_result_is_not_reused_for_a_page(self):  # 6A-16
        # Validation refuses a page request for a search endpoint, so the reuse rule is exercised on
        # a state record that a page node would have if it asked for the same URL.
        self.serve(SEARCH_URL, html("<p>検索の一覧</p>"))
        self.preliminary()
        self.spawn(acquire("検索", SEARCH))
        state = deepcopy(self.state)
        search = self.node("検索")
        for kind, request in (("page", {**search["request"], "type": "page"}), ("search", search["request"])):
            node = {**search, "node_id": f"n-{kind}", "request": request, "fetch_id": f"n-{kind}", "status": "running"}
            entry = {"fetch_id": f"n-{kind}", "node_id": node["node_id"], "attempt": 1, "status": "prepared",
                     "fetch_sha256": None}
            state["nodes"][node["node_id"]] = node
            state["fetches"].append(entry)
            source, source_id = reusable(self.workspace, self.case.directory, state, entry)
            self.assertEqual(source_id, search["fetch_id"] if kind == "search" else None)
        self.assertEqual(self.transport.urls().count(SEARCH_URL), 1)
        self.clean()


class LimitTests(AcquireBase):
    def test_6a17_four_per_advance_and_run_does_not_wait(self):  # 6A-17
        for n in range(6):
            self.serve(HOST + f"p{n}", html(f"<p>資料{n}</p>"))
        self.preliminary()
        self.spawn(*[acquire(f"資料{n}？", page(f"p{n}")) for n in range(6)])
        self.assertEqual([f["status"] for f in self.fetches()], ["retrieved"] * 4 + ["prepared"] * 2)
        self.assertEqual(len([u for u in self.transport.urls() if not u.endswith("robots.txt")]), 4)
        directory = self.case.cycle / "fetches"
        self.assertTrue((directory / self.fetches()[4]["fetch_id"] / "acquire.json").exists())
        self.assertFalse((directory / self.fetches()[4]["fetch_id"] / "fetch.json").exists())
        self.assertEqual([self.node(f"資料{n}？")["status"] for n in (3, 4)], ["answered", "running"])
        sleeps = []
        result = run_cycle(self.case.root / "data", self.case.task, config=self.case.config, project_id="test",
                           command=FAKE, max_steps=2, poll_seconds=0.5, sleep=sleeps.append,
                           catalog=catalog_bytes(), fetcher=self.fetcher)
        self.assertEqual((result["status"], sleeps), ("step_limit", []))
        self.assertEqual([f["status"] for f in self.fetches()], ["retrieved"] * 6)
        self.assertEqual(len(self.targets("p5")), 1)
        self.clean()


class DigestTests(AcquireBase):
    attachments = 38

    def test_6a18_ten_acquire_children_digest_instead_of_input_limit(self):  # 6A-18
        case = self.case
        for n in range(10):
            self.serve(HOST + f"d{n}", html(f"<p>文書{n}</p>"))
        self.preliminary()
        self.spawn(*[acquire(f"文書{n}？", page(f"d{n}")) for n in range(10)])
        self.advance()
        self.advance()
        self.assertEqual([f["status"] for f in self.fetches()], ["retrieved"] * 10)
        self.advance()  # round 2: 38 + brief + decision + 10 children = 50 inputs
        sid = self.node("背景")["slice_id"]
        self.assertEqual(len(case.inputs(sid)), 50)
        case.complete(sid, "spawn", [("research", "追加調査", 1)])
        self.advance()
        leaf = self.node("追加調査")
        case.complete(leaf["slice_id"], None, summary="調べた。")
        self.advance()  # 51 inputs would follow: the parent plans digests
        pre = self.node("背景")
        self.assertEqual(pre["status"], "waiting_children")
        self.assertEqual(len(pre["digests"]), 2)
        for digest_id in pre["digests"]:
            digest = self.state["nodes"][digest_id]
            self.assertIn(EVIDENCE_V2, digest["completion"])
            self.assertIn(CLAIMS_V2, digest["completion"])
            spec = read(case.cycle / "slices" / digest["slice_id"] / "spec.json")
            self.assertEqual(spec["spec_version"], 2)
            self.assertIn(EVIDENCE_V2, spec["completion"])
            self.assertIn(CLAIMS_V2, spec["completion"])
        self.assertNotEqual(pre["reason"], "input_limit")
        self.clean()


class VerifyTests(AcquireBase):
    """The five checks of 記録の照合, each failing with fetch_record_changed (used before a report)."""

    def setUp(self):
        super().setUp()
        self.serve(HOST + "ok", html("<p>確かな本文</p>"))
        self.serve(HOST + "gone", reply(404))
        self.preliminary()
        self.spawn(acquire("確かな資料", page("ok")), acquire("無い資料", page("gone")))
        self.good = self.node("確かな資料")["fetch_id"]
        self.bad = self.node("無い資料")["fetch_id"]
        self.directory = self.case.directory

    def file(self, fetch_id, name):
        return self.case.cycle / "fetches" / fetch_id / name

    def broken(self, fetch_id, state=None):
        with self.assertRaisesRegex(InvalidTaskRecord, "fetch_record_changed"):
            verify_fetch(self.directory, state or self.state, fetch_id)

    def rewrite(self, fetch_id, name, **changes):
        path = self.file(fetch_id, name)
        record = json.loads(path.read_text())
        record.update(changes)
        path.write_text(json.dumps(record, ensure_ascii=False) + "\n")
        return record

    def test_untouched_records_pass(self):
        for fetch_id in (self.good, self.bad):
            self.assertEqual(verify_fetch(self.directory, self.state, fetch_id)["fetch_id"], fetch_id)
        with self.assertRaisesRegex(InvalidTaskRecord, "fetch_record_changed"):
            verify_fetch(self.directory, self.state, "0" * 8 + "-0000-4000-8000-" + "0" * 12)

    def test_check_1_acquire_json_matches_the_state(self):
        self.rewrite(self.good, "acquire.json", request=page("other"))
        self.broken(self.good)
        self.file(self.bad, "acquire.json").unlink()
        self.broken(self.bad)

    def test_check_2_fetch_json_matches_acquire_json(self):
        record = self.rewrite(self.good, "fetch.json", attempt=9)
        state = deepcopy(self.state)  # a consistent hash does not hide the changed identity
        next(f for f in state["fetches"] if f["fetch_id"] == self.good)["fetch_sha256"] = __import__("hashlib").sha256(
            self.file(self.good, "fetch.json").read_bytes()).hexdigest()
        self.assertEqual(record["attempt"], 9)
        self.broken(self.good, state)
        for key, value in (("fetch_version", 2), ("catalog_sha256", "0" * 64), ("node_id", "x")):
            with self.subTest(key=key):
                self.rewrite(self.bad, "fetch.json", **{key: value})
                self.broken(self.bad)

    def test_check_3_fetch_json_bytes_match_the_recorded_hash(self):
        self.rewrite(self.good, "fetch.json", final_url=HOST + "elsewhere", material_kind="search")
        self.broken(self.good)

    def test_check_4_body_files_match_fetch_json(self):
        body = self.file(self.good, "body.bin")
        saved = body.read_bytes()
        body.write_bytes(b"changed")
        self.broken(self.good)
        body.write_bytes(saved)
        text = self.file(self.good, "text.md")
        original = text.read_bytes()
        text.write_bytes(original + b"x")
        self.broken(self.good)
        text.write_bytes(original)
        verify_fetch(self.directory, self.state, self.good)
        text.unlink()
        self.broken(self.good)
        self.file(self.bad, "body.bin").write_bytes(b"x")  # a failed fetch has no body
        self.broken(self.bad)

    def test_check_5_result_matches_the_rendering_and_the_node_hash(self):
        path = self.file(self.good, "result.md")
        original = path.read_text()
        path.write_text(original.replace("確かな本文", "書き換えた本文"))
        self.broken(self.good)
        path.write_text(original)
        verify_fetch(self.directory, self.state, self.good)
        state = deepcopy(self.state)
        state["nodes"][self.node("確かな資料")["node_id"]]["result_sha256"] = "0" * 64
        self.broken(self.good, state)
        path.unlink()
        self.broken(self.good)
        failed = self.file(self.bad, "result.md")
        failed.write_text(failed.read_text().replace("acquire_not_found", "acquire_timeout"))
        self.broken(self.bad)
