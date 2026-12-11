import os
import threading
import shutil
import time
from typing import Callable, List, Tuple
from smb.base import NotConnectedError

from core.logger import get_logger


def format_speed(bytes_per_sec):
    if bytes_per_sec < 1024:
        return f"{bytes_per_sec:.1f} B/s"
    elif bytes_per_sec < 1024 * 1024:
        return f"{bytes_per_sec / 1024:.1f} KB/s"
    else:
        return f"{bytes_per_sec / (1024 * 1024):.1f} MB/s"


class ProgressFileWrapper:
    CHUNK_SIZE = 65536

    def __init__(self, file_obj, total_size, filename,
                 manager=None, task_id=None, item=None):
        self.file_obj = file_obj
        self.total_size = total_size
        self.filename = filename
        self.manager = manager
        self.task_id = task_id
        self.item = item
        self.bytes_read = 0
        self.last_reported_time = 0
        self.last_reported_percent = -1
        self.start_time = time.time()
        if manager and task_id and item:
            manager.update_item_size(task_id, item, total_size)

    def read(self, size=-1):
        if size < 0:
            size = self.CHUNK_SIZE
        data = self.file_obj.read(size)
        self.bytes_read += len(data)
        now = time.time()
        if self.total_size > 0:
            percent = int((self.bytes_read / self.total_size) * 100)
            time_elapsed = now - self.last_reported_time
            if (percent != self.last_reported_percent and time_elapsed >= 0.15) or percent >= 100:
                elapsed = now - self.start_time
                speed = self.bytes_read / elapsed if elapsed > 0 else 0
                speed_str = format_speed(speed)
                if self.manager and self.task_id and self.item:
                    self.manager.update_task_progress(
                        self.task_id, self.item, percent / 100.0,
                        speed_str, self.bytes_read, speed
                    )
                self.last_reported_percent = percent
                self.last_reported_time = now
        return data

    def close(self):
        self.file_obj.close()


class ProgressWriteFileWrapper:
    def __init__(self, file_obj, total_size, filename, start_offset=0,
                 manager=None, task_id=None, item=None):
        self.file_obj = file_obj
        self.total_size = total_size
        self.filename = filename
        self.start_offset = start_offset
        self.manager = manager
        self.task_id = task_id
        self.item = item
        self.bytes_written = 0
        self.last_reported_time = 0
        self.last_reported_percent = -1
        self.start_time = time.time()
        if manager and task_id and item:
            manager.update_item_size(task_id, item, total_size)

    def write(self, data):
        self.file_obj.write(data)
        self.bytes_written += len(data)
        now = time.time()
        if self.total_size > 0:
            total = self.start_offset + self.bytes_written
            percent = int((total / self.total_size) * 100)
            time_elapsed = now - self.last_reported_time
            if (percent != self.last_reported_percent and time_elapsed >= 0.15) or percent >= 100:
                elapsed = now - self.start_time
                speed = self.bytes_written / elapsed if elapsed > 0 else 0
                speed_str = format_speed(speed)
                if self.manager and self.task_id and self.item:
                    self.manager.update_task_progress(
                        self.task_id, self.item, percent / 100.0,
                        speed_str, total, speed
                    )
                self.last_reported_percent = percent
                self.last_reported_time = now

    def close(self):
        self.file_obj.close()


class FileOperations:
    def __init__(self, conn_manager, ui_dispatch=None):
        self.conn_manager = conn_manager
        self.ui_dispatch = ui_dispatch if ui_dispatch else (lambda fn, *a, **k: fn(*a, **k))
        self._retry_count = 3
        self._retry_delay = 1

    def _fire(self, cb, *args):
        """后台线程回调统一投递到主线程执行，避免跨线程操作 Tk 导致卡死"""
        if cb:
            self.ui_dispatch(cb, *args)

    def _retry_call(self, attempt_fn) -> bool:
        """统一重试：异常时重试，耗尽后抛出最后一个异常；
        attempt_fn 无异常返回 False 表示无需重试的条件性失败。"""
        for attempt in range(self._retry_count):
            try:
                return bool(attempt_fn())
            except Exception as e:
                if attempt < self._retry_count - 1:
                    get_logger("file_ops").debug(f"操作重试 {attempt + 1}/{self._retry_count}: {e}")
                    time.sleep(self._retry_delay)
                else:
                    raise
        return False

    def _normalize_remote_path(self, path: str) -> str:
        path = path.replace("\\", "/")
        if not path.startswith("/"):
            path = "/" + path
        return path

    def enumerate_local_dir(self, local_dir: str, base_dir: str = None,
                            max_items: int = 5000) -> List[Tuple[str, str, bool]]:
        if base_dir is None:
            base_dir = local_dir
        result: List[Tuple[str, str, bool]] = []
        stack = [local_dir]
        while stack:
            if len(result) >= max_items:
                get_logger("file_ops").warning(
                    f"本地目录枚举达到上限 {max_items}，已截断: {local_dir}")
                break
            current = stack.pop()
            try:
                entries = os.listdir(current)
            except Exception as e:
                get_logger("file_ops").warning(f"本地目录枚举失败(跳过): {current} - {e}")
                continue
            dir_paths = []
            for entry in entries:
                full_path = os.path.join(current, entry)
                rel_path = os.path.relpath(full_path, base_dir).replace("\\", "/")
                if os.path.isdir(full_path):
                    result.append((rel_path, full_path, True))
                    dir_paths.append(full_path)
                else:
                    result.append((rel_path, full_path, False))
            stack.extend(reversed(dir_paths))
        return result

    def enumerate_remote_dir(self, remote_dir: str, base_dir: str = None,
                             max_items: int = 5000) -> List[Tuple[str, str, bool]]:
        """迭代式枚举远程目录树：避免超深目录递归栈溢出，
        超过 max_items 截断并记录日志；单个目录失败跳过而非整体失败。"""
        if base_dir is None:
            base_dir = remote_dir
        result: List[Tuple[str, str, bool]] = []
        base_str = self._normalize_remote_path(base_dir).rstrip("/")
        stack = [self._normalize_remote_path(remote_dir)]
        while stack:
            if len(result) >= max_items:
                get_logger("file_ops").warning(
                    f"远程目录枚举达到上限 {max_items}，已截断: {remote_dir}")
                break
            current = stack.pop()
            try:
                items = self.conn_manager.list_path(self.conn_manager.current_share, current)
            except NotConnectedError:
                # 连接级故障必须上抛，吞掉会导致上层误以为"目录为空"而静默丢数据
                raise
            except Exception as e:
                get_logger("file_ops").warning(f"远程目录枚举失败(跳过): {current} - {e}")
                continue

            dir_paths = []
            for item in items:
                if item.filename in [".", ".."]:
                    continue
                # 计算相对于 base_dir 的路径，而不是包含 base_dir 的完整路径
                # 例如：base_dir="/a/v", remote_dir="/a/v" -> rel_path="c.txt"
                # 例如：base_dir="/a/v", remote_dir="/a/v/sub" -> rel_path="sub/c.txt"
                if current.rstrip("/") == base_str:
                    rel_path = item.filename
                else:
                    rel_dir = current[len(base_str):].lstrip("/")
                    rel_path = (rel_dir + "/" + item.filename) if rel_dir else item.filename
                remote_path = self._normalize_remote_path(current + "/" + item.filename)
                if item.isDirectory:
                    result.append((rel_path, remote_path, True))
                    dir_paths.append(remote_path)
                else:
                    result.append((rel_path, remote_path, False))
            stack.extend(reversed(dir_paths))
        return result

    def upload_files_async(
        self,
        local_files: List[Tuple[str, str, bool]],
        remote_base: str,
        on_progress: Callable[[str, int, int], None],
        on_complete: Callable[[int, int], None],
        on_error: Callable[[str, str], None],
        on_log: Callable[[str], None],
        manager=None,
        task_id=None,
    ):
        def upload_thread():
            success_count = 0
            total_files = len(local_files)

            task = manager.get_task(task_id) if manager and task_id else None
            items = task.items if task else []

            for i, (filename, local_path, is_dir) in enumerate(local_files):
                item = items[i] if task and i < len(items) else None
                self._fire(on_progress, filename, i + 1, total_files)

                try:
                    if is_dir:
                        remote_dir = self._normalize_remote_path(
                            remote_base.rstrip("/") + "/" + filename
                        )
                        try:
                            self.conn_manager.create_directory(
                                self.conn_manager.current_share, remote_dir
                            )
                        except Exception:
                            pass
                        if item and manager:
                            manager.update_task_status(task_id, item, "completed")
                        success_count += 1
                    else:
                        remote_path = self._normalize_remote_path(
                            remote_base.rstrip("/") + "/" + filename
                        )
                        remote_dir = self._normalize_remote_path(
                            "/".join(remote_path.split("/")[:-1])
                        )
                        try:
                            self.conn_manager.create_directory(
                                self.conn_manager.current_share, remote_dir
                            )
                        except Exception:
                            pass

                        if item and manager:
                            local_size = os.path.getsize(local_path) if os.path.exists(local_path) else 0
                            if local_size > 0:
                                manager.update_item_size(task_id, item, local_size)
                            manager.update_task_status(task_id, item, "running")

                        if self._upload_file_with_retry(local_path, remote_path, manager, task_id, item):
                            success_count += 1
                            if item and manager:
                                manager.update_task_status(task_id, item, "completed")
                        else:
                            if item and manager:
                                manager.update_task_status(task_id, item, "failed", "上传失败")

                except Exception as e:
                    self._fire(on_error, filename, str(e))
                    if item and manager:
                        manager.update_task_status(task_id, item, "failed", str(e))

            self._fire(on_complete, success_count, total_files)

        threading.Thread(target=upload_thread, daemon=True).start()

    def _upload_file_with_retry(self, local_path: str, remote_path: str,
                                 manager=None, task_id=None, item=None) -> bool:
        local_file_size = os.path.getsize(local_path)
        filename = os.path.basename(local_path)

        def attempt() -> bool:
            remote_file_info = self.conn_manager.get_file_info(
                self.conn_manager.current_share, remote_path
            )

            if remote_file_info and not remote_file_info['is_directory']:
                if remote_file_info['size'] >= local_file_size:
                    if item and manager:
                        manager.update_task_status(task_id, item, "completed")
                    return True

            with open(local_path, "rb") as f:
                progress_file = ProgressFileWrapper(f, local_file_size, filename,
                                                    manager, task_id, item)
                self.conn_manager.store_file(
                    self.conn_manager.current_share, remote_path, progress_file
                )
            return True

        return self._retry_call(attempt)

    def download_files_async(
        self,
        remote_files: List[Tuple[str, str, str, bool]],
        local_base: str,
        on_progress: Callable[[str, int, int], None],
        on_complete: Callable[[int, int], None],
        on_error: Callable[[str, str], None],
        on_log: Callable[[str], None],
        manager=None,
        task_id=None,
    ):
        def download_thread():
            success_count = 0
            total_files = len(remote_files)

            task = manager.get_task(task_id) if manager and task_id else None
            items = task.items if task else []

            for i, (filename, remote_path, local_path, is_dir) in enumerate(remote_files):
                item = items[i] if task and i < len(items) else None
                self._fire(on_progress, filename, i + 1, total_files)

                try:
                    if is_dir:
                        # 只创建相对于 local_base 的目录层级，不创建 local_base 之上的目录
                        # local_path 格式应该是 local_base/dir_name 或 local_base/dir_name/subdir
                        # 不应该创建 local_base 之上的任何目录
                        os.makedirs(local_path, exist_ok=True)
                        if item and manager:
                            manager.update_task_status(task_id, item, "completed")
                        success_count += 1
                    else:
                        # 对于文件，只创建 local_base 之下的目录结构
                        local_parent_dir = os.path.dirname(local_path)
                        if local_parent_dir:
                            # 确保只创建 local_base 之下的目录
                            if not os.path.exists(local_parent_dir):
                                os.makedirs(local_parent_dir, exist_ok=True)
                        if item and manager:
                            manager.update_task_status(task_id, item, "running")
                        if self._download_file_with_retry(remote_path, local_path, manager, task_id, item):
                            success_count += 1
                            if item and manager:
                                manager.update_task_status(task_id, item, "completed")
                        else:
                            if item and manager:
                                manager.update_task_status(task_id, item, "failed", "下载失败")

                except Exception as e:
                    self._fire(on_error, filename, str(e))
                    if item and manager:
                        manager.update_task_status(task_id, item, "failed", str(e))

            self._fire(on_complete, success_count, total_files)

        threading.Thread(target=download_thread, daemon=True).start()

    def _download_file_with_retry(self, remote_path: str, local_path: str,
                                   manager=None, task_id=None, item=None) -> bool:
        remote_path_normalized = self._normalize_remote_path(remote_path)
        filename = os.path.basename(local_path)

        def attempt() -> bool:
            remote_file_info = self.conn_manager.get_file_info(
                self.conn_manager.current_share, remote_path_normalized
            )

            if not remote_file_info:
                return False

            file_size = remote_file_info['size']

            if os.path.exists(local_path):
                local_size = os.path.getsize(local_path)
                if local_size >= file_size:
                    if item and manager:
                        manager.update_item_size(task_id, item, file_size)
                        manager.update_task_status(task_id, item, "completed")
                    return True
                if local_size > 0 and local_size < file_size:
                    with open(local_path, "ab") as f:
                        progress_file = ProgressWriteFileWrapper(
                            f, file_size, filename, local_size,
                            manager, task_id, item
                        )
                        self.conn_manager.retrieve_file(
                            self.conn_manager.current_share, remote_path_normalized, progress_file
                        )
                    return True

            with open(local_path, "wb") as f:
                progress_file = ProgressWriteFileWrapper(
                    f, file_size, filename,
                    manager=manager, task_id=task_id, item=item
                )
                self.conn_manager.retrieve_file(
                    self.conn_manager.current_share, remote_path_normalized, progress_file
                )
            return True

        return self._retry_call(attempt)

    def delete_remote_items_async(
        self,
        items: List[Tuple[str, str, bool]],
        on_complete: Callable[[int], None],
        on_error: Callable[[str, str], None],
        on_log: Callable[[str], None],
        share: str = None
    ):
        def delete_thread():
            success_count = 0

            # 删除前先做状态守卫：连接断开或共享未选中时直接明确报错，
            # 绝不带着空共享名去删然后报告"0 个成功"
            try:
                self.conn_manager.ensure_ready()
            except Exception as e:
                self._fire(on_error, "", f"无法执行删除: {e}")
                self._fire(on_complete, 0)
                return

            # 固定删除发起时的共享名：重连/切换共享会改动全局 current_share，
            # 在途删除如果跟随全局值就会删错共享或找不到文件
            target_share = share or self.conn_manager.current_share

            for item_name, full_path, is_dir in items:
                try:
                    normalized_path = self._normalize_remote_path(full_path)
                    if is_dir:
                        self._delete_remote_directory_recursive(full_path, on_log, target_share)
                    else:
                        self.conn_manager.delete_files(target_share, normalized_path)
                    success_count += 1
                    self._fire(on_log, f"已删除: {target_share}{normalized_path}")
                except Exception as e:
                    self._fire(on_error, item_name, str(e))

            self._fire(on_complete, success_count)

        threading.Thread(target=delete_thread, daemon=True).start()

    def _delete_remote_directory_recursive(self, path: str, on_log: Callable[[str], None],
                                           share: str = None):
        target_share = share or self.conn_manager.current_share
        try:
            normalized_path = self._normalize_remote_path(path)
            contents = self.conn_manager.list_path(target_share, normalized_path)
            # 单个文件失败（被占用/只读等）不中止整个删除：
            # 继续删其余内容，最后汇总报告失败清单
            failed = []
            for file in contents:
                if file.filename in ['.', '..']:
                    continue

                item_path = self._normalize_remote_path(path + "/" + file.filename)
                if file.isDirectory:
                    self._delete_remote_directory_recursive(item_path, on_log, target_share)
                else:
                    try:
                        self.conn_manager.delete_files(target_share, item_path)
                        self._fire(on_log, f"已删除文件: {target_share}{item_path}")
                    except Exception as e:
                        failed.append((item_path, str(e)))
                        self._fire(on_log, f"删除失败: {target_share}{item_path} - {self._brief_error(e)}")

            if failed:
                sample = "; ".join(p for p, _ in failed[:5])
                more = f" 等共 {len(failed)} 个文件" if len(failed) > 5 else ""
                raise RuntimeError(
                    f"{len(failed)} 个文件无法删除（可能被占用或只读）{more}: {sample}"
                    f" - {self._brief_error(failed[0][1])}"
                )

            self.conn_manager.delete_directory(target_share, normalized_path)
            self._fire(on_log, f"已删除目录: {target_share}{normalized_path}")
        except Exception as e:
            self._fire(on_log, f"删除目录失败: {path} - {self._brief_error(e)}")
            raise

    @staticmethod
    def _brief_error(e) -> str:
        """去掉 pysmb 错误里附带的 SMB 报文 dump，只保留可读的一句原因"""
        text = str(e).split("====================")[0]
        text = text.replace("\r", " ").replace("\n", " ")
        return " ".join(text.split())[:300]

    def delete_local_items_async(
        self,
        items: List[Tuple[str, str, bool]],
        on_complete: Callable[[int], None],
        on_error: Callable[[str, str], None],
        on_log: Callable[[str], None]
    ):
        def delete_thread():
            success_count = 0

            for item_name, full_path, is_dir in items:
                try:
                    if os.path.exists(full_path):
                        if is_dir:
                            shutil.rmtree(full_path)
                        else:
                            os.remove(full_path)
                        success_count += 1
                        self._fire(on_log, f"已删除: {full_path}")
                except Exception as e:
                    self._fire(on_error, item_name, str(e))

            self._fire(on_complete, success_count)

        threading.Thread(target=delete_thread, daemon=True).start()
