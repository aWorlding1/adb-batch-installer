#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地 CI 预检（v6 M3）：在 Linux 本地跑 CI 同款步骤，push 前先验一遍。

跑的步骤（与 .github/workflows/ci.yml 的 ubuntu-latest 格一一对应）：
    1. pytest 全套：tests/ + adbinstall/qt_app/test_smoke.py
       （有 xvfb-run 时整套用 xvfb-run 包一层，因为 Tk 冒烟要建真实窗口；
        没有 xvfb-run 时只用 QT_QPA_PLATFORM=offscreen，Tk 窗口测试会跳过）
    2. python scripts/bump_version.py --check（版本号三处一致）
    3. 模块齐全断言：import adbinstall.core.bundle, adbinstall.core.wifi_reconnect
    4. pyinstaller adb_installer.spec 打包
    5. README 拷到 dist/adb-installer/ 根目录 + 建空 platform-tools/ 占位
       （与 CI 工作流里的 "Copy README into packaged build" 步骤相同）
    6. 产物冒烟：dist/adb-installer/adb-installer --help（退出码须为 0）
       + 无参数 offscreen 启动 15 秒不闪退（timeout 杀掉返回 124 即通过）
    7. 断言 dist/adb-installer/README.md 存在

用法（仓库根目录，Python 3.12，装好 requirements.txt + pytest +
pyinstaller + PySide6 的环境，例如 ~/workspace/.venv-v4）：
    python scripts/ci-local.py

每一步都跑完再汇总：某一步红了不中断后面的步骤，退出码为失败的
步数（0 = 全绿）。GitHub 上跑绿之前，本地跑绿不算“CI 已验证”
（见 README“持续集成”一节）。
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist" / "adb-installer"
BINARY = DIST / "adb-installer"


def run_step(name, cmd, env_extra=None, timeout=None):
    """跑一步，打印命令与结果，返回 True/False（不抛异常）。"""
    print(f"\n=== {name} ===", flush=True)
    print(f"$ {' '.join(str(c) for c in cmd)}", flush=True)
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    if env_extra:
        env.update(env_extra)
    try:
        proc = subprocess.run(
            [str(c) for c in cmd],
            cwd=ROOT,
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        print(f"[FAIL] {name}：超时（>{timeout} 秒）", flush=True)
        return False
    except FileNotFoundError as exc:
        print(f"[FAIL] {name}：命令找不到：{exc}", flush=True)
        return False
    ok = proc.returncode == 0
    print(f"[{'PASS' if ok else 'FAIL'}] {name}（退出码 {proc.returncode}）", flush=True)
    return ok


def main() -> int:
    results = []

    # 1. pytest 全套（tests/ + Qt 冒烟）。
    pytest_cmd = [sys.executable, "-m", "pytest", "tests/",
                  "adbinstall/qt_app/test_smoke.py", "-q"]
    if shutil.which("xvfb-run"):
        pytest_cmd = ["xvfb-run", "-a"] + pytest_cmd
    else:
        print("提示：本机没有 xvfb-run，Tk 窗口测试会跳过（CI 的 Linux 格有 xvfb，会真跑）。")
    results.append(("pytest 全套（含 Qt 冒烟）", run_step("pytest 全套", pytest_cmd)))

    # 2. 版本号三处一致。
    results.append(("bump_version.py --check",
                    run_step("版本号校验", [sys.executable, "scripts/bump_version.py", "--check"])))

    # 3. G-6 模块齐全断言（打包环境里能 import）。
    results.append(("模块齐全断言",
                    run_step("模块齐全断言",
                             [sys.executable, "-c",
                              "import adbinstall.core.bundle, adbinstall.core.wifi_reconnect"])))

    # 4. PyInstaller 打包。
    results.append(("PyInstaller 打包",
                    run_step("PyInstaller 打包", [sys.executable, "-m", "PyInstaller",
                                                  "adb_installer.spec"])))

    # 5. README 拷产物根目录 + 空 platform-tools/ 占位（与 CI 工作流同款）。
    print("\n=== README 拷产物根目录 ===", flush=True)
    readme_ok = False
    if BINARY.exists():
        (DIST / "platform-tools").mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "README.md", DIST / "README.md")
        readme_ok = (DIST / "README.md").exists()
        print(f"[{'PASS' if readme_ok else 'FAIL'}] dist/adb-installer/README.md "
              f"{'已存在' if readme_ok else '不存在'}", flush=True)
    else:
        print("[FAIL] 打包产物不存在，跳过拷 README（打包那步已红）", flush=True)
    results.append(("README 拷产物根目录", readme_ok))

    # 6. 产物冒烟：--help 退出码 0 + offscreen 启动 15 秒不闪退。
    help_ok = False
    boot_ok = False
    if BINARY.exists():
        help_ok = run_step("产物 --help", [str(BINARY), "--help"])
        print("\n=== 产物 offscreen 启动 15 秒 ===", flush=True)
        print("$ QT_QPA_PLATFORM=offscreen timeout 15 ./dist/adb-installer/adb-installer", flush=True)
        env = dict(os.environ)
        env["QT_QPA_PLATFORM"] = "offscreen"
        proc = subprocess.run(
            ["timeout", "15", str(BINARY)],
            cwd=ROOT,
            env=env,
        )
        # timeout 15 秒后杀掉进程返回 124，124 即通过；
        # 其它退出码（崩溃/缺模块）即失败。
        boot_ok = proc.returncode == 124
        print(f"[{'PASS' if boot_ok else 'FAIL'}] offscreen 启动 15 秒"
              f"（退出码 {proc.returncode}，124 即通过）", flush=True)
    else:
        print("[FAIL] 打包产物不存在，跳过产物冒烟", flush=True)
    results.append(("产物 --help", help_ok))
    results.append(("产物 offscreen 启动 15 秒", boot_ok))

    # 汇总。
    print("\n================ 本地 CI 预检汇总 ================", flush=True)
    failed = 0
    for name, ok in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}", flush=True)
        failed += 0 if ok else 1
    if failed:
        print(f"结果：{failed} 步失败，{len(results) - failed}/{len(results)} 步通过。"
              "修好再 push；GitHub Actions 页上的结果才是 CI 的正式结果。", flush=True)
    else:
        print(f"结果：全绿（{len(results)}/{len(results)} 步）。"
              "注意：本地跑绿不算 CI 已验证，GitHub 上两格变绿才算。", flush=True)
    return failed


if __name__ == "__main__":
    raise SystemExit(main())
