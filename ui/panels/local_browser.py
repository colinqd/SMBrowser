"""本地浏览面板：目录树 + 文件列表 + 排序 + 右键菜单。

持有全部本地浏览状态（local_tree/local_file_list/local_tree_nodes/local_path），
通过注入的回调与主窗口协作；删除/上传等编排仍在 main_window，
面板通过 callbacks 字典触发。
"""
import os
import datetime
import tkinter as tk
from tkinter import ttk, Menu
from typing import Callable, Dict, Optional

from ui.utils.helpers import format_size, get_local_drives, sort_items
from ui.utils.icons import get_file_icon


class LocalBrowserPanel:
    def __init__(self,
                 icons: Dict,
                 log_message: Callable[[str], None],
                 callbacks: Dict[str, Callable]):
        self.icons = icons
        self.log_message = log_message
        # main_window 注入的编排入口：upload_from_local / delete_local_items
        self.callbacks = callbacks

        self.local_tree: Optional[ttk.Treeview] = None
        self.local_file_list: Optional[ttk.Treeview] = None
        self.local_path_entry: Optional[ttk.Entry] = None
        self.local_tree_nodes: Dict[str, str] = {}
        self.local_path: str = os.path.expanduser("~")
        self.local_sorted_column: str = ""
        self.local_sort_reverse: bool = False
        self.local_count_var = tk.StringVar(value="本地: 0 个项目")

    # ---------- 布局 ----------
    def build_panel(self, parent):
        """构建左侧面板控件（原 main_window.create_local_panel）"""
        local_paned = ttk.PanedWindow(parent, orient="horizontal")
        local_paned.pack(fill="both", expand=True, padx=5, pady=5)

        local_tree_frame = ttk.Frame(local_paned)
        local_paned.add(local_tree_frame, weight=1)

        self.local_tree = ttk.Treeview(local_tree_frame, show="tree", selectmode="browse")
        self.local_tree.pack(side="left", fill="both", expand=True)

        local_tree_scroll = ttk.Scrollbar(local_tree_frame, orient="vertical", command=self.local_tree.yview)
        local_tree_scroll.pack(side="right", fill="y")
        self.local_tree.configure(yscrollcommand=local_tree_scroll.set)

        self.local_tree.bind("<<TreeviewOpen>>", self.on_local_tree_expand)
        self.local_tree.bind("<<TreeviewSelect>>", self.on_local_tree_select)

        local_list_frame = ttk.Frame(local_paned)
        local_paned.add(local_list_frame, weight=2)

        self.local_file_list = ttk.Treeview(local_list_frame,
                                            columns=("Size", "Type", "Modified"),
                                            show="tree headings", selectmode="extended")
        self.local_file_list.pack(side="left", fill="both", expand=True)

        self.local_file_list.heading("#0", text="名称", anchor="w",
                                     command=lambda: self.sort_local_file_list("#0"))
        self.local_file_list.column("#0", width=200, anchor="w")

        local_columns = [
            {"id": "Size", "text": "大小", "width": 80, "anchor": "e"},
            {"id": "Type", "text": "类型", "width": 80, "anchor": "center"},
            {"id": "Modified", "text": "修改日期", "width": 140, "anchor": "center"}
        ]

        for col in local_columns:
            self.local_file_list.heading(
                col["id"],
                text=col["text"],
                anchor=col["anchor"],
                command=lambda c=col["id"]: self.sort_local_file_list(c)
            )
            self.local_file_list.column(col["id"], width=col["width"], anchor=col["anchor"])

        local_scroll_y = ttk.Scrollbar(local_list_frame, orient="vertical", command=self.local_file_list.yview)
        local_scroll_y.pack(side="right", fill="y")
        local_scroll_x = ttk.Scrollbar(local_list_frame, orient="horizontal", command=self.local_file_list.xview)
        local_scroll_x.pack(side="bottom", fill="x")
        self.local_file_list.configure(yscrollcommand=local_scroll_y.set, xscrollcommand=local_scroll_x.set)

        self.local_file_list.bind("<Double-1>", self.on_local_file_double_click)
        self.local_file_list.bind("<Return>", lambda e: self.on_local_file_double_click(e))
        self.local_file_list.bind("<Button-3>", self.show_local_context_menu)

    # ---------- 浏览 ----------
    def init_local_browser(self):
        for item in self.local_tree.get_children():
            self.local_tree.delete(item)

        drives = get_local_drives()
        for drive in drives:
            node_id = self.local_tree.insert("", "end", text=f" {drive}",
                                             image=self.icons['drive'], tags=("drive",), open=False)
            self.local_tree_nodes[node_id] = drive
            self.local_tree.insert(node_id, "end", text="Loading...")

        self.load_local_files(self.local_path)

    def populate_local_tree_node(self, parent_id: str, path: str):
        try:
            for child in self.local_tree.get_children(parent_id):
                if child in self.local_tree_nodes:
                    del self.local_tree_nodes[child]
                self.local_tree.delete(child)

            if os.path.exists(path):
                try:
                    items = os.listdir(path)
                except PermissionError:
                    self.log_message(f"无权限访问: {path}")
                    return
                except Exception as e:
                    self.log_message(f"访问失败: {path} - {str(e)}")
                    return

                dirs = sorted([d for d in items if os.path.isdir(os.path.join(path, d))], key=str.lower)
                for d in dirs:
                    full_path = os.path.join(path, d)
                    node_id = self.local_tree.insert(parent_id, "end", text=f" {d}",
                                                     image=self.icons['folder'], tags=("dir",))
                    self.local_tree_nodes[node_id] = full_path

                    try:
                        sub_items = os.listdir(full_path)
                        if any(os.path.isdir(os.path.join(full_path, item)) for item in sub_items):
                            self.local_tree.insert(node_id, "end", text="Loading...")
                    except:
                        pass
        except Exception as e:
            self.log_message(f"本地目录访问失败: {path} - {str(e)}")

    def on_local_tree_expand(self, event):
        node_id = self.local_tree.focus()
        if node_id and node_id in self.local_tree_nodes:
            path = self.local_tree_nodes[node_id]
            if os.path.exists(path):
                self.populate_local_tree_node(node_id, path)

    def on_local_tree_select(self, event):
        selected = self.local_tree.selection()
        if not selected:
            return

        node_id = selected[0]
        if node_id in self.local_tree_nodes:
            self.local_path = self.local_tree_nodes[node_id]
            self.local_path_entry.delete(0, "end")
            self.local_path_entry.insert(0, self.local_path)
            self.load_local_files(self.local_path)

    def load_local_files(self, path: str):
        for item in self.local_file_list.get_children():
            self.local_file_list.delete(item)

        self.local_sorted_column = "#0"
        self.local_sort_reverse = False

        file_count = 0
        try:
            if os.path.exists(path):
                items = os.listdir(path)

                dirs = sorted([d for d in items if os.path.isdir(os.path.join(path, d))], key=str.lower)
                file_items = sorted([f for f in items if os.path.isfile(os.path.join(path, f))], key=str.lower)

                for item in dirs:
                    item_path = os.path.join(path, item)

                    try:
                        mod_time = datetime.datetime.fromtimestamp(os.path.getmtime(item_path)).strftime("%Y-%m-%d %H:%M")
                        self.local_file_list.insert("", "end", text=item,
                                                    values=("", "文件夹", mod_time),
                                                    tags=("dir",),
                                                    image=self.icons['folder'])
                        file_count += 1
                    except:
                        pass

                for item in file_items:
                    item_path = os.path.join(path, item)

                    try:
                        size = format_size(os.path.getsize(item_path))
                        ext = os.path.splitext(item)[1].upper()[1:] if "." in item else ""
                        mod_time = datetime.datetime.fromtimestamp(os.path.getmtime(item_path)).strftime("%Y-%m-%d %H:%M")
                        file_icon = get_file_icon(self.icons, item)
                        self.local_file_list.insert("", "end", text=item,
                                                    values=(size, ext or "文件", mod_time),
                                                    tags=("file",),
                                                    image=file_icon)
                        file_count += 1
                    except:
                        pass

                self.local_file_list.tag_configure("dir", foreground="#0078d4")
                self.local_file_list.tag_configure("file", foreground="black")

                if self.local_sorted_column:
                    self.sort_local_file_list(self.local_sorted_column)

            self.local_count_var.set(f"本地: {file_count} 个项目")
        except Exception as e:
            self.log_message(f"加载本地文件失败: {path} - {str(e)}")
            self.local_count_var.set("本地: 0 个项目")

    def on_local_file_double_click(self, event):
        item = self.local_file_list.identify_row(event.y) if event else self.local_file_list.selection()
        if not item:
            return

        if isinstance(item, tuple):
            if not item:
                return
            item = item[0]

        item_data = self.local_file_list.item(item)
        tags = item_data.get("tags", [])

        if "dir" in tags:
            dir_name = item_data["text"].strip()
            new_path = os.path.join(self.local_path, dir_name)

            if not os.path.exists(new_path) or not os.path.isdir(new_path):
                return

            self.local_path = new_path
            self.local_path_entry.delete(0, "end")
            self.local_path_entry.insert(0, self.local_path)
            self.load_local_files(new_path)

    def expand_local_tree_to_path(self, target_path: str):
        target_path = os.path.normpath(target_path)

        path_parts = []
        current = target_path
        while current and current != os.path.dirname(current):
            path_parts.insert(0, current)
            current = os.path.dirname(current)
        if current:
            path_parts.insert(0, current)

        for i, path in enumerate(path_parts):
            normalized_path = os.path.normpath(path)

            found_node_id = None
            for node_id, node_path in list(self.local_tree_nodes.items()):
                if os.path.normpath(node_path) == normalized_path:
                    found_node_id = node_id
                    break

            if found_node_id:
                self.local_tree.item(found_node_id, open=True)
                self.populate_local_tree_node(found_node_id, path)
                self.local_tree.master.update_idletasks()
            else:
                if i > 0:
                    parent_path = os.path.normpath(os.path.dirname(path))
                    for parent_node_id, parent_node_path in list(self.local_tree_nodes.items()):
                        if os.path.normpath(parent_node_path) == parent_path:
                            self.local_tree.item(parent_node_id, open=True)
                            self.populate_local_tree_node(parent_node_id, os.path.dirname(path))
                            self.local_tree.master.update_idletasks()

                            for new_node_id, new_node_path in self.local_tree_nodes.items():
                                if os.path.normpath(new_node_path) == normalized_path:
                                    self.local_tree.item(new_node_id, open=True)
                                    self.populate_local_tree_node(new_node_id, path)
                                    self.local_tree.master.update_idletasks()
                                    break
                            break

        for node_id, node_path in list(self.local_tree_nodes.items()):
            if os.path.normpath(node_path) == target_path:
                parent = self.local_tree.parent(node_id)
                while parent:
                    self.local_tree.item(parent, open=True)
                    parent = self.local_tree.parent(parent)

                self.local_tree.selection_set(node_id)
                self.local_tree.focus(node_id)
                self.local_tree.see(node_id)
                self.local_tree.master.update_idletasks()
                return

    def go_local_up(self):
        parent_path = os.path.dirname(self.local_path)
        if parent_path and os.path.exists(parent_path) and parent_path != self.local_path:
            self.local_path = parent_path
            self.local_path_entry.delete(0, "end")
            self.local_path_entry.insert(0, self.local_path)
            self.expand_local_tree_to_path(self.local_path)
            self.load_local_files(self.local_path)

    def on_local_path_enter(self, event):
        path = self.local_path_entry.get()
        if os.path.exists(path) and os.path.isdir(path):
            self.local_path = path
            self.expand_local_tree_to_path(path)
            self.load_local_files(path)

    def show_local_context_menu(self, event):
        menu = Menu(self.local_file_list, tearoff=0)
        selected_items = self.local_file_list.selection()

        if selected_items:
            menu.add_command(label="上传到远程", command=self.callbacks["upload_from_local"])
            menu.add_separator()
            menu.add_command(label="删除", command=self.callbacks["delete_local_items"])
            menu.add_separator()
        menu.add_command(label="刷新", command=lambda: self.load_local_files(self.local_path))

        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    # ---------- 排序 ----------
    def sort_local_file_list(self, col: str):
        if self.local_sorted_column == col:
            self.local_sort_reverse = not self.local_sort_reverse
        else:
            self.local_sorted_column = col
            self.local_sort_reverse = False

        if col == "#0":
            items = [(self.local_file_list.item(child, "text"), child)
                     for child in self.local_file_list.get_children('')]
        else:
            items = [(self.local_file_list.set(child, col), child)
                     for child in self.local_file_list.get_children('')]

        sort_items(self.local_file_list, items, col, self.local_sort_reverse)
        self.update_local_sort_indicator()

    def update_local_sort_indicator(self):
        for col in ["#0"] + list(self.local_file_list["columns"]):
            text = self.local_file_list.heading(col)["text"]
            text = text.replace(" ↑", "").replace(" ↓", "")

            if col == self.local_sorted_column:
                arrow = " ↓" if self.local_sort_reverse else " ↑"
                self.local_file_list.heading(col, text=text + arrow)
            else:
                self.local_file_list.heading(col, text=text)
