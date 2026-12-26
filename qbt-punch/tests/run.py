"""整套离线测试的入口：`py -m tests.run` 或 `py tests/run.py`。

只依赖标准库（本机未安装 pytest，且按约定不安装依赖），因此用 unittest。
使用与 CI 相同的发现规则，按单元、离线集成、替身集成分组。其他环境单独验收。
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

def discover_layers() -> dict[str, unittest.TestSuite]:
    layers = {name: unittest.TestSuite() for name in ('单元', '离线集成', '替身集成')}

    def collect(suite):
        for case in suite:
            if isinstance(case, unittest.TestSuite):
                collect(case)
                continue
            if case.id().startswith('tests.test_e2e.'):
                layer = '替身集成'
            elif case.id().startswith(('tests.test_stun.WireFormatTests.', 'tests.test_stun.ConsistencyTests.',
                                       'tests.test_override.CapabilityTests.')):
                layer = '单元'
            else:
                layer = '离线集成'
            layers[layer].addTest(case)

    collect(unittest.TestLoader().discover(str(ROOT / 'tests'), top_level_dir=str(ROOT)))
    return layers


def run_layer(name: str, suite: unittest.TestSuite) -> tuple[int, int, int]:
    print(f"\n=== {name} ({suite.countTestCases()} tests) ===", flush=True)
    result = unittest.TextTestRunner(verbosity=1, stream=sys.stdout).run(suite)
    ok = result.testsRun - len(result.failures) - len(result.errors) - len(result.skipped)
    return ok, len(result.failures) + len(result.errors), len(result.skipped)


def main() -> int:
    started = time.monotonic()
    totals = [0, 0, 0]
    summary: list[tuple[str, int, int, int]] = []
    for name, suite in discover_layers().items():
        ok, bad, skipped = run_layer(name, suite)
        totals = [totals[0] + ok, totals[1] + bad, totals[2] + skipped]
        summary.append((name, ok, bad, skipped))
        print(f"--- {name}: {ok} passed, {bad} failed, {skipped} skipped", flush=True)

    print("\n=== 各层汇总 ===")
    for name, ok, bad, skipped in summary:
        print(f"  {name}: {ok} 通过, {bad} 失败, {skipped} 跳过")
    print(f"总计: {totals[0]} passed, {totals[1]} failed, {totals[2]} skipped "
          f"in {time.monotonic() - started:.1f}s")
    print("本次不含虚拟 NAT、隔离真实客户端及公网测试。")
    return 0 if totals[1] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
