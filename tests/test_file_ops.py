"""core 层单元测试（无网络依赖，使用 FakeManager）。"""
import os
import sys
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.file_ops import FileOperations
from core.constants import NODE_SHARE_PREFIX, share_node_path, is_share_node


class FakeSharedFile:
    def __init__(self, filename, is_directory=False):
        self.filename = filename
        self.isDirectory = is_directory
        self.file_size = 10
        self.last_write_time = 0


class FakeManager:
    """模拟 SMBConnectionManager，记录调用以便断言"""

    def __init__(self, share="zwg", tree=None):
        self.current_share = share
        self.available_shares = [share, "zxy"]
        self.is_connected = True
        self.conn = object()
        self.tree = tree or {}
        self.deleted_files = []
        self.deleted_dirs = []
        self.created_dirs = []
        self.fail_paths = set()

    def ensure_ready(self):
        if not self.is_connected or not self.current_share:
            raise Exception("无法执行操作: 未连接或未选择共享")

    def list_path(self, share, path):
        self.ensure_ready()
        path = path.rstrip("/")
        return [FakeSharedFile(n, d) for n, d in self.tree.get(path, [])]

    def delete_files(self, share, path):
        self.ensure_ready()
        if path in self.fail_paths:
            raise Exception("Unable to open file")
        self.deleted_files.append(path)

    def delete_directory(self, share, path):
        self.ensure_ready()
        self.deleted_dirs.append(path)


def make_fo(manager):
    fired = []
    return FileOperations(manager, ui_dispatch=lambda fn, *a, **k: fn(*a, **k)), fired


# ---------- 路径规范化 ----------
def test_normalize_remote_path():
    fo, _ = make_fo(FakeManager())
    assert fo._normalize_remote_path("a/b") == "/a/b"
    assert fo._normalize_remote_path("\\a\\b") == "/a/b"
    assert fo._normalize_remote_path("/a") == "/a"


# ---------- 删除固定共享名 ----------
def test_delete_pins_share_not_global():
    manager = FakeManager(share="zxy")  # 全局共享名被切走（模拟重连）
    manager.tree = {"/dir": [("a.txt", False)]}
    fo, fired = make_fo(manager)
    done = []
    fo.delete_remote_items_async([("dir", "/dir", True)],
                                 lambda s: done.append(s),
                                 lambda n, e: None, lambda m: None,
                                 share="zwg")
    import time
    deadline = time.time() + 5
    while not done and time.time() < deadline:
        time.sleep(0.05)
    assert done == [1]
    # 必须删在 zwg 而不是跟随全局的 zxy
    assert manager.deleted_files == ["/dir/a.txt"]
    assert manager.deleted_dirs == ["/dir"]


# ---------- 弹性删除：单文件失败不中止 ----------
def test_delete_continues_after_file_failure():
    manager = FakeManager()
    manager.tree = {
        "/d": [("bad.txt", False), ("good.txt", False), ("sub", True)],
        "/d/sub": [("deep.txt", False)],
    }
    manager.fail_paths = {"/d/bad.txt"}
    fo, _ = make_fo(manager)
    done, errors = [], []
    fo.delete_remote_items_async([("d", "/d", True)],
                                 lambda s: done.append(s),
                                 lambda n, e: errors.append(e), lambda m: None,
                                 share="zwg")
    import time
    deadline = time.time() + 5
    while not done and time.time() < deadline:
        time.sleep(0.05)
    # good.txt 和 sub/deep.txt 仍被删除，目录本身保留
    assert "/d/good.txt" in manager.deleted_files
    assert "/d/sub/deep.txt" in manager.deleted_files
    assert "/d/sub" in manager.deleted_dirs
    assert "/d" not in manager.deleted_dirs
    assert done == [0]
    assert len(errors) == 1 and "无法删除" in errors[0]


# ---------- 未连接时明确报错 ----------
def test_delete_not_connected_clear_error():
    manager = FakeManager()
    manager.is_connected = False
    fo, _ = make_fo(manager)
    done, errors = [], []
    fo.delete_remote_items_async([("x", "/x", False)],
                                 lambda s: done.append(s),
                                 lambda n, e: errors.append(e), lambda m: None,
                                 share="zwg")
    import time
    deadline = time.time() + 5
    while not done and time.time() < deadline:
        time.sleep(0.05)
    assert done == [0]
    assert errors and "未连接" in errors[0]


# ---------- 迭代枚举（含相对路径） ----------
def test_enumerate_remote_dir_iterative():
    manager = FakeManager()
    manager.tree = {
        "/base": [("c.txt", False), ("sub", True)],
        "/base/sub": [("deep.txt", False)],
    }
    fo, _ = make_fo(manager)
    result = fo.enumerate_remote_dir("/base", "/base")
    rels = {r[0] for r in result}
    assert rels == {"c.txt", "sub", "sub/deep.txt"}


def test_enumerate_remote_dir_failure_skips_subtree():
    manager = FakeManager()
    manager.tree = {
        "/base": [("ok.txt", False), ("broken", True), ("good_sub", True)],
        "/base/good_sub": [("x.txt", False)],
    }
    # 让 list_path 对 broken 目录抛错（模拟无权限等）
    orig_list = manager.list_path
    def list_path(share, path):
        if path.rstrip("/") == "/base/broken":
            raise Exception("ACCESS_DENIED")
        return orig_list(share, path)
    manager.list_path = list_path
    fo, _ = make_fo(manager)
    result = fo.enumerate_remote_dir("/base", "/base")
    rels = {r[0] for r in result}
    assert "ok.txt" in rels and "good_sub/x.txt" in rels


# ---------- 统一重试 ----------
def test_retry_call_retries_then_raises():
    fo, _ = make_fo(FakeManager())
    calls = {"n": 0}
    def always_fail():
        calls["n"] += 1
        raise Exception("boom")
    with pytest.raises(Exception):
        fo._retry_call(always_fail)
    assert calls["n"] == fo._retry_count


def test_retry_call_success_first_try():
    fo, _ = make_fo(FakeManager())
    calls = {"n": 0}
    def ok():
        calls["n"] += 1
        return True
    assert fo._retry_call(ok) is True
    assert calls["n"] == 1


# ---------- 错误净化 ----------
def test_brief_error_strips_smb_dump():
    e = Exception("Failed to delete x: Unable to open file\r\n"
                  "==================== SMB Message 0 ====================\r\n"
                  "CMD: 0x5 Session: 0x0 PID: 0xfeff Message: ...")
    text = FileOperations._brief_error(e)
    assert "SMB Message" not in text
    assert "Unable to open file" in text


# ---------- 常量 ----------
def test_share_node_helpers():
    assert share_node_path("zwg") == f"{NODE_SHARE_PREFIX}zwg"
    assert is_share_node(share_node_path("zwg"))
    assert not is_share_node("/data/dir")
