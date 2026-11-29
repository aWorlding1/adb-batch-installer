"""FTP 端点配置存取：跟设备绑定（key=IP:端口），全局只存默认值。

密码默认不保存；只有用户勾选“记住密码”时才写入 settings 的 ftp_endpoints。
"""
from __future__ import annotations

from ..models import FtpEndpoint


def endpoint_from_dict(key: str, data: dict) -> FtpEndpoint:
    host, _, port = key.rpartition(":")
    return FtpEndpoint(
        host=data.get("host", host),
        port=int(data.get("port", port or 2121)),
        username=data.get("username", "anonymous"),
        password=data.get("password", ""),
        remote_dir=data.get("remote_dir", ""),
        passive=bool(data.get("passive", True)),
        auth_required=bool(data.get("auth_required", False)),
        remark=data.get("remark", ""),
    )


def endpoint_to_dict(ep: FtpEndpoint, remember_password: bool = False) -> dict:
    d = {"host": ep.host, "port": ep.port, "username": ep.username,
         "remote_dir": ep.remote_dir, "passive": ep.passive,
         "auth_required": ep.auth_required, "remark": ep.remark}
    if remember_password and ep.password:
        d["password"] = ep.password
    return d


def load_endpoints(raw: dict | None) -> dict[str, FtpEndpoint]:
    out: dict[str, FtpEndpoint] = {}
    for key, data in (raw or {}).items():
        if isinstance(data, dict):
            try:
                out[key] = endpoint_from_dict(key, data)
            except Exception:  # noqa: BLE001 - 单条坏配置不毁全部
                continue
    return out


def save_endpoints(endpoints: dict[str, FtpEndpoint],
                   remember_password: bool = False) -> dict:
    return {key: endpoint_to_dict(ep, remember_password)
            for key, ep in endpoints.items()}
