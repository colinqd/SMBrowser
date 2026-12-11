import tkinter

from core.logger import setup_logging
from ui.main_window import SMBClientBrowser


if __name__ == "__main__":
    setup_logging()

    # tkinter 回调里的未捕获异常默认只打 stderr（打包后不可见），写入日志
    def _tk_excepthook(exc_type, exc_value, exc_tb):
        import logging
        logging.getLogger("smbwin").critical(
            "Tk 回调未捕获异常", exc_info=(exc_type, exc_value, exc_tb))
    tkinter.Tk.report_callback_exception = _tk_excepthook

    app = SMBClientBrowser()
    app.mainloop()
