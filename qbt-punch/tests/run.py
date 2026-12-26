"""整套离线测试的入口：`py -m tests.run` 或 `py tests/run.py`。

只依赖标准库（本机未安装 pytest，且按约定不安装依赖），因此用 unittest。
按层分组输出单元 / 离线集成 / 替身集成三层结果；虚拟 NAT 与真实公网两层未实现，见 README。
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

LAYERS = [
    ("单元（wire format / 一致性判定 / 校验）", [
        "tests.test_stun.WireFormatTests",
        "tests.test_stun.ConsistencyTests",
        "tests.test_override.CapabilityTests",
        "tests.test_stun.LoopbackProbeTests.test_duplicate_spelling_is_deduplicated",
    ]),
    ("离线集成（回环 TCP socket / 回环 HTTP / 子进程 CLI）", [
        "tests.test_stun.LoopbackProbeTests",
        "tests.test_webapi.UrlAndSessionTests",
        "tests.test_webapi.LoginAndStatusTests",
        "tests.test_override.ApplyRestoreTests",
        "tests.test_override.UserEditProtectionTests",
        "tests.test_override.PersistenceTests",
        "tests.test_manager.GateTests",
        "tests.test_manager.MaintainerFlowTests",
        "tests.test_manager.PreconditionTests",
        "tests.test_manager.RunLoopTests",
        "tests.test_cli.CliProbeTests",
        "tests.test_cli.CliCheckRestoreTests",
    ]),
    ("替身集成（STUN->验证->Web API->Tracker->BT 握手，非真实 qBittorrent/NAT）", [
        "tests.test_e2e.StandInEndToEndTests",
    ]),
]


def run_layer(name: str, ids: list[str]) -> "tuple[int, int, int]":
    loader = unittest.TestLoader()
    suite = unittest.TestSuite(loader.loadTestsFromNames(ids))
    print(f"\n=== {name} ({suite.countTestCases()} tests) ===", flush=True)
    result = unittest.TextTestRunner(verbosity=1, stream=sys.stdout).run(suite)
    ok = result.testsRun - len(result.failures) - len(result.errors) - len(result.skipped)
    return ok, len(result.failures) + len(result.errors), len(result.skipped)


def main() -> int:
    started = time.monotonic()
    totals = [0, 0, 0]
    summary: list[tuple[str, int, int, int]] = []
    for name, ids in LAYERS:
        ok, bad, skipped = run_layer(name, ids)
        totals = [totals[0] + ok, totals[1] + bad, totals[2] + skipped]
        summary.append((name, ok, bad, skipped))
        print(f"--- {name}: {ok} passed, {bad} failed, {skipped} skipped", flush=True)

    print("\n=== 各层汇总 ===")
    for name, ok, bad, skipped in summary:
        print(f"  {name}: {ok} 通过, {bad} 失败, {skipped} 跳过")
    print(f"总计: {totals[0]} passed, {totals[1]} failed, {totals[2]} skipped "
          f"in {time.monotonic() - started:.1f}s")
    print("未实现/未验证: 虚拟 NAT 层、真实公网层（见 README 的测试章节）")
    return 0 if totals[1] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
