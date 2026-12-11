import logging
import os
import sys
from logging.handlers import RotatingFileHandler


def get_app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def setup_logging(app_dir: str = None) -> logging.Logger:
    """初始化文件日志：滚动写入 logs/smbwin.log，打包 exe 后出错也能追溯。"""
    base = app_dir or get_app_dir()
    log_dir = os.path.join(base, "logs")
    os.makedirs(log_dir, exist_ok=True)

    logger = logging.getLogger("smbwin")
    if logger.handlers:
        return logger

    logger.setLevel(logging.INFO)
    handler = RotatingFileHandler(
        os.path.join(log_dir, "smbwin.log"),
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logger.addHandler(handler)

    sys.excepthook = _excepthook
    return logger


def _excepthook(exc_type, exc_value, exc_tb):
    """未捕获异常兜底：写日志，避免打包后无声崩溃。"""
    logging.getLogger("smbwin").critical(
        "未捕获异常", exc_info=(exc_type, exc_value, exc_tb))


def get_logger(name: str = "") -> logging.Logger:
    return logging.getLogger("smbwin" + (f".{name}" if name else ""))
