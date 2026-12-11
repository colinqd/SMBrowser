import threading
import time
from typing import Optional, List, Callable
from smb.SMBConnection import SMBConnection
from smb.base import NotConnectedError

from core.logger import get_logger

logger = get_logger("connection")

# 视为系统共享，自动选择时排除
SYSTEM_SHARES = ("IPC$", "ADMIN$", "C$", "D$")

# pysmb 网络操作超时（秒）：防止 NAS 卡死时 socket recv 无限阻塞、
# 连接锁被永久占用，进而冻结 UI 或让"关闭窗口"永远等不到锁
SMB_OP_TIMEOUT = 30
# 连接锁获取超时（秒）：后台批量删除会高频抢锁，无超时的等待线程
# 可能被长期饿死（曾导致关闭窗口时 UI 线程卡死、窗口消失但进程滞留）
LOCK_TIMEOUT = 15


class ConnectionBusyError(Exception):
    """连接锁被其他长任务占用，本次操作未能执行。"""


def resolve_share(shares: List[str], requested: str):
    """共享名解析（根本修复：绝不静默替换用户配置的共享）。

    1) 显式指定 → 忽略大小写/首尾空白精确匹配；
       找不到 = 配置错误，返回错误信息让用户立即发现
    2) 留空 → 确定性选择排序后第一个非系统共享（不依赖服务器返回顺序）

    返回 (resolved_share, error_msg)，两者互斥。
    """
    requested = (requested or "").strip()
    if requested:
        match = next((s for s in shares
                      if s.strip().lower() == requested.lower()), None)
        if match:
            return match, None
        return None, (f"共享 '{requested}' 不存在。"
                      f"服务器可用共享: {', '.join(shares)}")
    non_system = [s for s in sorted(shares)
                  if s.upper() not in SYSTEM_SHARES]
    resolved = non_system[0] if non_system else (shares[0] if shares else "")
    return resolved, None


class SMBConnectionManager:
    def __init__(self, ui_dispatch: Optional[Callable] = None):
        self.conn: Optional[SMBConnection] = None
        self.transfer_conn: Optional[SMBConnection] = None
        self.current_server_ip: str = ""
        self.current_share: str = ""
        self.available_shares: List[str] = []
        self.is_connected: bool = False
        self._retry_count = 3
        self._retry_delay = 1
        self._last_connect_params = None
        # pysmb 连接不是线程安全的：UI 线程（浏览列表）和后台线程（删除/上传）
        # 会并发使用同一条连接，响应帧会交错导致 "unpack requires a buffer"、
        # 静默失败等问题。用可重入锁串行化所有连接操作。
        self.conn_lock = threading.RLock()
        self.transfer_lock = threading.RLock()
        # 串行化连接建立过程，防止重复点击"连接"产生竞态
        self._connect_lock = threading.Lock()
        # 后台线程回调统一投递到主线程执行；未提供时原地调用（测试场景）
        self.ui_dispatch = ui_dispatch if ui_dispatch else (lambda fn, *a, **k: fn(*a, **k))
        self._lock_timeout = LOCK_TIMEOUT

    def _locked(self, lock, op, timeout: Optional[float] = None):
        """带超时的锁保护执行：超时抛 ConnectionBusyError，绝不无限等待。"""
        if timeout is None:
            timeout = self._lock_timeout
        if not lock.acquire(timeout=timeout):
            raise ConnectionBusyError(
                "服务器操作繁忙（可能有批量删除/传输进行中），请稍后重试")
        try:
            return op()
        finally:
            lock.release()

    def ensure_ready(self):
        if not self.conn or not self.is_connected:
            raise NotConnectedError("未连接到服务器，请先连接")
        if not self.current_share:
            raise NotConnectedError("未选择共享，请断开后重新连接")

    def connect_async(
        self,
        server_ip: str,
        port: str,
        username: str,
        password: str,
        share_name: str,
        smb_version_choice: str,
        on_connected: Callable[[str], None],
        on_failed: Callable[[str], None]
    ):
        self.current_server_ip = server_ip
        self._last_connect_params = {
            'server_ip': server_ip,
            'port': port,
            'username': username,
            'password': password,
            'smb_version_choice': smb_version_choice
        }

        def connect_thread():
            # 防止并发/重复连接：两个连接线程同时跑会让 conn 状态错乱
            if not self._connect_lock.acquire(blocking=False):
                self.ui_dispatch(on_failed, "正在连接中，请稍候再试")
                return
            try:
                port_num = int(port) if port and port.isdigit() else 445

                use_ntlm_v2 = {
                    "SMBv1": False,
                    "SMBv2": True,
                    "SMBv3": True,
                    "自动协商": True
                }.get(smb_version_choice, True)

                # pysmb 的 connect() 已通过 socket.create_connection(timeout=)
                # 为该连接的套接字设置超时，无需全局 setdefaulttimeout
                # （全局设置会污染进程内所有其他 socket）

                # 先在局部变量上完成握手，成功后才原子替换 self.conn。
                # 之前直接给 self.conn 赋值，重连瞬间会把正在使用的连接
                # 换成尚未连上的死对象，导致在途删除/列表操作随机失败。
                new_conn = SMBConnection(
                    username,
                    password,
                    "SMBClient_Browse",
                    server_ip,
                    use_ntlm_v2=use_ntlm_v2,
                    is_direct_tcp=True
                )

                connected = new_conn.connect(server_ip, port_num, timeout=30)

                if connected:
                    shares = [s.name for s in new_conn.listShares()]
                    resolved_share, error_msg = resolve_share(shares, share_name)
                    if error_msg:
                        try:
                            new_conn.close()
                        except Exception:
                            pass
                        logger.warning(f"连接中止: {error_msg}")
                        self.ui_dispatch(on_failed, error_msg)
                        return
                    if not (share_name or "").strip():
                        logger.info(f"未指定共享，自动选择: {resolved_share}")

                    new_share = resolved_share

                    with self.conn_lock:
                        old_conn = self.conn
                        self.conn = new_conn
                        self.available_shares = shares
                        self.is_connected = True
                        self.current_share = new_share

                    # 换上新连接后再关旧会话，避免 NAS 端会话堆积
                    if old_conn:
                        try:
                            old_conn.close()
                        except Exception:
                            pass

                    try:
                        new_transfer = SMBConnection(
                            username,
                            password,
                            "SMBClient_Transfer",
                            server_ip,
                            use_ntlm_v2=use_ntlm_v2,
                            is_direct_tcp=True
                        )
                        if new_transfer.connect(server_ip, port_num, timeout=30):
                            with self.transfer_lock:
                                old_transfer = self.transfer_conn
                                self.transfer_conn = new_transfer
                            if old_transfer:
                                try:
                                    old_transfer.close()
                                except Exception:
                                    pass
                    except Exception:
                        pass

                    logger.info(f"已连接 {server_ip}:{port_num}，共享: {shares}，选定: {new_share}")
                    # 传解析后的实际共享名，UI 选中与实际一致，避免两段式覆盖竞态
                    self.ui_dispatch(on_connected, new_share, (share_name or "").strip())
                else:
                    logger.warning(f"连接失败: {server_ip}:{port_num}")
                    try:
                        new_conn.close()
                    except Exception:
                        pass
                    self.ui_dispatch(on_failed, "连接失败")

            except Exception as e:
                logger.warning(f"连接异常: {server_ip} - {e}")
                self.ui_dispatch(on_failed, f"发生异常: {str(e)}")
            finally:
                self._connect_lock.release()

        threading.Thread(target=connect_thread, daemon=True).start()

    def _ensure_transfer_conn(self):
        if not self.transfer_conn and self._last_connect_params:
            try:
                port_num = int(self._last_connect_params['port']) if self._last_connect_params['port'] and self._last_connect_params['port'].isdigit() else 445
                
                use_ntlm_v2 = {
                    "SMBv1": False,
                    "SMBv2": True,
                    "SMBv3": True,
                    "自动协商": True
                }.get(self._last_connect_params['smb_version_choice'], True)

                self.transfer_conn = SMBConnection(
                    self._last_connect_params['username'],
                    self._last_connect_params['password'],
                    "SMBClient_Transfer",
                    self._last_connect_params['server_ip'],
                    use_ntlm_v2=use_ntlm_v2,
                    is_direct_tcp=True
                )
                self.transfer_conn.connect(self._last_connect_params['server_ip'], port_num, timeout=30)
            except Exception as e:
                logger.warning(f"重建传输连接失败（仅影响并发传输）: {e}")

    def disconnect(self):
        # 持锁关闭：等待正在进行的单次操作完成后再断开，
        # 避免删除线程用到一个已被关闭的连接
        with self.conn_lock:
            if self.conn:
                try:
                    self.conn.close()
                except Exception as e:
                    logger.warning(f"关闭主连接异常（忽略）: {e}")
                self.conn = None

        with self.transfer_lock:
            if self.transfer_conn:
                try:
                    self.transfer_conn.close()
                except Exception as e:
                    logger.warning(f"关闭传输连接异常（忽略）: {e}")
                self.transfer_conn = None

        self.is_connected = False
        self.current_share = ""
        self.available_shares = []

    def _execute_with_retry(self, operation, *args, **kwargs):
        last_error = None
        for attempt in range(self._retry_count):
            try:
                return operation(*args, **kwargs)
            except ConnectionBusyError:
                # 锁忙重试只会成倍拉长等待（3×15s），立即向上报错由 UI 提示
                raise
            except Exception as e:
                last_error = e
                if attempt < self._retry_count - 1:
                    logger.debug(f"操作重试 {attempt + 1}/{self._retry_count}: {e}")
                    time.sleep(self._retry_delay)
        raise last_error

    def list_path(self, share: str, path: str):
        self.ensure_ready()

        path = path.replace("\\", "/")
        if not path.startswith("/"):
            path = "/" + path

        def _list():
            return self._locked(
                self.conn_lock,
                lambda: self.conn.listPath(share, path, timeout=SMB_OP_TIMEOUT))

        try:
            return self._execute_with_retry(_list)
        except Exception as e:
            error_msg = str(e)
            if "unpack requires a buffer" in error_msg:
                try:
                    if path == "/" or path == "":
                        return self._locked(
                            self.conn_lock,
                            lambda: self.conn.listPath(share, "/*", timeout=SMB_OP_TIMEOUT))
                    search_pattern = path.rstrip("/") + "/*"
                    return self._locked(
                        self.conn_lock,
                        lambda: self.conn.listPath(share, search_pattern, timeout=SMB_OP_TIMEOUT))
                except Exception as e2:
                    try:
                        parent_path = "/".join(path.rstrip("/").split("/")[:-1]) or "/"
                        return self._locked(
                            self.conn_lock,
                            lambda: self.conn.listPath(
                                share, parent_path.rstrip("/") + "/*", timeout=SMB_OP_TIMEOUT))
                    except:
                        pass
                    raise e2
            raise

    def get_file_info(self, share: str, path: str) -> Optional[dict]:
        self.ensure_ready()

        path = path.replace("\\", "/")
        if not path.startswith("/"):
            path = "/" + path
        
        try:
            parent_path = "/".join(path.rstrip("/").split("/")[:-1]) or "/"
            filename = path.rstrip("/").split("/")[-1]
            
            results = self.list_path(share, parent_path)
            for f in results:
                if f.filename == filename:
                    return {
                        'filename': f.filename,
                        'size': f.file_size,
                        'is_directory': f.isDirectory,
                        'last_write_time': f.last_write_time
                    }
            return None
        except Exception as e:
            logger.warning(f"get_file_info 失败: {share}{path} - {e}")
            return None

    def create_directory(self, share: str, path: str):
        self.ensure_ready()
        path = path.replace("\\", "/")
        if not path.startswith("/"):
            path = "/" + path

        def _create():
            self._locked(
                self.conn_lock,
                lambda: self.conn.createDirectory(share, path, timeout=SMB_OP_TIMEOUT))

        self._execute_with_retry(_create)

    def delete_directory(self, share: str, path: str):
        self.ensure_ready()
        path = path.replace("\\", "/")
        if not path.startswith("/"):
            path = "/" + path

        def _delete():
            self._locked(
                self.conn_lock,
                lambda: self.conn.deleteDirectory(share, path, timeout=SMB_OP_TIMEOUT))

        self._execute_with_retry(_delete)

    def delete_files(self, share: str, path: str):
        self.ensure_ready()
        path = path.replace("\\", "/")
        if not path.startswith("/"):
            path = "/" + path

        def _delete():
            self._locked(
                self.conn_lock,
                lambda: self.conn.deleteFiles(share, path, timeout=SMB_OP_TIMEOUT))

        self._execute_with_retry(_delete)

    def store_file(self, share: str, path: str, file_obj):
        self._ensure_transfer_conn()
        if not self.transfer_conn:
            raise NotConnectedError("传输连接未连接")
        path = path.replace("\\", "/")
        if not path.startswith("/"):
            path = "/" + path
        
        def _store():
            return self._locked(
                self.transfer_lock,
                lambda: self.transfer_conn.storeFile(share, path, file_obj, timeout=SMB_OP_TIMEOUT))
        
        try:
            return self._execute_with_retry(_store)
        except Exception as e:
            logger.warning(f"上传失败，重置传输连接: {e}")
            if self.transfer_conn:
                try:
                    self.transfer_conn.close()
                except Exception as e2:
                    logger.debug(f"关闭传输连接异常（忽略）: {e2}")
                self.transfer_conn = None
            raise

    def retrieve_file(self, share: str, path: str, file_obj):
        self._ensure_transfer_conn()
        if not self.transfer_conn:
            raise NotConnectedError("传输连接未连接")
        path = path.replace("\\", "/")
        if not path.startswith("/"):
            path = "/" + path
        
        def _retrieve():
            return self._locked(
                self.transfer_lock,
                lambda: self.transfer_conn.retrieveFile(share, path, file_obj, timeout=SMB_OP_TIMEOUT))
        
        try:
            return self._execute_with_retry(_retrieve)
        except Exception as e:
            logger.warning(f"下载失败，重置传输连接: {e}")
            if self.transfer_conn:
                try:
                    self.transfer_conn.close()
                except Exception as e2:
                    logger.debug(f"关闭传输连接异常（忽略）: {e2}")
                self.transfer_conn = None
            raise
