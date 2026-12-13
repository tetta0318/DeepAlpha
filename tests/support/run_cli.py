"""Run the actual CLI with optional test-only UUIDs and stops at durable checkpoints."""

from datetime import datetime
import json
import os
import sys
from unittest.mock import patch
from uuid import UUID

from deepalpha.cli import main
from deepalpha.workflow import advance

save = advance.save_state
stop = os.environ["STOP_AFTER"]


def checkpoint(directory, state):
    save(directory, state)
    if stop == "applied" and state["applied_decisions"]:
        os._exit(91)
    if stop == "prepared" and any(s["status"] == "prepared" for s in state["slices"]):
        os._exit(92)


if __name__ == "__main__":
    advance.save_state = checkpoint
    if os.environ.get("TEST_NOW"):  # the only clock switch, read here and never by production code
        import deepalpha.cli.review as cli_review
        fixed = datetime.fromisoformat(os.environ["TEST_NOW"].replace("Z", "+00:00"))
        cli_review.utc_now = lambda: fixed
    if os.environ.get("TEST_PROBE_STOP"):  # stop the process before or after the source probe is saved
        import deepalpha.workflow.probe as probe
        real_save, when = probe.save_probe, os.environ["TEST_PROBE_STOP"]

        def stopping_save(directory, record):
            if when == "before_save":
                os._exit(93)
            real_save(directory, record)
            os._exit(94)
        probe.save_probe = stopping_save
    ids = iter(UUID(int=n, version=4) for n in json.loads(os.environ["TEST_IDS"]))
    if os.environ["TEST_IDS"] != "[]":
        with patch("deepalpha.workflow.advance.uuid4", side_effect=ids), \
                patch("deepalpha.workflow.thought.uuid4", side_effect=ids):
            sys.exit(main())
    sys.exit(main())
