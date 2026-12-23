"""远程浏览面板：目录树 + 文件列表 + 异步加载 + 排序 + 右键菜单。

持有全部远程浏览状态（_browse_seq/_loading_nodes/remote_tree_nodes），
通过注入的回调与主窗口协作；删除/下载等编排仍在 TransferCoordinator
与 main_window，面板通过 callbacks 字典触发。
"""
import datetime
import os
import threading
import tkinter as tk
from tkinter import ttk, Menu
from typing import Any, Callable, Dict, Optional

from core.constants import NODE_SHARE_PREFIX, share_node_path
from core.logger import get_logger
from ui.transfer_coordinator import clean_error_text
from ui.utils.helpers import format_size, sort_items
from ui.utils.icons import get_file_icon

logger = get_logger("remote_browser")


class RemoteBrowserPanel:
    def __init__(self,
                 conn_manager,
                 icons: Dict,
                 ui_dispatch: Callable,
                 log_message: Callable[[str], None],
                 update_status: Callable[[str], None],
                 callbacks: Dict[str, Callable]):
        self.conn_manager = conn_manager
        self.icons = icons
        self._ui_dispatch = ui_dispatch
        self.log_message = log_message
        self.update_status = update_status
        # main_window 注入的编排入口：download_to_local / delete_remote_items /
        # delete_remote_tree_selection
        self.callbacks = callbacks

        self.remote_tree: Optional[ttk.Treeview] = None
        self.remote_file_list: Optional[ttk.Treeview] = None
        self.remote_path_entry: Optional[ttk.Entry] = None
        self.remote_tree_nodes: Dict[str, str] = {}
        self.remote_path: str = "/"
        self.remote_sorted_column: str = ""
        self.remote_sort_reverse: bool = False
        # 浏览请求序号：快速切换目录时丢弃过期加载结果
        self._browse_seq = 0
        # 目录树节点正在后台加载的集合，防止同一节点重复加载
        self._loading_nodes: set = set()
        self.remote_count_var = tk.StringVar(value="远程: 0 个项目")

    # ---------- 布局 ----------
    def build_panel(self, parent):
        """构建右侧面板控件（原 main_window.create_remote_panel）"""
        remote_paned = ttk.PanedWindow(parent, orient="horizontal")
        remote_paned.pack(fill="both", expand=True, padx=5, pady=5)

        remote_tree_frame = ttk.Frame(remote_paned)
        remote_paned.add(remote_tree_frame, weight=1)

        self.remote_tree = ttk.Treeview(remote_tree_frame, show="tree", selectmode="browse")
        self.remote_tree.pack(side="left", fill="both", expand=True)

        remote_tree_scroll = ttk.Scrollbar(remote_tree_frame, orient="vertical", command=self.remote_tree.yview)
        remote_tree_scroll.pack(side="right", fill="y")
        self.remote_tree.configure(yscrollcommand=remote_tree_scroll.set)

        self.remote_tree.bind("<<TreeviewOpen>>", self.on_remote_tree_expand)
        self.remote_tree.bind("<<TreeviewSelect>>", self.on_remote_tree_select)
        self.remote_tree.bind("<Button-3>", self.show_remote_tree_context_menu)
        self.remote_tree.bind("<Delete>",
                              lambda e: self.callbacks["delete_tree_selection"]())

        remote_list_frame = ttk.Frame(remote_paned)
        remote_paned.add(remote_list_frame, weight=2)

        self.remote_file_list = ttk.Treeview(remote_list_frame,
                                             columns=("Size", "Type", "Modified"),
                                             show="tree headings", selectmode="extended")
        self.remote_file_list.pack(side="left", fill="both", expand=True)

        self.remote_file_list.heading("#0", text="名称", anchor="w",
                                      command=lambda: self.sort_remote_file_list("#0"))
        self.remote_file_list.column("#0", width=200, anchor="w")

        remote_columns = [
            {"id": "Size", "text": "大小", "width": 80, "anchor": "e"},
            {"id": "Type", "text": "类型", "width": 80, "anchor": "center"},
            {"id": "Modified", "text": "修改日期", "width": 140, "anchor": "center"}
        ]

        for col in remote_columns:
            self.remote_file_list.heading(
                col["id"],
                text=col["text"],
                anchor=col["anchor"],
                command=lambda c=col["id"]: self.sort_remote_file_list(c)
            )
            self.remote_file_list.column(col["id"], width=col["width"], anchor=col["anchor"])

        remote_scroll_y = ttk.Scrollbar(remote_list_frame, orient="vertical", command=self.remote_file_list.yview)
        remote_scroll_y.pack(side="right", fill="y")
        remote_scroll_x = ttk.Scrollbar(remote_list_frame, orient="horizontal", command=self.remote_file_list.xview)
        remote_scroll_x.pack(side="bottom", fill="x")
        self.remote_file_list.configure(yscrollcommand=remote_scroll_y.set, xscrollcommand=remote_scroll_x.set)

        self.remote_file_list.bind("<Double-1>", self.on_remote_file_double_click)
        self.remote_file_list.bind("<Return>", lambda e: self.on_remote_file_double_click(e))
        self.remote_file_list.bind("<Delete>", lambda e: self.callbacks["delete_items"]())
        self.remote_file_list.bind("<Button-3>", self.show_remote_context_menu)

    # ---------- 目录树 ----------
    def init_remote_browser(self, selected_share: str = ""):
        """构建远程目录树并直接选中实际连接的共享。
        selected_share 为连接层解析后的共享名（可能是自动选择的），
        消除旧实现"先选第一个共享再覆盖"的两段式竞态。"""
        for item in self.remote_tree.get_children():
            self.remote_tree.delete(item)
        self.remote_tree_nodes.clear()

        root_id = self.remote_tree.insert("", "end", text=f" {self.conn_manager.current_server_ip}",
                                          image=self.icons['server'], open=True)
        self.remote_tree_nodes[root_id] = "//SERVER_ROOT//"

        target_share_node = None
        for share in self.conn_manager.available_shares:
            node_id = self.remote_tree.insert(root_id, "end", text=f" {share}",
                                              image=self.icons['share'], tags=("share",))
            self.remote_tree_nodes[node_id] = share_node_path(share)
            self.remote_tree.insert(node_id, "end", text="Loading...")
            if selected_share and share.strip().lower() == selected_share.strip().lower():
                target_share_node = node_id

        self.remote_tree.item(root_id, open=True)

        if target_share_node is None:
            # 解析后的共享不在列表中（异常情况），回退选中第一个共享节点
            children = self.remote_tree.get_children(root_id)
            target_share_node = children[0] if children else None

        if target_share_node:
            self.remote_tree.selection_set(target_share_node)
            self.remote_tree.focus(target_share_node)
            self.on_remote_tree_select(None)

    def populate_remote_tree_node(self, parent_id: str, path: str):
        if not self.conn_manager.conn or not self.conn_manager.current_share:
            self.log_message("无法填充目录树: 未连接或未选择共享")
            return
        if parent_id in self._loading_nodes:
            return

        # 固定加载时的共享名与路径，后台线程只做网络调用
        share = self._get_share_name_from_node(parent_id) or self.conn_manager.current_share
        self._loading_nodes.add(parent_id)
        self.remote_tree.insert(parent_id, "end", iid=f"__loading_{parent_id}", text="加载中...")
        self._list_remote_dir_async(share, path,
                                    lambda result: self._apply_tree_children(parent_id, path, share, result))

    def _apply_tree_children(self, parent_id: str, path: str, share: str, result):
        self._loading_nodes.discard(parent_id)
        loading_id = f"__loading_{parent_id}"
        if not self.remote_tree.exists(parent_id):
            return

        try:
            self.remote_tree.delete(loading_id)
        except Exception:
            pass

        if not self.remote_tree.exists(parent_id):
            return
        # 共享节点的存储值是 //SHARE//name 标记，普通目录节点才是真实路径；
        # 之前统一拿 path 比对会让共享节点的加载结果永远被丢弃（树停在 Loading）
        stored_path = self.remote_tree_nodes.get(parent_id)
        if stored_path is None:
            return
        if stored_path != path and stored_path != share_node_path(share):
            return  # 节点路径已变化，丢弃过期结果

        error, entries = result
        if error:
            self.log_message(f"远程目录访问失败: {path} - {clean_error_text(error)}")
            return

        for child in self.remote_tree.get_children(parent_id):
            if child in self.remote_tree_nodes:
                del self.remote_tree_nodes[child]
            self.remote_tree.delete(child)

        # 只保留子目录，过滤 . / .. 与普通文件（旧实现会把它们也当文件夹插入）
        dirs = sorted(
            [f for f in entries if f.filename not in (".", "..") and f.isDirectory],
            key=lambda x: x.filename.lower())

        for d in dirs:
            full_path = path.rstrip("/") + "/" + d.filename
            if not full_path.startswith("/"):
                full_path = "/" + full_path

            node_id = self.remote_tree.insert(parent_id, "end", text=f" {d.filename}",
                                              image=self.icons['folder'], tags=("dir",))
            self.remote_tree_nodes[node_id] = full_path
            self.remote_tree.insert(node_id, "end", text="Loading...")

        self.log_message(f"目录树: {share}{path} 共 {len(dirs)} 个子目录")

    def on_remote_tree_expand(self, event):
        node_id = self.remote_tree.focus()
        if not node_id or node_id not in self.remote_tree_nodes:
            return

        node_path = self.remote_tree_nodes[node_id]

        if node_path.startswith(NODE_SHARE_PREFIX):
            share_name = self.remote_tree.item(node_id, "text").strip()
            if ":" in share_name:
                share_name = share_name.split(":")[0]
            self.conn_manager.current_share = share_name
            self.populate_remote_share_node(node_id, share_name)
        elif node_path.startswith("/"):
            share_name = self._get_share_name_from_node(node_id)
            if share_name:
                self.conn_manager.current_share = share_name
            self.populate_remote_tree_node(node_id, node_path)

    def populate_remote_share_node(self, parent_id: str, share_name: str):
        if not self.conn_manager.conn:
            self.log_message("无法填充共享节点: 未连接")
            return
        if parent_id in self._loading_nodes:
            return

        self._loading_nodes.add(parent_id)
        self.remote_tree.insert(parent_id, "end", iid=f"__loading_{parent_id}", text="加载中...")
        self._list_remote_dir_async(share_name, "/",
                                    lambda result: self._apply_tree_children(parent_id, "/", share_name, result))

    def on_remote_tree_select(self, event):
        selected = self.remote_tree.selection()
        if not selected:
            return

        node_id = selected[0]
        node_path = self.remote_tree_nodes.get(node_id, "")

        if node_path.startswith(NODE_SHARE_PREFIX):
            share_name = self.remote_tree.item(node_id, "text").strip()
            if ":" in share_name:
                share_name = share_name.split(":")[0]
            self.conn_manager.current_share = share_name
            self.remote_path = "/"
            self.remote_path_entry.delete(0, "end")
            self.remote_path_entry.insert(0, f"{share_name}/")
            self.load_remote_files()
            return

        if node_path and node_path.startswith("/"):
            share_name = self._get_share_name_from_node(node_id)
            if share_name:
                self.conn_manager.current_share = share_name
            else:
                self.log_message(f"无法获取共享名，节点: {node_id}")
                return
            self.remote_path = node_path
            self.remote_path_entry.delete(0, "end")
            self.remote_path_entry.insert(0, f"{self.conn_manager.current_share}{self.remote_path}")
            self.load_remote_files()

    def _get_share_name_from_node(self, node_id: str) -> str:
        current = node_id
        while current:
            node_path = self.remote_tree_nodes.get(current, "")
            if node_path.startswith(NODE_SHARE_PREFIX):
                share_name = self.remote_tree.item(current, "text").strip()
                if ":" in share_name:
                    share_name = share_name.split(":")[0]
                return share_name
            current = self.remote_tree.parent(current)
        share_name = self.conn_manager.current_share
        if share_name and ":" in share_name:
            share_name = share_name.split(":")[0]
        return share_name

    # ---------- 文件列表 ----------
    def _list_remote_dir_async(self, share: str, path: str, on_result: Callable[[Any], None]):
        """后台线程执行 list_path（网络调用），结果投递回主线程。"""
        def work():
            try:
                files = self.conn_manager.list_path(share, path)
                self._ui_dispatch(on_result, (None, files))
            except Exception as e:
                self._ui_dispatch(on_result, (e, None))
        threading.Thread(target=work, daemon=True,
                         name=f"browse-{share}{path}").start()

    def load_remote_files(self):
        for item in self.remote_file_list.get_children():
            self.remote_file_list.delete(item)

        self.remote_sorted_column = "#0"
        self.remote_sort_reverse = False

        if not self.conn_manager.conn or not self.conn_manager.current_share:
            self.remote_count_var.set("远程: 0 个项目")
            self.log_message("未连接或未选择共享")
            return

        # 固定本次浏览的共享名/路径快照并递增序号：
        # 快速连续切换目录时，只有最新序号的结果会被渲染
        self._browse_seq += 1
        token = self._browse_seq
        share = self.conn_manager.current_share
        path = self.remote_path

        self.remote_count_var.set("远程: 加载中...")
        self.update_status(f"正在加载 {share}{path} ...")
        self._list_remote_dir_async(share, path,
                                    lambda result: self._render_remote_files(token, share, path, result))

    def _render_remote_files(self, token: int, share: str, path: str, result):
        if token != self._browse_seq:
            return  # 已有更新的浏览请求，丢弃过期结果

        error, files = result
        if error:
            self.log_message(f"目录访问失败: {path} - {clean_error_text(error)}")
            self.remote_count_var.set("远程: 0 个项目")
            self.update_status("加载失败")
            return

        file_count = 0
        dirs = sorted([f for f in files if f.filename not in [".", ".."] and f.isDirectory],
                      key=lambda x: x.filename.lower())
        file_items = sorted([f for f in files if f.filename not in [".", ".."] and not f.isDirectory],
                            key=lambda x: x.filename.lower())

        for d in dirs:
            try:
                mod_time = datetime.datetime.fromtimestamp(d.last_write_time).strftime("%Y-%m-%d %H:%M")
            except:
                mod_time = "未知"
            self.remote_file_list.insert("", "end", text=d.filename,
                                         values=("", "文件夹", mod_time),
                                         tags=("dir",),
                                         image=self.icons['folder'])
            file_count += 1

        for f in file_items:
            try:
                mod_time = datetime.datetime.fromtimestamp(f.last_write_time).strftime("%Y-%m-%d %H:%M")
            except:
                mod_time = "未知"
            size = format_size(f.file_size)
            ext = os.path.splitext(f.filename)[1].upper()[1:] if "." in f.filename else ""
            file_icon = get_file_icon(self.icons, f.filename)
            self.remote_file_list.insert("", "end", text=f.filename,
                                         values=(size, ext or "文件", mod_time),
                                         tags=("file",),
                                         image=file_icon)
            file_count += 1

        self.remote_file_list.tag_configure("dir", foreground="#0078d4")
        self.remote_file_list.tag_configure("file", foreground="black")

        if self.remote_sorted_column:
            self.sort_remote_file_list(self.remote_sorted_column)

        self.remote_count_var.set(f"远程: {file_count} 个项目")
        self.update_status(f"{share}{path}")
        self.log_message(f"加载完成: {share}{path} {file_count} 个项目")

    def on_remote_file_double_click(self, event):
        item = self.remote_file_list.identify_row(event.y) if event else self.remote_file_list.selection()
        if not item:
            return

        if isinstance(item, tuple):
            if not item:
                return
            item = item[0]

        item_data = self.remote_file_list.item(item)
        tags = item_data.get("tags", [])

        if "dir" in tags:
            dir_name = item_data["text"].strip()
            new_path = self.remote_path.rstrip("/") + "/" + dir_name
            if not new_path.startswith("/"):
                new_path = "/" + new_path

            self.remote_path = new_path
            self.remote_path_entry.delete(0, "end")
            self.remote_path_entry.insert(0, f"{self.conn_manager.current_share}{self.remote_path}")
            self.log_message(f"进入目录: {new_path}")

            self.load_remote_files()

    def on_remote_path_enter(self, event):
        path_text = self.remote_path_entry.get().strip()
        if not path_text:
            return

        if "/" in path_text:
            parts = path_text.split("/", 1)
            share = parts[0]
            path = "/" + parts[1] if len(parts) > 1 else "/"
        else:
            share = path_text
            path = "/"

        if share and share in self.conn_manager.available_shares:
            self.conn_manager.current_share = share
            self.remote_path = path
            self.expand_remote_tree_to_path(self.remote_path)
            self.load_remote_files()

    def go_remote_up(self):
        if not self.remote_path or self.remote_path == "/":
            return
        parent_path = os.path.dirname(self.remote_path)
        if parent_path == "":
            parent_path = "/"
        self.remote_path = parent_path
        self.remote_path_entry.delete(0, "end")
        self.remote_path_entry.insert(0, f"{self.conn_manager.current_share}{self.remote_path}")
        self.expand_remote_tree_to_path(self.remote_path)
        self.load_remote_files()

    def expand_remote_tree_to_path(self, target_path: str):
        target_path = target_path.rstrip('/')
        if not target_path.startswith('/'):
            target_path = '/' + target_path

        share_node_id = None
        for node_id, node_path in self.remote_tree_nodes.items():
            if node_path == share_node_path(self.conn_manager.current_share):
                share_node_id = node_id
                break

        if not share_node_id:
            for node_id, node_path in self.remote_tree_nodes.items():
                if node_path.startswith(NODE_SHARE_PREFIX):
                    share_node_id = node_id
                    break

        if not share_node_id:
            return

        share_name = self.remote_tree.item(share_node_id, "text").strip()
        if ":" in share_name:
            share_name = share_name.split(":")[0]
        self.conn_manager.current_share = share_name
        self.remote_tree.item(share_node_id, open=True)
        self.populate_remote_share_node(share_node_id, share_name)
        self.remote_tree.master.update_idletasks()

        if target_path == '/':
            self.remote_tree.selection_set(share_node_id)
            self.remote_tree.focus(share_node_id)
            self.remote_tree.see(share_node_id)
            self.remote_tree.master.update_idletasks()
            return

        path_parts = []
        current = target_path
        while current and current != '/':
            path_parts.insert(0, current)
            current = '/'.join(current.rsplit('/', 1)[:-1]) or '/'

        for i, path in enumerate(path_parts):
            found_node_id = None
            for node_id, node_path in self.remote_tree_nodes.items():
                if node_path == path:
                    found_node_id = node_id
                    break

            if found_node_id:
                self.remote_tree.item(found_node_id, open=True)
                self.populate_remote_tree_node(found_node_id, path)
                self.remote_tree.master.update_idletasks()
            else:
                if i > 0:
                    parent_path = '/'.join(path.rsplit('/', 1)[:-1]) or '/'
                    for parent_node_id, parent_node_path in list(self.remote_tree_nodes.items()):
                        if parent_node_path == parent_path:
                            self.remote_tree.item(parent_node_id, open=True)
                            self.populate_remote_tree_node(parent_node_id, parent_path)
                            self.remote_tree.master.update_idletasks()

                            for new_node_id, new_node_path in self.remote_tree_nodes.items():
                                if new_node_path == path:
                                    self.remote_tree.item(new_node_id, open=True)
                                    self.populate_remote_tree_node(new_node_id, path)
                                    self.remote_tree.master.update_idletasks()
                                    break
                            break

        for node_id, node_path in self.remote_tree_nodes.items():
            if node_path == target_path:
                parent = self.remote_tree.parent(node_id)
                while parent:
                    self.remote_tree.item(parent, open=True)
                    parent = self.remote_tree.parent(parent)

                self.remote_tree.selection_set(node_id)
                self.remote_tree.focus(node_id)
                self.remote_tree.see(node_id)
                self.remote_tree.master.update_idletasks()
                return

    # ---------- 排序 ----------
    def sort_remote_file_list(self, col: str):
        if self.remote_sorted_column == col:
            self.remote_sort_reverse = not self.remote_sort_reverse
        else:
            self.remote_sorted_column = col
            self.remote_sort_reverse = False

        if col == "#0":
            items = [(self.remote_file_list.item(child, "text"), child)
                     for child in self.remote_file_list.get_children('')]
        else:
            items = [(self.remote_file_list.set(child, col), child)
                     for child in self.remote_file_list.get_children('')]

        sort_items(self.remote_file_list, items, col, self.remote_sort_reverse)
        self.update_remote_sort_indicator()

    def update_remote_sort_indicator(self):
        for col in ["#0"] + list(self.remote_file_list["columns"]):
            text = self.remote_file_list.heading(col)["text"]
            text = text.replace(" ↑", "").replace(" ↓", "")

            if col == self.remote_sorted_column:
                arrow = " ↓" if self.remote_sort_reverse else " ↑"
                self.remote_file_list.heading(col, text=text + arrow)
            else:
                self.remote_file_list.heading(col, text=text)

    # ---------- 右键菜单 ----------
    def show_remote_context_menu(self, event):
        menu = Menu(self.remote_file_list, tearoff=0)
        row = self.remote_file_list.identify_row(event.y)
        if row and row not in self.remote_file_list.selection():
            self.remote_file_list.selection_set(row)
            self.remote_file_list.focus(row)
        selected_items = self.remote_file_list.selection()

        if selected_items:
            menu.add_command(label="下载到本地", command=self.callbacks["download_to_local"])
            menu.add_separator()
            menu.add_command(label="删除", command=self.callbacks["delete_items"])
            menu.add_separator()
        menu.add_command(label="刷新", command=self.load_remote_files)

        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def show_remote_tree_context_menu(self, event):
        row = self.remote_tree.identify_row(event.y)
        if not row:
            return

        if row not in self.remote_tree.selection():
            self.remote_tree.selection_set(row)
            self.remote_tree.focus(row)

        node_path = self.remote_tree_nodes.get(row, "")
        menu = Menu(self.remote_tree, tearoff=0)
        if node_path.startswith("/"):
            menu.add_command(label="删除目录（含全部内容）",
                             command=self.callbacks["delete_tree_selection"])

        if menu.index("end") is None:
            return

        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
