import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext, Menu, simpledialog
import os
import datetime
import queue
import threading
import shutil
from typing import Optional, Dict

from core.logger import get_logger
from core.constants import NODE_SHARE_PREFIX, APP_VERSION
from config.settings import Settings
from config.security import SecurityManager
from core.connection import SMBConnectionManager
from core.file_ops import FileOperations
from core.rclone_wrapper import RcloneWrapper, RcloneConfigManager, get_rclone_path
from core.rclone_ops import RcloneFileOperations
from ui.transfer_coordinator import TransferCoordinator, clean_error_text
from ui.panels.remote_browser import RemoteBrowserPanel
from ui.panels.local_browser import LocalBrowserPanel
from ui.dialogs.connect_dialog import ConnectDialog
from ui.dialogs.master_password_dialog import MasterPasswordDialog
from ui.dialogs.change_password_dialog import ChangePasswordDialog
from ui.utils.icons import create_icons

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
        # 统一的 UI 线程调度器：所有后台线程回调都通过它投递到主线程执行
        self._ui_dispatch = lambda fn, *a, **k: self.task_queue.put(lambda: fn(*a, **k))

        self.conn_manager = SMBConnectionManager(ui_dispatch=self._ui_dispatch)
        self.file_ops = FileOperations(self.conn_manager, ui_dispatch=self._ui_dispatch)
        # 传输/删除编排（纯逻辑，UI 回调注入）
        self.coordinator = TransferCoordinator(
            self.conn_manager, self.file_ops,
            ui_dispatch=self._ui_dispatch,
            log_message=self.log_message,
            update_status=self.update_status)

        self._init_rclone()
        self.coordinator.rclone_ops = self.rclone_ops
        self.coordinator.use_rclone = self.rclone_available

        self.servers: Dict = {}

        self.icons = create_icons()

        # 本地浏览面板（第3步拆分：树+列表+排序）
        self.local_browser = LocalBrowserPanel(
            self.icons, self.log_message,
            callbacks={
                "upload_from_local": self.upload_from_local,
                "delete_local_items": self.delete_local_items,
            })

        # 远程浏览面板（第2步拆分：树+列表+异步加载+排序）
        self.remote_browser = RemoteBrowserPanel(
            self.conn_manager, self.icons, self._ui_dispatch,
            self.log_message, self.update_status,
            callbacks={
                "download_to_local": self.download_to_local,
                "delete_items": self.delete_remote_items,
                "delete_tree_selection": self.delete_remote_tree_selection,
            })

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
        # 路径输入框所有权交给本地面板
        self.local_browser.local_path_entry = self.local_path_entry

        right_path_frame = ttk.Frame(path_frame)
        right_path_frame.pack(side="right", fill="x", expand=True, padx=(2, 0))

        ttk.Label(right_path_frame, text="远程:").pack(side="left")
        ttk.Button(right_path_frame, text="↑", width=4, command=self.go_remote_up).pack(side="left", padx=(2, 0))
        self.remote_path_entry = ttk.Entry(right_path_frame)
        self.remote_path_entry.pack(side="left", fill="x", expand=True, padx=5)
        self.remote_path_entry.bind("<Return>", self.on_remote_path_enter)
        # 路径输入框布局在共享的路径栏，所有权交给远程面板
        self.remote_browser.remote_path_entry = self.remote_path_entry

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
        self.local_browser.build_panel(parent)

    def create_remote_panel(self, parent):
        self.remote_browser.build_panel(parent)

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

        # 本地计数变量由 LocalBrowserPanel 持有
        ttk.Label(status_frame, textvariable=self.local_count_var,
                 relief="sunken", anchor="e").pack(side="left", padx=5)

        # 远程计数变量由 RemoteBrowserPanel 持有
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



    # ---------- 本地浏览面板委托（第3步拆分：实现见 ui/panels/local_browser.py）----------
    @property
    def local_tree(self): return self.local_browser.local_tree
    @property
    def local_file_list(self): return self.local_browser.local_file_list
    @property
    def local_tree_nodes(self): return self.local_browser.local_tree_nodes
    @property
    def local_count_var(self): return self.local_browser.local_count_var
    @property
    def local_path(self): return self.local_browser.local_path
    @local_path.setter
    def local_path(self, value): self.local_browser.local_path = value
    @property
    def local_path_entry(self): return self.local_browser.local_path_entry
    @local_path_entry.setter
    def local_path_entry(self, value): self.local_browser.local_path_entry = value

    def init_local_browser(self):
        self.local_browser.init_local_browser()

    def populate_local_tree_node(self, parent_id: str, path: str):
        self.local_browser.populate_local_tree_node(parent_id, path)

    def load_local_files(self, path: str):
        self.local_browser.load_local_files(path)

    def expand_local_tree_to_path(self, target_path: str):
        self.local_browser.expand_local_tree_to_path(target_path)

    def go_local_up(self):
        self.local_browser.go_local_up()

    def on_local_path_enter(self, event):
        return self.local_browser.on_local_path_enter(event)

    def sort_local_file_list(self, col: str):
        self.local_browser.sort_local_file_list(col)

    def update_local_sort_indicator(self):
        self.local_browser.update_local_sort_indicator()

    # ---------- 远程浏览面板委托（第2步拆分：实现见 ui/panels/remote_browser.py）----------
    @property
    def remote_tree(self): return self.remote_browser.remote_tree
    @property
    def remote_file_list(self): return self.remote_browser.remote_file_list
    @property
    def remote_tree_nodes(self): return self.remote_browser.remote_tree_nodes
    @property
    def remote_count_var(self): return self.remote_browser.remote_count_var
    @property
    def remote_path_entry(self): return self.remote_browser.remote_path_entry
    @remote_path_entry.setter
    def remote_path_entry(self, value): self.remote_browser.remote_path_entry = value
    @property
    def remote_path(self): return self.remote_browser.remote_path
    @remote_path.setter
    def remote_path(self, value): self.remote_browser.remote_path = value
    @property
    def _browse_seq(self): return self.remote_browser._browse_seq
    @_browse_seq.setter
    def _browse_seq(self, value): self.remote_browser._browse_seq = value
    @property
    def _loading_nodes(self): return self.remote_browser._loading_nodes

    def init_remote_browser(self, selected_share=""):
        self.remote_browser.init_remote_browser(selected_share)

    def load_remote_files(self):
        self.remote_browser.load_remote_files()

    def go_remote_up(self):
        self.remote_browser.go_remote_up()

    def on_remote_path_enter(self, event):
        return self.remote_browser.on_remote_path_enter(event)

    def expand_remote_tree_to_path(self, target_path: str):
        self.remote_browser.expand_remote_tree_to_path(target_path)

    def populate_remote_tree_node(self, parent_id: str, path: str):
        self.remote_browser.populate_remote_tree_node(parent_id, path)

    def populate_remote_share_node(self, parent_id: str, share_name: str):
        self.remote_browser.populate_remote_share_node(parent_id, share_name)

    def sort_remote_file_list(self, col: str):
        self.remote_browser.sort_remote_file_list(col)

    def update_remote_sort_indicator(self):
        self.remote_browser.update_remote_sort_indicator()

    def _get_share_name_from_node(self, node_id: str) -> str:
        return self.remote_browser._get_share_name_from_node(node_id)

    def _render_remote_files(self, token, share, path, result):
        self.remote_browser._render_remote_files(token, share, path, result)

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
                    self.coordinator.use_rclone = True
                    self.log_message(f"rclone 远程配置已创建: {remote_name}")
                except Exception as e:
                    self.coordinator.use_rclone = False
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
        self.coordinator.use_rclone = False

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

        from ui.dialogs.transfer_progress import get_transfer_manager
        get_transfer_manager().show_window(self)
        self.coordinator.upload(raw_files, self.remote_path,
                                on_done=self.load_remote_files)

    def upload_files_by_path(self, file_paths):
        if not self.conn_manager.conn or not self.conn_manager.current_share:
            return

        raw_files = []
        for path in file_paths:
            raw_files.append((os.path.basename(path), path, os.path.isdir(path)))

        if not raw_files:
            return

        from ui.dialogs.transfer_progress import get_transfer_manager
        get_transfer_manager().show_window(self)
        self.coordinator.upload(raw_files, self.remote_path,
                                on_done=self.load_remote_files)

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

        from ui.dialogs.transfer_progress import get_transfer_manager
        get_transfer_manager().show_window(self)
        self.coordinator.download(raw_files, self.local_path,
                                  on_done=lambda: self.load_local_files(self.local_path))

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

        # 固定发起删除时的共享名，重连/切换共享不会影响在途删除
        pinned_share = self.conn_manager.current_share
        self.coordinator.delete_remote(
            items_to_delete, pinned_share,
            on_complete=self._finish_remote_delete)

    @staticmethod
    def _clean_error_text(msg) -> str:
        """去掉 pysmb 错误附带的 SMB 报文 dump，只保留可读原因"""
        return clean_error_text(msg)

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

        # 从树节点解析出的共享名固定传入，不依赖全局 current_share
        self.coordinator.delete_remote(
            [(dir_name, node_path, True)], share_name,
            on_complete=lambda success, failures: self._finish_remote_tree_delete(
                success, failures, node_id, node_path, share_name))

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
        """统计在途任务数：传输中的项目 + 在途远程删除批次。"""
        running = 0
        try:
            from ui.dialogs.transfer_progress import get_transfer_manager
            stats = get_transfer_manager().get_statistics()
            running = stats.get('running', 0)
        except Exception:
            pass
        try:
            running += self.coordinator.active_deletes()
        except Exception:
            pass
        return running

    def on_close(self):
        active = self._count_active_tasks()
        if active > 0:
            if not messagebox.askyesno(
                    "确认退出",
                    f"仍有 {active} 个任务正在处理（传输/删除）。\n现在退出将中断这些任务，可能导致任务不完整。\n\n确定要退出吗？"):
                return
            try:
                self.rclone_ops.cancel()
            except Exception:
                pass
        logger.info("程序退出")
        # 先销毁窗口结束 mainloop，绝不在 UI 线程等待 conn_lock：
        # 后台批量删除会高频抢锁，UI 线程等待会被饿死冻结，
        # 曾导致窗口被系统幽灵机制移除后进程长期滞留。
        # 断开连接放到后台线程尽力执行；进程退出时 daemon 线程被终止，
        # 未关闭的 SMB 会话由操作系统断开 TCP 后由服务器回收。
        self.destroy()
        threading.Thread(target=self._shutdown_connection, daemon=True).start()

    def _shutdown_connection(self):
        try:
            if self.conn_manager.conn:
                self.conn_manager.disconnect()
        except Exception as e:
            logger.warning(f"退出时断开连接异常（忽略）: {e}")
