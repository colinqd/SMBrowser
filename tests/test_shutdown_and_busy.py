"""回归测试：UI 线程绝不因连接锁饿死/挂死（"界面消失进程滞留" bug）。

背景：后台批量删除高频抢 conn_lock，旧版 on_close 在 UI 线程等待锁会
无限阻塞；pysmb 调用无超时也会让锁被永久占用。
"""
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.connection import SMBConnectionManager, ConnectionBusyError
from ui.transfer_coordinator import TransferCoordinator


class _FakeConn:
    """只用于占位的假连接对象（锁占用场景下不会真正调用它）。"""


def test_list_path_raises_busy_when_lock_held():
    cm = SMBConnectionManager()
    cm.conn = _FakeConn()
    cm.is_connected = True
    cm.current_share = "s"
    cm._lock_timeout = 0.5  # 测试用短超时

    stop = threading.Event()

    def hold_lock():
        with cm.conn_lock:
            stop.wait(30)

    t = threading.Thread(target=hold_lock, daemon=True)
    t.start()
    time.sleep(0.2)  # 确保锁已被占住

    start = time.monotonic()
    with pytest.raises(ConnectionBusyError):
        cm.list_path("s", "/")
    elapsed = time.monotonic() - start

    stop.set()
    t.join(timeout=2)
    # 必须在锁超时附近返回，而不是永久阻塞
    assert elapsed < 10, "list_path 阻塞了 %.1fs，未按锁超时抛错" % elapsed


def test_list_path_succeeds_when_lock_free():
    cm = SMBConnectionManager()
    # 锁空闲时应正常调用底层 listPath（此处用桩验证透传）
    class _StubConn:
        def listPath(self, share, path, timeout=None):
            assert timeout is not None, "pysmb 调用必须带超时"
            return ["ok"]
    cm.conn = _StubConn()
    cm.is_connected = True
    cm.current_share = "s"
    assert cm.list_path("s", "/x") == ["ok"]


def test_coordinator_counts_active_deletes():
    counted = {}

    class _FakeFileOps:
        def enumerate_local_dir(self, p):
            return []
        def enumerate_remote_dir(self, p, base):
            return []
        def delete_remote_items_async(self, items, on_complete, on_error, on_log, share=None):
            counted["on_complete"] = on_complete
            counted["started"] = True
            # 不立即完成，模拟在途删除

    coord = TransferCoordinator(None, _FakeFileOps(),
                                ui_dispatch=lambda fn, *a, **k: fn(*a, **k),
                                log_message=lambda m: None,
                                update_status=lambda s: None)
    assert coord.active_deletes() == 0

    coord.delete_remote([("a", "/a", False)], "s",
                        on_complete=lambda success, failures: None)
    assert counted.get("started") is True
    assert coord.active_deletes() == 1, "删除发起后应计为在途任务"

    counted["on_complete"](1)
    assert coord.active_deletes() == 0, "删除完成后应从在途任务中移除"


def test_on_close_destroys_window_even_when_lock_held():
    """核心回归：删除持锁期间点关闭，窗口必须立刻销毁，进程可退出。"""
    from core.logger import setup_logging
    setup_logging()
    import tkinter as tk
    from ui.main_window import SMBClientBrowser
    SMBClientBrowser._check_master_password = lambda self: None

    app = None
    for attempt in range(4):
        try:
            app = SMBClientBrowser()
            break
        except tk.TclError:  # tkdnd.tcl 偶发被扫描锁定的环境噪声
            if attempt == 3:
                raise
            time.sleep(1.0)
    app.conn_manager.conn = _FakeConn()
    app.conn_manager.is_connected = True

    stop = threading.Event()

    def hold_lock():
        with app.conn_manager.conn_lock:
            stop.wait(5)

    t = threading.Thread(target=hold_lock, daemon=True)
    t.start()
    time.sleep(0.2)

    start = time.monotonic()
    app.on_close()  # active=0，不应弹确认框，也绝不应等待 conn_lock
    elapsed = time.monotonic() - start

    stop.set()
    t.join(timeout=2)

    assert elapsed < 5, "on_close 阻塞了 %.1fs——退出路径又在等锁了" % elapsed
    try:
        destroyed = not app.winfo_exists()
    except Exception:
        destroyed = True
    assert destroyed, "on_close 后主窗口应已销毁"
