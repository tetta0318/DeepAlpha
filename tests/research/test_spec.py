"""Verify slice spec generation and validation (3A-02, 3A-03)."""

from copy import deepcopy
from unittest import TestCase

from deepalpha.research import SliceSpecError, child_spec, resume_spec, validate_spec

from support import ATTACHMENTS, SLICE_ID, TASK_ID, research_spec, thought_spec

BRIEF = f"cycles/1/slices/{SLICE_ID}/brief.md"
SOURCE = ATTACHMENTS[0]["path"]


class RootSpecTests(TestCase):
    def test_thought_root_with_attachments(self):  # 3A-02
        spec = thought_spec()
        self.assertEqual([i["role"] for i in spec["inputs"]], ["brief", "attachment"])
        self.assertEqual([i["path"] for i in spec["inputs"]], [BRIEF, SOURCE])
        self.assertEqual(spec["outputs"], ["summary", "decision_json", "source_references"])
        self.assertEqual(spec["allowed_actions"], ["spawn", "answer", "stop"])
        self.assertEqual(spec["allowed_child_kinds"], ["research", "thought"])
        self.assertEqual(spec["child_inputs"], [SOURCE])
        self.assertIsNone(spec["parent_slice_id"])
        self.assertEqual(len(spec["completion"]), 3)

    def test_thought_root_without_attachments(self):  # 3A-02
        spec = thought_spec([])
        self.assertEqual([i["path"] for i in spec["inputs"]], [BRIEF])
        self.assertEqual(spec["allowed_child_kinds"], ["thought"])
        self.assertEqual(spec["child_inputs"], [])

    def test_research_root(self):
        spec = research_spec()
        self.assertEqual(spec["inputs"], [
            {"path": SOURCE, "role": "attachment", "label": "添付「general-research-source.md」"}])
        self.assertEqual(spec["outputs"], ["summary", "source_references"])
        self.assertEqual((spec["allowed_actions"], spec["allowed_child_kinds"]), ([], []))
        self.assertEqual(spec["completion"], ["出典付きで問いに答える。資料にない事実を補わない。"])
        with self.assertRaises(SliceSpecError):
            research_spec([])


class BranchSpecTests(TestCase):
    def test_child_spec_preserves_the_accepted_instruction(self):
        sid = "33333333-3333-4333-8333-333333333333"
        material = f"cycles/1/slices/{SLICE_ID}/decision.md"
        child = {"slice_id": sid, "parent_slice_id": SLICE_ID, "question": "Q?",
                 "expected_output": "Summary", "completion_criteria": "Cite the source",
                 "inputs": [material, SOURCE]}
        for kind in ("research", "thought"):
            spec = child_spec({**child, "kind": kind}, task_id=TASK_ID, cycle=1)
            self.assertEqual(spec["slice_id"], sid)
            self.assertEqual(spec["parent_slice_id"], SLICE_ID)
            self.assertEqual(spec["question"], "Q?")
            self.assertEqual(spec["completion"], ["Summary", "Cite the source"])
            self.assertEqual(spec["child_inputs"], child["inputs"])
            roles = [i["role"] for i in spec["inputs"]]
            self.assertEqual(roles, (["brief"] if kind == "thought" else []) + ["material", "attachment"])
        empty = {**child, "inputs": []}
        self.assertEqual(child_spec({**empty, "kind": "thought"}, task_id=TASK_ID, cycle=1)
                         ["allowed_child_kinds"], ["thought"])
        with self.assertRaises(SliceSpecError):
            child_spec({**empty, "kind": "research"}, task_id=TASK_ID, cycle=1)

    def test_resume_spec_preserves_parent_and_roles(self):
        node = {"parent_slice_id": SLICE_ID, "question": "Q?", "kind": "thought", "completion": ["Cite evidence"]}
        sid = "33333333-3333-4333-8333-333333333333"
        inputs = [{"path": f"cycles/1/slices/{sid}/brief.md", "role": "brief", "label": "Brief"},
                  {"path": f"cycles/1/slices/{TASK_ID}/result.md", "role": "child_result", "label": "Evidence"}]
        spec = resume_spec(node, inputs, task_id=TASK_ID, cycle=1, slice_id=sid)
        self.assertEqual(spec["inputs"], inputs)
        self.assertEqual(spec["parent_slice_id"], SLICE_ID)
        self.assertEqual(spec["child_inputs"], [inputs[1]["path"]])
        self.assertEqual(spec["completion"], node["completion"])
        with self.assertRaises(SliceSpecError):
            resume_spec(node, inputs[1:], task_id=TASK_ID, cycle=1, slice_id=sid)


class ValidationTests(TestCase):
    def reject(self, mutate, base=thought_spec):
        spec = deepcopy(base())
        mutate(spec)
        with self.assertRaises(SliceSpecError):
            validate_spec(spec)

    def test_valid_specs_pass(self):
        for spec in (thought_spec(), thought_spec([]), research_spec()):
            self.assertIs(validate_spec(spec), spec)

    def test_keys_and_identifiers(self):  # 3A-03
        self.reject(lambda s: s.pop("completion"))
        self.reject(lambda s: s.update(extra=1))
        self.reject(lambda s: s.update(spec_version=True))
        self.reject(lambda s: s.update(spec_version=3))
        for field, value in (
            ("task_id", TASK_ID.replace("4111", "1111")), ("slice_id", "x"), ("cycle", 0), ("cycle", True),
            ("cycle", 1.0), ("parent_slice_id", "x"), ("kind", "report"),
        ):
            with self.subTest(field=field):
                self.reject(lambda s: s.update({field: value}))

    def test_question(self):  # 3A-03
        self.reject(lambda s: s.update(question="  "))
        self.reject(lambda s: s.update(question="あ" * 2001), research_spec)
        validate_spec({**thought_spec(), "question": "あ" * 2001})

    def test_input_counts_and_brief_position(self):  # 3A-03
        def add(count):
            def run(spec):
                spec["inputs"] += [
                    {"path": f"attachments/1/f{n}", "role": "attachment", "label": "x"}
                    for n in range(count)]
                spec["child_inputs"] = [i["path"] for i in spec["inputs"][1:]]
            return run
        validate_spec((lambda s: (add(48)(s), s)[1])(deepcopy(thought_spec([]))))
        self.reject(add(50), thought_spec)
        self.reject(lambda s: s.update(inputs=[]), research_spec)
        self.reject(lambda s: s.update(inputs=[s["inputs"][1], s["inputs"][0]]))
        self.reject(lambda s: s["inputs"][1].update(role="brief"))
        self.reject(lambda s: s["inputs"][0].update(role="attachment"))
        self.reject(lambda s: s["inputs"][0].update(role="other"))
        self.reject(lambda s: s["inputs"][0].update(role="brief", path=SOURCE),
                    research_spec)

    def test_paths(self):  # 3A-03
        for path in (
            SOURCE, "/attachments/1/x", "attachments/../x", "attachments/./x", "attachments//x",
            "attachments\\1\\x", "attachments/1/x\x00", "notes/x", "cycles/2/slices/a/x", "",
        ):
            if path == SOURCE:
                continue
            with self.subTest(path=path):
                self.reject(lambda s: (s["inputs"][1].update(path=path),
                                       s.update(child_inputs=[path])))
        self.reject(lambda s: (s["inputs"].append(dict(s["inputs"][1])),
                               s["child_inputs"].append(SOURCE)))

    def test_outputs_actions_and_child_kinds(self):  # 3A-03
        self.reject(lambda s: s.update(outputs=["summary", "source_references"]))
        self.reject(lambda s: s.update(outputs=["summary", "decision_json", "source_references"]), research_spec)
        self.reject(lambda s: s.update(allowed_actions=["spawn"]), research_spec)
        self.reject(lambda s: s.update(allowed_child_kinds=["thought"]), research_spec)
        for actions in ([], ["answer", "spawn"], ["spawn", "spawn"], ["fly"]):
            with self.subTest(actions=actions):
                self.reject(lambda s: s.update(allowed_actions=actions))
        self.reject(lambda s: s.update(allowed_child_kinds=["thought", "research"]))
        self.reject(lambda s: s.update(allowed_child_kinds=["x"]))
        validate_spec({**thought_spec(), "allowed_actions": ["stop"]})

    def test_child_inputs(self):  # 3A-03
        self.reject(lambda s: s.update(child_inputs=[]))
        self.reject(lambda s: s.update(child_inputs=[BRIEF, SOURCE]))
        self.reject(lambda s: s.update(allowed_child_kinds=["research", "thought"]), lambda: thought_spec([]))

    def test_completion(self):  # 3A-03
        self.reject(lambda s: s.update(completion=[]))
        self.reject(lambda s: s.update(completion=["あ"] * 11))
        self.reject(lambda s: s.update(completion=["あ" * 501]))
        self.reject(lambda s: s.update(completion=[" "]))
        validate_spec({**thought_spec(), "completion": ["あ" * 500] * 10})


class VersionTwoSpecTests(TestCase):
    def test_child_and_resume_fetch_inputs(self):
        path = f"cycles/1/fetches/{SLICE_ID}/result.md"
        node = {"kind": "research", "slice_id": TASK_ID, "parent_slice_id": SLICE_ID,
                "question": "Q?", "expected_output": "E", "completion_criteria": "C", "inputs": [path]}
        leaf = child_spec(node, task_id=TASK_ID, cycle=1, spec_version=2)
        self.assertEqual((leaf["spec_version"], leaf["inputs"][0]["role"]), (2, "material"))
        inputs = [thought_spec()["inputs"][0], {**leaf["inputs"][0], "role": "child_result"}]
        resumed = resume_spec({**node, "kind": "thought", "completion": ["C"]}, inputs,
                              task_id=TASK_ID, cycle=1, slice_id=SLICE_ID, spec_version=2)
        self.assertEqual(resumed["allowed_child_kinds"], ["research", "thought", "acquire"])
        for bad_path, role, version in [
            (path, "material", 1), (path, "attachment", 2),
            (path.replace("/1/", "/2/"), "material", 2),
            (path.replace(SLICE_ID, "invalid"), "material", 2),
            (path.replace("result.md", "body.md"), "material", 2),
            (path + "/extra", "material", 2),
        ]:
            with self.subTest(path=bad_path, role=role, version=version), self.assertRaises(SliceSpecError):
                validate_spec({**leaf, "spec_version": version, "child_inputs": [bad_path],
                               "inputs": [{"path": bad_path, "role": role, "label": "Fetch"}]})

    def test_v2_child_kinds_are_an_ordered_subset(self):
        spec = {**thought_spec([]), "spec_version": 2}
        validate_spec({**spec, "allowed_child_kinds": ["acquire"]})
        for kinds in (["acquire", "thought"], ["research"], ["acquire", "acquire"]):
            with self.subTest(kinds=kinds), self.assertRaises(SliceSpecError):
                validate_spec({**spec, "allowed_child_kinds": kinds})
