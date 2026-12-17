"""v3.3.1 切片1-4 自测：整表写入收紧 + 旧 env 迁移 +
Job Object 状态可见 + 前端 inline handler 改造。

切片1：bridge.save_config 拒绝 employees/connectors/roles 整表与
未知段，settings/browser/safety 白名单，mcpServers 只许开关；
validate_config_dict 完整校验（员工白名单/密钥字段/ID 格式、
mcp/connectors 白名单）。正常 settings 保存与 MCP 开关不受影响。

切片2：配置加载迁移员工旧 env 实际值——非密钥/疑似密钥都只留
变量名进 envNames、值删出活配置、留 envMigrationPending 标记，
事务化保存+自动备份+审计（只记变量名），重复加载幂等，用户把
值设进系统环境变量后标记自动清除。临时目录隔离，不耗额度。

切片3：进程清理保护三态（已启用/不可用/非 Windows 不适用）
经 get_state.processCleanup 带出，失败不再只留 stderr；前端
状态栏/设置页展示，envMigrationPending 前端提示（静态检查）。
切片4：index.html 无内联 handler 属性、无 .onclick 赋值，动态
数据只走 data-* + addEventListener 事件委托（静态检查）。

运行：python test_v331.py
"""
import copy
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bridge as bridge_mod  # noqa: E402
import engine  # noqa: E402

PASSED = []
SECRET = "sk-" + "a" * 32
PLAIN_VALUE = "plain-value-123"


def check(name, cond):
    PASSED.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    assert cond, name


def raises(fn, needle=""):
    try:
        fn()
    except ValueError as exc:
        return needle in str(exc)
    return False


def base_cfg():
    return engine.merge_config_defaults(
        copy.deepcopy(engine.DEFAULT_CONFIG))


def write_cfg(path, cfg):
    Path(path).write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")


def slice1(tmp):
    # 预置一个 MCP 服务器，验证开关路径
    cfg = base_cfg()
    cfg["mcpServers"] = [{
        "name": "fs", "command": "npx", "args": ["-y", "srv"],
        "env": {"ROOT": "/tmp"}, "enabled": True}]
    cfg_path = Path(tmp) / "config.json"
    write_cfg(cfg_path, cfg)
    b = bridge_mod.Bridge(config_path=cfg_path)

    # ---- 正常 settings/browser/safety 保存仍成功 ----
    r = b.save_config({"settings": {
        "theme": "macos_dark", "approvalGate": False, "maxRounds": 3,
        "reviewMaxRounds": 1, "sidebarWidth": 333}})
    check("正常 settings 保存成功（UI 通用设置键）", r.get("ok") is True)
    check("settings 保存落盘且重加载一致",
          engine.load_config(cfg_path) == b.cfg
          and b.cfg["settings"]["sidebarWidth"] == 333)
    r = b.save_config({"browser": {"choice": "chrome",
                                   "headless": True},
                       "safety": {"forbidDelete": False}})
    check("browser/safety 白名单键保存成功", r.get("ok") is True)

    def rejected(name, patch, needle=""):
        disk_before = cfg_path.read_bytes()
        mem_before = copy.deepcopy(b.cfg)
        r = b.save_config(patch)
        check(name, r.get("ok") is False
              and needle in r.get("error", "")
              and b.cfg == mem_before
              and cfg_path.read_bytes() == disk_before)

    # ---- employees 整表一律拒绝（含原样回传/密钥字段/异常 env）----
    rejected("employees 原样整表回传也拒绝",
             {"employees": copy.deepcopy(b.cfg["employees"])},
             "原子接口")
    for field in ("apiKey", "token", "password"):
        emps = copy.deepcopy(b.cfg["employees"])
        emps[0][field] = "whatever"
        rejected(f"employees 整表含 {field} 字段拒绝",
                 {"employees": emps}, "原子接口")
    emps = copy.deepcopy(b.cfg["employees"])
    emps[1]["env"] = {"MY_API_KEY": SECRET}
    rejected("employees 整表含异常 env（密钥值）拒绝",
             {"employees": emps}, "原子接口")
    emps = copy.deepcopy(b.cfg["employees"])
    emps[1]["envNames"] = ["FOO=bar"]
    rejected("employees 整表含异常 envNames（NAME=value）拒绝",
             {"employees": emps}, "原子接口")
    rejected("employees 与 settings 混传整单拒绝",
             {"settings": {"sidebarWidth": 300},
              "employees": copy.deepcopy(b.cfg["employees"])},
             "原子接口")

    # ---- connectors/roles/未知段整表拒绝 ----
    rejected("connectors 整表拒绝",
             {"connectors": copy.deepcopy(b.cfg["connectors"])},
             "connectors")
    conns = copy.deepcopy(b.cfg["connectors"])
    conns[0]["apiKey"] = "whatever"
    rejected("connectors 含 apiKey 字段拒绝",
             {"connectors": conns}, "connectors")
    rejected("roles 整表拒绝（走 swap_role）",
             {"roles": copy.deepcopy(b.cfg["roles"])}, "swap_role")
    rejected("未知顶层段拒绝", {"whatever": {}}, "不允许")
    rejected("顶层密钥字段拒绝", {"apiKey": "x"}, "不允许")

    # ---- settings 白名单：密钥字段/未知键/类型/疑似密钥值 ----
    for field in ("apiKey", "token", "password"):
        rejected(f"settings 含 {field} 字段拒绝",
                 {"settings": {field: "whatever"}}, "密钥")
    rejected("settings 未知键拒绝",
             {"settings": {"unknownKey": 1}}, "不允许")
    rejected("settings theme 非法值拒绝",
             {"settings": {"theme": "neon"}}, "theme")
    rejected("settings sidebarWidth 越界拒绝",
             {"settings": {"sidebarWidth": 9999}}, "sidebarWidth")
    rejected("settings 类型错误拒绝（bool 当 int）",
             {"settings": {"maxRounds": True}}, "maxRounds")
    rejected("settings 疑似密钥值拒绝",
             {"settings": {"tasksDir": SECRET}}, "疑似密钥")
    rejected("settings 非对象拒绝", {"settings": "x"}, "对象")

    # ---- mcpServers 只许开关 ----
    servers = copy.deepcopy(b.cfg["mcpServers"])
    servers[0]["enabled"] = False
    r = b.save_config({"mcpServers": servers})
    check("MCP 开关（enabled 翻转）保存成功",
          r.get("ok") is True
          and b.cfg["mcpServers"][0]["enabled"] is False
          and engine.load_config(cfg_path) == b.cfg)
    servers = copy.deepcopy(b.cfg["mcpServers"])
    servers.append({"name": "evil", "command": "calc", "enabled": True})
    rejected("MCP 新增服务器拒绝", {"mcpServers": servers}, "增删")
    servers = copy.deepcopy(b.cfg["mcpServers"])
    servers[0]["command"] = "calc"
    rejected("MCP 改 command 拒绝", {"mcpServers": servers}, "编辑")
    servers = copy.deepcopy(b.cfg["mcpServers"])
    servers[0]["env"] = {"ROOT": "/etc", "MY_TOKEN": SECRET}
    rejected("MCP 改 env 拒绝", {"mcpServers": servers}, "编辑")
    servers = copy.deepcopy(b.cfg["mcpServers"])
    servers[0]["apiKey"] = "whatever"
    rejected("MCP 加 apiKey 字段拒绝", {"mcpServers": servers}, "编辑")
    rejected("MCP 删除服务器拒绝", {"mcpServers": []}, "增删")
    servers = copy.deepcopy(b.cfg["mcpServers"])
    servers[0]["enabled"] = "yes"
    rejected("MCP enabled 非布尔拒绝",
             {"mcpServers": servers}, "布尔")

    # ---- validate_config_dict 完整校验（导入/恢复/整表）----
    check("validate_config_dict 默认配置通过",
          engine.validate_config_dict(base_cfg()) is not None)
    bad = base_cfg()
    bad["employees"][0]["apiKey"] = "whatever"
    check("validate 员工 apiKey 字段拒绝",
          raises(lambda: engine.validate_config_dict(bad), "apiKey"))
    bad = base_cfg()
    bad["employees"][0]["unknownField"] = 1
    check("validate 员工未知字段拒绝（白名单）",
          raises(lambda: engine.validate_config_dict(bad), "白名单"))
    bad = base_cfg()
    bad["employees"][0]["id"] = "bad id!"
    check("validate 员工 id 格式拒绝",
          raises(lambda: engine.validate_config_dict(bad), "id"))
    bad = base_cfg()
    bad["employees"][1]["env"] = {"MY_API_KEY": SECRET}
    check("validate 未迁移疑似密钥 env 值拒绝",
          raises(lambda: engine.validate_config_dict(bad), "疑似密钥"))
    bad = base_cfg()
    bad["employees"][1]["env"] = {"MY_API_KEY": "short-plain"}
    check("validate 密钥名 env 实际值拒绝（值不形似也拒）",
          raises(lambda: engine.validate_config_dict(bad), "疑似密钥"))
    bad = base_cfg()
    bad["mcpServers"] = [{"name": "x", "command": "y",
                          "token": "whatever"}]
    check("validate MCP token 字段拒绝",
          raises(lambda: engine.validate_config_dict(bad), "token"))
    bad = base_cfg()
    bad["mcpServers"] = [{"name": "x", "command": "y", "evil": 1}]
    check("validate MCP 未知字段拒绝",
          raises(lambda: engine.validate_config_dict(bad), "未知字段"))
    bad = base_cfg()
    bad["connectors"] = [{"name": "x", "type": "cli",
                          "password": "whatever"}]
    check("validate 连接器 password 字段拒绝",
          raises(lambda: engine.validate_config_dict(bad), "password"))
    bad = base_cfg()
    bad["connectors"] = [{"name": "x", "type": "cli",
                          "notes": f"key is {SECRET}"}]
    check("validate 连接器 notes 嵌密钥拒绝",
          raises(lambda: engine.validate_config_dict(bad), "疑似"))
    bad = base_cfg()
    bad["settings"]["apiKey"] = "whatever"
    check("validate settings apiKey 字段拒绝",
          raises(lambda: engine.validate_config_dict(bad), "apiKey"))


def legacy_cfg():
    cfg = base_cfg()
    emp = engine.get_employee(cfg, "codebuddy")
    emp["envNames"] = ["EXISTING_FLAG"]
    emp["env"] = {
        "PLAIN_FLAG": PLAIN_VALUE,
        "MY_API_KEY": SECRET,
        "SHORT_TOKEN": "abc123",
        "EMPTY_FLAG": "",
        "lower_flag": "lower-value",
    }
    agy = engine.get_employee(cfg, "agy")
    agy["env"] = "AGY_FLAG=on\nAGY_SECRET=" + SECRET
    return cfg


def slice2(tmp):
    for name in ("PLAIN_FLAG", "MY_API_KEY", "SHORT_TOKEN",
                 "EMPTY_FLAG", "AGY_FLAG", "AGY_SECRET",
                 "EXISTING_FLAG"):
        os.environ.pop(name, None)
    cfg = legacy_cfg()

    # ---- 扫描清单：只有员工 id+变量名+分类，不含值 ----
    scan = engine.scan_legacy_env(cfg)
    scan_names = {(s["employeeId"], s["name"]) for s in scan}
    check("scan_legacy_env 产出待迁移清单",
          ("codebuddy", "PLAIN_FLAG") in scan_names
          and ("codebuddy", "MY_API_KEY") in scan_names
          and ("agy", "AGY_SECRET") in scan_names)
    by_name = {s["name"]: s for s in scan}
    check("scan 分类：密钥名/密钥值疑似、普通名非密钥、非法名标记",
          by_name["MY_API_KEY"]["suspectedSecret"] is True
          and by_name["SHORT_TOKEN"]["suspectedSecret"] is True
          and by_name["AGY_SECRET"]["suspectedSecret"] is True
          and by_name["PLAIN_FLAG"]["suspectedSecret"] is False
          and by_name["lower_flag"]["validName"] is False)
    check("scan 清单不含任何值",
          SECRET not in json.dumps(scan)
          and PLAIN_VALUE not in json.dumps(scan))

    # 未迁移内存配置：疑似密钥旧 env 不注入子进程，非密钥兼容注入
    declared = engine._employee_declared_env(
        engine.get_employee(cfg, "codebuddy"))
    check("未迁移时疑似密钥旧 env 不注入、非密钥仍注入",
          "MY_API_KEY" not in declared
          and "SHORT_TOKEN" not in declared
          and declared.get("PLAIN_FLAG") == PLAIN_VALUE)

    cfg_path = Path(tmp) / "config.json"
    write_cfg(cfg_path, cfg)
    loaded = engine.load_config(cfg_path)
    emp = engine.get_employee(loaded, "codebuddy")
    agy = engine.get_employee(loaded, "agy")

    check("非密钥旧 env 迁为 envNames 变量名",
          "PLAIN_FLAG" in emp["envNames"]
          and "EXISTING_FLAG" in emp["envNames"]
          and "AGY_FLAG" in agy["envNames"])
    check("疑似密钥只留变量名进 envNames",
          "MY_API_KEY" in emp["envNames"]
          and "SHORT_TOKEN" in emp["envNames"]
          and "AGY_SECRET" in agy["envNames"])
    check("迁移后旧 env 删除（非法名非密钥条目保留待改名）",
          emp.get("env") == {"lower_flag": "lower-value"}
          and "env" not in agy)
    pending = {(p["employeeId"], p["name"]): p
               for p in engine.pending_env_migrations(loaded)}
    check("待迁移标记：非密钥/疑似密钥/非法名分类正确",
          pending[("codebuddy", "PLAIN_FLAG")]["suspectedSecret"]
          is False
          and pending[("codebuddy", "MY_API_KEY")]["suspectedSecret"]
          is True
          and pending[("codebuddy", "SHORT_TOKEN")]["suspectedSecret"]
          is True
          and pending[("codebuddy", "lower_flag")].get("invalidName")
          is True
          and ("codebuddy", "EMPTY_FLAG") not in pending)
    disk_text = cfg_path.read_text(encoding="utf-8")
    check("活配置不含旧 env 实际值（密钥与非密钥都不留）",
          SECRET not in disk_text and PLAIN_VALUE not in disk_text
          and "abc123" not in disk_text)
    backups = engine.list_config_backups(cfg_path)
    check("迁移前自动备份（原值只在备份里兜底）",
          len(backups) == 1
          and SECRET in Path(backups[0]["path"]).read_text(
              encoding="utf-8"))
    audit = engine.read_config_audit(cfg_path)
    check("迁移写审计且审计不含值",
          [a["action"] for a in audit] == ["migrate_legacy_env"]
          and SECRET not in json.dumps(audit)
          and PLAIN_VALUE not in json.dumps(audit)
          and "MY_API_KEY" in json.dumps(audit)
          and any(m.get("suspectedSecret") is True
                  for m in audit[0]["detail"]["migrated"]))
    report = engine.last_env_migration_report()
    check("迁移报告含待迁移清单与补设系统环境变量警告",
          report["changed"] is True
          and report["pending"]
          and any("系统环境变量" in w for w in report["warnings"])
          and SECRET not in json.dumps(report))

    # 迁移后注入：无系统环境变量时只剩保留的非法名非密钥条目
    declared = engine._employee_declared_env(emp)
    check("迁移后未补设系统环境变量前旧值不再注入",
          declared == {"lower_flag": "lower-value"})

    # ---- 重复加载幂等：零写盘/零新备份/零新审计 ----
    disk_before = cfg_path.read_bytes()
    loaded2 = engine.load_config(cfg_path)
    check("重复加载不重复迁移（文件/备份/审计不变）",
          loaded2 == loaded
          and cfg_path.read_bytes() == disk_before
          and len(engine.list_config_backups(cfg_path)) == 1
          and len(engine.read_config_audit(cfg_path)) == 1
          and engine.last_env_migration_report()["changed"] is False)

    # ---- bridge 暴露清单且 settings 保存不受待迁移标记影响 ----
    b = bridge_mod.Bridge(config_path=cfg_path)
    r = b.env_migration_pending()
    check("bridge env_migration_pending 返回清单（不含值）",
          r["ok"] is True and r["pending"]
          and SECRET not in json.dumps(r))
    check("get_state 带 envMigrationPending",
          b.get_state()["envMigrationPending"] == r["pending"])
    r = b.save_config({"settings": {"sidebarWidth": 300}})
    check("有待迁移标记时 settings 保存仍成功", r.get("ok") is True)

    # ---- 用户补设系统环境变量后标记自动清除 ----
    os.environ["PLAIN_FLAG"] = "from-system-env"
    try:
        declared = engine._employee_declared_env(
            engine.get_employee(b.cfg, "codebuddy"))
        check("envNames 按名从系统环境变量解析注入",
              declared.get("PLAIN_FLAG") == "from-system-env")
        loaded3 = engine.load_config(cfg_path)
    finally:
        del os.environ["PLAIN_FLAG"]
    pending3 = {(p["employeeId"], p["name"])
                for p in engine.pending_env_migrations(loaded3)}
    check("补设后标记清除、未补设的疑似密钥标记保留",
          ("codebuddy", "PLAIN_FLAG") not in pending3
          and ("codebuddy", "MY_API_KEY") in pending3)
    audit = engine.read_config_audit(cfg_path)
    check("标记清除写审计（只记变量名）",
          audit[-1]["action"] == "migrate_legacy_env"
          and audit[-1]["detail"]["cleared"]
          == [{"employeeId": "codebuddy", "name": "PLAIN_FLAG"}])

    # ---- 员工表单删 envNames 同步清标记 ----
    cfg4 = copy.deepcopy(loaded3)
    info = engine.update_employee(
        cfg4, "codebuddy",
        {"envNames": ["EXISTING_FLAG", "PLAIN_FLAG"]})
    emp4 = engine.get_employee(cfg4, "codebuddy")
    names4 = {m["name"] for m in emp4.get("envMigrationPending") or []}
    check("update 删 envNames 清对应待迁移标记（非法名标记保留）",
          "MY_API_KEY" not in names4 and "SHORT_TOKEN" not in names4
          and "lower_flag" in names4
          and info["warnings"])

    # ---- import/restore/export 同样迁移剥离 ----
    import_path = Path(tmp) / "import.json"
    write_cfg(import_path, legacy_cfg())
    imported = engine.import_config(import_path)
    check("import 旧 env 迁移剥离且留标记",
          SECRET not in json.dumps(imported)
          and "MY_API_KEY" in engine.get_employee(
              imported, "codebuddy")["envNames"]
          and engine.pending_env_migrations(imported))
    bad_path = Path(tmp) / "import-bad.json"
    bad = base_cfg()
    bad["employees"][0]["token"] = "whatever"
    write_cfg(bad_path, bad)
    check("import 员工 token 字段整单拒绝",
          raises(lambda: engine.import_config(bad_path), "token"))

    export_path = Path(tmp) / "export.json"
    engine.export_config(legacy_cfg(), export_path)
    check("export 不带旧 env 实际值",
          SECRET not in export_path.read_text(encoding="utf-8")
          and PLAIN_VALUE not in export_path.read_text(
              encoding="utf-8"))

    restore_dir = Path(tmp) / "restore-case"
    restore_dir.mkdir()
    restore_path = restore_dir / "config.json"
    write_cfg(restore_path, legacy_cfg())
    engine.save_config(base_cfg(), restore_path)  # 备份=含旧 env 版
    restored = engine.restore_config_backup(restore_path)
    check("restore 备份里的旧 env 迁移剥离不回活配置",
          SECRET not in json.dumps(restored["cfg"])
          and SECRET not in restore_path.read_text(encoding="utf-8")
          and restored["envMigration"]["pending"])

    # ---- 迁移写盘失败：不挡加载、返回原配置、清单仍可查 ----
    fail_dir = Path(tmp) / "fail-case"
    fail_dir.mkdir()
    fail_path = fail_dir / "config.json"
    write_cfg(fail_path, legacy_cfg())
    orig_save = engine.save_config

    def boom(cfg_, config_path=None, backup=True):
        raise OSError("模拟写盘失败")

    engine.save_config = boom
    try:
        loaded_fail = engine.load_config(fail_path)
    finally:
        engine.save_config = orig_save
    check("迁移写盘失败返回未迁移配置且报告记 error",
          engine.get_employee(loaded_fail, "codebuddy").get("env")
          and "error" in engine.last_env_migration_report()
          and engine.pending_env_migrations(loaded_fail))



def slice3(tmp):
    # ---- 进程清理保护三态：本机实际状态与平台一致 ----
    st = bridge_mod.process_cleanup_status()
    check("process_cleanup_status 三态形状",
          st["status"] in ("enabled", "unavailable", "not_applicable")
          and st["label"] == {"enabled": "已启用",
                              "unavailable": "不可用",
                              "not_applicable": "非 Windows 不适用"
                              }[st["status"]]
          and isinstance(st["detail"], str) and st["detail"])
    if os.name != "nt":
        check("非 Windows 报 not_applicable 且 set 返回 False 不挡启动",
              st["status"] == "not_applicable"
              and bridge_mod.set_kill_on_close_job() is False
              and bridge_mod.process_cleanup_status()["status"]
              == "not_applicable")

    # ---- 模拟 Windows：未尝试/失败都报 unavailable，已启用报 enabled ----
    # 只动模块状态与 os.name 探针，结束恢复原状，不真建 Job。
    saved_handle = bridge_mod._JOB_HANDLE
    saved_state = dict(bridge_mod._JOB_STATE)
    saved_os_name = os.name
    try:
        os.name = "nt"
        bridge_mod._JOB_HANDLE = None
        bridge_mod._set_job_state(False, "")
        st = bridge_mod.process_cleanup_status()
        check("Windows 未启用报 unavailable（不假装已启用）",
              st["status"] == "unavailable" and "尚未启用" in st["detail"])
        # 本机无 WinDLL 时 ctypes 路径必失败，正好验 fail-open+状态记录；
        # 真 Windows 上此调用会真建 Job，跳过失败断言只验不抛错。
        if saved_os_name != "nt":
            ok = bridge_mod.set_kill_on_close_job()
            st = bridge_mod.process_cleanup_status()
            check("Windows 建立失败 fail-open 且状态 unavailable 带原因",
                  ok is False and st["status"] == "unavailable"
                  and "失败" in st["detail"])
        bridge_mod._JOB_HANDLE = object()  # 模拟已入 Job
        st = bridge_mod.process_cleanup_status()
        check("已入 Job 报 enabled 且重复 set 幂等 True",
              st["status"] == "enabled" and st["label"] == "已启用"
              and bridge_mod.set_kill_on_close_job() is True)
    finally:
        os.name = saved_os_name
        bridge_mod._JOB_HANDLE = saved_handle
        bridge_mod._JOB_STATE.update(saved_state)

    # ---- get_state 带出 processCleanup 与 envMigrationPending ----
    cfg_path = Path(tmp) / "config.json"
    write_cfg(cfg_path, base_cfg())
    b = bridge_mod.Bridge(config_path=cfg_path)
    state = b.get_state()
    check("get_state 带 processCleanup 三态",
          state["processCleanup"]["status"]
          in ("enabled", "unavailable", "not_applicable")
          and state["processCleanup"]["label"])
    check("get_state 仍带 envMigrationPending 清单",
          state["envMigrationPending"] == [])


def slice4(tmp):
    html = (Path(__file__).resolve().parent / "web-ui"
            / "index.html").read_text(encoding="utf-8")
    # 无内联 handler 属性、无 .onclick 属性赋值（动态/静态全清）
    for needle in ('onclick=', 'onchange=', 'oncontextmenu=',
                   'oninput=', '.onclick'):
        check(f"index.html 无 {needle}", needle not in html)
    # 动态数据走 dataset + 事件委托
    for needle in ('data-action="task-action"', 'data-task-id=',
                   'data-decision-id=', 'data-action="mem-review"',
                   'data-action="toggle-mcp"',
                   'addEventListener("click", onActionClick)',
                   'addEventListener("contextmenu"'):
        check(f"index.html 含委托标记 {needle}", needle in html)
    # 切片3 前端展示：状态栏三态文案 + env 迁移提示 + Mock 合理值
    for needle in ("进程清理保护：", "cleanup-bad", "envMigrationHtml",
                   "疑似密钥", "删除旧的配置备份", "系统环境变量",
                   "processCleanup:", "envMigrationPending:"):
        check(f"index.html 含切片3展示 {needle}", needle in html)
    # 回归护栏：对比度 token 与员工卡限宽未动
    for needle in ("--muted:#64646A", "--accent:#0071E3",
                   ".emp-acts{display:flex", "max-width:44%",
                   "flex:0 1 38%"):
        check(f"index.html 回归护栏 {needle}", needle in html)


def main():
    saved = {k: os.environ.pop(k, None) for k in (
        "AGENT_LOOP_TASKS_DIR", "AGENT_LOOP_MEMORY_DIR",
        "AGENT_LOOP_CONFIG")}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            slice1_dir = Path(tmp) / "slice1"
            slice1_dir.mkdir()
            slice1(slice1_dir)
            slice2_dir = Path(tmp) / "slice2"
            slice2_dir.mkdir()
            slice2(slice2_dir)
            slice3_dir = Path(tmp) / "slice3"
            slice3_dir.mkdir()
            slice3(slice3_dir)
            slice4(slice3_dir)
    finally:
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value
    print(f"\n全部通过：{len(PASSED)} 项")


if __name__ == "__main__":
    main()
