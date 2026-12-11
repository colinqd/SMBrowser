"""集中管理项目内的魔法字符串与版本号。"""

APP_VERSION = "3.2.0"

# 远程目录树的特殊节点路径标记
NODE_SERVER_ROOT = "//SERVER_ROOT//"
NODE_SHARE_PREFIX = "//SHARE//"


def is_share_node(node_path: str) -> bool:
    return node_path.startswith(NODE_SHARE_PREFIX)


def share_node_path(share_name: str) -> str:
    return f"{NODE_SHARE_PREFIX}{share_name}"
