# 단발과 상주 snapshot의 에너지 지표를 격리된 가짜 제공자로 비교하는 벤치마크
"""Compare one-shot and resident ``cswap snapshot`` without touching real data.

The parent process never imports ``claude_swap`` and gives every child a
throw-away ``HOME``/``XDG_DATA_HOME``/``CLAUDE_CONFIG_DIR``. A child replaces
only the three low-level provider functions (``snapshot._claude``,
``_chatgpt``, ``_antigravity``) with fakes, then calls the real CLI entry point
so both modes exercise the same argument parser, snapshot handler and stdio
loop. One run reports 100 requests per set for 1 and 3 saved accounts.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
_MODES = ("one-shot", "stdio")
_MARKER = "__BENCH_CHILD__ "


def _bench_env(root: Path) -> dict[str, str]:
    """Environment that makes the real paths resolve inside ``root`` only."""
    home = root / "home"
    config = root / "claude"
    data = root / "data"
    for directory in (home, config, data):
        directory.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "CLAUDE_CONFIG_DIR": str(config),
            "CLAUDE_SECURESTORAGE_CONFIG_DIR": str(config),
            "XDG_DATA_HOME": str(data),
            "PYTHONPATH": (
                f"{_SRC}{os.pathsep}{env['PYTHONPATH']}"
                if env.get("PYTHONPATH")
                else str(_SRC)
            ),
        }
    )
    env.pop("CLAUDE_SWAP_DEBUG", None)
    return env


def _fake_snapshot_module(account_count: int, start_index: int = 0) -> dict[str, Any]:
    """Install fake provider functions and return mutable request state."""
    from claude_swap import snapshot as snap

    state = {"request": start_index}

    def fake_claude() -> dict[str, Any]:
        state["request"] += 1
        index = state["request"]
        if index % 10 == 0:
            raise TimeoutError("mock claude timeout")
        return {
            "ok": True,
            "data": {
                "activeAccountNumber": 1,
                "accounts": [
                    {
                        "number": number,
                        "email": f"bench{number}@example.invalid",
                        "active": number == 1,
                    }
                    for number in range(1, account_count + 1)
                ],
            },
        }

    def fake_chatgpt() -> dict[str, Any]:
        return {
            "ok": True,
            "data": {
                "plan": "bench",
                "limits": [{"name": "5h", "remaining_percent": 50.0}],
            },
        }

    def fake_antigravity() -> dict[str, Any]:
        return {
            "ok": True,
            "data": {
                "accounts": [
                    {
                        "email": f"bench{number}@example.invalid",
                        "active": number == 1,
                        "saved": True,
                    }
                    for number in range(1, account_count + 1)
                ]
            },
        }

    snap._claude = fake_claude
    snap._chatgpt = fake_chatgpt
    snap._antigravity = fake_antigravity
    return state


def _report_child(errors: int = 0) -> None:
    import resource

    usage = resource.getrusage(resource.RUSAGE_SELF)
    rss = usage.ru_maxrss
    if sys.platform == "darwin":
        rss /= 1024.0
    print(
        _MARKER
        + json.dumps(
            {
                "cpu": usage.ru_utime + usage.ru_stime,
                "rss_kb": rss,
                "errors": errors,
            }
        ),
        file=sys.stderr,
    )


def _child_main(args: argparse.Namespace) -> int:
    sys.path.insert(0, str(_SRC))
    from claude_swap.cli import main as cli_main

    _fake_snapshot_module(int(args.accounts), args.index)
    if args.child == "one-shot":
        sys.argv = [
            "cswap",
            "snapshot",
            "--providers",
            "claude,chatgpt,antigravity",
            "--json",
        ]
        try:
            cli_main()
        except SystemExit as exc:
            _report_child()
            return int(exc.code or 0)
        _report_child()
        return 0

    sys.argv = ["cswap", "snapshot", "--stdio"]
    try:
        cli_main()
    except SystemExit as exc:
        _report_child()
        return int(exc.code or 0)
    _report_child()
    return 0


def _child_meta(stderr: str) -> dict[str, float]:
    for line in reversed(stderr.splitlines()):
        if line.startswith(_MARKER):
            try:
                payload = json.loads(line[len(_MARKER) :])
            except json.JSONDecodeError:
                break
            if isinstance(payload, dict):
                return {
                    "cpu": float(payload.get("cpu", 0.0)),
                    "rss_kb": float(payload.get("rss_kb", 0.0)),
                    "errors": float(payload.get("errors", 0.0)),
                }
    return {"cpu": 0.0, "rss_kb": 0.0, "errors": 1.0}


def _count_errors(payload: Any) -> int:
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), dict):
        return 1
    return sum(
        1 for item in payload["results"].values() if not item.get("ok", False)
    )


def _request_line(index: int) -> str:
    return (
        json.dumps(
            {
                "version": 1,
                "id": f"bench-{index}",
                "providers": ["claude", "chatgpt", "antigravity"],
            }
        )
        + "\n"
    )


def _run_set(
    accounts: int, mode: str, set_number: int, requests: int
) -> dict[str, Any]:
    child = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--child",
        mode,
        "--accounts",
        str(accounts),
    ]
    with tempfile.TemporaryDirectory(prefix="cswap-energy-") as temp:
        env = _bench_env(Path(temp))
        started = time.monotonic()
        cpu = 0.0
        rss_kb = 0.0
        errors = 0

        if mode == "one-shot":
            starts = requests
            for index in range(requests):
                completed = subprocess.run(
                    [*child, "--index", str(index)],
                    capture_output=True,
                    text=True,
                    env=env,
                )
                meta = _child_meta(completed.stderr)
                cpu += meta["cpu"]
                rss_kb = max(rss_kb, meta["rss_kb"])
                errors += _count_errors(_safe_json(completed.stdout))
        else:
            starts = 1
            process = subprocess.Popen(
                [*child, "--index", "0"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=env,
            )
            assert process.stdin is not None and process.stdout is not None
            for index in range(requests):
                process.stdin.write(_request_line(index))
                process.stdin.flush()
                line = process.stdout.readline()
                if not line:
                    errors += 1
                    break
                errors += _count_errors(_safe_json(line))
            process.stdin.close()
            process.wait()
            stderr = process.stderr.read() if process.stderr is not None else ""
            meta = _child_meta(stderr)
            cpu = meta["cpu"]
            rss_kb = meta["rss_kb"]

        wall = time.monotonic() - started

    return {
        "accounts": accounts,
        "mode": mode,
        "set": set_number,
        "requests": requests,
        "cpu_s": cpu,
        "wall_s": wall,
        "rss_mb": rss_kb / 1024.0,
        "errors": errors,
        "starts": starts,
    }


def _safe_json(text: str) -> Any:
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None


def _print_rows(rows: list[dict[str, Any]]) -> None:
    print(
        f"{'accounts':>8} {'mode':>8} {'set':>3} {'req':>5} "
        f"{'cpu_s':>9} {'wall_s':>9} {'rss_mb':>8} {'errors':>6} {'starts':>6}"
    )
    for row in rows:
        print(
            f"{row['accounts']:>8} {row['mode']:>8} {row['set']:>3} "
            f"{row['requests']:>5} {row['cpu_s']:>9.4f} "
            f"{row['wall_s']:>9.4f} {row['rss_mb']:>8.2f} "
            f"{row['errors']:>6} {row['starts']:>6}"
        )

    print("\nmedian per (accounts, mode):")
    groups: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault((row["accounts"], row["mode"]), []).append(row)
    for (accounts, mode), group in groups.items():
        print(
            f"{accounts:>8} {mode:>8}     "
            f"cpu={statistics.median(r['cpu_s'] for r in group):.4f} "
            f"wall={statistics.median(r['wall_s'] for r in group):.4f} "
            f"rss={statistics.median(r['rss_mb'] for r in group):.2f} "
            f"errors={int(statistics.median(r['errors'] for r in group))}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--child", choices=_MODES, help=argparse.SUPPRESS)
    parser.add_argument("--accounts", default="1,3", help="Comma-separated counts")
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--sets", type=int, default=3)
    parser.add_argument("--index", type=int, default=0, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.child is not None:
        return _child_main(args)

    rows = [
        _run_set(accounts, mode, set_number, args.requests)
        for accounts in (int(value) for value in args.accounts.split(","))
        for mode in _MODES
        for set_number in range(1, args.sets + 1)
    ]
    _print_rows(rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
