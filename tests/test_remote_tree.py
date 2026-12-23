"""远程目录树展开回归测试：共享节点展开后必须显示次级目录，不能永远停在 Loading。"""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tkinter as tk

from ui.panels.remote_browser import RemoteBrowserPanel


class _FakeEntry:
    def __init__(self, filename, is_dir=False, size=0, mtime=0):
        self.filename = filename
        self.isDirectory = is_dir
        self.file_size = size
        self.last_write_time = mtime


class _FakeConnManager:
    def __init__(self):
        self.conn = object()
        self.is_connected = True
        self.current_share = "zwg"
        self.current_server_ip = "10.0.0.1"
        self.available_shares = ["zxy", "zwg"]

    def list_path(self, share, path):
        if path == "/":
            return [_FakeEntry("."), _FakeEntry(".."),
                    _FakeEntry("docs", True), _FakeEntry("photo", True),
                    _FakeEntry("readme.txt", False, 10, 0)]
        if path == "/docs":
            return [_FakeEntry("."), _FakeEntry(".."), _FakeEntry("sub", True)]
        if path == "/docs/sub":
            return [_FakeEntry("."), _FakeEntry(".."), _FakeEntry("deep", True)]
        return [_FakeEntry("."), _FakeEntry("..")]


def _icons(root):
    return {k: tk.PhotoImage(master=root, width=1, height=1)
            for k in ("server", "share", "folder", "file", "drive")}


@pytest.fixture(scope="module")
def tk_root():
    root = None
    for attempt in range(4):
        try:
            root = tk.Tk()
            break
        except tk.TclError:  # Tcl 初始化偶发环境噪声
            if attempt == 3:
                raise
            time.sleep(1.0)
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def panel(tk_root):
    mgr = _FakeConnManager()
    panel = RemoteBrowserPanel(
        mgr, _icons(tk_root), lambda fn, *a, **k: fn(*a, **k),
        lambda m: None, lambda s: None,
        {"download_to_local": lambda: None, "delete_items": lambda: None,
         "delete_tree_selection": lambda: None})
    panel.build_panel(tk_root)
    panel.remote_path_entry = tk.Entry(tk_root)
    # 同步执行列表加载，避免线程时序影响断言
    def sync_list(share, path, on_result):
        try:
            on_result((None, mgr.list_path(share, path)))
        except Exception as e:
            on_result((e, None))
    panel._list_remote_dir_async = sync_list
    panel.init_remote_browser("zwg")
    yield panel, mgr


def _find_node(panel, text):
    for node_id, path in panel.remote_tree_nodes.items():
        if panel.remote_tree.item(node_id, "text").strip() == text:
            return node_id
    return None


def _child_texts(panel, node_id):
    return [panel.remote_tree.item(c, "text").strip()
            for c in panel.remote_tree.get_children(node_id)]


def test_share_node_expand_shows_subdirs(panel):
    p, _ = panel
    share_node = _find_node(p, "zwg")
    assert share_node is not None

    p.remote_tree.focus(share_node)
    p.on_remote_tree_expand(None)

    texts = _child_texts(p, share_node)
    assert texts == ["docs", "photo"], f"共享节点应显示次级目录，实际: {texts}"
    assert not any("Loading" in t or "加载中" in t for t in texts)


def test_subdir_expand_shows_next_level(panel):
    p, _ = panel
    share_node = _find_node(p, "zwg")
    p.remote_tree.focus(share_node)
    p.on_remote_tree_expand(None)

    docs_node = _find_node(p, "docs")
    assert docs_node is not None
    p.remote_tree.focus(docs_node)
    p.on_remote_tree_expand(None)

    texts = _child_texts(p, docs_node)
    assert texts == ["sub"], f"次级目录应显示下级目录，实际: {texts}"

    sub_node = _find_node(p, "sub")
    p.remote_tree.focus(sub_node)
    p.on_remote_tree_expand(None)
    assert _child_texts(p, sub_node) == ["deep"]


def test_share_node_path_marker_mismatch_does_not_discard(panel):
    """根因回归：共享节点在 remote_tree_nodes 中存的是 //SHARE//name 标记，
    不能用普通目录的 path 比较来丢弃加载结果。"""
    p, _ = panel
    share_node = _find_node(p, "zwg")
    assert p.remote_tree_nodes[share_node].startswith("//SHARE//")
    p.remote_tree.focus(share_node)
    p.on_remote_tree_expand(None)
    assert _child_texts(p, share_node) == ["docs", "photo"]


def test_expand_remote_tree_to_path_populates_chain(panel):
    """路径栏跳转/返回上级时，目录树应沿目标路径逐级展开并选中。"""
    p, _ = panel
    p.remote_path = "/docs/sub"
    p.expand_remote_tree_to_path("/docs/sub")

    share_node = _find_node(p, "zwg")
    assert _child_texts(p, share_node) == ["docs", "photo"]
    docs_node = _find_node(p, "docs")
    assert _child_texts(p, docs_node) == ["sub"]
    sub_node = _find_node(p, "sub")
    assert p.remote_tree.selection() == (sub_node,)

