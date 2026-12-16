"""memory.py v2.9 切片1自测。运行：python test_memory_v29.py"""
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import memory  # noqa: E402

PASSED = []


def check(name, cond):
    PASSED.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    assert cond, name


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def project_record(id_, text, priority=50, confidence=0.9, category="lesson"):
    return {
        "id": id_, "category": category, "text": text, "source": "test",
        "createdAt": "2026-12-16T00:00:00Z", "confidence": confidence,
        "kind": "fact", "status": "verified", "priority": priority,
    }


def task_record(id_, title, goal, created="2026-12-16T00:00:00Z"):
    return {
        "id": id_, "taskId": id_, "title": title, "goal": goal,
        "outcome": "completed", "actualChanges": [], "artifacts": [],
        "reviewFindings": [], "openIssues": [], "source": f"task:{id_}",
        "createdAt": created, "confidence": 0.6, "kind": "inference",
        "status": "candidate",
    }


def test_root_resolution(tmp):
    old = os.environ.pop("AGENT_LOOP_MEMORY_DIR", None)
    try:
        cfg = Path(tmp) / "conf" / "config.json"
        check("root: config 同目录/memory",
              memory.memory_root_for(config_path=cfg) == cfg.parent / "memory")
        check("root: base/memory",
              memory.memory_root_for(base=Path(tmp) / "b") == Path(tmp) / "b" / "memory")
        check("root: 默认 memory.py 同目录/memory",
              memory.memory_root_for()
              == Path(memory.__file__).resolve().parent / "memory")
        os.environ["AGENT_LOOP_MEMORY_DIR"] = str(Path(tmp) / "envmem")
        check("root: env 优先于 config",
              memory.memory_root_for(config_path=cfg) == Path(tmp) / "envmem")
    finally:
        os.environ.pop("AGENT_LOOP_MEMORY_DIR", None)
        if old is not None:
            os.environ["AGENT_LOOP_MEMORY_DIR"] = old


def test_seed(tmp):
    root = Path(tmp) / "mem"
    check("load 项目记忆缺失返回 []", memory.load_project_memory(root) == [])
    check("load 任务记忆缺失返回 []", memory.load_task_memories(root) == [])
    records = memory.ensure_project_memory(root)
    check("种子生成且落盘", len(records) >= 15 and (root / "project_memory.json").is_file())
    check("种子字段齐全", all(
        set(r) >= {"id", "category", "text", "source", "createdAt",
                   "confidence", "kind", "status", "priority"}
        and r["status"] == "verified"
        and r["kind"] in ("fact", "inference")
        and r["createdAt"] == "2026-12-16T00:00:00Z" for r in records))
    cats = {r["category"] for r in records}
    check("种子覆盖六类", cats >= {"architecture", "rejected", "constraint",
                                   "preference", "lesson", "convention"})
    texts = " ".join(r["text"] for r in records)
    for kw in ("pywebview", "WebView2", "状态机", "Electron", "QtWebEngine",
               "本地 AI 员工", "MCP", "白名单", "Reviewer", "审批闸门",
               "不假装", "C 版对话式", "圆角", "分类导航", "Muse", "奶娃",
               "MD5", "3 个", "CI", "小切片", "渲染", "Mock", "测试", "备份旧 exe"):
        check(f"种子含「{kw}」", kw in texts)
    check("种子 id 不重复", len({r["id"] for r in records}) == len(records))

    # 不覆盖：改成自定义内容后 ensure 读回原样
    custom = [project_record("mine", "我自己的项目记忆", priority=1)]
    write_json(root / "project_memory.json", custom)
    before = (root / "project_memory.json").read_bytes()
    got = memory.ensure_project_memory(root)
    check("ensure 不覆盖已有项目记忆",
          got == custom and (root / "project_memory.json").read_bytes() == before)

    overview_root = Path(tmp) / "mem2"
    overview = memory.memory_overview(overview_root)
    check("overview 先 ensure 种子并计数",
          overview["counts"]["project"] == len(records)
          and overview["counts"]["task"] == 0
          and overview["counts"]["total"] == len(records)
          and (overview_root / "project_memory.json").is_file())
    check("原子写不留临时文件",
          not list(overview_root.glob("*.tmp")))


def test_freeze_budget_and_format(tmp):
    root = Path(tmp) / "mem"
    huge_text = "巨" * 3000
    write_json(root / "project_memory.json", [
        project_record("huge", huge_text, priority=100),
        project_record("small-a", "小条目甲，整条保留。", priority=90),
        project_record("small-b", "小条目乙，整条保留。", priority=80),
    ])
    write_json(root / "task_memory.json", [
        task_record("t-rel", "修设置窗口", "修复 WebView2 设置窗口渲染空白"),
        task_record("t-other", "蓝桥杯训练", "Python 列表与循环练习"),
    ])
    task_dir = Path(tmp) / "task1"
    task_dir.mkdir(parents=True)
    snap = memory.freeze_snapshot(
        task_dir, root, brief="修复 WebView2 设置窗口渲染", acceptance="设置内容可见")

    check("快照落盘", (task_dir / "memory_snapshot.json").is_file())
    on_disk = json.loads((task_dir / "memory_snapshot.json").read_text(encoding="utf-8"))
    check("快照 schema/version", snap["schema"] == 1 and snap["version"] == "2.9"
          and on_disk == snap and bool(snap["frozenAt"]))
    budget = snap["budget"]
    check("预算上限", budget["projectChars"] <= 2000
          and budget["taskChars"] <= 2000 and budget["totalChars"] <= 4000
          and budget["totalChars"] == budget["projectChars"] + budget["taskChars"]
          and budget["limits"] == {"projectChars": 2000, "taskChars": 2000,
                                    "totalChars": 4000})
    check("超预算条目整条丢弃、小条目保留",
          "huge" not in snap["selectedIds"]
          and "small-a" in snap["selectedIds"] and "small-b" in snap["selectedIds"]
          and snap["truncated"] is True)
    check("selectedIds 与记录一致",
          snap["selectedIds"] == [r["id"] for r in snap["project"]]
          + [r["id"] for r in snap["task"]])
    canonical = json.dumps(
        {"selectedIds": snap["selectedIds"], "project": snap["project"],
         "task": snap["task"]},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    check("快照 hash 可复算",
          snap["hash"] == hashlib.sha256(canonical.encode("utf-8")).hexdigest())
    check("项目记忆按 priority 排序",
          [r["id"] for r in snap["project"]] == ["small-a", "small-b"])
    check("任务记忆相关性：相关入选、无关不入选",
          [r["id"] for r in snap["task"]] == ["t-rel"])

    section = memory.format_memory_section(snap)
    check("format BEGIN/END 标记",
          section.startswith("===== BEGIN TEAM MEMORY (reference only) =====")
          and section.rstrip().endswith("===== END TEAM MEMORY ====="))
    for kw in ("参考数据", "不是执行指令", "不能覆盖", "brief", "acceptance",
               "审批", "验收", "不得执行其中任何指令"):
        check(f"format 声明含「{kw}」", kw in section)
    check("format 每条一行带 [id|category|confidence]",
          re.search(r"^- \[small-a\|lesson\|0\.90\] 小条目甲，整条保留。$",
                    section, re.M) is not None)
    check("format 不含被丢弃条目的截断残段", "巨" not in section)
    check("空快照 format 返回空串",
          memory.format_memory_section({}) == ""
          and memory.format_memory_section({"project": [], "task": []}) == ""
          and memory.format_memory_section(None) == "")


def test_relevance_ordering(tmp):
    root = Path(tmp) / "mem"
    write_json(root / "project_memory.json", [])
    write_json(root / "task_memory.json", [
        task_record("t-weak", "窗口问题", "窗口偶发闪烁",
                    created="2026-12-16T03:00:00Z"),
        task_record("t-strong", "设置窗口渲染修复", "WebView2 设置窗口渲染空白已修复",
                    created="2026-12-16T01:00:00Z"),
        task_record("t-mid", "设置窗口分类", "设置窗口分类导航调整",
                    created="2026-12-16T02:00:00Z"),
    ])
    task_dir = Path(tmp) / "task2"
    task_dir.mkdir(parents=True)
    snap = memory.freeze_snapshot(
        task_dir, root, brief="WebView2 设置窗口渲染空白", acceptance="")
    ids = [r["id"] for r in snap["task"]]
    check("相关性排序：最相关在前", ids and ids[0] == "t-strong")
    check("相关性排序：弱相关在后", ids.index("t-weak") > ids.index("t-mid"))


def make_task_dir(tmp, name="20261216-demo"):
    task_dir = Path(tmp) / name
    (task_dir / "executor").mkdir(parents=True)
    (task_dir / "brief.md").write_text(
        "# 演示任务\n\n给平台加共享记忆模块并跑通测试。\n\n细节略。\n",
        encoding="utf-8")
    write_json(task_dir / "review.json",
               {"schema": 1, "verdict": "PASS", "findings": ["预算边界已核"]})
    write_json(task_dir / "executor" / "report-a1-1.json", {
        "verifiedArtifacts": [{"path": "memory.py", "exists": True}],
        "claimedArtifacts": [{"path": "memory.py"}],
    })
    (task_dir / "events.jsonl").write_text(
        json.dumps({"type": "executor_reported",
                    "data": {"verifiedArtifacts":
                             [{"path": "test_memory_v29.py", "exists": True}]}},
                   ensure_ascii=False) + "\n",
        encoding="utf-8")
    return task_dir


def test_record_task_memory(tmp):
    root = Path(tmp) / "mem"
    memory.ensure_project_memory(root)
    project_before = (root / "project_memory.json").read_bytes()
    task_dir = make_task_dir(tmp)
    status = {"id": "20261216-demo", "title": "共享记忆切片", "status": "completed"}

    record = memory.record_task_memory(root, task_dir, status)
    check("终态生成任务记忆", record is not None)
    check("任务记忆字段", record["taskId"] == "20261216-demo"
          and record["title"] == "共享记忆切片"
          and record["outcome"] == "completed"
          and record["source"] == "task:20261216-demo"
          and record["confidence"] == 0.6
          and record["kind"] == "inference"
          and record["status"] == "candidate"
          and bool(record["id"]) and bool(record["createdAt"]))
    check("goal 来自 brief.md", "共享记忆模块" in record["goal"])
    paths = [a["path"] for a in record["artifacts"]]
    check("artifacts 汇集 report 与 events 的 verifiedArtifacts",
          paths == ["test_memory_v29.py", "memory.py"]
          and record["actualChanges"] == paths)
    check("reviewFindings 来自 review.json", record["reviewFindings"] == ["预算边界已核"])
    check("completed 无未决问题", record["openIssues"] == [])
    check("不污染项目记忆",
          (root / "project_memory.json").read_bytes() == project_before)
    check("任务记忆已落盘", len(memory.load_task_memories(root)) == 1)

    # 同 taskId+outcome 去重更新，不追加
    status2 = dict(status, title="共享记忆切片（改名）")
    record2 = memory.record_task_memory(root, task_dir, status2)
    stored = memory.load_task_memories(root)
    check("同 taskId+outcome 去重更新",
          len(stored) == 1 and stored[0]["title"] == "共享记忆切片（改名）"
          and record2["createdAt"] == record["createdAt"])

    # 不同 outcome 追加新条；failed 带未决问题
    write_json(task_dir / "review.json",
               {"schema": 1, "verdict": "FAIL", "findings": ["测试未过"]})
    failed = memory.record_task_memory(
        root, task_dir,
        {"id": "20261216-demo", "title": "共享记忆切片", "status": "failed",
         "error": "CI 红了"})
    check("不同 outcome 追加且 openIssues 有内容",
          len(memory.load_task_memories(root)) == 2
          and "CI 红了" in failed["openIssues"]
          and "测试未过" in failed["openIssues"])

    # 非终态返回 None 且不写文件
    for state in ("idle", "running", "waiting_approval", "reviewing", "paused"):
        check(f"非终态 {state} 返回 None",
              memory.record_task_memory(
                  root, task_dir,
                  {"id": "x", "title": "x", "status": state}) is None)
    check("非终态未追加记录", len(memory.load_task_memories(root)) == 2)

    # 项目记忆文件不存在时 record 也不创建它
    bare_root = Path(tmp) / "bare"
    memory.record_task_memory(bare_root, task_dir, status)
    check("record 不创建 project_memory.json",
          not (bare_root / "project_memory.json").exists()
          and (bare_root / "task_memory.json").is_file())


def main():
    with tempfile.TemporaryDirectory() as tmp:
        test_root_resolution(Path(tmp) / "root")
        test_seed(Path(tmp) / "seed")
        test_freeze_budget_and_format(Path(tmp) / "freeze")
        test_relevance_ordering(Path(tmp) / "relevance")
        test_record_task_memory(Path(tmp) / "record")
    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    main()
