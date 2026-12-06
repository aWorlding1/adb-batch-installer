"""FTP 客户端：ftplib 封装。

模式参考 winftpx-v2 ftp_client.py（已验证）：临时文件+改名、SIZE 校验、
REST 续传（不支持则退化重传并记日志）、真实字节进度回调（调用方节流）。
upload() 只返回最终远程名（str），绝不返回 tuple（v1 的 'can only concatenate' 教训）。

v3 关键修法：
- P0-1：改名绝不先删正式文件。正式文件存在时先把它改名到备份名，
  再把临时文件改名成正式名，失败则把备份改回来；改名失败正式文件还在。
- P0-2：服务端不支持 SIZE 时，传完无法校验 -> 抛 TransferOutcomeUncertain，
  引擎记为 UNVERIFIED（“未校验”），绝不报“已送达”。
- P1-16：临时名带随机后缀；同一任务多次传（取消/暂停后续传）用同一个后缀，
  由调用方通过 tmp_suffix 传入，续传探测只认本次任务的临时名。
- P2-12：REST 探测用 REST <n>（n>0），不用 REST 0。
"""
from __future__ import annotations

import ftplib
import io
import secrets
import threading
import time
from pathlib import Path

from ..errors import (FtpError, ResumeFallbackRequired, TransferCancelled,
                      TransferOutcomeUncertain)
from ..logging_setup import get_logger
from ..models import FtpEndpoint
from .diagnose import translate_ftp_error

log = get_logger(__name__)

BUFFER_SIZE = 65536
CONNECT_TIMEOUT = 5
COMMAND_TIMEOUT = 15
IDLE_TIMEOUT = 60
WRITE_PROBE_NAME = ".adb-installer-write-test"


class FtpConnection:
    """每 FTP 端点一个实例；ftplib 连接不是线程安全的，同一连接不跨线程共用。"""

    def __init__(self, endpoint: FtpEndpoint):
        self.endpoint = endpoint
        self.ftp: ftplib.FTP | None = None
        self.lock = threading.RLock()
        self.last_activity_at = 0.0
        self._abort_requested = False

    @property
    def connected(self) -> bool:
        return self.ftp is not None

    def connect(self) -> None:
        ep = self.endpoint
        try:
            ftp = ftplib.FTP()
            ftp.connect(ep.host, ep.port, timeout=CONNECT_TIMEOUT)
            ftp.timeout = COMMAND_TIMEOUT
            user = ep.username or "anonymous"
            pw = ep.password or "anonymous@example.com"
            ftp.login(user, pw)
            ftp.set_pasv(bool(ep.passive))
            self.ftp = ftp
            self.last_activity_at = time.monotonic()
            if ep.remote_dir:
                self._ensure_remote_dir(ep.remote_dir)
        except Exception as exc:  # noqa: BLE001
            raise translate_ftp_error(exc) from exc

    def _ensure_remote_dir(self, remote_dir: str) -> None:
        """CWD 探测，不存在则 MKD；建失败回落根目录并记日志。"""
        try:
            self.ftp.cwd(remote_dir)
        except ftplib.error_perm:
            try:
                self.ftp.mkd(remote_dir)
                self.ftp.cwd(remote_dir)
            except ftplib.error_perm as exc:
                log.warning("远程目录 %s 不可用，回落根目录：%s", remote_dir, exc)

    def ensure_connected(self) -> None:
        if self.ftp is None:
            self.connect()
            return
        if time.monotonic() - self.last_activity_at > IDLE_TIMEOUT:
            try:
                self.ftp.voidcmd("NOOP")
                self.last_activity_at = time.monotonic()
            except Exception:  # noqa: BLE001
                self.close()
                self.connect()

    def request_abort(self) -> None:
        self._abort_requested = True
        ftp = self.ftp
        if ftp is not None:
            try:
                ftp.sock.shutdown(2)  # type: ignore[union-attr]
            except Exception:  # noqa: BLE001
                pass

    def close(self) -> None:
        ftp, self.ftp = self.ftp, None
        if ftp is None:
            return
        try:
            ftp.quit()
        except Exception:  # noqa: BLE001
            try:
                ftp.close()
            except Exception:  # noqa: BLE001
                pass

    # -- 大小 / 续传探测 ---------------------------------------------------
    def remote_size(self, remote_name: str) -> int | None:
        try:
            return self.ftp.size(remote_name)  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            return None

    def supports_rest(self, offset: int = 1) -> bool:
        """P2-12：用 REST <n>（n>0）探测；有的服务端拒绝 REST 0 但支持 REST <n>。

        v6 S1 修正：标准服务端对 REST 回 350（“已接受断点”），不是 2xx；
        旧实现用 voidcmd（只认 2xx）会把所有标准服务端都判成“不支持
        REST”，续传路径成了死代码（v3 的续传测试也是因此空心通过：
        实际走的是删 .part 从头传）。改用 sendcmd，350 或 2xx 都算支持。
        """
        try:
            resp = self.ftp.sendcmd(f"REST {max(1, int(offset))}")  # type: ignore[union-attr]
            return resp.startswith("350") or resp[:1] == "2"
        except Exception:  # noqa: BLE001
            return False

    # -- 上传 -------------------------------------------------------------
    def upload(self, local_path: str | Path, remote_name: str,
               progress_cb=None,
               cancel_event: threading.Event | None = None,
               _allow_resume: bool = True,
               tmp_suffix: str | None = None,
               speed_limit_bps: int = 0,
               _size_retried: bool = False) -> str:
        """上传并返回最终远程名（str）。临时文件+改名；SIZE 校验；REST 续传。

        tmp_suffix：临时名随机后缀。调用方（引擎）每任务固定一个后缀，
        取消/暂停后续传才能找到同一个临时文件；直接调用不传时每次随机生成。
        speed_limit_bps：S12 每设备限速（字节/秒），0=不限。
        _size_retried：内部标记——SIZE 对不上时只自动从头重传一次，
        第二次仍对不上就报失败，不无限循环。
        """
        local = Path(local_path)
        total = local.stat().st_size
        ep = self.endpoint
        remote_dir = (ep.remote_dir or "").strip("/")
        if tmp_suffix is None:
            tmp_suffix = secrets.token_hex(4)
        tmp_name = f"{remote_name}.part-{tmp_suffix}"
        tmp_path = f"{remote_dir}/{tmp_name}" if remote_dir else tmp_name
        final_path = f"{remote_dir}/{remote_name}" if remote_dir else remote_name
        sent = [0]
        resume_from = 0
        # 续传探测：只认本次任务的临时名；有部分数据且服务端支持 REST 才续传。
        # v6 S1：重传前先校验 .part 大小与服务端 SIZE——.part 大小不在
        # (0, 本地大小) 区间时（0 字节残留 / 大小 ≥ 本地 / 异常值），
        # 直接删掉从头传，不拿一个对不上的断点去续传。
        if _allow_resume:
            existing = self.remote_size(tmp_path)
            if existing and 0 < existing < total:
                if self.supports_rest(existing):
                    resume_from = existing
                    log.info("断点续传 %s：从 %d 字节继续", remote_name, existing)
                else:
                    # v6 S1：续传失败写清原因（不只写“续传失败”）——
                    # 这里是服务端拒绝 REST <existing>。
                    log.warning("断点续传失败：服务端拒绝 REST %d（%s），"
                                "从头重传", existing, remote_name)
                    self._delete_remote(tmp_path)
            elif existing is not None:
                log.warning("断点续传跳过：临时文件 %s 大小 %d 字节与本地 "
                            "%d 字节对不上（0 字节残留或已传完/异常），"
                            "删掉后从头传", tmp_name, existing, total)
                self._delete_remote(tmp_path)
        sent[0] = resume_from
        started = time.monotonic()

        def _throttle() -> None:
            # S12：按已传字节/限速算应耗时，超前了就 sleep；分段睡以便响应取消
            if not speed_limit_bps or speed_limit_bps <= 0:
                return
            expected = sent[0] / speed_limit_bps
            remaining = expected - (time.monotonic() - started)
            while remaining > 0:
                if cancel_event is not None and cancel_event.is_set():
                    return
                step = min(remaining, 0.2)
                time.sleep(step)
                remaining -= step

        def _cb(chunk: bytes) -> None:
            sent[0] += len(chunk)
            if cancel_event is not None and cancel_event.is_set():
                self.request_abort()
                raise TransferCancelled("传输已取消")
            _throttle()
            if progress_cb:
                progress_cb(sent[0], total)

        try:
            with local.open("rb") as f:
                if resume_from:
                    f.seek(resume_from)
                self.ftp.storbinary(f"STOR {tmp_path}", f, BUFFER_SIZE,
                                    callback=_cb, rest=resume_from or None)
        except TransferCancelled:
            self._cleanup_after_cancel(tmp_path)
            raise
        except ftplib.error_temp as exc:
            raise translate_ftp_error(exc) from exc
        except Exception as exc:  # noqa: BLE001
            if cancel_event is not None and cancel_event.is_set():
                self._cleanup_after_cancel(tmp_path)
                raise TransferCancelled("传输已取消") from exc
            raise translate_ftp_error(exc) from exc

        # SIZE 校验；续传后大小不对说明服务端忽略了 REST -> 退化为从头重传一次
        got = self.remote_size(tmp_path)
        if got is None:
            # P0-2：SIZE 不可用 = 传完无法校验，大声失败，不报“已送达”。
            # 临时文件尽力删掉，不留半成品；删失败只记日志。
            self._delete_remote(tmp_path)
            raise TransferOutcomeUncertain(
                "服务端不支持 SIZE，传完无法校验大小（未确认是否传完整），请换一个 FTP 服务端或重试",
                raw_output=f"SIZE unavailable for {tmp_path}")
        if got != total:
            # v6 S1：SIZE 对不上自动从头重传一次再报失败（不只续传后才重传，
            # 从头传也一样可能写不全）；重传原因写清具体数字，不只写“续传失败”。
            # 第二次仍对不上就报失败，不无限循环。
            self._delete_remote(tmp_path)
            if not _size_retried:
                log.warning("传完校验失败：%s 大小不一致（本地 %d，设备上 %d，"
                            "续传起点 %d），疑似服务端忽略 REST 或写入不完整，"
                            "自动从头重传一次", remote_name, total, got, resume_from)
                return self.upload(local_path, remote_name, progress_cb,
                                   cancel_event, _allow_resume=False,
                                   tmp_suffix=tmp_suffix,
                                   speed_limit_bps=speed_limit_bps,
                                   _size_retried=True)
            raise TransferOutcomeUncertain(
                f"传完校验失败：大小不一致（本地 {total}，设备上 {got}），"
                "从头重传一次后仍对不上，可能传坏了",
                raw_output=f"SIZE mismatch local={total} remote={got}")

        # P0-1 安全改名：正式文件存在时先移开到备份名，再改名，失败回滚。
        # 全程不先删正式文件，改名失败正式文件还在。
        self._rename_atomic(tmp_path, final_path)
        self.last_activity_at = time.monotonic()
        return remote_name

    def _rename_atomic(self, tmp_path: str, final_path: str) -> None:
        """临时文件 -> 正式名，正式文件已存在时“移开旧文件 -> 改名 -> 删备份”。"""
        backup_path = None
        if self.remote_size(final_path) is not None:
            backup_path = f"{final_path}.bak-{secrets.token_hex(4)}"
            try:
                self.ftp.rename(final_path, backup_path)  # type: ignore[union-attr]
            except Exception as exc:  # noqa: BLE001
                raise FtpError(f"改名失败：旧文件无法移开，正式文件未动：{exc}",
                               raw_output=str(exc)) from exc
        try:
            self.ftp.rename(tmp_path, final_path)  # type: ignore[union-attr]
        except Exception as exc:  # noqa: BLE001
            if backup_path is not None:
                try:
                    self.ftp.rename(backup_path, final_path)  # 回滚：恢复旧文件
                except Exception as rollback_exc:  # noqa: BLE001
                    log.error("改名失败且回滚失败：旧文件在 %s，请手动恢复：%s",
                              backup_path, rollback_exc)
                    raise FtpError(
                        f"改名失败且旧文件未能恢复，旧文件在 {backup_path}：{exc}",
                        raw_output=str(exc)) from exc
            raise FtpError(f"改名失败：{exc}", raw_output=str(exc)) from exc
        if backup_path is not None:
            # 新文件已就位，备份尽力删掉；删失败只记日志，不算失败。
            # P2-15：删失败记 warning（不是 debug）并写清残留备份路径，
            # 否则设备上的 .bak 残留越积越多，用户在日志里也找不到它。
            try:
                self.ftp.delete(backup_path)  # type: ignore[union-attr]
            except Exception as exc:  # noqa: BLE001
                log.warning("删除改名备份 %s 失败，设备上留有残留文件：%s",
                            backup_path, exc)

    def _delete_remote(self, name: str) -> None:
        try:
            self.ftp.delete(name)  # type: ignore[union-attr]
        except Exception as exc:  # noqa: BLE001
            log.debug("删除临时文件 %s 失败：%s", name, exc)

    def _cleanup_after_cancel(self, tmp_path: str) -> None:
        # 取消后连接已坏：关掉重连再删临时文件。
        # P2-7：删失败记 warning（不是 debug），否则残留 .part 会误导下次续传探测。
        try:
            self.close()
            self.connect()
            self._delete_remote(tmp_path)
        except Exception as exc:  # noqa: BLE001
            log.warning("取消后清理临时文件 %s 失败（残留文件下次续传会重传）：%s",
                        tmp_path, exc)
        finally:
            try:
                self.close()
            except Exception:  # noqa: BLE001
                pass

    # -- S8 远程目录浏览 ----------------------------------------------------
    def list_remote_dir(self, remote_dir: str = "") -> list[dict]:
        """列出远程目录：[{name, size（字节，目录/未知为 None）, is_dir}]。

        先试 MLSD（带类型信息），不支持则回落 NLST + SIZE 探测；
        SIZE 取不到的条目按目录处理（启发式，见文档）。
        未连接时先 connect()。
        """
        self.ensure_connected()
        path = (remote_dir or self.endpoint.remote_dir or "").strip("/") or "."
        try:
            entries = list(self.ftp.mlsd(path))  # type: ignore[union-attr]
            out = []
            for name, facts in entries:
                if name in (".", ".."):
                    continue
                size = facts.get("size")
                out.append({"name": name,
                            "size": int(size) if size is not None else None,
                            "is_dir": facts.get("type") == "dir"})
            return out
        except Exception:  # noqa: BLE001 - MLSD 不支持，回落 NLST
            pass
        try:
            names = self.ftp.nlst(path)  # type: ignore[union-attr]
        except Exception as exc:  # noqa: BLE001
            raise FtpError(f"列不出远程目录 {path or '/'}：{exc}",
                           raw_output=str(exc)) from exc
        out = []
        for raw_name in names:
            name = raw_name.rsplit("/", 1)[-1]
            if name in (".", "..", ""):
                continue
            full = f"{path}/{name}" if path != "." else name
            size = self.remote_size(full)
            out.append({"name": name, "size": size,
                        "is_dir": size is None})
        return out

    # -- 测试连接 -----------------------------------------------------------
    def test_connection(self) -> tuple[bool, str]:
        """P1-18：connect + NOOP + CWD 到远程目录 + 建删空文件验可写。"""
        try:
            self.connect()
            self.ftp.voidcmd("NOOP")  # type: ignore[union-attr]
            ep = self.endpoint
            if ep.remote_dir:
                try:
                    self.ftp.cwd(ep.remote_dir)  # type: ignore[union-attr]
                except Exception as exc:  # noqa: BLE001
                    return False, f"远程目录 {ep.remote_dir} 不可用或无权限：{exc}"
            # 验证可写：建一个空文件再删掉
            probe_dir = (ep.remote_dir or "").strip("/")
            probe = f"{probe_dir}/{WRITE_PROBE_NAME}" if probe_dir else WRITE_PROBE_NAME
            try:
                self.ftp.storbinary(f"STOR {probe}", io.BytesIO(b""), BUFFER_SIZE)
                self.ftp.delete(probe)  # type: ignore[union-attr]
            except Exception as exc:  # noqa: BLE001
                return False, f"远程目录不可写（建测试文件失败）：{exc}"
            return True, "连接正常，远程目录可写，可传包"
        except FtpError as exc:
            return False, exc.message
        except Exception as exc:  # noqa: BLE001
            err = translate_ftp_error(exc)
            return False, err.message
        finally:
            try:
                self.close()
            except Exception:  # noqa: BLE001
                pass
