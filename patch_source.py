"""把手机端必须的几处改动注入上游 autopcr 源码（幂等）。

为什么需要这一层：`autopcr/app` 是上游仓库的克隆，每次 `git reset --hard` 更新都会
把本地改动冲掉（v1.0.5 之前就因此出过一次事故：账号功能全挂、进度条不动、love_up 崩溃）。
所以这些改动不放工作树里等人工维护，而是打包时由本脚本重新注入，并且**找不到锚点就报错**，
避免上游改结构后静默打出一个坏包。

三处改动：
1. `autopcr/module/accountmgr.py`：Android 上没有 werkzeug（Quart 在打包时被裁掉），
   上游 `from werkzeug.exceptions import Forbidden` 会让所有账号操作 ImportError。
2. `autopcr/module/modulemgr.py`：加 `progress_hook`，让 App 能收到逐模块进度。
3. `autopcr/util/ilp_solver.py`：上游用 PuLP + CBC，Android 上没有 CBC 可执行文件，
   换成纯 Python 实现（`ilp_solver_pure.py`）；`ex_equip_power_max_cost_flow` 保留。
"""

from __future__ import annotations

import re
from pathlib import Path

ACCOUNTMGR_SHIM = '''try:  # Android 上没有 werkzeug（Quart 已被裁掉），用等价的最小异常类代替
    from werkzeug.exceptions import Forbidden
except ImportError:  # pragma: no cover - 仅手机端会走到
    class Forbidden(Exception):
        """werkzeug.exceptions.Forbidden 的最小替代品。"""

        code = 403
        description = "Forbidden"

        def __init__(self, description=None, *args, **kwargs):
            if description is not None:
                self.description = description
            super().__init__(self.description, *args)
'''

PROGRESS_INIT_OLD = """    def __init__(self, config: dict):
        from .modulelistmgr import ModuleListManager
        self.modules_list: ModuleListManager = ModuleListManager(self)
        self.config = config
"""
PROGRESS_INIT_NEW = PROGRESS_INIT_OLD + "        self.progress_hook = None\n"

PROGRESS_CALL_OLD = """                    resp.result[module.key] = await module.do_from(client)
"""
PROGRESS_CALL_NEW = PROGRESS_CALL_OLD + """                    if getattr(self, "progress_hook", None) is not None:
                        try:
                            self.progress_hook(
                                module.key,
                                resp.result[module.key],
                                len(resp.order),
                                len(modules),
                            )
                        except Exception:
                            pass
"""

ILP_HEAD = '''"""纯 Python 求解器（手机端没有 pulp / CBC）。

上游这里用 PuLP + CBC 求解整数线性规划；Android 上没有 CBC 可执行文件，也没有 pulp，
所以改成本文件注入的纯 Python 实现（上界背包 + 位集 DP + 启发式分配）。
`ex_equip_power_max_cost_flow` 仍然用 networkx（纯 Python，可以打包进 App）。
"""
from typing import Dict, List, Tuple

import networkx as nx

from .ilp_solver_pure import (
    dispatch_solver,
    ilp_solver,
    memory_use_average,
    memory_use_average_binary_search,
)

'''


class PatchError(RuntimeError):
    pass


def _patch_accountmgr(root: Path) -> bool:
    path = root / "autopcr/module/accountmgr.py"
    src = path.read_text(encoding="utf-8")
    if "class Forbidden(Exception)" in src:
        return False
    if "from werkzeug.exceptions import Forbidden\n" not in src:
        raise PatchError(f"{path}: 找不到 werkzeug 导入锚点，上游结构可能变了")
    src = src.replace("from werkzeug.exceptions import Forbidden\n", ACCOUNTMGR_SHIM, 1)
    path.write_text(src, encoding="utf-8")
    return True


def _patch_modulemgr(root: Path) -> bool:
    path = root / "autopcr/module/modulemgr.py"
    src = path.read_text(encoding="utf-8")
    if "self.progress_hook = None" in src:
        return False
    if PROGRESS_INIT_OLD not in src:
        raise PatchError(f"{path}: 找不到 __init__ 锚点，上游结构可能变了")
    if PROGRESS_CALL_OLD not in src:
        raise PatchError(f"{path}: 找不到 do_from 锚点，上游结构可能变了")
    src = src.replace(PROGRESS_INIT_OLD, PROGRESS_INIT_NEW, 1)
    src = src.replace(PROGRESS_CALL_OLD, PROGRESS_CALL_NEW, 1)
    path.write_text(src, encoding="utf-8")
    return True


def _patch_ilp_solver(root: Path) -> bool:
    path = root / "autopcr/util/ilp_solver.py"
    pure = root / "autopcr/util/ilp_solver_pure.py"
    if not pure.is_file():
        raise PatchError(f"{pure}: 缺少纯 Python 求解器实现")
    src = path.read_text(encoding="utf-8")
    if "ilp_solver_pure" in src:
        return False
    marker = "def ex_equip_power_max_cost_flow("
    idx = src.find(marker)
    if idx < 0:
        raise PatchError(f"{path}: 找不到 ex_equip_power_max_cost_flow，上游结构可能变了")
    src = ILP_HEAD + src[idx:]
    path.write_text(src, encoding="utf-8")
    return True


PATCHES = (
    ("accountmgr: werkzeug 兜底", _patch_accountmgr),
    ("modulemgr: progress_hook", _patch_modulemgr),
    ("ilp_solver: 纯 Python 求解器", _patch_ilp_solver),
)


def apply_all(root) -> list[str]:
    root = Path(root)
    applied = [name for name, fn in PATCHES if fn(root)]
    _verify(root)
    return applied


def _verify(root: Path) -> None:
    accountmgr = (root / "autopcr/module/accountmgr.py").read_text(encoding="utf-8")
    if "class Forbidden(Exception)" not in accountmgr:
        raise PatchError("accountmgr 兜底未生效")
    modulemgr = (root / "autopcr/module/modulemgr.py").read_text(encoding="utf-8")
    if "progress_hook" not in modulemgr:
        raise PatchError("modulemgr progress_hook 未生效")
    ilp = (root / "autopcr/util/ilp_solver.py").read_text(encoding="utf-8")
    if "import pulp" in ilp or "from pulp" in ilp:
        raise PatchError("ilp_solver 仍在引用 pulp")
    for path in (root / "autopcr").rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"^\s*(import pulp|from pulp\b)", text, re.M):
            raise PatchError(f"{path}: 仍在 import pulp")


if __name__ == "__main__":
    import sys

    target = Path(sys.argv[1] if len(sys.argv) > 1 else "../../autopcr/app").resolve()
    done = apply_all(target)
    print("已注入:", ", ".join(done) if done else "（都已经是打过补丁的状态）")
