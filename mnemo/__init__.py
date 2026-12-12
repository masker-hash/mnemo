"""mnemo —— NAS 自托管长期记忆库。

对外 API：
    from mnemo import MemoryStore, Settings
    store = MemoryStore(Settings.from_env())
    store.remember("...")
    store.search("...")
"""
# 版本号只有一处真源：mnemo/version.py。这里只做派生，别再手工写死一个数。
# （2026-12-12 发布审计：原来这里写 1.0.0、README 写 0.01、tag 是 v0.0.1，三处对不上。）
from .version import VERSION as __version__

from .config import Settings  # noqa: E402
from .store import MemoryStore  # noqa: E402

__all__ = ["Settings", "MemoryStore", "__version__"]
