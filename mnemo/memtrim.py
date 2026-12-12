# -*- coding: utf-8 -*-
"""定期把空闲的堆内存还给系统（T-311）。

现场（2026-12-07）：
- mnemo 的 RSS 从重启后的 380MB 一路爬到 1.86GB，**swap 一直是 0**，health 9ms
  ——说明不是真占着，是 glibc 的 arena 碎片攥着不放：Python 对象早释放了，
  内存却没还给内核。
- 涨到容器上限（原来 1.5G）之后，内核开始把页换到 swap：RSS 1.2G + swap 1.6G，
  /v1/search 每次 3 秒，persona 每句回话都白等 4 秒，整机 load 从 2.9 冲到 12。
- 容器被 cgroup OOM 杀过 4 次，mnemo 自己重启 2 次。

malloc_trim(0) 是 glibc 的标准做法：把堆顶空闲和 arena 里的碎片归还给内核。
这里只做这一件事，不碰任何业务逻辑；取不到 RSS 或调用失败都只记日志。

2026-12-07 补记（T-314）：上面说的"RSS 爬到 1.86GB"里有一大半是**假象**。
数据库文件是按连接 mmap 进地址空间的，40 个连接同时映射同一个 312MB 的库，
同一批文件页在 VmRSS 里被算了四十遍：40 并发压测时 VmRSS 6.3GB，而
Pss 合计只有 763MB、docker 报 752MB。真问题是并发——单发检索 0.59 秒，
8 并发 3.1 秒，40 并发 22 秒，CPU 只有四个核，堆线程只会互相抢。
所以这轮做了两件事：① 判定一律改用 cgroup 的真实占用（real_kb）；
② 检索加并发闸（见 api.py 的 _search_gate），超了快速回 503 而不是干等。
"""
from __future__ import annotations

import ctypes
import logging
import os
import threading

log = logging.getLogger("mnemo.memtrim")

_IS_WIN = os.name == "nt"

# 警戒线：容器上限是 2.5G，日常应该在一千以内。
# 2026-12-07 那次崩的时候是 RSS 1.2G + swap 1.6G，所以这两条线都没到就该拦住。
_WARN_RSS_MB = 1800.0
_WARN_SWAP_MB = 200.0
# 硬线：到这儿就不靠 trim 了，直接退出让 Docker 拉起。
# 容器上限 2.5G，留 500M 余量；环境变量 MNEMO_WATCH_RSS_MB 可改，设 0 关掉自愈。
try:
    _WATCH_RSS_MB = float(os.environ.get("MNEMO_WATCH_RSS_MB", "2000") or 2000)
except Exception:                           # noqa: BLE001
    _WATCH_RSS_MB = 2000.0


def _win_mem() -> tuple[int, int]:
    """Windows：返回 (工作集 KB, 提交页 KB)。取不到就 (0, 0)。

    2026-12-11（S16-W）：原来这三个取数函数只会读 /proc，搬到 Windows PC 上
    一律返回 0 —— 内存日志变成"占用 0MB"，trim 每轮都喊"malloc_trim 不可用"。
    这里用 PSAPI（Windows 自带，不装任何包）。
    """
    try:
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi = ctypes.windll.psapi
        # 必须显式声明 argtypes：否则 64 位下 HANDLE 会被当成 int 截断，
        # 调用返回 0（2026-12-11 实测：不加 argtypes 永远读到 (0, 0)）。
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        if psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
            return pmc.WorkingSetSize // 1024, pmc.PagefileUsage // 1024
    except Exception:                       # noqa: BLE001
        pass
    return 0, 0


def rss_kb() -> int:
    """当前进程常驻内存（KB）；读不到返回 0。

    注意：这个数**会虚高**。数据库是按连接 mmap 进地址空间的，同一批文件页
    被几十个映射各算一遍，VmRSS 能到真实用量的七八倍（2026-12-07 实测：
    VmRSS 6.3G，而 Pss 合计只有 763MB，docker 报 752MB）。所以它只用来记
    日志做参考，判断"内存够不够用"一律看 real_kb()。
    """
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except Exception:                       # noqa: BLE001
        pass
    if _IS_WIN:
        return _win_mem()[0]
    return 0


def real_kb() -> int:
    """真实占用（KB）：cgroup 记多少就是多少，虚不掉；取不到退到 Pss 合计。

    1) cgroup v2：/sys/fs/cgroup/memory.current
    2) cgroup v1：/sys/fs/cgroup/memory/memory.usage_in_bytes
    3) 兜底：/proc/self/smaps_rollup 里的 Rss（比 VmRSS 准，但没有 cgroup 准）
    """
    for p in ("/sys/fs/cgroup/memory.current",
              "/sys/fs/cgroup/memory/memory.usage_in_bytes"):
        try:
            with open(p, encoding="utf-8") as f:
                v = int((f.read() or "0").strip() or 0)
            if v > 0:
                return v // 1024
        except Exception:                   # noqa: BLE001
            continue
    try:
        with open("/proc/self/smaps_rollup", encoding="utf-8") as f:
            for line in f:
                if line.startswith("Rss:"):
                    return int(line.split()[1])
    except Exception:                       # noqa: BLE001
        pass
    if _IS_WIN:
        return _win_mem()[0]                # 工作集＝Windows 上的 RSS 等价量
    return 0


def swap_kb() -> int:
    """当前被换到磁盘的量（KB）。一直不为 0 就说明内存不够用了。"""
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmSwap:"):
                    return int(line.split()[1])
    except Exception:                       # noqa: BLE001
        pass
    return 0


def trim() -> int:
    """调一次 malloc_trim(0)，返回释放掉的 KB（拿不到就返回 0）。

    Windows 上没有 malloc_trim，用 SetProcessWorkingSetSize(-1,-1,-1) 把工作集
    还给系统（效果类似 EmptyWorkingSet，但不需要 psapi 的额外调用）。
    """
    before = rss_kb()
    if _IS_WIN:
        try:
            k32 = ctypes.windll.kernel32
            k32.SetProcessWorkingSetSize(k32.GetCurrentProcess(),
                                         ctypes.c_size_t(-1), ctypes.c_size_t(-1))
        except Exception as exc:            # noqa: BLE001
            log.debug("EmptyWorkingSet 不可用：%s", exc)
            return 0
        return max(0, before - rss_kb())
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception as exc:                # noqa: BLE001
        log.warning("malloc_trim 不可用：%s", exc)
        return 0
    after = rss_kb()
    return max(0, before - after)


def start(interval: float = 120.0) -> "threading.Thread | None":
    """起守护线程。环境变量 MNEMO_TRIM_S 可改周期，设 0 就不起。"""
    try:
        interval = float(os.environ.get("MNEMO_TRIM_S", interval) or interval)
    except Exception:                       # noqa: BLE001
        interval = 120.0
    if interval <= 0:
        log.info("memtrim 关掉了（MNEMO_TRIM_S<=0）")
        return None

    def loop() -> None:
        n = 0
        high = 0
        while True:
            try:
                threading.Event().wait(interval)
                n += 1
                freed = trim()
                now = real_kb() / 1024.0        # 真实占用（cgroup 口径）
                vm = rss_kb() / 1024.0          # VmRSS：含共享映射，虚高，只做参考
                swp = swap_kb() / 1024.0
                # 平时不刷屏：只在真释放出 20MB 以上、或每 5 轮（约 10 分钟）留一条基线
                if freed >= 20 * 1024:
                    log.info("memtrim 释放 %.0fMB，现占用 %.0fMB（VmRSS %.0fMB 含共享映射）",
                             freed / 1024.0, now, vm)
                # 基线：每 5 轮（约 10 分钟）记一条。原来是 30 轮（1 小时），
                # 一天只有 24 个采样点，日报里的"近24h 峰值"很容易漏掉尖峰（T-319）。
                if n % 5 == 4:
                    log.info("memtrim 基线 占用 %.0fMB swap %.0fMB（VmRSS %.0fMB）",
                             now, swp, vm)
                # 攀高就喊一声：这两条是"内存不够用了"的先兆，别等它开始换页才发现
                if now >= _WARN_RSS_MB:
                    log.warning("memtrim 内存攀高：占用 %.0fMB（警戒线 %.0fMB）swap %.0fMB",
                                now, _WARN_RSS_MB, swp)
                elif swp >= _WARN_SWAP_MB:
                    log.warning("memtrim 开始用 swap：%.0fMB（占用 %.0fMB）", swp, now)
                # 自愈：连着两轮都过了硬线，说明这次不是碎片、是真涨上去了。
                # 与其等它撑到容器上限开始换页（检索 3 秒、整机 load 冲到 12、
                # 中途还会被 cgroup 直接打死），不如自己退出让 Docker 拉起来。
                # 重启才 5 秒，persona 那边有熔断兜着，读不到记忆也照常回话。
                # 注意看的是 real_kb（cgroup 口径）：按 VmRSS 判会误杀——实测一次
                # 40 并发的压测就把 VmRSS 顶到 6.3G，而真实占用只有 763MB。
                if _WATCH_RSS_MB > 0 and now >= _WATCH_RSS_MB:
                    high += 1
                else:
                    high = 0
                if high >= 2:
                    log.error("memtrim 连续 %d 轮超硬线 %.0fMB（现占用 %.0fMB，VmRSS %.0fMB），"
                              "主动退出让 Docker 重启", high, _WATCH_RSS_MB, now, vm)
                    os._exit(75)
            except Exception as exc:        # noqa: BLE001
                log.warning("memtrim 轮次异常：%s", exc)

    t = threading.Thread(target=loop, name="memtrim", daemon=True)
    t.start()
    log.info("memtrim 已起，每 %.0f 秒归还一次空闲堆", interval)
    # 起来就先记一条基线：不然容器刚重启的头一个小时，日报里"近24h 峰值"是空的，
    # 看着像没采到数，其实只是还没到第一个 30 轮的整点（T-315 踩到）。
    log.info("memtrim 基线 占用 %.0fMB swap %.0fMB（VmRSS %.0fMB）",
             real_kb() / 1024.0, swap_kb() / 1024.0, rss_kb() / 1024.0)
    return t
