"""测试总入口 - 一条命令跑完纯 Python 单元测试, 再对每个给定的 Blender 依次跑全部后台验证

运行方式 (仓库根目录):
    uv run python scripts/run_tests.py <Blender 可执行文件> [<另一个 Blender 可执行文件> ...]
选项:
    --skip-unit   跳过 pytest 单元测试, 仅跑 Blender 后台验证
输出:
    每个测试一行 [PASS] 或 [FAIL] 与耗时, 失败时列出具体失败判据与末尾日志
    只要有一项失败, 退出码即为 1
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests" / "blender"
# 后台运行的 Blender 集成验证脚本列表
BACKGROUND_TESTS = (
    "verify_ui_poll.py",
    "verify_bake.py",
    "verify_robustness.py",
    "verify_ue_vat3.py",
)
# 单个测试超时上限 (秒)
TIMEOUT = 600
# 遵循 AGENTS.md, 全部测试临时目录收口到 Temp/ 并按次创建唯一子目录, 避免 Windows 删后重建锁冲突
TEMP_ROOT = ROOT / "Temp"


def run(label, command, temp_dir, marker="ALL PASS"):
    """执行单条测试命令并判定是否通过 (要求退出码 0 且输出包含 marker)

    label 展示在日志中的测试项名称
    command 子进程命令参数列表
    temp_dir 本次运行专属的临时目录 Path
    marker 判定通过所需的输出标记字符串
    返回 通过为 True, 否则为 False
    """
    started = time.perf_counter()
    # 重定向临时环境变量到本次运行的 Temp 子目录, 避免临时文件散落系统盘或仓库根目录
    env = {**os.environ, "TMP": str(temp_dir), "TEMP": str(temp_dir), "TMPDIR": str(temp_dir)}
    try:
        done = subprocess.run(
            command,
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
            check=False,
        )
        output = done.stdout + done.stderr
        passed = done.returncode == 0 and marker in output
    except subprocess.TimeoutExpired:
        output, passed = f"timed out after {TIMEOUT} s", False

    elapsed = time.perf_counter() - started
    print(f"[{'PASS' if passed else 'FAIL'}] {label} ({elapsed:.1f} s)", flush=True)
    if not passed:
        failed = [line for line in output.splitlines() if line.startswith("[FAIL]")]
        for line in failed or output.splitlines()[-15:]:
            print(f"    {line}", flush=True)
    return passed


def blender_command(blender, script):
    """构造无头 Blender 测试命令行 (出厂配置, 脚本报错即以非零退出码终止)

    blender Blender 可执行文件路径
    script 目标测试脚本 Path
    返回 命令行参数列表
    """
    return [
        blender,
        "-b",
        "--factory-startup",
        "--python-exit-code",
        "1",
        "--python",
        str(script),
    ]


def main(argv):
    """解析命令行参数, 依次执行单元测试与 Blender 后台验证并返回退出码

    argv 命令行参数列表 (不含脚本名)
    返回 全部通过返回 0, 否则返回 1
    """
    flags = {arg for arg in argv if arg.startswith("--")}
    blenders = [arg for arg in argv if not arg.startswith("--")]
    if not blenders and "--skip-unit" in flags:
        print("nothing to run: pass a Blender executable or drop --skip-unit")
        return 1

    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    run_temp = Path(tempfile.mkdtemp(prefix="test_run_", dir=TEMP_ROOT))
    results = []
    try:
        if "--skip-unit" not in flags:
            results.append(
                run(
                    "unit tests",
                    [sys.executable, "-m", "pytest", "-q"],
                    run_temp,
                    marker=" passed",
                )
            )
        for blender in blenders:
            if not Path(blender).is_file():
                print(f"[FAIL] Blender not found: {blender}")
                results.append(False)
                continue
            name = Path(blender).parent.name
            for test in BACKGROUND_TESTS:
                results.append(
                    run(f"{name}: {test}", blender_command(blender, TESTS / test), run_temp)
                )
    finally:
        # 测试结束后及时清理临时目录
        shutil.rmtree(run_temp, ignore_errors=True)

    print(f"{sum(results)} of {len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
