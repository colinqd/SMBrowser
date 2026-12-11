import os
import sys
import base64
import hashlib
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from typing import Optional

from core.logger import get_logger


def _dir_is_writable(path: str) -> bool:
    probe = os.path.join(path, ".smbwin_write_test")
    try:
        with open(probe, "w") as f:
            f.write("t")
        os.remove(probe)
        return True
    except Exception:
        return False


def get_app_dir() -> str:
    """返回配置存储目录：优先程序所在目录（便携模式）；
    目录不可写（如装进 Program Files）时降级到 %APPDATA%/SMBWin。"""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    if _dir_is_writable(base):
        return base

    fallback = os.path.join(
        os.environ.get("APPDATA", os.path.expanduser("~")), "SMBWin")
    os.makedirs(fallback, exist_ok=True)
    get_logger("security").info(f"程序目录不可写，配置将存储于: {fallback}")
    return fallback


class SecurityManager:
    SALT_FILE = os.path.join(get_app_dir(), ".smb_salt")
    # 新配置用 OWASP 建议的迭代数；旧配置(100000)在解锁时迁移
    ITERATIONS = 600000
    LEGACY_ITERATIONS = 100000
    DEFAULT_MASTER_PASSWORD = "admin"

    def __init__(self):
        self._key: Optional[bytes] = None
        self._salt = self._load_or_create_salt()
        self._is_default_password = False

    def _load_or_create_salt(self) -> bytes:
        if os.path.exists(self.SALT_FILE):
            try:
                with open(self.SALT_FILE, "rb") as f:
                    return f.read()
            except Exception as e:
                get_logger("security").warning(f"读取盐文件失败，将重新生成: {e}")
        salt = os.urandom(16)
        try:
            with open(self.SALT_FILE, "wb") as f:
                f.write(salt)
        except Exception as e:
            get_logger("security").warning(f"写入盐文件失败: {e}")
        return salt

    def _derive_key(self, master_password: str, iterations: int = None) -> bytes:
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=self._salt,
            iterations=iterations or self.ITERATIONS,
        )
        return base64.urlsafe_b64encode(kdf.derive(master_password.encode()))

    def set_master_password(self, master_password: str, iterations: int = None):
        self._key = self._derive_key(master_password, iterations)
        self._is_default_password = (master_password == self.DEFAULT_MASTER_PASSWORD)

    def is_unlocked(self) -> bool:
        return self._key is not None

    def is_using_default_password(self) -> bool:
        return self._is_default_password

    def lock(self):
        self._key = None
        self._is_default_password = False

    def encrypt(self, plaintext: str) -> str:
        if not self._key:
            raise ValueError("未解锁，请先输入主密码")
        f = Fernet(self._key)
        return f.encrypt(plaintext.encode()).decode()

    def decrypt(self, ciphertext: str) -> str:
        if not self._key:
            raise ValueError("未解锁，请先输入主密码")
        f = Fernet(self._key)
        return f.decrypt(ciphertext.encode()).decode()

    def encrypt_bytes(self, plaintext: bytes) -> bytes:
        if not self._key:
            raise ValueError("未解锁，请先输入主密码")
        f = Fernet(self._key)
        return f.encrypt(plaintext)

    def decrypt_bytes(self, ciphertext: bytes) -> bytes:
        if not self._key:
            raise ValueError("未解锁，请先输入主密码")
        f = Fernet(self._key)
        return f.decrypt(ciphertext)

    def verify_master_password(self, master_password: str) -> bool:
        try:
            test_key = self._derive_key(master_password)
            f = Fernet(test_key)
            f.encrypt(b"test")
            return True
        except:
            return False

    def reset_to_default(self):
        if os.path.exists(self.SALT_FILE):
            try:
                os.remove(self.SALT_FILE)
            except Exception as e:
                get_logger("security").warning(f"删除盐文件失败: {e}")
        self._salt = os.urandom(16)
        try:
            with open(self.SALT_FILE, "wb") as f:
                f.write(self._salt)
        except Exception as e:
            get_logger("security").warning(f"写入盐文件失败: {e}")
        self._key = None
        self._is_default_password = False
