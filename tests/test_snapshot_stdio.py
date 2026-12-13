# 상주 stdio snapshot 프로토콜, 요청 격리, 종료와 단발 fallback 시험
"""F-prototype tests for ``cswap snapshot --stdio``.

All provider work is faked; no real account, Keychain, network or ``agy``
process is touched. The client tests use a small fake CLI script so the
pipe/EOF/restore-wait behavior can be checked without the product app.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from io import StringIO
from pathlib import Path

import pytest

from claude_swap import snapshot as snap
from claude_swap import snapshot_stdio
from claude_swap.cli import main as cli_main

_ROOT = Path(__file__).resolve().parents[1]


def _load_client_module():
    path = _ROOT / "experiments" / "energy_client.py"
    spec = importlib.util.spec_from_file_location("energy_client", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _request(request_id: str, providers: list[str]) -> str:
    return (
        json.dumps({"version": 1, "id": request_id, "providers": providers})
        + "\n"
    )


def _lines(output: StringIO) -> list[dict]:
    return [json.loads(line) for line in output.getvalue().splitlines()]


def test_serve_without_requests_never_calls_snapshot():
    called: list[list[str]] = []

    code = snapshot_stdio.serve(
        StringIO(""), StringIO(), snapshot_fn=lambda names: called.append(names)
    )

    assert code == 0
    assert called == []


def test_serve_echoes_id_and_keeps_request_order():
    calls: list[list[str]] = []

    def fake(names: list[str]) -> dict:
        calls.append(names)
        return {"version": 1, "results": {name: {"ok": True} for name in names}}

    stdin = StringIO(
        _request("a", ["chatgpt", "claude"]) + _request("b", ["antigravity"])
    )
    stdout = StringIO()

    assert snapshot_stdio.serve(stdin, stdout, snapshot_fn=fake) == 0

    payloads = _lines(stdout)
    assert [item["id"] for item in payloads] == ["a", "b"]
    assert payloads[0]["results"] == {"chatgpt": {"ok": True}, "claude": {"ok": True}}
    assert payloads[1]["results"] == {"antigravity": {"ok": True}}
    assert calls == [["chatgpt", "claude"], ["antigravity"]]


def test_serve_handles_one_request_at_a_time():
    active = 0
    maximum = 0

    def fake(names: list[str]) -> dict:
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        time.sleep(0.01)
        active -= 1
        return {"version": 1, "results": {name: {"ok": True} for name in names}}

    stdin = StringIO(_request("1", ["claude"]) + _request("2", ["claude"]))
    snapshot_stdio.serve(stdin, StringIO(), snapshot_fn=fake)

    assert maximum == 1


@pytest.mark.parametrize(
    "line",
    [
        "{not json\n",
        "[]\n",
        json.dumps({"version": 2, "id": "x", "providers": ["claude"]}) + "\n",
        json.dumps({"version": 1, "id": [], "providers": ["claude"]}) + "\n",
        json.dumps({"version": 1, "id": "x", "providers": []}) + "\n",
        "\n",
    ],
)
def test_serve_rejects_bad_lines_with_one_fixed_error(line):
    stdout = StringIO()

    assert snapshot_stdio.serve(StringIO(line), stdout) == 1

    payloads = _lines(stdout)
    assert len(payloads) == 1
    assert payloads[0]["error"] == {
        "code": "protocol",
        "message": "Invalid snapshot request",
    }
    assert "not json" not in stdout.getvalue()


def test_serve_rejects_unknown_provider_without_echoing_it():
    stdout = StringIO()
    line = _request("bad", ["claude", "secret-provider"])

    assert snapshot_stdio.serve(StringIO(line), stdout) == 1

    payload = _lines(stdout)[0]
    assert payload["id"] == "bad"
    assert payload["error"]["code"] == "protocol"
    assert "secret-provider" not in stdout.getvalue()


def test_serve_eof_after_response_is_clean_exit():
    stdout = StringIO()
    fake = lambda names: {"version": 1, "results": {name: {"ok": True} for name in names}}

    assert snapshot_stdio.serve(StringIO(_request("x", ["claude"])), stdout, snapshot_fn=fake) == 0
    assert len(_lines(stdout)) == 1


def test_each_request_builds_a_fresh_switcher(monkeypatch):
    instances: list[object] = []

    class SwitcherSpy:
        def __init__(self) -> None:
            self._keychain_usable_cache = None
            instances.append(self)

        def list_accounts(self, *, json_output: bool = False) -> dict:
            assert json_output is True
            return {
                "activeAccountNumber": 1,
                "accounts": [{"number": 1, "email": "bench@example.invalid"}],
            }

    monkeypatch.setattr(snap, "ClaudeAccountSwitcher", SwitcherSpy)
    monkeypatch.setattr(snap, "_chatgpt", lambda: {"ok": True, "data": {"limits": []}})
    monkeypatch.setattr(
        snap, "_antigravity", lambda: {"ok": True, "data": {"accounts": []}}
    )

    stdin = StringIO(
        "".join(_request(str(index), ["claude"]) for index in range(3))
    )
    stdout = StringIO()
    assert snapshot_stdio.serve(stdin, stdout) == 0

    assert len(instances) == 3
    assert len({id(item) for item in instances}) == 3
    assert all(item._keychain_usable_cache is None for item in instances)
    assert len(_lines(stdout)) == 3


def test_hundred_requests_see_external_changes_and_isolated_failures(monkeypatch):
    state = {"accounts": [], "chatgpt": 0}
    secret = "raw stderr token=secret-path"

    def fake_claude() -> dict:
        state["accounts"].append(f"u{len(state['accounts']) + 1}@example.invalid")
        if len(state["accounts"]) == 50:
            raise RuntimeError(secret)
        return {
            "ok": True,
            "data": {"accounts": [{"email": email} for email in state["accounts"]]},
        }

    def fake_chatgpt() -> dict:
        state["chatgpt"] += 1
        if state["chatgpt"] % 10 == 0:
            raise TimeoutError(secret)
        return {"ok": True, "data": {"limits": [{"name": "5h"}]}}

    monkeypatch.setattr(snap, "_claude", fake_claude)
    monkeypatch.setattr(snap, "_chatgpt", fake_chatgpt)
    monkeypatch.setattr(
        snap,
        "_antigravity",
        lambda: {"ok": True, "data": {"accounts": [{"email": "agy@example.invalid"}]}},
    )

    stdin = StringIO(
        "".join(
            _request(str(index), ["claude", "chatgpt", "antigravity"])
            for index in range(100)
        )
    )
    stdout = StringIO()
    assert snapshot_stdio.serve(stdin, stdout) == 0

    payloads = _lines(stdout)
    assert len(payloads) == 100
    assert [item["id"] for item in payloads] == [str(index) for index in range(100)]
    assert all(list(item["results"]) == ["claude", "chatgpt", "antigravity"] for item in payloads)

    # External changes are visible on the next request, never from a cached list.
    assert payloads[0]["results"]["claude"]["data"]["accounts"][-1]["email"] == (
        "u1@example.invalid"
    )
    assert payloads[-1]["results"]["claude"]["data"]["accounts"][-1]["email"] == (
        "u100@example.invalid"
    )
    assert payloads[48]["results"]["claude"]["ok"] is True
    assert payloads[49]["results"]["claude"] == {
        "ok": False,
        "error": {"code": "unavailable", "message": "Usage unavailable"},
    }

    # Every tenth ChatGPT request fails alone; the other providers stay healthy.
    assert all(
        payloads[index]["results"]["chatgpt"]["ok"] is False
        for index in range(9, 100, 10)
    )
    assert all(
        payloads[index]["results"]["chatgpt"]["ok"] is True
        for index in range(100)
        if index % 10 != 9
    )
    assert secret not in stdout.getvalue()


def test_cli_snapshot_stdio_uses_the_shared_handler(monkeypatch):
    monkeypatch.setattr(
        snap, "_chatgpt", lambda: {"ok": True, "data": {"provider": "chatgpt"}}
    )
    request = StringIO(_request("cli-1", ["chatgpt"]))
    output = StringIO()
    monkeypatch.setattr(sys, "argv", ["cswap", "snapshot", "--stdio"])
    monkeypatch.setattr(sys, "stdin", request)
    monkeypatch.setattr(sys, "stdout", output)

    with pytest.raises(SystemExit) as exc:
        cli_main()

    assert exc.value.code == 0
    payload = json.loads(output.getvalue())
    assert payload["id"] == "cli-1"
    assert payload["results"]["chatgpt"]["data"]["provider"] == "chatgpt"


@pytest.mark.parametrize("failure", ["mismatch", "broken", "protocol"])
def test_client_falls_back_to_one_shot_after_resident_failure(
    tmp_path, monkeypatch, failure
):
    client_module = _load_client_module()
    script = _fake_cli(tmp_path)
    monkeypatch.setenv("FAKE_FAILURE", failure)
    client = client_module.SnapshotClient(command=[sys.executable, str(script)])

    with pytest.raises(client_module.SnapshotClientError):
        client.request(["claude"])

    assert client.stats.errors == 1
    assert client.stats.starts == 1
    assert client._fallback_next is True

    response = client.request(["claude"])

    assert response["results"]["claude"]["data"]["mode"] == "one-shot"
    assert client.stats.fallbacks == 1
    assert client.request(["claude"])["results"]["claude"]["data"]["mode"] == "one-shot"
    assert client.stats.starts == 1  # the failed resident child was not restarted
    client.shutdown()
    assert client._process is None


def test_client_shutdown_closes_pipe_and_waits_for_finished_work(tmp_path, monkeypatch):
    client_module = _load_client_module()
    script = _fake_cli(tmp_path)
    marker = tmp_path / "closed"
    monkeypatch.setenv("FAKE_MARKER", str(marker))
    client = client_module.SnapshotClient(command=[sys.executable, str(script)])

    response = client.request(["claude"])
    assert response["results"]["claude"]["ok"] is True

    started = time.monotonic()
    client.shutdown()
    elapsed = time.monotonic() - started

    assert elapsed >= 0.15  # the fake child finishes its post-EOF work
    assert marker.read_text(encoding="utf-8") == "closed"
    assert client._process is None


def test_client_reconfigure_stops_the_old_child(tmp_path, monkeypatch):
    client_module = _load_client_module()
    script = _fake_cli(tmp_path)
    client = client_module.SnapshotClient(command=[sys.executable, str(script)])
    client.request(["claude"])

    client.reconfigure([sys.executable, str(script), "--other"])

    assert client._process is None
    assert client.command[-1] == "--other"


def _fake_cli(tmp_path: Path) -> Path:
    script = tmp_path / "fake_cswap.py"
    script.write_text(
        """\
import json
import os
import sys
import time

args = sys.argv[1:]
if "--stdio" in args:
    for line in sys.stdin:
        request = json.loads(line)
        failure = os.environ.get("FAKE_FAILURE")
        if failure == "broken":
            print("not json", flush=True)
            continue
        if failure == "protocol":
            response = {
                "version": 1,
                "id": request["id"],
                "error": {"code": "protocol", "message": "bad"},
            }
        elif failure == "mismatch":
            response = {"version": 1, "id": "wrong", "results": {}}
        else:
            response = {
                "version": 1,
                "id": request["id"],
                "results": {"claude": {"ok": True, "data": {}}},
            }
        print(json.dumps(response), flush=True)
    if os.environ.get("FAKE_MARKER"):
        time.sleep(0.2)
        with open(os.environ["FAKE_MARKER"], "w", encoding="utf-8") as handle:
            handle.write("closed")
else:
    print(json.dumps({
        "version": 1,
        "results": {"claude": {"ok": True, "data": {"mode": "one-shot"}}},
    }))
""",
        encoding="utf-8",
    )
    return script
