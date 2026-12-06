"""局域网 FTP 扫描：线程池 64 并发、单点 TCP 超时 0.5s、先 2121 后 21。

三级确认：TCP 通 -> 220 banner -> 匿名登录；530 标 auth_required=True。
网段默认自动取本机网段（P1-3：读真实掩码，不再默认 /24），
取不到回落 192.168.101.0/24。扫 .1-.254（跳过本机 IP），可取消，结果批量回传。
目标：254 地址 3-6 秒。

M9：扫描缓存（host:port -> last_seen，默认 10 分钟）。scan_with_cache()
先快速确认缓存里的 IP 还在不在，再全扫补新；缓存只加速已知设备，
绝不能只扫缓存——全扫始终执行。
"""
from __future__ import annotations

import ftplib
import ipaddress
import json
import re
import socket
import subprocess
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from ..logging_setup import get_logger
from ..models import DeviceInfo, FtpScanResult
from ..utils import parse_subnet

log = get_logger(__name__)

DEFAULT_PORTS = (2121, 21)
# v5 M6：已知 FTP 端口 = 默认扫描端口（同一份列表，不再两处各写一份）。
# 端点回落（ftp_engine.endpoint_for）与扫描共用 get_default_scan_ports()，
# 自定义端口列表改一处，两处都生效。
KNOWN_FTP_PORTS = frozenset(DEFAULT_PORTS)
DEFAULT_WORKERS = 64
DEFAULT_TCP_TIMEOUT = 0.5
BANNER_TIMEOUT = 1.5
FALLBACK_SUBNET = "192.168.101.0/24"
DEFAULT_CACHE_TTL_SECONDS = 600  # M9：10 分钟
# v6 新 P2-19：端口数超过该值即给耗时提示（不设硬上限）。
SCAN_PORTS_WARN_COUNT = 5


def estimate_scan_seconds(host_count: int, port_count: int,
                          workers: int = DEFAULT_WORKERS,
                          tcp_timeout: float = DEFAULT_TCP_TIMEOUT) -> float:
    """v6 新 P2-19：扫描耗时估算（秒，最坏情况）。

    估算式：主机数 × 端口数 × 单点超时 / 并发线程数。只用于给用户
    “端口太多会很慢”的提示，不作精确计时。
    """
    hosts = max(0, int(host_count or 0))
    ports = max(0, int(port_count or 0))
    w = max(1, int(workers or 1))
    return hosts * ports * max(0.0, float(tcp_timeout or 0.0)) / w


def scan_ports_warning(ports, host_count: int = 254,
                       workers: int = DEFAULT_WORKERS,
                       tcp_timeout: float = DEFAULT_TCP_TIMEOUT) -> str | None:
    """v6 新 P2-19：端口数超 5 个时返回耗时提示文案，否则返回 None。

    供设置页/扫描开始时显示（核心只给文案，UI 侧决定放哪）。
    """
    n = len(list(ports or []))
    if n <= SCAN_PORTS_WARN_COUNT:
        return None
    est = estimate_scan_seconds(host_count, n, workers, tcp_timeout)
    return (f"扫描端口共 {n} 个，超过 {SCAN_PORTS_WARN_COUNT} 个："
            f"最坏耗时约 {est:.0f} 秒（{host_count} 台主机 × {n} 端口），"
            "建议只保留常用的几个端口")


def get_default_scan_ports(settings=None) -> tuple[int, ...]:
    """v5 M6：扫描端口列表的唯一来源——设置里的 ftp_scan_ports。

    settings 为 None 时读 SettingsStore（失败回落 DEFAULT_PORTS）；
    设置里端口全非法/为空时 Settings.clamp 已回落默认，这里再兜底一次。

    v6 G-12（新 P2-20）：float 与 bool 显式拒绝并记 warning，
    与 config.Settings.clamp 同款口径（不做 int() 静默截断）。
    """
    ports = None
    if settings is not None:
        ports = getattr(settings, "ftp_scan_ports", None)
    else:
        try:
            from ..config import SettingsStore
            ports = SettingsStore().load().ftp_scan_ports
        except Exception:  # noqa: BLE001 - 设置读不到就用默认端口
            ports = None
    clean: list[int] = []
    for p in (ports or []):
        if isinstance(p, bool):
            log.warning("扫描端口 %r 是布尔值，已忽略", p)
            continue
        if isinstance(p, float):
            log.warning("扫描端口 %r 是浮点数，已忽略（不做静默截断）", p)
            continue
        try:
            n = int(p)
        except (TypeError, ValueError):
            continue
        if 1 <= n <= 65535 and n not in clean:
            clean.append(n)
    return tuple(clean) if clean else DEFAULT_PORTS


# ---------------------------------------------------------------------------
# M2 v4：socket/编码导入预热——段错误根因修复（核心层）
# ---------------------------------------------------------------------------
# v3 只在 Qt 适配器（qt_app/core_adapter.py 的 _warm_up_socket）里做了单侧
# 预热，Tk/CLI 走同一核心扫描时会重撞。根因：扫描线程池里第一次调
# socket.create_connection/getaddrinfo 会懒加载 encodings，若撞上调用线程
# 的 GC 可能段错误。修法：线程池创建前先在调用线程做一次 getaddrinfo，
# 把懒加载提前做掉；同时把同一预热挂到线程池 initializer 上当第二道防线。
# Qt/Tk/CLI 三路都走 scan_subnet/scan_with_cache 即自动受益；核心不 import
# Qt/Tk。只做一次，失败也不影响扫描（预热失败就按原路跑）。
_SOCKET_WARMUP_LOCK = threading.Lock()
_SOCKET_WARMED_UP = False


def warm_up_socket() -> None:
    """在调用线程预热 socket/getaddrinfo 的懒加载导入（幂等，只做一次）。"""
    global _SOCKET_WARMED_UP
    with _SOCKET_WARMUP_LOCK:
        if _SOCKET_WARMED_UP:
            return
        _SOCKET_WARMED_UP = True
    try:
        import encodings  # noqa: F401  (触发 encodings 包初始化)
        import encodings.idna  # noqa: F401  (getaddrinfo 内部会用到)
        socket.getaddrinfo("127.0.0.1", 2121)
    except Exception as exc:  # noqa: BLE001
        log.debug("socket 预热失败（不影响扫描）：%s", exc)


def _thread_warmup_initializer() -> None:
    """线程池 initializer：每个工作线程开始前也跑一次预热（已预热过即空操作）。"""
    warm_up_socket()


# ---------------------------------------------------------------------------
# P1-3：真实掩码 / 多网卡
# ---------------------------------------------------------------------------
def _prefix_from_mask(mask: str) -> int | None:
    try:
        return ipaddress.IPv4Network(f"0.0.0.0/{mask}", strict=False).prefixlen
    except ValueError:
        return None


def _interfaces_from_ipconfig() -> list[tuple[str, int, str]]:
    """Windows：解析 ipconfig（IPv4 Address + Subnet Mask 成对出现）。"""
    out: list[tuple[str, int, str]] = []
    try:
        res = subprocess.run(["ipconfig"], capture_output=True, timeout=10)
        text = res.stdout.decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return out
    current_name = ""
    current_ip: str | None = None
    for line in text.splitlines():
        if line and not line.startswith((" ", "\t")) and ":" in line:
            current_name = line.split(":")[0].strip()
            current_ip = None
        m_ip = re.search(r"IPv4 Address[^:]*:\s*([\d.]+)", line)
        if m_ip:
            current_ip = m_ip.group(1)
        m_mask = re.search(r"Subnet Mask[^:]*:\s*([\d.]+)", line)
        if m_mask and current_ip:
            prefix = _prefix_from_mask(m_mask.group(1))
            if prefix is not None:
                out.append((current_ip, prefix, current_name))
            current_ip = None
    return out


def _interfaces_from_ip_addr() -> list[tuple[str, int, str]]:
    """Linux/macOS：解析 `ip addr`（inet x.x.x.x/prefix dev name）。"""
    out: list[tuple[str, int, str]] = []
    for cmd in (["ip", "addr"], ["ifconfig"]):
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=10)
        except Exception:  # noqa: BLE001
            continue
        text = res.stdout.decode("utf-8", errors="replace")
        for m in re.finditer(r"inet\s+(\d+\.\d+\.\d+\.\d+)/(\d+).*?(?:dev\s+(\S+))?", text):
            out.append((m.group(1), int(m.group(2)), m.group(3) or ""))
        if out:
            return out
    return out


def _interfaces_from_ioctl() -> list[tuple[str, int, str]]:
    """Linux 兜底：socket ioctl SIOCGIFADDR/SIOCGIFNETMASK 枚举网卡。"""
    out: list[tuple[str, int, str]] = []
    try:
        import fcntl
        import struct
    except ImportError:
        return out
    SIOCGIFADDR = 0x8915
    SIOCGIFNETMASK = 0x891B
    try:
        names = [n for n, _ in socket.if_nameindex()]
    except OSError:
        return out
    for name in names:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                packed = struct.pack("256s", name.encode()[:15])
                ip = socket.inet_ntoa(fcntl.ioctl(s.fileno(), SIOCGIFADDR, packed)[20:24])
                mask = socket.inet_ntoa(fcntl.ioctl(s.fileno(), SIOCGIFNETMASK, packed)[20:24])
            finally:
                s.close()
        except OSError:
            continue
        prefix = _prefix_from_mask(mask)
        if prefix is not None:
            out.append((ip, prefix, name))
    return out


def list_local_interfaces() -> list[tuple[str, int, str]]:
    """列出本机 IPv4 接口：[(ip, 前缀长度, 接口名)]，排除回环。"""
    ifaces: list[tuple[str, int, str]] = []
    for getter in (_interfaces_from_ip_addr, _interfaces_from_ipconfig,
                   _interfaces_from_ioctl):
        try:
            ifaces = getter()
        except Exception:  # noqa: BLE001
            ifaces = []
        if ifaces:
            break
    out = []
    seen: set[str] = set()
    for ip, prefix, name in ifaces:
        if ip.startswith("127.") or ip in seen:
            continue
        seen.add(ip)
        out.append((ip, prefix, name))
    return out


def list_local_subnets() -> list[str]:
    """多网卡时供用户选的网段列表（CIDR）。"""
    subnets = []
    for ip, prefix, _name in list_local_interfaces():
        try:
            net = ipaddress.IPv4Network(f"{ip}/{prefix}", strict=False)
            subnets.append(str(net))
        except ValueError:
            continue
    return subnets


def local_subnet(interface_ip: str | None = None) -> str:
    """自动取本机网段：默认路由接口的真实掩码；取不到回落 /24 再回落默认网段。

    interface_ip：多网卡时指定用哪个接口的 IP，None 则用默认路由接口。
    """
    try:
        # 默认路由接口的 IP（UDP connect 不发真实流量）
        default_ip = None
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            default_ip = s.getsockname()[0]
        finally:
            s.close()
        want = interface_ip or default_ip
        for ip, prefix, _name in list_local_interfaces():
            if want is not None and ip == want:
                net = ipaddress.IPv4Network(f"{ip}/{prefix}", strict=False)
                return str(net)
        if want:
            # 接口列表里没找到该 IP：至少用它的前三段拼 /24，不静默扫错网段
            parts = want.split(".")
            if len(parts) == 4:
                log.warning("接口 %s 不在接口列表里，按 /24 估算网段", want)
                return f"{parts[0]}.{parts[1]}.{parts[2]}.0/24"
    except Exception as exc:  # noqa: BLE001
        log.debug("取本机网段失败，回落 %s：%s", FALLBACK_SUBNET, exc)
    return FALLBACK_SUBNET


def local_ip() -> str | None:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# M9：扫描缓存
# ---------------------------------------------------------------------------
class ScanCache:
    """host:port -> FtpScanResult + last_seen。只加速已知设备，绝不代替全扫。

    cache_file 为 None 时只放内存；传入路径时落盘（JSON），下次启动仍可用。
    """

    def __init__(self, cache_file: str | Path | None = None,
                 ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS):
        self.cache_file = Path(cache_file) if cache_file else None
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._entries: dict[str, FtpScanResult] = {}
        self._load_disk()

    def _load_disk(self) -> None:
        if not self.cache_file:
            return
        try:
            if self.cache_file.exists():
                data = json.loads(self.cache_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for key, item in data.items():
                        if isinstance(item, dict):
                            self._entries[key] = FtpScanResult(
                                host=item.get("host", key.rsplit(":", 1)[0]),
                                port=int(item.get("port", key.rsplit(":", 1)[-1] or 2121)),
                                banner=item.get("banner", ""),
                                auth_required=bool(item.get("auth_required", False)),
                                matched_device_id=item.get("matched_device_id"),
                                first_seen_at=float(item.get("first_seen_at", 0) or 0),
                                last_seen_at=float(item.get("last_seen_at", 0) or 0))
        except Exception:  # noqa: BLE001
            self._entries = {}

    def _save_disk(self) -> None:
        if not self.cache_file:
            return
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {k: {"host": v.host, "port": v.port, "banner": v.banner,
                           "auth_required": v.auth_required,
                           "matched_device_id": v.matched_device_id,
                           "first_seen_at": v.first_seen_at,
                           "last_seen_at": v.last_seen_at}
                       for k, v in self._entries.items()}
            tmp = self.cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.cache_file)
        except Exception as exc:  # noqa: BLE001
            log.debug("扫描缓存写盘失败：%s", exc)

    def put(self, result: FtpScanResult) -> None:
        result.last_seen_at = time.time()
        with self._lock:
            self._entries[result.key] = result
        self._save_disk()

    def put_many(self, results: list[FtpScanResult]) -> None:
        now = time.time()
        with self._lock:
            for r in results:
                r.last_seen_at = now
                self._entries[r.key] = r
        self._save_disk()

    def get_fresh(self, now: float | None = None) -> list[FtpScanResult]:
        """TTL 内的缓存条目（未过期的已知设备）。"""
        now = now if now is not None else time.time()
        with self._lock:
            return [r for r in self._entries.values()
                    if now - r.last_seen_at <= self.ttl_seconds]

    def prune(self) -> int:
        now = time.time()
        with self._lock:
            stale = [k for k, v in self._entries.items()
                     if now - v.last_seen_at > self.ttl_seconds]
            for k in stale:
                del self._entries[k]
        if stale:
            self._save_disk()
        return len(stale)


# ---------------------------------------------------------------------------
# 探针（三级确认）
# ---------------------------------------------------------------------------
def _read_banner(sock: socket.socket) -> str:
    """banner 读失败重试一次（P1-4：架构 §9.2 要求）。"""
    last_exc: OSError | None = None
    for _ in range(2):
        try:
            sock.settimeout(BANNER_TIMEOUT)
            data = sock.recv(1024)
            return data.decode("utf-8", errors="replace").strip()
        except OSError as exc:
            last_exc = exc
    if last_exc is not None:
        log.debug("读 banner 失败（已重试 1 次）：%s", last_exc)
    return ""


def _probe_host(host: str, ports: tuple[int, ...],
                tcp_timeout: float) -> FtpScanResult | None:
    """三级确认。返回 FtpScanResult 或 None（不是 FTP）。

    P1-4：任一端口的登录/验证失败只放弃该端口，继续试下一端口，
    不再直接 return None 漏扫整台设备。
    """
    for port in ports:
        t0 = time.monotonic()
        try:
            sock = socket.create_connection((host, port), timeout=tcp_timeout)
        except OSError:
            continue  # 该端口未开，试下一个端口
        banner = ""
        try:
            banner = _read_banner(sock)
            if not banner.startswith("220"):
                # 端口开着但不是 FTP（如路由器管理口），试下一个端口
                continue
        finally:
            try:
                sock.close()
            except OSError:
                pass
        # Level 3：匿名登录
        ftp = ftplib.FTP()
        try:
            ftp.connect(host, port, timeout=BANNER_TIMEOUT)
            try:
                ftp.login("anonymous", "anonymous@example.com")
                auth_required = False
            except ftplib.error_perm as exc:
                if "530" in str(exc):
                    auth_required = True
                else:
                    # 非 530 的登录拒绝：该端口不是目标 FTP，试下一个端口
                    continue
            return FtpScanResult(host=host, port=port, banner=banner,
                                 auth_required=auth_required,
                                 rtt_ms=(time.monotonic() - t0) * 1000)
        except ftplib.error_perm:
            continue
        except Exception as exc:  # noqa: BLE001
            log.debug("验证 %s:%s 失败：%s", host, port, exc)
            continue
        finally:
            try:
                ftp.quit()
            except Exception:  # noqa: BLE001
                try:
                    ftp.close()
                except Exception:  # noqa: BLE001
                    pass
    return None


# ---------------------------------------------------------------------------
# v6 M7/S5：扫描去重（指纹合并）与已知设备钉住
# ---------------------------------------------------------------------------
def _result_to_dict(result: FtpScanResult) -> dict:
    return {
        "host": result.host, "port": result.port, "banner": result.banner,
        "auth_required": result.auth_required,
        "matched_device_id": result.matched_device_id,
        "first_seen_at": result.first_seen_at,
        "last_seen_at": result.last_seen_at, "rtt_ms": result.rtt_ms,
        "ips": list(result.ips or []),
        "known": bool(result.known),
        "ip_changed_from": result.ip_changed_from or "",
    }


def _dict_to_result(data: dict) -> FtpScanResult:
    return FtpScanResult(
        host=str(data.get("host") or ""),
        port=int(data.get("port") or 2121),
        banner=str(data.get("banner") or ""),
        auth_required=bool(data.get("auth_required", False)),
        matched_device_id=data.get("matched_device_id"),
        first_seen_at=float(data.get("first_seen_at") or 0),
        last_seen_at=float(data.get("last_seen_at") or 0),
        rtt_ms=data.get("rtt_ms"),
        ips=[str(ip) for ip in (data.get("ips") or [])],
        known=bool(data.get("known", False)),
        ip_changed_from=str(data.get("ip_changed") or {}).get("from", "")
        if isinstance(data.get("ip_changed"), dict)
        else str(data.get("ip_changed_from") or ""))


def _merge_scan_results(results: list[FtpScanResult]) -> list[FtpScanResult]:
    """v6 M7：对扫描结果做指纹合并（同设备双 IP 并成一行，保留 ips）。

    指纹不一致/取不到时不合并，原样返回。合并是幂等的，多次调用结果不变。
    """
    from ..core.scan_dedup import merge_scan_results
    merged = merge_scan_results([_result_to_dict(r) for r in results])
    return [_dict_to_result(d) for d in merged]


def _pin_known_results(results: list[FtpScanResult],
                       known: list[FtpScanResult]) -> list[FtpScanResult]:
    """v6 S5：缓存里的已知设备置顶并标 known，换 IP 的带 ip_changed 提示。"""
    from ..core.scan_dedup import pin_known_devices
    pinned = pin_known_devices(
        [_result_to_dict(r) for r in results],
        [_result_to_dict(r) for r in known])
    return [_dict_to_result(d) for d in pinned]


def scan_subnet(subnet: str, ports: tuple[int, ...] | None = None,
                workers: int = DEFAULT_WORKERS, tcp_timeout: float = DEFAULT_TCP_TIMEOUT,
                cancel_event: threading.Event | None = None,
                on_result=None, on_progress=None,
                adb_devices: list[DeviceInfo] | None = None,
                batch_size: int = 10, batch_interval: float = 0.2
                ) -> list[FtpScanResult]:
    """扫描一个网段。on_result 批量回传（每攒 batch_size 条或 batch_interval 秒）。

    ports 为 None 时读设置里的 ftp_scan_ports（v5 M6）。
    adb_devices：用于按 IP 关联 ADB 设备，显示型号；对不上写“未识别设备”
    （关联只在展示层，这里只填 matched_device_id）。
    v6 M7：返回前按指纹合并（同设备双 IP 并成一行，ips 里两个 IP 都可见）。
    v6 新 P2-19：端口数超 5 个时记一条耗时提示日志。
    """
    if ports is None:
        ports = get_default_scan_ports()
    warm_up_socket()  # M2 v4：线程池创建前在调用线程预热（Qt/Tk/CLI 同一路受益）
    hosts = parse_subnet(subnet)
    # v6 新 P2-19：端口数超 5 个时记一条耗时提示日志。
    warn = scan_ports_warning(ports, host_count=len(hosts),
                              workers=workers, tcp_timeout=tcp_timeout)
    if warn:
        log.warning("%s", warn)
    own_ip = local_ip()
    hosts = [h for h in hosts if h != own_ip]  # 跳过本机 IP
    total = len(hosts)
    results: list[FtpScanResult] = []
    seen: set[str] = set()
    lock = threading.Lock()
    scanned = [0]
    batch: list[FtpScanResult] = []
    last_flush = [time.monotonic()]

    def _flush(force: bool = False) -> None:
        if not on_result:
            return
        now = time.monotonic()
        if batch and (force or len(batch) >= batch_size
                      or now - last_flush[0] >= batch_interval):
            on_result(list(batch))
            batch.clear()
            last_flush[0] = now

    def _check(host: str):
        if cancel_event is not None and cancel_event.is_set():
            return
        res = _probe_host(host, ports, tcp_timeout)
        with lock:
            scanned[0] += 1
            if res is not None and res.key not in seen:
                seen.add(res.key)
                if adb_devices:
                    for d in adb_devices:
                        ips = [d.wifi_ip] if d.wifi_ip else []
                        ips += d.wifi_ips or []
                        dev_ip = d.id.split(":")[0] if ":" in d.id else ""
                        if res.host in ips or res.host == dev_ip:
                            res.matched_device_id = d.id
                            break
                results.append(res)
                batch.append(res)
                _flush()
            if on_progress:
                on_progress(scanned[0], total, len(results))

    with ThreadPoolExecutor(max_workers=workers,
                           initializer=_thread_warmup_initializer) as ex:
        futs = [ex.submit(_check, h) for h in hosts]
        for f in futs:
            if cancel_event is not None and cancel_event.is_set():
                ex.shutdown(wait=False, cancel_futures=True)
                break
            try:
                f.result()
            except Exception as exc:  # noqa: BLE001
                log.debug("扫描探针异常：%s", exc)
    _flush(force=True)
    if on_progress:
        on_progress(scanned[0], total, len(results))
    # v6 M7：返回前按指纹合并（同设备双 IP 并成一行，ips 里两个 IP 都可见）。
    return _merge_scan_results(results)


def scan_with_cache(subnet: str, cache: ScanCache,
                    ports: tuple[int, ...] | None = None,
                    workers: int = DEFAULT_WORKERS,
                    tcp_timeout: float = DEFAULT_TCP_TIMEOUT,
                    cancel_event: threading.Event | None = None,
                    on_result=None, on_progress=None,
                    adb_devices: list[DeviceInfo] | None = None
                    ) -> list[FtpScanResult]:
    """M9 两段扫描：先快速确认缓存里的 IP 还在不在，再全扫补新。

    阶段 1：并发探缓存条目（TTL 内），确认的立即经 on_result 回传；
    阶段 2：始终全扫一次（缓存绝不能代替全扫），新设备实时追加。
    返回去重后的全部结果，并把结果写回缓存。
    ports 为 None 时读设置里的 ftp_scan_ports（v5 M6）。

    P2-16：阶段一逐条确认、每条之间检查取消标志；取消时立即返回已确认
    的部分结果（已确认的不丢），不再等全部缓存条目探完，也不再进阶段二。

    v6 M7/S5：返回前按指纹合并（双 IP 并成一行），再把缓存里的已知设备
    置顶标 known；换 IP 被认出的设备带 ip_changed_from（供 UI 提示）。
    """
    if ports is None:
        ports = get_default_scan_ports()
    warm_up_socket()  # M2 v4：线程池创建前在调用线程预热
    cached = cache.get_fresh()
    confirmed: list[FtpScanResult] = []
    if cached and not (cancel_event is not None and cancel_event.is_set()):
        def _confirm(entry: FtpScanResult) -> FtpScanResult | None:
            res = _probe_host(entry.host, (entry.port,), tcp_timeout)
            if res is not None:
                res.first_seen_at = entry.first_seen_at
                if adb_devices:
                    for d in adb_devices:
                        ips = ([d.wifi_ip] if d.wifi_ip else []) + (d.wifi_ips or [])
                        dev_ip = d.id.split(":")[0] if ":" in d.id else ""
                        if res.host in ips or res.host == dev_ip:
                            res.matched_device_id = d.id
                            break
                return res
            return None

        # 逐条确认：每完成一条就收一条、每轮都检查取消，不用 ex.map 等全部。
        ex = ThreadPoolExecutor(max_workers=min(32, max(1, len(cached))),
                                initializer=_thread_warmup_initializer)
        pending = {ex.submit(_confirm, entry) for entry in cached}
        cancelled = False
        while pending:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            done, pending = wait(pending, timeout=0.05,
                                 return_when=FIRST_COMPLETED)
            for fut in done:
                try:
                    res = fut.result()
                except Exception as exc:  # noqa: BLE001
                    log.debug("缓存确认探针异常：%s", exc)
                    continue
                if res is not None:
                    confirmed.append(res)
                    if on_result:
                        on_result([res])
        # 取消：不等在途探针，立即返回已确认的部分结果（不丢）。
        ex.shutdown(wait=not cancelled, cancel_futures=cancelled)
        if cancelled:
            if confirmed:
                cache.put_many(confirmed)
                cache.prune()
            return confirmed
    if cancel_event is not None and cancel_event.is_set():
        # 阶段一结束、阶段二开始之间被取消：同样只返回已确认的，不再全扫。
        if confirmed:
            cache.put_many(confirmed)
            cache.prune()
        return confirmed
    confirmed_keys = {r.key for r in confirmed}
    phase2_on_result = None
    if on_result:
        def phase2_on_result(batch, _seen=confirmed_keys):
            fresh = [r for r in batch if r.key not in _seen]
            if fresh:
                on_result(fresh)
    full = scan_subnet(subnet, ports=ports, workers=workers, tcp_timeout=tcp_timeout,
                       cancel_event=cancel_event, on_result=phase2_on_result,
                       on_progress=on_progress, adb_devices=adb_devices)
    merged: dict[str, FtpScanResult] = {r.key: r for r in confirmed}
    for r in full:
        merged[r.key] = r
    results = list(merged.values())
    # v6 M7/S5：指纹合并已在 scan_subnet（阶段二）内做过；这里再对
    # 阶段一确认结果与阶段二结果一起合并一次（同设备两 IP 各走一段时），
    # 然后把缓存里的已知设备置顶标 known（换 IP 的带 ip_changed_from）。
    results = _merge_scan_results(results)
    results = _pin_known_results(results, cached)
    cache.put_many(results)
    cache.prune()
    return results
