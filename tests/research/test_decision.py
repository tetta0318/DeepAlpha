"""Verify decision_json v1 validation (3A-06, 3A-07, 3A-08)."""

from copy import deepcopy
import json
from unittest import TestCase

from deepalpha.research import DecisionError, parse_decision

from support import ATTACHMENTS, SLICE_ID, fixture, fixture_text, gleaner_path, thought_spec, visible

SPEC = thought_spec()
VISIBLE = visible(SPEC)
SOURCE = gleaner_path(ATTACHMENTS[0]["path"])
BRIEF = gleaner_path(SPEC["inputs"][0]["path"])
TASK_SOURCE = ATTACHMENTS[0]["path"]


def parse(value, spec=SPEC, paths=VISIBLE):
    return parse_decision(value if isinstance(value, str) else json.dumps(value), spec, paths)


def child(**changes):
    return {"key": "a", "kind": "research", "question": "問い", "expected_output": "成果",
            "completion_criteria": "条件", "inputs": [SOURCE], **changes}


def spawn(*children, **changes):
    return {**fixture("spawn"), "children": list(children), **changes}


class FixtureTests(TestCase):
    def test_fixed_decisions_validate(self):  # 3A-06
        for name in ("spawn", "answer", "stop"):
            with self.subTest(name=name):
                result = parse(fixture_text(name))
                self.assertEqual(result["action"], name)
                self.assertEqual(result["evidence"][0]["source"], TASK_SOURCE)
        children = parse(fixture_text("spawn"))["children"]
        self.assertEqual([c["key"] for c in children], ["conditions", "missing-data"])
        self.assertEqual(children[0]["inputs"], [TASK_SOURCE])
        self.assertEqual(children[1]["inputs"], [])


class BoundaryTests(TestCase):
    def test_accepted_edges(self):  # 3A-07
        parse(spawn(*[child(key=f"k{n}", question=f"問い{n}") for n in range(10)]))
        parse({**fixture("answer"), "title": "あ" * 120})
        parse(" \n" + fixture_text("answer") + "\n ")
        parse(spawn(child(), evidence=[]))
        parse(spawn(child(kind="thought", inputs=[])))
        padded = {**fixture("answer"), "reasoning": "あ"}
        text = json.dumps(padded, ensure_ascii=False)
        parse(text + " " * (20000 - len(text)))
        parse({**fixture("stop"), "evidence": [], "open_questions": []})

    def test_rejected_edges(self):  # 3A-07
        cases = [
            (spawn(*[child(key=f"k{n}", question=f"問い{n}") for n in range(11)]), "decision_schema_invalid"),
            ({**fixture("answer"), "title": "あ" * 121}, "decision_schema_invalid"),
            (fixture_text("answer") + " " * 20000, "decision_too_large"),
            (spawn(child(inputs=[])), "decision_child_invalid"),
            ({**fixture("answer"), "evidence": []}, "decision_schema_invalid"),
        ]
        for value, code in cases:
            with self.subTest(code=code), self.assertRaises(DecisionError) as caught:
                parse(value)
            self.assertEqual(caught.exception.code, code)


class FailureTests(TestCase):
    def assertCode(self, value, code, spec=SPEC):
        with self.assertRaises(DecisionError) as caught:
            parse(value, spec)
        self.assertEqual(caught.exception.code, code, caught.exception.message)

    def test_codes_one_to_four(self):  # 3A-08
        good = fixture_text("answer")
        self.assertCode("x" * 20001, "decision_too_large")
        for text in (f"```json\n{good}\n```", good + " 以上", "NaN", '{"a": Infinity}', "", "{"):
            with self.subTest(text=text[:12]):
                self.assertCode(text, "decision_not_json")
        with self.assertRaises(DecisionError) as caught:
            parse_decision(None, SPEC, VISIBLE)
        self.assertEqual(caught.exception.code, "decision_not_json")
        self.assertCode('{"a": 1, "a": 2}', "decision_duplicate_key")
        self.assertCode('{"x": {"y": 1, "y": 2}}', "decision_duplicate_key")
        self.assertCode('{"x": [{"y": 1, "y": 2}]}', "decision_duplicate_key")
        self.assertCode('{"a": 1, "a": 2', "decision_not_json")
        for text in ("[]", "1", '"x"', "null"):
            self.assertCode(text, "decision_not_object")

    def test_version(self):  # 3A-08
        for version in (2, "1", True, 1.0, None):
            self.assertCode({**fixture("answer"), "decision_version": version},
                            "decision_version_unsupported")
        self.assertCode({"action": "answer"}, "decision_version_unsupported")

    def test_title_rejects_unicode_line_separators(self):
        for separator in ("\u2028", "\u2029"):
            with self.subTest(separator=repr(separator)):
                self.assertCode({**fixture("answer"), "title": "a" + separator + "b"}, "decision_schema_invalid")

    def test_schema(self):  # 3A-08
        answer, stop = fixture("answer"), fixture("stop")
        extra = {**answer, "unknown": 1}
        missing = {k: v for k, v in answer.items() if k != "reasoning"}
        cases = [
            extra, missing, {**answer, "children": [child()]},
            {k: v for k, v in spawn().items() if k != "children"},
            spawn(child(extra=1)), spawn(child(key="A")), spawn(child(key="")),
            spawn(child(inputs="x")), spawn(child(inputs=[SOURCE, SOURCE])), spawn(),
            {**answer, "action": "fly"}, {**answer, "action": ["answer"]},
            {**answer, "title": "a\nb"}, {**answer, "title": " "},
            {**stop, "stop_reason": "x" * 2001}, {**answer, "answer": ""},
            {**answer, "evidence": [{"source": SOURCE}]},
            {**answer, "open_questions": ["x"] * 21},
        ]
        for value in cases:
            with self.subTest(value=str(value)[:60]):
                self.assertCode(value, "decision_schema_invalid")

    def test_action_not_allowed(self):  # 3A-08
        spec = {**deepcopy(SPEC), "allowed_actions": ["answer", "stop"]}
        self.assertCode(fixture("spawn"), "decision_action_not_allowed", spec)
        self.assertCode({**fixture("spawn"), "children": []}, "decision_schema_invalid", spec)

    def test_child_invalid(self):  # 3A-08
        only_thought = {**deepcopy(thought_spec([])), "allowed_child_kinds": ["thought"]}
        self.assertCode(spawn(child(kind="thought", inputs=[])), "decision_child_invalid",
                        {**deepcopy(SPEC), "allowed_child_kinds": ["research"]})
        self.assertCode(spawn(child(kind="research")), "decision_child_invalid", only_thought)
        self.assertCode(spawn(child(kind="bogus")), "decision_child_invalid")
        self.assertCode(spawn(child(), child(question="別")), "decision_child_invalid")
        self.assertCode(spawn(child(), child(key="b")), "decision_child_invalid")
        self.assertCode(spawn(child(), child(key="b", question=" 問い ")), "decision_child_invalid")

    def test_reference_out_of_scope(self):  # 3A-08
        outside = gleaner_path("attachments/1/other.md")
        answer = fixture("answer")
        self.assertCode({**answer, "evidence": [{"source": outside, "note": "x"}]},
                        "decision_reference_out_of_scope")
        self.assertCode(spawn(child(inputs=[outside])), "decision_reference_out_of_scope")
        self.assertCode(spawn(child(inputs=[BRIEF])), "decision_reference_out_of_scope")
        result = parse({**answer, "evidence": [{"source": BRIEF, "note": "x"}]})
        self.assertEqual(result["evidence"][0]["source"], SPEC["inputs"][0]["path"])
        self.assertIn(SLICE_ID, result["evidence"][0]["source"])

    def test_order_of_codes(self):  # 3A-08
        self.assertCode({**fixture("answer"), "action": "fly", "decision_version": 2},
                        "decision_version_unsupported")
        spec = {**deepcopy(SPEC), "allowed_actions": ["stop"]}
        bad = {**fixture("answer"), "evidence": [{"source": "zzz", "note": "x"}]}
        self.assertCode(bad, "decision_action_not_allowed", spec)
        self.assertCode(spawn(child(kind="bogus", inputs=["zzz"])), "decision_child_invalid")


class VersionTwoDecisionTests(TestCase):
    def setUp(self):
        from deepalpha.research import parse_catalog

        self.spec = {**SPEC, "spec_version": 2, "allowed_child_kinds": ["research", "thought", "acquire"]}
        self.page = {"type": "page", "source": "docs", "url": "https://EXAMPLE.org/article"}
        self.search = {"type": "search", "source": "docs", "query": " two words "}
        entry = {"id": "docs", "description": "Test", "domains": ["example.org"],
                 "search": "https://example.org/find?q={query}", "min_interval_seconds": 1,
                 "seeds": ["https://example.org/"], "terms": "https://example.org/terms"}
        self.catalog = parse_catalog(json.dumps({"catalog_version": 1, "entries": [entry],
                                                 "pdf_command": None, "user_agent": "Test"}).encode())
        self.acquire = child(kind="acquire", inputs=[], request=self.page)
        self.claim = {"statement": "Observed", "basis": "fact", "sources": [SOURCE]}
        self.answer = {**fixture("answer"), "claims": [self.claim]}

    def parse(self, value):
        return parse_decision(json.dumps({**value, "decision_version": 2}), self.spec, VISIBLE, catalog=self.catalog)

    def reject(self, value, code):
        with self.assertRaises(DecisionError) as caught:
            self.parse(value)
        self.assertEqual(caught.exception.code, code)

    def test_normalized_requests_and_claim_paths(self):
        other = {**self.acquire, "key": "b", "question": "Search?", "request": self.search}
        children = self.parse(spawn(self.acquire, other))["children"]
        self.assertEqual(children[0]["request"], {**self.page, "url": "https://example.org/article"})
        self.assertEqual(children[1]["request"], {**self.search, "query": "two words",
                                                  "url": "https://example.org/find?q=two%20words"})
        self.assertEqual(self.parse(self.answer)["claims"], [{**self.claim, "sources": [TASK_SOURCE]}])

    def test_acquire_children_and_reason_order(self):
        schema = "decision_schema_invalid"
        invalid = "decision_request_invalid"
        cases = [(child(kind="acquire", inputs=[]), schema),
                 ({**self.acquire, "extra": 1}, schema), (child(request=self.page), schema),
                 ({**self.acquire, "inputs": [SOURCE], "request": {}}, "decision_child_invalid")]
        for request in ({**self.page, "source": "unknown"}, {**self.page, "url": "https://outside.org/"},
                        {**self.page, "url": "https://example.org/find?q=test"}, {**self.search, "extra": 1}):
            cases.append(({**self.acquire, "request": request}, invalid))
        for item, code in cases:
            with self.subTest(item=item):
                self.reject(spawn(item, evidence=[{"source": "outside", "note": "x"}]), code)
        self.reject(spawn({**self.acquire, "request": {}}, child(key="b", question="Q", inputs=[])),
                    "decision_child_invalid")

    def test_answer_claim_rules(self):
        self.reject(fixture("answer"), "decision_schema_invalid")
        self.reject(spawn(self.acquire, claims=[self.claim]), "decision_schema_invalid")
        for claims in ([], [{**self.claim, "basis": "other"}], [{**self.claim, "sources": []}],
                       [self.claim, {**self.claim, "statement": " Observed "}],
                       [{**self.claim, "sources": [SOURCE, SOURCE]}],
                       [{**self.claim, "sources": [str(i) for i in range(11)]}],
                       [{**self.claim, "statement": "s" * 501}], [{**self.claim, "extra": 1}],
                       [{**self.claim, "statement": str(i)} for i in range(31)]):
            with self.subTest(claims=claims):
                self.reject({**self.answer, "claims": claims}, "decision_schema_invalid")
        self.reject({**self.answer, "claims": [{**self.claim, "sources": [BRIEF]}]},
                    "decision_reference_out_of_scope")
        inferred = {**self.claim, "basis": "inference", "sources": []}
        self.assertEqual(self.parse({**self.answer, "claims": [inferred]})["claims"], [inferred])

    def test_versions_and_required_catalog(self):
        for spec, version in ((SPEC, 2), (self.spec, 1)):
            with self.subTest(version=version), self.assertRaises(DecisionError) as caught:
                parse_decision(json.dumps({**self.answer, "decision_version": version}),
                               spec, VISIBLE, catalog=self.catalog)
            self.assertEqual(caught.exception.code, "decision_version_unsupported")
        with self.assertRaisesRegex(ValueError, "catalog"):
            parse_decision(json.dumps({**self.answer, "decision_version": 2}), self.spec, VISIBLE)
