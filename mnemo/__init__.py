"""mnemo —— NAS 自托管长期记忆库。

对外 API：
    from mnemo import MemoryStore, Settings
    store = MemoryStore(Settings.from_env())
    store.remember("...")
    store.search("...")
"""
# 版本号三处必须一致：这里、README 标题（0.01）、git tag（v0.0.1）。
# 2026-12-12 发布审计发现原来写的是 1.0.0，跟 README 和 tag 都对不上。
__version__ = "0.0.1"

from .config import Settings  # noqa: E402
from .store import MemoryStore  # noqa: E402

__all__ = ["Settings", "MemoryStore", "__version__"]
