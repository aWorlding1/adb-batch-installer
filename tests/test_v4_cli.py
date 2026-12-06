# -*- coding: utf-8 -*-
"""v4 M5：命令行/静默模式。

覆盖：
  ① 三种退出码都可复现（fake 引擎/monkeypatch，不依赖真机真 adb）；
  ② 危险操作（卸载/降级/卸载重装）在静默模式下 0 执行且有日志；
  ③ --list-presets 输出；
  ④ 无参数时不进 headless（测 main() 的参数解析分支，不实际开 GUI）；
  ⑤ CLI 能读到 GUI 存的预设（同一份 presets.json，核心 PresetStore）。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from adbinstall import __main__ as cli
from adbinstall.adb.client import AdbClient
from adbinstall.core.history import HistoryStore
from adbinstall.core.install_engine import InstallEngine
from adbinstall.core.presets import Preset, PresetApk, PresetDevice, PresetStore
from adbinstall.models import (
    ApkInfo, DeviceInfo, DeviceStatus, InstallStatus, RunSummary,
)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
@pytest.fixture()
def sdir(tmp_path: Path) -> Path:
    return tmp_path


@pytest.fixture()
def store(sdir: Path) -> PresetStore:
    return PresetStore(sdir / "presets.json")


@pytest.fixture()
def hist(sdir: Path) -> HistoryStore:
    return HistoryStore(sdir / "history.json")


def _dev(id_: str, remark: str = "") -> DeviceInfo:
    return DeviceInfo(id=id_, model="Pixel 8", remark=remark,
                      status=DeviceStatus.ONLINE, is_online=True,
                      is_selected=True)


def _apk_file(sdir: Path, name: str) -> Path:
    p = sdir / name
    p.write_bytes(b"fake-apk")
    return p


def _preset(sdir: Path, name: str = "门店标配", options=None,
            devices=(("emulator-5554", ""),), apks=(("com.example.app1", 42),),
            mode: str = "mixed") -> Preset:
    devs = [PresetDevice(device_id=d, remark=r) for d, r in devices]
    pkgs = []
    for pkg, vc in apks:
        path = _apk_file(sdir, f"{pkg.split('.')[-1]}.apk")
        pkgs.append(PresetApk(package_name=pkg, version_code=vc,
                              version_name="1.0", path=str(path)))
    return Preset(name=name, devices=devs, apks=pkgs,
                  options=dict(options or {"replace": True, "grant": True}),
                  mode=mode)


class FakeEngine:
    """fake BatchEngine：按 outcomes 决定每任务终态；绝不调 adb/卸载。"""

    def __init__(self, outcomes=None):
        # outcomes: {(device_id, package): (InstallStatus, message)}
        self.outcomes = outcomes or {}
        self.tasks = []
        self.ran = False

    def run(self, tasks):
        self.ran = True
        self.tasks = list(tasks)
        counts = {"success": 0, "failed": 0, "skipped": 0, "pushed": 0}
        for t in tasks:
            key = (t.device.id if t.device else "",
                   t.apk.package_name if t.apk else "")
            status, msg = self.outcomes.get(
                key, (InstallStatus.SUCCESS, "安装成功"))
            t.status = status
            t.message = msg
            if status == InstallStatus.SUCCESS:
                counts["success"] += 1
            elif status == InstallStatus.FAILED:
                counts["failed"] += 1
            elif status == InstallStatus.SKIPPED:
                counts["skipped"] += 1
            elif status == InstallStatus.PUSHED:
                counts["pushed"] += 1
        return RunSummary(total=len(tasks), success=counts["success"],
                          failed=counts["failed"], skipped=counts["skipped"],
                          pushed=counts["pushed"], started_at=0.0, ended_at=1.0)


def _run(store, preset_name, *, devices, hist, log_path, engine=None,
         installed_version_fn=None, apk_parser=None):
    captured = {}

    def factory(options, mode, history_store):
        captured["options"] = options
        captured["mode"] = mode
        return engine if engine is not None else FakeEngine()

    return cli.run_headless(
        preset_name, log_path=log_path, preset_store=store,
        device_source=lambda: list(devices),
        apk_parser=apk_parser or (lambda p: ApkInfo(
            path=p, file_name=Path(p).name, file_size=100,
            package_name="com.example.app1", version_code=42,
            version_name="1.0")),
        engine_factory=factory,
        installed_version_fn=installed_version_fn or (lambda d, p: (None, None)),
        history_store=hist), captured


# ---------------------------------------------------------------------------
# ① 三种退出码
# ---------------------------------------------------------------------------
def test_exit_0_all_success(store, hist, sdir):
    store.put(_preset(sdir))
    engine = FakeEngine()
    code, _ = _run(store, "门店标配", devices=[_dev("emulator-5554")],
                   hist=hist, log_path=sdir / "run.log", engine=engine)
    assert code == 0
    assert engine.ran is True
    text = (sdir / "run.log").read_text(encoding="utf-8")
    assert "成功 1" in text and "失败 0" in text and "跳过 0" in text


def test_exit_1_one_failed(store, hist, sdir):
    store.put(_preset(sdir))
    engine = FakeEngine({("emulator-5554", "com.example.app1"):
                         (InstallStatus.FAILED, "签名冲突")})
    code, _ = _run(store, "门店标配", devices=[_dev("emulator-5554")],
                   hist=hist, log_path=sdir / "run.log", engine=engine)
    assert code == 1
    text = (sdir / "run.log").read_text(encoding="utf-8")
    assert "失败 1" in text
    assert "签名冲突" in text  # 失败原因进日志


def test_exit_2_preset_missing(store, hist, sdir):
    code, _ = _run(store, "不存在的预设", devices=[_dev("emulator-5554")],
                   hist=hist, log_path=sdir / "run.log")
    assert code == 2
    assert "预设不存在" in (sdir / "run.log").read_text(encoding="utf-8")


def test_exit_2_no_online_devices(store, hist, sdir):
    store.put(_preset(sdir))
    code, _ = _run(store, "门店标配", devices=[], hist=hist,
                   log_path=sdir / "run.log")
    assert code == 2
    assert "没有在线设备" in (sdir / "run.log").read_text(encoding="utf-8")


def test_exit_2_no_runnable_tasks_apk_file_missing(store, hist, sdir):
    # 预设里的 APK 文件不存在 -> 无任务可跑 -> 2，且记日志
    p = Preset(name="坏预设",
               devices=[PresetDevice(device_id="emulator-5554")],
               apks=[PresetApk(package_name="com.example.app1",
                               version_code=42, path=str(sdir / "gone.apk"))],
               options={}, mode="mixed")
    store.put(p)
    code, _ = _run(store, "坏预设", devices=[_dev("emulator-5554")],
                   hist=hist, log_path=sdir / "run.log")
    assert code == 2
    text = (sdir / "run.log").read_text(encoding="utf-8")
    assert "文件不存在" in text


def test_exit_2_missing_device_logged_but_others_run(store, hist, sdir):
    # v5 P2-10：预设两台设备，一台缺失：另一台照常跑，缺失记日志，
    # 退出码 2（设计表：2 = 预设或设备缺失）。
    store.put(_preset(sdir, devices=(("emulator-5554", ""),
                                     ("MISSING-001", ""))))
    engine = FakeEngine()
    code, _ = _run(store, "门店标配",
                   devices=[_dev("emulator-5554")], hist=hist,
                   log_path=sdir / "run.log", engine=engine)
    assert code == 2
    text = (sdir / "run.log").read_text(encoding="utf-8")
    assert "缺失设备：MISSING-001" in text
    assert len(engine.tasks) == 1


# ---------------------------------------------------------------------------
# ② 危险操作 0 执行
# ---------------------------------------------------------------------------
def test_dangerous_downgrade_skipped_zero_execution(store, hist, sdir,
                                                    monkeypatch):
    uninstall_calls: list = []
    monkeypatch.setattr(
        InstallEngine, "uninstall_and_reinstall",
        lambda self, task, keep_data=False: uninstall_calls.append(task) or (False, "no"))
    monkeypatch.setattr(
        InstallEngine, "uninstall_package",
        lambda self, device_id, package, keep_data=False: uninstall_calls.append(package) or (False, "no"))
    monkeypatch.setattr(
        AdbClient, "uninstall",
        lambda self, device_id, package, keep_data=False: uninstall_calls.append(package) or (False, "no"))

    # 预设要求降级，且设备上版本码更高 -> 该任务必须跳过，不进引擎
    store.put(_preset(sdir, options={"replace": True, "downgrade": True}))
    engine = FakeEngine()
    code, captured = _run(
        store, "门店标配", devices=[_dev("emulator-5554")], hist=hist,
        log_path=sdir / "run.log", engine=engine,
        installed_version_fn=lambda d, p: ("2.0", 99))
    assert code == 1
    assert engine.ran is False  # 没有可跑任务，引擎根本没启动
    assert engine.tasks == []
    assert uninstall_calls == []  # 卸载/卸载重装 0 执行
    assert captured == {}  # 引擎工厂都没被调用
    text = (sdir / "run.log").read_text(encoding="utf-8")
    assert "跳过（降级）" in text
    assert "0 执行" in text


def test_downgrade_flag_forced_off_when_install_proceeds(store, hist, sdir):
    # 设备上版本更低（不需要真降级）-> 照常安装，但传给引擎的选项里
    # downgrade 必须被强制关掉，引擎绝无可能执行降级安装
    store.put(_preset(sdir, options={"replace": True, "downgrade": True}))
    engine = FakeEngine()
    code, captured = _run(
        store, "门店标配", devices=[_dev("emulator-5554")], hist=hist,
        log_path=sdir / "run.log", engine=engine,
        installed_version_fn=lambda d, p: ("0.9", 10))
    assert code == 0
    assert captured["options"].downgrade is False
    assert len(engine.tasks) == 1


# ---------------------------------------------------------------------------
# ③ --list-presets
# ---------------------------------------------------------------------------
def test_list_presets_output(store, sdir, monkeypatch, capsys):
    store.put(_preset(sdir, name="门店标配"))
    store.put(_preset(sdir, name="测试机群"))
    monkeypatch.setattr("adbinstall.core.presets.PresetStore",
                        lambda path=None: PresetStore(sdir / "presets.json"))
    assert cli.main(["--list-presets"]) == 0
    out = capsys.readouterr().out
    assert "门店标配" in out and "测试机群" in out


def test_list_presets_empty(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("adbinstall.core.presets.PresetStore",
                        lambda path=None: PresetStore(tmp_path / "presets.json"))
    assert cli.main(["--list-presets"]) == 0
    assert "没有预设" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# ④ 参数解析分支：无参数不进 headless；缺配对参数返回 2；--help 可用
# ---------------------------------------------------------------------------
def test_no_args_does_not_enter_headless(monkeypatch):
    called = {}

    def fake_gui(argv):
        called["gui"] = True
        return 7

    def fake_headless(*a, **k):
        raise AssertionError("无参数时绝不能进 headless")

    monkeypatch.setattr(cli, "_run_gui", fake_gui)
    monkeypatch.setattr(cli, "run_headless", fake_headless)
    assert cli.main([]) == 7
    assert called == {"gui": True}


def test_preset_without_headless_returns_2(capsys):
    assert cli.main(["--preset", "门店标配"]) == 2


def test_headless_without_preset_returns_2(capsys):
    assert cli.main(["--headless"]) == 2


def test_headless_dispatch_passes_preset_and_log(monkeypatch):
    seen = {}

    def fake_headless(name, log_path=None, **kw):
        seen["preset"] = name
        seen["log"] = log_path
        return 3

    monkeypatch.setattr(cli, "run_headless", fake_headless)
    assert cli.main(["--preset", "门店标配", "--headless",
                     "--log", "logs/x.log"]) == 3
    assert seen == {"preset": "门店标配", "log": "logs/x.log"}


def test_help_lists_all_params(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for flag in ("--preset", "--headless", "--log", "--list-presets"):
        assert flag in out
    assert "退出码" in out


# ---------------------------------------------------------------------------
# ⑤ CLI 能读到 GUI 存的预设（同一份 presets.json）
# ---------------------------------------------------------------------------
def test_cli_reads_preset_saved_via_core_store(store, hist, sdir):
    # 模拟 GUI 保存：Qt/Tk 都走核心 PresetStore（同一文件）；CLI 再读同一文件。
    gui_store = PresetStore(sdir / "presets.json")
    gui_store.put(_preset(sdir, name="GUI存的预设"))
    fresh = PresetStore(sdir / "presets.json")
    assert "GUI存的预设" in fresh.list_names()

    engine = FakeEngine()
    code, _ = _run(fresh, "GUI存的预设", devices=[_dev("emulator-5554")],
                   hist=hist, log_path=sdir / "run.log", engine=engine)
    assert code == 0
    assert len(engine.tasks) == 1
    assert engine.tasks[0].apk.package_name == "com.example.app1"


def test_default_log_path_used_when_no_log_given(store, hist, sdir,
                                                 monkeypatch, tmp_path):
    # 不传 --log 时写 logs/ 下按时间命名的文件（目录可注入，防写真实 logs/）
    logs_dir = tmp_path / "logs"
    monkeypatch.setattr(cli, "_default_log_path",
                        lambda: logs_dir / "headless-20261129_000000.log")
    store.put(_preset(sdir))
    code, _ = _run(store, "门店标配", devices=[_dev("emulator-5554")],
                   hist=hist, log_path=None, engine=FakeEngine())
    assert code == 0
    assert (logs_dir / "headless-20261129_000000.log").exists()
