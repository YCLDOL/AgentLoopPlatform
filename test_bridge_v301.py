"""bridge 配置保存事务化自测（v3.0.1 切片2，GPT 审查 P1-03）。

覆盖 bridge 里全部改 self.cfg 并写盘的路径：
save_config / swap_role / apply_decision / create_sample_task 示例标记。
写盘失败时断言：内存 cfg 未变、磁盘未变、返回明确错误；
正常保存后断言：重新加载与内存一致。临时目录隔离，不耗额度。

运行：python test_bridge_v301.py
"""
import copy
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bridge as bridge_mod  # noqa: E402
import engine  # noqa: E402

PASSED = []


def check(name, cond):
    PASSED.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    assert cond, name


def fail_save(cfg, config_path=None):
    raise OSError("模拟写盘失败（磁盘满）")


class patched_save:
    """临时把 engine.save_config 换成抛错版，退出恢复。"""

    def __enter__(self):
        self.orig = engine.save_config
        engine.save_config = fail_save
        return self

    def __exit__(self, *exc):
        engine.save_config = self.orig
        return False


def make_bridge(tmp):
    cfg_path = Path(tmp) / "config.json"
    return bridge_mod.Bridge(config_path=cfg_path), cfg_path


def run_tests():
    with tempfile.TemporaryDirectory() as tmp:
        b, cfg_path = make_bridge(tmp)
        disk_before = cfg_path.read_bytes()
        mem_before = copy.deepcopy(b.cfg)

        # ---- save_config 写盘失败：内存/磁盘不变，明确报错 ----
        with patched_save():
            r = b.save_config({"settings": {"sidebarWidth": 333}})
        check("save_config 写盘失败返回 ok=False 且报错明确",
              r.get("ok") is False and "配置保存失败" in r.get("error", ""))
        check("save_config 写盘失败内存 cfg 未变", b.cfg == mem_before)
        check("save_config 写盘失败磁盘未变",
              cfg_path.read_bytes() == disk_before)

        # ---- save_config 正常：内存更新，重新加载一致 ----
        r = b.save_config({"settings": {"sidebarWidth": 333}})
        check("save_config 正常保存 ok", r.get("ok") is True)
        check("save_config 正常保存内存已更新",
              b.cfg["settings"]["sidebarWidth"] == 333)
        check("save_config 保存后重新加载与内存一致",
              engine.load_config(cfg_path) == b.cfg)

        # ---- swap_role 写盘失败：内存/磁盘不变，明确报错 ----
        cur = b.cfg["roles"]["planner"]["employeeId"]
        other = next(e["id"] for e in b.cfg["employees"] if e["id"] != cur)
        disk_before = cfg_path.read_bytes()
        mem_before = copy.deepcopy(b.cfg)
        with patched_save():
            r = b.swap_role("planner", other)
        check("swap_role 写盘失败返回 ok=False 且报错明确",
              r.get("ok") is False and "配置保存失败" in r.get("error", ""))
        check("swap_role 写盘失败内存 cfg 未变（工位仍是旧员工）",
              b.cfg == mem_before
              and b.cfg["roles"]["planner"]["employeeId"] == cur)
        check("swap_role 写盘失败磁盘未变",
              cfg_path.read_bytes() == disk_before)

        # ---- swap_role 校验失败（未知员工）：内存不变 ----
        r = b.swap_role("planner", "no-such-employee")
        check("swap_role 未知员工报错且内存未变",
              r.get("ok") is False and b.cfg == mem_before)

        # ---- swap_role 正常：内存更新，重新加载一致 ----
        r = b.swap_role("planner", other)
        check("swap_role 正常换人 ok 且内存已更新",
              r.get("ok") is True
              and b.cfg["roles"]["planner"]["employeeId"] == other)
        check("swap_role 保存后重新加载与内存一致",
              engine.load_config(cfg_path) == b.cfg)

        # ---- apply_decision：engine 改候选 cfg 后写盘失败 ----
        # mock engine 决策为 switch_employee 成功并改 cfg，桥接层应丢弃候选
        orig_apply, orig_task_dir = engine.apply_decision, engine.task_dir
        run_calls = []
        orig_run = b.run_task
        b.run_task = lambda tid: run_calls.append(tid) or {"ok": True}

        def fake_apply(d, action_id, config):
            config["roles"]["planner"]["employeeId"] = "mutated-by-engine"
            return {"ok": True, "detail": "已换人", "configDirty": True}

        engine.apply_decision = fake_apply
        engine.task_dir = lambda cfg, tid, path: Path(tmp)
        try:
            disk_before = cfg_path.read_bytes()
            mem_before = copy.deepcopy(b.cfg)
            with patched_save():
                r = b.apply_decision("t1", "switch_employee:x")
            check("apply_decision 写盘失败返回 config_save_failed 明确报错",
                  r.get("ok") is False and r.get("config_save_failed") is True
                  and "配置保存失败" in r.get("error", ""))
            check("apply_decision 写盘失败内存 cfg 未变",
                  b.cfg == mem_before)
            check("apply_decision 写盘失败磁盘未变",
                  cfg_path.read_bytes() == disk_before)
            check("apply_decision 写盘失败不自动续跑", run_calls == [])

            # 决策本身失败（engine 已改候选）：候选丢弃，内存不变
            engine.apply_decision = lambda d, a, config: (
                config["roles"]["planner"].update(employeeId="half-mutated"),
                {"ok": False, "detail": "状态转换失败"})[1]
            r = b.apply_decision("t1", "switch_employee:x")
            check("apply_decision 决策失败内存 cfg 未变",
                  r.get("ok") is False and b.cfg == mem_before)

            # 正常：候选提交内存+磁盘，并续跑
            engine.apply_decision = fake_apply
            r = b.apply_decision("t1", "switch_employee:x")
            check("apply_decision 正常提交内存 cfg",
                  r.get("ok") is True
                  and b.cfg["roles"]["planner"]["employeeId"]
                  == "mutated-by-engine")
            check("apply_decision 保存后重新加载与内存一致",
                  engine.load_config(cfg_path) == b.cfg)
            check("apply_decision 正常后自动续跑", run_calls == ["t1"])
        finally:
            engine.apply_decision, engine.task_dir = orig_apply, orig_task_dir
            b.run_task = orig_run

        # ---- create_sample_task 示例标记写盘失败 ----
        if bridge_mod.onboarding is not None:
            orig_sample = bridge_mod.onboarding.create_sample_task
            bridge_mod.onboarding.create_sample_task = (
                lambda cfg, path, mode="mock":
                {"ok": True, "mode": "mock", "task_id": "sample"})
            events = []
            orig_push = b._push
            b._push = events.append
            try:
                disk_before = cfg_path.read_bytes()
                mem_before = copy.deepcopy(b.cfg)
                with patched_save():
                    r = b.create_sample_task("mock")
                    deadline = time.time() + 5
                    while time.time() < deadline and not any(
                            e.get("type") == "sample_done" for e in events):
                        time.sleep(0.02)
                done = [e for e in events if e.get("type") == "sample_done"]
                check("示例标记写盘失败结果明确报错",
                      r.get("ok") is True and done
                      and done[0]["result"].get("ok") is False
                      and "标记保存失败" in done[0]["result"].get("error", ""))
                check("示例标记写盘失败内存 cfg 未变", b.cfg == mem_before)
                check("示例标记写盘失败磁盘未变",
                      cfg_path.read_bytes() == disk_before)

                # 正常：标记提交内存+磁盘
                events.clear()
                b.create_sample_task("mock")
                deadline = time.time() + 5
                while time.time() < deadline and not any(
                        e.get("type") == "sample_done" for e in events):
                    time.sleep(0.02)
                done = [e for e in events if e.get("type") == "sample_done"]
                check("示例标记正常保存内存已更新",
                      done and done[0]["result"].get("ok") is True
                      and b.cfg["settings"].get("onboardingSampleDone") is True)
                check("示例标记保存后重新加载与内存一致",
                      engine.load_config(cfg_path) == b.cfg)
            finally:
                bridge_mod.onboarding.create_sample_task = orig_sample
                b._push = orig_push
        else:
            print("SKIP 示例标记（onboarding 模块不可用）")


def main():
    saved_env = {}
    for key in ("AGENT_LOOP_TASKS_DIR", "AGENT_LOOP_MEMORY_DIR",
                "AGENT_LOOP_CONFIG"):
        saved_env[key] = os.environ.pop(key, None)
    try:
        run_tests()
    finally:
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    print(f"\n全部通过：{len(PASSED)} 项")


if __name__ == "__main__":
    main()
