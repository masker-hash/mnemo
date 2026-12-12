# -*- coding: utf-8 -*-
"""可自验事实的常态化自检（2026-12-03 第 82 节第二件）。

为什么要有这个：
  用户反馈在当前阶段当不了成长信号（只有一个用户，说"好"是结构性的），
  机器自验事实是眼下唯一真实、且成本接近零的成长信号，覆盖 42%。
  它只能核"事实对不对"，核不了"答案准不准"，但已经足够把过期值、
  抽错值从库里挑出来。

规矩（三条，缺一条就会伤到生产）：
  1. 只报警，绝不自动改值。差异写 audit_alert，等人或下一轮人工确认。
     自动改值的风险：探测失败不等于事实错（服务停了、网断了、容器重启中），
     机器分不清"值过期"和"此刻不可达"，擅自改就把对的东西改错了。
  2. 核不了的如实标"核不了"，不算不符。跨机的、要硬件命令的、软件版本类，
     统统单列，宁可少报也不制造假警报——假警报多了，报警本身就不值钱了。
  3. 差异分三档定性，写进 detail 供人一眼判断：
     stale 值可能过期 / wrong 值可能抽错 / cross 主体错位（档案本身没错）。

可核范围（为什么只有这么点）：容器内只能看到 NAS 自己。
  NAS 端口 → socket 实探；NAS 内存 → /proc/meminfo；NAS CPU → /proc/cpuinfo；
  NAS IP   → 实连 7788。
  容器内存要宿主 docker、显存要 PC 显卡工具、PC 软件版本要 PC 上跑，
  这些一律标 unknowable，不假装能核。
"""
from __future__ import annotations

import os
import re
import json
import socket
from collections import Counter
from datetime import datetime, timezone

from .config import data_root

def _self_ip() -> str:
    """自检要实连哪台机器。三档：环境变量 → data/selfverify_ip.txt → 本机回环。

    2026-12-11（S16）：原来默认写死作者家 NAS 的内网地址，开源版换台机器就探错。
    """
    v = os.getenv("MNEMO_SELFVERIFY_IP")
    if v:
        return v
    p = os.path.join(data_root(), "selfverify_ip.txt")
    try:
        for line in open(p, encoding="utf-8"):
            s = line.strip()
            if s and not s.startswith("#"):
                return s
    except OSError:
        pass
    return "127.0.0.1"


NAS_IP = _self_ip()
# 主体落在这些名字上的端口，属于 PC 侧进程，拿 NAS 去探必假阴性。
PC_HINTS = ("PC", "电脑", "图库扫描器", "Magpie 本机", "本地 OFM", "agent",
            "Clash", "Motrix", "ai-dsh-ofm", "OFM", "Everything", "Listary", "ego lite")


def _probe_port(host: str, port: int, timeout: float = 1.5) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        return s.connect_ex((host, port)) == 0
    except Exception:
        return False
    finally:
        s.close()


def _nas_mem_gib():
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal"):
                    kb = int(re.search(r"(\d+)", line).group(1))
                    return round(kb / 1024 / 1024, 2)
    except Exception:
        return None
    return None


def _nas_cpu():
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except Exception:
        return None
    return None


def norm_cpu(s: str) -> str:
    """让 'Celeron J3455' 与 'Intel(R) Celeron(R) CPU J3455 @ 1.50GHz' 可比。

    上一版直接做子串比较，被 CPU 这两个字母插在中间坑了一次，报了假不符。
    """
    s = (s or "").lower()
    for t in ("(r)", "(tm)", "(c)", "@", "intel", "amd", "cpu", "processor"):
        s = s.replace(t, " ")
    return " ".join(s.split())


def _classify(row) -> dict:
    """判定单条事实能不能核、怎么核。返回 verdict：ok/mismatch/partial/cross/unknowable。"""
    subj = row["subject"] or ""
    attr = row["attr"] or ""
    val = (row["value"] or "").strip()
    out = {"id": row["id"], "subject": subj, "attr": attr, "value": val,
           "kind": "other", "verdict": "unknowable", "detail": "", "hint": ""}

    if "端口" in attr or "port" in attr.lower():
        out["kind"] = "port"
        nums = re.findall(r"\d{2,5}", val)
        if not nums:
            out["detail"] = "值里没有端口号"
        elif any(h in subj for h in PC_HINTS):
            # 档案本身没错，是核验位置错了 —— 标 cross 而不是 mismatch
            out["verdict"] = "cross"
            out["detail"] = f"{subj} 是 PC 侧进程，不能拿 NAS 探"
            out["hint"] = "cross"
        else:
            alive, dead = [], []
            for p in nums:
                (alive if _probe_port(NAS_IP, int(p)) else dead).append(p)
            if dead and not alive:
                out.update(verdict="mismatch", detail=f"{','.join(dead)} 在 {NAS_IP} 上不听",
                           hint="stale")
            elif alive and dead:
                out.update(verdict="partial", detail=f"听 {','.join(alive)}；不听 {','.join(dead)}",
                           hint="stale")
            else:
                out.update(verdict="ok", detail=f"{','.join(alive)} 在听")

    elif "内存" in attr and ("NAS" in subj or "宿主" in subj):
        out["kind"] = "mem"
        actual = _nas_mem_gib()
        m = re.search(r"(\d+(?:\.\d+)?)", val)
        if actual is None or not m:
            out["detail"] = "读不到 /proc/meminfo"
        else:
            want = float(m.group(1))
            tol = max(0.6, want * 0.08)   # 厂商标称 GB 与 MemTotal 天然有差，给 8% 容差
            ok = abs(actual - want) <= tol
            out.update(verdict="ok" if ok else "mismatch",
                       detail=f"档案 {want}GB，实测 MemTotal {actual}GiB",
                       hint="" if ok else "stale")

    elif ("CPU" in attr or "cpu" in attr) and ("NAS" in subj or "宿主" in subj):
        out["kind"] = "cpu"
        actual = _nas_cpu()
        if not actual:
            out["detail"] = "读不到 /proc/cpuinfo"
        else:
            key = norm_cpu(val.split("（")[0])
            ok = bool(key) and key in norm_cpu(actual)
            out.update(verdict="ok" if ok else "mismatch",
                       detail=f"档案 {key}，实测 {actual}", hint="" if ok else "wrong")

    elif attr.strip().upper() == "IP" and "NAS" in subj:
        out["kind"] = "ip"
        reachable = _probe_port(NAS_IP, 7788)
        same = val == NAS_IP
        out.update(verdict="ok" if (reachable and same) else ("mismatch" if reachable else "unknowable"),
                   detail=f"档案 {val}；{NAS_IP}:7788 {'可达' if reachable else '不可达'}",
                   hint="" if (reachable and same) else "wrong")

    elif "容器" in subj:
        out.update(kind="docker-mem", detail="需宿主 docker inspect，容器内没有 docker")
    elif "显存" in attr:
        out.update(kind="vram", detail="需 PC 显卡工具")
    elif "内存" in attr:
        out.update(kind="pc-mem", detail="需 PC 硬件信息")
    else:
        out.update(kind="other", detail="软件版本/品牌/型号，无自动核法")
    return out


def run(store, apply: bool = True, verbose: bool = False) -> dict:
    """跑一轮自检。apply=True 时把不符写进 audit_alert（同 fp 覆盖，不重复堆）。"""
    db = store.db
    rows = db.q("SELECT id, subject, attr, value FROM profile WHERE valid_to = ''")
    results = [_classify(r) for r in rows]

    cnt = Counter(x["verdict"] for x in results)
    bad = [x for x in results if x["verdict"] in ("mismatch", "partial")]
    unknowable_by_kind = Counter(x["kind"] for x in results if x["verdict"] == "unknowable")

    summary = {
        "total": len(results),
        "ok": cnt.get("ok", 0),
        "mismatch": cnt.get("mismatch", 0),
        "partial": cnt.get("partial", 0),
        "cross": cnt.get("cross", 0),
        "unknowable": cnt.get("unknowable", 0),
        "checkable": cnt.get("ok", 0) + cnt.get("mismatch", 0) + cnt.get("partial", 0),
        "unknowable_by_kind": dict(unknowable_by_kind),
        "bad": [{"id": x["id"], "fact": f"{x['subject']}·{x['attr']}={x['value']}",
                 "verdict": x["verdict"], "detail": x["detail"], "hint": x["hint"]} for x in bad],
    }

    if verbose:
        print(f"有效事实 {summary['total']} 条；可自动核 {summary['checkable']} 条")
        print(f"  符合 {summary['ok']} / 不符 {summary['mismatch']} / 部分 {summary['partial']}"
              f" / 跨机 {summary['cross']} / 核不了 {summary['unknowable']}")
        for x in bad:
            print(f"  [{x['verdict']}/{x['hint'] or '-'}] {x['subject']}·{x['attr']}={x['value']} → {x['detail']}")
        if not bad:
            print("  无不符")
        for k, n in unknowable_by_kind.most_common():
            print(f"  核不了·{k}: {n}")

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        # 跟库放一起，别写死 /data：Windows 上 /data 等于"当前盘符根的 \data"，会悄悄往 C 盘写文件
        import os as _os
        _d = _os.getenv("MNEMO_DATA_DIR") or ("/data" if _os.name != "nt" else _os.path.join(_os.getcwd(), "data"))
        with open(_os.path.join(_d, "selfverify_last.json"), "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=1)
    except Exception:
        pass

    if apply:
        n = 0
        for x in bad:
            fp = f"selfverify:{x['id']}:{x['value'][:20]}"
            db.execute(
                "INSERT OR REPLACE INTO audit_alert(fp, ts, kind, detail) VALUES (?,?,?,?)",
                (fp, ts, "selfverify_" + x["verdict"],
                 json.dumps({"pf": x["id"],
                             "fact": f"{x['subject']}·{x['attr']}={x['value']}",
                             "found": x["detail"],
                             "hint": x["hint"] or "unknown",
                             "action": "只报警未改值，待人工确认（stale=可能过期 / wrong=可能抽错）"},
                            ensure_ascii=False)))
            n += 1
        db.commit()
        try:
            db.oplog("selfverify", "profile", {"alerts": n, **{k: summary[k] for k in
                      ("total", "ok", "mismatch", "partial", "cross", "unknowable")}},
                     actor="selfverify")
        except Exception:
            pass
        summary["alerts_written"] = n
    return summary
