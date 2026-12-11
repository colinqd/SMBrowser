"""传输编排器：上传/下载/删除的任务组装与引擎选择。

纯逻辑层，不持有任何 Tk 控件；UI 交互（对话框、刷新、状态栏）
由 main_window 注入的回调完成。
"""
import os
import threading
from typing import Callable, List, Optional, Tuple

from core.connection import SMBConnectionManager
from core.file_ops import FileOperations
from core.logger import get_logger

logger = get_logger("transfer")


class TransferCoordinator:
    def __init__(self,
                 conn_manager: SMBConnectionManager,
                 file_ops: FileOperations,
                 ui_dispatch: Callable,
                 log_message: Callable[[str], None],
                 update_status: Callable[[str], None]):
        self.conn_manager = conn_manager
        self.file_ops = file_ops
        self._ui_dispatch = ui_dispatch
        self._log = log_message
        self._status = update_status
        # 高性能传输引擎由 main_window 在 rclone 初始化/连接成功时注入
        self.rclone_ops = None
        self.use_rclone = False
        # 在途远程删除批次数：退出确认时需要把删除也算作活动任务
        self._delete_lock = threading.Lock()
        self._active_deletes = 0

    def active_deletes(self) -> int:
        with self._delete_lock:
            return self._active_deletes

    def _engine(self):
        return self.rclone_ops if (self.use_rclone and self.rclone_ops) else None

    # ---------- 上传 ----------
    def upload(self, raw_files: List[Tuple[str, str, bool]], remote_base: str,
               on_done: Optional[Callable[[], None]] = None):
        """raw_files: [(filename, local_path, is_dir)]，目录自动展开。
        on_done 在 UI 线程回调（通常用于刷新远程列表）。"""
        from ui.dialogs.transfer_progress import get_transfer_manager, TransferItem
        manager = get_transfer_manager()
        # 进度窗口由调用方（main_window）先显示——Coordinator 不持 Tk 控件
        expanded_files = []
        task_items = []
        for filename, local_path, is_dir in raw_files:
            if is_dir:
                task_items.append(TransferItem(
                    filename, local_path,
                    os.path.join(remote_base, filename).replace("\\", "/"),
                    True, True))
                expanded_files.append((filename, local_path, True))

                for rel_path, full_path, sub_is_dir in self.file_ops.enumerate_local_dir(local_path):
                    remote_rel = os.path.join(filename, rel_path).replace("\\", "/")
                    task_items.append(TransferItem(
                        rel_path, full_path,
                        os.path.join(remote_base, remote_rel).replace("\\", "/"),
                        True, sub_is_dir))
                    expanded_files.append((remote_rel, full_path, sub_is_dir))
            else:
                task_items.append(TransferItem(
                    filename, local_path,
                    os.path.join(remote_base, filename).replace("\\", "/"),
                    True, False))
                expanded_files.append((filename, local_path, False))

        task = manager.create_task(task_items)
        task_id = task.task_id

        def on_progress(fname, current, total):
            self._status(f"上传: {fname} ({current}/{total})")

        def on_complete(success, total):
            self._status("上传完成")
            manager.complete_task(task_id)
            if on_done:
                on_done()

        def on_error(fname, error):
            pass

        engine = self._engine()
        if engine:
            engine.upload_files_async(
                expanded_files, remote_base,
                on_progress, on_complete, on_error, self._log,
                manager, task_id)
        else:
            self.file_ops.upload_files_async(
                expanded_files, remote_base,
                on_progress, on_complete, on_error, self._log,
                manager, task_id)

    # ---------- 下载 ----------
    def download(self, raw_files: List[Tuple[str, str, str, bool]], local_base: str,
                 on_done: Optional[Callable[[], None]] = None):
        """raw_files: [(filename, remote_path, local_path, is_dir)]，目录自动展开。
        on_done 在 UI 线程回调（通常用于刷新本地列表）。"""
        from ui.dialogs.transfer_progress import get_transfer_manager, TransferItem
        manager = get_transfer_manager()

        expanded_files = []
        task_items = []
        for filename, remote_path, local_path, is_dir in raw_files:
            if is_dir:
                task_items.append(TransferItem(filename, remote_path, local_path, False, True))
                expanded_files.append((filename, remote_path, local_path, True))

                for rel_path, sub_remote_path, sub_is_dir in \
                        self.file_ops.enumerate_remote_dir(remote_path, remote_path):
                    # rel_path 是相对于 remote_path 的路径（如 "a/c.txt"）
                    sub_local_path = os.path.join(local_path, rel_path)
                    task_items.append(TransferItem(
                        rel_path, sub_remote_path, sub_local_path, False, sub_is_dir))
                    expanded_files.append((rel_path, sub_remote_path, sub_local_path, sub_is_dir))
            else:
                task_items.append(TransferItem(filename, remote_path, local_path, False, False))
                expanded_files.append((filename, remote_path, local_path, False))

        task = manager.create_task(task_items)
        task_id = task.task_id

        def on_progress(fname, current, total):
            self._status(f"下载: {fname} ({current}/{total})")

        def on_complete(success, total):
            self._status("下载完成")
            manager.complete_task(task_id)
            if on_done:
                on_done()

        def on_error(fname, error):
            pass

        engine = self._engine()
        if engine:
            engine.download_files_async(
                expanded_files, local_base,
                on_progress, on_complete, on_error, self._log,
                manager, task_id)
        else:
            self.file_ops.download_files_async(
                expanded_files, local_base,
                on_progress, on_complete, on_error, self._log,
                manager, task_id)

    # ---------- 远程删除 ----------
    def delete_remote(self, items: List[Tuple[str, str, bool]], share: str,
                      on_complete: Callable[[int, list], None]):
        """固定发起删除时的共享名，重连/切换共享不影响在途删除。
        on_complete(success, failures) 在 UI 线程回调。"""
        failures = []
        with self._delete_lock:
            self._active_deletes += 1

        def _done(success):
            with self._delete_lock:
                self._active_deletes = max(0, self._active_deletes - 1)
            on_complete(success, list(failures))

        def _err(name, error):
            clean = clean_error_text(error)
            failures.append((name, clean))
            self._log(f"删除失败[{name}]: {clean}")

        self.file_ops.delete_remote_items_async(
            items, _done, _err, self._log, share=share)


def clean_error_text(msg) -> str:
    """去掉 pysmb 错误附带的 SMB 报文 dump，只保留可读原因"""
    if not msg:
        return ""
    text = str(msg).split("====================")[0]
    text = text.replace("\r", " ").replace("\n", " ")
    return " ".join(text.split())[:400]
