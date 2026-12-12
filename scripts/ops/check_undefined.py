"""粗粒度未定义名字检查：抓 NameError 隐患（拆文件时最常踩的坑）。

思路：对每个文件收集所有"读"的裸名字，减去
  - 内建名字
  - 模块级定义（import / 赋值 / def / class）
  - 函数内局部（参数、赋值、for/with/except/推导式目标、局部 import）
  - storekit 的 star 导出（dir(storekit) 去掉下划线）
剩下的打印出来，人工确认。

用法：python check_undefined.py <repo根> file1.py file2.py ...
"""
import ast
import builtins
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from mnemo import storekit  # noqa: E402

STAR = set(getattr(storekit, "__all__", [n for n in dir(storekit) if not n.startswith("_")]))
BUILTIN = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__package__"}


def collect_module_defs(tree):
    defs = set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                defs.add((a.asname or a.name).split(".")[0])
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defs.add(n.name)
        elif isinstance(n, ast.Assign):
            for t in n.targets:
                for x in ast.walk(t):
                    if isinstance(x, ast.Name):
                        defs.add(x.id)
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
            defs.add(n.target.id)
        elif isinstance(n, ast.For):
            for x in ast.walk(n.target):
                if isinstance(x, ast.Name):
                    defs.add(x.id)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            defs.add(n.name)
        elif isinstance(n, ast.withitem) and n.optional_vars is not None:
            for x in ast.walk(n.optional_vars):
                if isinstance(x, ast.Name):
                    defs.add(x.id)
    return defs


def collect_bound(tree):
    """所有作为名字出现过的（参数、赋值、comprehension 目标、局部 import）。"""
    bound = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.arg):
            bound.add(n.arg)
        elif isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            bound.add(n.id)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                bound.add((a.asname or a.name).split(".")[0])
        elif isinstance(n, ast.ExceptHandler) and n.name:
            bound.add(n.name)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(n.name)
        elif isinstance(n, ast.Global) or isinstance(n, ast.Nonlocal):
            bound.update(n.names)
    return bound


def main(argv):
    if len(argv) < 3:
        print(__doc__)
        return 1
    root = argv[1]
    bad = 0
    for fn in argv[2:]:
        p = os.path.join(root, fn)
        tree = ast.parse(open(p, encoding="utf-8").read())
        moddefs = collect_module_defs(tree)
        b = collect_bound(tree) | moddefs
        loads = {x.id for x in ast.walk(tree)
                 if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Load)}
        missing = loads - b - BUILTIN - STAR
        # 类属性/self 属性不走 Name，不会出现在这里
        if missing:
            bad += 1
            print("%-18s 疑似未定义：%s" % (os.path.basename(fn), sorted(missing)))
        else:
            print("%-18s OK" % os.path.basename(fn))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
