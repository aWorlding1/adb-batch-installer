# -*- coding: utf-8 -*-
"""v4 M4：设备分组/标签。

覆盖：
  ① DeviceInfo.groups 模型序列化往返 + 旧数据（无 groups 字段）兼容；
  ② 分组增删改名 API（改名同步改映射、删分组只脱组不删设备）与
     settings.json 存储结构（device_groups 定义 + device_group_map 映射）；
  ③ 预设按分组匹配（分组内增减设备后复跑结果变化）、去重与匹配优先级；
  ④ Qt 设备区按分组折叠显示 + 按组全选/全不选 + 折叠不丢选中
     （offscreen；Qt 不可用时跳过）。
只测核心 + Qt 设备区，不实例化 Tk 界面。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from adbinstall.config import Settings, SettingsStore
from adbinstall.core import groups as group_core
from adbinstall.core.presets import (
    Preset, PresetDevice, PresetStore, preset_from_selection,
)
from adbinstall.models import ApkInfo, DeviceInfo


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _dev(id_, groups=None, remark=""):
    return DeviceInfo(id=id_, model="M", remark=remark,
                      groups=list(groups or []))


def _apks():
    return [ApkInfo(path="/tmp/app1.apk", file_name="app1.apk",
                    package_name="com.example.app1", version_code=42,
                    version_name="1.2", is_selected=True)]


def _resolve(preset, devices):
    return PresetStore().resolve(preset, list(devices), _apks())


# ---------------------------------------------------------------------------
# ① 模型序列化往返 + 旧数据兼容
# ---------------------------------------------------------------------------
def test_model_roundtrip_with_groups():
    d = _dev("emulator-5554", groups=["柜台组", "测试组"], remark="柜台1号")
    d2 = DeviceInfo.from_dict(d.to_dict())
    assert d2.id == d.id and d2.remark == d.remark
    assert d2.groups == ["柜台组", "测试组"]
    assert d2.to_dict()["groups"] == ["柜台组", "测试组"]


def test_model_from_dict_old_record_without_groups_defaults_empty():
    old = {"id": "emulator-5554", "model": "Pixel 8", "remark": "柜台1号",
           "connection_type": "USB", "status": "ONLINE"}
    assert DeviceInfo.from_dict(old).groups == []
    # to_dict 里 groups 字段一定存在（新写出的数据自带该字段）。
    assert DeviceInfo.from_dict(old).to_dict()["groups"] == []


def test_model_default_groups_empty_and_independent():
    a, b = DeviceInfo(id="a"), DeviceInfo(id="b")
    assert a.groups == [] and b.groups == []
    a.groups.append("柜台组")
    assert b.groups == []  # 不能是共享的可变默认值


# ---------------------------------------------------------------------------
# ② 分组增删改名 + settings.json 存储
# ---------------------------------------------------------------------------
def test_add_group_and_duplicates():
    s = Settings()
    assert group_core.add_group(s, "柜台组") is True
    assert group_core.add_group(s, "柜台组") is False  # 重复
    assert group_core.add_group(s, "  ") is False      # 空名
    assert group_core.add_group(s, "  测试组  ") is True  # 去空白
    assert group_core.list_groups(s) == ["柜台组", "测试组"]


def test_set_device_groups_requires_defined_group():
    # v5 P2-21：未定义的分组名不再自动新建——记 warning 后丢弃；
    # 新建分组请先调 add_group()。大小写仅差时按定义拼写归一。
    s = Settings()
    out = group_core.set_device_groups(s, "d1", ["柜台组", "柜台组", ""])
    assert out == []  # 未定义，全部丢弃
    assert group_core.list_groups(s) == []
    assert group_core.get_device_groups(s, "d1") == []
    assert group_core.add_group(s, "柜台组") is True
    out = group_core.set_device_groups(s, "d1", ["柜台组", "柜台组", ""])
    assert out == ["柜台组"]
    assert group_core.list_groups(s) == ["柜台组"]  # 定义过的分组才保留
    assert group_core.get_device_groups(s, "d1") == ["柜台组"]
    assert group_core.set_device_groups(s, "d1", ["柜台组"]) == ["柜台组"]
    assert group_core.set_device_groups(s, "d1", []) == []
    assert group_core.get_device_groups(s, "d1") == []
    assert s.device_group_map == {}  # 空分组不留空映射


def test_rename_group_syncs_map_and_devices():
    s = Settings()
    group_core.add_group(s, "柜台组")
    group_core.add_group(s, "测试组")
    devs = [_dev("d1", ["柜台组"]), _dev("d2", ["柜台组", "测试组"]),
            _dev("d3", ["测试组"])]
    group_core.set_device_groups(s, "d1", ["柜台组"], devices=devs)
    group_core.set_device_groups(s, "d2", ["柜台组", "测试组"], devices=devs)
    group_core.set_device_groups(s, "d3", ["测试组"], devices=devs)
    assert group_core.rename_group(s, "柜台组", "前台组", devices=devs) is True
    assert group_core.list_groups(s) == ["前台组", "测试组"]
    assert group_core.get_device_groups(s, "d1") == ["前台组"]
    assert group_core.get_device_groups(s, "d2") == ["前台组", "测试组"]
    assert [d.groups for d in devs] == [["前台组"], ["前台组", "测试组"], ["测试组"]]
    # 改名冲突 / 不存在 / 空名都不改数据。
    assert group_core.rename_group(s, "前台组", "测试组", devices=devs) is False
    assert group_core.rename_group(s, "没有这个组", "新组", devices=devs) is False
    assert group_core.rename_group(s, "前台组", " ", devices=devs) is False
    assert group_core.list_groups(s) == ["前台组", "测试组"]


def test_delete_group_only_ungroups_not_devices():
    s = Settings()
    group_core.add_group(s, "柜台组")
    group_core.add_group(s, "测试组")
    devs = [_dev("d1", ["柜台组"]), _dev("d2", ["柜台组", "测试组"])]
    group_core.set_device_groups(s, "d1", ["柜台组"], devices=devs)
    group_core.set_device_groups(s, "d2", ["柜台组", "测试组"], devices=devs)
    assert group_core.delete_group(s, "柜台组", devices=devs) is True
    assert group_core.list_groups(s) == ["测试组"]
    assert group_core.get_device_groups(s, "d1") == []
    assert group_core.get_device_groups(s, "d2") == ["测试组"]
    # 设备还在，只是脱组。
    assert [d.id for d in devs] == ["d1", "d2"]
    assert [d.groups for d in devs] == [[], ["测试组"]]
    assert group_core.delete_group(s, "柜台组", devices=devs) is False


def test_apply_and_sync_roundtrip():
    s = Settings()
    group_core.add_group(s, "柜台组")
    group_core.add_group(s, "测试组")
    group_core.set_device_groups(s, "d1", ["柜台组"])
    group_core.set_device_groups(s, "d2", ["测试组"])
    # 刷新后新建的 DeviceInfo 对象没有 groups，按映射回填。
    fresh = [_dev("d1"), _dev("d2"), _dev("d3")]
    group_core.apply_groups_to_devices(s, fresh)
    assert [d.groups for d in fresh] == [["柜台组"], ["测试组"], []]
    # 改内存再同步回 settings，只动这些设备的映射条目。
    fresh[0].groups = ["测试组"]
    fresh[2].groups = ["柜台组"]
    group_core.sync_groups_from_devices(s, fresh)
    assert group_core.get_device_groups(s, "d1") == ["测试组"]
    assert group_core.get_device_groups(s, "d2") == ["测试组"]
    assert group_core.get_device_groups(s, "d3") == ["柜台组"]


def test_settings_json_storage_structure(tmp_path: Path):
    path = tmp_path / "settings.json"
    store = SettingsStore(path)
    s = store.load()
    group_core.add_group(s, "柜台组")
    group_core.set_device_groups(s, "emulator-5554", ["柜台组"])
    store.save(s)
    raw = json.loads(path.read_text(encoding="utf-8"))
    # 存储结构：device_groups 为分组名列表，device_group_map 为设备 id -> 分组列表，
    # 与 device_remarks 同在 settings.json 顶层。
    assert raw["device_groups"] == ["柜台组"]
    assert raw["device_group_map"] == {"emulator-5554": ["柜台组"]}
    reloaded = SettingsStore(path).load()
    assert reloaded.device_groups == ["柜台组"]
    assert reloaded.device_group_map == {"emulator-5554": ["柜台组"]}


def test_settings_load_old_file_without_group_fields(tmp_path: Path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"theme": "Light", "device_remarks": {"d1": "柜台1号"}},
                             ensure_ascii=False), encoding="utf-8")
    s = SettingsStore(path).load()
    assert s.device_groups == [] and s.device_group_map == {}
    assert s.device_remarks == {"d1": "柜台1号"}


def test_settings_load_map_only_group_auto_defined(tmp_path: Path):
    # 旧 settings 只有映射没有定义时，加载后映射里的分组自动补进定义列表。
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(
        {"device_group_map": {"d1": ["柜台组"]}}, ensure_ascii=False),
        encoding="utf-8")
    s = SettingsStore(path).load()
    assert s.device_groups == ["柜台组"]
    assert s.device_group_map == {"d1": ["柜台组"]}


# ---------------------------------------------------------------------------
# ③ 预设按分组匹配
# ---------------------------------------------------------------------------
def test_preset_group_matches_all_current_members():
    devs = [_dev("d1", ["柜台组"]), _dev("d2", ["柜台组"]),
            _dev("d3", ["测试组"])]
    preset = Preset(name="柜台", devices=[PresetDevice(group="柜台组")], apks=[])
    res = _resolve(preset, devs)
    assert [d.id for d in res["devices"]] == ["d1", "d2"]
    assert res["missing_devices"] == []


def test_preset_group_rerun_after_membership_change():
    devs = [_dev("d1", ["柜台组"]), _dev("d2", ["柜台组"])]
    preset = Preset(name="柜台", devices=[PresetDevice(group="柜台组")], apks=[])
    assert [d.id for d in _resolve(preset, devs)["devices"]] == ["d1", "d2"]
    # 分组内加一台：复跑不用改预设，新设备自动匹配。
    devs.append(_dev("d3", ["柜台组"]))
    assert [d.id for d in _resolve(preset, devs)["devices"]] == ["d1", "d2", "d3"]
    # 分组内减一台：复跑自动不再匹配它。
    devs[0].groups = []
    assert [d.id for d in _resolve(preset, devs)["devices"]] == ["d2", "d3"]


def test_preset_group_empty_is_missing_not_silent():
    preset = Preset(name="空组", devices=[PresetDevice(group="柜台组")], apks=[])
    res = _resolve(preset, [_dev("d1", ["测试组"])])
    assert res["devices"] == []
    assert len(res["missing_devices"]) == 1
    assert res["missing_devices"][0].group == "柜台组"


def test_preset_group_dedup_with_serial_entry():
    # 同一设备被分组条目 + 序列号条目同时匹配到：只保留一次（复用 P2-3 去重）。
    devs = [_dev("d1", ["柜台组"]), _dev("d2", ["柜台组"])]
    preset = Preset(name="混", devices=[PresetDevice(group="柜台组"),
                                        PresetDevice(device_id="d1")],
                    apks=[])
    res = _resolve(preset, devs)
    assert [d.id for d in res["devices"]] == ["d1", "d2"]
    # 两个分组条目重叠（d1 在两个组里）同样去重。
    devs[0].groups = ["柜台组", "测试组"]
    preset2 = Preset(name="混2", devices=[PresetDevice(group="柜台组"),
                                          PresetDevice(group="测试组")], apks=[])
    res2 = _resolve(preset2, devs)
    assert [d.id for d in res2["devices"]] == ["d1", "d2"]


def test_preset_group_priority_over_serial_on_same_entry():
    # 匹配优先级：group 非空时该条目就是分组条目，同一条目上的序列号被忽略。
    devs = [_dev("d1", ["柜台组"]), _dev("d2", ["柜台组"]), _dev("d9", [])]
    want = PresetDevice(group="柜台组", device_id="d9")
    assert [d.id for d in PresetStore.match_devices(want, devs)] == ["d1", "d2"]
    assert PresetStore.match_device(want, devs) is None  # 分组条目不走单台匹配


def test_preset_serial_ip_remark_priority_unchanged():
    # 非分组条目优先级不变：序列号 > WiFi IP > 备注（备注歧义仍未匹配）。
    devs = [_dev("d1", remark="柜台1号"), _dev("d2", remark="柜台1号")]
    devs[0].wifi_ip = "192.168.1.10"
    assert PresetStore.match_device(
        PresetDevice(device_id="d1"), devs).id == "d1"
    assert PresetStore.match_device(
        PresetDevice(wifi_ip="192.168.1.10"), devs).id == "d1"
    assert PresetStore.match_device(
        PresetDevice(remark="柜台1号"), devs) is None  # 备注命中两台，歧义
    preset = Preset(name="歧义", devices=[PresetDevice(remark="柜台1号")], apks=[])
    res = _resolve(preset, devs)
    assert res["devices"] == [] and len(res["missing_devices"]) == 1
    assert res["missing_devices"][0].ambiguous is True


def test_preset_from_dict_old_entry_without_group():
    p = Preset.from_dict({"name": "旧", "devices": [
        {"device_id": "d1", "wifi_ip": "", "remark": "柜台1号"}], "apks": []})
    assert p.devices[0].group == ""
    assert p.to_dict()["devices"][0]["group"] == ""


def test_preset_from_selection_with_group_entries():
    devs = [_dev("d1", ["柜台组"], remark="柜台1号")]
    for d in devs:
        d.is_selected = True
    p = preset_from_selection("店", devs, _apks(), {}, "mixed",
                              groups=["柜台组"])
    assert [d.device_id for d in p.devices] == ["d1", ""]
    assert [d.group for d in p.devices] == ["", "柜台组"]
    res = PresetStore().resolve(p, devs, _apks())
    assert [d.id for d in res["devices"]] == ["d1"]  # 分组条目与序列号条目去重


# ---------------------------------------------------------------------------
# ④ Qt 设备区：按分组折叠 + 按组全选 + 折叠不丢选中
# ---------------------------------------------------------------------------
@pytest.fixture()
def qt_app():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


class _FakeQtSettings:
    """只给 DevicePanel 用的假设置：device_groups 走这里，不碰真实 settings.json。"""

    def __init__(self, groups):
        self._groups = list(groups)

    def get(self, key, default=None):
        if key == "device_groups":
            return list(self._groups)
        return default


@pytest.fixture()
def panel(qt_app, monkeypatch):
    from adbinstall.qt_app import device_view
    monkeypatch.setattr(device_view.core, "settings",
                        _FakeQtSettings(["柜台组", "测试组"]))
    p = device_view.DevicePanel()
    yield p
    p.close()


def _widgets(panel):
    """列表里的 (itemWidget 类型, 文本) 序列：分组头 vs 设备卡片。"""
    from adbinstall.qt_app.device_view import _Card, _GroupHeader
    out = []
    for i in range(panel.list.count()):
        w = panel.list.itemWidget(panel.list.item(i))
        if isinstance(w, _GroupHeader):
            out.append(("header", w.name))
        elif isinstance(w, _Card):
            out.append(("card", w.key))
        else:
            out.append(("?", "?"))
    return out


def test_qt_grouped_collapsible_and_select(panel):
    panel.set_devices([_dev("d1", ["柜台组"]), _dev("d2", ["柜台组"]),
                       _dev("d3", ["测试组"]), _dev("d4")])
    assert _widgets(panel) == [
        ("header", "柜台组"), ("card", "d1"), ("card", "d2"),
        ("header", "测试组"), ("card", "d3"),
        ("header", ""), ("card", "d4")]
    assert panel.count_lbl.text() == "已选 4 / 共 4 台"
    # 折叠“柜台组”：卡片藏起来，分组头还在；选中不丢。
    panel.set_group_collapsed("柜台组", True)
    assert panel.is_group_collapsed("柜台组") is True
    assert _widgets(panel) == [
        ("header", "柜台组"), ("header", "测试组"), ("card", "d3"),
        ("header", ""), ("card", "d4")]
    assert panel.selected_count() == 4
    assert panel.count_lbl.text() == "已选 4 / 共 4 台"
    # 折叠起来的组也能按组全不选，再全选回来（选中存在集合里，不依赖卡片显示）。
    panel.select_group("柜台组", False)
    assert panel.selected_count() == 2
    assert {d.id for d in panel.devices if d.is_selected} == {"d3", "d4"}
    panel.select_group("柜台组", True)
    assert panel.selected_count() == 4
    # 展开后行数恢复，选中仍在。
    panel.set_group_collapsed("柜台组", False)
    assert _widgets(panel) == [
        ("header", "柜台组"), ("card", "d1"), ("card", "d2"),
        ("header", "测试组"), ("card", "d3"),
        ("header", ""), ("card", "d4")]
    assert panel.selected_count() == 4


def test_qt_clicking_group_header_toggles_collapse_not_crash(panel):
    """v4 M4 回归：点分组头行只折叠/展开，绝不能按卡片取 .key 抛 AttributeError
    （空格键同样走 _on_item_clicked，行为一致）。"""
    panel.set_devices([_dev("d1", ["柜台组"]), _dev("d2", ["柜台组"])])
    panel._on_item_clicked(panel.list.item(0))
    assert panel.is_group_collapsed("柜台组") is True
    assert panel.selected_count() == 2  # 折叠不丢选中
    # 注意：_rebuild() 会 list.clear() 删掉旧 QListWidgetItem，必须重新取第 0 行，
    # 不能复用第一次点击前的 item 对象（复用会抛“Internal C++ object already deleted”）。
    panel._on_item_clicked(panel.list.item(0))
    assert panel.is_group_collapsed("柜台组") is False


def test_core_adapter_apply_device_groups_is_module_level():
    """回归（打包实测报的 bug）：main_window.py:589 调
    core.apply_device_groups()，它必须是 core_adapter 的模块级函数，
    不能只是 QtSettings 的方法，否则设备刷新回调抛 AttributeError。"""
    from adbinstall.qt_app import core_adapter as core
    assert callable(core.apply_device_groups)
    assert core.apply_device_groups([]) == []
    assert callable(core.list_device_groups)
    assert callable(core.set_device_groups)


def test_qt_group_header_buttons(panel):
    from adbinstall.qt_app.device_view import _GroupHeader
    panel.set_devices([_dev("d1", ["柜台组"]), _dev("d2", ["柜台组"])])
    header = panel.list.itemWidget(panel.list.item(0))
    assert isinstance(header, _GroupHeader)
    assert "柜台组" in header.toggle_btn.text()
    # 点分组头的“全不选”再点折叠按钮：走真实按钮信号，不只调方法。
    header.toggle_btn.click()
    assert panel.is_group_collapsed("柜台组") is True
    header.toggle_btn.click()
    assert panel.is_group_collapsed("柜台组") is False


def test_qt_group_assign_dialog_returns_checked_and_new(qt_app):
    pytest.importorskip("PySide6")
    from adbinstall.qt_app.dialogs import GroupAssignDialog
    dlg = GroupAssignDialog(None, "柜台1号",
                            all_groups=["柜台组", "测试组"], current=["柜台组"])
    assert dlg.groups() == ["柜台组"]
    dlg.new_edit.setText("新组")
    assert dlg.groups() == ["柜台组", "新组"]
    dlg.close()


def test_qt_settings_dialog_manages_groups(qt_app, monkeypatch, tmp_path):
    """设置弹窗的分组管理走核心 API：增/改名/删（用临时 settings.json，
    不碰真实设置文件）。"""
    pytest.importorskip("PySide6")
    from adbinstall.config import SettingsStore
    from adbinstall.qt_app import core_adapter as core
    from adbinstall.qt_app.dialogs import SettingsDialog
    store = SettingsStore(tmp_path / "settings.json")
    fake_core = store.load()
    monkeypatch.setattr(core.settings, "_core", fake_core)
    monkeypatch.setattr(core.settings, "_store", store)
    # 分组保存时连带写 overlay：也指向临时目录，不碰真实 qt_settings.json。
    monkeypatch.setattr(core.settings, "_overlay_path",
                        tmp_path / "qt_settings.json")
    dlg = SettingsDialog()
    try:
        assert [dlg.group_list.item(i).text()
                for i in range(dlg.group_list.count())] == []
        dlg.group_new_edit.setText("柜台组")
        dlg._add_group()
        assert core.list_device_groups() == ["柜台组"]
        assert json.loads((tmp_path / "settings.json").read_text(
            encoding="utf-8"))["device_groups"] == ["柜台组"]
        dlg.group_list.setCurrentRow(0)
        monkeypatch.setattr(
            "adbinstall.qt_app.dialogs.QInputDialog.getText",
            lambda *a, **k: ("前台组", True))
        dlg._rename_group()
        assert core.list_device_groups() == ["前台组"]
        monkeypatch.setattr(
            "adbinstall.qt_app.dialogs.QMessageBox.question",
            lambda *a, **k: 0x00004000)  # QMessageBox.Yes
        dlg.group_list.setCurrentRow(0)
        dlg._delete_group()
        assert core.list_device_groups() == []
    finally:
        dlg.close()
