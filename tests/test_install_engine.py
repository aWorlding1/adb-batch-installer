"""安装引擎测试：假执行器测任务构建、并发上限、取消、重试失败。"""
import threading
import time

from adbinstall.core.install_engine import (
    InstallEngine, InstallOptions, build_tasks, precheck)
from adbinstall.models import (ApkInfo, ConnectionType, DeviceInfo,
                               InstallMode, InstallStatus)


def _dev(id_, conn=ConnectionType.USB):
    return DeviceInfo(id=id_, connection_type=conn, model="M", status="ONLINE")


def _apk(path):
    return ApkInfo(path=path, file_name=path.split("/")[-1], file_size=1000)


def test_build_tasks_cartesian():
    devs = [_dev("D1"), _dev("D2")]
    apks = [_apk("/a.apk"), _apk("/b.apk"), _apk("/c.apk")]
    tasks = build_tasks(devs, apks, InstallMode.ADB)
    assert len(tasks) == 6
    assert len({t.id for t in tasks}) == 6  # id 唯一
    # 未选中不参与
    devs[1].is_selected = False
    apks[2].is_selected = False
    assert len(build_tasks(devs, apks, InstallMode.ADB)) == 2


def test_precheck_blocks_empty():
    problems = precheck([], [])
    assert any("设备" in p for p in problems)
    assert any("APK" in p for p in problems)


def test_concurrency_limits():
    # 3 台 USB 设备 × 4 个包 = 12 任务；每设备并发 2，全局 8
    current = {"n": 0, "max": 0, "per_dev": {}, "per_dev_max": {}}
    lock = threading.Lock()

    def executor(task, cancel):
        dev = task.device.id
        with lock:
            current["n"] += 1
            current["max"] = max(current["max"], current["n"])
            current["per_dev"][dev] = current["per_dev"].get(dev, 0) + 1
            current["per_dev_max"][dev] = max(current["per_dev_max"].get(dev, 0),
                                              current["per_dev"][dev])
        time.sleep(0.05)
        with lock:
            current["n"] -= 1
            current["per_dev"][dev] -= 1
        return True, "安装成功", "Success"

    engine = InstallEngine("adb", InstallOptions(usb_concurrency=2,
                                                 global_concurrency=8),
                           executor=executor)
    tasks = build_tasks([_dev(f"D{i}") for i in range(3)],
                        [_apk(f"/a{j}.apk") for j in range(4)])
    summary = engine.run(tasks)
    assert summary.success == 12
    assert current["max"] <= 8  # 全局上限
    assert all(v <= 2 for v in current["per_dev_max"].values())  # 每设备上限
    assert all(t.status == InstallStatus.SUCCESS for t in tasks)


def test_cancel_marks_skipped_not_failed():
    started = threading.Event()

    def executor(task, cancel):
        started.set()
        if cancel.wait(5):
            from adbinstall.errors import AdbCancelledError
            raise AdbCancelledError("已取消")
        return True, "安装成功", "Success"

    engine = InstallEngine("adb", InstallOptions(), executor=executor)
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk"), _apk("/b.apk")])
    result = {}

    def _run():
        result["summary"] = engine.run(tasks)

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    assert started.wait(timeout=5)
    engine.cancel()
    th.join(timeout=10)
    assert result["summary"].cancelled
    # 已取消的任务是 SKIPPED，不是 FAILED；超时也不会被标成取消（见 test_timeout）
    assert all(t.status == InstallStatus.SKIPPED for t in tasks)


def test_timeout_is_failure_not_cancel():
    from adbinstall.errors import AdbTimeoutError

    def executor(task, cancel):
        raise AdbTimeoutError("adb 调用超时", raw_output="")

    engine = InstallEngine("adb", InstallOptions(), executor=executor)
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    engine.run(tasks)
    assert tasks[0].status == InstallStatus.FAILED  # 超时是失败，不是取消
    assert "超时" in tasks[0].message


def test_retry_failed_only():
    calls = {"n": 0}

    def executor(task, cancel):
        calls["n"] += 1
        if calls["n"] <= 1:
            from adbinstall.errors import InstallFailed
            raise InstallFailed("安装失败。重试吧", raw_output="Failure [X]")
        return True, "安装成功", "Success"

    engine = InstallEngine("adb", InstallOptions(), executor=executor)
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk"), _apk("/b.apk")])
    engine.run(tasks)
    assert len(engine.failed_tasks()) == 1
    assert sum(1 for t in tasks if t.status == InstallStatus.SUCCESS) == 1
    failed = engine.retry_failed()
    assert len(failed) == 1
    engine.run(failed)
    assert all(t.status == InstallStatus.SUCCESS for t in tasks)
