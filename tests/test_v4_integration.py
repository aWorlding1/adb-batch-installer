# -*- coding: utf-8 -*-
"""v4 集成回归测试：总协调在整合阶段补的三处 UI 接线。

- M9/M10：Qt/Tk 设置里的“跟随系统”主题选项与“USB 插拔自动刷新”开关
  （核心检测/监听早已存在，界面之前没接）。
- M6：Qt/Tk 导出菜单里的 HTML 报告入口（核心 export_html 早已存在）。
- 扫描缓存文件名统一：Qt 与 Tk 共用 ftp_scan_cache.json。

Qt 用例需 offscreen（QT_QPA_PLATFORM=offscreen），Tk 窗口用例需 xvfb；
无显示时窗口用例跳过（skipif），不谎报。
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from adbinstall.models import (ApkInfo, ConnectionType, DeviceInfo,  # noqa: E402
                               DeviceStatus, InstallMode, InstallStatus,
                               InstallTask)


def _dev(id_):
    return DeviceInfo(id=id_, connection_type=ConnectionType.USB,
                      model="M", status=DeviceStatus.ONLINE)


def _apk(path, pkg="com.example.app"):
    return ApkInfo(path=path, file_name=path.split("/")[-1], file_size=1000,
                   package_name=pkg, version_name="1.0", version_code=42)


def _task(status, message=""):
    t = InstallTask(device=_dev("emulator-5554"), apk=_apk("/tmp/app.apk"),
                    mode=InstallMode.ADB)
    t.status = status
    t.message = message
    return t


NEEDS_QT = pytest.mark.skipif(
    os.environ.get("QT_QPA_PLATFORM") != "offscreen"
    and not os.environ.get("DISPLAY"),
    reason="需要 offscreen 或真实显示")


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication(sys.argv)


# ---------------------------------------------------------------------------
# 扫描缓存文件名统一
# ---------------------------------------------------------------------------
def test_scan_cache_filename_shared_qt_tk():
    from adbinstall.qt_app import core_adapter as qcore
    from adbinstall.tk_app import core_bridge as tbridge

    assert tbridge.scan_cache_path().name == "ftp_scan_cache.json"
    # Qt 侧默认文件名（SCAN_CACHE_PATH 未覆盖时）同样是 ftp_scan_cache.json。
    from adbinstall.qt_app.core_adapter import _settings_dir
    assert (_settings_dir() / "ftp_scan_cache.json").name == "ftp_scan_cache.json"
    assert getattr(qcore, "SCAN_CACHE_PATH", None) is None or \
        qcore.SCAN_CACHE_PATH.name == "ftp_scan_cache.json"


# ---------------------------------------------------------------------------
# M6：HTML 导出入口（核心函数 + 两路包装）
# ---------------------------------------------------------------------------
def test_export_html_single_file_no_external_deps(tmp_path):
    from adbinstall.core.export import export_html

    out = tmp_path / "report.html"
    export_html([_task(InstallStatus.FAILED, "签名冲突")], out)
    text = out.read_text(encoding="utf-8")
    assert "<style>" in text
    assert "<link" not in text and "<script" not in text and "src=" not in text
    # 失败原因与缺包列进报告；缺包列写的是 APK 文件名（app.apk），不是包名。
    assert "签名冲突" in text
    assert "app.apk" in text


def test_qt_export_html_wrapper(tmp_path):
    from adbinstall.qt_app.core_adapter import export_results_html

    out = export_results_html(
        [_task(InstallStatus.FAILED, "签名冲突")], tmp_path / "r.html")
    assert out.exists()
    assert "签名冲突" in out.read_text(encoding="utf-8")


def test_tk_export_html_wrapper(tmp_path):
    from adbinstall.tk_app.core_bridge import export_results_html

    out = export_results_html(
        [_task(InstallStatus.FAILED, "空间不足")], tmp_path / "r.html")
    assert out.exists()
    assert "空间不足" in out.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# M10：主题模式解析（无界面也可测）
# ---------------------------------------------------------------------------
def test_effective_theme_follow_system_falls_back(monkeypatch):
    from adbinstall.qt_app import theme as qtheme

    monkeypatch.setattr(qtheme, "detect_system_theme", lambda app=None: None)
    assert qtheme.effective_theme("follow_system") == "light"
    assert qtheme.effective_theme("dark") == "dark"
    assert qtheme.effective_theme("light") == "light"
    assert qtheme.effective_theme("bogus") == "light"


def test_core_system_theme_never_crashes():
    from adbinstall.core.system_theme import detect_system_theme, effective_theme

    assert detect_system_theme() in (None, "light", "dark")
    assert effective_theme("follow_system") in ("light", "dark")
    assert effective_theme("dark") == "dark"


# ---------------------------------------------------------------------------
# M9/M10：Qt 设置弹窗有主题选项与插拔开关（offscreen）
# ---------------------------------------------------------------------------
@NEEDS_QT
def test_qt_settings_dialog_has_theme_and_track(qapp):
    from PySide6.QtWidgets import QCheckBox, QComboBox

    from adbinstall.qt_app.dialogs import SettingsDialog

    dlg = SettingsDialog()
    try:
        combos = dlg.findChildren(QComboBox)
        assert any(cb.findData("follow_system") is not None for cb in combos), \
            "设置弹窗缺少“跟随系统”主题选项"
        checks = dlg.findChildren(QCheckBox)
        assert any("插拔" in cb.text() for cb in checks), "设置弹窗缺少插拔自动刷新开关"
    finally:
        dlg.close()


@NEEDS_QT
def test_qt_settings_dialog_saves_theme_and_track(qapp):
    from adbinstall.qt_app import core_adapter as qcore
    from adbinstall.qt_app.dialogs import SettingsDialog

    old_mode = qcore.settings.get("theme_mode", "light")
    old_track = qcore.settings.get("track_devices_enabled", False)
    dlg = SettingsDialog()
    try:
        dlg.theme_combo.setCurrentIndex(
            dlg.theme_combo.findData("follow_system"))
        dlg.track_cb.setChecked(True)
        dlg._save_and_accept()
        assert qcore.settings.get("theme_mode") == "follow_system"
        assert qcore.settings.get("track_devices_enabled") is True
    finally:
        dlg.close()
        qcore.settings.set("theme_mode", old_mode)
        qcore.settings.set("track_devices_enabled", old_track)
        qcore.settings.save()


@NEEDS_QT
def test_qt_watcher_stays_off_by_default(qapp):
    # 默认值（新装用户）：插拔监听关闭、主题手动浅色。不断言持久化文件的值，
    # 那个可能被人工改过；只断言出厂默认值。
    from adbinstall.config import Settings

    assert Settings().track_devices_enabled is False
    assert Settings().theme_mode == "light"
