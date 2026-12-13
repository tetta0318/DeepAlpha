"""A new source of a review is an original: an answer may cite it alone, directly or through a branch (7B-04)."""

import os
import re
import sys
from pathlib import Path
from unittest.mock import patch

from deepalpha.workflow import request_review, run_continuous, run_task, submit_task

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE
from support.auto import Responder, multi_script
from support.fleet import Fleet


class ReviewEvidenceTests(Fleet):
    def _cycle(self, task, respond):
        responder = Responder(self.at(task), respond, "", follow=True)
        with patch.dict(os.environ, {"LOCK_TASK": task, "LOCK_CYCLE": "auto"}):
            return run_continuous(self.data, task, config=self.case.config, project_id="test", command=FAKE,
                                  poll_seconds=0.5, sleep=responder)

    def test_7b04_the_review_source_alone_supports_the_report(self):
        for through_branch in (False, True):
            with self.subTest(through_branch=through_branch):
                task, plain = self.create(repeat="continuous"), multi_script()
                self.assertEqual(self._cycle(task, plain)["status"], "waiting_review")
                source = self.case.root / "配置[新].md"
                source.write_text("必要人数は2名")
                request_review(self.data, task, source)

                def respond(state, node, material):
                    root = node["node_id"] == state["tree"]["root_node_id"]
                    if through_branch and root and node["round"] == 2:
                        return "spawn", [("thought", "枝", 3)], "", None  # brief, attachment, handoff, source
                    if not through_branch and root and node["round"] == 3:
                        return "answer", (), "", "結論: 2名", 3, []
                    return plain(state, node, material)

                self.assertEqual(self._cycle(task, respond)["status"], "waiting_review")
                report = (self.directory(task) / "cycles/2/report.md").read_text()
                evidence = report.split("## 根拠")[1].split("\n## ")[0]
                link = re.search(r"\[見直しの新資料: 配置\\\[新\\\]\.md\]\((\S+)\)", evidence)[1]
                self.assertIn("必要人数は2名", (self.directory(task) / "cycles/2" / link).read_text())
                self.assertNotIn("attachments/", evidence)
                self.assertEqual(self.read(task, "ops.json")["last_closed_cycle"], 2)

    def test_7a02_a_manual_root_is_refused_with_its_reason(self):
        for repeat in ("once", "2", "continuous"):
            with self.subTest(repeat=repeat):
                task = self.create(repeat=repeat)
                submit_task(self.data, task, config=self.case.config, project_id="test", command=FAKE, kind="thought")
                with self.assertRaises(Exception) as caught:
                    run_task(self.data, task, config=self.case.config, project_id="test", command=FAKE)
                self.assertEqual(getattr(caught.exception, "code", None), "root_purpose_conflict", repr(caught.exception))
                self.assertEqual(len(self.keys(task)), 1)
