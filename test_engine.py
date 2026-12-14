"""engine.py 自测：假员工，不耗任何额度。运行：python test_engine.py"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine  # noqa: E402

PY = sys.executable
PASSED = []


def check(name, cond):
    PASSED.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)
    assert cond, name


def fake_employee(tmp, emp_id, body, **extra):
    script = Path(tmp) / f"{emp_id}.py"
    script.write_text(body, encoding="utf-8")
    emp = {
        "id": emp_id, "name": emp_id, "type": "cli", "enabled": True,
        "command": f'"{PY}" "{script}" {{prompt}}', "stdinFile": "",
        "model": "", "effort": "", "healthCheck": f'"{PY}" -c "print(1)"',
        "expiryDate": "", "notes": "",
    }
    emp.update(extra)
    return emp


def make_cfg(tmp, employees, supervisor, fallback, executor="exec-fake"):
    cfg = {
        "version": 1,
        "settings": {"healthTimeoutMs": 800, "maxRounds": 2,
                     "taskTimeoutMs": 30000, "tasksDir": "tasks"},
        "employees": employees,
        "roles": {
            "planner": {"label": "规划", "employeeId": "manual", "fallback": []},
            "supervisor": {"label": "监工", "employeeId": supervisor, "fallback": fallback},
            "executor": {"label": "执行", "employeeId": executor, "fallback": []},
        },
    }
    path = Path(tmp) / "config.json"
    engine.save_config(cfg, path)
    return engine.load_config(path), path


def main():
    with tempfile.TemporaryDirectory() as tmp:
        # 1. 默认 config 首次生成 + 加载
        cfg_path = Path(tmp) / "sub" / "config.json"
        cfg = engine.load_config(cfg_path)
        check("默认 config 首次自动生成", cfg_path.exists())
        check("默认监工是 agy", cfg["roles"]["supervisor"]["employeeId"] == "agy")
        check("默认执行是 codebuddy", cfg["roles"]["executor"]["employeeId"] == "codebuddy")
        check("无本地 AI 员工", all(e["type"] in ("manual", "cli", "api")
                                  for e in cfg["employees"]))
        on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
        check("默认 config 落盘可读", on_disk["roles"]["executor"]["employeeId"] == "codebuddy")
        cfg2 = engine.load_config(cfg_path)
        check("二次加载不覆盖", cfg2["roles"]["supervisor"]["employeeId"] == "agy")

        # 2. 一键换人 + 换回
        r = engine.swap_role(cfg, "supervisor", "openai-compat")
        check("换人成功", r["from"] == "agy" and r["to"] == "openai-compat")
        check("旧员工进替补头部", cfg["roles"]["supervisor"]["fallback"][0] == "agy")
        engine.swap_role(cfg, "supervisor", "agy")
        check("换回成功", cfg["roles"]["supervisor"]["employeeId"] == "agy"
              and cfg["roles"]["supervisor"]["fallback"] == ["openai-compat"])

        # 3. 模板填充
        emp = {"model": "m1", "effort": "low", "stdinFile": "executor-prompt.txt"}
        filled = engine.fill_template("x -p {prompt} --model {model} --effort {effort}", emp)
        check("模板填充含环境变量提示词", "AGENT_LOOP_PROMPT" in filled and "--model m1" in filled)
        empty = engine.fill_template("x --model {model} --effort {effort}", {"model": "", "effort": ""})
        check("空 model/effort 整段去掉", "--model" not in empty and "--effort" not in empty)
        dispatch = engine.executor_dispatch_command(
            {"command": "codebuddy -p -y --model {model} --effort {effort}",
             "model": "deepseek-v4.1-flash", "effort": "low",
             "stdinFile": "executor-prompt.txt"})
        check("执行派活命令走 stdin 管道", "executor-prompt.txt" in dispatch
              and "codebuddy -p -y" in dispatch)

        # 4. 任务创建
        manual = {"id": "manual", "name": "manual", "type": "manual", "enabled": True}
        exec_fake = fake_employee(tmp, "exec-fake", "print('executor ran')\n")
        sup_pass = fake_employee(tmp, "sup-pass", "print('PASS')\nprint('evidence ok')\n")
        cfg, path = make_cfg(tmp, [manual, exec_fake, sup_pass], "sup-pass", [])
        status = engine.create_task(cfg, "测试任务", "brief body", "acceptance body", path)
        task = engine.get_task(cfg, status["id"], path)
        check("任务创建含 brief/acceptance", task["brief"] == "brief body"
              and task["acceptance"] == "acceptance body")
        check("任务列表可见", engine.list_tasks(cfg, path)[0]["id"] == status["id"])

        # 5. PASS 运行
        done = engine.run_task(cfg, status["id"], path)
        check("PASS 任务状态", done["status"] == "pass" and len(done["attempts"]) == 1)
        check("PASS 无换人", done["swaps"] == [])

        # 6. FAIL 结论不换人
        sup_fail = fake_employee(tmp, "sup-fail", "print('FAIL')\nprint('criterion 1 bad')\n")
        sup_backup = fake_employee(tmp, "sup-backup", "print('PASS')\n")
        cfg, path = make_cfg(tmp, [manual, exec_fake, sup_fail, sup_backup],
                             "sup-fail", ["sup-backup"])
        st = engine.create_task(cfg, "fail-task", "b", "a", path)
        done = engine.run_task(cfg, st["id"], path)
        check("FAIL 任务状态", done["status"] == "fail")
        check("FAIL 不触发换人", done["swaps"] == [] and len(done["attempts"]) == 1)

        # 7. 监工登录/额度错误自动切替补
        sup_auth = fake_employee(
            tmp, "sup-auth",
            "import sys; print('Authentication required: quota exceeded'); sys.exit(1)\n")
        cfg, path = make_cfg(tmp, [manual, exec_fake, sup_auth, sup_backup],
                             "sup-auth", ["sup-backup"])
        st = engine.create_task(cfg, "swap-task", "b", "a", path)
        done = engine.run_task(cfg, st["id"], path)
        check("自动换人后 PASS", done["status"] == "pass")
        check("换人记录落盘", len(done["swaps"]) == 1
              and done["swaps"][0]["from"] == "sup-auth"
              and done["swaps"][0]["to"] == "sup-backup")
        log_text = engine.get_task(cfg, st["id"], path)["log"]
        check("日志含自动换人", "自动换人" in log_text)

        # 8. 健康检查：正常 / 超时 / API 缺 Key
        ok_health = engine.health_check_employee(cfg, sup_pass)
        check("健康检查正常", ok_health["ok"] is True)
        slow = fake_employee(tmp, "slow", "import time; time.sleep(30)\n",
                             healthCheck=f'"{PY}" "{Path(tmp) / "slow.py"}"')
        slow_health = engine.health_check_employee(cfg, slow)
        check("健康检查超时被杀", slow_health["ok"] is False and "超时" in slow_health["detail"])
        os.environ.pop("AGENT_LOOP_API_KEY", None)
        api_emp = {"id": "api", "name": "api", "type": "api", "enabled": True,
                   "model": "deepseek-chat", "baseUrl": "https://api.deepseek.com/v1",
                   "apiKeyEnv": "AGENT_LOOP_API_KEY"}
        api_health = engine.health_check_employee(cfg, api_emp)
        check("API 缺 Key 健康检查失败", api_health["ok"] is False)
        api_run = engine.run_employee(api_emp, "hi")
        check("API 缺 Key 报错不泄漏", api_run["code"] == 1
              and "AGENT_LOOP_API_KEY" in api_run["stderr"])
        check("登录/额度错误分类", engine.is_auth_quota_error("quota exceeded")
              and not engine.is_auth_quota_error("all good"))

    failed = [n for n, ok in PASSED if not ok]
    print(f"\n{len(PASSED) - len(failed)}/{len(PASSED)} 通过")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
