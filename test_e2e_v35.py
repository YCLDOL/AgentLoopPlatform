"""v3.5 切片2 桌面 Mock E2E 自测：headless-bridge 全链路 + 桌面分层。

运行：python test_e2e_v35.py
- headless-bridge 链路全断言（CI windows-latest 可跑，不起窗口、
  不耗额度）：隔离 config -> Bridge 建任务 -> Mock 跑通 ->
  hello.txt/review PASS/events.jsonl/status.json -> 推送事件 ->
  新 Bridge 实例重启恢复一致 -> 真实 config.json 未被碰。
- 桌面真窗口：无 GUI/pywebview 时断言 SKIP 路径正确（skipped=True、
  有原因、CLI 退出码 2，不假绿）；有 GUI 时真跑桌面 E2E 并断言
  通过（本地/桌面）。AGENT_LOOP_E2E_SKIP_DESKTOP=1 强制 SKIP 路径。
- CLI 退出码：headless 通过=0，桌面 SKIP=2（有 GUI 时桌面=0）。
"""
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import e2e_desktop_mock as e2e  # noqa: E402

PASSED = []
HERE = Path(__file__).resolve().parent


def check(name, cond):
    PASSED.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    assert cond, name


def step_map(result):
    return {s["name"]: s for s in result["steps"]}


def run_cli(*args, env_extra=None):
    env = dict(os.environ)
    env.update(env_extra or {})
    proc = subprocess.run(
        [sys.executable, str(HERE / "e2e_desktop_mock.py"), *args],
        capture_output=True, text=True, timeout=300, env=env)
    return proc


def main():
    # ---- 1. headless-bridge 全链路 ----
    result = e2e.run_headless(timeout=90)
    steps = step_map(result)
    check("headless 整体通过", result["ok"] and not result["skipped"])
    check("headless 无失败步",
          all(s["status"] == "pass" for s in result["steps"]))
    for name in ("isolated_config_written", "bridge_create_task",
                 "task_completed", "bridge_push_events",
                 "disk_status_json", "disk_hello_txt", "disk_review_pass",
                 "disk_events_jsonl", "restart_reconcile",
                 "restart_state_consistent",
                 "disk_after_restart_events_jsonl",
                 "real_config_untouched"):
        check(f"headless 步 {name} 通过",
              steps.get(name, {}).get("status") == "pass")
    ev = result["evidence"]
    check("产物 hello.txt 内容正确",
          ev.get("hello") == "Hello, AgentLoopPlatform")
    check("Reviewer PASS", ev.get("review_verdict") == "PASS")
    check("磁盘状态 completed", ev.get("disk_status") == "completed")
    check("关键事件齐全",
          all(t in ev.get("event_types", [])
              for t in e2e.REQUIRED_EVENT_TYPES))
    check("events 哈希链有效",
          (ev.get("event_chain") or {}).get("valid") is True)
    pushed = ev.get("pushed_event_types") or []
    check("bridge 推送含 task_started->task_done（可夹 log 推送）",
          "task_started" in pushed and "task_done" in pushed
          and pushed.index("task_started") < pushed.index("task_done"))
    check("重启前后快照一致且 completed",
          ev.get("snapshot_before") == ev.get("snapshot_after")
          and ev["snapshot_after"]["status"] == "completed"
          and ev["snapshot_after"]["events_count"]
          == ev["events_count"] > 0)
    check("通过后临时目录已清理（不留垃圾）",
          result["workdir"] is None and not result["workdir_kept"])

    # ---- 2. CLI headless：退出码 0 + JSON 结构 ----
    proc = run_cli("--headless-bridge", "--json")
    check("CLI headless 退出码 0", proc.returncode == 0)
    cli = json.loads(proc.stdout)
    check("CLI JSON 结构完整",
          cli["mode"] == "headless-bridge" and cli["ok"] is True
          and cli["task_id"] and cli["steps"]
          and all(set(s) == {"name", "status", "detail"}
                  for s in cli["steps"]))

    # ---- 3. 桌面真窗口分层：无 GUI 必须 SKIP 不假绿 ----
    reason = e2e.desktop_unavailable_reason()
    if reason:
        desk = e2e.run_desktop(timeout=60)
        check("桌面无 GUI 时 skipped 且有原因",
              desk["skipped"] is True and desk["ok"] is False
              and desk["skip_reason"] == reason)
        check("桌面 SKIP 不冒充通过步",
              all(s["status"] == "skip" for s in desk["steps"]))
        proc = run_cli("--json")
        check("CLI 桌面 SKIP 退出码 2", proc.returncode == 2)
        cli = json.loads(proc.stdout)
        check("CLI 桌面 JSON 标明 skipped+原因",
              cli["skipped"] is True and cli["ok"] is False
              and bool(cli["skip_reason"]))
    else:
        # 有 GUI（本地桌面）：真跑两阶段真窗口 E2E
        desk = e2e.run_desktop(timeout=240)
        steps = step_map(desk)
        check("桌面真窗口整体通过", desk["ok"] and not desk["skipped"])
        for name in ("create:js_bridge_ready", "create:js_create_task",
                     "create:task_completed",
                     "create:ui_received_push_events",
                     "create:dom_shows_completed_task",
                     "verify:js_restart_get_state",
                     "verify:js_restart_get_task",
                     "verify:dom_shows_completed_task",
                     "restart_state_consistent",
                     "real_config_untouched"):
            check(f"桌面步 {name} 通过",
                  steps.get(name, {}).get("status") == "pass")

    # ---- 4. 强制 SKIP 开关（CI 无桌面时用）始终走 SKIP 路径 ----
    proc = run_cli("--json",
                   env_extra={"AGENT_LOOP_E2E_SKIP_DESKTOP": "1"})
    check("强制 SKIP 退出码 2 且原因写明",
          proc.returncode == 2
          and "AGENT_LOOP_E2E_SKIP_DESKTOP" in proc.stdout)

    failed = [n for n, ok in PASSED if not ok]
    print(f"\n{len(PASSED) - len(failed)}/{len(PASSED)} 通过")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
