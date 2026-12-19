"""autopcr 手机版入口（也用于任何自定义前端）。

与网页版/Quart 完全解耦：不启动 HTTP 服务、不注册账号系统，只做三件事
    加载账号 -> 执行日常 -> 回传进度

用法（Python）:
    from mobile_main import run_daily, list_daily_modules
    info = run_daily(base_dir="/path/to/autopcr/app", acc="我的角色",
                     on_event=lambda kind, data: print(kind, data))
    # info = {"status": "成功", "path": "...", "summary": {...}, "modules": [...]}

    spec = list_daily_modules(base_dir=...)   # 73 个模块 + 参数定义（喂给 UI 渲染）

约定:
  * base_dir 就是 autopcr/app 目录（含 cache/ data/），手机上由 App 私有目录传入。
  * on_event(kind, data) 在独立线程/协程里被调用，kind 取值见 EVENT 常量。
  * 不依赖 PuLP / onnxruntime；也不需要真实联网以外的任何服务。
"""
from __future__ import annotations

import asyncio
import datetime
import json
import os
import re
import sys
import tempfile

# 手机端不区分「网页登录用的 QQ 号」，所有角色都放在同一个目录下，靠角色名区分。
# 这里必须满足 UserManager.pathsyntax = g?\d{5,12}
DEFAULT_QID = "10000"

EVENT_PROGRESS = "progress"   # data = {"key","name","status","log","done","total"}
EVENT_DONE = "done"           # data = {"status","path","summary"}
EVENT_LOG = "log"             # data = {"message"}
EVENT_ERROR = "error"         # data = {"message","traceback"}
EVENT_READY = "ready"         # data = {"modules": 73}  数据库就绪、可以开始

# 工具类模块（不在 daily 的 73 项里）：手机端只带这几个，界面上手动打开开关才会在清日常之后执行
EXTRA_TOOL_KEYS = ("labyrinth_start_reroll",)


_BASE_CWD = os.getcwd()


def _prepare(base_dir: str) -> str:
    """把运行环境指到 base_dir；返回绝对路径。相对路径永远相对「进程启动时的工作目录」解析，
    这样重复调用、或在已经 chdir 之后调用都不会跑偏。"""
    base = base_dir if os.path.isabs(base_dir) else os.path.normpath(os.path.join(_BASE_CWD, base_dir))
    if os.path.isdir(base) and os.getcwd() != base:
        os.chdir(base)
    if base not in sys.path:
        sys.path.insert(0, base)
    # 某些设备 %TEMP% 不可写（pulp 会写 .mps），统一切到 base 下的临时目录
    tmp = os.path.join(base, "_tmp")
    os.makedirs(tmp, exist_ok=True)
    os.environ["TEMP"] = tmp
    os.environ["TMP"] = tmp
    tempfile.tempdir = tmp
    # 手机上是全新目录：autopcr/constants.py 在 import 期就会写 cache/version.txt，
    # 目录不存在会直接 FileNotFoundError，所以先把这几个目录建出来
    for sub in ("cache", "data", "result", "log"):
        os.makedirs(os.path.join(base, sub), exist_ok=True)
    return base


def _emit(on_event, kind, data):
    if on_event is None:
        return
    try:
        on_event(kind, data)
    except Exception:
        pass


_LIST_LIKE = re.compile(r"^\[(.*)\]$", re.S)


def _coerce_list_like(value):
    """把 "[a, b]" 这种字符串还原成列表。

    老版本安卓端（org.json 不认识 Kotlin 的 List）把多选值写成了 "[h庆典]" 这样的字符串，
    下游 modulemgr.do_task 会逐个字符去查庆典，直接 ValueError。这里统一兜底，
    使得无论前端怎么写，配置到 Python 侧都是真列表。
    """
    if not isinstance(value, str):
        return value
    m = _LIST_LIKE.match(value.strip())
    if not m:
        return value
    body = m.group(1).strip()
    if not body:
        return []
    out = []
    for token in body.split(","):
        token = token.strip().strip("'\"")
        if not token:
            continue
        try:
            out.append(int(token))
        except ValueError:
            out.append(token)
    return out


def _normalize_config(config):
    if not config:
        return config
    return {k: _coerce_list_like(v) for k, v in config.items()}


async def _wait_db(timeout: int = 300):
    from autopcr.db.database import db
    for _ in range(timeout):
        try:
            db.is_clan_battle_time()
            return
        except ValueError:
            await asyncio.sleep(1)
    raise RuntimeError("数据库初始化超时")


async def _run(base_dir, qid, acc, modules, config, on_event, is_admin=False):
    _prepare(base_dir)

    import autopcr.db.dbstart  # noqa: F401  修正循环导入顺序
    from autopcr.db.dbstart import db_start
    from autopcr.module.accountmgr import instance as usermgr

    _emit(on_event, EVENT_LOG, {"message": "正在准备数据（本地库/活动信息）…"})
    asyncio.create_task(db_start())
    await _wait_db()

    async with usermgr.load(qid) as um:
        async with um.load(acc) as user:
            spec = user.generate_modules_info("daily")
            order = list(spec["order"])
            names = {k: (spec["info"].get(k) or {}).get("name", k) for k in order}
            # —— 工具模块（网页版「工具」页里的那几个）——
            try:
                tool_spec = user.generate_modules_info("tool")
            except Exception:  # noqa: BLE001
                tool_spec = {}
            tool_info = tool_spec.get("info") or {}
            extra_order = [k for k in EXTRA_TOOL_KEYS if k in tool_info]
            for k in extra_order:
                names[k] = (tool_info.get(k) or {}).get("name", k)

            merged = dict(user.config or {})
            if modules is not None:
                wanted = set(modules)
                for key in order:
                    merged[key] = key in wanted
                for key in extra_order:
                    merged[key] = key in wanted
            if config:
                merged.update(config)
            merged = _normalize_config(merged)
            # 只有界面里明确打开开关的工具才会执行
            extra_keys = [k for k in extra_order if merged.get(k)]
            total_all = len(order) + len(extra_keys)
            # 落一份真正用于跑日常的配置（列表已纠正成数组），排错时看它而不是看原始入参
            _dump_for_debug(base_dir, json.dumps(merged, ensure_ascii=False))

            backup = user.config
            user.config = merged
            user.progress_hook = lambda key, result, done, total: _emit(on_event, EVENT_PROGRESS, {
                "key": key,
                "name": names.get(key, key),
                "status": str(getattr(getattr(result, "status", None), "value", getattr(result, "status", ""))),
                "log": getattr(result, "log", None) or "",
                "done": done,
                "total": total_all,
            })
            _emit(on_event, EVENT_READY, {"modules": total_all})
            try:
                res = await user.do_daily(is_admin)
            finally:
                user.config = backup
                user.progress_hook = None

            status = str(getattr(getattr(res, "status", None), "value", getattr(res, "status", "")))
            path = getattr(res, "path", "") or ""
            summary = {}
            try:
                with open(path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                for key in raw.get("order", []):
                    st = (raw.get("result", {}).get(key) or {}).get("status", "?")
                    summary[st] = summary.get(st, 0) + 1
            except Exception:
                pass

            # —— 工具模块：日常跑完后，按界面开关依次执行 ——
            extras = []
            for i, key in enumerate(extra_keys):
                _emit(on_event, EVENT_LOG, {"message": f"开始执行工具：{names.get(key, key)}"})
                _emit(on_event, EVENT_PROGRESS, {
                    "key": key, "name": names.get(key, key), "status": "执行中",
                    "log": "", "done": len(order) + i, "total": total_all,
                })
                try:
                    user.config = merged
                    info_res = await user.do_from_key(dict(merged), key, is_admin)
                    mres = info_res.get_result()
                    mstatus = str(getattr(getattr(info_res, "status", None), "value", info_res.status))
                    mlog = getattr(mres, "log", "") or ""
                except Exception as e:  # noqa: BLE001
                    mstatus, mlog = "错误", f"{type(e).__name__}: {e}"
                finally:
                    user.config = backup
                summary[mstatus] = summary.get(mstatus, 0) + 1
                extras.append({"key": key, "name": names.get(key, key), "status": mstatus, "log": mlog})
                _emit(on_event, EVENT_PROGRESS, {
                    "key": key, "name": names.get(key, key), "status": mstatus,
                    "log": mlog, "done": len(order) + i + 1, "total": total_all,
                })

            done = {"status": status, "path": path, "summary": summary, "total": total_all, "extras": extras}
            _emit(on_event, EVENT_DONE, done)
            return done


def run_daily(base_dir: str, qid: str, acc: str, modules=None, config=None, on_event=None, is_admin=False) -> dict:
    """同步执行一次日常；失败时返回 {"status": "错误", "message": ...}，并回调 EVENT_ERROR。"""
    try:
        return asyncio.run(_run(base_dir, qid, acc, modules, config, on_event, is_admin))
    except Exception as e:  # noqa: BLE001
        import traceback
        tb = traceback.format_exc()
        _emit(on_event, EVENT_ERROR, {"message": f"{type(e).__name__}: {e}", "traceback": tb})
        return {"status": "错误", "message": str(e), "traceback": tb}


def list_daily_modules(base_dir: str) -> dict:
    """导出 73 个日常模块的定义（name/description/参数/default），供 UI 渲染。需要 db 就绪。"""
    _prepare(base_dir)
    import autopcr.db.dbstart  # noqa: F401
    from autopcr.db.dbstart import db_start
    from autopcr.module.modulemgr import ModuleManager, TaskResult

    class _Spec(ModuleManager):
        def __init__(self):
            self.config = {}
            from autopcr.module.modulelistmgr import ModuleListManager
            self.modules_list = ModuleListManager(self)

        @property
        def id(self):
            return "spec"

        async def get_client(self):
            raise NotImplementedError

        async def save_daily_result(self, resp: TaskResult, status):
            raise NotImplementedError

        async def save_single_result(self, key, resp):
            raise NotImplementedError

        def is_clan_battle_forbidden(self):
            return False

    async def _dump():
        asyncio.create_task(db_start())
        await _wait_db()
        mgr = _Spec()

        def _ser(o):
            if hasattr(o, "value") and hasattr(o, "display"):
                return {"value": o.value, "display": o.display}
            raise TypeError(str(type(o)))

        data = mgr.modules_list.generate_info("daily")
        json.dumps(data, default=_ser)  # 提前暴露不可序列化的问题
        return data

    return asyncio.run(_dump())


# ---------------------------------------------------------------- 账号与配置

def list_accounts(base_dir: str, qid: str) -> dict:
    """列出某 QQ 下已保存的角色名。没有 QQ 目录时返回空列表（不报错）。"""
    _prepare(base_dir)
    from autopcr.module.accountmgr import instance as usermgr
    root = usermgr.qid_path(qid)
    if not os.path.isdir(root):
        return {"qid": qid, "accounts": [], "exists": False}
    names = [fn[:-5] for fn in sorted(os.listdir(root)) if fn.endswith(".json") and not fn.startswith("BATCH_RUNNER")]
    return {"qid": qid, "accounts": names, "exists": True}


def list_all_accounts(base_dir: str, qid: str = "") -> dict:
    """扫描 cache/http_server 下所有数字目录，列出全部角色（纯读文件，不建库、不联网）。

    qid 给了就只看那一个目录；否则全扫。每项：{qid, alias, username, has_password}
    """
    _prepare(base_dir)
    from autopcr.module.accountmgr import UserManager, AccountData, instance as usermgr

    root = usermgr.root
    out = []
    if os.path.isdir(root):
        for qdir in sorted(os.listdir(root)):
            full = os.path.join(root, qdir)
            if not os.path.isdir(full):
                continue
            if not UserManager.pathsyntax.fullmatch(qdir):
                continue
            if qid and qdir != qid:
                continue
            for fn in sorted(os.listdir(full)):
                if not fn.endswith(".json") or fn.startswith("BATCH_RUNNER"):
                    continue
                alias = fn[:-5]
                username, has_pw = "", False
                try:
                    with open(os.path.join(full, fn), "r", encoding="utf-8") as f:
                        data = AccountData.from_json(f.read())
                    username, has_pw = data.username or "", bool(data.password)
                except Exception:  # noqa: BLE001
                    pass
                out.append({"qid": qdir, "alias": alias, "username": username, "has_password": has_pw})
    return {"accounts": out, "count": len(out)}


async def _load_acc(qid: str, acc: str, readonly: bool = False):
    from autopcr.db.dbstart import db_start
    from autopcr.module.accountmgr import instance as usermgr

    asyncio.create_task(db_start())
    await _wait_db()
    if not os.path.isdir(usermgr.qid_path(qid)):
        usermgr.create(qid, "")
    mgr = usermgr.load(qid)
    if acc not in list(mgr.accounts()):
        acc_obj = mgr.create_account(acc)
    else:
        acc_obj = mgr.load(acc, readonly=readonly)
    return mgr, acc_obj


def read_account(base_dir: str, qid: str, acc: str) -> dict:
    """读取账号信息 + 已保存的 config（给 UI 初始化用）。"""
    _prepare(base_dir)

    async def _go():
        mgr, acc_obj = await _load_acc(qid, acc)
        data = acc_obj.data
        cfg = dict(data.config or {})
        return {
            "exists": True,
            "alias": acc,
            "username": data.username or "",
            "channel": data.channel or "",
            "has_password": bool(data.password),
            "config": cfg,
            "accounts": list(mgr.accounts()),
        }

    return asyncio.run(_go())


def save_account(base_dir: str, qid: str, acc: str, config=None, username=None,
                 password=None, channel=None) -> dict:
    """保存账号密码/渠道/自定义配置。config 是「参数名 -> 值」的扁平字典，会合并进已有配置。"""
    _prepare(base_dir)

    async def _go():
        mgr, acc_obj = await _load_acc(qid, acc)
        data = acc_obj.data
        if username is not None:
            data.username = username
        if password is not None and password != "*" * 8:
            data.password = password
        if channel is not None:
            data.channel = channel
        if config:
            data.config = dict(data.config or {})
            data.config.update(config)
        await acc_obj.save_data()
        acc_obj.old_data = acc_obj.data
        return {"ok": True, "alias": acc}

    return asyncio.run(_go())


def save_credentials(base_dir: str, qid: str, acc: str, username: str, password: str,
                     channel: str = "官服") -> dict:
    """只写账号文件，不碰数据库、不联网。

    新增账号时用这个：数据库首次要建 65 MB，没必要为了存个密码先等它。
    """
    _prepare(base_dir)
    from autopcr.module.accountmgr import instance as usermgr

    root = usermgr.qid_path(qid)
    os.makedirs(root, exist_ok=True)
    secret_path = os.path.join(root, "secret")
    if not os.path.exists(secret_path):
        from autopcr.module.accountmgr import UserData
        with open(secret_path, "w", encoding="utf-8") as f:
            f.write(UserData().to_json())
    mgr = usermgr.load(qid)
    if acc not in list(mgr.accounts()):
        mgr.create_account(acc)
    acc_obj = mgr.load(acc)
    if username:
        acc_obj.data.username = username
    acc_obj.data.password = password
    if channel:
        acc_obj.data.channel = channel
    asyncio.run(acc_obj.save_data())
    return {"ok": True, "alias": acc, "qid": qid}


def login_account(base_dir: str, qid: str, acc: str, username: str, password: str,
                  channel: str = "官服", on_event=None) -> dict:
    """保存密码后做一次真实登录验证（跑最轻的 user_info 模块）。返回 {"ok", "message", "username"}。"""
    save_account(base_dir, qid, acc, username=username, password=password, channel=channel)

    async def _go():
        from autopcr.db.dbstart import db_start
        from autopcr.module.accountmgr import instance as usermgr

        asyncio.create_task(db_start())
        await _wait_db()
        async with usermgr.load(qid) as mgr:
            async with mgr.load(acc) as user:
                try:
                    info = await user.do_from_key(dict(user.config or {}), "user_info")
                except Exception as e:  # noqa: BLE001
                    return {"ok": False, "message": f"{type(e).__name__}: {e}"}
                ok = str(getattr(getattr(info, "status", None), "value", info.status)) != "错误"
                return {
                    "ok": ok,
                    "message": getattr(info, "log", "") or "",
                    "username": user.data.username or "",
                    "channel": user.data.channel or "",
                }

    return asyncio.run(_go())


# ---------------------------------------------------------------- JSON 桥（给 Kotlin/Chaquopy 用）

def _dump_for_debug(base_dir: str, config_json: str, traceback: str = "", name: str = "last_config.json") -> None:
    """把最近一次收到的配置 / 异常栈写到 log/ 下，方便在手机上排错（不含密码，只含模块配置）。"""
    try:
        log_dir = os.path.join(base_dir, "log")
        os.makedirs(log_dir, exist_ok=True)
        if config_json:
            with open(os.path.join(log_dir, name), "w", encoding="utf-8") as f:
                f.write(config_json)
        if traceback:
            with open(os.path.join(log_dir, "last_error.txt"), "w", encoding="utf-8") as f:
                f.write(traceback)
    except Exception:
        pass


def run_daily_json(base_dir: str, qid: str, acc: str, config_json: str = "", modules_json: str = "", sink=None) -> str:
    """Kotlin 友好的入口：参数和事件都用 JSON 字符串，避免在两种语言间映射复杂类型。

    config_json  : '{"free_gacha": true, ...}' 或空串（用账号已保存的配置）
    modules_json : '["global_config","clan_like"]' 只跑这些；空串 = 全部日常模块
    sink         : 有 emit(kind: str, data_json: str) 方法的对象（Kotlin 侧）
    """
    config = json.loads(config_json) if config_json else None
    modules = json.loads(modules_json) if modules_json else None

    def _on_event(kind, data):
        if sink is None:
            return
        try:
            sink.emit(kind, json.dumps(data, ensure_ascii=False))
        except Exception:
            pass

    _dump_for_debug(base_dir, config_json, name="last_config_raw.json")
    out = run_daily(base_dir, qid, acc, modules=modules, config=config, on_event=_on_event)
    if out.get("traceback"):
        _dump_for_debug(base_dir, config_json, traceback=out["traceback"])
    return json.dumps(out, ensure_ascii=False)


def read_account_json(base_dir: str, qid: str, acc: str) -> str:
    try:
        return json.dumps(read_account(base_dir, qid, acc), ensure_ascii=False)
    except Exception as e:  # noqa: BLE001
        import traceback
        return json.dumps({"exists": False, "error": f"{type(e).__name__}: {e}",
                           "traceback": traceback.format_exc()}, ensure_ascii=False)


def save_account_json(base_dir: str, qid: str, acc: str, config_json: str = "",
                      username: str = "", password: str = "", channel: str = "") -> str:
    try:
        config = json.loads(config_json) if config_json else None
        return json.dumps(save_account(base_dir, qid, acc, config=config,
                                       username=username or None,
                                       password=password or None,
                                       channel=channel or None), ensure_ascii=False)
    except Exception as e:  # noqa: BLE001
        return json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False)


def save_credentials_json(base_dir: str, acc: str, username: str, password: str,
                         channel: str = "官服", qid: str = "") -> str:
    try:
        return json.dumps(save_credentials(base_dir, qid or DEFAULT_QID, acc, username, password, channel),
                          ensure_ascii=False)
    except Exception as e:  # noqa: BLE001
        import traceback
        return json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}",
                           "traceback": traceback.format_exc()}, ensure_ascii=False)


def login_account_json(base_dir: str, acc: str, username: str, password: str,
                       channel: str = "官服", qid: str = "") -> str:
    try:
        return json.dumps(login_account(base_dir, qid or DEFAULT_QID, acc, username, password, channel),
                          ensure_ascii=False)
    except Exception as e:  # noqa: BLE001
        import traceback
        return json.dumps({"ok": False, "message": f"{type(e).__name__}: {e}",
                           "traceback": traceback.format_exc()}, ensure_ascii=False)


def list_all_accounts_json(base_dir: str) -> str:
    try:
        return json.dumps(list_all_accounts(base_dir), ensure_ascii=False)
    except Exception as e:  # noqa: BLE001
        return json.dumps({"accounts": [], "count": 0, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False)


def list_accounts_json(base_dir: str, qid: str) -> str:
    try:
        return json.dumps(list_accounts(base_dir, qid), ensure_ascii=False)
    except Exception as e:  # noqa: BLE001
        return json.dumps({"qid": qid, "accounts": [], "exists": False,
                           "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False)


if __name__ == "__main__":
    # 命令行自测：python mobile_main.py [模块1,模块2,...]
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "autopcr", "app")
    only = sys.argv[1].split(",") if len(sys.argv) > 1 else None

    def _print(kind, data):
        if kind == EVENT_PROGRESS:
            print(f"[{data['done']}/{data['total']}] {data['key']} {data['status']}", flush=True)
        else:
            print(f"<{kind}> {json.dumps(data, ensure_ascii=False)[:300]}", flush=True)

    # 账号/角色名从环境变量读，避免把任何人的账号写进代码里
    qid = os.environ.get("AUTOPCR_QID", DEFAULT_QID)
    acc = os.environ.get("AUTOPCR_ACC", "")
    if not acc:
        raise SystemExit("用法: AUTOPCR_ACC=<角色名> python mobile_main.py [模块1,模块2,...]")
    out = run_daily(base, qid, acc, modules=only, on_event=_print)
    print(json.dumps(out, ensure_ascii=False, indent=2)[:1000])
