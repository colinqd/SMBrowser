import tkinter as tk
from tkinter import ttk, messagebox, filedialog, scrolledtext, Menu, simpledialog
import os
import datetime
import queue
import threading
import shutil
from typing import Optional, Dict, List, Callable, Any

from core.logger import get_logger
from core.constants import NODE_SERVER_ROOT, NODE_SHARE_PREFIX, share_node_path, is_share_node, APP_VERSION
from config.settings import Settings
from config.security import SecurityManager
from core.connection import SMBConnectionManager
from core.file_ops import FileOperations
from core.rclone_wrapper import RcloneWrapper, RcloneConfigManager, get_rclone_path
from core.rclone_ops import RcloneFileOperations
from ui.dialogs.connect_dialog import ConnectDialog
from ui.dialogs.master_password_dialog import MasterPasswordDialog
from ui.dialogs.change_password_dialog import ChangePasswordDialog
from ui.utils.helpers import format_size, parse_size, parse_date, get_local_drives, sort_items
from ui.utils.icons import create_icons, get_file_icon

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD, COPY, ASK
    DND_SUPPORT = True
except ImportError:
    DND_SUPPORT = False
    COPY = None
    ASK = None

logger = get_logger("ui")


class SMBClientBrowser(TkinterDnD.Tk if DND_SUPPORT else tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"SMB文件管理器 v{APP_VERSION}")
        self.geometry("1400x800")
        self.minsize(1000, 600)

        self.task_queue: queue.Queue = queue.Queue()
        # 浏览请求序号：快速切换目录时丢弃过期加载结果
        self._browse_seq = 0
        # 目录树节点正在后台加载的集合，防止同一节点重复加载
        self._loading_nodes: set = set()
        # 统一的 UI 线程调度器：所有后台线程回调都通过它投递到主线程执行
        self._ui_dispatch = lambda fn, *a, **k: self.task_queue.put(lambda: fn(*a, **k))

        self.conn_manager = SMBConnectionManager(ui_dispatch=self._ui_dispatch)
        self.file_ops = FileOperations(self.conn_manager, ui_dispatch=self._ui_dispatch)

        self._init_rclone()

        self.remote_path: str = "/"
        self.local_path: str = os.path.expanduser("~")
        self.servers: Dict = {}
        self.remote_tree_nodes: Dict[str, str] = {}
        self.local_tree_nodes: Dict[str, str] = {}
        self.local_sorted_column: str = ""
        self.local_sort_reverse: bool = False
        self.remote_sorted_column: str = ""
        self.remote_sort_reverse: bool = False

        self.icons = create_icons()

        self.setup_style()
        self.create_widgets()
        self.init_local_browser()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.process_tasks()

        if hasattr(self, 'log_message_init'):
            self.log_message(self.log_message_init)

        if DND_SUPPORT:
            self.setup_drag_drop()

        self.update_local_sort_indicator()
        self.update_remote_sort_indicator()

        self._check_master_password()

    def _init_rclone(self):
        self.rclone_available = False
        self.rclone_ops: Optional[RcloneFileOperations] = None
        self.use_rclone = False

        try:
            rclone_path = get_rclone_path()
            self.rclone_wrapper = RcloneWrapper(rclone_path)
            config_path = self.rclone_wrapper._get_config_path()
            self.rclone_config_mgr = RcloneConfigManager(config_path)

            if self.rclone_wrapper.is_available():
                self.rclone_available = True
                self.rclone_ops = RcloneFileOperations(
                    self.rclone_wrapper, self.rclone_config_mgr,
                    ui_dispatch=self._ui_dispatch
                )
                self.log_message_init = "rclone 可用，已启用高性能传输引擎"
            else:
                self.log_message_init = "rclone 不可用，使用 pysmb 传输引擎"
        except Exception as e:
            self.log_message_init = f"rclone 初始化失败: {e}，使用 pysmb 传输引擎"

    def setup_style(self):
        style = ttk.Style()
        try:
            style.theme_use('vista')
        except:
            try:
                style.theme_use('winnative')
            except:
                try:
                    style.theme_use('clam')
                except:
                    pass

        style.configure("Treeview",
                       font=('Segoe UI', 9),
                       rowheight=24,
                       background="#ffffff",
                       foreground="#000000",
                       fieldbackground="#ffffff")
        style.configure("Treeview.Heading",
                       font=('Segoe UI', 9, 'bold'),
                       background="#f0f0f0",
                       foreground="#000000")
        style.map("Treeview",
                  background=[('selected', '#0078d4')],
                  foreground=[('selected', '#ffffff')])
        style.configure("TLabelframe", font=('Segoe UI', 9))
        style.configure("TButton", font=('Segoe UI', 9))
        style.configure("TLabel", font=('Segoe UI', 9))
        style.configure("TEntry", font=('Segoe UI', 9))
        style.configure("TCombobox", font=('Segoe UI', 9))
        style.configure("Status.TLabel", padding=2, font=('Segoe UI', 8))

        self.configure(bg="#f0f0f0")

    def create_widgets(self):
        self.create_menubar()
        self.create_toolbar()
        self.create_path_bars()
        self.create_main_panes()
        self.create_status_bar()
        self.create_log_area()

    def create_menubar(self):
        menubar = Menu(self)

        file_menu = Menu(menubar, tearoff=0)
        file_menu.add_command(label="连接服务器", command=self.show_connect_dialog, accelerator="Ctrl+N")
        file_menu.add_separator()
        file_menu.add_command(label="退出", command=self.on_close, accelerator="Alt+F4")
        menubar.add_cascade(label="文件", menu=file_menu)

        view_menu = Menu(menubar, tearoff=0)
        view_menu.add_command(label="刷新", command=self.refresh_all, accelerator="F5")
        view_menu.add_separator()
        view_menu.add_command(label="显示传输窗口", command=self.show_transfer_window, accelerator="Ctrl+T")
        menubar.add_cascade(label="查看", menu=view_menu)

        settings_menu = Menu(menubar, tearoff=0)
        settings_menu.add_command(label="修改主密码", command=self.show_change_password_dialog)
        settings_menu.add_command(label="恢复默认主密码", command=self.reset_to_default_password)
        menubar.add_cascade(label="设置", menu=settings_menu)

        help_menu = Menu(menubar, tearoff=0)
        help_menu.add_command(label="关于", command=self.show_about)
        menubar.add_cascade(label="帮助", menu=help_menu)

        self.config(menu=menubar)

        self.bind("<F5>", lambda e: self.refresh_all())
        self.bind("<Control-n>", lambda e: self.show_connect_dialog())
        self.bind("<Control-t>", lambda e: self.show_transfer_window())

    def create_toolbar(self):
        toolbar = ttk.Frame(self)
        toolbar.pack(fill="x", padx=5, pady=2)

        ttk.Button(toolbar, text="新建", command=self.create_folder).pack(side="left", padx=2)
        ttk.Button(toolbar, text="上传", command=self.upload_from_local).pack(side="left", padx=2)
        ttk.Button(toolbar, text="下载", command=self.download_to_local).pack(side="left", padx=2)
        ttk.Separator(toolbar, orient="vertical").pack(side="left", padx=5, fill="y")
        ttk.Button(toolbar, text="删除", command=self.delete_remote_items).pack(side="left", padx=2)
        ttk.Separator(toolbar, orient="vertical").pack(side="left", fill="y", padx=5, pady=3)
        ttk.Button(toolbar, text="刷新", command=self.refresh_all).pack(side="left", padx=2)
        ttk.Separator(toolbar, orient="vertical").pack(side="left", fill="y", padx=5, pady=3)
        ttk.Button(toolbar, text="传输窗口", command=self.show_transfer_window).pack(side="left", padx=2)

        ttk.Separator(toolbar, orient="vertical").pack(side="left", fill="y", padx=5, pady=3)

        self.conn_status_label = ttk.Label(toolbar, text="未连接", foreground="red")
        self.conn_status_label.pack(side="right", padx=10)

    def show_transfer_window(self):
        from ui.dialogs.transfer_progress import get_transfer_manager
        manager = get_transfer_manager()
        manager.show_window(self)

    def create_path_bars(self):
        path_frame = ttk.Frame(self)
        path_frame.pack(fill="x", padx=5, pady=2)

        left_path_frame = ttk.Frame(path_frame)
        left_path_frame.pack(side="left", fill="x", expand=True, padx=(0, 2))

        ttk.Label(left_path_frame, text="本地:").pack(side="left")
        ttk.Button(left_path_frame, text="↑", width=4, command=self.go_local_up).pack(side="left", padx=(2, 0))
        self.local_path_entry = ttk.Entry(left_path_frame)
        self.local_path_entry.pack(side="left", fill="x", expand=True, padx=5)
        self.local_path_entry.bind("<Return>", self.on_local_path_enter)

        right_path_frame = ttk.Frame(path_frame)
        right_path_frame.pack(side="right", fill="x", expand=True, padx=(2, 0))

        ttk.Label(right_path_frame, text="远程:").pack(side="left")
        ttk.Button(right_path_frame, text="↑", width=4, command=self.go_remote_up).pack(side="left", padx=(2, 0))
        self.remote_path_entry = ttk.Entry(right_path_frame)
        self.remote_path_entry.pack(side="left", fill="x", expand=True, padx=5)
        self.remote_path_entry.bind("<Return>", self.on_remote_path_enter)

        self.btn_connect = ttk.Button(right_path_frame, text="连接服务器", command=self.show_connect_dialog)
        self.btn_connect.pack(side="left", padx=5)

    def create_main_panes(self):
        main_paned = ttk.PanedWindow(self, orient="horizontal")
        main_paned.pack(fill="both", expand=True, padx=5, pady=5)

        left_frame = ttk.LabelFrame(main_paned, text="本地文件")
        main_paned.add(left_frame, weight=1)

        self.create_local_panel(left_frame)

        right_frame = ttk.LabelFrame(main_paned, text="远程文件 (SMB)")
        main_paned.add(right_frame, weight=1)

        self.create_remote_panel(right_frame)

    def create_local_panel(self, parent):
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

    def create_remote_panel(self, parent):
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
        self.remote_tree.bind("<Delete>", lambda e: self.delete_remote_tree_selection())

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
        self.remote_file_list.bind("<Delete>", lambda e: self.delete_remote_items())
        self.remote_file_list.bind("<Button-3>", self.show_remote_context_menu)

    def setup_drag_drop(self):
        if not DND_SUPPORT:
            return

        self._local_dragging = False
        self._remote_dragging = False

        self.remote_file_list.drop_target_register(DND_FILES)
        self.remote_file_list.dnd_bind('<<Drop>>', self.on_drop_to_remote)
        self.remote_file_list.dnd_bind('<<DropEnter>>', self.on_drop_enter)
        self.remote_file_list.dnd_bind('<<DropPosition>>', self.on_drop_position)
        self.remote_file_list.dnd_bind('<<DropLeave>>', self.on_drop_leave)

        self.local_file_list.drop_target_register(DND_FILES)
        self.local_file_list.dnd_bind('<<Drop>>', self.on_drop_to_local)
        self.local_file_list.dnd_bind('<<DropEnter>>', self.on_drop_enter)
        self.local_file_list.dnd_bind('<<DropPosition>>', self.on_drop_position)
        self.local_file_list.dnd_bind('<<DropLeave>>', self.on_drop_leave)

        self.drop_target_register(DND_FILES)
        self.dnd_bind('<<Drop>>', self.on_external_drop)

        self.local_file_list.drag_source_register(1, DND_FILES)
        self.local_file_list.dnd_bind('<<DragInitCmd>>', self.on_local_drag_init)
        self.local_file_list.dnd_bind('<<DragEndCmd>>', self.on_local_drag_end)

        self.remote_file_list.drag_source_register(1, DND_FILES)
        self.remote_file_list.dnd_bind('<<DragInitCmd>>', self.on_remote_drag_init)
        self.remote_file_list.dnd_bind('<<DragEndCmd>>', self.on_remote_drag_end)

    def create_status_bar(self):
        status_frame = ttk.Frame(self)
        status_frame.pack(fill="x", side="bottom")

        self.status_var = tk.StringVar(value="就绪")
        self.status_label = ttk.Label(status_frame, textvariable=self.status_var,
                                      relief="sunken", anchor="w", style="Status.TLabel")
        self.status_label.pack(side="left", fill="x", expand=True, padx=2)

        self.local_count_var = tk.StringVar(value="本地: 0 个项目")
        ttk.Label(status_frame, textvariable=self.local_count_var,
                 relief="sunken", anchor="e").pack(side="left", padx=5)

        self.remote_count_var = tk.StringVar(value="远程: 0 个项目")
        ttk.Label(status_frame, textvariable=self.remote_count_var,
                 relief="sunken", anchor="e").pack(side="right", padx=2)

    def create_log_area(self):
        self.log_toggle = ttk.Button(self, text="▼ 显示日志", command=self.toggle_log)
        self.log_toggle.pack(fill="x", padx=5, pady=(0, 5))

        self.log_frame = ttk.LabelFrame(self, text="操作日志")
        self.log_frame.pack(fill="both", expand=True, padx=5, pady=(0, 5))
        self.log_frame.pack_forget()

        self.log_area = scrolledtext.ScrolledText(self.log_frame, height=6, state="disabled")
        self.log_area.pack(fill="both", expand=True, padx=5, pady=5)

        self.log_visible = False

    def toggle_log(self):
        self.log_visible = not self.log_visible
        if self.log_visible:
            self.log_toggle.config(text="▲ 隐藏日志")
            self.log_frame.pack(after=self.log_toggle, fill="both", expand=True, padx=5, pady=(0, 5))
        else:
            self.log_toggle.config(text="▼ 显示日志")
            self.log_frame.pack_forget()

    def log_message(self, message: str):
        self.log_area.config(state="normal")
        timestamp = datetime.datetime.now().strftime("%H:%M:%S")
        self.log_area.insert("end", f"[{timestamp}] {message}\n")
        self.log_area.see("end")
        self.log_area.config(state="disabled")
        # 同步写入文件日志，打包 exe 后可追溯
        logger.info(message)

    def _check_master_password(self):
        has_config = Settings.has_config()
        if has_config or self.servers:
            self._request_master_password(is_first_time=False)
        else:
            self._request_master_password(is_first_time=True)

    def _request_master_password(self, is_first_time: bool):
        if is_first_time:
            if Settings.unlock(SecurityManager.DEFAULT_MASTER_PASSWORD):
                self.servers = Settings.load_servers()
                self.log_message("首次使用，已设置默认主密码")
                self._force_change_default_password()
            else:
                self.log_message("主密码初始化失败，配置将无法保存")
            return

        def on_success(password: str) -> bool:
            if not Settings.unlock(password):
                messagebox.showerror("错误", "主密码错误或配置文件损坏，无法解密已保存的配置", parent=self)
                return False
            self.servers = Settings.load_servers()
            self.log_message("主密码验证成功")
            return True

        dialog = MasterPasswordDialog(self, is_first_time, on_success)
        dialog.show()

    def _force_change_default_password(self):
        """首次使用时强制修改默认主密码 admin，否则无法保存配置"""
        if not Settings.is_using_default_password():
            return

        messagebox.showwarning(
            "安全提示",
            "首次使用，请先修改默认主密码（admin）。\n修改后才能安全保存服务器配置。",
            parent=self)

        while Settings.is_using_default_password():
            result = {"new_password": None, "cancelled": False}

            def on_success(new_password: str):
                if Settings.change_master_password(new_password):
                    result["new_password"] = new_password
                else:
                    messagebox.showerror("错误", "修改主密码失败", parent=self)

            dialog = ChangePasswordDialog(self, on_success)
            dialog.show()

            if result["new_password"]:
                self.log_message("默认主密码已修改")
                messagebox.showinfo("完成", "主密码已修改，现在可以添加服务器配置了。", parent=self)
                return

            # 用户取消：确认是否坚持使用默认密码
            if not messagebox.askyesno(
                    "确认",
                    "仍使用默认主密码 admin 吗？\n不推荐：任何人拿到配置文件都能解密服务器密码。\n\n选择\"是\"继续使用默认密码，\"否\"重新修改。",
                    parent=self):
                continue

            self.log_message("警告: 继续使用默认主密码，配置安全性无法保证")
            return

    def update_status(self, text: str):
        self.status_var.set(text)

    def update_connection_status(self, connected: bool):
        if connected:
            self.conn_status_label.config(text="已连接", foreground="green")
            self.btn_connect.config(text="断开连接", command=self.disconnect)
        else:
            self.conn_status_label.config(text="未连接", foreground="red")
            self.btn_connect.config(text="连接服务器", command=self.show_connect_dialog)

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
            self.local_count_var.set(f"本地: 0 个项目")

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
                self.update_idletasks()
            else:
                if i > 0:
                    parent_path = os.path.normpath(os.path.dirname(path))
                    for parent_node_id, parent_node_path in list(self.local_tree_nodes.items()):
                        if os.path.normpath(parent_node_path) == parent_path:
                            self.local_tree.item(parent_node_id, open=True)
                            self.populate_local_tree_node(parent_node_id, os.path.dirname(path))
                            self.update_idletasks()
                            
                            for new_node_id, new_node_path in self.local_tree_nodes.items():
                                if os.path.normpath(new_node_path) == normalized_path:
                                    self.local_tree.item(new_node_id, open=True)
                                    self.populate_local_tree_node(new_node_id, path)
                                    self.update_idletasks()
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
                self.update_idletasks()
                return

    def go_local_up(self):
        parent_path = os.path.dirname(self.local_path)
        if parent_path and os.path.exists(parent_path) and parent_path != self.local_path:
            self.local_path = parent_path
            self.local_path_entry.delete(0, "end")
            self.local_path_entry.insert(0, self.local_path)
            self.expand_local_tree_to_path(self.local_path)
            self.load_local_files(self.local_path)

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

    def on_local_path_enter(self, event):
        path = self.local_path_entry.get()
        if os.path.exists(path) and os.path.isdir(path):
            self.local_path = path
            self.expand_local_tree_to_path(path)
            self.load_local_files(path)

    def init_remote_browser(self, selected_share: str = ""):
        """构建远程目录树并直接选中实际连接的共享。
        selected_share 为连接层解析后的共享名（可能是自动选择的），
        消除旧实现"先选第一个共享再覆盖"的两段式竞态。"""
        for item in self.remote_tree.get_children():
            self.remote_tree.delete(item)
        self.remote_tree_nodes.clear()

        root_id = self.remote_tree.insert("", "end", text=f" {self.conn_manager.current_server_ip}",
                                           image=self.icons['server'], open=True)
        self.remote_tree_nodes[root_id] = NODE_SERVER_ROOT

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
        if self.remote_tree_nodes.get(parent_id, path) != path:
            return  # 节点路径已变化，丢弃过期结果

        error, dirs = result
        if error:
            self.log_message(f"远程目录访问失败: {path} - {self._clean_error_text(error)}")
            return

        for child in self.remote_tree.get_children(parent_id):
            if child in self.remote_tree_nodes:
                del self.remote_tree_nodes[child]
            self.remote_tree.delete(child)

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
            self.log_message(f"目录访问失败: {path} - {self._clean_error_text(error)}")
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
        self.update_idletasks()

        if target_path == '/':
            self.remote_tree.selection_set(share_node_id)
            self.remote_tree.focus(share_node_id)
            self.remote_tree.see(share_node_id)
            self.update_idletasks()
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
                self.update_idletasks()
            else:
                if i > 0:
                    parent_path = '/'.join(path.rsplit('/', 1)[:-1]) or '/'
                    for parent_node_id, parent_node_path in list(self.remote_tree_nodes.items()):
                        if parent_node_path == parent_path:
                            self.remote_tree.item(parent_node_id, open=True)
                            self.populate_remote_tree_node(parent_node_id, parent_path)
                            self.update_idletasks()
                            
                            for new_node_id, new_node_path in self.remote_tree_nodes.items():
                                if new_node_path == path:
                                    self.remote_tree.item(new_node_id, open=True)
                                    self.populate_remote_tree_node(new_node_id, path)
                                    self.update_idletasks()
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
                self.update_idletasks()
                return

    def show_local_context_menu(self, event):
        menu = Menu(self, tearoff=0)
        selected_items = self.local_file_list.selection()

        if selected_items:
            menu.add_command(label="上传到远程", command=self.upload_from_local)
            menu.add_separator()
            menu.add_command(label="删除", command=self.delete_local_items)
            menu.add_separator()
        menu.add_command(label="刷新", command=lambda: self.load_local_files(self.local_path))

        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def show_remote_context_menu(self, event):
        menu = Menu(self, tearoff=0)
        row = self.remote_file_list.identify_row(event.y)
        if row and row not in self.remote_file_list.selection():
            self.remote_file_list.selection_set(row)
            self.remote_file_list.focus(row)
        selected_items = self.remote_file_list.selection()

        if selected_items:
            menu.add_command(label="下载到本地", command=self.download_to_local)
            menu.add_separator()
            menu.add_command(label="删除", command=self.delete_remote_items)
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
        menu = Menu(self, tearoff=0)
        if node_path.startswith("/"):
            menu.add_command(label="删除目录（含全部内容）", command=self.delete_remote_tree_selection)

        if menu.index("end") is None:
            return

        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def on_drop_enter(self, event):
        event.widget.focus_force()
        return event.action

    def on_drop_position(self, event):
        return event.action

    def on_drop_leave(self, event):
        return event.action

    def on_local_drag_init(self, event):
        if self._local_dragging:
            return 'break'

        selection = self.local_file_list.selection()
        if not selection:
            return 'break'

        data = []
        for item_id in selection:
            item = self.local_file_list.item(item_id)
            filename = item["text"].strip()
            full_path = os.path.join(self.local_path, filename)
            if os.path.exists(full_path):
                data.append(full_path)

        if data:
            self._local_dragging = True
            return ((ASK, COPY), (DND_FILES,), tuple(data))
        return 'break'

    def on_local_drag_end(self, event):
        self._local_dragging = False

    def on_remote_drag_init(self, event):
        if self._remote_dragging:
            return 'break'

        if not self.conn_manager.conn or not self.conn_manager.current_share:
            return 'break'

        selection = self.remote_file_list.selection()
        if not selection:
            return 'break'

        data = []
        for item_id in selection:
            item = self.remote_file_list.item(item_id)
            filename = item["text"].strip()
            full_path = os.path.join(self.remote_path, filename).replace("\\", "/")
            data.append(f"{self.conn_manager.current_share}{full_path}")

        if data:
            self._remote_dragging = True
            return ((ASK, COPY), (DND_FILES,), tuple(data))
        return 'break'

    def on_remote_drag_end(self, event):
        self._remote_dragging = False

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

    def update_local_sort_indicator(self):
        for col in ["#0"] + list(self.local_file_list["columns"]):
            text = self.local_file_list.heading(col)["text"]
            text = text.replace(" ↑", "").replace(" ↓", "")

            if col == self.local_sorted_column:
                arrow = " ↓" if self.local_sort_reverse else " ↑"
                self.local_file_list.heading(col, text=text + arrow)
            else:
                self.local_file_list.heading(col, text=text)

    def update_remote_sort_indicator(self):
        for col in ["#0"] + list(self.remote_file_list["columns"]):
            text = self.remote_file_list.heading(col)["text"]
            text = text.replace(" ↑", "").replace(" ↓", "")

            if col == self.remote_sorted_column:
                arrow = " ↓" if self.remote_sort_reverse else " ↑"
                self.remote_file_list.heading(col, text=text + arrow)
            else:
                self.remote_file_list.heading(col, text=text)

    def show_connect_dialog(self):
        dialog = ConnectDialog(
            self,
            self.servers,
            self.connect_to_server,
            self.save_connection_config
        )
        dialog.show()

    def save_connection_config(self, config_name: str, server_ip: str, port: str,
                               username: str, password: str, share_name: str, smb_version: str) -> bool:
        previous_config = self.servers.get(config_name)
        self.servers[config_name] = {
            "server_ip": server_ip,
            "port": port,
            "username": username,
            "password": password,
            "share_name": share_name,
            "smb_version": smb_version
        }
        
        if not Settings.save_servers(self.servers):
            if previous_config is None:
                self.servers.pop(config_name, None)
            else:
                self.servers[config_name] = previous_config
            self.log_message(f"配置保存失败: {config_name}")
            return False

        self.log_message(f"配置已保存: {config_name}")
        return True

    def connect_to_server(self, server_ip: str, port: str, username: str,
                       password: str, share_name: str, smb_version_choice: str):
        if not server_ip:
            messagebox.showerror("错误", "请输入服务器地址")
            return

        def on_connected(resolved_share, requested_share):
            self.update_connection_status(True)
            self.update_status("连接成功")
            self.log_message("服务器连接成功")
            if requested_share:
                self.log_message(f"已连接共享: {resolved_share}")
            else:
                self.log_message(f"未指定共享，已自动选择: {resolved_share}")

            if self.rclone_available and self.rclone_ops:
                try:
                    remote_name = f"smb_{server_ip.replace('.', '_')}"
                    self.rclone_ops.setup_remote(
                        name=remote_name,
                        host=server_ip,
                        username=username,
                        password=password,
                        port=int(port) if port.isdigit() else 445,
                    )
                    self.use_rclone = True
                    self.log_message(f"rclone 远程配置已创建: {remote_name}")
                except Exception as e:
                    self.use_rclone = False
                    self.log_message(f"rclone 配置失败，使用 pysmb: {e}")

            # 直接选中实际连接的共享，不再有两段式覆盖
            self.init_remote_browser(resolved_share)

        def on_failed(message):
            self.update_connection_status(False)
            self.update_status(message)
            self.log_message(message)
            messagebox.showerror("连接失败", message)

        # 回调由 SMBConnectionManager 通过 ui_dispatch 投递到主线程
        self.conn_manager.connect_async(
            server_ip, port, username, password, share_name, smb_version_choice,
            on_connected, on_failed
        )

    def disconnect(self):
        self.conn_manager.disconnect()
        self.use_rclone = False

        self.update_connection_status(False)
        self.update_status("已断开连接")
        self.log_message("已断开连接")

        for item in self.remote_tree.get_children():
            self.remote_tree.delete(item)
        for item in self.remote_file_list.get_children():
            self.remote_file_list.delete(item)

        self.remote_tree_nodes.clear()
        self.remote_path_entry.delete(0, "end")
        self.remote_count_var.set("远程: 0 个项目")

    def refresh_all(self):
        self.load_local_files(self.local_path)
        self.load_remote_files()
        self.log_message("已刷新")
        self.update_status("已刷新")

    def create_folder(self):
        if not self.conn_manager.conn or not self.conn_manager.current_share:
            messagebox.showwarning("提示", "请先连接到服务器")
            return

        folder_name = simpledialog.askstring("新建文件夹", "输入文件夹名称:")
        if not folder_name:
            return

        if any(char in folder_name for char in '\\/:*?"<>|'):
            messagebox.showerror("错误", "文件夹名称包含非法字符: \\ / : * ? \" < > |")
            return

        new_path = os.path.join(self.remote_path, folder_name).replace("\\", "/")

        try:
            self.conn_manager.create_directory(self.conn_manager.current_share, new_path)
            self.log_message(f"文件夹已创建: {new_path}")
            self.load_remote_files()
            self.expand_remote_tree_to_path(self.remote_path)
        except Exception as e:
            self.log_message(f"创建失败: {str(e)}")
            messagebox.showerror("错误", f"目录创建失败: {str(e)}")

    def upload_from_local(self):
        selected_items = self.local_file_list.selection()
        if not selected_items:
            messagebox.showwarning("提示", "请先在本地选择要上传的文件")
            return

        if not self.conn_manager.conn or not self.conn_manager.current_share:
            messagebox.showwarning("提示", "请先连接到服务器")
            return

        raw_files = []
        for item_id in selected_items:
            item = self.local_file_list.item(item_id)
            filename = item["text"].strip()
            local_path = os.path.join(self.local_path, filename)
            tags = item.get("tags", [])
            is_dir = "dir" in tags

            if os.path.exists(local_path):
                raw_files.append((filename, local_path, is_dir))

        if not raw_files:
            return

        from ui.dialogs.transfer_progress import get_transfer_manager, TransferItem
        manager = get_transfer_manager()
        manager.show_window(self)

        expanded_files = []
        task_items = []
        for filename, local_path, is_dir in raw_files:
            if is_dir:
                dir_item = TransferItem(filename, local_path,
                                        os.path.join(self.remote_path, filename).replace("\\", "/"),
                                        True, True)
                task_items.append(dir_item)
                expanded_files.append((filename, local_path, True))

                sub_items = self.file_ops.enumerate_local_dir(local_path)
                for rel_path, full_path, sub_is_dir in sub_items:
                    remote_rel = os.path.join(filename, rel_path).replace("\\", "/")
                    sub_item = TransferItem(
                        rel_path, full_path,
                        os.path.join(self.remote_path, remote_rel).replace("\\", "/"),
                        True, sub_is_dir
                    )
                    task_items.append(sub_item)
                    expanded_files.append((remote_rel, full_path, sub_is_dir))
            else:
                item = TransferItem(filename, local_path,
                                    os.path.join(self.remote_path, filename).replace("\\", "/"),
                                    True, False)
                task_items.append(item)
                expanded_files.append((filename, local_path, False))

        task = manager.create_task(task_items)
        task_id = task.task_id

        def on_progress(filename, current, total):
            self.update_status(f"上传: {filename} ({current}/{total})")

        def on_complete(success, total):
            self.update_status("上传完成")
            manager.complete_task(task_id)
            self.load_remote_files()

        def on_error(filename, error):
            pass

        if self.use_rclone and self.rclone_ops:
            self.rclone_ops.upload_files_async(
                expanded_files, self.remote_path,
                on_progress, on_complete, on_error, self.log_message,
                manager, task_id
            )
        else:
            self.file_ops.upload_files_async(
                expanded_files, self.remote_path,
                on_progress, on_complete, on_error, self.log_message,
                manager, task_id
            )

    def upload_files_by_path(self, file_paths):
        if not self.conn_manager.conn or not self.conn_manager.current_share:
            return

        raw_files = []
        for path in file_paths:
            filename = os.path.basename(path)
            is_dir = os.path.isdir(path)
            raw_files.append((filename, path, is_dir))

        from ui.dialogs.transfer_progress import get_transfer_manager, TransferItem
        manager = get_transfer_manager()
        manager.show_window(self)

        expanded_files = []
        task_items = []
        for filename, local_path, is_dir in raw_files:
            if is_dir:
                dir_item = TransferItem(filename, local_path,
                                        os.path.join(self.remote_path, filename).replace("\\", "/"),
                                        True, True)
                task_items.append(dir_item)
                expanded_files.append((filename, local_path, True))

                sub_items = self.file_ops.enumerate_local_dir(local_path)
                for rel_path, full_path, sub_is_dir in sub_items:
                    remote_rel = os.path.join(filename, rel_path).replace("\\", "/")
                    sub_item = TransferItem(
                        rel_path, full_path,
                        os.path.join(self.remote_path, remote_rel).replace("\\", "/"),
                        True, sub_is_dir
                    )
                    task_items.append(sub_item)
                    expanded_files.append((remote_rel, full_path, sub_is_dir))
            else:
                item = TransferItem(filename, local_path,
                                    os.path.join(self.remote_path, filename).replace("\\", "/"),
                                    True, False)
                task_items.append(item)
                expanded_files.append((filename, local_path, False))

        task = manager.create_task(task_items)
        task_id = task.task_id

        def on_progress(filename, current, total):
            self.update_status(f"上传: {filename} ({current}/{total})")

        def on_complete(success, total):
            self.update_status("上传完成")
            manager.complete_task(task_id)
            self.load_remote_files()

        def on_error(filename, error):
            pass

        if self.use_rclone and self.rclone_ops:
            self.rclone_ops.upload_files_async(
                expanded_files, self.remote_path,
                on_progress, on_complete, on_error, self.log_message,
                manager, task_id
            )
        else:
            self.file_ops.upload_files_async(
                expanded_files, self.remote_path,
                on_progress, on_complete, on_error, self.log_message,
                manager, task_id
            )

    def download_to_local(self):
        selected_items = self.remote_file_list.selection()
        if not selected_items:
            messagebox.showwarning("提示", "请先在远程选择要下载的文件")
            return

        if not self.conn_manager.conn or not self.conn_manager.current_share:
            messagebox.showwarning("提示", "请先连接到服务器")
            return

        raw_files = []
        for item_id in selected_items:
            item = self.remote_file_list.item(item_id)
            filename = item["text"].strip()
            tags = item.get("tags", [])
            is_dir = "dir" in tags

            remote_path = os.path.join(self.remote_path, filename).replace("\\", "/")
            local_path = os.path.join(self.local_path, filename)
            raw_files.append((filename, remote_path, local_path, is_dir))

        if not raw_files:
            return

        from ui.dialogs.transfer_progress import get_transfer_manager, TransferItem
        manager = get_transfer_manager()
        manager.show_window(self)

        expanded_files = []
        task_items = []
        for filename, remote_path, local_path, is_dir in raw_files:
            if is_dir:
                dir_item = TransferItem(filename, remote_path, local_path, False, True)
                task_items.append(dir_item)
                expanded_files.append((filename, remote_path, local_path, True))

                sub_items = self.file_ops.enumerate_remote_dir(remote_path, remote_path)
                for rel_path, sub_remote_path, sub_is_dir in sub_items:
                    # rel_path 现在是相对于 remote_path 的路径（如 "a/c.txt"）
                    sub_name = rel_path
                    sub_local_path = os.path.join(local_path, sub_name)
                    sub_item = TransferItem(sub_name, sub_remote_path, sub_local_path, False, sub_is_dir)
                    task_items.append(sub_item)
                    expanded_files.append((sub_name, sub_remote_path, sub_local_path, sub_is_dir))
            else:
                item = TransferItem(filename, remote_path, local_path, False, False)
                task_items.append(item)
                expanded_files.append((filename, remote_path, local_path, False))

        task = manager.create_task(task_items)
        task_id = task.task_id

        def on_progress(filename, current, total):
            self.update_status(f"下载: {filename} ({current}/{total})")

        def on_complete(success, total):
            self.update_status("下载完成")
            manager.complete_task(task_id)
            self.load_local_files(self.local_path)

        def on_error(filename, error):
            pass

        if self.use_rclone and self.rclone_ops:
            self.rclone_ops.download_files_async(
                expanded_files, self.local_path,
                on_progress, on_complete, on_error, self.log_message,
                manager, task_id
            )
        else:
            self.file_ops.download_files_async(
                expanded_files, self.local_path,
                on_progress, on_complete, on_error, self.log_message,
                manager, task_id
            )

    def delete_local_items(self):
        selected_items = self.local_file_list.selection()
        if not selected_items:
            messagebox.showwarning("警告", "请先选择要删除的文件或目录")
            return

        items_to_delete = []
        for item_id in selected_items:
            item = self.local_file_list.item(item_id)
            item_name = item["text"].strip()
            tags = item.get("tags", [])
            is_dir = "dir" in tags
            full_path = os.path.join(self.local_path, item_name)
            items_to_delete.append((item_name, full_path, is_dir))

        if not items_to_delete:
            return

        confirm_msg = f"确定要删除选中的 {len(items_to_delete)} 个项目吗？\n此操作不可恢复！"
        if not messagebox.askyesno("确认删除", confirm_msg):
            return

        def on_complete(success):
            self.update_status("删除完成")
            messagebox.showinfo("完成", f"成功删除 {success} 个项目")
            self.load_local_files(self.local_path)

        def on_error(name, error):
            self.log_message(f"删除失败[{name}]: {error}")

        self.file_ops.delete_local_items_async(
            items_to_delete,
            on_complete, on_error, self.log_message
        )

    def delete_remote_items(self):
        selected_items = self.remote_file_list.selection()
        if not selected_items:
            if self.remote_tree.selection():
                self.delete_remote_tree_selection()
            else:
                messagebox.showwarning("警告", "请先选择要删除的文件或目录")
            return

        if not self.conn_manager.conn or not self.conn_manager.current_share:
            messagebox.showwarning("提示", "请先连接到服务器")
            return

        items_to_delete = []
        for item_id in selected_items:
            item = self.remote_file_list.item(item_id)
            item_name = item["text"].strip()
            tags = item.get("tags", [])
            is_dir = "dir" in tags
            full_path = os.path.join(self.remote_path, item_name).replace("\\", "/")
            items_to_delete.append((item_name, full_path, is_dir))

        if not items_to_delete:
            return

        confirm_msg = f"确定要删除选中的 {len(items_to_delete)} 个项目吗？"
        if not messagebox.askyesno("确认删除", confirm_msg):
            return

        # 即时反馈：确认后立刻显示删除中状态，避免大目录删除时界面"无反应"
        self.update_status(f"正在删除 {len(items_to_delete)} 个项目...")
        self.log_message(f"开始删除 {len(items_to_delete)} 个项目")

        failures = []

        # 固定发起删除时的共享名，重连/切换共享不会影响在途删除
        pinned_share = self.conn_manager.current_share

        def on_complete(success):
            self._finish_remote_delete(success, list(failures))

        def on_error(name, error):
            clean = self._clean_error_text(error)
            failures.append((name, clean))
            self.log_message(f"删除失败[{name}]: {clean}")

        self.file_ops.delete_remote_items_async(
            items_to_delete,
            on_complete, on_error, self.log_message,
            share=pinned_share
        )

    @staticmethod
    def _clean_error_text(msg) -> str:
        """去掉 pysmb 错误附带的 SMB 报文 dump，只保留可读原因"""
        if not msg:
            return ""
        text = str(msg).split("====================")[0]
        text = text.replace("\r", " ").replace("\n", " ")
        return " ".join(text.split())[:400]

    def _finish_remote_delete(self, success, failures):
        self.update_status("删除完成")
        # 完成后主动刷新目录，再报告结果
        self.load_remote_files()
        total = success + len(failures)
        if failures:
            messagebox.showwarning(
                "删除完成",
                f"删除完成：成功 {success} 个，失败 {len(failures)} 个（共 {total} 个）。\n\n首个错误：\n{failures[0][1]}"
            )
        else:
            messagebox.showinfo("删除完成", f"删除完成：成功删除 {success} 个项目")

    def delete_remote_tree_selection(self):
        selected = self.remote_tree.selection()
        if not selected:
            messagebox.showwarning("警告", "请先选择要删除的目录")
            return

        node_id = selected[0]
        node_path = self.remote_tree_nodes.get(node_id, "")
        if not node_path.startswith("/"):
            messagebox.showwarning("提示", "请选择共享下的目录节点")
            return

        if not self.conn_manager.conn or not self.conn_manager.current_share:
            messagebox.showwarning("提示", "请先连接到服务器")
            return

        share_name = self._get_share_name_from_node(node_id)
        if not share_name:
            messagebox.showerror("错误", "无法确定该目录所属的共享")
            return

        dir_name = node_path.rstrip("/").split("/")[-1]
        if not messagebox.askyesno("确认删除",
                                   f"确定要删除目录 '{dir_name}' 及其全部内容吗？\n此操作不可恢复！"):
            return

        # 即时反馈：确认后立刻显示删除中状态
        self.update_status(f"正在删除目录 {dir_name} ...")
        self.log_message(f"开始删除目录: {share_name}{node_path}")

        failures = []

        def on_complete(success):
            self._finish_remote_tree_delete(success, list(failures), node_id, node_path, share_name)

        def on_error(name, error):
            clean = self._clean_error_text(error)
            failures.append((name, clean))
            self.log_message(f"删除失败[{name}]: {clean}")

        # 从树节点解析出的共享名固定传入，不依赖全局 current_share
        self.file_ops.delete_remote_items_async(
            [(dir_name, node_path, True)],
            on_complete, on_error, self.log_message,
            share=share_name
        )

    def _finish_remote_tree_delete(self, success, failures, node_id, node_path, share):
        self.update_status("删除完成")
        # 完成后主动刷新目录树和文件列表，再报告结果
        self._refresh_remote_tree_after_delete(node_id, node_path, share)
        self.load_remote_files()
        if failures:
            messagebox.showerror(
                "删除完成",
                f"删除目录 '{failures[0][0]}' 失败：\n{failures[0][1]}"
            )
        else:
            messagebox.showinfo("删除完成", f"删除完成：目录 '{node_path.rstrip('/').split('/')[-1]}' 已全部删除")

    def _refresh_remote_tree_after_delete(self, deleted_node_id, deleted_path, share):
        parent_node = self.remote_tree.parent(deleted_node_id)
        parent_path = self.remote_tree_nodes.get(parent_node, "")
        parent_component = "/".join(deleted_path.rstrip("/").split("/")[:-1]) or "/"

        if self.remote_path == deleted_path or self.remote_path.startswith(deleted_path.rstrip("/") + "/"):
            self.remote_path = parent_component
            self.remote_path_entry.delete(0, "end")
            self.remote_path_entry.insert(0, f"{share}{self.remote_path}")

        if parent_node:
            if parent_path.startswith(NODE_SHARE_PREFIX):
                self.populate_remote_share_node(parent_node, share)
            elif parent_path.startswith("/"):
                self.populate_remote_tree_node(parent_node, parent_path)

    def on_external_drop(self, event):
        if not self.conn_manager.conn or not self.conn_manager.current_share:
            messagebox.showwarning("提示", "请先连接到服务器")
            return

        files = self.parse_dnd_files(event.data)
        if files:
            self.upload_files_by_path(files)

    def on_drop_to_remote(self, event):
        if not self.conn_manager.conn or not self.conn_manager.current_share:
            messagebox.showwarning("提示", "请先连接到服务器")
            return

        if self._local_dragging:
            self.upload_from_local()
            return event.action

        files = self.parse_dnd_files(event.data)
        if files:
            self.upload_files_by_path(files)

        return event.action

    def on_drop_to_local(self, event):
        if self._remote_dragging:
            if not self.conn_manager.conn or not self.conn_manager.current_share:
                messagebox.showwarning("提示", "请先连接到服务器")
                return event.action
            self.download_to_local()
            return event.action

        files = self.parse_dnd_files(event.data)
        if files:
            for src_path in files:
                filename = os.path.basename(src_path)
                dest_path = os.path.join(self.local_path, filename)
                try:
                    if os.path.isdir(src_path):
                        if os.path.exists(dest_path):
                            shutil.rmtree(dest_path)
                        shutil.copytree(src_path, dest_path)
                    else:
                        shutil.copy2(src_path, dest_path)
                    self.log_message(f"已复制: {filename}")
                except Exception as e:
                    self.log_message(f"复制失败[{filename}]: {str(e)}")
            self.load_local_files(self.local_path)

        return event.action

    def parse_dnd_files(self, data):
        files = []
        if data:
            try:
                paths = self.tk.splitlist(data)
                for path in paths:
                    path = path.strip()
                    if path and os.path.exists(path):
                        files.append(path)
            except:
                data = data.strip()
                if data.startswith('{') and data.endswith('}'):
                    data = data[1:-1]
                paths = data.split('} {')
                for path in paths:
                    path = path.strip('{}').strip()
                    if path and os.path.exists(path):
                        files.append(path)
        return files

    def show_change_password_dialog(self):
        def on_success(new_password: str):
            if Settings.change_master_password(new_password):
                self.log_message("主密码修改成功")
                messagebox.showinfo("成功", "主密码修改成功！\n请牢记您的新主密码。")
            else:
                messagebox.showerror("错误", "主密码修改失败")

        dialog = ChangePasswordDialog(self, on_success)
        dialog.show()

    def reset_to_default_password(self):
        result = messagebox.askyesno(
            "确认恢复",
            "恢复默认主密码将：\n\n"
            "1. 清空所有保存的服务器连接配置\n"
            "2. 重置主密码为默认值 'admin'\n\n"
            "此操作不可恢复！\n\n"
            "确定要继续吗？"
        )
        if result:
            if Settings.clear_all_settings():
                self.servers = {}
                self.log_message("已恢复默认主密码，所有配置已清空")
                messagebox.showinfo("成功", "已恢复默认主密码 'admin'\n\n所有保存的连接配置已清空。")
            else:
                messagebox.showerror("错误", "恢复默认主密码失败")

    def show_about(self):
        about_text = f"""SMB文件管理器 v{APP_VERSION}

双栏本地-远程文件管理器，支持拖拽操作。

功能特性:
• 双栏文件浏览（本地+远程）
• 服务器连接管理
• 文件上传/下载（支持拖拽）
• 目录自动展开
• 文件列表排序
• 批量操作
• 操作日志
• 异步加载：浏览/传输/删除不冻结界面
• 文件日志: logs/smbwin.log
"""
        messagebox.showinfo("关于", about_text)

    def process_tasks(self):
        try:
            while True:
                task = self.task_queue.get_nowait()
                try:
                    task()
                except Exception as e:
                    try:
                        self.log_message(f"界面任务执行失败: {e}")
                    except Exception:
                        pass
        except queue.Empty:
            pass
        finally:
            self.after(100, self.process_tasks)

    def _count_active_tasks(self) -> int:
        """统计在途任务数：传输中的项目 + 后台删除等（通过活动线程粗略估计）。"""
        running = 0
        try:
            from ui.dialogs.transfer_progress import get_transfer_manager
            stats = get_transfer_manager().get_statistics()
            running = stats.get('running', 0)
        except Exception:
            pass
        return running

    def on_close(self):
        active = self._count_active_tasks()
        if active > 0:
            if not messagebox.askyesno(
                    "确认退出",
                    f"仍有 {active} 个任务正在传输。\n现在退出将中断这些任务，可能导致传输不完整。\n\n确定要退出吗？"):
                return
            try:
                self.rclone_ops.cancel()
            except Exception:
                pass
        if self.conn_manager.conn:
            try:
                self.conn_manager.disconnect()
                self.log_message("连接已关闭")
            except Exception as e:
                logger.warning(f"断开连接异常（忽略）: {e}")
        logger.info("程序退出")
        self.destroy()
