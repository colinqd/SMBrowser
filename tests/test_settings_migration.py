"""PBKDF2 迭代升级迁移测试（临时目录，不触碰真实配置）。"""
import os
import sys
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cryptography.fernet import Fernet

from config import settings as settings_mod
from config.settings import Settings
from config.security import SecurityManager


@pytest.fixture
def isolated_settings(tmp_path, monkeypatch):
    salt_file = tmp_path / ".smb_salt"
    salt_file.write_bytes(os.urandom(16))

    config_file = tmp_path / "smb_config.dat"

    monkeypatch.setattr(SecurityManager, "SALT_FILE", str(salt_file))
    monkeypatch.setattr(Settings, "CONFIG_FILE", str(config_file))
    Settings._security_manager = None
    yield config_file, salt_file
    Settings._security_manager = None


def write_config(config_file, sm):
    data = '{"server1": {"host": "h"}}'
    with open(config_file, "wb") as f:
        f.write(sm.encrypt_bytes(data.encode()))


def test_legacy_config_migrates_to_new_iterations(isolated_settings):
    config_file, _ = isolated_settings

    # 用旧迭代数(100000)加密一份配置，模拟老版本遗留数据
    legacy_sm = SecurityManager()
    legacy_sm.set_master_password("admin", SecurityManager.LEGACY_ITERATIONS)
    write_config(config_file, legacy_sm)

    # 新版本解锁 → 应自动迁移成功且数据可读
    assert Settings.unlock("admin") is True
    servers = Settings.load_servers()
    assert servers == {"server1": {"host": "h"}}

    # 迁移后文件必须已用新迭代数加密（旧参数应解不开）
    with open(config_file, "rb") as f:
        data = f.read()
    legacy_sm2 = SecurityManager()
    legacy_sm2.set_master_password("admin", SecurityManager.LEGACY_ITERATIONS)
    with pytest.raises(Exception):
        legacy_sm2.decrypt_bytes(data)

    # 新参数可解
    new_sm = SecurityManager()
    new_sm.set_master_password("admin")
    assert b"server1" in new_sm.decrypt_bytes(data)


def test_wrong_password_fails_and_locks(isolated_settings):
    config_file, _ = isolated_settings
    sm = SecurityManager()
    sm.set_master_password("admin")
    write_config(config_file, sm)

    assert Settings.unlock("wrongpass") is False
    assert not Settings.is_unlocked()


def test_first_unlock_without_config(isolated_settings):
    config_file, _ = isolated_settings
    assert Settings.has_config() is False
    assert Settings.unlock(SecurityManager.DEFAULT_MASTER_PASSWORD) is True
    assert Settings.load_servers() == {}

    # 保存 → 重启解锁流程可读回
    assert Settings.save_servers({"s": {"host": "x"}}) is True
    Settings._security_manager = None
    assert Settings.unlock(SecurityManager.DEFAULT_MASTER_PASSWORD) is True
    assert Settings.load_servers() == {"s": {"host": "x"}}
