import json
import sys
from pathlib import Path

import pytest

from allowance_scheduler.codex import runtime
from allowance_scheduler.ops.cli import main as scheduler_main
from allowance_scheduler.ops.cli import probe
from allowance_scheduler.codex.appserver import AppServerClient
from support.in_memory_transport import InMemoryTransport
from allowance_scheduler.interfaces import FakeClock
from allowance_scheduler.codex.sanitize import redact_text
from datetime import datetime, timezone

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "codex"
T = 1_800_000_000


def load(name):
    return json.loads((FIX / f"{name}.json").read_text())["response"]


def test_sanitized_rate_limits_keeps_signal_and_drops_identifiers():
    resp = load("rate_limits_credits_present")
    resp["rateLimitsByLimitId"]["codex"]["limitName"] = "private name"
    text = json.dumps(probe.sanitize_rate_limits_response(resp, float(T)))
    assert "acct_SYNTHETIC" not in text and "12.50" not in text and "private name" not in text
    out = json.loads(text)
    assert out["account_id_present"] is True
    assert out["usage_precision_bp"] == 100
    multi = [b for b in out["buckets"] if b["source"] == "rateLimitsByLimitId"][0]
    assert multi["limit_id"] == "codex"
    assert {w["duration_mins"] for w in multi["windows"]} == {300, 10080}
    assert multi["windows"][0]["seconds_until_reset"] == 3600
    assert multi["credits"] == {"has_credits": True, "unlimited": False, "balance_present": True}
    assert out["ordinary_usage_allowed"] is True


def test_sanitized_ordinary_null_stays_null():
    out = probe.sanitize_rate_limits_response(load("rate_limits_ordinary_null"), float(T))
    assert out["ordinary_usage_allowed"] is None


def test_sanitized_account_has_no_email():
    text = json.dumps(probe.sanitize_account_response(load("account_chatgpt")))
    assert "example.com" not in text and "synthetic" not in text.lower()
    assert json.loads(text)["account_type"] == "chatgpt"
    assert len(json.loads(text)["identity_fingerprint_prefix"]) == 12
    assert probe.sanitize_account_response(load("account_apikey"))["account_type"] == "apiKey"


@pytest.mark.parametrize("raw", [
    "mail synthetic.user@example.com now",
    "path /Users/someone/project/file.txt",
    "Authorization: Bearer abcdef1234567890",
    "id 123e4567-e89b-12d3-a456-426614174000",
    "key sk-abcdefghijklmnop",
    "workspace_abcdef123456",
    "long " + "a" * 40,
])
def test_redact_text(raw):
    out = redact_text(raw)
    for secret in ("example.com", "/Users", "abcdef1234567890", "123e4567", "sk-abcdef", "workspace_abc", "a" * 40):
        assert secret not in out


def test_run_read_probe_with_fake_server_writes_only_sanitized_data():
    transport = InMemoryTransport()
    client = AppServerClient(transport)
    clock = FakeClock(datetime.fromtimestamp(T, tz=timezone.utc))
    responses = [("result", load("account_chatgpt")), ("result", load("rate_limits_multi_bucket")),
                 ("error", {"code": 429, "message": "rate limit for user@example.com", "data": {"httpStatus": 429}})]

    import threading

    def server():
        for i, (kind, payload) in enumerate(responses, start=1):
            sent = transport.wait_sent(i)
            clock.advance(1)
            transport.feed({"id": sent[i - 1]["id"], kind: payload})

    t = threading.Thread(target=server)
    t.start()
    try:
        evidence = probe.run_read_probe(client, count=2, interval=5, clock=clock, sleep=lambda s: clock.advance(s),
                                        timeout=2)
    finally:
        t.join(5)
        client.close()
    text = json.dumps(evidence)
    assert "example.com" not in text
    assert len(evidence["reads"]) == 2
    assert "result" in evidence["reads"][0] and evidence["reads"][0]["latency_seconds"] == 1
    assert evidence["reads"][1]["error"]["kind"] == "rate_limited"


def test_schema_digest_is_deterministic_and_content_sensitive(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "x.json").write_text("1")
    (tmp_path / "y.json").write_text("2")
    d1, n = runtime.schema_digest(tmp_path)
    assert n == 2 and runtime.schema_digest(tmp_path)[0] == d1
    (tmp_path / "y.json").write_text("3")
    assert runtime.schema_digest(tmp_path)[0] != d1


def test_cli_requires_explicit_command_and_out(capsys):
    for argv in (["read"], ["read", "--out", "x"], ["read", "--codex-command", "codex"], ["schema"]):
        assert scheduler_main(["probe", *argv]) == 2
    assert scheduler_main(["probe", "turn", "--codex-command", "codex", "--out", "x"]) == 2  # no turn subcommand


def test_cli_read_prints_plan_and_writes_evidence_with_fake_server(tmp_path, capsys):
    fake = tmp_path / "fake_codex.py"
    fake.write_text(
        "import sys, json\n"
        "for line in sys.stdin:\n"
        "    m = json.loads(line)\n"
        "    if 'id' not in m: continue\n"
        "    r = {'initialize': {'userAgent': 'x', 'codexHome': '/secret/home', 'platformFamily': 'unix', 'platformOs': 'macos'},\n"
        "         'account/read': {'account': {'type': 'chatgpt', 'email': 'a@example.com', 'planType': 'plus'}, 'requiresOpenaiAuth': True},\n"
        "         'account/rateLimits/read': {'rateLimits': {'limitId': 'codex', 'primary': {'usedPercent': 1, 'windowDurationMins': 300, 'resetsAt': 2000000000}}, 'rateLimitsByLimitId': None}}\n"
        "    print(json.dumps({'id': m['id'], 'result': r[m['method']]}), flush=True)\n")
    wrapper = tmp_path / "codex"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {fake}\n")
    wrapper.chmod(0o755)
    out = tmp_path / "out"
    rc = scheduler_main(["probe", "read", "--codex-command", str(wrapper), "--out", str(out), "--count", "2", "--interval", "0"])
    assert rc == 0
    printed = capsys.readouterr().out
    assert "starts no turn" in printed and "will start" in printed
    text = (out / "read-evidence.json").read_text()
    assert "example.com" not in text and "/secret/home" not in text
    assert len(json.loads(text)["reads"]) == 2
