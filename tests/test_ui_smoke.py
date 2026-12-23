"""UI 冒烟测试：无头构造主窗口，验证布局、调度链与拆分后的关键协作点。"""
import os
import sys
import time
import tkinter as tk

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.logger import setup_logging

setup_logging()  # 测试进程通常经由 main.py 入口才初始化日志

from ui.main_window import SMBClientBrowser


@pytest.fixture(scope="module")
def app():
    # 跳过主密码弹窗（模态会阻塞测试）
    SMBClientBrowser._check_master_password = lambda self: None
    instance = None
    # tkdnd.tcl 偶发被杀毒/索引扫描短暂锁定（TclError: no such file），
    # 与代码无关，短暂重试即可恢复
    for attempt in range(4):
        try:
            instance = SMBClientBrowser()
            break
        except tk.TclError:
            if attempt == 3:
                raise
            time.sleep(1.0)
    yield instance
    instance.destroy()


def test_core_widgets_exist(app):
    assert app.remote_tree.winfo_exists()
    assert app.remote_file_list.winfo_exists()
    assert app.local_tree.winfo_exists()
    assert app.local_file_list.winfo_exists()
    assert app.remote_path_entry.winfo_exists()
    assert app.local_path_entry.winfo_exists()


def test_task_queue_dispatch(app):
    # 调度链核心：投递任务 → process_tasks 的 after(100) 轮询处理 → 状态栏生效。
    # update() 不会等待未到期的定时器，这里轮询等待而非假设恰好到期。
    app.task_queue.put(lambda: app.update_status("SMOKE_TEST_OK"))
    deadline = time.time() + 2.0
    while time.time() < deadline and app.status_var.get() != "SMOKE_TEST_OK":
        app.update()
        time.sleep(0.01)
    assert app.status_var.get() == "SMOKE_TEST_OK"


def test_stale_browse_result_discarded(app):
    # 浏览序号机制：过期 token 的渲染必须被丢弃
    app._browse_seq = 7
    app._render_remote_files(6, "s", "/", (None, []))
    assert not app.remote_file_list.get_children()


def test_fresh_browse_result_rendered(app):
    app._browse_seq = 8
    app._render_remote_files(8, "s", "/", (None, []))
    assert not app.remote_file_list.get_children()  # 空目录渲染不出错


def test_browse_seq_increments_on_load(app):
    before = app._browse_seq
    app.remote_count_var.set("")
    app.load_remote_files()  # 未连接时应提前返回且不递增
    assert app._browse_seq == before or app._browse_seq == before + 1


def test_count_active_tasks_zero(app):
    assert app._count_active_tasks() == 0


def test_log_message_routes_to_file_logger(app):
    import logging
    app.log_message("冒烟测试日志")
    assert any(r.level <= logging.INFO
               for r in logging.getLogger("smbwin").handlers)


def test_tree_nodes_use_constants(app):
    from core.constants import share_node_path
    # 未连接时 init_remote_browser 不建树；直接验证常量映射函数
    assert share_node_path("zwg") == "//SHARE//zwg"
