"""共享名解析测试（对应"总是连接 zxy"问题的根本修复）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.connection import resolve_share

# 模拟真实服务器返回顺序（zxy 恰好排第一的历史场景）
SHARES = ["zxy", "zwg", "1tsd", "1twd", "IPC$", "杂书"]


def test_explicit_share_wins_over_server_order():
    resolved, err = resolve_share(SHARES, "zwg")
    assert resolved == "zwg" and err is None


def test_explicit_share_case_insensitive_and_trimmed():
    resolved, err = resolve_share(SHARES, "  ZWG ")
    assert resolved == "zwg" and err is None


def test_missing_share_fails_loudly_with_list():
    resolved, err = resolve_share(SHARES, "nonexist")
    assert resolved is None
    assert "不存在" in err and "zwg" in err and "zxy" in err


def test_blank_share_is_deterministic_not_server_order():
    # 不再跟随服务器顺序选 shares[0]=zxy，而是排序后首个非系统共享
    resolved, err = resolve_share(SHARES, "")
    assert resolved == "1tsd" and err is None


def test_system_shares_excluded_from_auto_select():
    resolved, _ = resolve_share(["IPC$", "ADMIN$", "data"], "")
    assert resolved == "data"


def test_only_system_shares_falls_back_to_first():
    resolved, _ = resolve_share(["IPC$"], "")
    assert resolved == "IPC$"


def test_empty_server_list():
    resolved, err = resolve_share([], "x")
    assert resolved is None and "不存在" in err
    resolved, err = resolve_share([], "")
    assert resolved == ""
