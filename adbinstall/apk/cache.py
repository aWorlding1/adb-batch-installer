"""APK 元数据缓存：key=(绝对路径, 大小, mtime_ns)，内存 + 磁盘 JSON。

P2-8：put 防抖写盘（1s 内多次 put 只写一次）；icon_bytes 以 base64
随缓存往返，不再丢失（超过 512KB 的图标不进缓存）。
"""
from __future__ import annotations

import base64
import json
import threading
import time
from pathlib import Path

from ..logging_setup import default_log_dir, get_logger
from ..models import ApkInfo, ParseStatus
from .parser import ICON_MAX_BYTES

log = get_logger(__name__)

_SAVE_DEBOUNCE_SECONDS = 1.0


class ApkCache:
    def __init__(self, cache_file: Path | None = None):
        self.cache_file = Path(cache_file) if cache_file else (
            default_log_dir().parent / "apk_meta_cache.json")
        self._lock = threading.RLock()
        self._mem: dict[str, dict] = {}
        self._dirty = False
        self._last_save = 0.0
        self._save_timer: threading.Timer | None = None
        self._load_disk()

    def _load_disk(self) -> None:
        try:
            if self.cache_file.exists():
                data = json.loads(self.cache_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._mem = data
        except Exception:  # noqa: BLE001
            self._mem = {}

    def _save_disk(self) -> None:
        with self._lock:
            self._save_disk_locked()

    def _save_disk_locked(self) -> None:
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._mem, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.cache_file)
            self._last_save = time.monotonic()
            self._dirty = False
        except Exception as exc:  # noqa: BLE001
            log.debug("APK 缓存写盘失败：%s", exc)

    def _schedule_save(self) -> None:
        """防抖：距上次写盘不足 1s 时延后写，否则立即写。"""
        now = time.monotonic()
        if now - self._last_save >= _SAVE_DEBOUNCE_SECONDS:
            self._save_disk()
            return
        if self._save_timer is not None and self._save_timer.is_alive():
            return
        self._dirty = True
        timer = threading.Timer(_SAVE_DEBOUNCE_SECONDS, self.flush)
        timer.daemon = True
        self._save_timer = timer
        timer.start()

    def flush(self) -> None:
        """立即把脏数据写盘（退出/测试时调）。"""
        with self._lock:
            if not self._dirty and self._save_timer is None:
                return
            self._save_disk()

    @staticmethod
    def _key(path: Path) -> tuple[str, dict]:
        st = path.stat()
        return f"{path.resolve()}|{st.st_size}|{st.st_mtime_ns}", {
            "size": st.st_size, "mtime_ns": st.st_mtime_ns}

    def get(self, path: str | Path) -> ApkInfo | None:
        p = Path(path)
        try:
            key, _meta = self._key(p)
        except OSError:
            return None
        with self._lock:
            entry = self._mem.get(key)
        if not entry:
            return None
        icon_bytes = None
        encoded = entry.get("icon_bytes_b64")
        if encoded:
            try:
                icon_bytes = base64.b64decode(encoded)
            except Exception:  # noqa: BLE001
                icon_bytes = None
        apk = ApkInfo(path=str(p), file_name=p.name, file_size=entry.get("file_size", 0),
                      package_name=entry.get("package_name"),
                      app_name=entry.get("app_name"),
                      version_name=entry.get("version_name"),
                      version_code=entry.get("version_code"),
                      min_sdk=entry.get("min_sdk"),
                      target_sdk=entry.get("target_sdk"),
                      icon_bytes=icon_bytes,
                      parse_status=ParseStatus(entry.get("parse_status", "FAILED")),
                      parse_error=entry.get("parse_error", ""),
                      # M7/M8：签名、权限、架构、分包信息随缓存往返
                      signature_sha256=entry.get("signature_sha256"),
                      permissions=list(entry.get("permissions") or []),
                      abis=list(entry.get("abis") or []),
                      is_split=bool(entry.get("is_split", False)),
                      split_kind=entry.get("split_kind"),
                      split_apks=list(entry.get("split_apks") or []))
        return apk

    def put(self, apk: ApkInfo) -> None:
        p = Path(apk.path)
        try:
            key, _meta = self._key(p)
        except OSError:
            return
        entry = {"file_size": apk.file_size, "package_name": apk.package_name,
                 "app_name": apk.app_name, "version_name": apk.version_name,
                 "version_code": apk.version_code, "min_sdk": apk.min_sdk,
                 "target_sdk": apk.target_sdk,
                 "parse_status": apk.parse_status.value,
                 "parse_error": apk.parse_error,
                 # M7/M8
                 "signature_sha256": apk.signature_sha256,
                 "permissions": list(apk.permissions or []),
                 "abis": list(apk.abis or []),
                 "is_split": apk.is_split,
                 "split_kind": apk.split_kind,
                 "split_apks": list(apk.split_apks or [])}
        if apk.icon_bytes and len(apk.icon_bytes) <= ICON_MAX_BYTES:
            entry["icon_bytes_b64"] = base64.b64encode(apk.icon_bytes).decode("ascii")
        with self._lock:
            self._mem[key] = entry
            self._dirty = True
        self._schedule_save()

    def clear(self) -> None:
        with self._lock:
            self._mem.clear()
            self._dirty = True
        self._save_disk()
