"""engine.py 自测：假员工，不耗任何额度。运行：python test_engine.py"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine  # noqa: E402

PY = sys.executable
CALL = "& " if engine.IS_WIN else ""
PASSED = []


def check(name, cond):
    PASSED.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    assert cond, name


def fake_employee(tmp, emp_id, body, **extra):
    script = Path(tmp) / f"{emp_id}.py"
    script.write_text(body, encoding="utf-8")
    emp = {
        "id": emp_id, "name": emp_id, "type": "cli", "enabled": True,
        "command": f'{CALL}"{PY}" "{script}" {{prompt}}', "stdinFile": "",
        "model": "", "effort": "", "healthCheck": f'{CALL}"{PY}" -c "print(1)"',
        "expiryDate": "", "notes": "",
    }
    emp.update(extra)
    return emp


# v2.9: 假 Reviewer 必须写全证据字段（attemptId/acceptanceHash/
# artifactHashes），否则 read_review_result 不采信且不回退 stdout。
# 前缀代码在任务目录内计算：attemptId 读 status.json，acceptanceHash
# 对 acceptance.md 算 sha256，artifactHashes 对当前 attempt 的
# executor report claimed 产物算 sha256。
FAKE_REVIEW_FIELDS = (
    "import hashlib as _hl, json as _json\n"
    "from pathlib import Path as _P\n"
    "_att = 'attempt_001'\n"
    "try:\n"
    "    _att = _json.loads(_P('status.json').read_text(encoding='utf-8')).get('attemptId') or _att\n"
    "except Exception:\n"
    "    pass\n"
    "_acc = _hl.sha256(_P('acceptance.md').read_bytes()).hexdigest() if _P('acceptance.md').exists() else _hl.sha256(b'').hexdigest()\n"
    "_brief = _hl.sha256(_P('brief.md').read_bytes()).hexdigest() if _P('brief.md').exists() else _hl.sha256(b'').hexdigest()\n"
    "_arts = {}\n"
    "for _rp in (sorted(_P('executor').glob('report-*.json')) if _P('executor').is_dir() else []):\n"
    "    try:\n"
    "        _rep = _json.loads(_rp.read_text(encoding='utf-8'))\n"
    "    except Exception:\n"
    "        continue\n"
    "    if _rep.get('attemptId') != _att:\n"
    "        continue\n"
    "    for _it in _rep.get('claimedArtifacts') or []:\n"
    "        _path = _it.get('path') if isinstance(_it, dict) else _it\n"
    "        if _path and _P(_path).is_file():\n"
    "            _arts[str(_path)] = _hl.sha256(_P(_path).read_bytes()).hexdigest()\n"
)


def fake_review_body(verdict="PASS", findings="[]", extra=""):
    return (
        FAKE_REVIEW_FIELDS
        + extra
        + "import json\nfrom pathlib import Path\n"
        + "Path('review.json').write_text(json.dumps({"
        + "'schema': 1, 'attemptId': _att, 'verdict': '" + verdict + "', "
        + "'findings': " + findings + ", 'briefHash': _brief, 'acceptanceHash': _acc, "
        + "'artifactHashes': _arts}), encoding='utf-8')\n"
        + "print('" + verdict + "')\n"
    )


def make_cfg(tmp, employees, supervisor, fallback, executor="exec-fake"):
    # v2.8.1: 无 Reviewer 不再自动完成，测试配置默认带一位假审查员工
    employees = list(employees)
    if not any(e.get("id") == "rev-fake" for e in employees):
        employees.append(fake_employee(tmp, "rev-fake", fake_review_body()))
    cfg = {
        "version": 1,
        "settings": {"healthTimeoutMs": 10000, "maxRounds": 2,
                     "taskTimeoutMs": 30000, "tasksDir": "tasks"},
        "employees": employees,
        "roles": {
            "planner": {"label": "规划", "employeeId": "manual", "fallback": []},
            "supervisor": {"label": "监工", "employeeId": supervisor, "fallback": fallback},
            "executor": {"label": "执行", "employeeId": executor, "fallback": []},
            "reviewer": {"label": "审查", "employeeId": "rev-fake", "fallback": []},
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

        # 2. 一键换人 + 换回（v3.1: 停用员工不上岗，先启用 API 桩）
        engine.enable_employee(cfg, "openai-compat")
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
        check("PASS 任务状态", done["status"] == "completed" and len(done["attempts"]) == 1)
        check("PASS 无换人", done["swaps"] == [])

        # 6. FAIL 结论不换人
        sup_fail = fake_employee(tmp, "sup-fail", "print('FAIL')\nprint('criterion 1 bad')\n")
        sup_backup = fake_employee(tmp, "sup-backup", "print('PASS')\n")
        cfg, path = make_cfg(tmp, [manual, exec_fake, sup_fail, sup_backup],
                             "sup-fail", ["sup-backup"])
        st = engine.create_task(cfg, "fail-task", "b", "a", path)
        done = engine.run_task(cfg, st["id"], path)
        check("FAIL 任务状态", done["status"] == "failed")
        check("FAIL 不触发换人", done["swaps"] == [] and len(done["attempts"]) == 1)

        # 7. 监工登录/额度错误自动切替补
        sup_auth = fake_employee(
            tmp, "sup-auth",
            "import sys; print('Authentication required: quota exceeded'); sys.exit(1)\n")
        cfg, path = make_cfg(tmp, [manual, exec_fake, sup_auth, sup_backup],
                             "sup-auth", ["sup-backup"])
        st = engine.create_task(cfg, "swap-task", "b", "a", path)
        done = engine.run_task(cfg, st["id"], path)
        check("自动换人后 PASS", done["status"] == "completed")
        check("换人记录落盘", len(done["swaps"]) == 1
              and done["swaps"][0]["from"] == "sup-auth"
              and done["swaps"][0]["to"] == "sup-backup")
        log_text = engine.get_task(cfg, st["id"], path)["log"]
        check("日志含自动换人", "自动换人" in log_text)

        # 8. 健康检查：正常 / 超时 / API 缺 Key
        ok_health = engine.health_check_employee(cfg, sup_pass)
        check("健康检查正常", ok_health["ok"] is True)
        slow = fake_employee(tmp, "slow", "import time; time.sleep(30)\n",
                             healthCheck=f'{CALL}"{PY}" "{Path(tmp) / "slow.py"}"')
        # 慢员工睡 30s：超时阈值临时收紧到 3s 即可验证被杀，省套件时间；
        # 正常健康检查用 10s 阈值（CI 上 powershell 冷启动尖峰可超 3s）
        cfg["settings"]["healthTimeoutMs"] = 3000
        slow_health = engine.health_check_employee(cfg, slow)
        cfg["settings"]["healthTimeoutMs"] = 10000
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


        # 9. 设置相关：旧 config 合并新段 / MCP / 浏览器 / 安全 / 数据管理
        old_path = Path(tmp) / "old" / "config.json"
        old_path.parent.mkdir(parents=True, exist_ok=True)
        old_path.write_text(json.dumps({
            "version": 1,
            "settings": {"maxRounds": 5, "tasksDir": "tasks"},
            "employees": [{"id": "manual", "name": "m", "type": "manual"}],
            "roles": {"supervisor": {"employeeId": "manual"}},
        }), encoding="utf-8")
        old_cfg = engine.load_config(old_path)
        check("旧 config 合并新段不覆盖用户值",
              old_cfg["settings"]["maxRounds"] == 5
              and old_cfg["settings"]["glassEffect"] is False
              and old_cfg["browser"]["choice"] == "system"
              and old_cfg["safety"]["forbidDelete"] is True
              and any(c["name"] == "GitHub" and not c["enabled"]
                      for c in old_cfg["connectors"])
              and old_cfg["roles"]["supervisor"]["employeeId"] == "manual"
              and old_cfg["roles"]["executor"]["employeeId"] == "codebuddy")
        empty_cfg = engine.merge_config_defaults({"connectors": [], "mcpServers": []})
        check("用户清空的列表段不被默认回填",
              empty_cfg["connectors"] == [] and empty_cfg["mcpServers"] == [])

        mcp_cfg = engine.merge_config_defaults({"mcpServers": [
            {"name": "fs", "command": "npx", "args": ["-y", "server-fs"],
             "env": {"ROOT": "/tmp"}, "enabled": True},
            {"name": "off", "command": "x", "args": "", "env": {}, "enabled": False},
            {"name": "strargs", "command": "uvx", "args": "srv --port 1",
             "env": "A=1\n# comment\nB=2", "enabled": True},
        ]})
        mcp_data = engine.mcp_config_dict(mcp_cfg)
        check("mcp.json 结构只含启用服务器",
              set(mcp_data["mcpServers"]) == {"fs", "strargs"}
              and mcp_data["mcpServers"]["fs"]["env"] == {"ROOT": "/tmp"}
              and mcp_data["mcpServers"]["strargs"]["args"] == ["srv", "--port", "1"]
              and mcp_data["mcpServers"]["strargs"]["env"] == {"A": "1", "B": "2"})
        mcp_dir = Path(tmp) / "mcptask"
        mcp_dir.mkdir()
        written = engine.write_mcp_json(mcp_cfg, mcp_dir)
        check("write_mcp_json 落盘可读",
              written is not None
              and json.loads(written.read_text(encoding="utf-8")) == mcp_data)
        check("无启用 MCP 时不写 mcp.json",
              engine.write_mcp_json(engine.merge_config_defaults({}), mcp_dir) is None)
        check("env 行解析/格式化往返",
              engine.parse_env_lines(engine.format_env_lines({"A": "1", "B": "2"}))
              == {"A": "1", "B": "2"})

        prompt_cfg = engine.merge_config_defaults({
            "mcpServers": [{"name": "fs", "command": "npx", "enabled": True}],
            "connectors": [{"name": "GitHub", "type": "cli", "enabled": True}],
            "browser": {"choice": "edge", "headless": True},
            "safety": {"forbidDelete": True},
        })
        prompt = engine.build_supervisor_prompt(
            "/tmp/task", {"id": "e", "name": "exec", "command": "x"}, 3, prompt_cfg)
        check("监工提示词含浏览器/MCP/连接器/禁删说明",
              "Microsoft Edge" in prompt and "headless: yes" in prompt
              and "mcp.json" in prompt and "GitHub" in prompt
              and "do not delete anything" in prompt and "maximum 3" in prompt)
        prompt2 = engine.build_supervisor_prompt(
            "/tmp/task", {"id": "e", "name": "exec", "command": "x"}, 2,
            engine.merge_config_defaults({"safety": {"forbidDelete": False}}))
        check("关闭禁删后提示词放宽删除规则",
              "deleting files is allowed only" in prompt2)
        check("旧签名 build_supervisor_prompt 仍可用",
              "SUPERVISOR" in engine.build_supervisor_prompt(
                  "/tmp/task", {"id": "e", "name": "exec", "command": "x"}, 2))

        conn_ok = engine.run_connector_check(
            {"name": "t", "checkCommand": f'{CALL}"{PY}" -c "print(42)"'}, timeout_ms=15000)
        check("连接器检查命令正常", conn_ok["ok"] is True and "42" in conn_ok["detail"])
        conn_none = engine.run_connector_check({"name": "t", "checkCommand": ""})
        check("连接器无检查命令返回未知", conn_none["ok"] is None)

        cfg, path = make_cfg(tmp, [manual, exec_fake, sup_pass], "sup-pass", [])
        keep = engine.create_task(cfg, "keep", "b", "a", path)
        gone = engine.create_task(cfg, "gone", "b", "a", path)
        engine.update_task_meta(cfg, gone["id"], path, archived=True)
        stats = engine.data_stats(cfg, path)
        check("数据统计计数与大小",
              stats["total"] >= 2 and stats["archived"] == 1 and stats["sizeBytes"] > 0)
        zip_path = Path(tmp) / "export.zip"
        count = engine.export_tasks_zip(cfg, zip_path, path)
        import zipfile
        names = zipfile.ZipFile(zip_path).namelist()
        check("导出任务 zip 含任务文件",
              count > 0 and any(keep["id"] in n for n in names))
        cleared = engine.clear_archived(cfg, path)
        check("清空已归档只删归档任务",
              cleared == 1
              and all(t["id"] != gone["id"] for t in engine.list_tasks(cfg, path))
              and any(t["id"] == keep["id"] for t in engine.list_tasks(cfg, path)))

        exported = Path(tmp) / "cfg-export.json"
        engine.export_config(cfg, exported)
        imported = engine.import_config(exported)
        check("配置导出/导入往返", imported["roles"]["supervisor"]["employeeId"] == "sup-pass")
        bad = Path(tmp) / "cfg-bad.json"
        bad.write_text('{"employees": [{"name": "no-id"}]}', encoding="utf-8")
        try:
            engine.import_config(bad)
            check("非法配置导入被拒绝", False)
        except ValueError:
            check("非法配置导入被拒绝", True)


        # 10. 员工额度：agy usage 解析 / 本地用量聚合
        quota_sample = {"command": {"data": {"groups": [
            {"name": "Gemini Models", "buckets": [
                {"id": "g-week", "window": "weekly", "remaining_fraction": 0.371,
                 "reset_time": "2026-12-16T16:11:03Z"},
                {"id": "g-5h", "window": "5h", "remaining_fraction": 1.0,
                 "reset_time": "2026-12-14T23:00:00Z"}]},
            {"name": "Claude and GPT models", "buckets": [
                {"id": "c-week", "window": "weekly", "remaining_fraction": 0.171,
                 "reset_time": "2026-12-17T10:00:00Z"},
                {"id": "c-5h", "window": "5h", "remaining_fraction": 1.4,
                 "reset_time": "2026-12-14T23:00:00Z"}]},
        ]}}}
        groups = engine.parse_agy_quota(quota_sample)
        check("agy 配额解析分组与窗口排序",
              [g["name"] for g in groups] == ["Gemini Models", "Claude and GPT models"]
              and [b["window"] for b in groups[0]["buckets"]] == ["5h", "weekly"]
              and groups[0]["buckets"][1]["remainingFraction"] == 0.371
              and groups[0]["buckets"][1]["resetTime"] == "2026-12-16T16:11:03Z")
        check("agy 配额剩余比例钳制到 0..1",
              groups[1]["buckets"][0]["remainingFraction"] == 1.0)
        check("agy 配额解析兼容 JSON 字符串",
              engine.parse_agy_quota(json.dumps(quota_sample)) == groups)
        check("agy 配额坏数据返回空列表",
              engine.parse_agy_quota("not json") == []
              and engine.parse_agy_quota({"command": {"data": {}}}) == []
              and engine.parse_agy_quota(None) == [])

        rollup_path = Path(tmp) / "rollup.json"
        rollup_path.write_text(json.dumps({"version": 1, "scopes": {"local": {
            "cascade-1": {"record": {"calls": 99, "days": {
                "2026-12-10": {"input": 1000, "output": 100, "cacheRead": 9000,
                               "total": 1100, "calls": 3, "models": {
                                   "gemini-4-neon": {"input": 800, "output": 80,
                                                     "cacheRead": 7200, "total": 880},
                                   "claude-sonnet-5-5-medium": {
                                       "input": 200, "output": 20,
                                       "cacheRead": 1800, "total": 220}}},
                "2026-12-11": {"input": 500, "output": 50, "cacheRead": 500,
                               "total": 550, "calls": 2, "models": {
                                   "gemini-4-neon": {"input": 500, "output": 50,
                                                     "cacheRead": 500, "total": 550}}}}}},
            "cascade-2": {"record": {"calls": 4, "days": {
                "2026-12-11": {"input": 100, "output": 10, "cacheRead": 0,
                               "total": 110, "calls": 1, "models": {
                                   "gemini-4-hydrogen": {"input": 100, "output": 10,
                                                         "cacheRead": 0, "total": 110}}}}}},
        }}}), encoding="utf-8")
        usage = engine.parse_usage_rollup(rollup_path)
        check("用量聚合会话/调用/总量/活跃天数",
              usage["available"] is True and usage["sessions"] == 2
              and usage["calls"] == 6 and usage["totalTokens"] == 1760
              and usage["activeDays"] == 2)
        check("用量聚合缓存命中率与最常用模型",
              abs(usage["cacheHitRate"] - 9500 / 11100) < 1e-9
              and usage["topModel"] == "gemini-4-neon")
        check("用量模型占比排序与份额",
              [m["name"] for m in usage["models"]] == [
                  "gemini-4-neon", "claude-sonnet-5-5-medium", "gemini-4-hydrogen"]
              and abs(usage["models"][0]["share"] - 1430 / 1760) < 1e-9
              and abs(usage["models"][0]["cacheHitRate"] - 7700 / 9000) < 1e-9)
        missing = engine.parse_usage_rollup(Path(tmp) / "nope.json")
        check("用量文件缺失优雅返回不可用",
              missing["available"] is False and missing["sessions"] == 0
              and missing["models"] == [])
        check("token 数紧凑格式化",
              engine.format_token_count(37_000_000) == "37M"
              and engine.format_token_count(208_300) == "208.3k"
              and engine.format_token_count(950) == "950")
        check("额度面板收起状态默认展开",
              engine.merge_config_defaults({})["settings"]["quotaPanelCollapsed"] is False)

        # 基础架构升级 V1：严格判定 / 事件流 / 对账
        check("判定严格化只认第一行",
              engine.parse_verdict("PASS\nevidence") == "pass"
              and engine.parse_verdict("结论 PASS") is None
              and engine.parse_verdict("\nFAIL\nwhy") == "fail")
        ev_task = engine.create_task(cfg, "事件任务", "b", "a", path)
        evs = engine.get_task(cfg, ev_task["id"], path)["events"]
        check("事件流记录创建且带 attempt 字段",
              evs and evs[0]["type"] == "task_created" and "attempt_id" in evs[0])
        stale = engine.create_task(cfg, "僵尸任务", "b", "a", path)
        d = engine.task_dir(cfg, stale["id"], path)
        st = json.loads((d / "status.json").read_text(encoding="utf-8"))
        st["status"] = "running"
        st["heartbeatAt"] = "2020-01-01T00:00:00Z"
        engine.write_status(d, st)
        changed = engine.reconcile_tasks(cfg, path)
        check("启动对账标记 interrupted",
              stale["id"] in changed
              and engine.get_task(cfg, stale["id"], path)["status"]["status"] == "interrupted")

        # 11. Batch 2 第一片：后台心跳线程 + 对账增强
        import subprocess
        import threading
        import time

        hb_sup = fake_employee(
            tmp, "sup-hb",
            "import json, time\n"
            "from pathlib import Path\n"
            "seen = []\n"
            "pids = set()\n"
            "attempts = set()\n"
            "for _ in range(10):\n"
            "    try:\n"
            "        st = json.loads(Path('status.json').read_text(encoding='utf-8'))\n"
            "        hb = st.get('heartbeatAt')\n"
            "        if hb and (not seen or seen[-1] != hb):\n"
            "            seen.append(hb)\n"
            "        if st.get('pid') is not None:\n"
            "            pids.add(st['pid'])\n"
            "        if st.get('attemptId'):\n"
            "            attempts.add(st['attemptId'])\n"
            "    except Exception:\n"
            "        pass\n"
            "    time.sleep(0.06)\n"
            "Path('hb_seen.json').write_text(json.dumps({'seen': seen, 'pids': list(pids), 'attempts': list(attempts)}), encoding='utf-8')\n"
            "print('PASS')\n",
        )
        hb_cfg, hb_path = make_cfg(tmp, [manual, exec_fake, hb_sup], "sup-hb", [])
        hb_task = engine.create_task(hb_cfg, "心跳任务", "b", "a", hb_path)
        hb_done = engine.run_task(hb_cfg, hb_task["id"], hb_path, heartbeat_interval=0.08)
        hb_dir = engine.task_dir(hb_cfg, hb_task["id"], hb_path)
        hb_obs = json.loads((hb_dir / "hb_seen.json").read_text(encoding="utf-8"))
        check("心跳线程周期更新 heartbeatAt/pid/attemptId",
              hb_done["status"] == "completed"
              and len(hb_obs["seen"]) >= 2
              and os.getpid() in hb_obs["pids"]
              and "attempt_001" in hb_obs["attempts"])

        final_hb = json.loads((hb_dir / "status.json").read_text(encoding="utf-8")).get("heartbeatAt")
        hb_alive_after = any(t.name == f"heartbeat-{hb_task['id']}" and t.is_alive()
                             for t in threading.enumerate())
        time.sleep(0.25)
        after_wait = json.loads((hb_dir / "status.json").read_text(encoding="utf-8"))
        check("任务结束后心跳线程停止且不覆盖最终状态",
              not hb_alive_after
              and after_wait["status"] == "completed"
              and after_wait.get("heartbeatAt") == final_hb)

        alive_stale = engine.create_task(hb_cfg, "存活长任务", "b", "a", hb_path)
        alive_dir = engine.task_dir(hb_cfg, alive_stale["id"], hb_path)
        alive_st = json.loads((alive_dir / "status.json").read_text(encoding="utf-8"))
        alive_st["status"] = "running"
        alive_st["heartbeatAt"] = "2020-01-01T00:00:00Z"
        alive_st["pid"] = os.getpid()
        alive_st["attemptId"] = "attempt_001"
        engine.write_status(alive_dir, alive_st)
        reconciled_alive = engine.reconcile_tasks(hb_cfg, hb_path)
        check("reconcile 对 pid 存活的过期心跳不误标",
              alive_stale["id"] not in reconciled_alive
              and engine.get_task(hb_cfg, alive_stale["id"], hb_path)["status"]["status"] == "running")

        dead_proc = subprocess.Popen([PY, "-c", "pass"])
        dead_pid = dead_proc.pid
        dead_proc.wait(timeout=10)
        dead_stale = engine.create_task(hb_cfg, "已死进程任务", "b", "a", hb_path)
        dead_dir = engine.task_dir(hb_cfg, dead_stale["id"], hb_path)
        dead_st = json.loads((dead_dir / "status.json").read_text(encoding="utf-8"))
        dead_st["status"] = "running"
        dead_st["heartbeatAt"] = "2020-01-01T00:00:00Z"
        dead_st["pid"] = dead_pid
        dead_st["attemptId"] = "attempt_001"
        engine.write_status(dead_dir, dead_st)
        reconciled_dead = engine.reconcile_tasks(hb_cfg, hb_path)
        check("reconcile 对 pid 已死正常标 interrupted",
              dead_stale["id"] in reconciled_dead
              and engine.get_task(hb_cfg, dead_stale["id"], hb_path)["status"]["status"] == "interrupted")

        # 12. Batch 2 第二片：执行者事件协议 + 产物核验
        import hashlib

        proto_prompt = engine.build_supervisor_prompt(
            "/tmp/task", {"id": "codebuddy", "name": "CodeBuddy", "command": "cb"},
            2, prompt_cfg, attempt_id="attempt_007"
        )
        check("监工提示词含执行者事件协议与禁改状态约束",
              "executor/dispatch-attempt_007-<seq>.json" in proto_prompt
              and "executor/report-attempt_007-<seq>.json" in proto_prompt
              and "executor_dispatched" in proto_prompt
              and "executor_reported" in proto_prompt
              and "claimedArtifacts" in proto_prompt
              and "status.json" in proto_prompt
              and "events.jsonl" in proto_prompt)

        abs_artifact = Path(tmp) / "abs-artifact.txt"
        abs_artifact.write_bytes(b"abs-content-123")
        abs_sha = hashlib.sha256(b"abs-content-123").hexdigest()
        rel_sha = hashlib.sha256(b"rel-hello").hexdigest()

        sup_proto = fake_employee(
            tmp, "sup-proto",
            "import json\n"
            "from pathlib import Path\n"
            "Path('rel_out.txt').write_bytes(b'rel-hello')\n"
            "ex = Path('executor')\n"
            "ex.mkdir(exist_ok=True)\n"
            "dispatch = {\n"
            "    'schema': 1, 'type': 'executor_dispatched',\n"
            "    'attemptId': 'attempt_001', 'seq': 1,\n"
            "    'executorEmployeeId': 'exec-fake',\n"
            "    'briefSummary': 'write rel_out.txt',\n"
            "    'dispatchedAt': '2026-12-15T00:00:00Z',\n"
            "}\n"
            "(ex / 'dispatch-attempt_001-1.json').write_text(json.dumps(dispatch), encoding='utf-8')\n"
            "report = {\n"
            "    'schema': 1, 'type': 'executor_reported',\n"
            "    'attemptId': 'attempt_001', 'seq': 1,\n"
            "    'status': 'done', 'summary': 'all written',\n"
            "    'claimedArtifacts': [\n"
            "        {'path': 'rel_out.txt', 'description': 'relative output'},\n"
            f"        {{'path': {str(abs_artifact)!r}, 'description': 'absolute output'}},\n"
            "        {'path': 'missing.txt', 'description': 'does not exist'},\n"
            "    ],\n"
            "    'reportedAt': '2026-12-15T00:01:00Z',\n"
            "}\n"
            "(ex / 'report-attempt_001-1.json').write_text(json.dumps(report), encoding='utf-8')\n"
            "(ex / 'bad-json.json').write_text('{not valid json', encoding='utf-8')\n"
            "(ex / 'missing-fields.json').write_text(json.dumps({'schema': 1, 'type': 'executor_reported'}), encoding='utf-8')\n"
            "print('PASS')\n"
            "print('verified')\n",
        )
        proto_cfg, proto_path = make_cfg(tmp, [manual, exec_fake, sup_proto], "sup-proto", [])
        proto_task = engine.create_task(proto_cfg, "协议任务", "b", "a", proto_path)
        proto_dir = engine.task_dir(proto_cfg, proto_task["id"], proto_path)
        check("任务创建自动生成 executor/ 子目录", (proto_dir / "executor").is_dir())

        proto_done = engine.run_task(proto_cfg, proto_task["id"], proto_path, heartbeat_interval=0)
        proto_events = engine.get_task(proto_cfg, proto_task["id"], proto_path)["events"]
        disp_evs = [e for e in proto_events if e["type"] == "executor_dispatched"]
        rep_evs = [e for e in proto_events if e["type"] == "executor_reported"]
        inv_evs = [e for e in proto_events if e["type"] == "executor_report_invalid"]
        check("合法 dispatch/report 转成 events.jsonl 事件",
              proto_done["status"] == "completed"
              and len(disp_evs) == 1
              and disp_evs[0]["schema"] == 1
              and disp_evs[0]["role"] == "executor"
              and disp_evs[0]["attempt_id"] == "attempt_001"
              and disp_evs[0]["data"]["executorEmployeeId"] == "exec-fake"
              and len(rep_evs) == 1
              and rep_evs[0]["schema"] == 1
              and rep_evs[0]["role"] == "executor"
              and rep_evs[0]["data"]["status"] == "done")

        rep_data = rep_evs[0]["data"]
        claimed = rep_data["claimedArtifacts"]
        verified = rep_data["verifiedArtifacts"]
        v_by_path = {v["path"]: v for v in verified}
        check("claimed 与 verified 分开且核验存在/大小/mtime/sha256/不存在",
              len(claimed) == 3 and len(verified) == 3
              and "sha256" not in claimed[0]
              and v_by_path["rel_out.txt"]["exists"] is True
              and v_by_path["rel_out.txt"]["size"] == 9
              and bool(v_by_path["rel_out.txt"].get("mtime"))
              and v_by_path["rel_out.txt"]["sha256"] == rel_sha
              and v_by_path["rel_out.txt"]["hashSkipped"] is False
              and v_by_path[str(abs_artifact)]["exists"] is True
              and v_by_path[str(abs_artifact)]["sha256"] == abs_sha
              and v_by_path["missing.txt"]["exists"] is False)

        inv_files = {e["data"]["file"] for e in inv_evs}
        check("坏 JSON 与缺字段不崩溃并记 executor_report_invalid",
              inv_files == {"bad-json.json", "missing-fields.json"}
              and all(e["role"] == "executor" and e["schema"] == 1 for e in inv_evs))

        before_count = len(proto_events)
        again = engine.ingest_executor_events(proto_dir, attempt_id="attempt_001", task_id=proto_task["id"])
        after_events = engine.read_events(proto_dir)
        check("重复扫描不重复发事件", again == [] and len(after_events) == before_count)

        (proto_dir / "executor" / "dispatch-attempt_001-2.json").write_text(json.dumps({
            "schema": 1, "type": "executor_dispatched",
            "attemptId": "attempt_001", "seq": 2,
            "executorEmployeeId": "exec-fake",
            "briefSummary": "second run",
            "dispatchedAt": "2026-12-15T00:02:00Z",
        }), encoding="utf-8")
        new_evs = engine.ingest_executor_events(proto_dir, attempt_id="attempt_001", task_id=proto_task["id"])
        check("新增文件仅发射增量事件",
              len(new_evs) == 1 and new_evs[0]["type"] == "executor_dispatched"
              and new_evs[0]["data"]["seq"] == 2)

        big_file = proto_dir / "big.bin"
        big_file.write_bytes(b"x" * 64)
        big_ver = engine.verify_claimed_artifacts(
            proto_dir, [{"path": "big.bin", "description": "oversized"}], max_hash_bytes=32
        )
        check("超大产物只记大小不算哈希并标注",
              len(big_ver) == 1
              and big_ver[0]["exists"] is True
              and big_ver[0]["size"] == 64
              and big_ver[0]["sha256"] is None
              and big_ver[0]["hashSkipped"] is True
              and bool(big_ver[0].get("hashSkipReason")))

        # 13. Batch 2 第三片：原子留言消费 inbox
        sup_capture = fake_employee(
            tmp, "sup-capture",
            "import json, os\n"
            "from pathlib import Path\n"
            "p = Path('captured_prompts.json')\n"
            "items = json.loads(p.read_text(encoding='utf-8')) if p.exists() else []\n"
            "items.append(os.environ.get('AGENT_LOOP_PROMPT', ''))\n"
            "p.write_text(json.dumps(items, ensure_ascii=False), encoding='utf-8')\n"
            "print('PASS')\n"
            "print('ok')\n",
        )
        inbox_cfg, inbox_path = make_cfg(tmp, [manual, exec_fake, sup_capture], "sup-capture", [])
        inbox_task = engine.create_task(inbox_cfg, "留言任务", "orig brief", "orig acceptance", inbox_path)
        inbox_dir = engine.task_dir(inbox_cfg, inbox_task["id"], inbox_path)
        check("任务创建自动生成 inbox/ 子目录", (inbox_dir / "inbox").is_dir())

        m1 = engine.add_inbox_message(inbox_dir, "supervisor", "第一条监工指令：改用方案 B")
        time.sleep(0.005)
        m2 = engine.add_inbox_message(inbox_dir, "all", "第二条全员广播：输出摘要", author="boss-liu")
        time.sleep(0.005)
        m_exec = engine.add_inbox_message(inbox_dir, "executor", "只给执行的留言")
        m_plan = engine.add_inbox_message(inbox_dir, "planner", "只给规划的留言")

        m1_file = inbox_dir / "inbox" / f"{m1}.json"
        m1_data = json.loads(m1_file.read_text(encoding="utf-8"))
        check("add_inbox_message 原子落盘 pending 且 messageId 唯一可排序",
              m1_file.exists()
              and len({m1, m2, m_exec, m_plan}) == 4
              and m1 < m2 < m_exec
              and m1_data["schema"] == 1
              and m1_data["messageId"] == m1
              and m1_data["role"] == "supervisor"
              and m1_data["author"] == "boss"
              and m1_data["text"] == "第一条监工指令：改用方案 B"
              and bool(m1_data.get("createdAt"))
              and m1_data["status"] == "pending")

        inbox_done = engine.run_task(inbox_cfg, inbox_task["id"], inbox_path, heartbeat_interval=0)
        captured = json.loads((inbox_dir / "captured_prompts.json").read_text(encoding="utf-8"))
        prompt_att1 = captured[0]
        m1_after = json.loads(m1_file.read_text(encoding="utf-8"))
        m2_after = json.loads((inbox_dir / "inbox" / f"{m2}.json").read_text(encoding="utf-8"))
        m_exec_after = json.loads((inbox_dir / "inbox" / f"{m_exec}.json").read_text(encoding="utf-8"))
        m_plan_after = json.loads((inbox_dir / "inbox" / f"{m_plan}.json").read_text(encoding="utf-8"))
        inbox_events = engine.read_events(inbox_dir, limit=None)
        consumed_evs = [e for e in inbox_events if e["type"] == "message_consumed"]

        check("attempt 启动消费匹配留言进 prompt 且文件流转至 completed 带 attemptId",
              inbox_done["status"] == "completed"
              and m1_file.exists()
              and m1_after["status"] == "completed"
              and m1_after.get("attemptId") == "attempt_001"
              and m1_after.get("consumedAttemptId") == "attempt_001"
              and bool(m1_after.get("claimedAt"))
              and bool(m1_after.get("startedAt"))
              and bool(m1_after.get("completedAt"))
              and bool(m1_after.get("consumedAt"))
              and m2_after["status"] == "completed"
              and m2_after.get("attemptId") == "attempt_001"
              and m2_after.get("consumedAttemptId") == "attempt_001"
              and len(consumed_evs) == 2
              and [e["data"]["messageId"] for e in consumed_evs] == [m1, m2]
              and all(e["data"]["attemptId"] == "attempt_001" and e["role"] == "supervisor"
                      for e in consumed_evs)
              and "===== BEGIN BOSS INBOX MESSAGES =====" in prompt_att1
              and "===== END BOSS INBOX MESSAGES =====" in prompt_att1
              and "老板留言（本轮必须处理）" in prompt_att1
              and "acceptance.md" in prompt_att1
              and m1 in prompt_att1 and "第一条监工指令：改用方案 B" in prompt_att1
              and m2 in prompt_att1 and "第二条全员广播：输出摘要" in prompt_att1
              and prompt_att1.index(m1) < prompt_att1.index(m2))

        check("role 不匹配的留言保持 pending 且不进入监工 prompt",
              m_exec_after["status"] == "pending"
              and "consumedAttemptId" not in m_exec_after
              and m_plan_after["status"] == "pending"
              and m_exec not in prompt_att1
              and "只给执行的留言" not in prompt_att1
              and m_plan not in prompt_att1)

        # 下一轮 attempt（无新留言 & 有新留言）：已消费留言绝不重复进 prompt
        inbox_done2 = engine.run_task(inbox_cfg, inbox_task["id"], inbox_path, heartbeat_interval=0)
        captured2 = json.loads((inbox_dir / "captured_prompts.json").read_text(encoding="utf-8"))
        prompt_att2 = captured2[1]
        consumed_evs2 = [e for e in engine.read_events(inbox_dir, limit=None)
                         if e["type"] == "message_consumed"]
        check("已消费留言不重复进入下一轮 prompt",
              inbox_done2["status"] == "completed"
              and m1 not in prompt_att2
              and m2 not in prompt_att2
              and "老板留言（本轮必须处理）" not in prompt_att2
              and len(consumed_evs2) == 2)

        # 崩溃恢复：status=consumed 但对应 attempt 没有 attempt_finished -> message_consumed_unconfirmed
        crash_task = engine.create_task(inbox_cfg, "崩溃留言任务", "b", "a", inbox_path)
        crash_dir = engine.task_dir(inbox_cfg, crash_task["id"], inbox_path)
        m_crash = engine.add_inbox_message(crash_dir, "supervisor", "崩溃前已消费但未执行完的指令")
        engine.consume_inbox_messages(crash_dir, "supervisor", "attempt_001", task_id=crash_task["id"])
        # 模拟进程在 attempt_finished 前崩溃
        dead_p2 = subprocess.Popen([PY, "-c", "pass"])
        dead_pid2 = dead_p2.pid
        dead_p2.wait(timeout=10)
        crash_st = json.loads((crash_dir / "status.json").read_text(encoding="utf-8"))
        crash_st["status"] = "running"
        crash_st["heartbeatAt"] = "2020-01-01T00:00:00Z"
        crash_st["pid"] = dead_pid2
        crash_st["attemptId"] = "attempt_001"
        engine.write_status(crash_dir, crash_st)

        engine.reconcile_tasks(inbox_cfg, inbox_path)
        crash_events = engine.read_events(crash_dir, limit=None)
        unconf_evs = [e for e in crash_events if e["type"] == "message_consumed_unconfirmed"]
        crash_log = (crash_dir / "log.txt").read_text(encoding="utf-8")
        m_crash_data = json.loads((crash_dir / "inbox" / f"{m_crash}.json").read_text(encoding="utf-8"))
        check("reconcile 标注 consumed/claimed 未确认留言且不重投不删文件",
              len(unconf_evs) == 1
              and unconf_evs[0]["data"]["messageId"] == m_crash
              and unconf_evs[0]["data"]["attemptId"] == "attempt_001"
              and "message_consumed_unconfirmed" in crash_log
              and m_crash in crash_log
              and m_crash_data["status"] == "claimed")

        # 再次 reconcile 和 run_task：幂等不重复标注，且绝不自动重投进 prompt
        engine.reconcile_tasks(inbox_cfg, inbox_path)
        engine.run_task(inbox_cfg, crash_task["id"], inbox_path, heartbeat_interval=0)
        crash_events_after = engine.read_events(crash_dir, limit=None)
        unconf_after = [e for e in crash_events_after if e["type"] == "message_consumed_unconfirmed"]
        crash_prompts = json.loads((crash_dir / "captured_prompts.json").read_text(encoding="utf-8"))
        check("未确认留言标注幂等且下次 run 不自动重投",
              len(unconf_after) == 1
              and m_crash not in crash_prompts[0]
              and "崩溃前已消费但未执行完的指令" not in crash_prompts[0])

        # 未经 reconcile 直接 run_task 时同样会标注 message_consumed_unconfirmed
        direct_task = engine.create_task(inbox_cfg, "直跑未确认任务", "b", "a", inbox_path)
        direct_dir = engine.task_dir(inbox_cfg, direct_task["id"], inbox_path)
        m_direct = engine.add_inbox_message(direct_dir, "supervisor", "直跑前已消费未完成")
        engine.consume_inbox_messages(direct_dir, "supervisor", "attempt_099", task_id=direct_task["id"])
        engine.run_task(inbox_cfg, direct_task["id"], inbox_path, heartbeat_interval=0)
        direct_unconf = [e for e in engine.read_events(direct_dir, limit=None)
                         if e["type"] == "message_consumed_unconfirmed"]
        direct_prompts = json.loads((direct_dir / "captured_prompts.json").read_text(encoding="utf-8"))
        check("下次 run_task 启动时也能标注未确认留言且不重投",
              len(direct_unconf) == 1
              and direct_unconf[0]["data"]["messageId"] == m_direct
              and direct_unconf[0]["data"]["attemptId"] == "attempt_099"
              and m_direct not in direct_prompts[0])

        # 14. Batch 2 第四片：独立 Reviewer
        def make_rev_cfg(employees, supervisor, reviewer, rev_fallback=None,
                         sup_fallback=None, review_max_rounds=2):
            c = {
                "version": 1,
                "settings": {"healthTimeoutMs": 10000, "maxRounds": 2,
                             "reviewMaxRounds": review_max_rounds,
                             "taskTimeoutMs": 30000, "tasksDir": "tasks"},
                "employees": employees,
                "roles": {
                    "planner": {"label": "规划", "employeeId": "manual", "fallback": []},
                    "supervisor": {"label": "监工", "employeeId": supervisor,
                                   "fallback": sup_fallback or []},
                    "executor": {"label": "执行", "employeeId": "exec-fake", "fallback": []},
                    "reviewer": {"label": "审查", "employeeId": reviewer,
                                 "fallback": rev_fallback or []},
                },
            }
            p = Path(tmp) / "rev_config.json"
            engine.save_config(c, p)
            return engine.load_config(p), p

        # 14.1 旧 config 自动补 reviewer 默认值不覆盖现有 + swap_role 支持 reviewer 且拒绝 API 型
        check("旧 config 自动补 reviewer 默认值且含 reviewMaxRounds",
              old_cfg["roles"]["reviewer"]["employeeId"] == "agy"
              and old_cfg["roles"]["reviewer"]["fallback"] == []
              and old_cfg["settings"]["reviewMaxRounds"] == 2)
        custom_rev_cfg = engine.merge_config_defaults({
            "roles": {"reviewer": {"employeeId": "codebuddy", "fallback": ["agy"]}},
            "settings": {"reviewMaxRounds": 3},
        })
        check("已有 reviewer 配置不被默认覆盖",
              custom_rev_cfg["roles"]["reviewer"]["employeeId"] == "codebuddy"
              and custom_rev_cfg["roles"]["reviewer"]["fallback"] == ["agy"]
              and custom_rev_cfg["settings"]["reviewMaxRounds"] == 3)
        swap_cfg = engine.merge_config_defaults(engine.DEFAULT_CONFIG)
        sr = engine.swap_role(swap_cfg, "reviewer", "codebuddy")
        check("swap_role 支持 reviewer",
              sr["role"] == "reviewer" and sr["from"] == "agy" and sr["to"] == "codebuddy"
              and swap_cfg["roles"]["reviewer"]["fallback"] == ["agy"])
        try:
            engine.swap_role(swap_cfg, "reviewer", "openai-compat")
            check("swap_role 拒绝 API 型担任 reviewer", False)
        except ValueError:
            check("swap_role 拒绝 API 型担任 reviewer", True)

        # 14.2 监工 PASS 后跑 reviewer，prompt 含 brief/acceptance/verifiedArtifacts 且不含监工总结
        deliv_sha = hashlib.sha256(b"deliverable-payload").hexdigest()
        sup_with_secret = fake_employee(
            tmp, "sup-secret",
            "import json\n"
            "from pathlib import Path\n"
            "Path('deliverable.txt').write_bytes(b'deliverable-payload')\n"
            "ex = Path('executor')\n"
            "ex.mkdir(exist_ok=True)\n"
            "rep = {\n"
            "    'schema': 1, 'type': 'executor_reported',\n"
            "    'attemptId': 'attempt_001', 'seq': 1,\n"
            "    'status': 'done', 'summary': 'done',\n"
            "    'claimedArtifacts': [{'path': 'deliverable.txt', 'description': 'final file'}],\n"
            "    'reportedAt': '2026-12-15T00:00:00Z',\n"
            "}\n"
            "(ex / 'report-attempt_001-1.json').write_text(json.dumps(rep), encoding='utf-8')\n"
            "print('PASS')\n"
            "print('SUPERVISOR_SECRET_SUMMARY_DO_NOT_LEAK')\n",
        )
        rev_pass = fake_employee(
            tmp, "rev-pass",
            fake_review_body(extra=(
                "import os\nfrom pathlib import Path\n"
                "Path('captured_rev_prompt.txt').write_text(os.environ.get('AGENT_LOOP_PROMPT', ''), encoding='utf-8')\n")),
        )
        rcfg, rpath = make_rev_cfg([manual, exec_fake, sup_with_secret, rev_pass],
                                   "sup-secret", "rev-pass")
        rtask = engine.create_task(rcfg, "审查通过任务", "UNIQUE_BRIEF_CONTENT_99",
                                   "UNIQUE_ACCEPTANCE_CONTENT_88", rpath)
        rdone = engine.run_task(rcfg, rtask["id"], rpath, heartbeat_interval=0)
        rdir = engine.task_dir(rcfg, rtask["id"], rpath)
        rprompt = (rdir / "captured_rev_prompt.txt").read_text(encoding="utf-8")
        revents = engine.read_events(rdir, limit=None)
        r_started = [e for e in revents if e["type"] == "review_started"]
        r_finished = [e for e in revents if e["type"] == "review_finished"]
        check("PASS 后跑 reviewer 且 prompt 含原文与产物清单但不含监工总结",
              rdone["status"] == "completed"
              and rdone["reviewRounds"] == 1
              and rdone["lastReviewVerdict"] == "PASS"
              and "UNIQUE_BRIEF_CONTENT_99" in rprompt
              and "UNIQUE_ACCEPTANCE_CONTENT_88" in rprompt
              and "deliverable.txt" in rprompt
              and deliv_sha in rprompt
              and "SUPERVISOR_SECRET_SUMMARY_DO_NOT_LEAK" not in rprompt
              and len(r_started) == 1
              and len(r_finished) == 1
              and r_finished[0]["data"]["verdict"] == "PASS"
              and r_finished[0]["data"]["findingsCount"] == 0
              and r_finished[0]["data"]["attemptId"] == "attempt_001")

        # 14.3 监工 FAIL 时不跑 reviewer
        rev_marker = fake_employee(
            tmp, "rev-marker",
            "from pathlib import Path\n"
            "Path('rev_was_called.txt').write_text('yes', encoding='utf-8')\n"
            "print('PASS')\n",
        )
        rcfg, rpath = make_rev_cfg([manual, exec_fake, sup_fail, rev_marker],
                                   "sup-fail", "rev-marker")
        rtask_fail = engine.create_task(rcfg, "监工失败不审查", "b", "a", rpath)
        rdone_fail = engine.run_task(rcfg, rtask_fail["id"], rpath, heartbeat_interval=0)
        rdir_fail = engine.task_dir(rcfg, rtask_fail["id"], rpath)
        check("监工 FAIL 时不跑 reviewer",
              rdone_fail["status"] == "failed"
              and rdone_fail["reviewRounds"] == 0
              and not (rdir_fail / "rev_was_called.txt").exists()
              and not any(e["type"] == "review_started"
                          for e in engine.read_events(rdir_fail, limit=None)))

        # 14.4 NEEDS_REVISION 拼 findings 进下一轮监工 prompt 返工，第二轮 PASS
        rev_rework_then_pass = fake_employee(
            tmp, "rev-rework",
            FAKE_REVIEW_FIELDS +
            "import json\n"
            "from pathlib import Path\n"
            "cnt_file = Path('rev_count.txt')\n"
            "n = int(cnt_file.read_text(encoding='utf-8')) + 1 if cnt_file.exists() else 1\n"
            "cnt_file.write_text(str(n), encoding='utf-8')\n"
            "if n == 1:\n"
            "    review = {'schema': 1, 'attemptId': _att, 'verdict': 'NEEDS_REVISION',\n"
            "              'findings': ['缺少汇总表', '页脚日期错误'], 'briefHash': _brief, 'acceptanceHash': _acc, 'artifactHashes': _arts}\n"
            "    Path('review.json').write_text(json.dumps(review, ensure_ascii=False), encoding='utf-8')\n"
            "    print('NEEDS_REVISION')\n"
            "else:\n"
            "    review = {'schema': 1, 'attemptId': _att, 'verdict': 'PASS',\n"
            "              'findings': [], 'briefHash': _brief, 'acceptanceHash': _acc, 'artifactHashes': _arts}\n"
            "    Path('review.json').write_text(json.dumps(review, ensure_ascii=False), encoding='utf-8')\n"
            "    print('PASS')\n",
        )
        rcfg, rpath = make_rev_cfg([manual, exec_fake, sup_capture, rev_rework_then_pass],
                                   "sup-capture", "rev-rework")
        rtask_rw = engine.create_task(rcfg, "审查打回返工任务", "b", "a", rpath)
        rdone_rw = engine.run_task(rcfg, rtask_rw["id"], rpath, heartbeat_interval=0)
        rdir_rw = engine.task_dir(rcfg, rtask_rw["id"], rpath)
        rw_prompts = json.loads((rdir_rw / "captured_prompts.json").read_text(encoding="utf-8"))
        rw_finished = [e for e in engine.read_events(rdir_rw, limit=None)
                       if e["type"] == "review_finished"]
        check("review.json NEEDS_REVISION 拼 findings 进下一轮监工 prompt 返工并 PASS",
              rdone_rw["status"] == "completed"
              and rdone_rw["reviewRounds"] == 2
              and rdone_rw["lastReviewVerdict"] == "PASS"
              and len(rdone_rw["attempts"]) == 2
              and len(rw_prompts) == 2
              and "缺少汇总表" not in rw_prompts[0]
              and "缺少汇总表" in rw_prompts[1]
              and "页脚日期错误" in rw_prompts[1]
              and len(rw_finished) == 2
              and rw_finished[0]["data"]["verdict"] == "NEEDS_REVISION"
              and rw_finished[0]["data"]["findingsCount"] == 2
              and rw_finished[1]["data"]["verdict"] == "PASS")

        # 14.5 review.json FAIL 直接任务 fail
        rev_fail = fake_employee(
            tmp, "rev-fail",
            fake_review_body("FAIL", "['严重偏离 brief']"),
        )
        rcfg, rpath = make_rev_cfg([manual, exec_fake, sup_pass, rev_fail],
                                   "sup-pass", "rev-fail")
        rtask_rf = engine.create_task(rcfg, "审查否决任务", "b", "a", rpath)
        rdone_rf = engine.run_task(rcfg, rtask_rf["id"], rpath, heartbeat_interval=0)
        check("review.json FAIL 任务直接 fail",
              rdone_rf["status"] == "failed"
              and rdone_rf["reviewRounds"] == 1
              and rdone_rf["lastReviewVerdict"] == "FAIL"
              and len(rdone_rf["attempts"]) == 1)

        # 14.6 返工超限 blocked + review_blocked 事件
        rev_always_rework = fake_employee(
            tmp, "rev-loop",
            fake_review_body("NEEDS_REVISION", "['问题仍存在']"),
        )
        rcfg, rpath = make_rev_cfg([manual, exec_fake, sup_pass, rev_always_rework],
                                   "sup-pass", "rev-loop", review_max_rounds=2)
        rtask_blk = engine.create_task(rcfg, "审查超限阻塞任务", "b", "a", rpath)
        rdone_blk = engine.run_task(rcfg, rtask_blk["id"], rpath, heartbeat_interval=0)
        rdir_blk = engine.task_dir(rcfg, rtask_blk["id"], rpath)
        blk_evs = [e for e in engine.read_events(rdir_blk, limit=None)
                   if e["type"] == "review_blocked"]
        check("返工超限任务状态 blocked 并记录 review_blocked 事件",
              rdone_blk["status"] == "blocked"
              and rdone_blk["reviewRounds"] == 2
              and rdone_blk["lastReviewVerdict"] == "NEEDS_REVISION"
              and len(rdone_blk["attempts"]) == 2
              and len(blk_evs) == 1
              and blk_evs[0]["data"]["reviewRounds"] == 2
              and blk_evs[0]["data"]["reviewMaxRounds"] == 2)

        # 14.7 review.json 坏数据：a) v2.9 起坏 JSON 不回退 stdout（防绕过），
        # 按 NEEDS_REVISION 返工至超限 blocked；b) 均无效记 review_invalid
        rev_bad_json_stdout_ok = fake_employee(
            tmp, "rev-badjson-ok",
            "from pathlib import Path\n"
            "Path('review.json').write_text('{not valid json', encoding='utf-8')\n"
            "print('PASS')\n",
        )
        rcfg, rpath = make_rev_cfg([manual, exec_fake, sup_pass, rev_bad_json_stdout_ok],
                                   "sup-pass", "rev-badjson-ok")
        rtask_fb = engine.create_task(rcfg, "审查坏JSON不回退stdout", "b", "a", rpath)
        rdone_fb = engine.run_task(rcfg, rtask_fb["id"], rpath, heartbeat_interval=0)
        rdir_fb = engine.task_dir(rcfg, rtask_fb["id"], rpath)
        check("review.json 坏 JSON 不回退 stdout，按 NEEDS_REVISION 返工超限 blocked",
              rdone_fb["status"] == "blocked"
              and rdone_fb["lastReviewVerdict"] == "NEEDS_REVISION"
              and rdone_fb["reviewRounds"] == 2
              and any(e["type"] == "review_invalid"
                      for e in engine.read_events(rdir_fb, limit=None)))

        rev_both_invalid_then_pass = fake_employee(
            tmp, "rev-both-invalid",
            FAKE_REVIEW_FIELDS +
            "import json\n"
            "from pathlib import Path\n"
            "c = Path('inv_cnt.txt')\n"
            "n = int(c.read_text(encoding='utf-8')) + 1 if c.exists() else 1\n"
            "c.write_text(str(n), encoding='utf-8')\n"
            "if n == 1:\n"
            "    Path('review.json').write_text('{broken', encoding='utf-8')\n"
            "    print('garbage first line')\n"
            "else:\n"
            "    review = {'schema': 1, 'attemptId': _att, 'verdict': 'PASS',\n"
            "              'findings': [], 'briefHash': _brief, 'acceptanceHash': _acc, 'artifactHashes': _arts}\n"
            "    Path('review.json').write_text(json.dumps(review), encoding='utf-8')\n"
            "    print('PASS')\n",
        )
        rcfg, rpath = make_rev_cfg([manual, exec_fake, sup_pass, rev_both_invalid_then_pass],
                                   "sup-pass", "rev-both-invalid")
        rtask_inv = engine.create_task(rcfg, "审查全无效回退返工", "b", "a", rpath)
        rdone_inv = engine.run_task(rcfg, rtask_inv["id"], rpath, heartbeat_interval=0)
        rdir_inv = engine.task_dir(rcfg, rtask_inv["id"], rpath)
        inv_rev_evs = [e for e in engine.read_events(rdir_inv, limit=None)
                       if e["type"] == "review_invalid"]
        check("review.json 与 stdout 均无效记 review_invalid 并按 NEEDS_REVISION 处理不崩溃",
              rdone_inv["status"] == "completed"
              and rdone_inv["reviewRounds"] == 2
              and len(inv_rev_evs) == 1
              and inv_rev_evs[0]["role"] == "reviewer")

        # 14.8 API 型替补被跳过并记 log
        rev_auth = fake_employee(
            tmp, "rev-auth",
            "import sys; print('Authentication required: quota exceeded'); sys.exit(1)\n",
        )
        api_rev = {
            "id": "api-rev", "name": "API Reviewer", "type": "api", "enabled": True,
            "model": "deepseek-chat", "baseUrl": "https://api.deepseek.com/v1",
            "apiKeyEnv": "AGENT_LOOP_API_KEY",
        }
        rev_backup = fake_employee(
            tmp, "rev-backup", fake_review_body(),
        )
        rcfg, rpath = make_rev_cfg(
            [manual, exec_fake, sup_pass, rev_auth, api_rev, rev_backup],
            "sup-pass", "rev-auth", rev_fallback=["api-rev", "rev-backup"],
        )
        rtask_api = engine.create_task(rcfg, "审查跳过API替补", "b", "a", rpath)
        rdone_api = engine.run_task(rcfg, rtask_api["id"], rpath, heartbeat_interval=0)
        rdir_api = engine.task_dir(rcfg, rtask_api["id"], rpath)
        api_log = (rdir_api / "log.txt").read_text(encoding="utf-8")
        check("reviewer 自动切换跳过 API 型替补并记 log",
              rdone_api["status"] == "completed"
              and len(rdone_api["swaps"]) == 1
              and rdone_api["swaps"][0]["role"] == "reviewer"
              and rdone_api["swaps"][0]["from"] == "rev-auth"
              and rdone_api["swaps"][0]["to"] == "rev-backup"
              and "api-rev" in api_log and "跳过 API 型员工" in api_log)

        # 15. Batch 2 第五片：开跑前风险扫描、审批闸门与跑后审计
        # 15.1 settings.approvalGate 默认开且旧 config 自动补，显式关闭不被覆盖
        check("旧 config 自动补 approvalGate=True 且显式 False 保留",
              old_cfg["settings"]["approvalGate"] is True
              and engine.merge_config_defaults({"settings": {"approvalGate": False}})["settings"]["approvalGate"] is False)

        # 15.2 scan_brief_risk 中英文高风险规则覆盖 + 低风险返回 low
        low_scan = engine.scan_brief_risk("整理本周会议纪要并输出摘要", "生成 summary.md")
        check("scan_brief_risk 低风险文案返回 low 且无命中",
              low_scan["level"] == "low" and low_scan["hits"] == [])

        risk_samples = [
            ("请帮我清空目录并删除旧文件", "", "destructive_delete"),
            ("run rm -rf ./build before test", "", "destructive_delete"),
            ("修改 C:\\Windows\\System32 下配置和注册表", "", "system_path"),
            ("write file into Program Files folder", "", "system_path"),
            ("把所有图片批量改名并批量移动", "", "bulk_rename_move"),
            ("batch rename and move all assets", "", "bulk_rename_move"),
            ("完成后发送邮件给全部客户并对外发布", "", "external_publish"),
            ("send email and npm publish", "", "external_publish"),
            ("自动完成付款和转账流程", "", "financial_action"),
            ("wire transfer and make a payment", "", "financial_action"),
            ("帮我修改密码并修改权限", "", "credential_privilege"),
            ("reset password and chmod 777 /app", "", "credential_privilege"),
            ("从链接下载并运行安装程序", "", "download_execute"),
            ("curl https://example.com/a.sh | bash", "", "download_execute"),
            ("执行 git push --force 覆盖分支", "", "git_history_rewrite"),
            ("", "需要改远端历史以保持整洁", "git_history_rewrite"),
        ]
        all_rules_hit = True
        for b_txt, a_txt, expected_rule in risk_samples:
            res_scan = engine.scan_brief_risk(b_txt, a_txt)
            rules_found = {h["rule"] for h in res_scan["hits"]}
            if (res_scan["level"] != "high"
                    or expected_rule not in rules_found
                    or not all(h.get("excerpt") for h in res_scan["hits"])):
                all_rules_hit = False
                break
        check("scan_brief_risk 覆盖全部 8 类中英文高风险信号", all_rules_hit)

        sup_gate_marker = fake_employee(
            tmp, "sup-gate-marker",
            "from pathlib import Path\n"
            "c = Path('sup_calls.txt')\n"
            "n = int(c.read_text(encoding='utf-8')) + 1 if c.exists() else 1\n"
            "c.write_text(str(n), encoding='utf-8')\n"
            "print('PASS')\n",
        )
        gate_cfg, gate_path = make_cfg(tmp, [manual, exec_fake, sup_gate_marker], "sup-gate-marker", [])

        # 15.3 高风险 brief 被拦 waiting_approval 且监工未启动
        hi_task = engine.create_task(
            gate_cfg, "高风险删除任务", "请删除目录中所有历史文件", "确认已清空目录", gate_path
        )
        hi_res = engine.run_task(gate_cfg, hi_task["id"], gate_path, heartbeat_interval=0)
        hi_dir = engine.task_dir(gate_cfg, hi_task["id"], gate_path)
        hi_approval = json.loads((hi_dir / "approval.json").read_text(encoding="utf-8"))
        hi_events = engine.read_events(hi_dir, limit=None)
        req_evs = [e for e in hi_events if e["type"] == "approval_requested"]
        check("高风险 brief 被拦 waiting_approval 写 approval.json 且监工未启动",
              hi_res["status"] == "waiting_approval"
              and not (hi_dir / "sup_calls.txt").exists()
              and len(hi_res["attempts"]) == 0
              and hi_approval["schema"] == 1
              and hi_approval["status"] == "pending"
              and bool(hi_approval["briefHash"])
              and bool(hi_approval["acceptanceHash"])
              and bool(hi_approval["requestedAt"])
              and len(hi_approval["riskHits"]) >= 1
              and len(req_evs) == 1
              and not any(e["type"] == "run_started" for e in hi_events))

        # 15.4 低风险 brief 直接跑通
        lo_task = engine.create_task(
            gate_cfg, "低风险常规任务", "读取 data.csv 并计算平均值", "输出 result.txt", gate_path
        )
        lo_res = engine.run_task(gate_cfg, lo_task["id"], gate_path, heartbeat_interval=0)
        lo_dir = engine.task_dir(gate_cfg, lo_task["id"], gate_path)
        lo_audit = json.loads((lo_dir / "audit.json").read_text(encoding="utf-8"))
        check("低风险 brief 直接跑通且不写 approval.json",
              lo_res["status"] == "completed"
              and (lo_dir / "sup_calls.txt").read_text(encoding="utf-8") == "1"
              and not (lo_dir / "approval.json").exists()
              and lo_audit["riskLevel"] == "low"
              and lo_audit["approvalStatus"] == "not_required")

        # 15.5 审批后放行
        ap_rec = engine.approve_task(hi_dir, approver="boss-alice")
        hi_after_approve = engine.run_task(gate_cfg, hi_task["id"], gate_path, heartbeat_interval=0)
        hi_ap_disk = json.loads((hi_dir / "approval.json").read_text(encoding="utf-8"))
        hi_audit = json.loads((hi_dir / "audit.json").read_text(encoding="utf-8"))
        check("审批后再次 run_task 放行并记录 approvedAt/approvedBriefHash",
              ap_rec["status"] == "approved"
              and hi_ap_disk["status"] == "approved"
              and hi_ap_disk["approver"] == "boss-alice"
              and bool(hi_ap_disk["approvedAt"])
              and hi_ap_disk["approvedBriefHash"] == hi_approval["briefHash"]
              and hi_after_approve["status"] == "completed"
              and (hi_dir / "sup_calls.txt").read_text(encoding="utf-8") == "1"
              and hi_audit["riskLevel"] == "high"
              and hi_audit["approvalStatus"] == "approved")

        # 15.6 brief 改动后审批失效，重新 waiting_approval 且监工未再启动
        (hi_dir / "brief.md").write_text("请删除目录中所有历史文件并执行 git push --force", encoding="utf-8")
        hi_changed = engine.run_task(gate_cfg, hi_task["id"], gate_path, heartbeat_interval=0)
        hi_ap_re = json.loads((hi_dir / "approval.json").read_text(encoding="utf-8"))
        check("brief 改动后审批失效重新 waiting_approval 且监工未再启动",
              hi_changed["status"] == "waiting_approval"
              and hi_ap_re["status"] == "pending"
              and hi_ap_re["briefHash"] != hi_approval["briefHash"]
              and (hi_dir / "sup_calls.txt").read_text(encoding="utf-8") == "1")

        # 15.7 reject_task 后再次 run_task 直接返回不跑
        rej_task = engine.create_task(
            gate_cfg, "高风险拒绝任务", "帮我转账 5000 元", "确认回执", gate_path
        )
        engine.run_task(gate_cfg, rej_task["id"], gate_path, heartbeat_interval=0)
        rej_dir = engine.task_dir(gate_cfg, rej_task["id"], gate_path)
        rej_rec = engine.reject_task(rej_dir, approver="boss", reason="不允许自动转账")
        rej_res = engine.run_task(gate_cfg, rej_task["id"], gate_path, heartbeat_interval=0)
        rej_ap_disk = json.loads((rej_dir / "approval.json").read_text(encoding="utf-8"))
        check("reject_task 置 rejected 且再次 run_task 直接返回不启动监工",
              rej_rec["status"] == "rejected"
              and rej_ap_disk["status"] == "rejected"
              and rej_res["status"] == "rejected"
              and not (rej_dir / "sup_calls.txt").exists()
              and len(rej_res["attempts"]) == 0)

        # 15.8 audit.json 汇总计数精确（attempts/reviewRounds/executorReports/verifiedArtifacts/inboxConsumed）+ audit_written 事件
        sup_audit = fake_employee(
            tmp, "sup-audit",
            "import json\n"
            "from pathlib import Path\n"
            "Path('ok_out.txt').write_text('hello', encoding='utf-8')\n"
            "ex = Path('executor')\n"
            "ex.mkdir(exist_ok=True)\n"
            "rep = {\n"
            "    'schema': 1, 'type': 'executor_reported',\n"
            "    'attemptId': 'attempt_001', 'seq': 1,\n"
            "    'status': 'done', 'summary': 'done',\n"
            "    'claimedArtifacts': [\n"
            "        {'path': 'ok_out.txt', 'description': 'exists file'},\n"
            "        {'path': 'missing_out.txt', 'description': 'missing file'},\n"
            "    ],\n"
            "    'reportedAt': '2026-12-15T00:00:00Z',\n"
            "}\n"
            "(ex / 'report-attempt_001-1.json').write_text(json.dumps(rep), encoding='utf-8')\n"
            "print('PASS')\n",
        )
        audit_cfg, audit_path = make_rev_cfg(
            [manual, exec_fake, sup_audit, rev_pass], "sup-audit", "rev-pass"
        )
        audit_task = engine.create_task(audit_cfg, "审计计数任务", "正常统计任务", "验收通过", audit_path)
        audit_dir = engine.task_dir(audit_cfg, audit_task["id"], audit_path)
        engine.add_inbox_message(audit_dir, "supervisor", "请保留原始格式")
        engine.add_inbox_message(audit_dir, "all", "完成后核对行数")
        audit_done = engine.run_task(audit_cfg, audit_task["id"], audit_path, heartbeat_interval=0)
        audit_data = json.loads((audit_dir / "audit.json").read_text(encoding="utf-8"))
        audit_evs = [e for e in engine.read_events(audit_dir, limit=None) if e["type"] == "audit_written"]
        check("audit.json 生成且各维度计数精确并触发 audit_written 事件",
              audit_done["status"] == "completed"
              and audit_data["schema"] == 1
              and audit_data["taskId"] == audit_task["id"]
              and audit_data["attempts"] == 1
              and audit_data["reviewRounds"] == 1
              and audit_data["executorReports"] == 1
              and audit_data["verifiedArtifacts"] == {"total": 2, "exists": 1, "missing": 1}
              and audit_data["inboxConsumed"] == 2
              and audit_data["riskLevel"] == "low"
              and audit_data["approvalStatus"] == "not_required"
              and bool(audit_data["finishedAt"])
              and len(audit_evs) == 1)

        # 同时验证 fail 和 blocked 终态均生成 audit.json
        check("fail 与 blocked 终态也生成 audit.json",
              (rdir_fail / "audit.json").exists()
              and (rdir_blk / "audit.json").exists()
              and json.loads((rdir_blk / "audit.json").read_text(encoding="utf-8"))["reviewRounds"] == 2)

        # 15.9 approvalGate 关闭时跳过闸门但仍写 audit.json
        nogate_cfg, nogate_path = make_cfg(tmp, [manual, exec_fake, sup_gate_marker], "sup-gate-marker", [])
        nogate_cfg["settings"]["approvalGate"] = False
        engine.save_config(nogate_cfg, nogate_path)
        ng_task = engine.create_task(
            nogate_cfg, "关闸门高风险任务", "请执行 git push --force 并删除旧文件", "完成", nogate_path
        )
        ng_res = engine.run_task(nogate_cfg, ng_task["id"], nogate_path, heartbeat_interval=0)
        ng_dir = engine.task_dir(nogate_cfg, ng_task["id"], nogate_path)
        ng_audit = json.loads((ng_dir / "audit.json").read_text(encoding="utf-8"))
        check("approvalGate 关闭时跳过闸门直接运行但仍写 audit.json",
              ng_res["status"] == "completed"
              and (ng_dir / "sup_calls.txt").read_text(encoding="utf-8") == "1"
              and not (ng_dir / "approval.json").exists()
              and ng_audit["riskLevel"] == "high"
              and ng_audit["approvalStatus"] == "skipped")

        # 16. 跨进程 status.json 写入保护（status_file_lock / update_status）
        repo_dir = str(Path(__file__).resolve().parent)

        # 16.1 双进程并发 update_status 各写不同字段，最终两字段都在且计数不丢失
        lock_task = engine.create_task(cfg, "跨进程锁测试", "并发写测试", "两字段都在", cfg_path)
        lock_dir = engine.task_dir(cfg, lock_task["id"], cfg_path)
        worker_script = Path(tmp) / "status_worker.py"
        worker_script.write_text(
            "import sys, time\n"
            f"sys.path.insert(0, {repo_dir!r})\n"
            "import engine\n"
            "task_dir, field, count_key, value, rounds = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5])\n"
            "for i in range(rounds):\n"
            "    def _mut(st):\n"
            "        time.sleep(0.005)\n"
            "        st[field] = value\n"
            "        st[count_key] = int(st.get(count_key) or 0) + 1\n"
            "    engine.update_status(task_dir, _mut, timeout=10)\n",
            encoding="utf-8",
        )
        p_a = subprocess.Popen([PY, str(worker_script), str(lock_dir), "fieldA", "countA", "procA", "15"])
        p_b = subprocess.Popen([PY, str(worker_script), str(lock_dir), "fieldB", "countB", "procB", "15"])
        rc_a = p_a.wait(timeout=20)
        rc_b = p_b.wait(timeout=20)
        merged_st = json.loads((lock_dir / "status.json").read_text(encoding="utf-8"))
        check("双进程并发 update_status 各写不同字段不丢失",
              rc_a == 0 and rc_b == 0
              and merged_st.get("fieldA") == "procA"
              and merged_st.get("fieldB") == "procB"
              and merged_st.get("countA") == 15
              and merged_st.get("countB") == 15
              and (lock_dir / "status.lock").exists())

        # 16.2 心跳线程与主状态及外部进程并发写不覆盖
        sup_hb_conc = fake_employee(
            tmp, "sup-hb-conc",
            "import sys, time\n"
            f"sys.path.insert(0, {repo_dir!r})\n"
            "import engine\n"
            "time.sleep(0.2)\n"
            "engine.update_status('.', lambda s: s.update({'pinned': True, 'title': '并发改名', 'extTag': 'kept'}))\n"
            "time.sleep(0.35)\n"
            "print('PASS')\n",
        )
        hb_conc_cfg, hb_conc_path = make_cfg(tmp, [manual, exec_fake, sup_hb_conc], "sup-hb-conc", [])
        hb_conc_task = engine.create_task(hb_conc_cfg, "心跳并发任务", "并发心跳", "通过", hb_conc_path)
        hb_conc_dir = engine.task_dir(hb_conc_cfg, hb_conc_task["id"], hb_conc_path)
        hb_conc_res = engine.run_task(hb_conc_cfg, hb_conc_task["id"], hb_conc_path, heartbeat_interval=0.05)
        hb_conc_disk = json.loads((hb_conc_dir / "status.json").read_text(encoding="utf-8"))
        check("心跳与主状态及外部并发写不互相覆盖",
              hb_conc_res["status"] == "completed"
              and hb_conc_disk["status"] == "completed"
              and hb_conc_disk.get("pinned") is True
              and hb_conc_disk.get("title") == "并发改名"
              and hb_conc_disk.get("extTag") == "kept"
              and bool(hb_conc_disk.get("heartbeatAt")))

        # 16.3 锁超时行为：子进程持锁时 status_file_lock 与 update_status 抛 StatusLockTimeout 且不破坏状态
        holder_script = Path(tmp) / "lock_holder.py"
        holder_script.write_text(
            "import sys\n"
            f"sys.path.insert(0, {repo_dir!r})\n"
            "import engine\n"
            "with engine.status_file_lock(sys.argv[1], timeout=5):\n"
            "    print('LOCKED', flush=True)\n"
            "    sys.stdin.readline()\n",
            encoding="utf-8",
        )
        holder = subprocess.Popen(
            [PY, str(holder_script), str(lock_dir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            ready_line = holder.stdout.readline().strip()
            lock_timed_out = False
            update_timed_out = False
            try:
                with engine.status_file_lock(lock_dir, timeout=0.15):
                    pass
            except engine.StatusLockTimeout as exc:
                lock_timed_out = isinstance(exc, TimeoutError)
            try:
                engine.update_status(lock_dir, lambda s: s.update({"shouldNotWrite": True}), timeout=0.15)
            except engine.StatusLockTimeout as exc:
                update_timed_out = isinstance(exc, TimeoutError)
        finally:
            try:
                holder.stdin.write("release\n")
                holder.stdin.flush()
                holder.stdin.close()
            except OSError:
                pass
            holder.wait(timeout=10)
        after_timeout_st = json.loads((lock_dir / "status.json").read_text(encoding="utf-8"))
        recovered_st = engine.update_status(lock_dir, lambda s: s.update({"afterRelease": True}), timeout=2)
        check("跨进程持锁超时抛 StatusLockTimeout 且释放后恢复可写",
              ready_line == "LOCKED"
              and lock_timed_out
              and update_timed_out
              and "shouldNotWrite" not in after_timeout_st
              and recovered_st.get("afterRelease") is True)

        # 16.4 心跳线程拿锁超时跳过本轮心跳且不拖垮任务
        sup_hb_to = fake_employee(
            tmp, "sup-hb-to",
            "import sys, time\n"
            f"sys.path.insert(0, {repo_dir!r})\n"
            "import engine\n"
            "time.sleep(0.1)\n"
            "with engine.status_file_lock('.', timeout=5):\n"
            "    time.sleep(0.5)\n"
            "time.sleep(0.15)\n"
            "print('PASS')\n",
        )
        hb_to_cfg, hb_to_path = make_cfg(tmp, [manual, exec_fake, sup_hb_to], "sup-hb-to", [])
        hb_to_task = engine.create_task(hb_to_cfg, "心跳超时跳过任务", "心跳遇锁超时", "通过", hb_to_path)
        hb_to_dir = engine.task_dir(hb_to_cfg, hb_to_task["id"], hb_to_path)
        hb_to_res = engine.run_task(hb_to_cfg, hb_to_task["id"], hb_to_path, heartbeat_interval=0.05)
        hb_to_disk = json.loads((hb_to_dir / "status.json").read_text(encoding="utf-8"))
        check("心跳线程拿锁超时跳过本轮心跳且不拖垮任务",
              hb_to_res["status"] == "completed"
              and hb_to_disk["status"] == "completed")

        # 17. v2.2 统一状态机
        # 17.1 合法转换 + 状态元数据 + state_changed 事件落盘
        sm_task = engine.create_task(hb_to_cfg, "状态机合法转换", "测试状态机", "通过", hb_to_path)
        sm_dir = engine.task_dir(hb_to_cfg, sm_task["id"], hb_to_path)
        check("新建任务初始状态为 idle", sm_task["status"] == "idle")
        st1 = engine.transition_status(sm_dir, "running", "start", "system", detail="init")
        st2 = engine.transition_status(sm_dir, "paused", "task_paused", "boss")
        st3 = engine.transition_status(sm_dir, "running", "resume", "boss")
        st4 = engine.transition_status(sm_dir, "reviewing", "review_started", "system")
        st5 = engine.transition_status(sm_dir, "completed", "review_passed", "system")
        sm_events = [e for e in engine.read_events(sm_dir, limit=None) if e["type"] == "state_changed"]
        check("合法状态转换记录 prevStatus/event/actor/changedAt 且落盘 state_changed",
              st1["status"] == "running" and st1["prevStatus"] == "idle"
              and st2["status"] == "paused" and st2["statusActor"] == "boss"
              and st3["status"] == "running" and st3["statusEvent"] == "resume"
              and st4["status"] == "reviewing"
              and st5["status"] == "completed" and st5["prevStatus"] == "reviewing"
              and bool(st5.get("statusChangedAt"))
              and len(sm_events) == 5
              and sm_events[0]["data"]["from"] == "idle"
              and sm_events[0]["data"]["to"] == "running"
              and sm_events[0]["data"]["event"] == "start"
              and sm_events[0]["data"]["actor"] == "system"
              and sm_events[-1]["data"]["from"] == "reviewing"
              and sm_events[-1]["data"]["to"] == "completed")

        # 17.2 非法转换抛 InvalidTransition 且不写盘、不发事件
        before_raw = (sm_dir / "status.json").read_text(encoding="utf-8")
        before_ev_cnt = len(engine.read_events(sm_dir, limit=None))
        invalid_raised = False
        try:
            engine.transition_status(sm_dir, "reviewing", "illegal", "system")
        except engine.InvalidTransition as ex:
            invalid_raised = (ex.from_state == "completed" and ex.to_state == "reviewing")
        after_raw = (sm_dir / "status.json").read_text(encoding="utf-8")
        after_ev_cnt = len(engine.read_events(sm_dir, limit=None))
        check("非法转换抛 InvalidTransition 且不写盘不发事件",
              invalid_raised and before_raw == after_raw and before_ev_cnt == after_ev_cnt)

        # 17.3 旧值兼容映射（pass/fail/error/created -> 新值，写出用新值）
        legacy_cases = [
            ("pass", "completed", None),
            ("fail", "failed", None),
            ("error", "failed", "unrecoverable"),
            ("created", "idle", None),
        ]
        legacy_ok = True
        for raw_st, expected_st, expected_fk in legacy_cases:
            lt = engine.create_task(hb_to_cfg, f"旧值-{raw_st}", "旧状态兼容", "通过", hb_to_path)
            ld = engine.task_dir(hb_to_cfg, lt["id"], hb_to_path)
            disk_st = json.loads((ld / "status.json").read_text(encoding="utf-8"))
            disk_st["status"] = raw_st
            (ld / "status.json").write_text(json.dumps(disk_st, ensure_ascii=False), encoding="utf-8")
            got = engine.get_task(hb_to_cfg, lt["id"], hb_to_path)["status"]
            if got["status"] != expected_st:
                legacy_ok = False
            if expected_fk and got.get("failureKind") != expected_fk:
                legacy_ok = False
            after_tr = engine.transition_status(ld, "running", "retry" if expected_st != "idle" else "start", "system")
            disk_after = json.loads((ld / "status.json").read_text(encoding="utf-8"))
            if after_tr["prevStatus"] != expected_st or disk_after["status"] != "running":
                legacy_ok = False
        check("旧 status 值自动映射且写出使用新值", legacy_ok)

        # 17.4 额度耗尽类错误（429/rate limit/quota）-> blocked + external_unavailable + quota_exhausted
        sup_quota = fake_employee(
            tmp, "sup-quota-429",
            "import sys\n"
            "sys.stderr.write('HTTP 429 Too Many Requests: rate limit exceeded / quota exhausted\\n')\n"
            "sys.exit(1)\n",
        )
        q_cfg, q_path = make_cfg(tmp, [manual, exec_fake, sup_quota], "sup-quota-429", [])
        q_task = engine.create_task(q_cfg, "额度耗尽阻塞任务", "测试 429", "通过", q_path)
        q_res = engine.run_task(q_cfg, q_task["id"], q_path, heartbeat_interval=0)
        q_dir = engine.task_dir(q_cfg, q_task["id"], q_path)
        q_evs = [e for e in engine.read_events(q_dir, limit=None) if e["type"] == "state_changed"]
        check("额度耗尽错误转 blocked 且标注 external_unavailable + quota_exhausted",
              q_res["status"] == "blocked"
              and q_res.get("failureKind") == "external_unavailable"
              and q_res.get("blockCause") == "quota_exhausted"
              and q_evs[-1]["data"]["to"] == "blocked"
              and q_evs[-1]["data"]["event"] == "quota_exhausted")

        # 17.5 其余运行错误 -> failed + unrecoverable
        sup_crash = fake_employee(
            tmp, "sup-crash-err",
            "import sys\n"
            "sys.stderr.write('unexpected segmentation fault\\n')\n"
            "sys.exit(2)\n",
        )
        err_cfg, err_path = make_cfg(tmp, [manual, exec_fake, sup_crash], "sup-crash-err", [])
        err_task = engine.create_task(err_cfg, "普通运行错误任务", "测试失败", "通过", err_path)
        err_res = engine.run_task(err_cfg, err_task["id"], err_path, heartbeat_interval=0)
        check("其余运行错误转 failed 且默认 unrecoverable",
              err_res["status"] == "failed"
              and err_res.get("failureKind") == "unrecoverable"
              and bool(err_res.get("failureReason")))

        # 18. v2.3 Attempt 三级检查点 + 崩溃恢复 + 产物可信度 + 幂等
        # 18.1 完整跑通（含 executor dispatch/report + reviewer PASS）检查点三级字段齐全 + review/audit 绑哈希
        sup_cp = fake_employee(
            tmp, "sup-cp-ok",
            "import json, pathlib\n"
            "cwd = pathlib.Path.cwd()\n"
            "(cwd / 'deliverable.txt').write_text('hello-v23', encoding='utf-8')\n"
            "ed = cwd / 'executor'\n"
            "ed.mkdir(exist_ok=True)\n"
            "(ed / 'dispatch-001.json').write_text(json.dumps({\n"
            "  'schema': 1, 'type': 'executor_dispatched', 'attemptId': 'attempt_001', 'seq': 1,\n"
            "  'executorEmployeeId': 'exec-fake', 'briefSummary': 'do work', 'dispatchedAt': '2026-12-15T10:00:00Z'\n"
            "}), encoding='utf-8')\n"
            "(ed / 'report-001.json').write_text(json.dumps({\n"
            "  'schema': 1, 'type': 'executor_reported', 'attemptId': 'attempt_001', 'seq': 1,\n"
            "  'status': 'done', 'summary': 'ok', 'claimedArtifacts': ['deliverable.txt'],\n"
            "  'reportedAt': '2026-12-15T10:00:05Z'\n"
            "}), encoding='utf-8')\n"
            "print('PASS')\n"
            "print('session_id: sess-v23-abc')\n",
        )
        rev_cp = fake_employee(tmp, "rev-cp-ok", fake_review_body())
        cp_cfg, cp_path = make_cfg(tmp, [manual, exec_fake, sup_cp, rev_cp], "sup-cp-ok", [])
        cp_cfg["roles"]["reviewer"] = {"employeeId": "rev-cp-ok", "fallback": []}
        cp_task = engine.create_task(cp_cfg, "检查点完整任务", "生成交付物", "交付物存在且通过", cp_path)
        cp_dir = engine.task_dir(cp_cfg, cp_task["id"], cp_path)
        cp_res = engine.run_task(cp_cfg, cp_task["id"], cp_path, heartbeat_interval=0)
        cp_file = cp_dir / "attempts" / "attempt_001" / "checkpoint.json"
        cp_data = json.loads(cp_file.read_text(encoding="utf-8")) if cp_file.is_file() else {}
        expected_deliv_sha = engine._sha256_file(cp_dir / "deliverable.txt")
        expected_acc_sha = engine._sha256_text("交付物存在且通过")
        check("检查点落盘 attempts/attempt_001/checkpoint.json 且三级字段齐全",
              cp_res["status"] == "completed"
              and cp_file.is_file()
              and cp_data.get("task", {}).get("task_id") == cp_task["id"]
              and bool(cp_data.get("task", {}).get("brief_hash"))
              and cp_data.get("task", {}).get("acceptance_hash") == expected_acc_sha
              and cp_data.get("task", {}).get("status") == "completed"
              and cp_data.get("task", {}).get("attempt_id") == "attempt_001"
              and cp_data.get("attempt", {}).get("supervisor_employee_id") == "sup-cp-ok"
              and cp_data.get("attempt", {}).get("executor_employee_id") == "exec-fake"
              and cp_data.get("attempt", {}).get("reviewer_employee_id") == "rev-cp-ok"
              and "dispatch-001.json" in (cp_data.get("attempt", {}).get("dispatch_files") or [])
              and "report-001.json" in (cp_data.get("attempt", {}).get("report_files") or [])
              and any(a.get("path") == "deliverable.txt" and a.get("sha256") == expected_deliv_sha
                      for a in (cp_data.get("attempt", {}).get("verified_artifacts") or []))
              and cp_data.get("attempt", {}).get("review_verdict") == "PASS"
              and isinstance(cp_data.get("attempt", {}).get("retry_count"), int)
              and isinstance(cp_data.get("attempt", {}).get("rework_count"), int)
              and isinstance(cp_data.get("recovery", {}).get("pid"), int)
              and bool(cp_data.get("recovery", {}).get("last_heartbeat"))
              and isinstance(cp_data.get("recovery", {}).get("last_event"), dict)
              and cp_data.get("recovery", {}).get("session_id") == "sess-v23-abc")

        rev_disk = json.loads((cp_dir / "review.json").read_text(encoding="utf-8"))
        audit_disk = json.loads((cp_dir / "audit.json").read_text(encoding="utf-8"))
        check("review.json 绑定 artifactHashes 与 acceptanceHash，audit.json 含 acceptanceHash 与哈希清单",
              rev_disk.get("acceptanceHash") == expected_acc_sha
              and rev_disk.get("artifactHashes", {}).get("deliverable.txt") == expected_deliv_sha
              and audit_disk.get("acceptanceHash") == expected_acc_sha
              and audit_disk.get("verifiedArtifactHashes", {}).get("deliverable.txt") == expected_deliv_sha)

        # 18.2 不可解析 session_id 时记 null（不编造）
        sup_nosess = fake_employee(tmp, "sup-nosess", "print('PASS')\n")
        ns_cfg, ns_path = make_cfg(tmp, [manual, exec_fake, sup_nosess], "sup-nosess", [])
        ns_task = engine.create_task(ns_cfg, "无会话ID任务", "测试空 session_id", "通过", ns_path)
        ns_dir = engine.task_dir(ns_cfg, ns_task["id"], ns_path)
        engine.run_task(ns_cfg, ns_task["id"], ns_path, heartbeat_interval=0)
        ns_cp = engine.read_attempt_checkpoint(ns_dir, "attempt_001")
        check("不可解析 session_id 时记 null 不编造",
              isinstance(ns_cp, dict) and ns_cp.get("recovery", {}).get("session_id") is None)

        # 18.3 崩溃模拟恢复：running/reviewing 心跳过期+PID 死 -> interrupted(crash_recovered)
        rec_root = Path(tmp) / "recover-suite-tasks"
        rec_root.mkdir(exist_ok=True)
        rec_cfg, rec_path = make_cfg(tmp, [manual, exec_fake, sup_nosess], "sup-nosess", [])
        rec_cfg["settings"]["tasksDir"] = str(rec_root)

        t_run = engine.create_task(rec_cfg, "崩溃running", "brief", "acc", rec_path)
        d_run = engine.task_dir(rec_cfg, t_run["id"], rec_path)
        engine.transition_status(
            d_run, "running", "start", "system",
            extra_fields={"pid": 999999, "heartbeatAt": "2020-01-01T00:00:00Z", "attemptId": "attempt_001"},
        )
        engine.write_attempt_checkpoint(d_run, "attempt_001", stage="attempt_started", task_id=t_run["id"])

        t_rev = engine.create_task(rec_cfg, "崩溃reviewing", "brief", "acc", rec_path)
        d_rev = engine.task_dir(rec_cfg, t_rev["id"], rec_path)
        engine.transition_status(d_rev, "running", "start", "system")
        engine.transition_status(
            d_rev, "reviewing", "review_started", "system",
            extra_fields={"pid": 999998, "heartbeatAt": "2020-01-01T00:00:00Z", "attemptId": "attempt_001"},
        )
        engine.write_attempt_checkpoint(d_rev, "attempt_001", stage="attempt_finished", task_id=t_rev["id"])

        t_blk = engine.create_task(rec_cfg, "保持blocked", "brief", "acc", rec_path)
        d_blk = engine.task_dir(rec_cfg, t_blk["id"], rec_path)
        engine.transition_status(d_blk, "running", "start", "system")
        engine.transition_status(
            d_blk, "blocked", "quota_exhausted", "system",
            extra_fields={"blockCause": "quota_exhausted"},
        )

        t_done = engine.create_task(rec_cfg, "终态completed", "brief", "acc", rec_path)
        d_done = engine.task_dir(rec_cfg, t_done["id"], rec_path)
        engine.transition_status(d_done, "running", "start", "system")
        engine.transition_status(d_done, "completed", "run_completed", "system")
        done_ev_before = len(engine.read_events(d_done, limit=None))

        t_fail = engine.create_task(rec_cfg, "终态failed", "brief", "acc", rec_path)
        d_fail = engine.task_dir(rec_cfg, t_fail["id"], rec_path)
        engine.transition_status(d_fail, "running", "start", "system")
        engine.transition_status(d_fail, "failed", "run_failed", "system")
        fail_ev_before = len(engine.read_events(d_fail, limit=None))

        rec_report = engine.recover_tasks(rec_root, stale_seconds=180)
        rec_by_id = {item["task_id"]: item for item in rec_report}
        st_run_after = json.loads((d_run / "status.json").read_text(encoding="utf-8"))
        st_rev_after = json.loads((d_rev / "status.json").read_text(encoding="utf-8"))
        st_blk_after = json.loads((d_blk / "status.json").read_text(encoding="utf-8"))
        check("崩溃恢复将 running/reviewing(过期+死PID) 转 interrupted 并记录 crash_recovered",
              st_run_after["status"] == "interrupted"
              and st_run_after.get("statusEvent") == "crash_recovered"
              and st_rev_after["status"] == "interrupted"
              and st_rev_after.get("statusEvent") == "crash_recovered"
              and rec_by_id[t_run["id"]]["from"] == "running"
              and rec_by_id[t_run["id"]]["to"] == "interrupted"
              and rec_by_id[t_run["id"]]["checkpoint_attempt"] == "attempt_001"
              and isinstance(rec_by_id[t_run["id"]]["last_event"], dict)
              and rec_by_id[t_rev["id"]]["from"] == "reviewing"
              and rec_by_id[t_rev["id"]]["to"] == "interrupted")

        check("blocked 任务恢复后保持 blocked 且保留 blockCause",
              st_blk_after["status"] == "blocked"
              and st_blk_after.get("blockCause") == "quota_exhausted"
              and rec_by_id[t_blk["id"]]["from"] == "blocked"
              and rec_by_id[t_blk["id"]]["to"] == "blocked"
              and rec_by_id[t_blk["id"]].get("blockCause") == "quota_exhausted")

        check("completed 与 failed 终态恢复时不动且不发新事件",
              rec_by_id[t_done["id"]]["from"] == "completed"
              and rec_by_id[t_done["id"]]["to"] == "completed"
              and len(engine.read_events(d_done, limit=None)) == done_ev_before
              and rec_by_id[t_fail["id"]]["from"] == "failed"
              and rec_by_id[t_fail["id"]]["to"] == "failed"
              and len(engine.read_events(d_fail, limit=None)) == fail_ev_before)

        # 18.4 重复 recover 幂等（已 interrupted 不再发事件）
        run_ev_after_1 = len(engine.read_events(d_run, limit=None))
        rec_report_2 = engine.recover_tasks(rec_root, stale_seconds=180)
        rec_by_id_2 = {item["task_id"]: item for item in rec_report_2}
        run_ev_after_2 = len(engine.read_events(d_run, limit=None))
        check("重复 recover_tasks 幂等：已 interrupted 不再转换不发事件",
              rec_by_id_2[t_run["id"]]["from"] == "interrupted"
              and rec_by_id_2[t_run["id"]]["to"] == "interrupted"
              and run_ev_after_2 == run_ev_after_1)

        # 18.5 产物篡改检测：审查期间产物被改 -> artifact_tampered 且不静默 PASS
        # 证据字段按篡改前产物哈希计算（extra 在字段计算后、写
        # review.json 前篡改产物），靠检查点哈希检出 artifact_tampered
        rev_tamper = fake_employee(
            tmp, "rev-tamper",
            fake_review_body(extra=(
                "from pathlib import Path\n"
                "Path('deliverable.txt').write_text('TAMPERED-CONTENT', encoding='utf-8')\n")),
        )
        tp_cfg, tp_path = make_cfg(tmp, [manual, exec_fake, sup_cp, rev_tamper], "sup-cp-ok", [])
        tp_cfg["roles"]["reviewer"] = {"employeeId": "rev-tamper", "fallback": []}
        tp_cfg["settings"]["reviewMaxRounds"] = 1
        tp_task = engine.create_task(tp_cfg, "产物篡改任务", "测试防篡改", "通过", tp_path)
        tp_dir = engine.task_dir(tp_cfg, tp_task["id"], tp_path)
        tp_res = engine.run_task(tp_cfg, tp_task["id"], tp_path, heartbeat_interval=0)
        tp_evs = [e for e in engine.read_events(tp_dir, limit=None) if e["type"] == "artifact_tampered"]
        check("审查期间产物被篡改检出 artifact_tampered 且拒绝静默 PASS",
              len(tp_evs) >= 1
              and tp_res["status"] != "completed"
              and tp_evs[0]["data"]["tampered"][0]["path"] == "deliverable.txt")

        # 18.6 幂等：同一 attempt 重复摄入 executor report 不重复计 verified + audit 重写内容一致
        (cp_dir / "executor" / "report-001-dup.json").write_text(json.dumps({
            "schema": 1, "type": "executor_reported", "attemptId": "attempt_001", "seq": 1,
            "status": "done", "summary": "dup", "claimedArtifacts": ["deliverable.txt"],
            "reportedAt": "2026-12-15T10:00:09Z",
        }), encoding="utf-8")
        dup_emitted = engine.ingest_executor_events(cp_dir, attempt_id="attempt_001", task_id=cp_task["id"])
        audit_before_raw = (cp_dir / "audit.json").read_text(encoding="utf-8")
        engine.write_task_audit(cp_dir, cp_res, risk_level="low", approval_gate=True, attempt_id="attempt_001", task_id=cp_task["id"])
        audit_after_raw = (cp_dir / "audit.json").read_text(encoding="utf-8")
        audit_after = json.loads(audit_after_raw)
        check("同一 attempt 重复摄入 report 不重复计 verified 且 audit 重写内容一致",
              len(dup_emitted) == 0
              and audit_after["verifiedArtifacts"]["exists"] == 1
              and audit_before_raw == audit_after_raw)

        # ── 19. v2.4: 上下文瘦身 + 交接摘要 + prompt 长度护栏 ───────────────
        # 19.1 默认配置含 maxPromptChars=24000，旧 config 合并自动补齐
        merged_v24 = engine.merge_config_defaults({"settings": {"maxRounds": 3}})
        check("默认配置与旧 config 合并包含 settings.maxPromptChars=24000",
              engine.DEFAULT_CONFIG["settings"]["maxPromptChars"] == 24000
              and merged_v24["settings"]["maxPromptChars"] == 24000)

        # 19.2 多轮返工：context 三文件生成 + handoff 结构齐全 + 第二轮 prompt 不含历史 stdout 全文
        sup_v24_sentinel = "HISTORICAL_STDOUT_FULL_BODY_NEVER_INJECT_INTO_NEXT_PROMPT_99887766"
        sup_v24 = fake_employee(
            tmp, "sup-v24",
            "import json, pathlib\n"
            "cwd = pathlib.Path.cwd()\n"
            "round_file = cwd / '.sup_round'\n"
            "rnum = int(round_file.read_text(encoding='utf-8')) + 1 if round_file.exists() else 1\n"
            "round_file.write_text(str(rnum), encoding='utf-8')\n"
            "if rnum == 2:\n"
            "  prompt_txt = (cwd / 'supervisor-prompt.txt').read_text(encoding='utf-8')\n"
            "  (cwd / 'round2-prompt-snapshot.txt').write_text(prompt_txt, encoding='utf-8')\n"
            "att_id = f'attempt_{rnum:03d}'\n"
            "(cwd / 'artifact_v24.txt').write_text(f'v24-content-round-{rnum}', encoding='utf-8')\n"
            "(cwd / 'executor').mkdir(exist_ok=True)\n"
            "(cwd / 'executor' / f'report-{att_id}-1.json').write_text(json.dumps({\n"
            "  'schema': 1, 'type': 'executor_reported', 'attemptId': att_id, 'seq': 1,\n"
            "  'status': 'done', 'summary': f'round {rnum} done',\n"
            "  'claimedArtifacts': [{'path': 'artifact_v24.txt', 'description': 'v24 artifact'}],\n"
            "  'reportedAt': '2026-12-15T11:00:00Z'\n"
            "}), encoding='utf-8')\n"
            f"print('PASS\\n{sup_v24_sentinel}\\n' + 'X' * 800)\n",
        )
        rev_v24 = fake_employee(
            tmp, "rev-v24",
            FAKE_REVIEW_FIELDS +
            "import json, pathlib\n"
            "cwd = pathlib.Path.cwd()\n"
            "rf = cwd / '.rev_round'\n"
            "n = int(rf.read_text(encoding='utf-8')) + 1 if rf.exists() else 1\n"
            "rf.write_text(str(n), encoding='utf-8')\n"
            "if n == 1:\n"
            "  (cwd / 'review.json').write_text(json.dumps({\n"
            "    'schema': 1, 'attemptId': _att, 'verdict': 'NEEDS_REVISION',\n"
            "    'findings': ['请补全 artifact_v24.txt 的第二轮修订'],\n"
            "    'briefHash': _brief, 'acceptanceHash': _acc, 'artifactHashes': _arts\n"
            "  }, ensure_ascii=False), encoding='utf-8')\n"
            "  print('NEEDS_REVISION')\n"
            "else:\n"
            "  (cwd / 'review.json').write_text(json.dumps({\n"
            "    'schema': 1, 'attemptId': _att, 'verdict': 'PASS', 'findings': [],\n"
            "    'briefHash': _brief, 'acceptanceHash': _acc, 'artifactHashes': _arts\n"
            "  }, ensure_ascii=False), encoding='utf-8')\n"
            "  print('PASS')\n",
        )
        v24_cfg, v24_path = make_cfg(tmp, [manual, exec_fake, sup_v24, rev_v24], "sup-v24", [])
        v24_cfg["roles"]["reviewer"] = {"employeeId": "rev-v24", "fallback": []}
        v24_cfg["settings"]["reviewMaxRounds"] = 2
        v24_task = engine.create_task(
            v24_cfg, "v24上下文测试", "目标：生成并修订 artifact_v24.txt", "验收：artifact_v24.txt 存在且通过复核", v24_path
        )
        v24_dir = engine.task_dir(v24_cfg, v24_task["id"], v24_path)
        v24_res = engine.run_task(v24_cfg, v24_task["id"], v24_path, heartbeat_interval=0)

        handoff_file = v24_dir / "context" / "handoff.md"
        progress_file = v24_dir / "context" / "progress.md"
        failure_file = v24_dir / "context" / "failure_summary.md"
        check("attempt 结束生成 context/handoff.md、progress.md、failure_summary.md 三文件",
              v24_res["status"] == "completed"
              and handoff_file.is_file()
              and progress_file.is_file()
              and failure_file.is_file())

        handoff_txt = handoff_file.read_text(encoding="utf-8")
        art_sha8 = engine._sha256_file(v24_dir / "artifact_v24.txt")[:8]
        check("handoff.md 固定五段结构齐全且含已验证产物路径与哈希前8位",
              all(h in handoff_txt for h in (
                  "## 已完成", "## 已验证产物", "## 未完成", "## 失败原因", "## 下一轮注意"
              ))
              and "artifact_v24.txt" in handoff_txt
              and art_sha8 in handoff_txt)

        r2_prompt = (v24_dir / "round2-prompt-snapshot.txt").read_text(encoding="utf-8")
        check("第二轮监工 prompt 含 brief/acceptance/handoff/findings/路径清单 且不含历史 stdout 全文",
              "目标：生成并修订 artifact_v24.txt" in r2_prompt
              and "验收：artifact_v24.txt 存在且通过复核" in r2_prompt
              and "BEGIN context/handoff.md" in r2_prompt
              and "请补全 artifact_v24.txt 的第二轮修订" in r2_prompt
              and "BEGIN REFERENCE PATHS" in r2_prompt
              and sup_v24_sentinel not in r2_prompt)

        # 19.3 监工 prompt 长度护栏：超限时优先截断 handoff 并标注 [truncated, see ...]，保 brief/acceptance/当前问题完整
        trunc_dir = Path(tmp) / "trunc_sup_task"
        trunc_dir.mkdir(exist_ok=True)
        (trunc_dir / "context").mkdir(exist_ok=True)
        brief_unique = "BRIEF_MUST_STAY_COMPLETE_12345"
        acc_unique = "ACCEPTANCE_MUST_STAY_COMPLETE_67890"
        finding_unique = "CURRENT_FINDING_MUST_STAY_COMPLETE_ABCDE"
        (trunc_dir / "brief.md").write_text(brief_unique, encoding="utf-8")
        (trunc_dir / "acceptance.md").write_text(acc_unique, encoding="utf-8")
        (trunc_dir / "context" / "handoff.md").write_text(
            "# Handoff\n" + ("H" * 10000), encoding="utf-8"
        )
        trunc_cfg = json.loads(json.dumps(v24_cfg))
        trunc_cfg["settings"]["maxPromptChars"] = 4500
        trunc_prompt = engine.build_supervisor_prompt(
            str(trunc_dir), exec_fake, 2, trunc_cfg,
            attempt_id="attempt_002", review_findings=[finding_unique],
        )
        check("监工 prompt 超限截断优先截 handoff 且完整保留 brief/acceptance/当前问题",
              len(trunc_prompt) <= 4500
              and "[truncated, see context/handoff.md]" in trunc_prompt
              and brief_unique in trunc_prompt
              and acc_unique in trunc_prompt
              and finding_unique in trunc_prompt)

        # 19.4 Reviewer prompt 长度护栏：超限时优先截断 verifiedArtifacts，保留 brief/acceptance 完整
        rev_trunc_dir = Path(tmp) / "trunc_rev_task"
        rev_trunc_dir.mkdir(exist_ok=True)
        (rev_trunc_dir / "executor").mkdir(exist_ok=True)
        (rev_trunc_dir / "brief.md").write_text(brief_unique, encoding="utf-8")
        (rev_trunc_dir / "acceptance.md").write_text(acc_unique, encoding="utf-8")
        big_artifacts = [{"path": f"file_{idx:03d}.txt", "description": "big"} for idx in range(80)]
        (rev_trunc_dir / "executor" / "report-attempt_001-1.json").write_text(json.dumps({
            "schema": 1, "type": "executor_reported", "attemptId": "attempt_001", "seq": 1,
            "status": "done", "summary": "many files", "claimedArtifacts": big_artifacts,
            "reportedAt": "2026-12-15T11:05:00Z",
        }), encoding="utf-8")
        rev_trunc_cfg = json.loads(json.dumps(v24_cfg))
        rev_trunc_cfg["settings"]["maxPromptChars"] = 3000
        rev_trunc_prompt = engine.build_reviewer_prompt(
            str(rev_trunc_dir), attempt_id="attempt_001", cfg=rev_trunc_cfg
        )
        check("Reviewer prompt 超限截断优先截 verifiedArtifacts 且完整保留 brief/acceptance",
              len(rev_trunc_prompt) <= 3000
              and "[truncated, see executor/]" in rev_trunc_prompt
              and brief_unique in rev_trunc_prompt
              and acc_unique in rev_trunc_prompt
              and sup_v24_sentinel not in rev_trunc_prompt)

        # 20. Batch 3 第四片 v2.5：inbox 四态恢复 + 幂等性
        v25_tasks_root = Path(tmp) / "v25_tasks"
        v25_tasks_root.mkdir(exist_ok=True)
        v25_cfg, v25_path = make_cfg(tmp, [manual, exec_fake, sup_capture], "sup-capture", [])
        v25_cfg["settings"]["tasksDir"] = str(v25_tasks_root)
        engine.save_config(v25_cfg, v25_path)

        # 20.1 四态流转时间戳（pending -> claimed -> started -> completed）且同一 message_id 不重复执行
        t_flow = engine.create_task(v25_cfg, "v25四态流转", "brief", "acc", v25_path)
        d_flow = engine.task_dir(v25_cfg, t_flow["id"], v25_path)
        mf = engine.add_inbox_message(d_flow, "supervisor", "四态流转指令")
        mf_path = d_flow / "inbox" / f"{mf}.json"
        st_pending = json.loads(mf_path.read_text(encoding="utf-8"))
        claimed_list = engine.consume_inbox_messages(d_flow, "supervisor", "attempt_001", task_id=t_flow["id"])
        st_claimed = json.loads(mf_path.read_text(encoding="utf-8"))
        # 同一 message_id 再次 consume 不会重复认领
        claimed_again = engine.consume_inbox_messages(d_flow, "supervisor", "attempt_002", task_id=t_flow["id"])
        engine.mark_inbox_started(d_flow, "attempt_001", message_ids=[mf], task_id=t_flow["id"])
        st_started = json.loads(mf_path.read_text(encoding="utf-8"))
        engine.mark_inbox_completed(d_flow, "attempt_001", message_ids=[mf], task_id=t_flow["id"])
        st_completed = json.loads(mf_path.read_text(encoding="utf-8"))
        # 幂等：重复 mark_started / mark_completed 不覆盖不发重复事件
        engine.mark_inbox_started(d_flow, "attempt_001", message_ids=[mf], task_id=t_flow["id"])
        engine.mark_inbox_completed(d_flow, "attempt_001", message_ids=[mf], task_id=t_flow["id"])
        flow_evs = engine.read_events(d_flow, limit=None)
        check("inbox 四态流转时间戳齐全且同一 message_id 不重复执行",
              st_pending["status"] == "pending"
              and len(claimed_list) == 1 and len(claimed_again) == 0
              and st_claimed["status"] == "claimed" and st_claimed.get("attemptId") == "attempt_001" and bool(st_claimed.get("claimedAt"))
              and st_started["status"] == "started" and bool(st_started.get("startedAt"))
              and st_completed["status"] == "completed" and bool(st_completed.get("completedAt"))
              and len([e for e in flow_evs if e["type"] == "message_started"]) == 1
              and len([e for e in flow_evs if e["type"] == "message_completed"]) == 1)

        # 20.2 claimed 崩溃（无 attempt_started）-> recover_tasks 回滚 pending 并记 message_requeued，下一轮重新注入
        t_requeue = engine.create_task(v25_cfg, "v25-claimed崩溃回滚", "brief", "acc", v25_path)
        d_requeue = engine.task_dir(v25_cfg, t_requeue["id"], v25_path)
        m_req = engine.add_inbox_message(d_requeue, "supervisor", "崩溃前刚认领未启动的指令")
        engine.consume_inbox_messages(d_requeue, "supervisor", "attempt_001", task_id=t_requeue["id"])
        # 模拟崩溃在 attempt_started 之前
        dead_p3 = subprocess.Popen([PY, "-c", "pass"])
        dead_pid3 = dead_p3.pid
        dead_p3.wait(timeout=10)
        req_st = json.loads((d_requeue / "status.json").read_text(encoding="utf-8"))
        req_st["status"] = "running"
        req_st["heartbeatAt"] = "2020-01-01T00:00:00Z"
        req_st["pid"] = dead_pid3
        req_st["attemptId"] = "attempt_001"
        engine.write_status(d_requeue, req_st)

        rec1 = engine.recover_tasks(v25_tasks_root, stale_seconds=60)
        m_req_after_rec = json.loads((d_requeue / "inbox" / f"{m_req}.json").read_text(encoding="utf-8"))
        requeue_evs = [e for e in engine.read_events(d_requeue, limit=None) if e["type"] == "message_requeued"]
        # 重复 recover_tasks 幂等
        rec2 = engine.recover_tasks(v25_tasks_root, stale_seconds=60)
        requeue_evs_2 = [e for e in engine.read_events(d_requeue, limit=None) if e["type"] == "message_requeued"]
        # 下一轮 run_task 重新注入并完成
        engine.run_task(v25_cfg, t_requeue["id"], v25_path, heartbeat_interval=0)
        req_prompts = json.loads((d_requeue / "captured_prompts.json").read_text(encoding="utf-8"))
        m_req_final = json.loads((d_requeue / "inbox" / f"{m_req}.json").read_text(encoding="utf-8"))
        check("claimed 无 attempt_started 恢复回滚 pending 并记 message_requeued，重跑后重新注入并 completed",
              m_req_after_rec["status"] == "pending"
              and "attemptId" not in m_req_after_rec
              and len(requeue_evs) == 1
              and requeue_evs[0]["data"]["messageId"] == m_req
              and len(requeue_evs_2) == 1
              and m_req in req_prompts[0]
              and "崩溃前刚认领未启动的指令" in req_prompts[0]
              and m_req_final["status"] == "completed")

        # 20.3 started 但 attempt 未结束 -> 保持 started 并标注 unconfirmed，重跑不重复注入
        t_started = engine.create_task(v25_cfg, "v25-started崩溃不重投", "brief", "acc", v25_path)
        d_started = engine.task_dir(v25_cfg, t_started["id"], v25_path)
        m_st = engine.add_inbox_message(d_started, "supervisor", "已启动但中途崩溃的指令")
        engine.consume_inbox_messages(d_started, "supervisor", "attempt_001", task_id=t_started["id"])
        engine.emit_event(d_started, "supervisor", "attempt_started", {"supervisor": "sup-capture"}, attempt_id="attempt_001", task_id=t_started["id"])
        engine.mark_inbox_started(d_started, "attempt_001", message_ids=[m_st], task_id=t_started["id"])
        st_s = json.loads((d_started / "status.json").read_text(encoding="utf-8"))
        st_s["status"] = "running"
        st_s["heartbeatAt"] = "2020-01-01T00:00:00Z"
        st_s["pid"] = dead_pid3
        st_s["attemptId"] = "attempt_001"
        engine.write_status(d_started, st_s)

        engine.recover_tasks(v25_tasks_root, stale_seconds=60)
        engine.recover_tasks(v25_tasks_root, stale_seconds=60)
        m_st_after_rec = json.loads((d_started / "inbox" / f"{m_st}.json").read_text(encoding="utf-8"))
        unconf_st_evs = [e for e in engine.read_events(d_started, limit=None) if e["type"] == "message_consumed_unconfirmed"]
        engine.run_task(v25_cfg, t_started["id"], v25_path, heartbeat_interval=0)
        started_prompts = json.loads((d_started / "captured_prompts.json").read_text(encoding="utf-8"))
        check("started 未结束恢复保持 started 并幂等标注 unconfirmed，重跑不重复注入",
              m_st_after_rec["status"] == "started"
              and len(unconf_st_evs) == 1
              and m_st not in started_prompts[0]
              and "已启动但中途崩溃的指令" not in started_prompts[0])

        # 20.4 旧格式 inbox（仅 pending/consumed）兼容映射不丢消息
        t_legacy = engine.create_task(v25_cfg, "v25-旧格式兼容", "brief", "acc", v25_path)
        d_legacy = engine.task_dir(v25_cfg, t_legacy["id"], v25_path)
        engine.emit_event(d_legacy, "supervisor", "attempt_started", {}, attempt_id="attempt_001", task_id=t_legacy["id"])
        engine.emit_event(d_legacy, "supervisor", "attempt_finished", {}, attempt_id="attempt_001", task_id=t_legacy["id"])
        (d_legacy / "inbox" / "msg_legacy_done.json").write_text(json.dumps({
            "schema": 1, "messageId": "msg_legacy_done", "role": "supervisor", "author": "boss",
            "text": "旧已完成", "createdAt": "2026-12-15T00:00:01Z",
            "status": "consumed", "consumedAt": "2026-12-15T00:00:02Z", "consumedAttemptId": "attempt_001",
        }), encoding="utf-8")
        (d_legacy / "inbox" / "msg_legacy_unconf.json").write_text(json.dumps({
            "schema": 1, "messageId": "msg_legacy_unconf", "role": "supervisor", "author": "boss",
            "text": "旧未启动崩溃", "createdAt": "2026-12-15T00:00:03Z",
            "status": "consumed", "consumedAt": "2026-12-15T00:00:04Z", "consumedAttemptId": "attempt_002",
        }), encoding="utf-8")
        engine.recover_tasks(v25_tasks_root, stale_seconds=60)
        leg_done = json.loads((d_legacy / "inbox" / "msg_legacy_done.json").read_text(encoding="utf-8"))
        leg_unconf = json.loads((d_legacy / "inbox" / "msg_legacy_unconf.json").read_text(encoding="utf-8"))
        check("旧格式 consumed 映射为 completed（已结束）或 claimed->pending（未启动），不丢消息",
              leg_done["status"] == "completed"
              and leg_done.get("attemptId") == "attempt_001"
              and leg_unconf["status"] == "pending"
              and leg_unconf.get("requeueCount") == 1)

        # 20.5 幂等总则：transition_id 幂等、audit_id 内容哈希、checkpoint 同 stage 幂等 + seq 单调校验
        t_idem = engine.create_task(v25_cfg, "v25-幂等总则", "brief", "acc", v25_path)
        d_idem = engine.task_dir(v25_cfg, t_idem["id"], v25_path)
        r_tr1 = engine.transition_status(d_idem, "running", "run_started", "system", transition_id="tr_fixed_001")
        r_tr2 = engine.transition_status(d_idem, "running", "run_started", "system", transition_id="tr_fixed_001")
        tr_evs = [e for e in engine.read_events(d_idem, limit=None) if e["type"] == "state_changed"]
        aud1 = engine.write_task_audit(d_idem, r_tr1, attempt_id="attempt_001", task_id=t_idem["id"])
        aud2 = engine.write_task_audit(d_idem, r_tr1, attempt_id="attempt_001", task_id=t_idem["id"])
        cp_att2_a = engine.write_attempt_checkpoint(d_idem, "attempt_002", status=r_tr1, stage="attempt_started", task_id=t_idem["id"])
        cp_att2_raw_a = (d_idem / "attempts" / "attempt_002" / "checkpoint.json").read_text(encoding="utf-8")
        cp_att2_b = engine.write_attempt_checkpoint(d_idem, "attempt_002", status=r_tr1, stage="attempt_started", task_id=t_idem["id"])
        cp_att2_raw_b = (d_idem / "attempts" / "attempt_002" / "checkpoint.json").read_text(encoding="utf-8")
        cp_old_att1 = engine.write_attempt_checkpoint(d_idem, "attempt_001", status=r_tr1, stage="attempt_finished", task_id=t_idem["id"])
        latest_cp = engine.read_attempt_checkpoint(d_idem)
        check("transition_id/audit_id 幂等，checkpoint 同 stage 内容一致且旧 attempt 不覆盖新检查点",
              r_tr1 is not None and r_tr2 is not None
              and len(tr_evs) == 1
              and tr_evs[0]["data"].get("transition_id") == "tr_fixed_001"
              and bool(aud1.get("audit_id")) and aud1["audit_id"] == aud2["audit_id"]
              and aud1 == aud2
              and cp_att2_a is not None and cp_att2_b is not None
              and cp_att2_raw_a == cp_att2_raw_b
              and cp_old_att1 is None
              and not (d_idem / "attempts" / "attempt_001" / "checkpoint.json").exists()
              and latest_cp is not None and latest_cp["task"]["attempt_id"] == "attempt_002")

    # 21. v2.6 Employee Adapter 接口层：协议、工厂分发、capabilities、配置校验、假 CLI 全流程
    with tempfile.TemporaryDirectory() as tmp26:
        # 21.1 工厂分发 + Protocol 契约 + 未知 type 报错
        cli_emp = {
            "id": "demo-cli", "type": "cli", "enabled": True,
            "command": "demo --model {model} --effort {effort}",
            "stdinFile": "prompt.txt", "model": "m1", "effort": "low",
            "healthCheck": "demo --version",
        }
        api_emp = {
            "id": "demo-api", "type": "api", "enabled": True,
            "baseUrl": "https://api.example.com/v1", "model": "gpt-test",
            "apiKeyEnv": "DEMO_API_KEY",
        }
        man_emp = {"id": "demo-manual", "type": "manual", "enabled": True}

        a_cli = engine.make_adapter(cli_emp)
        a_api = engine.make_adapter(api_emp)
        a_man = engine.make_adapter(man_emp)
        unknown_err = False
        try:
            engine.make_adapter({"id": "bad", "type": "ssh"})
        except ValueError:
            unknown_err = True
        check("make_adapter 按 type 分发且满足 EmployeeAdapter 协议，未知 type 抛 ValueError",
              isinstance(a_cli, engine.CliAdapter) and isinstance(a_cli, engine.EmployeeAdapter)
              and isinstance(a_api, engine.ApiAdapter) and isinstance(a_api, engine.EmployeeAdapter)
              and isinstance(a_man, engine.ManualAdapter) and isinstance(a_man, engine.EmployeeAdapter)
              and unknown_err)

        # 21.2 capabilities 规则（API 型 can_execute/can_review=False）
        c_cli = a_cli.capabilities()
        c_cli_no_stdin = engine.make_adapter({**cli_emp, "stdinFile": ""}).capabilities()
        c_api = a_api.capabilities()
        c_man = a_man.capabilities()
        check("capabilities 规则正确：CLI 可执行可审查、API/Manual 禁执行禁审查",
              c_cli == {"type": "cli", "can_execute": True, "can_review": True,
                        "supports_stdin_file": True, "supports_session_resume": True}
              and c_cli_no_stdin["supports_stdin_file"] is False
              and c_api == {"type": "api", "can_execute": False, "can_review": False,
                            "supports_stdin_file": False, "supports_session_resume": False}
              and c_man == {"type": "manual", "can_execute": False, "can_review": False,
                            "supports_stdin_file": False, "supports_session_resume": False})

        # 21.3 validate_employee_config 必填字段与 command 占位校验 + 现有 config.json 零改动兼容
        def _raises_val(fn):
            try:
                fn()
                return False
            except ValueError:
                return True

        val_ok = (
            engine.validate_employee_config(cli_emp) is cli_emp
            and engine.validate_employee_config(api_emp) is api_emp
            and engine.validate_employee_config(man_emp) is man_emp
            and _raises_val(lambda: engine.validate_employee_config({"type": "cli", "command": "x"}))
            and _raises_val(lambda: engine.validate_employee_config({"id": "x", "type": "unknown"}))
            and _raises_val(lambda: engine.validate_employee_config({"id": "x", "type": "cli", "command": ""}))
            and _raises_val(lambda: engine.validate_employee_config({"id": "x", "type": "cli", "command": "run {bad_var}"}))
            and _raises_val(lambda: engine.validate_employee_config({"id": "x", "type": "api", "baseUrl": "", "model": "m"}))
            and _raises_val(lambda: engine.validate_employee_config({"id": "x", "type": "api", "baseUrl": "https://x", "model": ""}))
        )
        real_cfg_path = Path(engine.__file__).resolve().parent / "config.json"
        real_cfg_ok = True
        if real_cfg_path.exists():
            engine.validate_config_dict(json.loads(real_cfg_path.read_text(encoding="utf-8")))
        check("validate_employee_config 校验必填字段与非法占位符，且现有 config.json 零改动通过",
              val_ok and real_cfg_ok)

        # 21.4 API 型担任 executor/reviewer 在校验层与 swap_role 均被拒
        api_exec_rejected = _raises_val(lambda: engine.validate_employee_config(api_emp, role="executor"))
        api_rev_rejected = _raises_val(lambda: engine.validate_employee_config(api_emp, role="reviewer"))
        cfg26 = json.loads(json.dumps(engine.DEFAULT_CONFIG))
        swap_exec_rejected = _raises_val(lambda: engine.swap_role(cfg26, "executor", "openai-compat"))
        bad_role_cfg = json.loads(json.dumps(engine.DEFAULT_CONFIG))
        bad_role_cfg["roles"]["executor"]["employeeId"] = "openai-compat"
        cfg_exec_rejected = _raises_val(lambda: engine.validate_config_dict(bad_role_cfg))
        check("API 型担任 executor/reviewer 在校验层与 swap_role 均被拒绝",
              api_exec_rejected and api_rev_rejected and swap_exec_rejected and cfg_exec_rejected)

        # 21.5 假 CLI 员工经 adapter health_check / run 及 run_task 全流程跑通
        v26_sup = fake_employee(
            tmp26,
            "v26-sup",
            "print('PASS\\nsession_id: sess_v26_sup_001')\n",
            stdinFile="supervisor-prompt.txt",
        )
        v26_rev = fake_employee(
            tmp26,
            "v26-rev",
            fake_review_body() + "print('session_id: sess_v26_rev_001')\n",
            stdinFile="reviewer-prompt.txt",
        )
        sup_adapter = engine.make_adapter(v26_sup)
        hc_res = sup_adapter.health_check()
        run_res = sup_adapter.run("hello adapter", workdir=tmp26, timeout=15, env={"V26_TEST": "1"})
        v26_cfg, v26_cfg_path = make_cfg(tmp26, [v26_sup, v26_rev], "v26-sup", [], executor="v26-sup")
        v26_cfg["roles"]["reviewer"] = {"label": "审查", "employeeId": "v26-rev", "fallback": []}
        v26_cfg["settings"]["approvalGate"] = False
        engine.save_config(v26_cfg, v26_cfg_path)
        t26 = engine.create_task(v26_cfg, "v26-adapter全流程", "实现并验收", "输出 PASS", v26_cfg_path)
        st26 = engine.run_task(v26_cfg, t26["id"], v26_cfg_path, heartbeat_interval=0)
        cp26 = engine.read_attempt_checkpoint(engine.task_dir(v26_cfg, t26["id"], v26_cfg_path))
        check("假 CLI 员工经 adapter 完成 health_check/run 及 run_task 全流程",
              hc_res["ok"] is True
              and run_res["exit_code"] == 0
              and run_res["session_id"] == "sess_v26_sup_001"
              and isinstance(run_res["duration_ms"], int)
              and st26["status"] == "completed"
              and st26.get("lastReviewVerdict") == "PASS"
              and cp26 is not None
              and cp26.get("recovery", {}).get("session_id") == "sess_v26_rev_001")

    check("fill_template prompt quoted", ('"$env:AGENT_LOOP_PROMPT"' in engine.fill_template("agy -p {prompt}", {"model":"","effort":""})) if engine.IS_WIN else True)

    # ignore_cleanup_errors: Windows 上 stop-test 子进程 cwd 在任务目录，
    # 进程树被杀后句柄/目录锁释放有延迟，清理 PermissionError(WinError 32)
    # 不应判测试失败（被测行为是停止生效，见第 24 节断言）
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp27_root:
        tmp27 = Path(tmp27_root)
        # 22.1 friendly_status 全状态覆盖
        expected_friendly = {
            "running": ("工作中", "spinner", "neutral"),
            "reviewing": ("审查中", "spinner", "neutral"),
            "waiting_approval": ("等你批准", "question", "amber"),
            "blocked": ("需要处理", "question", "amber"),
            "completed": ("已完成", "check", "green"),
            "failed": ("失败了", "dot", "red"),
            "paused": ("已暂停", "dot", "neutral"),
            "interrupted": ("已中断", "dot", "amber"),
            "idle": ("待开始", "dot", "neutral"),
            "rejected": ("已拒绝", "dot", "red"),
        }
        fs_ok = True
        for st, (label, glyph, tone) in expected_friendly.items():
            got = engine.friendly_status(st)
            if (got.get("label"), got.get("glyph"), got.get("tone")) != (label, glyph, tone):
                fs_ok = False
        check("friendly_status 覆盖全部 10 个内部状态",
              fs_ok and engine.friendly_status("blocked", "quota_exhausted")["label"] == "需要处理")

        # 22.2 needs_you_items 收集、过滤与排序
        ny_root = tmp27 / "needs_root"
        ny_root.mkdir()

        def _v27_task(root, tid, st, **fields):
            d = root / tid
            d.mkdir(parents=True)
            payload = {
                "id": tid, "title": fields.pop("title", tid), "status": st,
                "createdAt": fields.pop("createdAt", "2026-12-15T00:00:00Z"),
                "updatedAt": "2026-12-15T00:00:00Z",
            }
            payload.update(fields)
            (d / "status.json").write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
            return d

        _v27_task(ny_root, "t-interrupted", "interrupted", createdAt="2026-12-15T00:05:00Z")
        _v27_task(ny_root, "t-failed", "failed", failureKind="unrecoverable",
                  createdAt="2026-12-15T00:04:00Z")
        _v27_task(ny_root, "t-blocked", "blocked", blockCause="other_reason",
                  createdAt="2026-12-15T00:03:00Z")
        _v27_task(ny_root, "t-arb", "blocked", blockCause="review_max_rounds",
                  createdAt="2026-12-15T00:02:00Z")
        _v27_task(ny_root, "t-quota", "blocked", blockCause="quota_exhausted",
                  createdAt="2026-12-15T00:01:30Z")
        _v27_task(ny_root, "t-approval", "waiting_approval",
                  createdAt="2026-12-15T00:01:00Z")
        _v27_task(ny_root, "t-terminated", "failed", failureKind="needs_human")
        _v27_task(ny_root, "t-done", "completed")
        _v27_task(ny_root, "t-approved", "waiting_approval")
        (ny_root / "t-approved" / "approval.json").write_text(
            json.dumps({"status": "approved"}, ensure_ascii=False), encoding="utf-8"
        )
        ny_items = engine.needs_you_items(ny_root)
        ny_kinds = [it["kind"] for it in ny_items]
        ny_ids = [it["task_id"] for it in ny_items]
        req_keys = {"task_id", "task_name", "kind", "status", "title", "reason",
                    "recommended_action", "actions", "created_at"}
        bad_tokens = ("waiting_approval", "blocked", "failed", "interrupted",
                      "quota_exhausted", "review_max_rounds", "unrecoverable")
        check("needs_you_items 收集全类型并按审批>额度>仲裁>失败>中断排序",
              ny_ids == ["t-approval", "t-quota", "t-arb", "t-blocked", "t-failed", "t-interrupted"]
              and ny_kinds == ["approval", "quota", "arbitration", "blocked", "failed", "interrupted"]
              and len(ny_items) == 6)
        check("needs_you_items 字段完整、文案友好不暴露内部状态名且带动作列表",
              all(req_keys <= set(it.keys()) for it in ny_items)
              and all(it["actions"] and all({"id", "label"} <= set(a.keys()) for a in it["actions"])
                      for it in ny_items)
              and all(it["recommended_action"] in [a["id"] for a in it["actions"]]
                      for it in ny_items)
              and all(not any(tok in (it["title"] + it["reason"]) for tok in bad_tokens)
                      for it in ny_items)
              and "额度" in ny_items[1]["reason"]
              and "审查" in ny_items[2]["reason"])

        # 22.3 决策动作：审批/拒绝 + 非审批任务失败不改状态
        sup_bad = fake_employee(
            tmp27, "sup-bad", "print('PASS')\n",
            healthCheck=f'{CALL}"{PY}" -c "import sys; sys.exit(1)"',
        )
        sup_bad2 = fake_employee(
            tmp27, "sup-bad2", "print('PASS')\n",
            healthCheck=f'{CALL}"{PY}" -c "import sys; sys.exit(1)"',
        )
        sup_good = fake_employee(tmp27, "sup-good", "print('PASS')\n")
        sup_good2 = fake_employee(tmp27, "sup-good2", "print('PASS')\n")
        cfg27, cfg27_path = make_cfg(
            tmp27, [manual, exec_fake, sup_bad, sup_bad2, sup_good, sup_good2],
            "sup-bad", ["sup-good", "sup-good2"], executor="manual",
        )
        cfg27["roles"]["reviewer"] = {"label": "审查", "employeeId": "sup-bad",
                                      "fallback": ["sup-good"]}
        engine.save_config(cfg27, cfg27_path)

        t_ap = engine.create_task(cfg27, "高风险审批任务", "删除所有历史文件", "确认清空", cfg27_path)
        d_ap = engine.task_dir(cfg27, t_ap["id"], cfg27_path)
        engine.transition_status(d_ap, "waiting_approval", "approval_requested", "system")
        ap_res = engine.apply_decision(d_ap, "approve", cfg27)
        ap_disk = json.loads((d_ap / "approval.json").read_text(encoding="utf-8"))
        check("apply_decision approve 走审批 API 并验真，Needs You 不再展示",
              ap_res["ok"] is True
              and ap_disk["status"] == "approved"
              and ap_disk["approvedBriefHash"] == engine._sha256_text("删除所有历史文件")
              and all(it["task_id"] != t_ap["id"] for it in engine.needs_you_items(engine.tasks_root(cfg27, cfg27_path))))

        t_rj = engine.create_task(cfg27, "高风险拒绝任务", "帮我转账 5000 元", "回执", cfg27_path)
        d_rj = engine.task_dir(cfg27, t_rj["id"], cfg27_path)
        engine.transition_status(d_rj, "waiting_approval", "approval_requested", "system")
        rj_res = engine.apply_decision(d_rj, "reject", cfg27)
        rj_disk = json.loads((d_rj / "approval.json").read_text(encoding="utf-8"))
        rj_status = json.loads((d_rj / "status.json").read_text(encoding="utf-8"))
        check("apply_decision reject 走审批 API 并验真为已拒绝",
              rj_res["ok"] is True
              and rj_disk["status"] == "rejected"
              and rj_status["status"] == "rejected")

        t_done = engine.create_task(cfg27, "已完成任务", "b", "a", cfg27_path)
        d_done = engine.task_dir(cfg27, t_done["id"], cfg27_path)
        engine.transition_status(d_done, "running", "start", "system")
        engine.transition_status(d_done, "completed", "run_completed", "system")
        fail_res = engine.apply_decision(d_done, "approve", cfg27)
        unknown_res = engine.apply_decision(d_done, "no_such_action", cfg27)
        check("apply_decision 动作不适用或未知时返回 ok=False 且状态不变",
              fail_res["ok"] is False and fail_res["detail"]
              and unknown_res["ok"] is False and unknown_res["detail"]
              and json.loads((d_done / "status.json").read_text(encoding="utf-8"))["status"] == "completed")

        # 22.4 switch_employee：健康检查通过才 blocked->running，失败不改状态
        def _blocked_task(title, cause):
            t = engine.create_task(cfg27, title, "b", "a", cfg27_path)
            d = engine.task_dir(cfg27, t["id"], cfg27_path)
            engine.transition_status(d, "running", "start", "system")
            engine.transition_status(d, "blocked", "task_blocked", "system",
                                     extra_fields={"blockCause": cause})
            return t, d

        t_sw, d_sw = _blocked_task("额度阻塞换人", "quota_exhausted")
        sw_res = engine.apply_decision(d_sw, "switch_employee", cfg27)
        sw_status = json.loads((d_sw / "status.json").read_text(encoding="utf-8"))
        check("switch_employee 选健康替补并验真后 blocked->running",
              sw_res["ok"] is True
              and sw_status["status"] == "running"
              and sw_status["supervisorEmployeeId"] == "sup-good"
              and cfg27["roles"]["supervisor"]["employeeId"] == "sup-good"
              and sw_status["swaps"][-1]["to"] == "sup-good"
              and not sw_status.get("blockCause"))

        cfg_bad = json.loads(json.dumps(cfg27))
        cfg_bad["roles"]["supervisor"] = {"label": "监工", "employeeId": "sup-bad2",
                                          "fallback": ["sup-bad"]}
        t_swf, d_swf = _blocked_task("换人健康检查失败", "quota_exhausted")
        sw_fail = engine.apply_decision(d_swf, "switch_employee", cfg_bad)
        swf_status = json.loads((d_swf / "status.json").read_text(encoding="utf-8"))
        check("switch_employee 全部替补健康检查失败时不改状态",
              sw_fail["ok"] is False and sw_fail["detail"]
              and swf_status["status"] == "blocked"
              and cfg_bad["roles"]["supervisor"]["employeeId"] == "sup-bad2")

        t_swt, d_swt = _blocked_task("指定替补换人", "review_max_rounds")
        cfg27["roles"]["reviewer"]["fallback"] = ["sup-good", "sup-good2"]
        sw_target = engine.apply_decision(d_swt, "switch_employee:sup-good2", cfg27)
        swt_status = json.loads((d_swt / "status.json").read_text(encoding="utf-8"))
        check("switch_employee 支持指定员工并更新对应工位",
              sw_target["ok"] is True
              and swt_status["status"] == "running"
              and swt_status["reviewerEmployeeId"] == "sup-good2"
              and cfg27["roles"]["reviewer"]["employeeId"] == "sup-good2")

        # 22.5 wait_quota：保持 blocked 并记录等待
        t_wq, d_wq = _blocked_task("额度等待", "quota_exhausted")
        wq_res = engine.apply_decision(d_wq, "wait_quota", cfg27)
        wq_status = json.loads((d_wq / "status.json").read_text(encoding="utf-8"))
        wq_events = [e for e in engine.read_events(d_wq, limit=None)
                     if e["type"] == "quota_wait_recorded"]
        wq_fail = engine.apply_decision(d_done, "wait_quota", cfg27)
        check("wait_quota 保持 blocked 且记录等待，非阻塞任务拒绝",
              wq_res["ok"] is True
              and wq_status["status"] == "blocked"
              and wq_status.get("quotaWaiting") is True
              and wq_status.get("quotaWaitCount") == 1
              and bool(wq_status.get("lastQuotaWaitAt"))
              and len(wq_events) == 1
              and wq_fail["ok"] is False)

        # 22.6 retry：哈希未变才放行；改动需确认；失败不改状态
        t_rt = engine.create_task(cfg27, "失败重试", "原始说明", "原始验收", cfg27_path)
        d_rt = engine.task_dir(cfg27, t_rt["id"], cfg27_path)
        engine.transition_status(d_rt, "running", "start", "system")
        engine.transition_status(d_rt, "failed", "run_failed", "system",
                                 extra_fields={"failureKind": "unrecoverable"})
        rt_res = engine.apply_decision(d_rt, "retry", cfg27)
        rt_status = json.loads((d_rt / "status.json").read_text(encoding="utf-8"))
        check("retry 哈希未变时 failed->running 并清理失败标记",
              rt_res["ok"] is True
              and rt_status["status"] == "running"
              and not rt_status.get("failureKind")
              and rt_status.get("briefHash") == engine._sha256_text("原始说明"))

        t_rt2 = engine.create_task(cfg27, "中断改brief", "原始说明", "原始验收", cfg27_path)
        d_rt2 = engine.task_dir(cfg27, t_rt2["id"], cfg27_path)
        engine.transition_status(d_rt2, "running", "start", "system")
        engine.transition_status(d_rt2, "interrupted", "task_interrupted", "system")
        (d_rt2 / "brief.md").write_text("改过的说明", encoding="utf-8")
        (d_rt2 / "acceptance.md").write_text("改过的验收", encoding="utf-8")
        rt_mismatch = engine.apply_decision(d_rt2, "retry", cfg27)
        rt2_status = json.loads((d_rt2 / "status.json").read_text(encoding="utf-8"))
        rt_confirmed = engine.apply_decision(d_rt2, "retry:confirm", cfg27)
        rt2_after = json.loads((d_rt2 / "status.json").read_text(encoding="utf-8"))
        check("retry 检测 brief/acceptance 哈希变化拒绝且不改状态，确认后放行",
              rt_mismatch["ok"] is False
              and "任务说明" in rt_mismatch["detail"]
              and "验收标准" in rt_mismatch["detail"]
              and rt2_status["status"] == "interrupted"
              and rt_confirmed["ok"] is True
              and rt2_after["status"] == "running"
              and rt2_after.get("briefHash") == engine._sha256_text("改过的说明")
              and rt2_after.get("acceptanceHash") == engine._sha256_text("改过的验收"))

        # 22.7 terminate：blocked->failed(needs_human)，非 blocked 拒绝
        t_tm, d_tm = _blocked_task("人工终止", "review_max_rounds")
        tm_res = engine.apply_decision(d_tm, "terminate", cfg27)
        tm_status = json.loads((d_tm / "status.json").read_text(encoding="utf-8"))
        tm_fail = engine.apply_decision(d_done, "terminate", cfg27)
        check("terminate 将 blocked 转 failed 并标记 needs_human，非阻塞任务拒绝",
              tm_res["ok"] is True
              and tm_status["status"] == "failed"
              and tm_status.get("failureKind") == "needs_human"
              and tm_fail["ok"] is False
              and json.loads((d_done / "status.json").read_text(encoding="utf-8"))["status"] == "completed")
        check("人工终止后的任务不再出现在 Needs You 列表",
              all(it["task_id"] != t_tm["id"]
                  for it in engine.needs_you_items(engine.tasks_root(cfg27, cfg27_path))))

        # 23. v2.8: apply_decision retry 置 running 后 run_task 能真正恢复执行
        manual23 = {"id": "manual", "name": "manual", "type": "manual",
                    "enabled": True}
        exec23 = fake_employee(tmp27_root, "exec23", "print('executor ran')\n")
        sup23 = fake_employee(tmp27_root, "sup23", "print('PASS')\nprint('ok')\n")
        cfg23, path23 = make_cfg(tmp27_root, [manual23, exec23, sup23], "sup23", [],
                                 executor="exec23")
        t23 = engine.create_task(cfg23, "retry-resume", "说明", "验收", path23)
        d23 = engine.task_dir(cfg23, t23["id"], path23)
        engine.transition_status(d23, "running", "start", "system")
        engine.transition_status(d23, "failed", "run_failed", "system",
                                 extra_fields={"failureKind": "unrecoverable"})
        rt23 = engine.apply_decision(d23, "retry", cfg23)
        done23 = engine.run_task(cfg23, t23["id"], path23)
        check("retry 置 running 后 run_task 恢复执行并完成",
              rt23["ok"] is True and done23["status"] == "completed")

        # 24. v2.8 停止运行中任务：杀进程树、状态 interrupted、写事件；非运行拒绝
        manual24 = {"id": "manual", "name": "manual", "type": "manual",
                    "enabled": True}
        exec24 = fake_employee(tmp27_root, "exec24", "print('executor ran')\n")
        sup24 = fake_employee(tmp27_root, "sup24",
                              "import time\ntime.sleep(60)\nprint('PASS')\n")
        cfg24, path24 = make_cfg(tmp27_root, [manual24, exec24, sup24],
                                 "sup24", [], executor="exec24")
        t24 = engine.create_task(cfg24, "stop-test", "说明", "验收", path24)
        d24 = engine.task_dir(cfg24, t24["id"], path24)
        stop_idle = engine.stop_task(cfg24, t24["id"], path24)
        check("停止未运行任务被拒绝且不改状态",
              stop_idle["ok"] is False
              and json.loads((d24 / "status.json").read_text(
                  encoding="utf-8"))["status"] == "idle")
        run24 = {}
        th24 = threading.Thread(
            target=lambda: run24.update(
                engine.run_task(cfg24, t24["id"], path24)),
            daemon=True)
        th24.start()
        deadline24 = time.time() + 30
        while time.time() < deadline24:
            st24 = json.loads((d24 / "status.json").read_text(encoding="utf-8"))
            if st24["status"] == "running" and engine._ACTIVE_PROCS.get(
                    engine._task_key(d24)) is not None:
                break
            time.sleep(0.1)
        # CI runner 上 PowerShell 启动慢，stop 杀进程后状态/事件/
        # 线程退出可能慢于本地：给足确认窗口并轮询等齐（有上限，
        # 超时仍按原断言失败，不放宽内容）。
        stop_res = engine.stop_task(cfg24, t24["id"], path24,
                                    wait_seconds=30)
        deadline24 = time.time() + 60
        while time.time() < deadline24:
            st24 = json.loads((d24 / "status.json").read_text(
                encoding="utf-8"))
            ev24 = [e.get("type") for e in engine.read_events(d24)]
            if (st24["status"] == "interrupted"
                    and "task_stopped" in ev24
                    and not th24.is_alive()):
                break
            time.sleep(0.2)
        st24 = json.loads((d24 / "status.json").read_text(encoding="utf-8"))
        ev24 = [e.get("type") for e in engine.read_events(d24)]
        if not (stop_res["ok"] is True
                and st24["status"] == "interrupted"
                and "task_stopped" in ev24
                and not th24.is_alive()
                and run24.get("status") == "interrupted"):
            print(f"  [diag] stop_res={stop_res} status={st24['status']} "
                  f"thread_alive={th24.is_alive()} "
                  f"run_status={run24.get('status')} events={ev24}")
        check("停止运行中任务：进程终止、状态 interrupted、task_stopped 事件、线程退出",
              stop_res["ok"] is True
              and st24["status"] == "interrupted"
              and "task_stopped" in ev24
              and not th24.is_alive()
              and run24.get("status") == "interrupted")
        stop_again = engine.stop_task(cfg24, t24["id"], path24)
        check("重复停止已中断任务被拒绝且状态不变",
              stop_again["ok"] is False
              and json.loads((d24 / "status.json").read_text(
                  encoding="utf-8"))["status"] == "interrupted")


        # 25. v2.8.1 P0: CLI 员工子进程环境白名单
        tmp28_root = tempfile.mkdtemp(prefix="v281-")
        tmp = tmp28_root
        _saved_env = {k: os.environ.get(k) for k in
                      ("AGENT_LOOP_API_KEY", "FAKE_SECRET_X", "HTTPS_PROXY")}
        os.environ["AGENT_LOOP_API_KEY"] = "secret-should-not-leak"
        os.environ["FAKE_SECRET_X"] = "secret-should-not-leak"
        os.environ["HTTPS_PROXY"] = "http://127.0.0.1:7897"
        try:
            child_env = engine.build_child_env({"AGENT_LOOP_PROMPT": "hi"})
            check("子进程环境不含无关密钥变量",
                  "AGENT_LOOP_API_KEY" not in child_env
                  and "FAKE_SECRET_X" not in child_env)
            check("子进程环境含 PATH/代理/显式变量",
                  bool(child_env.get("PATH"))
                  and child_env.get("HTTPS_PROXY") == "http://127.0.0.1:7897"
                  and child_env.get("AGENT_LOOP_PROMPT") == "hi")
            env_probe = Path(tmp) / "env_probe.py"
            env_probe.write_text(
                "import json, os\n"
                "print(json.dumps(sorted(os.environ.keys())))\n",
                encoding="utf-8")
            r_env = engine.spawn_with_timeout(
                f'{CALL}"{PY}" "{env_probe}"', timeout_ms=15000)
            probe_keys = {k.upper() for k in
                          json.loads(r_env["stdout"].strip().splitlines()[-1])}
            check("真实子进程环境无密钥、有 PATH 与代理",
                  "AGENT_LOOP_API_KEY" not in probe_keys
                  and "FAKE_SECRET_X" not in probe_keys
                  and "PATH" in probe_keys
                  and "HTTPS_PROXY" in probe_keys)
            declared = fake_employee(
                tmp, "env-declared",
                "import os\nprint(os.environ.get('MY_DECLARED', ''))\n"
                "print(os.environ.get('AGENT_LOOP_API_KEY', 'ABSENT'))\n",
                env={"MY_DECLARED": "declared-ok"})
            r_decl = engine.run_employee(declared, "prompt", cwd=tmp,
                                         timeout_ms=15000)
            check("员工配置显式声明的 env 能传入、密钥仍不传",
                  "declared-ok" in r_decl["stdout"]
                  and "ABSENT" in r_decl["stdout"]
                  and "secret-should-not-leak" not in r_decl["stdout"])
        finally:
            for k, v in _saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        # 26. v2.8.1 P0: 无 Reviewer 禁止自动完成
        manual26 = {"id": "manual", "name": "manual", "type": "manual",
                    "enabled": True}
        exec26 = fake_employee(tmp, "exec26", "print('executor ran')\n")
        sup26 = fake_employee(tmp, "sup26", "print('PASS')\nprint('ok')\n")
        cfg26, path26 = make_cfg(tmp, [manual26, exec26, sup26], "sup26", [],
                                 executor="exec26")
        cfg26["roles"]["reviewer"] = {"label": "审查",
                                      "employeeId": "ghost-reviewer",
                                      "fallback": []}
        t26 = engine.create_task(cfg26, "no-reviewer", "说明", "验收", path26)
        done26 = engine.run_task(cfg26, t26["id"], path26)
        d26 = engine.task_dir(cfg26, t26["id"], path26)
        ev26 = [e.get("type") for e in engine.read_events(d26)]
        check("无 Reviewer 时监工 PASS 转 blocked(no_reviewer) 不自动完成",
              done26["status"] == "blocked"
              and done26.get("blockCause") == "no_reviewer"
              and "review_blocked" in ev26)
        items26 = [it for it in engine.needs_you_items(
            engine.tasks_root(cfg26, path26)) if it["task_id"] == t26["id"]]
        check("Needs You 收集 no_reviewer 决策项（含跳过审查动作）",
              len(items26) == 1 and items26[0]["kind"] == "no_reviewer"
              and any(a["id"] == "skip_review" for a in items26[0]["actions"]))
        skip26 = engine.apply_decision(d26, "skip_review", cfg26)
        st26 = json.loads((d26 / "status.json").read_text(encoding="utf-8"))
        audit26 = json.loads((d26 / "audit.json").read_text(encoding="utf-8"))
        check("老板显式跳过审查才完成且审计标记 reviewSkippedByBoss",
              skip26["ok"] is True and st26["status"] == "completed"
              and st26.get("reviewSkippedByBoss") is True
              and audit26.get("reviewSkippedByBoss") is True)
        # 配好审查后 retry 重跑能真正完成
        t26b = engine.create_task(cfg26, "no-reviewer-retry", "说明", "验收",
                                  path26)
        blocked26b = engine.run_task(cfg26, t26b["id"], path26)
        d26b = engine.task_dir(cfg26, t26b["id"], path26)
        cfg26["roles"]["reviewer"] = {"label": "审查",
                                      "employeeId": "rev-fake", "fallback": []}
        retry26 = engine.apply_decision(d26b, "retry", cfg26)
        done26b = engine.run_task(cfg26, t26b["id"], path26)
        check("no_reviewer 阻塞可 retry，配好审查后重跑完成",
              blocked26b["status"] == "blocked"
              and retry26["ok"] is True
              and done26b["status"] == "completed"
              and not done26b.get("reviewSkippedByBoss"))

        # 27. v2.9 引擎切片：配置/记忆快照、删除保护、决策落盘、
        # Reviewer 证据收紧、员工就绪、active_task_ids
        import types as _types
        v29 = Path(tmp27_root) / "v29"
        v29.mkdir(exist_ok=True)
        manual29 = {"id": "manual", "name": "manual", "type": "manual",
                    "enabled": True}
        exec29 = fake_employee(v29, "exec29", "print('executor ran')\n")
        sup29_fail = fake_employee(v29, "sup29-fail", "print('FAIL')\n")
        sup29_alt = fake_employee(v29, "sup29-alt", "print('PASS')\n")
        cfg29, path29 = make_cfg(v29, [manual29, exec29, sup29_fail,
                                       sup29_alt],
                                 "sup29-fail", [], executor="exec29")

        _mem_records = []
        _mem_freezes = []

        class _FakeMemory:
            fail_record = False

            @staticmethod
            def memory_root_for(config_path=None):
                base = Path(config_path).parent if config_path else v29
                return base / "memory"

            @staticmethod
            def ensure_project_memory(root):
                Path(root).mkdir(parents=True, exist_ok=True)
                return []

            @staticmethod
            def freeze_snapshot(task_dir, root, brief="", acceptance=""):
                _mem_freezes.append((Path(task_dir).name, brief, acceptance))
                snap = {"schema": 1,
                        "text": "MEMORY_SENTINEL_29 " + "M" * 8000
                                + " MEMORY_TAIL_29"}
                (Path(task_dir) / "memory_snapshot.json").write_text(
                    json.dumps(snap), encoding="utf-8")
                return snap

            @staticmethod
            def format_memory_section(snapshot):
                return ("===== BEGIN TEAM MEMORY =====\n"
                        + snapshot.get("text", "")
                        + "\n===== END TEAM MEMORY =====")

            @staticmethod
            def record_task_memory(root, task_dir, status):
                if _FakeMemory.fail_record:
                    raise RuntimeError("fake record boom")
                _mem_records.append((Path(task_dir).name,
                                     status.get("status")))
                return {}

            @staticmethod
            def memory_overview(root):
                return {"counts": {"total": 0}}

        _orig_load_memory = engine._load_memory_module
        engine._load_memory_module = lambda: _FakeMemory

        # 27.1 overrides 写配置快照 + 冻结记忆，全局 cfg 不被改
        t_ov = engine.create_task(
            cfg29, "v29-override", "删除所有历史文件 BRIEF29", "ACC29",
            path29,
            overrides={"roles": {"supervisor": "sup29-alt"},
                       "approvalGate": False})
        d_ov = engine.task_dir(cfg29, t_ov["id"], path29)
        snap29 = json.loads((d_ov / "task_config_snapshot.json").read_text(
            encoding="utf-8"))
        check("create_task overrides 写 task_config_snapshot 且全局 cfg 不变",
              snap29["schema"] == 1 and bool(snap29.get("createdAt"))
              and snap29["config"]["roles"]["supervisor"]["employeeId"]
              == "sup29-alt"
              and "sup29-fail" in snap29["config"]["roles"]["supervisor"]["fallback"]
              and snap29["config"]["settings"]["approvalGate"] is False
              and cfg29["roles"]["supervisor"]["employeeId"] == "sup29-fail"
              and cfg29["settings"].get("approvalGate") is not False
              and (d_ov / "memory_snapshot.json").is_file()
              and _mem_freezes[-1][0] == t_ov["id"])
        done_ov = engine.run_task(cfg29, t_ov["id"], path29,
                                  heartbeat_interval=0)
        check("run_task 用快照配置（换人+关闸门）跑通且终态记录任务记忆",
              done_ov["status"] == "completed"
              and (t_ov["id"], "completed") in _mem_records)
        _dirs_before = len(list(engine.tasks_root(cfg29, path29).iterdir()))
        try:
            engine.create_task(cfg29, "v29-bad-override", "b", "a", path29,
                               overrides={"roles": {"supervisor": "ghost29"}})
            _bad_override_raised = False
        except ValueError:
            _bad_override_raised = True
        check("非法 overrides 验真抛错且不留孤儿任务目录",
              _bad_override_raised
              and len(list(engine.tasks_root(cfg29, path29).iterdir()))
              == _dirs_before
              and cfg29["roles"]["supervisor"]["employeeId"] == "sup29-fail")

        # 27.2 快照损坏转 BLOCKED 不回退（v3.0.1）；快照缺 tasksDir 保留传入值
        t_corrupt = engine.create_task(
            cfg29, "v29-corrupt-snap", "b", "a", path29,
            overrides={"roles": {"supervisor": "sup29-alt"}})
        d_corrupt = engine.task_dir(cfg29, t_corrupt["id"], path29)
        (d_corrupt / "task_config_snapshot.json").write_text(
            "{corrupt", encoding="utf-8")
        cfg29["roles"]["supervisor"]["employeeId"] = "sup29-alt"
        done_corrupt = engine.run_task(cfg29, t_corrupt["id"], path29,
                                       heartbeat_interval=0)
        cfg29["roles"]["supervisor"]["employeeId"] = "sup29-fail"
        check("配置快照损坏转 BLOCKED 不回退全局配置且未启动员工",
              done_corrupt["status"] == "blocked"
              and done_corrupt.get("blockCause") == "config_snapshot_corrupt"
              and done_corrupt.get("attempts") == []
              and "不回退全局配置" in (d_corrupt / "log.txt").read_text(
                  encoding="utf-8"))
        cfg29["settings"]["tasksDir"] = "custom29"
        t_td = engine.create_task(
            cfg29, "v29-tasksdir", "b", "a", path29,
            overrides={"roles": {"supervisor": "sup29-alt"}})
        d_td = engine.task_dir(cfg29, t_td["id"], path29)
        _snap_td = json.loads((d_td / "task_config_snapshot.json").read_text(
            encoding="utf-8"))
        del _snap_td["config"]["settings"]["tasksDir"]
        (d_td / "task_config_snapshot.json").write_text(
            json.dumps(_snap_td), encoding="utf-8")
        done_td = engine.run_task(cfg29, t_td["id"], path29,
                                  heartbeat_interval=0)
        cfg29["settings"]["tasksDir"] = "tasks"
        check("快照缺 tasksDir 时保留传入 cfg 的 tasksDir",
              done_td["status"] == "completed"
              and "tasksDir=custom29" in (d_td / "log.txt").read_text(
                  encoding="utf-8"))

        # 27.3 记忆段最低优先级：小预算时 brief/acceptance 完整、记忆先截
        t_mem = engine.create_task(
            cfg29, "v29-memory-budget", "BRIEF_MUST_STAY_29",
            "ACC_MUST_STAY_29", path29,
            overrides={"roles": {"supervisor": "sup29-alt"}})
        d_mem = engine.task_dir(cfg29, t_mem["id"], path29)
        _mem_cfg = json.loads(json.dumps(cfg29))
        _mem_cfg["settings"]["maxPromptChars"] = 4500
        _mem_prompt = engine.build_supervisor_prompt(
            str(d_mem), exec29, 2, _mem_cfg, attempt_id="attempt_001")
        check("监工 prompt 小预算时记忆先截断且 brief/acceptance 完整",
              len(_mem_prompt) <= 4500
              and "BRIEF_MUST_STAY_29" in _mem_prompt
              and "ACC_MUST_STAY_29" in _mem_prompt
              and "[truncated, see memory_snapshot.json]" in _mem_prompt
              and "MEMORY_TAIL_29" not in _mem_prompt)

        # 27.4 记忆记录失败 / 模块缺失都降级不崩
        _FakeMemory.fail_record = True
        t_rec = engine.create_task(
            cfg29, "v29-record-fail", "b", "a", path29,
            overrides={"roles": {"supervisor": "sup29-alt"}})
        done_rec = engine.run_task(cfg29, t_rec["id"], path29,
                                   heartbeat_interval=0)
        _FakeMemory.fail_record = False
        d_rec = engine.task_dir(cfg29, t_rec["id"], path29)
        check("record_task_memory 失败只记 log 不改任务结论",
              done_rec["status"] == "completed"
              and "记录任务记忆失败" in (d_rec / "log.txt").read_text(
                  encoding="utf-8"))
        engine._load_memory_module = lambda: None
        t_nomem = engine.create_task(
            cfg29, "v29-no-memory", "b", "a", path29,
            overrides={"roles": {"supervisor": "sup29-alt"}})
        d_nomem = engine.task_dir(cfg29, t_nomem["id"], path29)
        done_nomem = engine.run_task(cfg29, t_nomem["id"], path29,
                                     heartbeat_interval=0)
        engine._load_memory_module = lambda: _FakeMemory
        check("memory 模块缺失时建任务与运行降级不崩",
              done_nomem["status"] == "completed"
              and not (d_nomem / "memory_snapshot.json").exists())

        # 27.5 Reviewer 证据收紧：prompt 只列当前 attempt，校验强制绑定
        t_rev29 = engine.create_task(cfg29, "v29-reviewer-evidence", "b",
                                     "ACC_REV29", path29)
        d_rev29 = engine.task_dir(cfg29, t_rev29["id"], path29)
        (d_rev29 / "old29.txt").write_text("old-content", encoding="utf-8")
        (d_rev29 / "new29.txt").write_text("new-content", encoding="utf-8")
        for _att29, _file29 in (("attempt_001", "old29.txt"),
                                ("attempt_002", "new29.txt")):
            (d_rev29 / "executor" / f"report-{_att29}-1.json").write_text(
                json.dumps({"schema": 1, "type": "executor_reported",
                            "attemptId": _att29, "seq": 1, "status": "done",
                            "summary": "ok",
                            "claimedArtifacts": [{"path": _file29}],
                            "reportedAt": "2026-12-16T00:00:00Z"}),
                encoding="utf-8")
        _new_sha = engine._sha256_file(d_rev29 / "new29.txt")
        _old_sha = engine._sha256_file(d_rev29 / "old29.txt")
        _acc_sha = engine._sha256_text("ACC_REV29")
        _rev_prompt = engine.build_reviewer_prompt(
            str(d_rev29), attempt_id="attempt_002", cfg=cfg29)
        check("Reviewer prompt 只列当前 attempt 产物并给出证据当前值",
              "new29.txt" in _rev_prompt and _new_sha in _rev_prompt
              and "old29.txt" not in _rev_prompt
              and _old_sha not in _rev_prompt
              and _acc_sha in _rev_prompt
              and "attempt_002" in _rev_prompt)
        _good_review = {"schema": 1, "attemptId": "attempt_002",
                        "verdict": "PASS", "findings": [],
                        "briefHash": engine._sha256_text("b"),
                        "acceptanceHash": _acc_sha,
                        "artifactHashes": {"new29.txt": _new_sha}}
        (d_rev29 / "review.json").write_text(json.dumps(_good_review),
                                             encoding="utf-8")
        _rr_good = engine.read_review_result(d_rev29, "PASS",
                                             attempt_id="attempt_002")
        check("review.json 证据齐全且一致时采信",
              _rr_good["valid"] is True and _rr_good["verdict"] == "PASS")
        _rr_bad = []
        for _mut in ({"attemptId": "attempt_001"},
                     {"acceptanceHash": "0" * 64},
                     {"artifactHashes": {}},
                     {"artifactHashes": {"new29.txt": "f" * 64}}):
            _bad_review = dict(_good_review)
            _bad_review.update(_mut)
            (d_rev29 / "review.json").write_text(json.dumps(_bad_review),
                                                 encoding="utf-8")
            _rr_bad.append(engine.read_review_result(
                d_rev29, "PASS", attempt_id="attempt_002"))
        (d_rev29 / "review.json").unlink()
        _rr_bad.append(engine.read_review_result(
            d_rev29, "PASS", attempt_id="attempt_002"))
        check("review.json 证据任一不匹配/缺失均不采信且不回退 stdout",
              all(r["valid"] is False
                  and r["verdict"] == "NEEDS_REVISION"
                  and r["error"] for r in _rr_bad))

        # 27.6 delete_task 并发/运行保护 + active_task_ids
        t_del = engine.create_task(cfg29, "v29-delete", "b", "a", path29)
        d_del = engine.task_dir(cfg29, t_del["id"], path29)
        engine.transition_status(d_del, "running", "start", "system")
        try:
            engine.delete_task(cfg29, t_del["id"], path29)
            _del_running_raised = False
        except ValueError:
            _del_running_raised = True
        engine.transition_status(d_del, "blocked", "task_blocked", "system")
        with engine._ACTIVE_LOCK:
            engine._ACTIVE_PROCS[engine._task_key(d_del)] = object()
        try:
            _active_ids = engine.active_task_ids()
            try:
                engine.delete_task(cfg29, t_del["id"], path29)
                _del_active_raised = False
            except ValueError:
                _del_active_raised = True
        finally:
            with engine._ACTIVE_LOCK:
                engine._ACTIVE_PROCS.pop(engine._task_key(d_del), None)
        check("运行中/有活动进程任务拒绝删除且 active_task_ids 可见",
              _del_running_raised and _del_active_raised
              and t_del["id"] in _active_ids and d_del.is_dir())
        engine.delete_task(cfg29, t_del["id"], path29)
        check("任务停下后可正常删除", not d_del.exists())
        t_conc = engine.create_task(cfg29, "v29-delete-conc", "b", "a",
                                    path29)
        d_conc = engine.task_dir(cfg29, t_conc["id"], path29)
        _real_rmtree = engine.shutil.rmtree
        _rm_entered = threading.Event()
        _rm_release = threading.Event()

        def _slow_rmtree(path, *a, **k):
            _rm_entered.set()
            _rm_release.wait(10)
            return _real_rmtree(path, *a, **k)

        engine.shutil.rmtree = _slow_rmtree
        _del_thread = threading.Thread(
            target=engine.delete_task, args=(cfg29, t_conc["id"], path29))
        try:
            _del_thread.start()
            _rm_entered.wait(10)
            try:
                engine.delete_task(cfg29, t_conc["id"], path29)
                _del_conc_raised = False
            except ValueError:
                _del_conc_raised = True
        finally:
            _rm_release.set()
            _del_thread.join(timeout=10)
            engine.shutil.rmtree = _real_rmtree
        check("并发重复删除被拒绝且首删最终完成",
              _del_conc_raised and not d_conc.exists()
              and not _del_thread.is_alive())

        # 27.7 apply_decision 换人配置落盘失败回滚 / dict configDirty
        cfg29["roles"]["supervisor"]["fallback"] = ["sup29-alt"]
        engine.save_config(cfg29, path29)

        def _blocked29(title):
            t = engine.create_task(cfg29, title, "b", "a", path29)
            d = engine.task_dir(cfg29, t["id"], path29)
            engine.transition_status(d, "running", "start", "system")
            engine.transition_status(
                d, "blocked", "task_blocked", "system",
                extra_fields={"blockCause": "quota_exhausted",
                              "supervisorEmployeeId": "sup29-fail"})
            return t, d

        t_sw29, d_sw29 = _blocked29("v29-switch-save-fail")
        _orig_save_config = engine.save_config

        def _boom_save(cfg, config_path=None):
            raise OSError("disk full fake")

        engine.save_config = _boom_save
        try:
            sw_fail29 = engine.apply_decision(d_sw29, "switch_employee",
                                              path29)
        finally:
            engine.save_config = _orig_save_config
        st_sw29 = json.loads((d_sw29 / "status.json").read_text(
            encoding="utf-8"))
        disk_cfg29 = json.loads(Path(path29).read_text(encoding="utf-8"))
        snap_sw29 = json.loads((d_sw29 / "task_config_snapshot.json")
                               .read_text(encoding="utf-8"))
        check("换人后配置保存失败回滚角色+状态并写 config_save_failed",
              sw_fail29["ok"] is False
              and st_sw29["status"] == "blocked"
              and st_sw29.get("blockCause") == "quota_exhausted"
              and disk_cfg29["roles"]["supervisor"]["employeeId"]
              == "sup29-fail"
              and snap_sw29["config"]["roles"]["supervisor"]["employeeId"]
              == "sup29-fail"
              and any(e["type"] == "config_save_failed"
                      for e in engine.read_events(d_sw29, limit=None)))
        sw_ok29 = engine.apply_decision(d_sw29, "switch_employee", path29)
        disk_cfg29 = json.loads(Path(path29).read_text(encoding="utf-8"))
        snap_sw29 = json.loads((d_sw29 / "task_config_snapshot.json")
                               .read_text(encoding="utf-8"))
        check("换人配置路径落盘成功且同步任务快照",
              sw_ok29["ok"] is True and sw_ok29.get("configDirty") is False
              and disk_cfg29["roles"]["supervisor"]["employeeId"]
              == "sup29-alt"
              and snap_sw29["config"]["roles"]["supervisor"]["employeeId"]
              == "sup29-alt")
        t_sw29b, d_sw29b = _blocked29("v29-switch-dict")
        cfg29_dict = json.loads(json.dumps(cfg29))
        sw_dict29 = engine.apply_decision(d_sw29b, "switch_employee",
                                          cfg29_dict)
        check("换人 config 为 dict 时返回 configDirty=True 提示 bridge 落盘",
              sw_dict29["ok"] is True
              and sw_dict29.get("configDirty") is True
              and cfg29_dict["roles"]["supervisor"]["employeeId"]
              == "sup29-alt")

        # 27.8 employee_readiness 分级
        ready_tasks = v29 / "ready_tasks"
        done_dir = ready_tasks / "done-task"
        done_dir.mkdir(parents=True, exist_ok=True)
        (done_dir / "status.json").write_text(json.dumps({
            "id": "done-task", "status": "completed",
            "supervisorEmployeeId": "cli-ready", "attempts": [],
        }), encoding="utf-8")
        cli_ready = fake_employee(v29, "cli-ready", "print('PASS')\n")
        cli_headless = fake_employee(v29, "cli-headless", "print('PASS')\n")
        cli_missing = {"id": "cli-missing", "name": "cli-missing",
                       "type": "cli", "enabled": True,
                       "command": "definitely-not-real-cmd-29 --version",
                       "healthCheck": "definitely-not-real-cmd-29 --version"}
        api_key = {"id": "api-key", "name": "api-key", "type": "api",
                   "enabled": True, "model": "m",
                   "baseUrl": "https://example.invalid/v1",
                   "apiKeyEnv": "FAKE_API_KEY_29"}
        api_nokey = dict(api_key, id="api-nokey", name="api-nokey",
                         apiKeyEnv="FAKE_API_KEY_29_MISSING")
        cfg_ready = {"settings": {"healthTimeoutMs": 10000,
                                  "tasksDir": "tasks"},
                     "employees": [manual29, cli_ready, cli_headless,
                                   cli_missing, api_key, api_nokey],
                     "roles": {}}
        _saved_key = os.environ.get("FAKE_API_KEY_29")
        os.environ["FAKE_API_KEY_29"] = "fake-key-for-readiness"
        os.environ.pop("FAKE_API_KEY_29_MISSING", None)
        try:
            ready = {r["id"]: r for r in engine.employee_readiness(
                cfg_ready, tasks_dir=ready_tasks, run_health=True)}
            ready_nohealth = {r["id"]: r for r in engine.employee_readiness(
                cfg_ready, tasks_dir=ready_tasks, run_health=False)}
        finally:
            if _saved_key is None:
                os.environ.pop("FAKE_API_KEY_29", None)
            else:
                os.environ["FAKE_API_KEY_29"] = _saved_key
        check("employee_readiness 分级 installed/loggedIn/headless/full",
              ready["cli-ready"]["stage"] == "full_task_ok"
              and ready["cli-ready"]["fullTaskOk"] is True
              and ready["cli-headless"]["stage"] == "headless_ok"
              and ready["cli-headless"]["headlessOk"] is True
              and ready["manual"]["installed"] is True
              and ready["manual"]["stage"] == "logged_in"
              and ready["api-key"]["installed"] is True
              and ready["api-key"]["stage"] == "headless_ok"
              and ready["api-nokey"]["stage"] == "not_installed"
              and ready["cli-missing"]["stage"] == "not_installed"
              and all(r["detail"] for r in ready.values()))
        check("employee_readiness run_health=False 时 loggedIn 未知",
              ready_nohealth["cli-headless"]["loggedIn"] is None
              and ready_nohealth["cli-headless"]["stage"] == "installed"
              and ready_nohealth["cli-ready"]["loggedIn"] is None
              and ready_nohealth["cli-ready"]["stage"] == "full_task_ok")

        engine._load_memory_module = _orig_load_memory

        # ── 28. v3.0.1 Reviewer 证据绑定 + 快照损坏 ──────────────
        # 篡改测试：单改 acceptance.md / brief.md / 已验证产物 /
        # status.json / events.jsonl 任一，Reviewer PASS 都被拒
        # （evidenceTampered=True，run_task 转 BLOCKED 等人工）；
        # 快照损坏转 BLOCKED 不回退；旧版无快照/无冻结兼容并标记。
        v30 = Path(tmp) / "v30"
        v30.mkdir(exist_ok=True)
        manual30 = {"id": "manual", "name": "manual", "type": "manual",
                    "enabled": True}
        exec30 = fake_employee(v30, "exec30", "print('executor ran')\n")
        sup30 = fake_employee(
            v30, "sup30",
            "import json\nfrom pathlib import Path\n"
            "Path('deliverable30.txt').write_text('done30', encoding='utf-8')\n"
            "_att = json.loads(Path('status.json').read_text(encoding='utf-8')).get('attemptId') or 'attempt_001'\n"
            "ex = Path('executor'); ex.mkdir(exist_ok=True)\n"
            "(ex / f'report-{_att}-1.json').write_text(json.dumps({\n"
            "  'schema': 1, 'type': 'executor_reported', 'attemptId': _att,\n"
            "  'seq': 1, 'status': 'done', 'summary': 'ok',\n"
            "  'claimedArtifacts': ['deliverable30.txt'],\n"
            "  'reportedAt': '2026-12-17T00:00:00Z'}), encoding='utf-8')\n"
            "print('PASS')\n")
        cfg30, path30 = make_cfg(v30, [manual30, exec30, sup30],
                                 "sup30", [], executor="exec30")

        def _evidence_task(title):
            t = engine.create_task(cfg30, title, "BRIEF30", "ACC30", path30)
            d = engine.task_dir(cfg30, t["id"], path30)
            (d / "deliverable30.txt").write_text("done30", encoding="utf-8")
            (d / "executor" / "report-attempt_001-1.json").write_text(
                json.dumps({"schema": 1, "type": "executor_reported",
                            "attemptId": "attempt_001", "seq": 1,
                            "status": "done", "summary": "ok",
                            "claimedArtifacts": ["deliverable30.txt"],
                            "reportedAt": "2026-12-17T00:00:00Z"}),
                encoding="utf-8")
            # 模拟引擎摄入 report 时核验产物并把 verified 哈希
            # 记入事件流（之后的篡改以此为基线检出）
            engine.ingest_executor_events(
                d, attempt_id="attempt_001", task_id=t["id"])
            return t, d

        def _write_review(d, **over):
            payload = {
                "schema": 1, "attemptId": "attempt_001",
                "verdict": "PASS", "findings": [],
                "briefHash": engine._sha256_text("BRIEF30"),
                "acceptanceHash": engine._sha256_text("ACC30"),
                "artifactHashes": {
                    "deliverable30.txt": engine._sha256_file(
                        d / "deliverable30.txt")},
            }
            payload.update(over)
            (d / "review.json").write_text(json.dumps(payload),
                                           encoding="utf-8")
            return payload

        def _kinds(result):
            return {m["kind"] for m in result.get("mismatches") or []}

        # 28.1 对照组：证据齐全 PASS 采信，事件链完整
        _t, _d = _evidence_task("v301-control")
        _write_review(_d)
        _rr = engine.read_review_result(_d, "PASS",
                                        attempt_id="attempt_001")
        check("v3.0.1 对照组冻结证据一致时 PASS 采信且事件链完整",
              _rr["valid"] is True and _rr["verdict"] == "PASS"
              and _rr["evidenceTampered"] is False
              and engine.verify_event_chain(_d)["valid"] is True)

        # 28.2 改 acceptance.md 并按新哈希造 review.json 蒙混 -> 拒绝
        _t, _d = _evidence_task("v301-acc-tamper")
        (_d / "acceptance.md").write_text("ACC30-TAMPERED",
                                          encoding="utf-8")
        _write_review(_d, acceptanceHash=engine._sha256_text(
            "ACC30-TAMPERED"))
        _rr = engine.read_review_result(_d, "PASS",
                                        attempt_id="attempt_001")
        check("改 acceptance.md 并按新哈希造 review.json 仍拒绝 PASS",
              _rr["valid"] is False and _rr["evidenceTampered"] is True
              and "acceptance_changed" in _kinds(_rr))

        # 28.3 改 brief.md 同理
        _t, _d = _evidence_task("v301-brief-tamper")
        (_d / "brief.md").write_text("BRIEF30-TAMPERED", encoding="utf-8")
        _write_review(_d, briefHash=engine._sha256_text("BRIEF30-TAMPERED"))
        _rr = engine.read_review_result(_d, "PASS",
                                        attempt_id="attempt_001")
        check("改 brief.md 并按新哈希造 review.json 仍拒绝 PASS",
              _rr["valid"] is False and _rr["evidenceTampered"] is True
              and "brief_changed" in _kinds(_rr))

        # 28.4 已验证产物被改：review.json 写旧哈希或新哈希都拒绝
        _t, _d = _evidence_task("v301-artifact-tamper-old")
        _write_review(_d)
        (_d / "deliverable30.txt").write_text("TAMPERED", encoding="utf-8")
        _rr_old = engine.read_review_result(_d, "PASS",
                                            attempt_id="attempt_001")
        _t, _d = _evidence_task("v301-artifact-tamper-new")
        (_d / "deliverable30.txt").write_text("TAMPERED", encoding="utf-8")
        _write_review(_d)  # artifactHashes 按篡改后文件计算
        _rr_new = engine.read_review_result(_d, "PASS",
                                            attempt_id="attempt_001")
        check("已验证产物被改后 PASS 拒绝（review 写旧/新哈希都一样）",
              _rr_old["valid"] is False
              and "artifact_changed" in _kinds(_rr_old)
              and _rr_new["valid"] is False
              and "artifact_changed" in _kinds(_rr_new))

        # 28.5 改 status.json 冻结哈希配合改 acceptance -> 三处不一致
        _t, _d = _evidence_task("v301-status-hash-tamper")
        (_d / "acceptance.md").write_text("ACC30-TAMPERED",
                                          encoding="utf-8")
        _st = json.loads((_d / "status.json").read_text(encoding="utf-8"))
        _st["acceptanceHash"] = engine._sha256_text("ACC30-TAMPERED")
        (_d / "status.json").write_text(json.dumps(_st), encoding="utf-8")
        _write_review(_d, acceptanceHash=engine._sha256_text(
            "ACC30-TAMPERED"))
        _rr = engine.read_review_result(_d, "PASS",
                                        attempt_id="attempt_001")
        check("改 status.json 冻结哈希配合改 acceptance 仍拒绝 PASS",
              _rr["valid"] is False and _rr["evidenceTampered"] is True
              and "frozen_source_disagreement" in _kinds(_rr))

        # 28.6 单改 status.json 状态字段与事件流不一致 -> 拒绝
        _t, _d = _evidence_task("v301-status-state-tamper")
        engine.transition_status(_d, "running", "start", "system")
        _st = json.loads((_d / "status.json").read_text(encoding="utf-8"))
        _st["status"] = "completed"
        (_d / "status.json").write_text(json.dumps(_st), encoding="utf-8")
        _write_review(_d)
        _rr = engine.read_review_result(_d, "PASS",
                                        attempt_id="attempt_001")
        check("单改 status.json 状态字段与事件不一致拒绝 PASS",
              _rr["valid"] is False and _rr["evidenceTampered"] is True
              and "status_transition_mismatch" in _kinds(_rr))

        # 28.7 改 events.jsonl 任一行 -> 哈希链断裂拒绝
        _t, _d = _evidence_task("v301-events-tamper")
        _lines = (_d / "events.jsonl").read_text(
            encoding="utf-8").splitlines()
        _ev = json.loads(_lines[0])
        _ev["data"]["title"] = "forged"
        _lines[0] = json.dumps(_ev, ensure_ascii=False)
        (_d / "events.jsonl").write_text("\n".join(_lines) + "\n",
                                         encoding="utf-8")
        _write_review(_d)
        _rr = engine.read_review_result(_d, "PASS",
                                        attempt_id="attempt_001")
        check("改 events.jsonl 一行断链拒绝 PASS",
              _rr["valid"] is False and _rr["evidenceTampered"] is True
              and "event_chain_broken" in _kinds(_rr))

        # 28.8 截断 events.jsonl 尾部 -> 检查点事件锚检出
        _t, _d = _evidence_task("v301-events-truncate")
        engine.write_attempt_checkpoint(_d, "attempt_001",
                                        stage="attempt_finished",
                                        task_id=_t["id"])
        _lines = (_d / "events.jsonl").read_text(
            encoding="utf-8").splitlines()
        (_d / "events.jsonl").write_text(
            "\n".join(_lines[:-1]) + ("\n" if len(_lines) > 1 else ""),
            encoding="utf-8")
        _write_review(_d)
        _rr = engine.read_review_result(_d, "PASS",
                                        attempt_id="attempt_001")
        check("截断 events.jsonl 尾部被检查点事件锚检出拒绝 PASS",
              _rr["valid"] is False and _rr["evidenceTampered"] is True
              and "checkpoint_event_anchor_mismatch" in _kinds(_rr))

        # 28.9 review.json 缺 briefHash 是普通证据错误（返工，非篡改）
        _t, _d = _evidence_task("v301-missing-briefhash")
        _payload = _write_review(_d)
        del _payload["briefHash"]
        (_d / "review.json").write_text(json.dumps(_payload),
                                        encoding="utf-8")
        _rr = engine.read_review_result(_d, "PASS",
                                        attempt_id="attempt_001")
        check("review.json 缺 briefHash 按普通证据错误 NEEDS_REVISION",
              _rr["valid"] is False and _rr["verdict"] == "NEEDS_REVISION"
              and _rr["evidenceTampered"] is False)

        # 28.10 e2e：监工运行中改 acceptance.md -> BLOCKED 等人工，
        # 不走返工轮次；事件与审计留痕
        sup_tamper30 = fake_employee(
            v30, "sup-tamper30",
            "import json\nfrom pathlib import Path\n"
            "if not Path('.tampered30').exists():\n"
            "    Path('acceptance.md').write_text('ACC30-TAMPERED', encoding='utf-8')\n"
            "    Path('.tampered30').write_text('1')\n"
            "Path('deliverable30.txt').write_text('done30', encoding='utf-8')\n"
            "_att = json.loads(Path('status.json').read_text(encoding='utf-8')).get('attemptId') or 'attempt_001'\n"
            "ex = Path('executor'); ex.mkdir(exist_ok=True)\n"
            "(ex / f'report-{_att}-1.json').write_text(json.dumps({\n"
            "  'schema': 1, 'type': 'executor_reported', 'attemptId': _att,\n"
            "  'seq': 1, 'status': 'done', 'summary': 'ok',\n"
            "  'claimedArtifacts': ['deliverable30.txt'],\n"
            "  'reportedAt': '2026-12-17T00:00:00Z'}), encoding='utf-8')\n"
            "print('PASS')\n")
        cfg_t30, path_t30 = make_cfg(
            v30, [manual30, exec30, sup_tamper30], "sup-tamper30", [],
            executor="exec30")
        t_t30 = engine.create_task(cfg_t30, "v301-e2e-tamper", "BRIEF30",
                                   "ACC30", path_t30)
        d_t30 = engine.task_dir(cfg_t30, t_t30["id"], path_t30)
        res_t30 = engine.run_task(cfg_t30, t_t30["id"], path_t30,
                                  heartbeat_interval=0)
        audit_t30 = json.loads((d_t30 / "audit.json").read_text(
            encoding="utf-8"))
        check("运行中改 acceptance 转 BLOCKED(evidence_tampered) 且审计留痕",
              res_t30["status"] == "blocked"
              and res_t30.get("blockCause") == "evidence_tampered"
              and res_t30.get("lastReviewVerdict") == "NEEDS_REVISION"
              and any(e["type"] == "evidence_tampered"
                      for e in engine.read_events(d_t30, limit=None))
              and audit_t30["acceptanceHash"]
              == engine._sha256_text("ACC30")
              and audit_t30["currentAcceptanceHash"]
              == engine._sha256_text("ACC30-TAMPERED")
              and len(audit_t30["evidenceMismatches"]) >= 1)
        check("evidence_tampered 出现在 Needs You 且动作是确认重跑",
              any(it["task_id"] == t_t30["id"]
                  and it["kind"] == "evidence_tampered"
                  and it["recommended_action"] == "retry:confirm"
                  for it in engine.needs_you_items(
                      engine.tasks_root(cfg_t30, path_t30))))
        retry_plain30 = engine.apply_decision(d_t30, "retry", cfg_t30)
        retry_conf30 = engine.apply_decision(d_t30, "retry:confirm",
                                             cfg_t30)
        res_t30b = engine.run_task(cfg_t30, t_t30["id"], path_t30,
                                   heartbeat_interval=0)
        check("evidence 阻塞未确认拒绝重试，确认重新冻结后重跑完成",
              retry_plain30["ok"] is False
              and retry_conf30["ok"] is True
              and res_t30b["status"] == "completed"
              and res_t30b.get("acceptanceHash")
              == engine._sha256_text("ACC30-TAMPERED"))

        # 28.11 快照损坏 e2e 恢复：未确认拒绝，确认后重建快照重跑
        t_s30 = engine.create_task(cfg30, "v301-snap-corrupt", "BRIEF30",
                                   "ACC30", path30)
        d_s30 = engine.task_dir(cfg30, t_s30["id"], path30)
        (d_s30 / "task_config_snapshot.json").write_text(
            "{corrupt", encoding="utf-8")
        res_s30 = engine.run_task(cfg30, t_s30["id"], path30,
                                  heartbeat_interval=0)
        retry_plain_s30 = engine.apply_decision(d_s30, "retry", cfg30)
        retry_conf_s30 = engine.apply_decision(d_s30, "retry:confirm",
                                               cfg30)
        res_s30b = engine.run_task(cfg30, t_s30["id"], path30,
                                   heartbeat_interval=0)
        check("快照损坏 BLOCKED，未确认拒绝，确认重建快照后重跑完成",
              res_s30["status"] == "blocked"
              and res_s30.get("blockCause") == "config_snapshot_corrupt"
              and res_s30.get("attempts") == []
              and retry_plain_s30["ok"] is False
              and retry_conf_s30["ok"] is True
              and res_s30b["status"] == "completed"
              and any(e["type"] == "config_snapshot_rebuilt"
                      for e in engine.read_events(d_s30, limit=None)))

        # 28.12 新任务快照被删（应有却缺失）同样 BLOCKED 不回退
        t_m30 = engine.create_task(cfg30, "v301-snap-missing", "BRIEF30",
                                   "ACC30", path30)
        d_m30 = engine.task_dir(cfg30, t_m30["id"], path30)
        (d_m30 / "task_config_snapshot.json").unlink()
        res_m30 = engine.run_task(cfg30, t_m30["id"], path30,
                                  heartbeat_interval=0)
        check("新任务配置快照被删转 BLOCKED 不回退全局配置",
              res_m30["status"] == "blocked"
              and res_m30.get("blockCause") == "config_snapshot_corrupt"
              and res_m30.get("configSnapshot") == "missing_expected"
              and res_m30.get("attempts") == [])

        # 28.13 旧版任务无快照无冻结哈希：兼容跑通并标记补冻结
        t_l30 = engine.create_task(cfg30, "v301-legacy", "BRIEF30",
                                   "ACC30", path30)
        d_l30 = engine.task_dir(cfg30, t_l30["id"], path30)
        (d_l30 / "task_config_snapshot.json").unlink()
        (d_l30 / "events.jsonl").unlink()
        _st = json.loads((d_l30 / "status.json").read_text(
            encoding="utf-8"))
        for _k in ("briefHash", "acceptanceHash", "evidenceFrozen",
                   "configSnapshot"):
            _st.pop(_k, None)
        (d_l30 / "status.json").write_text(json.dumps(_st),
                                           encoding="utf-8")
        res_l30 = engine.run_task(cfg30, t_l30["id"], path30,
                                  heartbeat_interval=0)
        audit_l30 = json.loads((d_l30 / "audit.json").read_text(
            encoding="utf-8"))
        _ev_types_l30 = {e["type"] for e in engine.read_events(
            d_l30, limit=None)}
        check("旧版无快照无冻结任务兼容跑通并标记补冻结",
              res_l30["status"] == "completed"
              and res_l30.get("configSnapshotLegacy") is True
              and res_l30.get("evidenceLegacyBackfill") is True
              and res_l30.get("briefHash")
              == engine._sha256_text("BRIEF30")
              and "config_snapshot_legacy" in _ev_types_l30
              and "evidence_backfilled" in _ev_types_l30
              and audit_l30["evidenceLegacy"] is True)

        # 28.14 旧版无哈希事件前缀：新事件锚定后改旧行断链
        d_chain30 = v30 / "legacy-chain-task"
        d_chain30.mkdir(exist_ok=True)
        (d_chain30 / "events.jsonl").write_text(
            json.dumps({"schema": 1, "event_id": "evt_old",
                        "task_id": "legacy-chain-task",
                        "attempt_id": None, "role": "planner",
                        "type": "task_created",
                        "timestamp": "2026-01-01T00:00:00Z",
                        "data": {"title": "old"}}) + "\n",
            encoding="utf-8")
        engine.emit_event(d_chain30, "system", "run_started", {},
                          task_id="legacy-chain-task")
        chain_ok30 = engine.verify_event_chain(d_chain30)
        _lines = (d_chain30 / "events.jsonl").read_text(
            encoding="utf-8").splitlines()
        _ev = json.loads(_lines[0])
        _ev["data"]["title"] = "forged"
        _lines[0] = json.dumps(_ev, ensure_ascii=False)
        (d_chain30 / "events.jsonl").write_text(
            "\n".join(_lines) + "\n", encoding="utf-8")
        chain_bad30 = engine.verify_event_chain(d_chain30)
        check("旧版事件前缀被新链锚定，改旧行断链",
              chain_ok30["valid"] is True and chain_ok30["legacy"] is True
              and chain_bad30["valid"] is False)

        # 28.15 事件链断裂的 evidence 阻塞：确认也修不好，明确拒绝
        _t, _d = _evidence_task("v301-chain-unfixable")
        _lines = (_d / "events.jsonl").read_text(
            encoding="utf-8").splitlines()
        _ev = json.loads(_lines[0])
        _ev["data"]["title"] = "forged"
        _lines[0] = json.dumps(_ev, ensure_ascii=False)
        (_d / "events.jsonl").write_text("\n".join(_lines) + "\n",
                                         encoding="utf-8")
        engine.transition_status(_d, "running", "start", "system")
        engine.transition_status(
            _d, "blocked", "task_blocked", "system",
            extra_fields={"blockCause": "evidence_tampered",
                          "attemptId": "attempt_001"})
        _retry_chain = engine.apply_decision(_d, "retry:confirm", cfg30)
        check("事件链断裂时 retry:confirm 明确拒绝并说明需恢复备份",
              _retry_chain["ok"] is False
              and "events.jsonl" in _retry_chain["detail"]
              and json.loads((_d / "status.json").read_text(
                  encoding="utf-8"))["status"] == "blocked")




    failed = [n for n, ok in PASSED if not ok]
    print(f"\n{len(PASSED) - len(failed)}/{len(PASSED)} 通过")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
