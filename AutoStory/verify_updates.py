"""Run the focused offline regression suites in a disposable runtime."""
import argparse
import os
from pathlib import Path
import sys
import tempfile
import unittest


STANDALONE = (
    "search0921", "proxy_evidence", "ops1224", "ops_progress", "rogue_policy",
    "rogue_review", "sami_learning", "sami_network", "tactics_observer", "tactics_opening",
)
WITH_RESOURCES = (
    "retry_flow", "backlog", "proxy_fight0945", "rogue_supervisor", "sami_native", "sami_recovery",
)


def main():
    parser = argparse.ArgumentParser(description="离线验证推图、托管和肉鸽相关改动，不启动游戏")
    parser.add_argument("--resources-from", type=Path, metavar="AUTOSTORY",
                        help="含 data/catalogue.json 的 AutoStory 目录，上级应有 MAA 的 resource 目录")
    args = parser.parse_args()
    suites = STANDALONE
    if args.resources_from:
        source = args.resources_from.resolve()
        required = [source / "data/catalogue.json",
                    source.parent / "resource/Arknights-Tile-Pos/overview.json",
                    source.parent / "resource/tasks/Roguelike/Sami.json",
                    source.parent / "resource/battle_data.json"]
        for path in required:
            if not path.is_file():
                parser.error(f"缺少外部资源 {path}")
        suites += WITH_RESOURCES
    else:
        print("仅运行独立测试。以下模块需要关卡目录和 MAA 资源，未运行", "、".join(WITH_RESOURCES))

    tests = Path(__file__).resolve().parent / "tests"
    with tempfile.TemporaryDirectory(prefix="autostory-check-") as temp:
        root = Path(temp) / "AutoStory"
        root.mkdir()
        os.environ["AUTOSTORY_ROOT"] = str(root)
        from autostory import common
        if common.DATA != root / "runtime":
            raise RuntimeError("测试目录没有隔离，未启动测试")
        if args.resources_from:
            common.MAA = source.parent
            from autostory import campaign
            campaign.ROOT = source
        suite = unittest.TestSuite()
        for name in suites:
            part = unittest.TestLoader().discover(str(tests), pattern=f"test_{name}.py")
            if not part.countTestCases():
                raise RuntimeError(f"未找到测试模块 test_{name}")
            suite.addTests(part)
        result = unittest.TextTestRunner().run(suite)
        return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
