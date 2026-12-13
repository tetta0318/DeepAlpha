"""Fetch files, host records, acquire results and index lines of the workspace (6A-6, 6A-13)."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from deepalpha.workspace import (
    HostRecords, InitialSubmission, InvalidTaskRecord, ResultConflict, regenerate_index, write_result,
)

FETCH = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"


def _node(node_id, question, status, request, **extra):
    node = {"node_id": node_id, "kind": "acquire", "question": question, "status": status, "round": None,
            "children": [], "depends_on": [], "result_path": None, "reason": None, "slice_id": None,
            "request": request, "fetch_id": node_id}
    return {**node, **extra}


class FetchFileTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.workspace = InitialSubmission(self.directory)

    def test_names_ids_and_paths_are_validated(self):
        for fetch_id, name in ((FETCH, "other.json"), (FETCH, "../fetch.json"), ("../x", "fetch.json"),
                               ("AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA", "fetch.json"), ("33333333-3333-1333-8333-333333333333", "fetch.json")):
            with self.subTest(fetch_id=fetch_id, name=name), self.assertRaises(InvalidTaskRecord):
                self.workspace.fetch_file(fetch_id, name)
        for name in ("acquire.json", "body.bin", "text.md", "fetch.json", "result.md"):
            self.assertEqual(self.workspace.fetch_file(FETCH, name),
                             self.directory.resolve() / "cycles/1/fetches" / FETCH / name)

    def test_symlinked_directory_is_refused(self):
        outside = self.directory / "outside"
        outside.mkdir()
        (self.directory / "cycles/1/fetches").mkdir(parents=True)
        (self.directory / "cycles/1/fetches" / FETCH).symlink_to(outside)
        with self.assertRaises(InvalidTaskRecord):
            self.workspace.fetch_file(FETCH, "fetch.json")

    def test_write_read_remove_and_immutability(self):
        write = self.workspace.write_fetch_file
        write(FETCH, "acquire.json", {"request": {"query": "人口"}}, immutable=True)
        write(FETCH, "acquire.json", {"request": {"query": "人口"}}, immutable=True)  # identical bytes are accepted
        with self.assertRaisesRegex(InvalidTaskRecord, "fetch_record_changed"):
            write(FETCH, "acquire.json", {"request": {"query": "他"}}, immutable=True)
        self.assertEqual(self.workspace.read_fetch_file(FETCH, "acquire.json"), {"request": {"query": "人口"}})
        write(FETCH, "body.bin", b"\x00\xff", immutable=False)
        write(FETCH, "body.bin", b"\x01", immutable=False)  # replaced
        write(FETCH, "text.md", "本文\n", immutable=False)
        self.assertEqual((self.workspace.read_fetch_file(FETCH, "body.bin"), self.workspace.read_fetch_file(FETCH, "text.md")),
                         (b"\x01", "本文\n"))
        self.workspace.remove_fetch_file(FETCH, "body.bin")
        self.workspace.remove_fetch_file(FETCH, "body.bin")  # absent is fine
        with self.assertRaises(FileNotFoundError):
            self.workspace.read_fetch_file(FETCH, "body.bin")
        self.fetch_dir = self.directory / "cycles/1/fetches" / FETCH
        self.assertEqual(sorted(p.name for p in self.fetch_dir.iterdir()), ["acquire.json", "text.md"])

    def test_corrupt_json_is_a_changed_record(self):
        path = self.workspace.fetch_file(FETCH, "fetch.json")
        path.parent.mkdir(parents=True)
        for data in (b"{", b"[]", b"\xff"):
            path.write_bytes(data)
            with self.assertRaisesRegex(InvalidTaskRecord, "fetch_record_changed"):
                self.workspace.read_fetch_file(FETCH, "fetch.json")

    def test_input_file_resolves_only_result_md(self):
        self.assertEqual(self.workspace.input_file(f"cycles/1/fetches/{FETCH}/result.md"),
                         self.workspace.fetch_file(FETCH, "result.md"))
        for name in ("fetch.json", "body.bin", "text.md", "acquire.json", "..", "x"):
            with self.subTest(name=name), self.assertRaises(InvalidTaskRecord):
                self.workspace.input_file(f"cycles/1/fetches/{FETCH}/{name}")
        with self.assertRaises(InvalidTaskRecord):
            self.workspace.input_file(f"cycles/2/fetches/{FETCH}/result.md")
        with self.assertRaises(InvalidTaskRecord):
            self.workspace.input_file(f"cycles/1/fetches/not-an-id/result.md")
        self.assertEqual(self.workspace.input_file(f"cycles/1/slices/{OTHER}/brief.md"),
                         self.workspace.slice_file(OTHER, "brief.md"))  # slice files are resolved as before


class HostRecordTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.hosts = HostRecords(self.directory)

    def test_round_trip_and_defaults(self):
        self.assertIsNone(self.hosts.get("example.com"))
        self.hosts.put("example.com", {"last_request_at": "2026-01-01T00:00:00.000Z"})
        record = {"host": "example.com", "robots": None, "last_request_at": "2026-01-01T00:00:00.000Z"}
        self.assertEqual(self.hosts.get("example.com"), record)
        robots = {"url": "https://example.com/robots.txt", "http_status": 200, "decision": "allowed",
                  "body": "User-agent: *", "retrieved_at": "2026-01-01T00:00:00.000Z"}
        self.hosts.put("example.com", {**record, "robots": robots})
        self.assertEqual(self.hosts.get("example.com")["robots"], robots)
        path = self.directory / "sources/hosts/example.com.json"
        self.assertEqual(json.loads(path.read_text())["robots"], robots)
        self.assertEqual([p.name for p in path.parent.iterdir()], ["example.com.json"])

    def test_bad_host_names_cannot_escape(self):
        for host in ("", "A.com", "a/b", "../x", "..", ".", "a..b", ".a", "a.", "a b", "é.com", "x" * 254, None, "a\\b"):
            with self.subTest(host=host):
                with self.assertRaises(InvalidTaskRecord):
                    self.hosts.put(host, {})
                with self.assertRaises(InvalidTaskRecord):
                    self.hosts.get(host)
        self.assertFalse((self.directory / "sources").exists())

    def test_symlink_and_corrupt_records_are_refused(self):
        base = self.directory / "sources/hosts"
        base.mkdir(parents=True)
        outside = self.directory / "outside.json"
        outside.write_text("{}")
        (base / "link.com.json").symlink_to(outside)
        with self.assertRaises(InvalidTaskRecord):
            self.hosts.get("link.com")
        for text in ("{", "[]", '{"host": "other.com", "robots": null, "last_request_at": null}',
                     '{"host": "a.com", "extra": 1}',
                     json.dumps({"host": "a.com", "robots": {"body": "x" * (512 * 1024 + 1)}, "last_request_at": None})):
            (base / "a.com.json").write_text(text)
            with self.subTest(text=text[:30]), self.assertRaises(InvalidTaskRecord):
                self.hosts.get("a.com")
        with self.assertRaises(InvalidTaskRecord):
            self.hosts.put("a.com", {"robots": {"body": "x" * (512 * 1024 + 1)}})


class AcquireResultAndIndexTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)

    def state(self):
        page = {"type": "page", "source": "s", "url": "https://example.com/t"}
        search = {"type": "search", "source": "s", "query": "人口", "url": "https://example.com/s?q=x"}
        path = f"cycles/1/fetches/{FETCH}/result.md"
        nodes = {
            "root": {"node_id": "root", "kind": "thought", "question": "Root?", "status": "waiting_children",
                     "round": 1, "children": [FETCH, OTHER], "depends_on": [], "result_path": None, "reason": None,
                     "slice_id": "root", "inputs": [], "digests": []},
            FETCH: _node(FETCH, "人口は？", "answered", page, result_path=path),
            OTHER: _node(OTHER, "資料は？", "running", search),
        }
        return {"cycle": 1, "slices": [], "applied_decisions": [], "nodes": nodes,
                "tree": {"root_node_id": "root", "status": "running", "reason": None}}

    def test_acquire_result_is_written_as_given_once(self):
        node = self.state()["nodes"][FETCH]
        digest = write_result(self.directory, node, "# 取得資料\n\n本文\n")
        path = self.directory / node["result_path"]
        self.assertEqual(path.read_text(), "# 取得資料\n\n本文\n")
        self.assertEqual(write_result(self.directory, node, "# 取得資料\n\n本文\n"), digest)
        with self.assertRaises(ResultConflict):
            write_result(self.directory, node, "別の内容\n")
        self.assertEqual(path.read_text(), "# 取得資料\n\n本文\n")

    def test_index_lines_show_label_state_and_request(self):
        state = self.state()
        regenerate_index(self.directory, state)
        tree = (self.directory / "cycles/1/tree.md").read_text()
        self.assertIn(f"  - [取得：人口は？（answered）](fetches/{FETCH}/result.md) https://example.com/t", tree)
        self.assertIn("  - 取得：資料は？（running） 検索「人口」", tree)
        summary = (self.directory / "cycles/1/summaries/root.md").read_text()
        self.assertIn(f"- [取得：人口は？（answered）](../fetches/{FETCH}/result.md) https://example.com/t", summary)
        self.assertIn("- 取得：資料は？（running） 検索「人口」", summary)
        self.assertEqual(sorted(p.name for p in (self.directory / "cycles/1/summaries").iterdir()), ["root.md"])
        before = (tree, summary)
        regenerate_index(self.directory, state)
        self.assertEqual((tree, summary), (before[0], before[1]))
