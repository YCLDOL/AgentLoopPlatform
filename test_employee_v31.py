"""v3.1 切片1 员工管理原子接口自测。

覆盖：增删改/ID 不可改/env 只存变量名（拒绝 = 与疑似密钥、旧 dict
迁移）/在岗删拒绝/替补引用删拒绝/停用不上岗/Reviewer 非 CLI 拒绝/
兼岗警告/替补队列校验/配置备份恢复/准入五层（假命令）/脱敏与状态
分类/桥接映射与审计落盘。临时目录隔离，假员工只跑本地 python -c，
不耗任何真实额度。

运行：python test_employee_v31.py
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


def py_prefix():
    call = "& " if engine.IS_WIN else ""
    return f'{call}"{sys.executable}"'


FAKE_CODE = (
    "import os; "
    "open('agentloop-probe.txt','w').write('AGENTLOOP_OK'); "
    "os.makedirs('output',exist_ok=True); "
    "open('output/result.txt','w').write('AGENTLOOP_FULL_OK'); "
    "print('OK AGENTLOOP_FULL_OK')"
)


def fake_cli(emp_id, **extra):
    emp = {"id": emp_id, "name": emp_id, "type": "cli", "enabled": True,
           "command": f'{py_prefix()} -c "{FAKE_CODE}"',
           "stdinFile": "", "model": "", "effort": "",
           "healthCheck": f'{py_prefix()} -c "print(1)"',
           "expiryDate": "", "notes": ""}
    emp.update(extra)
    return emp


def base_cfg():
    return engine.merge_config_defaults(
        copy.deepcopy(engine.DEFAULT_CONFIG))


def run_tests(tmp):
    cfg = base_cfg()
    cfg_path = Path(tmp) / "config.json"
    engine.save_config(cfg, cfg_path)

    # ---- add：默认 enabled/ready/envNames，重复 ID 拒绝 ----
    info = engine.add_employee(cfg, fake_cli("fake-a"),
                               config_path=cfg_path)
    emp = engine.get_employee(cfg, "fake-a")
    check("add 默认 enabled=True 且 ready=untested",
          emp["enabled"] is True
          and emp["ready"]["status"] == "untested"
          and emp["envNames"] == []
          and info["employee"]["id"] == "fake-a")
    check("add 重复 ID 拒绝",
          raises(lambda: engine.add_employee(cfg, fake_cli("fake-a")),
                 "已存在"))
    check("add 未知/密钥字段拒绝",
          raises(lambda: engine.add_employee(
              cfg, fake_cli("fake-x", apiKey="whatever")), "不允许"))
    check("add 结构不合法拒绝（cli 无 command）",
          raises(lambda: engine.add_employee(
              cfg, {"id": "fake-y", "type": "cli"}), "command"))

    # ---- env：只存变量名，拒绝 = 与疑似密钥，旧 dict 迁移 ----
    check("envNames 含 = 拒绝",
          raises(lambda: engine.add_employee(
              cfg, fake_cli("fake-b", envNames=["FOO=bar"])), "变量名"))
    check("envNames 小写名拒绝",
          raises(lambda: engine.add_employee(
              cfg, fake_cli("fake-b", envNames=["foo"])), "变量名"))
    check("env dict 疑似密钥值拒绝",
          raises(lambda: engine.add_employee(
              cfg, fake_cli("fake-b",
                            env={"MY_KEY": "sk-" + "a" * 32})), "疑似密钥"))
    info = engine.add_employee(
        cfg, fake_cli("fake-b", env={"PLAIN_FLAG": "on"}))
    emp_b = engine.get_employee(cfg, "fake-b")
    check("旧 env dict 迁移为 envNames 且值不落配置",
          emp_b["envNames"] == ["PLAIN_FLAG"] and "env" not in emp_b
          and info["warnings"]
          and '"on"' not in json.dumps(emp_b))
    os.environ["PLAIN_FLAG"] = "from-system-env"
    try:
        declared = engine._employee_declared_env(emp_b)
    finally:
        del os.environ["PLAIN_FLAG"]
    check("envNames 运行时按名从系统环境解析",
          declared == {"PLAIN_FLAG": "from-system-env"})
    legacy = fake_cli("legacy", env={"OLD_FLAG": "legacy-value"})
    check("旧 env dict 兼容读取（未迁移前仍解析值）",
          engine._employee_declared_env(legacy)
          == {"OLD_FLAG": "legacy-value"}
          and engine.employee_env_names(legacy) == ["OLD_FLAG"])

    # ---- update：ID 不可改、白名单、env 迁移、整单拒绝不留半改 ----
    check("update 改 ID 拒绝",
          raises(lambda: engine.update_employee(
              cfg, "fake-a", {"id": "fake-z"}), "不可修改"))
    check("update 未知字段拒绝",
          raises(lambda: engine.update_employee(
              cfg, "fake-a", {"token": "x"}), "不允许"))
    before = copy.deepcopy(engine.get_employee(cfg, "fake-a"))
    check("update 非法 patch 整单拒绝且原配置未变",
          raises(lambda: engine.update_employee(
              cfg, "fake-a", {"name": "新名", "timeouts": {"bad": 1}}))
          and engine.get_employee(cfg, "fake-a") == before)
    info = engine.update_employee(
        cfg, "fake-a",
        {"name": "假员工A", "model": "m1",
         "timeouts": {"healthMs": 5000, "taskMs": 60000},
         "envNames": ["FOO_BAR"], "account": "someone@example.com"})
    emp = engine.get_employee(cfg, "fake-a")
    check("update 白名单字段生效",
          emp["name"] == "假员工A" and emp["model"] == "m1"
          and emp["timeouts"]["healthMs"] == 5000
          and emp["envNames"] == ["FOO_BAR"]
          and set(info["changed"]) == {"name", "model", "timeouts",
                                       "envNames", "account"})

    # ---- validate_employee 问题列表 ----
    problems = engine.validate_employee(
        {"id": "bad id!", "type": "cli", "command": "x {nope}",
         "enabled": "yes", "expiryDate": "2026/01/01",
         "stdinFile": "../evil.txt", "apiKey": "x"})
    check("validate_employee 返回多项问题列表",
          len(problems) >= 5
          and any("id" in p for p in problems)
          and any("apiKey" in p for p in problems))
    check("validate_employee 合法员工无问题",
          engine.validate_employee(fake_cli("ok-1")) == [])

    # ---- 停用/启用/删除守卫 ----
    check("在岗员工不能直接停用（agy 任 supervisor/reviewer）",
          raises(lambda: engine.disable_employee(cfg, "agy"), "上岗"))
    check("删除在岗员工拒绝并指出工位",
          raises(lambda: engine.delete_employee(cfg, "agy"),
                 "supervisor"))
    check("删除被替补队列引用员工拒绝并指出引用处",
          raises(lambda: engine.delete_employee(cfg, "openai-compat"),
                 "替补队列"))
    engine.disable_employee(cfg, "fake-b")
    check("停用员工 swap 上岗拒绝",
          raises(lambda: engine.swap_role(cfg, "executor", "fake-b"),
                 "停用"))
    engine.enable_employee(cfg, "fake-b")
    info = engine.delete_employee(cfg, "fake-b")
    check("删除空闲员工成功且只删配置",
          engine.get_employee(cfg, "fake-b") is None
          and info["deleted"]["id"] == "fake-b")

    # ---- swap：Reviewer 非 CLI 拒绝、兼岗警告、审计 ----
    check("Reviewer 选 API 型拒绝",
          raises(lambda: engine.swap_role(cfg, "reviewer",
                                         "openai-compat")))
    check("Reviewer 选 Manual 型拒绝",
          raises(lambda: engine.swap_role(cfg, "reviewer", "manual")))
    info = engine.swap_role(cfg, "executor", "agy",
                            config_path=cfg_path)
    check("同人兼多岗返回警告字段",
          info["warnings"] and "兼岗" in info["warnings"][0]
          and "supervisor" in info["warnings"][0])
    engine.swap_role(cfg, "executor", "codebuddy")
    audit = engine.read_config_audit(cfg_path)
    check("swap/add 写 config-audit.jsonl 审计",
          [a["action"] for a in audit] == ["add_employee", "swap_role"]
          and audit[-1]["detail"]["to"] == "agy")

    # ---- 替补队列 ----
    check("替补队列重复拒绝",
          raises(lambda: engine.update_fallback_queue(
              cfg, "executor", ["fake-a", "fake-a"]), "重复"))
    check("替补队列未知员工拒绝",
          raises(lambda: engine.update_fallback_queue(
              cfg, "executor", ["ghost"]), "未知"))
    check("替补队列类型不适配拒绝（api 进 executor）",
          raises(lambda: engine.update_fallback_queue(
              cfg, "executor", ["openai-compat"]), "不适配"))
    check("替补队列含主员工拒绝",
          raises(lambda: engine.update_fallback_queue(
              cfg, "executor", ["codebuddy"]), "主员工"))
    info = engine.update_fallback_queue(cfg, "executor", ["fake-a"])
    check("替补队列整体替换成功",
          cfg["roles"]["executor"]["fallback"] == ["fake-a"]
          and info["fallback"] == ["fake-a"])
    engine.update_fallback_queue(cfg, "executor", [])

    # ---- 准入五层：假 CLI 全过 / L5 额度确认 / 不存在命令 / 超时 ----
    emp = engine.get_employee(cfg, "fake-a")
    result = engine.test_employee(emp, level=5, timeout_ms=20000)
    check("L5 未 confirm_quota 拒绝并提示额度",
          result["refused"] is True and result["ok"] is False
          and "额度" in result["levels"][-1]["detail"]
          and [lv["ok"] for lv in result["levels"][:4]]
          == [True, True, True, True])
    result = engine.test_employee(emp, level="L5", confirm_quota=True,
                                  timeout_ms=20000)
    check("假 CLI 五层全过且 ready=full_task_ok",
          result["ok"] is True
          and [lv["ok"] for lv in result["levels"]] == [True] * 5
          and emp["ready"]["status"] == "full_task_ok"
          and emp["ready"]["level"] == 5)
    missing = fake_cli("missing", command="definitely-not-real-v31 --x")
    result = engine.test_employee(missing, level=3, timeout_ms=5000)
    check("不存在命令 L2 失败、后续层跳过",
          result["levels"][0]["ok"] is True
          and result["levels"][1]["ok"] is False
          and result["levels"][2]["ok"] is None
          and missing["ready"]["status"] == "failed_l2")
    slow = fake_cli(
        "slow",
        command=f'{py_prefix()} -c "import time; time.sleep(5)"')
    result = engine.test_employee(slow, level=3, timeout_ms=600)
    check("L3 试跑超时杀进程并判失败",
          result["levels"][2]["ok"] is False
          and "超时" in result["levels"][2]["detail"])

    # API 型：只报 Key 有无，绝不回显值；Manual 跳过 headless
    api_emp = {"id": "api-1", "name": "api", "type": "api",
               "enabled": True, "baseUrl": "https://example.invalid/v1",
               "model": "m", "apiKeyEnv": "V31_FAKE_KEY"}
    os.environ.pop("V31_FAKE_KEY", None)
    result = engine.test_employee(api_emp, level=2)
    check("API 缺 Key L2 失败",
          result["levels"][1]["ok"] is False
          and "未设置" in result["levels"][1]["detail"])
    os.environ["V31_FAKE_KEY"] = "sk-" + "b" * 32
    try:
        result = engine.test_employee(api_emp, level=4)
    finally:
        del os.environ["V31_FAKE_KEY"]
    check("API 有 Key L2/L3 过、L4 跳过且不回显 Key 值",
          [lv["ok"] for lv in result["levels"]]
          == [True, True, True, None]
          and "sk-" not in json.dumps(result))
    stdin_fake = fake_cli("stdin-fake", stdinFile="executor-prompt.txt")
    result = engine.test_employee(stdin_fake, level=4, timeout_ms=20000)
    check("带 stdinFile 的 CLI 准入 L3/L4 走现有派活方式跑通",
          [lv["ok"] for lv in result["levels"]] == [True] * 4)
    manual = {"id": "man-1", "name": "man", "type": "manual",
              "enabled": True}
    result = engine.test_employee(manual, level=5)
    check("Manual 五层适配（跳过不判失败、无需额度确认）",
          result["ok"] is True and result["refused"] is False
          and [lv["ok"] for lv in result["levels"]]
          == [True, True, None, None, None])

    # ---- 脱敏与状态分类 ----
    check("mask_account 邮箱/手机/普通账号脱敏",
          engine.mask_account("someone@example.com")
          == "s***@example.com"
          and engine.mask_account("13812345678") == "138****5678"
          and engine.mask_account("abcdef") == "ab***ef"
          and engine.mask_account("") == "")
    state = engine.classify_employee_state(
        cfg, "agy", health={"ok": False,
                            "detail": "quota exhausted 429"})
    check("classify 额度耗尽并给替补建议",
          state["state"] == "quota_exhausted"
          and state["fallbackSuggestion"] is not None
          and len(state["suggestions"]) == 2)
    # openai-compat 默认停用，建议应跳过停用者
    check("替补建议跳过停用员工",
          all(s["employeeId"] != "openai-compat"
              for s in state["suggestions"]))
    state = engine.classify_employee_state(
        cfg, "codebuddy",
        health={"ok": False, "detail": "401 unauthorized, please login"})
    check("classify 登录失效", state["state"] == "login_expired")
    state = engine.classify_employee_state(cfg, "openai-compat")
    check("classify 停用优先于缺 Key", state["state"] == "disabled")
    expired = fake_cli("old", expiryDate="2020-01-01",
                       account="someone@example.com")
    state = engine.classify_employee_state(cfg, expired)
    check("classify 到期且账号已脱敏",
          state["state"] == "expired"
          and state["accountMasked"] == "s***@example.com")

    # ---- 配置备份/恢复 ----
    bdir = Path(tmp) / "backup-case"
    bdir.mkdir()
    bcfg_path = bdir / "config.json"
    bcfg = base_cfg()
    engine.save_config(bcfg, bcfg_path)
    check("首次保存无备份", engine.list_config_backups(bcfg_path) == [])
    bcfg["settings"]["sidebarWidth"] = 300
    engine.save_config(bcfg, bcfg_path)
    backups = engine.list_config_backups(bcfg_path)
    check("覆盖保存前自动备份上一版", len(backups) == 1)
    bcfg["settings"]["sidebarWidth"] = 400
    engine.save_config(bcfg, bcfg_path)
    restored = engine.restore_config_backup(bcfg_path)
    check("一键恢复上一版（sidebarWidth 400 -> 300）",
          restored["cfg"]["settings"]["sidebarWidth"] == 300
          and engine.load_config(bcfg_path)["settings"]["sidebarWidth"]
          == 300)
    restored2 = engine.restore_config_backup(bcfg_path)
    check("恢复本身可撤销（再恢复回到 400）",
          restored2["cfg"]["settings"]["sidebarWidth"] == 400)
    for width in range(401, 415):
        bcfg["settings"]["sidebarWidth"] = width
        engine.save_config(bcfg, bcfg_path)
    check("备份保留最近 10 份",
          len(engine.list_config_backups(bcfg_path)) == 10)
    check("恢复路径穿越拒绝",
          raises(lambda: engine.restore_config_backup(
              bcfg_path, "../config.json"), "config-backups"))
    audit = engine.read_config_audit(bcfg_path)
    check("恢复写审计",
          [a["action"] for a in audit].count("restore_config_backup")
          == 2)

    # ---- 桥接映射：事务提交+审计+ready 落盘 ----
    bridge_dir = Path(tmp) / "bridge-case"
    bridge_dir.mkdir()
    b = bridge_mod.Bridge(config_path=bridge_dir / "config.json")
    r = b.add_employee(fake_cli("bridge-fake"))
    check("bridge add_employee 成功并落盘",
          r["ok"] is True
          and engine.get_employee(
              engine.load_config(bridge_dir / "config.json"),
              "bridge-fake") is not None)
    r = b.add_employee(fake_cli("bridge-fake"))
    check("bridge 重复 add 报错且内存不变",
          r["ok"] is False and "已存在" in r["error"])
    r = b.update_employee("bridge-fake", {"id": "other"})
    check("bridge update 改 ID 报错",
          r["ok"] is False and "不可修改" in r["error"])
    r = b.test_employee("bridge-fake", level=4, wait=True)
    disk_emp = engine.get_employee(
        engine.load_config(bridge_dir / "config.json"), "bridge-fake")
    check("bridge test_employee 同步跑通且 ready 落盘",
          r["ok"] is True and disk_emp["ready"]["status"] == "file_ok")
    r = b.employee_states()
    check("bridge employee_states 返回分类",
          r["ok"] is True and len(r["states"]) >= 5
          and all("state" in s for s in r["states"]))
    r = b.list_config_backups()
    check("bridge list_config_backups 有备份",
          r["ok"] is True and len(r["backups"]) >= 1)
    audit = engine.read_config_audit(bridge_dir / "config.json")
    check("bridge 操作审计落盘（add/test）",
          [a["action"] for a in audit]
          == ["add_employee", "test_employee"])
    r = b.delete_employee("agy")
    check("bridge 删除在岗员工报错",
          r["ok"] is False and "上岗" in r["error"])
    r = b.test_employee("bridge-fake", level=3)
    check("bridge test_employee 默认异步返回 pending",
          r["ok"] is True and r["pending"] is True)
    import time as _time
    deadline = _time.time() + 30
    async_ready = None
    while _time.time() < deadline:
        disk_emp = engine.get_employee(
            engine.load_config(bridge_dir / "config.json"),
            "bridge-fake")
        if disk_emp and disk_emp["ready"]["status"] == "headless_ok":
            async_ready = disk_emp["ready"]
            break
        _time.sleep(0.2)
    check("bridge 异步准入完成后 ready 落盘", async_ready is not None)
    r = b.restore_config_backup()
    check("bridge restore_config_backup 成功且内存同步",
          r["ok"] is True
          and engine.load_config(bridge_dir / "config.json") == b.cfg)


def main():
    saved = {k: os.environ.pop(k, None) for k in (
        "AGENT_LOOP_TASKS_DIR", "AGENT_LOOP_MEMORY_DIR",
        "AGENT_LOOP_CONFIG")}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            run_tests(tmp)
    finally:
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value
    print(f"\n全部通过：{len(PASSED)} 项")


if __name__ == "__main__":
    main()
