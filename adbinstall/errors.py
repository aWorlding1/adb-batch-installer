"""错误类型与错误翻译表。

原则：message 是给人看的一句话 + 下一步；raw_output 存原文，永不丢弃。
超时与用户取消是两种不同的异常/状态（审计 B13），绝不混用。

S3（v3）：每类安装失败映射到一个推荐动作（action），UI 可直接给按钮：
  retry_downgrade      勾“允许降级”重跑
  retry_replace        勾“覆盖安装”重跑
  retry_test_only      勾“测试包”重跑
  uninstall_reinstall  卸载旧版再装（M6：必须二次确认，只对用户点的行生效）
  free_space           显示剩余空间、去清理
  reconnect            重新连接设备
  authorize            去手机上点允许
  replace_apk          换一个 APK（文件损坏 / 架构 / SDK 不匹配）
  switch_ftp           改用 FTP 推包后手动安装
  retry                直接重试
  none                 无推荐动作
"""
from __future__ import annotations

import re

# 动作 -> UI 上的人话按钮文案
ACTION_LABELS: dict[str, str] = {
    "retry_downgrade": "勾“允许降级”重跑",
    "retry_replace": "勾“覆盖安装”重跑",
    "retry_test_only": "勾“测试包”重跑",
    "uninstall_reinstall": "卸载旧版再装",
    "free_space": "查看剩余空间并清理",
    "reconnect": "重新连接设备",
    "authorize": "去手机上点允许",
    "replace_apk": "换一个安装包",
    "switch_ftp": "改用 FTP 推包",
    "retry": "重试",
    "none": "",
}


class AdbError(Exception):
    """adb 调用失败（进程退出码非 0 / 输出含 Failure 等）。"""

    def __init__(self, message: str, raw_output: str = ""):
        super().__init__(message)
        self.message = message
        self.raw_output = raw_output


class AdbNotFound(FileNotFoundError):
    """找不到 adb 可执行文件。"""


class AdbTimeoutError(TimeoutError):
    """adb 调用超时（与用户取消区分）。"""

    def __init__(self, message: str = "adb 调用超时", raw_output: str = ""):
        super().__init__(message)
        self.message = message
        self.raw_output = raw_output


class AdbCancelledError(Exception):
    """用户取消（与超时区分）。"""

    def __init__(self, message: str = "已取消", raw_output: str = ""):
        super().__init__(message)
        self.message = message
        self.raw_output = raw_output


class InstallFailed(AdbError):
    """安装失败，带翻译后的原因与建议 + 推荐动作（S3）。"""

    def __init__(self, message: str, raw_output: str = "", code: str = "",
                 action: str = "retry"):
        super().__init__(message, raw_output)
        self.code = code
        self.action = action

    @property
    def action_label(self) -> str:
        return ACTION_LABELS.get(self.action, "")


class PairingError(AdbError):
    """配对失败。"""


class ApkParseError(Exception):
    """APK 解析失败（不阻止安装）。"""


class FtpError(Exception):
    def __init__(self, message: str, raw_output: str = ""):
        super().__init__(message)
        self.message = message
        self.raw_output = raw_output


class TransferCancelled(Exception):
    """FTP 传输被用户取消。"""


class TransferOutcomeUncertain(FtpError):
    """传输结果不确定（例如大小校验失败 / SIZE 不可用），不要猜成功。"""


class ResumeFallbackRequired(FtpError):
    """服务端不支持断点续传，需从头重传。"""


# ---------------------------------------------------------------------------
# 安装失败翻译表：adb 原文片段 -> （人话原因，下一步建议，推荐动作 S3）
# 匹配顺序按表中顺序，首个命中为准。
# ---------------------------------------------------------------------------
_INSTALL_TRANSLATIONS: list[tuple[str, str, str, str]] = [
    ("INSTALL_FAILED_VERSION_DOWNGRADE",
     "设备上的版本比要装的更新，当前不允许降级",
     "勾选“允许降级”后重试，或换一个更新的安装包", "retry_downgrade"),
    ("INSTALL_FAILED_INSUFFICIENT_STORAGE",
     "设备存储空间不足",
     "到设备上清理存储空间后重试", "free_space"),
    ("INSTALL_FAILED_ALREADY_EXISTS",
     "设备上已安装该应用，且未勾选覆盖安装",
     "勾选“覆盖安装”后重试", "retry_replace"),
    ("INSTALL_FAILED_UPDATE_INCOMPATIBLE",
     "签名冲突：要装的包与设备上已装包的签名不一致",
     "先卸载设备上的旧版应用再安装（会丢失应用数据）", "uninstall_reinstall"),
    ("INSTALL_FAILED_SIGNATURE",
     "签名冲突：要装的包与设备上已装包的签名不一致",
     "先卸载设备上的旧版应用再安装（会丢失应用数据）", "uninstall_reinstall"),
    ("INSTALL_FAILED_USER_RESTRICTED",
     "手机拦截了 USB 安装（MIUI / OPPO 等常见）",
     "在手机上开启“USB 安装”权限，或在安装提示弹窗上点允许后重试", "authorize"),
    ("INSTALL_FAILED_TEST_ONLY",
     "这是一个测试包，当前不允许安装测试包",
     "勾选“测试包”后重试", "retry_test_only"),
    ("INSTALL_FAILED_INVALID_APK",
     "APK 文件无效或已损坏",
     "重新下载 / 重新导出 APK 后重试", "replace_apk"),
    ("INSTALL_FAILED_NO_MATCHING_ABIS",
     "APK 的架构与设备不匹配",
     "换一个与设备架构匹配的 APK（arm64-v8a / armeabi-v7a）", "replace_apk"),
    ("INSTALL_FAILED_OLDER_SDK",
     "APK 要求的 Android 版本高于设备系统版本",
     "换一个支持该设备 Android 版本的 APK", "replace_apk"),
    ("INSTALL_FAILED_DUPLICATE_PACKAGE",
     "设备上已存在同包名应用",
     "勾选“覆盖安装”后重试，或先卸载旧版", "retry_replace"),
    ("INSTALL_FAILED_CONTAINER_ERROR",
     "安装容器错误（多为存储或系统异常）",
     "重启设备后重试", "retry"),
    ("INSTALL_PARSE_FAILED",
     "APK 解析失败（文件可能损坏或不完整）",
     "重新下载 / 重新导出 APK 后重试", "replace_apk"),
    ("device offline",
     "设备已离线",
     "重新插拔 USB 线，或重连 WiFi 后重试", "reconnect"),
    ("device not found",
     "安装中途设备断开，未找到设备",
     "重新插拔 USB 线，或重连 WiFi 后重试", "reconnect"),
    ("no devices",
     "没有连接的设备",
     "确认设备已连接并处于在线状态后重试", "reconnect"),
    ("no devices/emulators found",
     "没有连接的设备",
     "确认设备已连接并处于在线状态后重试", "reconnect"),
    ("unauthorized",
     "设备未授权：手机上还没点“允许 USB 调试”",
     "在手机弹窗上点“允许 USB 调试”后重试", "authorize"),
    ("INSTALL_FAILED",
     "安装失败",
     "查看详情里的 adb 原文，或改用 FTP 推包后在手机上手动安装", "switch_ftp"),
]

_DEVICE_TRANSLATIONS: list[tuple[str, str, str]] = [
    ("unauthorized", "设备未授权：请在手机上点“允许 USB 调试”",
     "在手机弹窗上点允许，然后点刷新设备"),
    ("offline", "设备离线", "重新插拔 USB 线，或重连 WiFi"),
    ("no devices", "没有连接的设备", "插上 USB 线或连接 WiFi 设备"),
    ("server version mismatch", "电脑上有多个 adb 在打架",
     "关掉其他手机助手，或在设置里指定 adb 路径"),
    ("cannot connect", "连不上设备", "确认手机与电脑在同一 WiFi，设备已开启无线调试"),
    ("Connection refused", "连接被拒绝：设备 FTP/ADB 服务可能没开",
     "确认设备端服务已开启，端口正确"),
    ("No route to host", "找不到该设备（不在同一网络）",
     "确认手机与电脑连同一 WiFi"),
]


def _match(table, raw: str):
    raw_low = raw.lower()
    for row in table:
        key = row[0]
        if key.lower() in raw_low:
            return row[1:]
    return None


def translate_install_failure(raw_output: str) -> InstallFailed:
    """把 adb install 的原文翻译成人话 + 下一步 + 推荐动作（S3）。原文存 raw_output。"""
    raw = (raw_output or "").strip()
    hit = _match(_INSTALL_TRANSLATIONS, raw)
    if hit:
        reason, advice, action = hit
    else:
        reason, advice, action = ("安装失败",
                                  "查看详情里的 adb 原文，或改用 FTP 推包后在手机上手动安装",
                                  "switch_ftp")
    # 提取 Failure [CODE] 作为 code
    m = re.search(r"Failure\s*\[([A-Z0-9_]+)\]", raw)
    code = m.group(1) if m else ""
    message = f"{reason}。{advice}" if advice else reason
    return InstallFailed(message, raw_output=raw, code=code, action=action)


def classify_install_failure(raw_output: str) -> dict:
    """S3：只做分类不抛异常，供 UI/历史直接取 (reason, advice, action, code)。"""
    exc = translate_install_failure(raw_output)
    return {"reason": exc.message, "action": exc.action,
            "action_label": exc.action_label, "code": exc.code,
            "raw_output": exc.raw_output}


def translate_device_error(raw_output: str) -> str:
    """设备连接类错误的翻译（一句话）。无匹配时返回通用人话，不泄漏英文原文。"""
    raw = (raw_output or "").strip()
    hit = _match(_DEVICE_TRANSLATIONS, raw)
    if hit:
        reason, advice = hit
        return f"{reason}。{advice}"
    return "设备连接失败。请确认设备已连接并处于在线状态，详情见日志"


def translate_pairing_failure(raw_output: str) -> str:
    raw = (raw_output or "").strip()
    low = raw.lower()
    if "wrong" in low and "pair" in low:
        return "配对码错误或已过期。请在手机无线调试页重新生成配对码后重试"
    if "timeout" in low or "timed out" in low or "超时" in low:
        return "配对超时：手机无线调试页可能已关闭，或配对码已过期。请确认手机与电脑在同一 WiFi，且无线调试页保持打开后重试"
    if "failed to pair" in low or "could not pair" in low:
        return "配对失败。请确认手机与电脑在同一 WiFi，且无线调试页保持打开"
    if not raw:
        return "配对超时。请确认手机无线调试页保持打开，且在同一 WiFi"
    return "配对失败。请确认手机与电脑在同一 WiFi，且无线调试页保持打开（详情见日志）"
