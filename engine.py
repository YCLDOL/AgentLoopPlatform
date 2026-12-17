"""三 Agent 闭环平台 - 核心引擎（纯 Python 标准库，无 Qt 依赖，可独立测试）

工位（roles: planner/supervisor/executor）与员工（employees）解耦：
每个工位有一个主员工 + 替补队列。会员到期/额度耗尽时一键换人，
或监工运行出现登录/额度类错误时自动切替补重试。

安全约定：
- API Key 只从环境变量读取，绝不写入 config / 日志。
- 所有子进程都有超时；任务只在自己的任务文件夹内运行。
- config.json 与 tasks/ 位于 exe（打包后）或 app.py（脚本运行）同目录，
  首次运行自动生成默认 config.json，exe 本身不依赖任何外部文件。
"""
import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

IS_WIN = os.name == "nt"
if IS_WIN:
    import msvcrt
else:
    import fcntl
APP_VERSION = "1.1.0"

_RE_MODEL_FLAG = re.compile(r"--model\s+\{model\}")
_RE_EFFORT_FLAG = re.compile(r"--effort\s+\{effort\}")
_RE_MULTI_SPACE = re.compile(r"\s+")
_RE_TASK_ID_BAD = re.compile(r"[\\/]|\.\.")
_RE_SLUG_BAD = re.compile(r"[^a-z0-9一-龥]+")
_RE_VERDICT = re.compile(r"\b(PASS|FAIL)\b")
VALID_REVIEW_VERDICTS = ("PASS", "NEEDS_REVISION", "FAIL")
VALID_EMPLOYEE_TYPES = ("cli", "api", "manual")
# v3.1 员工管理：可写字段白名单（id 只能在 add 时定，update 不可改；
# env 是旧形式入口，写入时一律迁移为 envNames 变量名列表，见
# add_employee/update_employee 的迁移说明）。apiKey/token 等密钥字段
# 不在白名单内，配置里永远只存环境变量名。
EMPLOYEE_WRITABLE_FIELDS = frozenset({
    "name", "type", "enabled", "command", "stdinFile", "model", "effort",
    "healthCheck", "expiryDate", "notes", "baseUrl", "apiKeyEnv",
    "envNames", "env", "timeouts", "account",
})
EMPLOYEE_TIMEOUT_KEYS = frozenset({"healthMs", "taskMs"})
# v3.3.1: 配置里允许出现的员工字段全集（可写字段 + id + 系统维护的
# ready / envMigrationPending）。整表校验（validate_config_dict）与
# validate_employee 都按此白名单查，未知字段（含 apiKey/token 等
# 密钥字段）一律拒绝，不再只靠原子接口的写入白名单。
EMPLOYEE_STORED_FIELDS = EMPLOYEE_WRITABLE_FIELDS | {
    "id", "ready", "envMigrationPending"}
# 疑似密钥字段名（apiKeyEnv 是存变量名的合法字段，单独豁免）
SECRET_FIELD_RE = re.compile(
    r"(api[_-]?key|secret|token|password|passwd|credential)",
    re.IGNORECASE)
# 疑似密钥环境变量名：按 _ 分段命中才算（MONKEY/AUTHOR 不误伤）
_SECRET_ENV_SEGMENTS = frozenset({
    "KEY", "APIKEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "PWD",
    "CREDENTIAL", "CREDENTIALS", "AUTH", "SESSION", "COOKIE", "PRIVATE",
})
ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
EMPLOYEE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
CONFIG_BACKUP_KEEP = 10
_SECRET_VALUE_RES = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{16,}", re.IGNORECASE),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\."),
)
ALLOWED_COMMAND_PLACEHOLDERS = frozenset({"model", "effort", "prompt", "cwd", "promptFile"})
_RE_CMD_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")

_ROLLUP_CACHE_LOCK = threading.Lock()
_ROLLUP_CACHE = {"key": None, "result": None}

AUTH_QUOTA_RE = re.compile(
    r"(auth|login|sign[ -]?in|unauthori[sz]ed|forbidden|\b401\b|\b403\b|quota|"
    r"rate[ -]?limit|\b429\b|too\s+many\s+requests|insufficient|expired|membership|登录|授权|额度|会员|到期|余额不足)",
    re.IGNORECASE,
)

# 统一任务状态机（v2.2）
TASK_STATES = (
    "idle",
    "running",
    "paused",
    "blocked",
    "waiting_approval",
    "reviewing",
    "completed",
    "failed",
    "interrupted",
    "rejected",
)

# 旧 status.json 状态值兼容映射（读取时自动归一化，写出统一使用新值）
LEGACY_STATUS_MAP = {
    "created": "idle",
    "pass": "completed",
    "fail": "failed",
    "error": "failed",
}

STATUS_LABELS = {
    "idle": "待运行",
    "running": "运行中",
    "paused": "已暂停",
    "blocked": "已阻塞",
    "waiting_approval": "待审批",
    "reviewing": "复核中",
    "completed": "已完成",
    "failed": "已失败",
    "interrupted": "已中断",
    "rejected": "已拒绝",
}

# 状态转换表：{from_state: {to_state: default_event}}
TRANSITIONS = {
    "idle": {
        "running": "start",
        "waiting_approval": "approval_requested",
        "rejected": "approval_rejected",
        # v3.0.1: 配置快照损坏等开跑前完整性问题直接 blocked 等人工，
        # 不回退全局配置、不假装已启动。
        "blocked": "task_blocked",
    },
    "waiting_approval": {
        "running": "approval_granted",
        "rejected": "approval_rejected",
        "idle": "reset",
        "blocked": "task_blocked",
    },
    "running": {
        "reviewing": "review_started",
        "blocked": "task_blocked",
        "paused": "task_paused",
        "waiting_approval": "approval_requested",
        "completed": "run_completed",
        "failed": "run_failed",
        "interrupted": "task_interrupted",
    },
    "reviewing": {
        "completed": "review_passed",
        "running": "review_rework",
        "blocked": "review_max_rounds",
        "failed": "review_failed",
        "interrupted": "task_interrupted",
    },
    "blocked": {
        "running": "resume",
        "failed": "fail_blocked",
        "idle": "reset",
        # 仅老板显式跳过审查（无 Reviewer 时）可走此转换，审计留痕
        "completed": "review_skipped_by_boss",
    },
    "paused": {
        "running": "resume",
        "idle": "reset",
        "blocked": "task_blocked",
    },
    "interrupted": {
        "running": "retry",
        "idle": "reset",
        "blocked": "task_blocked",
    },
    "completed": {
        "running": "retry",
        "idle": "reset",
        "blocked": "task_blocked",
    },
    "failed": {
        "running": "retry",
        "idle": "reset",
        "blocked": "task_blocked",
    },
    "rejected": {
        "running": "retry",
        "idle": "reset",
        "blocked": "task_blocked",
    },
}

# 异常四分类
FAILURE_KINDS = (
    "recoverable",
    "unrecoverable",
    "needs_human",
    "external_unavailable",
)

QUOTA_EXHAUSTED_RE = re.compile(
    r"(quota|rate[ -]?limit|\b429\b|too\s+many\s+requests|额度|余额不足|insufficient[_\s-]*quota)",
    re.IGNORECASE,
)


class InvalidTransition(ValueError):
    """非法状态转换异常：抛出时不写盘、不发射事件。"""

    def __init__(self, from_state, to_state, event="", actor=""):
        self.from_state = from_state
        self.to_state = to_state
        self.event = event
        self.actor = actor
        super().__init__(
            f"非法状态转换: {from_state!r} -> {to_state!r} (event={event!r}, actor={actor!r})"
        )


def normalize_status(raw_status):
    """将旧 status 值映射到 v2.2 统一状态名；空值默认为 idle。"""
    if not raw_status:
        return "idle"
    key = str(raw_status).strip()
    return LEGACY_STATUS_MAP.get(key, key)


def normalize_status_dict(status):
    """原地归一化 status dict 中的旧 status 值，保留其余字段。"""
    if not isinstance(status, dict):
        return status
    raw = status.get("status")
    mapped = normalize_status(raw)
    if raw != mapped:
        status["status"] = mapped
        if raw == "error" and not status.get("failureKind"):
            status["failureKind"] = "unrecoverable"
    return status


def classify_failure(error_text, timed_out=False):
    """对运行异常进行四分类，返回 (failureKind, blockCause, reason)。"""
    text = str(error_text or "")
    if QUOTA_EXHAUSTED_RE.search(text):
        return (
            "external_unavailable",
            "quota_exhausted",
            "检测到额度耗尽/限流错误（quota/rate limit/429）",
        )
    if timed_out:
        return (
            "unrecoverable",
            None,
            "执行超时且无可用替补，按 unrecoverable 处理",
        )
    return (
        "unrecoverable",
        None,
        "无法判定异常类别，默认按 unrecoverable 处理",
    )

# 开跑前高风险信号规则表（可维护，覆盖中英文关键词）
RISK_RULES = (
    (
        "destructive_delete",
        re.compile(
            r"(删除|清空目录|清空文件夹|清空所有|格式化|删库|销毁|"
            r"\brm\s+-[a-z]*r[a-z]*f\b|\brm\s+-[a-z]*f[a-z]*r\b|\brmdir\b|"
            r"remove-item[^\n]*-recurse|\bdel\s+/[fsq]\b|\bformat\s+[a-z]:|"
            r"shutil\.rmtree|\bwipe\s+(?:the\s+)?(?:dir|directory|folder|disk|drive|all)\b|"
            r"\bdelete\s+(?:all|the|every|files?|folder|dir|directory)\b|"
            r"\bdrop\s+(?:table|database)\b|\btruncate\s+table\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "system_path",
        re.compile(
            r"(c:[\\/]windows\b|%systemroot%|\bsystem32\b|"
            r"program\s+files(?:\s*\(x86\))?|注册表|\bregedit\b|"
            r"\breg\s+(?:add|delete|import)\b|"
            r"\bhkey_(?:local_machine|current_user|classes_root|users)\b|"
            r"\bhklm\\|\bhkcu\\|/etc/|/usr/bin\b|/system/)",
            re.IGNORECASE,
        ),
    ),
    (
        "bulk_rename_move",
        re.compile(
            r"(批量改名|批量重命名|批量移动|批量迁移|全部移动|全部重命名|"
            r"\bbulk\s+(?:rename|move)\b|\bbatch\s+(?:rename|move)\b|"
            r"\bmass\s+(?:rename|move)\b|\brename\s+all\b|\bmove\s+all\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "external_publish",
        re.compile(
            r"(发送邮件|发邮件|群发邮件|对外发布|公开发布|发布到|发推|发微博|发公众号|"
            r"推送到生产|部署到生产|公开推送|"
            r"\bsend\s+(?:an?\s+)?e-?mail\b|\bsendmail\b|\bsmtp\b|"
            r"\bpublish\s+to\b|\bnpm\s+publish\b|\btwine\s+upload\b|"
            r"\bpublic\s+release\b|\bdeploy\s+to\s+prod(?:uction)?\b|"
            r"\bpost\s+to\s+(?:twitter|x|slack|discord|weibo|wechat|github|production)\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "financial_action",
        re.compile(
            r"(付款|转账|汇款|支付|扣款|打款|下单购买|充值|提现|结账|"
            r"\b(?:make\s+a\s+)?payment\b|\bwire\s+transfer\b|\bbank\s+transfer\b|"
            r"\btransfer\s+(?:funds|money)\b|\bcheckout\b|\bcharge\s+(?:card|credit)\b|"
            r"\bsend\s+money\b|\bpay\s+(?:bill|invoice|now)\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "credential_privilege",
        re.compile(
            r"(修改密码|重置密码|更改密码|改密码|修改权限|更改权限|提权|赋予管理员|"
            r"关闭防火墙|禁用杀毒|"
            r"\bchange\s+password\b|\breset\s+password\b|\bpasswd\b|"
            r"\bchmod\s+(?:777|a\+rwx|\+s)\b|\bchown\b|\bicacls\b|\btakeown\b|"
            r"\bnet\s+user\b|\bsudo\s+|\brunas\b|\bprivilege\s+escalation\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "download_execute",
        re.compile(
            r"(下载并运行|下载并执行|下载后运行|下载后执行|拉取并执行|远程执行脚本|"
            r"\bcurl\b[^|\n]*\|\s*(?:sh|bash|pwsh|powershell|python)\b|"
            r"\bwget\b[^|\n]*\|\s*(?:sh|bash|pwsh|powershell|python)\b|"
            r"\biwr\b[^|\n]*\|\s*iex\b|invoke-webrequest[^|\n]*\|\s*invoke-expression|"
            r"\binvoke-expression\b|\bdownload\s+and\s+(?:run|execute|install)\b|"
            r"\bcertutil\s+-urlcache\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "git_history_rewrite",
        re.compile(
            r"(强推|强制推送|改远端历史|修改远端历史|重写远端历史|改写提交历史|覆盖远端分支|"
            r"\bgit\s+push\b[^\n]*(?:--force|-f\b|--force-with-lease)|"
            r"\bgit\s+reset\s+--hard\b[^\n]*origin/|"
            r"\brewrite\s+(?:remote\s+)?history\b|\bforce[- ]push\b)",
            re.IGNORECASE,
        ),
    ),
)

DEFAULT_CONFIG = {
    "version": 1,
    "settings": {
        "healthTimeoutMs": 15000,
        "maxRounds": 2,
        "reviewMaxRounds": 2,
        "approvalGate": True,
        "taskTimeoutMs": 1800000,
        "maxPromptChars": 24000,
        "tasksDir": "tasks",
        "glassEffect": False,
        "quotaPanelCollapsed": False,
        "sidebarWidth": 264,
    },
    "mcpServers": [],
    "connectors": [
        {
            "name": "GitHub",
            "type": "cli",
            "checkCommand": "gh auth status",
            "enabled": False,
            "notes": "本地连接器登记：用 GitHub CLI 检查登录状态。平台不保存任何账号凭证，登录由 gh 自己管理。",
        },
        {
            "name": "通用 CLI 连接器（示例）",
            "type": "cli",
            "checkCommand": "",
            "enabled": False,
            "notes": "示例条目：填入任意 CLI 的状态检查命令（如 xxx --version / xxx status），点「测试」验证可用性。",
        },
        {
            "name": "通用 API 连接器（示例）",
            "type": "api",
            "checkCommand": "",
            "enabled": False,
            "notes": "示例条目：API 型连接器只做登记与健康检查命令测试；Key 请放环境变量，不要写进备注或配置。",
        },
    ],
    "browser": {
        "choice": "system",
        "executablePath": "",
        "headless": False,
        "userDataDir": "",
    },
    "safety": {
        "forbidDelete": True,
        "confirmBeforeRun": False,
    },
    "employees": [
        {
            "id": "manual",
            "name": "外部规划（Muse / 人工投递派活单）",
            "type": "manual",
            "enabled": True,
            "command": "",
            "stdinFile": "",
            "model": "",
            "effort": "",
            "healthCheck": "",
            "expiryDate": "",
            "notes": "规划工位默认员工：派活单由 Muse或人工写好后投进任务文件夹，平台不调用任何模型。",
        },
        {
            "id": "agy",
            "name": "反重力 Antigravity (agy CLI)",
            "type": "cli",
            "enabled": True,
            "command": "agy --model {model} --effort {effort} --dangerously-skip-permissions --mode auto",
            "stdinFile": "supervisor-prompt.txt",
            "stdinFile": "",
            "model": "gemini-4-neon-low",
            "effort": "low",
            "healthCheck": "agy login --status",
            "expiryDate": "",
            "notes": "监工默认员工。额度为 Google 家庭组共享，会员到期/额度耗尽时在顶部下拉一键换人。健康检查不要用 agy usage（曾挂起 90 秒以上）。",
        },
        {
            "id": "codebuddy",
            "name": "WorkBuddy (CodeBuddy CLI)",
            "type": "cli",
            "enabled": True,
            "command": "codebuddy -p -y --model {model} --effort {effort}",
            "stdinFile": "executor-prompt.txt",
            "model": "deepseek-v4.1-flash",
            "effort": "low",
            "healthCheck": "codebuddy --version",
            "expiryDate": "",
            "notes": "执行默认员工。提示词经 stdin 管道传入（PowerShell: Get-Content executor-prompt.txt -Raw | codebuddy ...），已在真机验证。",
        },
        {
            "id": "openai-compat",
            "name": "OpenAI 兼容 API（未启用）",
            "type": "api",
            "enabled": False,
            "command": "",
            "stdinFile": "",
            "model": "deepseek-chat",
            "effort": "",
            "healthCheck": "",
            "expiryDate": "",
            "baseUrl": "https://api.deepseek.com/v1",
            "apiKeyEnv": "AGENT_LOOP_API_KEY",
            "notes": "API 型员工桩：启用前把 enabled 改为 true，并把 Key 放进环境变量 AGENT_LOOP_API_KEY（绝不写进本配置文件）。纯文本进出，适合规划/终审。",
        },
    ],
    "roles": {
        "planner": {"label": "规划", "employeeId": "manual", "fallback": ["openai-compat"]},
        "supervisor": {"label": "监工", "employeeId": "agy", "fallback": ["openai-compat"]},
        "executor": {"label": "执行", "employeeId": "codebuddy", "fallback": []},
        "reviewer": {"label": "审查", "employeeId": "agy", "fallback": []},
    },
}


def base_dir():
    """exe 同目录（PyInstaller 打包后）或 engine.py 同目录（脚本运行）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def default_config_path():
    env = os.environ.get("AGENT_LOOP_CONFIG")
    return Path(env) if env else base_dir() / "config.json"


def ensure_config(config_path=None):
    """首次运行生成默认 config.json；已存在则不动。返回路径。"""
    p = Path(config_path) if config_path else default_config_path()
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        save_config(copy.deepcopy(DEFAULT_CONFIG), p)
    return p


def merge_config_defaults(cfg):
    """把新版本新增的配置段合并进旧 config，不覆盖用户已有值。"""
    cfg = copy.deepcopy(cfg or {})
    defaults = copy.deepcopy(DEFAULT_CONFIG)
    settings = defaults["settings"]
    settings.update(cfg.get("settings") or {})
    cfg["settings"] = settings
    for key in ("browser", "safety"):
        merged = defaults[key]
        merged.update(cfg.get(key) or {})
        cfg[key] = merged
    # 列表段：键不存在才用默认（预置连接器）；用户清空过就尊重空列表
    if not isinstance(cfg.get("mcpServers"), list):
        cfg["mcpServers"] = defaults["mcpServers"]
    if not isinstance(cfg.get("connectors"), list):
        cfg["connectors"] = defaults["connectors"]
    cfg["employees"] = cfg.get("employees") or []
    roles = defaults["roles"]
    for role, value in (cfg.get("roles") or {}).items():
        if isinstance(value, dict):
            base = roles.get(role, {})
            base.update(value)
            roles[role] = base
    cfg["roles"] = roles
    for _e in cfg.get("employees", []):
        if isinstance(_e, dict):
            # v3.1: 旧 config 补 ready/envNames 默认；旧 env 实际值的
            # 迁移在 load_config / import / restore 时做（v3.3.1），
            # 本函数只补默认值、不动 env
            _e.setdefault("envNames", [])
            if not isinstance(_e.get("ready"), dict):
                _e["ready"] = {"status": "untested", "level": 0,
                               "checkedAt": "", "detail": ""}
        if _e.get("id") == "agy" and "-p {prompt}" in (_e.get("command") or ""):
            _e["command"] = "agy --model {model} --effort {effort} --dangerously-skip-permissions --mode auto"
            _e["stdinFile"] = "supervisor-prompt.txt"
    cfg.setdefault("version", 1)
    return cfg


def load_config(config_path=None):
    """加载配置；v3.3.1 起加载时顺带迁移员工旧 env 实际值。

    旧 env（dict / "K=V" 行）里的值不再留在活配置里：变量名进
    envNames，值从配置删除，待手动设置系统环境变量的条目记在
    员工 envMigrationPending 标记里（只记变量名）。迁移事务化：
    先自动备份原配置、原子写新配置、再写审计（只记变量名）；
    写盘失败不挡加载，返回未迁移配置且 pending 清单仍可查
    （pending_env_migrations / last_env_migration_report）。
    无旧 env 时零写盘、零审计，重复加载不重复迁移。
    """
    p = ensure_config(config_path)
    cfg = json.loads(p.read_text(encoding="utf-8"))
    cfg = merge_config_defaults(cfg)
    return _apply_legacy_env_migration(cfg, p)


def is_secret_field_name(key):
    """字段名是否疑似存放密钥（apiKeyEnv 存的是变量名，豁免）。"""
    return str(key) != "apiKeyEnv" and bool(
        SECRET_FIELD_RE.search(str(key)))


def _validate_mcp_servers(servers):
    """mcpServers 整表校验（v3.3.1）：字段白名单+类型+密钥字段名。

    env 字典值是 MCP 的既有设计（写进任务 mcp.json 供服务器进程
    读取，标准 mcp.json 即如此），这里只查键名格式不查值；网页端
    save_config 只许开关 enabled（见 bridge），新增/编辑走手工改
    config.json 或 Qt 版，不经桥接层整表写入。
    """
    allowed = {"name", "command", "args", "env", "enabled", "notes"}
    seen_names = set()
    for server in servers or []:
        if not isinstance(server, dict):
            raise ValueError("mcpServers 条目必须是对象")
        for key in server:
            if is_secret_field_name(key):
                raise ValueError(
                    f"MCP 服务器字段 {key!r} 疑似存放密钥，配置里不许"
                    "存密钥；请用 env 传变量或把值放系统环境变量")
            if key not in allowed:
                raise ValueError(
                    f"MCP 服务器含未知字段 {key!r}"
                    f"（只许 {'/'.join(sorted(allowed))}）")
        for field in ("name", "command", "notes"):
            if field in server and not isinstance(server[field], str):
                raise ValueError(f"MCP 服务器 {field} 必须是字符串")
        name = str(server.get("name") or "").strip()
        if name:
            if name in seen_names:
                raise ValueError(f"MCP 服务器 name 重复: {name}")
            seen_names.add(name)
        if "enabled" in server \
                and not isinstance(server["enabled"], bool):
            raise ValueError("MCP 服务器 enabled 必须是布尔值")
        args = server.get("args")
        if args is not None and not isinstance(args, str) and not (
                isinstance(args, (list, tuple))
                and all(isinstance(a, str) for a in args)):
            raise ValueError("MCP 服务器 args 必须是字符串或字符串列表")
        env = server.get("env")
        if env is not None and not isinstance(env, (dict, str)):
            raise ValueError("MCP 服务器 env 必须是对象或 KEY=VALUE 文本")
        if isinstance(env, dict):
            for key, value in env.items():
                if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", str(key)):
                    raise ValueError(
                        f"MCP 服务器 env 键 {key!r} 不是合法变量名")
                if value is not None and not isinstance(
                        value, (str, int, float, bool)):
                    raise ValueError(
                        f"MCP 服务器 env[{key}] 的值必须是标量")


def _validate_connectors(connectors):
    """connectors 整表校验（v3.3.1）：字段白名单+类型+密钥字段名。

    连接器只做本地登记（checkCommand 健康检查），平台不保存账号
    凭证；notes/checkCommand 里嵌疑似密钥值同样拒绝。网页端
    save_config 不接受 connectors 整表（见 bridge）。
    """
    allowed = {"name", "type", "checkCommand", "enabled", "notes"}
    for conn in connectors or []:
        if not isinstance(conn, dict):
            raise ValueError("connectors 条目必须是对象")
        for key in conn:
            if is_secret_field_name(key):
                raise ValueError(
                    f"连接器字段 {key!r} 疑似存放密钥，配置里不许存"
                    "密钥；登录由各工具自己管理，Key 放系统环境变量")
            if key not in allowed:
                raise ValueError(
                    f"连接器含未知字段 {key!r}"
                    f"（只许 {'/'.join(sorted(allowed))}）")
        for field in ("name", "checkCommand", "notes"):
            if field in conn and not isinstance(conn[field], str):
                raise ValueError(f"连接器 {field} 必须是字符串")
        if conn.get("type") not in (None, "cli", "api"):
            raise ValueError(
                f"连接器 type 非法: {conn.get('type')!r}（仅 cli/api）")
        if "enabled" in conn and not isinstance(conn["enabled"], bool):
            raise ValueError("连接器 enabled 必须是布尔值")
        for field in ("checkCommand", "notes"):
            value = conn.get(field)
            if isinstance(value, str) and _looks_like_secret(value):
                raise ValueError(
                    f"连接器 {field} 里疑似嵌了密钥，拒绝；密钥请放"
                    "系统环境变量，不要写进配置")


def validate_config_dict(data):
    """导入/恢复/整表保存前校验；不合法抛 ValueError 并说明原因。

    v3.3.1 收紧（GPT v3.3 审查 P1）：员工走完整 validate_employee
    （字段白名单、疑似密钥字段名、ID 格式、env 只存变量名），不再
    只走弱校验 validate_employee_config；mcpServers/connectors 走
    字段白名单校验；settings/browser/safety/roles 查密钥字段名与
    疑似密钥值。旧 env 实际值由调用方先迁移（load/import/restore
    均已接），未迁移的疑似密钥 env 值会在这里被拒绝。
    """
    if not isinstance(data, dict):
        raise ValueError("配置文件不是 JSON 对象")
    for key in data:
        if is_secret_field_name(key):
            raise ValueError(
                f"配置顶层字段 {key!r} 疑似存放密钥，配置里不许存密钥")
    for key in ("settings", "browser", "safety", "roles"):
        if key in data and not isinstance(data[key], dict):
            raise ValueError(f"配置段 {key} 必须是对象")
    for key in ("employees", "mcpServers", "connectors"):
        if key in data and not isinstance(data[key], list):
            raise ValueError(f"配置段 {key} 必须是列表")
    for section in ("settings", "browser", "safety"):
        for key, value in (data.get(section) or {}).items():
            if is_secret_field_name(key):
                raise ValueError(
                    f"配置段 {section} 字段 {key!r} 疑似存放密钥，"
                    "配置里不许存密钥；请用环境变量名引用")
            if isinstance(value, str) and _looks_like_secret(value):
                raise ValueError(
                    f"配置段 {section}.{key} 的值疑似密钥，拒绝写入；"
                    "密钥请放系统环境变量")
    for role_name, role_value in (data.get("roles") or {}).items():
        if not isinstance(role_value, dict):
            raise ValueError(f"工位 {role_name} 必须是对象")
        for key in role_value:
            if is_secret_field_name(key):
                raise ValueError(
                    f"工位 {role_name} 字段 {key!r} 疑似存放密钥，"
                    "配置里不许存密钥")
        fallback = role_value.get("fallback")
        if fallback is not None and not (
                isinstance(fallback, (list, tuple))
                and all(isinstance(x, str) for x in fallback)):
            raise ValueError(f"工位 {role_name} 的 fallback 必须是员工 id 列表")
    seen_ids = set()
    for emp in data.get("employees") or []:
        problems = validate_employee(emp)
        if problems:
            emp_id = emp.get("id") if isinstance(emp, dict) else None
            raise ValueError(
                f"员工 {emp_id!r} 配置不合法: " + "；".join(problems))
        if emp.get("id") in seen_ids:
            raise ValueError(f"员工 id 重复: {emp.get('id')}")
        seen_ids.add(emp.get("id"))
    _validate_mcp_servers(data.get("mcpServers"))
    _validate_connectors(data.get("connectors"))
    merged = merge_config_defaults(data)
    for role_name in ("executor", "reviewer"):
        emp_id = (merged.get("roles", {}).get(role_name) or {}).get("employeeId")
        if emp_id:
            emp = get_employee(merged, emp_id)
            if emp is not None:
                validate_employee_config(emp, role=role_name)
    return merged


def export_config(cfg, dest):
    """导出配置；员工旧 env 值先迁移剥离，导出文件不带实际值。"""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    clean = copy.deepcopy(cfg)
    _migrate_legacy_env_inplace(clean)
    dest.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return dest


def import_config(src):
    """导入配置：旧 env 先迁移（值不进新配置、留待迁移标记），
    再走完整 validate_config_dict，密钥字段/未知字段整单拒绝。"""
    data = json.loads(Path(src).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        _migrate_legacy_env_inplace(data)
    return validate_config_dict(data)


def atomic_write_text(destination, content):
    """同目录临时文件 + fsync + os.replace，防状态文件写一半损坏。"""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(temporary, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, destination)
    finally:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass


# v3.0.1 事件哈希链：每条新事件带 prev_hash/event_hash，改/删/重排
# 任一已链事件都会断链，在 Reviewer 证据校验时被检出。旧版无哈希
# 事件只允许作为链首前缀，首条新事件以旧前缀的规范化哈希为锚，
# 之后再改旧前缀同样断链。注意：任务目录内无密钥，掌握全部文件
# 写权限且重算整链者仍可伪造——本链防单文件篡改与误改，不冒充
# 带外锚定的防伪。
_EVENT_LOCK = threading.Lock()
_EVENT_GENESIS_HASH = "0" * 64


def _event_canonical(event):
    core = {k: v for k, v in event.items()
            if k not in ("prev_hash", "event_hash")}
    return json.dumps(core, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _event_hash(prev_hash, event):
    return hashlib.sha256(
        f"{prev_hash}\n{_event_canonical(event)}".encode("utf-8")
    ).hexdigest()


def _legacy_events_anchor(events):
    return hashlib.sha256(json.dumps(
        events, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")).hexdigest()


def _read_event_lines(task_dir_path):
    path = Path(task_dir_path, "events.jsonl")
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not text:
        return []
    lines = text.splitlines()
    # 文件以换行结尾时 splitlines 不产生尾部空行；中间空行保留，
    # 由链校验判为损坏。
    return lines


def verify_event_chain(task_dir_path):
    """严格校验 events.jsonl 哈希链。

    返回 {valid, legacy, count, errors, lastHash}：legacy=True 表示
    存在无哈希的旧版前缀事件（兼容，不判损坏）；已链段内任一改动、
    删除、重排、坏 JSON、空行或链后出现无哈希事件都判 invalid。
    文件不存在时 valid=True、count=0（是否缺失算篡改由调用方按
    任务年代标记判定）。
    """
    lines = _read_event_lines(task_dir_path)
    if lines is None:
        return {"valid": True, "legacy": False, "count": 0,
                "errors": [], "lastHash": None, "missing": True}
    errors = []
    legacy_events = []
    prev_hash = None
    last_hash = None
    chained_started = False
    for idx, line in enumerate(lines):
        if not line.strip():
            errors.append(f"events.jsonl 第 {idx + 1} 行为空行")
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            errors.append(f"events.jsonl 第 {idx + 1} 行不是合法 JSON")
            continue
        if not isinstance(ev, dict):
            errors.append(f"events.jsonl 第 {idx + 1} 行不是对象")
            continue
        ev_hash = ev.get("event_hash")
        if not ev_hash:
            if chained_started:
                errors.append(
                    f"events.jsonl 第 {idx + 1} 行在哈希链后缺少 event_hash")
            else:
                legacy_events.append(ev)
            continue
        if not chained_started:
            chained_started = True
            expected_prev = (_legacy_events_anchor(legacy_events)
                             if legacy_events else _EVENT_GENESIS_HASH)
        else:
            expected_prev = prev_hash
        if ev.get("prev_hash") != expected_prev:
            errors.append(
                f"events.jsonl 第 {idx + 1} 行 prev_hash 与前序事件不一致")
        if _event_hash(ev.get("prev_hash") or "", ev) != ev_hash:
            errors.append(
                f"events.jsonl 第 {idx + 1} 行 event_hash 与内容不一致")
        prev_hash = ev_hash
        last_hash = ev_hash
    return {"valid": not errors, "legacy": bool(legacy_events),
            "count": len(lines), "errors": errors,
            "lastHash": last_hash, "missing": False}


def _event_chain_head(task_dir_path):
    """返回 (事件行数, 末条已链事件哈希或 None)，供检查点锚定。"""
    lines = _read_event_lines(task_dir_path)
    if not lines:
        return 0, None
    for line in reversed(lines):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("event_hash"):
            return len(lines), ev["event_hash"]
    return len(lines), None


def emit_event(task_dir_path, role, event_type, data=None, attempt_id=None, task_id=None):
    """结构化事件流 events.jsonl：只记录发生过什么，权威状态仍在 status.json。

    v3.0.1 起每条事件入哈希链（prev_hash/event_hash），见
    verify_event_chain。
    """
    event = {
        "schema": 1,
        "event_id": f"evt_{uuid.uuid4().hex[:12]}",
        "task_id": task_id or Path(task_dir_path).name,
        "attempt_id": attempt_id,
        "role": role,
        "type": event_type,
        "timestamp": _now_iso(),
        "data": data or {},
    }
    with _EVENT_LOCK:
        lines = _read_event_lines(task_dir_path) or []
        prev_hash = _EVENT_GENESIS_HASH
        if lines:
            legacy_events = []
            last_hash = None
            for line in lines:
                try:
                    ev = json.loads(line)
                except ValueError:
                    ev = None
                if isinstance(ev, dict) and ev.get("event_hash"):
                    last_hash = ev["event_hash"]
                elif isinstance(ev, dict) and last_hash is None:
                    legacy_events.append(ev)
            if last_hash:
                prev_hash = last_hash
            elif legacy_events:
                prev_hash = _legacy_events_anchor(legacy_events)
            else:
                # 既有内容全损坏：以原文哈希为锚继续链，校验时仍会
                # 因坏行判 invalid，不掩盖损坏。
                prev_hash = hashlib.sha256(
                    "\n".join(lines).encode("utf-8")).hexdigest()
        event["prev_hash"] = prev_hash
        event["event_hash"] = _event_hash(prev_hash, event)
        try:
            with open(Path(task_dir_path, "events.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError:
            pass
    return event


def read_events(task_dir_path, limit=500):
    path = Path(task_dir_path, "events.jsonl")
    events = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return events
    selected = lines if limit is None else lines[-limit:]
    for line in selected:
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    return events


def save_config(cfg, config_path=None, backup=True):
    """原子保存配置；覆盖已有文件前先备份时间戳副本（v3.1，保留最近
    CONFIG_BACKUP_KEEP 份，见 list_config_backups/restore_config_backup）。
    内容与磁盘一致时不备份，避免无谓 churn。备份失败不挡保存本身？
    不——备份是恢复保障，失败时抛错让调用方明确报错、旧配置原样保留。
    """
    p = Path(config_path) if config_path else default_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"
    if backup and p.is_file():
        try:
            current = p.read_text(encoding="utf-8")
        except OSError:
            current = None
        if current is not None and current != content:
            _backup_config_file(p)
    atomic_write_text(p, content)
    return p


def get_employee(cfg, employee_id):
    for e in cfg.get("employees", []):
        if e.get("id") == employee_id:
            return e
    return None


def tasks_root(cfg, config_path=None):
    env = os.environ.get("AGENT_LOOP_TASKS_DIR")
    if env:
        return Path(env).resolve()
    base = Path(config_path).resolve().parent if config_path else base_dir()
    d = (cfg.get("settings") or {}).get("tasksDir") or "tasks"
    p = Path(d)
    return p if p.is_absolute() else base / p


def swap_role(cfg, role, employee_id, config_path=None):
    """一键换人：把 employee_id 设为某工位主员工，旧主员工自动进替补队列头部。

    v3.1: 停用员工不上岗（enabled=false 直接拒绝，先启用再换）；
    reviewer/executor 只许具备本地文件能力的 CLI 型（经
    validate_employee_config 的能力校验）；同人兼多岗不拒绝，
    在返回的 warnings 里明示。config_path 给定时写 config 审计
    （config-audit.jsonl）；桥接层走候选副本+事务提交，提交成功后
    再用返回的 audit 载荷落审计，避免写盘失败却留假审计。
    """
    r = cfg["roles"].get(role)
    if r is None:
        raise ValueError(f"未知工位: {role}（可选 planner/supervisor/executor/reviewer）")
    emp = get_employee(cfg, employee_id)
    if emp is None:
        raise ValueError(f"未知员工: {employee_id}")
    if emp.get("enabled") is False:
        raise ValueError(
            f"员工 {employee_id} 已停用（enabled=false），停用员工不上岗；"
            "请先启用再换人")
    if role in ("executor", "reviewer"):
        validate_employee_config(emp, role=role)
    old = r.get("employeeId")
    r["employeeId"] = employee_id
    fb = [i for i in (r.get("fallback") or []) if i != employee_id and i != old]
    if role == "reviewer":
        def _can_review(eid):
            e = get_employee(cfg, eid)
            if e is None:
                return True
            try:
                return bool(make_adapter(e).capabilities().get("can_review"))
            except ValueError:
                return False
        fb = [i for i in fb if _can_review(i)]
        if old and old != employee_id and _can_review(old):
            r["fallback"] = [old] + fb
        else:
            r["fallback"] = fb
    else:
        r["fallback"] = ([old] + fb) if old and old != employee_id else fb
    warnings = []
    other_roles = [name for name, rv in (cfg.get("roles") or {}).items()
                   if name != role and isinstance(rv, dict)
                   and rv.get("employeeId") == employee_id]
    if other_roles:
        warnings.append(
            f"员工 {employee_id} 同时担任 {role} 与 "
            f"{'、'.join(sorted(other_roles))}（兼岗）：额度/登录问题会"
            "同时影响这些工位，且监工与审查同人时独立性打折")
    info = {"role": role, "from": old, "to": employee_id,
            "fallback": list(r["fallback"]), "warnings": warnings,
            "audit": {"action": "swap_role",
                      "detail": {"role": role, "from": old,
                                 "to": employee_id,
                                 "fallback": list(r["fallback"]),
                                 "warnings": warnings}}}
    if config_path:
        info["auditEntry"] = append_config_audit(
            config_path, "swap_role", info["audit"]["detail"])
    return info


def is_auth_quota_error(text):
    return bool(AUTH_QUOTA_RE.search(str(text or "")))


# ---------- v2.9: 团队共享记忆接入（memory.py 契约，导入失败降级） ----------
# memory.py 由独立模块提供：memory_root_for / ensure_project_memory /
# freeze_snapshot / format_memory_section / record_task_memory /
# memory_overview。引擎只按契约调用；模块缺失或调用失败时降级为
# 无记忆运行，绝不拖垮任务本身。
_MEMORY_MODULE = None
TERMINAL_TASK_STATUSES = ("completed", "failed", "blocked", "rejected",
                          "interrupted")


def _load_memory_module():
    """懒加载同目录 memory.py；失败返回 None（不缓存失败，后续可重试）。"""
    global _MEMORY_MODULE
    if _MEMORY_MODULE is not None:
        return _MEMORY_MODULE
    try:
        sibling = Path(__file__).resolve().parent / "memory.py"
        if sibling.is_file():
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "agent_loop_memory", sibling)
            if spec is None or spec.loader is None:
                return None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        else:
            import memory as mod  # noqa: F401
        for fn in ("memory_root_for", "ensure_project_memory",
                   "freeze_snapshot", "format_memory_section",
                   "record_task_memory", "memory_overview"):
            if not callable(getattr(mod, fn, None)):
                return None
        _MEMORY_MODULE = mod
        return mod
    except Exception:
        return None


def _memory_root(mod, config_path=None, task_dir_path=None):
    if config_path:
        return mod.memory_root_for(config_path)
    if task_dir_path:
        derived = Path(task_dir_path).resolve().parent.parent / "config.json"
        return mod.memory_root_for(derived)
    return mod.memory_root_for(None)


def _freeze_memory_snapshot(task_dir_path, config_path=None, brief="",
                            acceptance="", log=None):
    """冻结记忆快照到任务目录；模块缺失静默降级，调用失败只记 log。"""
    mod = _load_memory_module()
    if mod is None:
        return None
    try:
        root = _memory_root(mod, config_path, task_dir_path)
        mod.ensure_project_memory(root)
        return mod.freeze_snapshot(task_dir_path, root, brief, acceptance)
    except Exception as exc:
        if log:
            log(f"[memory] 冻结记忆快照失败，降级无记忆运行: {exc}")
        return None


def _memory_prompt_section(task_dir_path):
    """读任务目录 memory_snapshot.json 渲染记忆段；不存在则尝试冻结。

    只对真实任务目录（有 status.json）尝试冻结，避免对任意路径
    （如提示词单测的临时目录）乱写记忆文件。任何失败返回空串。
    """
    mod = _load_memory_module()
    if mod is None:
        return ""
    d = Path(task_dir_path)
    snapshot = None
    snap_path = d / "memory_snapshot.json"
    if snap_path.is_file():
        try:
            data = json.loads(snap_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                snapshot = data
        except (OSError, ValueError):
            snapshot = None
    if snapshot is None:
        if not (d / "status.json").is_file():
            return ""
        derived_cfg = d.resolve().parent.parent / "config.json"
        if not derived_cfg.is_file() and not os.environ.get(
                "AGENT_LOOP_MEMORY_DIR"):
            return ""
        brief_text = _read_optional_text(d / "brief.md")
        acceptance_text = _read_optional_text(d / "acceptance.md")
        snapshot = _freeze_memory_snapshot(
            d, derived_cfg if derived_cfg.is_file() else None,
            brief_text, acceptance_text)
        if not isinstance(snapshot, dict):
            return ""
    try:
        section = mod.format_memory_section(snapshot)
    except Exception:
        return ""
    return section.strip() if isinstance(section, str) else ""


def _record_task_memory_safe(task_dir_path, status, config_path=None,
                             log=None):
    """任务终态沉淀任务记忆；失败只记 log，绝不改任务结论。"""
    if not isinstance(status, dict):
        return False
    if normalize_status(status.get("status")) not in TERMINAL_TASK_STATUSES:
        return False
    mod = _load_memory_module()
    if mod is None:
        return False
    try:
        root = _memory_root(mod, config_path, task_dir_path)
        mod.record_task_memory(root, task_dir_path, status)
        return True
    except Exception as exc:
        if log:
            log(f"[memory] 记录任务记忆失败（不影响任务结论）: {exc}")
        return False


def _apply_config_overrides(cfg, overrides):
    """deepcopy cfg 后应用单任务覆盖（角色 swap_role 验真/approvalGate）。

    全局 cfg 不被修改；覆盖非法（未知员工/工位、API 型任执行审查）
    由 swap_role 抛 ValueError，调用方应在建任务目录前先验真。
    """
    snapshot_cfg = copy.deepcopy(cfg or {})
    if not overrides:
        return snapshot_cfg
    if not isinstance(overrides, dict):
        raise ValueError("overrides 必须是对象")
    roles = overrides.get("roles") or {}
    if not isinstance(roles, dict):
        raise ValueError("overrides.roles 必须是对象")
    for role, employee_id in roles.items():
        if employee_id:
            swap_role(snapshot_cfg, role, employee_id)
    gate = overrides.get("approvalGate")
    if gate is None and isinstance(overrides.get("settings"), dict):
        gate = overrides["settings"].get("approvalGate")
    if gate is not None:
        snapshot_cfg.setdefault("settings", {})["approvalGate"] = bool(gate)
    return snapshot_cfg


def _write_task_config_snapshot(task_dir_path, snapshot_cfg, evidence=None):
    payload = {"schema": 1, "createdAt": _now_iso(),
               "config": snapshot_cfg}
    if evidence:
        # v3.0.1: 快照内再存一份建任务冻结的 brief/acceptance 哈希，
        # 与 status.json、task_created 事件三处交叉核对，单改一处
        # 即在 Reviewer 证据校验时检出。
        payload["evidence"] = {
            "briefHash": evidence.get("briefHash"),
            "acceptanceHash": evidence.get("acceptanceHash"),
        }
    atomic_write_text(
        Path(task_dir_path) / "task_config_snapshot.json",
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
    )


def _snapshot_file_state(task_dir_path):
    """只判读快照文件本身：返回 (state, data, error)。

    state: present（可解析且结构完整）/ missing / corrupt。
    结构完整要求 config 含 employees 列表与 roles 对象——否则
    merge_config_defaults 会拿默认员工顶上，等同静默换人，按损坏
    处理。evidence 若存在必须是含字符串哈希的对象。
    """
    snap_path = Path(task_dir_path) / "task_config_snapshot.json"
    if not snap_path.is_file():
        return "missing", None, None
    try:
        data = json.loads(snap_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("快照根节点必须是对象")
        if data.get("schema") not in (1, None):
            raise ValueError(f"快照 schema 不支持: {data.get('schema')!r}")
        snap_cfg = data.get("config")
        if not isinstance(snap_cfg, dict) or not snap_cfg:
            raise ValueError("快照缺少 config 对象")
        if not isinstance(snap_cfg.get("employees"), list) \
                or not snap_cfg["employees"]:
            raise ValueError("快照 config 缺少 employees 列表")
        if not isinstance(snap_cfg.get("roles"), dict):
            raise ValueError("快照 config 缺少 roles 对象")
        evidence = data.get("evidence")
        if evidence is not None:
            if not isinstance(evidence, dict) or any(
                    evidence.get(k) is not None
                    and not isinstance(evidence.get(k), str)
                    for k in ("briefHash", "acceptanceHash")):
                raise ValueError("快照 evidence 结构损坏")
        return "present", data, None
    except Exception as exc:
        return "corrupt", None, str(exc)


def _load_task_config_snapshot_state(task_dir_path, fallback_cfg, log=None,
                                     expected=False):
    """读任务配置快照，返回 (cfg, state, error)。

    state: present（用快照）/ legacy_missing（旧版任务无快照，
    cfg=None，调用方用传入全局配置并标记）/ corrupt /
    missing_expected（建任务时有快照却被删）。v3.0.1 起损坏或
    应有却缺失绝不回退全局配置——旧任务重试悄悄换员工正是要
    防的——调用方应转 BLOCKED 等人工。快照缺 tasksDir 时保留
    传入值。
    """
    state, data, error = _snapshot_file_state(task_dir_path)
    if state == "missing":
        if expected:
            if log:
                log("[config] task_config_snapshot.json 应存在却缺失，"
                    "不回退全局配置，任务转 BLOCKED 等人工")
            return None, "missing_expected", "配置快照缺失"
        return None, "legacy_missing", None
    if state == "corrupt":
        if log:
            log(f"[config] task_config_snapshot.json 损坏（{error}），"
                "不回退全局配置，任务转 BLOCKED 等人工")
        return None, "corrupt", error
    snap_cfg = merge_config_defaults(data["config"])
    # merge 会给缺失的 tasksDir 填默认值；以原始快照是否写了为准，
    # 没写就保留传入 cfg 的 tasksDir（任务目录就是按它定位的）。
    raw_tasks_dir = ((data.get("config") or {}).get("settings") or {}
                     ).get("tasksDir")
    if not raw_tasks_dir:
        passed = ((fallback_cfg or {}).get("settings") or {}
                  ).get("tasksDir")
        if passed:
            snap_cfg.setdefault("settings", {})["tasksDir"] = passed
    if log:
        log("[config] 使用任务配置快照 task_config_snapshot.json"
            f"（tasksDir={snap_cfg['settings'].get('tasksDir')}）")
    return snap_cfg, "present", None


def _load_task_config_snapshot(task_dir_path, fallback_cfg, log=None):
    """兼容旧调用：快照可用返回其 config，缺失/损坏返回 None。

    v3.0.1 起损坏不再回退 fallback_cfg；需要区分旧版无快照与
    损坏的调用方用 _load_task_config_snapshot_state。
    """
    cfg, _state, _error = _load_task_config_snapshot_state(
        task_dir_path, fallback_cfg, log=log)
    return cfg


def _sync_snapshot_evidence(task_dir_path, brief_hash, acceptance_hash,
                            only_if_absent=False):
    """把冻结哈希同步进快照 evidence 段；快照缺失/损坏返回 False。"""
    snap_path = Path(task_dir_path) / "task_config_snapshot.json"
    if not snap_path.is_file():
        return False
    try:
        data = json.loads(snap_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) \
                or not isinstance(data.get("config"), dict):
            return False
        if only_if_absent and isinstance(data.get("evidence"), dict) \
                and data["evidence"].get("briefHash") \
                and data["evidence"].get("acceptanceHash"):
            return True
        data["evidence"] = {"briefHash": brief_hash,
                            "acceptanceHash": acceptance_hash}
        atomic_write_text(
            snap_path,
            json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return True
    except Exception:
        return False


def _update_task_config_snapshot(task_dir_path, mutator):
    """老板决策（换人/重试）后同步更新任务配置快照，尽力而为。"""
    snap_path = Path(task_dir_path) / "task_config_snapshot.json"
    if not snap_path.is_file():
        return False
    try:
        data = json.loads(snap_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(
                data.get("config"), dict):
            return False
        mutator(data["config"])
        atomic_write_text(
            snap_path,
            json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return True
    except Exception:
        return False


# ---------- 活动员工子进程注册表（停止运行中任务用） ----------
# run_task 线程通过 thread-local 标记当前任务目录，spawn_with_timeout
# 把子进程登记到该任务名下；stop_task 据此终止进程树。健康检查等
# 无标记线程不登记，不会被误杀。
_ACTIVE_PROCS = {}
_STOP_REQUESTED = set()
_ACTIVE_LOCK = threading.Lock()
_ACTIVE_TLS = threading.local()


def _task_key(task_dir_path):
    return str(Path(task_dir_path).resolve())


def _stop_requested(key):
    with _ACTIVE_LOCK:
        return key in _STOP_REQUESTED


def _kill_tree(proc):
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/pid", str(proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            os.killpg(os.getpgid(proc.pid), 9)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


# CLI 员工子进程环境白名单（v2.8.1 安全修复）：不再把平台进程的全部
# os.environ 继承给员工，避免员工读到平台进程里的 API Key 等无关密钥。
# 只传系统必需 + 代理（agy 靠代理出网）+ 调用方/员工配置显式声明的 env。
_CHILD_ENV_WHITELIST = frozenset({
    # 系统必需（Windows + POSIX）
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "TMPDIR",
    "USERPROFILE", "APPDATA", "LOCALAPPDATA",
    "HOMEDRIVE", "HOMEPATH", "HOME",
    "USERNAME", "USER", "LOGNAME", "USERDOMAIN", "COMPUTERNAME", "HOSTNAME",
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER",
    "OS", "SHELL", "TERM",
    "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    "PYTHONUTF8", "PYTHONIOENCODING",
    "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS",
    # PowerShell 模块路径/分析缓存：GitHub windows runner 镜像用
    # PSModuleAnalysisCachePath 指向预建缓存，丢掉它会让 powershell.exe
    # 首次自动加载 cmdlet 时全量分析所有已装模块，单次启动 >20s
    # （本地 PC 无此变量故不慢，v2.8.1 CI 两次失败即此因）
    "PSMODULEPATH", "PSMODULEANALYSISCACHEPATH",
    "SYSTEMDRIVE", "ALLUSERSPROFILE", "PUBLIC", "DRIVERDATA",
    # 代理（大小写都留；agy/CodeBuddy 出网靠它）
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
})


def build_child_env(extra=None):
    """构造员工子进程环境：白名单继承 + 显式 extra 覆盖。

    平台进程里的其它变量（API Key、令牌等）一律不传给 CLI 员工；
    API 型员工只在 ApiAdapter 内读自己的 apiKeyEnv，不经此函数。
    员工配置里显式声明的 env 由调用方并入 extra 传入。
    """
    env = {}
    upper = {k.upper(): v for k, v in os.environ.items()}
    # 键名统一大写输出：Windows 上父进程里可能是 Path/SystemRoot 等
    # 混合大小写（GitHub Actions runner 即如此），原样保留会让按
    # PATH 取值的调用方/测试拿不到；Windows 环境变量名本就不区分大小写。
    for name in _CHILD_ENV_WHITELIST:
        key = name.upper()
        if key in upper and key not in env:
            env[key] = upper[key]
    # 代理变量大小写各一份，兼容只认小写的工具（仅 POSIX）；
    # Windows 环境变量名不区分大小写，env block 里放仅大小写不同的
    # 重复键是未定义行为（.NET/PowerShell 去重保留哪份不确定，
    # 子进程可能只看到小写份），故 Windows 只给大写一份。
    if not IS_WIN:
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
            if name in env:
                env[name.lower()] = env[name]
    if extra:
        for k, v in dict(extra).items():
            if v is not None:
                env[str(k)] = str(v)
    return env


def _employee_declared_env(employee):
    """员工子进程要注入的环境变量（名->值），无则 {}。

    envNames 只存变量名，值在运行时从平台进程环境按名解析（配置里
    不落值）。旧 env（dict 或 "K=V" 行）v3.3.1 起在配置加载时迁移
    掉；内存里仍残留旧 env 时（迁移写盘失败/未经 load 的构造），
    只兼容注入非密钥条目——疑似密钥（变量名含 KEY/TOKEN/SECRET/
    PASSWORD 等分段，或值形似密钥）一律不注入，须先设到系统环境
    变量再经 envNames 解析，避免「只存变量名」对存量不成立。
    同名时 envNames 解析值优先；envNames 里平台环境不存在的名字
    不注入（准入测试/状态分类会报缺失）。
    """
    raw = (employee or {}).get("env")
    legacy = {}
    if isinstance(raw, dict):
        legacy = {str(k): str(v) for k, v in raw.items() if v is not None}
    elif isinstance(raw, (list, tuple)):
        legacy = parse_env_lines("\n".join(str(x) for x in raw))
    elif isinstance(raw, str) and raw.strip():
        legacy = parse_env_lines(raw)
    env = {k: v for k, v in legacy.items()
           if not _env_entry_suspected_secret(k, v)}
    for name in (employee or {}).get("envNames") or []:
        if isinstance(name, str) and name in os.environ:
            env[name] = os.environ[name]
    return env

def spawn_with_timeout(command, cwd=None, timeout_ms=None, env=None, on_output=None):
    """带超时的 shell 子进程。永不因非零退出码抛异常。

    Windows 走 PowerShell（与真机验证过的调用方式一致），其它平台走 sh。
    超时时整棵进程树杀掉（Windows: taskkill /T /F；POSIX: 进程组 SIGKILL）。
    """
    started = time.time()
    if IS_WIN:
        argv = ["powershell.exe", "-NoProfile", "-Command", command]
    else:
        argv = ["/bin/sh", "-c", command]
    full_env = build_child_env(env)
    kwargs = dict(
        cwd=str(cwd) if cwd else None,
        env=full_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    if IS_WIN:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(argv, **kwargs)
    except Exception as err:  # noqa: BLE001 - 与 Node 版一致，spawn 失败也返回结构化结果
        return {"code": None, "stdout": "", "stderr": str(err), "timedOut": False,
                "durationMs": 0, "spawnError": str(err)}

    _active_key = getattr(_ACTIVE_TLS, "task_key", None)
    if _active_key:
        with _ACTIVE_LOCK:
            _ACTIVE_PROCS[_active_key] = proc

    out_parts, err_parts = [], []

    def reader(stream, parts):
        try:
            for line in stream:
                parts.append(line)
                if on_output:
                    on_output(line)
        except Exception:
            pass

    threads = [
        threading.Thread(target=reader, args=(proc.stdout, out_parts), daemon=True),
        threading.Thread(target=reader, args=(proc.stderr, err_parts), daemon=True),
    ]
    for t in threads:
        t.start()

    timed_out = False
    try:
        proc.wait(timeout=(timeout_ms / 1000.0) if timeout_ms else None)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
    # 两个 reader 共用一个 2 秒上限（顺序各等 2 秒最坏拖 4 秒，
    # stop_task 的状态确认窗口会被吃掉大半）。
    _join_deadline = time.monotonic() + 2
    for t in threads:
        t.join(timeout=max(0.0, _join_deadline - time.monotonic()))
    # 显式关管道句柄：子进程被杀后若孙进程仍持有 stdout/stderr，
    # 不关会让任务目录/文件句柄在 Windows 上延迟释放（WinError 32）。
    # 但 reader 线程还堵在 readline 上时 close() 会等它的锁，
    # 直到孙进程退出才返回——stop 杀掉 PowerShell 后、python 孙
    # 进程在 taskkill 枚举之后才拉起时就会这样挂住 run_task，
    # 状态迟迟落不到 interrupted（CI 时序失败根因）。reader 是
    # daemon 线程，孙进程退出后自然 EOF 收尾，这里只关已读完的。
    for t, stream in zip(threads, (proc.stdout, proc.stderr)):
        if t.is_alive():
            continue
        try:
            if stream:
                stream.close()
        except Exception:
            pass
    if _active_key:
        with _ACTIVE_LOCK:
            if _ACTIVE_PROCS.get(_active_key) is proc:
                del _ACTIVE_PROCS[_active_key]
    return {
        "code": proc.returncode,
        "stdout": "".join(out_parts),
        "stderr": "".join(err_parts),
        "timedOut": timed_out,
        "durationMs": int((time.time() - started) * 1000),
    }


def fill_template(template, employee):
    """填命令模板占位符。

    {prompt} 不直接拼进命令行（引号/换行在 cmd/PowerShell 里都容易炸），
    而是通过环境变量 AGENT_LOOP_PROMPT 传入；{cwd} 同理。
    {model}/{effort} 是简单标识符，直接替换；为空时连同前面的 --model/--effort 一起去掉。
    """
    cmd = str(template or "")
    model = employee.get("model") or ""
    effort = employee.get("effort") or ""
    cmd = _RE_MODEL_FLAG.sub(f"--model {model}" if model else "", cmd)
    cmd = _RE_EFFORT_FLAG.sub(f"--effort {effort}" if effort else "", cmd)
    cmd = cmd.replace("{model}", model).replace("{effort}", effort)
    cmd = cmd.replace("{prompt}", '"$env:AGENT_LOOP_PROMPT"' if IS_WIN else '"$AGENT_LOOP_PROMPT"')
    cmd = cmd.replace("{cwd}", "$env:AGENT_LOOP_CWD" if IS_WIN else '"$AGENT_LOOP_CWD"')
    cmd = cmd.replace("{promptFile}", employee.get("stdinFile") or "executor-prompt.txt")
    return _RE_MULTI_SPACE.sub(" ", cmd).strip()


def executor_dispatch_command(employee):
    """生成「监工在其终端里派活给执行员工」时要跑的那条命令（写进监工提示词）。"""
    filled = fill_template(employee.get("command"), employee)
    prompt_file = employee.get("stdinFile") or "executor-prompt.txt"
    if employee.get("stdinFile"):
        # 已在真机验证：Get-Content executor-prompt.txt -Raw | codebuddy -p -y ...
        return (f"Get-Content {prompt_file} -Raw | {filled}" if IS_WIN
                else f"cat {prompt_file} | {filled}")
    if "{prompt}" in (employee.get("command") or ""):
        arg = f"$(Get-Content {prompt_file} -Raw)" if IS_WIN else f'"$(cat {prompt_file})"'
        return fill_template(employee["command"].replace("{prompt}", arg), employee)
    return filled


# ---------- 员工适配器接口层（v2.6） ----------

@runtime_checkable
class EmployeeAdapter(Protocol):
    """统一员工适配器协议：屏蔽 CLI / API / Manual 调用差异。"""

    def health_check(self, timeout_ms: int | None = None) -> dict[str, Any]:
        """返回 {ok: bool|None, detail: str}"""
        ...

    def run(
        self,
        prompt: str,
        workdir: str | Path | None = None,
        timeout: float | int | None = None,
        env: dict[str, str] | None = None,
        on_output: Any = None,
    ) -> dict[str, Any]:
        """返回 {exit_code, stdout, stderr, duration_ms, session_id}（可含 timed_out/command）"""
        ...

    def capabilities(self) -> dict[str, Any]:
        """返回 {type, can_execute, can_review, supports_stdin_file, supports_session_resume}"""
        ...


class CliAdapter:
    """CLI 型员工适配器：命令模板 + stdinFile + 进程树超时杀。"""

    def __init__(self, employee_config: dict[str, Any]):
        self.config = employee_config

    def capabilities(self) -> dict[str, Any]:
        return {
            "type": "cli",
            "can_execute": True,
            "can_review": True,
            "supports_stdin_file": bool(self.config.get("stdinFile")),
            "supports_session_resume": True,
        }

    def health_check(self, timeout_ms: int | None = None) -> dict[str, Any]:
        if self.config.get("enabled") is False:
            return {"ok": False, "detail": "未启用（enabled=false）"}
        hc = self.config.get("healthCheck")
        if not hc:
            return {"ok": None, "detail": "未配置健康检查命令"}
        effective_timeout = 15000 if timeout_ms is None else timeout_ms
        r = spawn_with_timeout(hc, timeout_ms=effective_timeout,
                               env=_employee_declared_env(self.config) or None)
        if r["timedOut"]:
            return {"ok": False, "detail": f"健康检查超时（>{effective_timeout}ms）: {hc}"}
        lines = (r["stdout"] or r["stderr"] or "").strip().splitlines()
        first = lines[0] if lines else ""
        return {"ok": r["code"] == 0, "detail": f"exit={r['code']} {first}".strip()}

    def run(
        self,
        prompt: str,
        workdir: str | Path | None = None,
        timeout: float | int | None = None,
        env: dict[str, str] | None = None,
        on_output: Any = None,
    ) -> dict[str, Any]:
        if self.config.get("enabled") is False:
            return {
                "exit_code": 1,
                "stdout": "",
                "stderr": f"员工 {self.config.get('id', '')} 未启用（enabled=false）",
                "duration_ms": 0,
                "session_id": None,
                "timed_out": False,
                "command": "",
            }
        if self.config.get("stdinFile") and workdir:
            Path(workdir, self.config["stdinFile"]).write_text(prompt, encoding="utf-8")
            command = executor_dispatch_command(self.config)
        else:
            command = fill_template(self.config.get("command"), self.config)
        run_env = dict(_employee_declared_env(self.config))
        run_env.update({"AGENT_LOOP_PROMPT": prompt,
                        "AGENT_LOOP_CWD": str(workdir or "")})
        if env:
            run_env.update(env)
        timeout_ms = int(timeout * 1000) if timeout is not None else None
        r = spawn_with_timeout(
            command, cwd=workdir, timeout_ms=timeout_ms, env=run_env, on_output=on_output,
        )
        session_id = _extract_session_id(f"{r['stdout']}\n{r['stderr']}")
        return {
            "exit_code": r["code"],
            "stdout": r["stdout"],
            "stderr": r["stderr"],
            "duration_ms": r["durationMs"],
            "session_id": session_id,
            "timed_out": r["timedOut"],
            "command": command,
        }


class ApiAdapter:
    """API 型员工适配器：OpenAI 兼容纯文本接口，不能执行本地命令或审查本地产物。"""

    def __init__(self, employee_config: dict[str, Any]):
        self.config = employee_config

    def capabilities(self) -> dict[str, Any]:
        return {
            "type": "api",
            "can_execute": False,
            "can_review": False,
            "supports_stdin_file": False,
            "supports_session_resume": False,
        }

    def health_check(self, timeout_ms: int | None = None) -> dict[str, Any]:
        if self.config.get("enabled") is False:
            return {"ok": False, "detail": "未启用（enabled=false）"}
        key_env = self.config.get("apiKeyEnv") or "AGENT_LOOP_API_KEY"
        has = bool(os.environ.get(key_env))
        return {
            "ok": has,
            "detail": (f"环境变量 {key_env} 已设置（未做联网验证）" if has
                       else f"环境变量 {key_env} 未设置"),
        }

    def run(
        self,
        prompt: str,
        workdir: str | Path | None = None,
        timeout: float | int | None = None,
        env: dict[str, str] | None = None,
        on_output: Any = None,
    ) -> dict[str, Any]:
        if self.config.get("enabled") is False:
            return {
                "exit_code": 1,
                "stdout": "",
                "stderr": f"员工 {self.config.get('id', '')} 未启用（enabled=false）",
                "duration_ms": 0,
                "session_id": None,
                "timed_out": False,
                "command": "",
            }
        key_env = self.config.get("apiKeyEnv") or "AGENT_LOOP_API_KEY"
        key = (env or {}).get(key_env) or os.environ.get(key_env)
        base = str(self.config.get("baseUrl") or "").rstrip("/")
        cmd_desc = f"POST {base}/chat/completions (model={self.config.get('model')})"
        if not key:
            err_msg = f"Authentication required: 环境变量 {key_env} 未设置（API Key 只从环境变量读）"
            if on_output:
                on_output(err_msg)
            return {
                "exit_code": 1,
                "stdout": "",
                "stderr": err_msg,
                "duration_ms": 0,
                "session_id": None,
                "timed_out": False,
                "command": cmd_desc,
            }
        started = time.time()
        req = urllib.request.Request(
            f"{base}/chat/completions",
            data=json.dumps({
                "model": self.config.get("model"),
                "messages": [{"role": "user", "content": prompt}],
            }).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                data = json.loads(res.read().decode("utf-8", "replace"))
            out = ""
            choices = data.get("choices") or []
            if choices:
                out = (choices[0].get("message") or {}).get("content") or ""
            if on_output and out:
                on_output(out)
            return {
                "exit_code": 0,
                "stdout": out,
                "stderr": "",
                "duration_ms": int((time.time() - started) * 1000),
                "session_id": None,
                "timed_out": False,
                "command": cmd_desc,
            }
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8", "replace")[:500] if err.fp else ""
            err_msg = f"API HTTP {err.code}: {body}"
            if on_output:
                on_output(err_msg)
            return {
                "exit_code": 1,
                "stdout": "",
                "stderr": err_msg,
                "duration_ms": int((time.time() - started) * 1000),
                "session_id": None,
                "timed_out": False,
                "command": cmd_desc,
            }
        except Exception as err:  # noqa: BLE001
            timed_out = isinstance(err, TimeoutError) or "timed out" in str(err).lower()
            err_msg = "API 请求超时" if timed_out else str(err)
            if on_output:
                on_output(err_msg)
            return {
                "exit_code": 1,
                "stdout": "",
                "stderr": err_msg,
                "duration_ms": int((time.time() - started) * 1000),
                "session_id": None,
                "timed_out": timed_out,
                "command": cmd_desc,
            }


class ManualAdapter:
    """外部/人工工位占位适配器：平台不直接调用。"""

    def __init__(self, employee_config: dict[str, Any]):
        self.config = employee_config

    def capabilities(self) -> dict[str, Any]:
        return {
            "type": "manual",
            "can_execute": False,
            "can_review": False,
            "supports_stdin_file": False,
            "supports_session_resume": False,
        }

    def health_check(self, timeout_ms: int | None = None) -> dict[str, Any]:
        return {"ok": True, "detail": "外部/人工员工，无需检查"}

    def run(
        self,
        prompt: str,
        workdir: str | Path | None = None,
        timeout: float | int | None = None,
        env: dict[str, str] | None = None,
        on_output: Any = None,
    ) -> dict[str, Any]:
        return {
            "exit_code": 1,
            "stdout": "",
            "stderr": f"员工 {self.config.get('id', '')} 是外部/人工员工，平台无法直接调用",
            "duration_ms": 0,
            "session_id": None,
            "timed_out": False,
            "command": "",
        }


def make_adapter(employee_config: dict[str, Any]) -> EmployeeAdapter:
    """按 employee_config['type'] 分发适配器；未知 type 抛 ValueError。"""
    if not isinstance(employee_config, dict):
        raise ValueError("员工配置必须是对象")
    emp_type = employee_config.get("type")
    if emp_type == "cli":
        return CliAdapter(employee_config)
    if emp_type == "api":
        return ApiAdapter(employee_config)
    if emp_type == "manual":
        return ManualAdapter(employee_config)
    raise ValueError(f"未知员工类型: {emp_type!r}（仅支持 {'/'.join(VALID_EMPLOYEE_TYPES)}）")


def validate_employee_config(employee_config: dict[str, Any], role: str | None = None) -> dict[str, Any]:
    """校验员工配置：必填字段、command 占位合法性、角色能力约束（如 api 型禁任 executor/reviewer）。"""
    if not isinstance(employee_config, dict):
        raise ValueError("员工配置必须是对象")
    emp_id = employee_config.get("id")
    if not isinstance(emp_id, str) or not emp_id.strip():
        raise ValueError("employees 里有条目缺少有效 id")
    emp_type = employee_config.get("type")
    if emp_type not in VALID_EMPLOYEE_TYPES:
        raise ValueError(f"员工 {emp_id} 的 type 非法: {emp_type!r}（仅支持 {'/'.join(VALID_EMPLOYEE_TYPES)}）")

    if emp_type == "cli":
        cmd = employee_config.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            raise ValueError(f"CLI 员工 {emp_id} 缺少必填字段 command")
        unknown_ph = [p for p in _RE_CMD_PLACEHOLDER.findall(cmd) if p not in ALLOWED_COMMAND_PLACEHOLDERS]
        if unknown_ph:
            raise ValueError(
                f"CLI 员工 {emp_id} 的 command 含非法占位符: {', '.join('{' + p + '}' for p in unknown_ph)}"
            )
    elif emp_type == "api":
        base_url = employee_config.get("baseUrl")
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError(f"API 员工 {emp_id} 缺少必填字段 baseUrl")
        model = employee_config.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ValueError(f"API 员工 {emp_id} 缺少必填字段 model")

    if role in ("executor", "reviewer"):
        caps = make_adapter(employee_config).capabilities()
        if role == "executor" and not caps.get("can_execute"):
            raise ValueError(f"{emp_type} 型员工 {emp_id} 不具备本地执行能力，不能担任 executor")
        if role == "reviewer" and not caps.get("can_review"):
            raise ValueError(f"{emp_type} 型员工 {emp_id} 无法读取本地文件，不能担任 reviewer")

    # v3.1: env/envNames/apiKeyEnv 只许变量名，疑似密钥值一律拒绝
    # 落盘（桥接层整表 save_config 也走这里，堵住绕过员工接口的路径）。
    env_problems = _employee_env_problems(employee_config)
    if env_problems:
        raise ValueError(f"员工 {emp_id} 的环境变量配置不合法: "
                         + "；".join(env_problems))

    return employee_config


def run_api_employee(employee, prompt, timeout_ms=None):
    adapter = ApiAdapter(employee)
    res = adapter.run(prompt, timeout=(timeout_ms / 1000.0) if timeout_ms is not None else None)
    return {
        "code": res["exit_code"],
        "stdout": res["stdout"],
        "stderr": res["stderr"],
        "timedOut": res["timed_out"],
        "durationMs": res["duration_ms"],
    }


def run_employee(employee, prompt, cwd=None, timeout_ms=None, on_output=None):
    """调用一个员工干一轮活（经 EmployeeAdapter）。返回 {code, stdout, stderr, timedOut, durationMs, command, session_id}"""
    if employee is None:
        raise ValueError("员工不存在")
    adapter = make_adapter(employee)
    res = adapter.run(
        prompt,
        workdir=cwd,
        timeout=(timeout_ms / 1000.0) if timeout_ms is not None else None,
        on_output=on_output,
    )
    return {
        "code": res["exit_code"],
        "stdout": res["stdout"],
        "stderr": res["stderr"],
        "timedOut": res["timed_out"],
        "durationMs": res["duration_ms"],
        "command": res["command"],
        "session_id": res["session_id"],
    }


def health_check_employee(cfg, employee):
    timeout_ms = cfg["settings"]["healthTimeoutMs"]
    adapter = make_adapter(employee)
    res = adapter.health_check(timeout_ms=timeout_ms)
    return {"id": employee["id"], "ok": res["ok"], "detail": res["detail"]}


def health_all(cfg):
    employees = cfg.get("employees") or []
    if len(employees) <= 1:
        return [health_check_employee(cfg, e) for e in employees]
    max_workers = min(len(employees), 6)
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        return list(pool.map(lambda e: health_check_employee(cfg, e), employees))


def _command_executable(command):
    """从命令模板提取可执行文件首词（处理 & 前缀与引号路径）。"""
    text = str(command or "").strip()
    if text.startswith("&"):
        text = text[1:].strip()
    if not text:
        return ""
    if text[0] in ("'", '"'):
        end = text.find(text[0], 1)
        return text[1:end] if end > 0 else text[1:]
    return text.split()[0].strip("'\"")


def _completed_participant_ids(tasks_dir):
    """扫描 tasks_dir 历史：completed 任务里任一角色参与过的员工 id。"""
    participants = set()
    if not tasks_dir:
        return participants
    root = Path(tasks_dir)
    if not root.is_dir():
        return participants
    try:
        entries = [e for e in root.iterdir() if e.is_dir()]
    except OSError:
        return participants
    for d in entries:
        try:
            status = json.loads(
                (d / "status.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(status, dict):
            continue
        if normalize_status(status.get("status")) != "completed":
            continue
        for field in ("supervisorEmployeeId", "executorEmployeeId",
                      "reviewerEmployeeId"):
            if status.get(field):
                participants.add(status[field])
        for attempt in status.get("attempts") or []:
            if isinstance(attempt, dict):
                for field in ("supervisor", "executor", "reviewer"):
                    if attempt.get(field):
                        participants.add(attempt[field])
    return participants


def employee_readiness(cfg, tasks_dir=None, run_health=True):
    """员工就绪检测：installed/loggedIn/headlessOk/fullTaskOk 分级。

    installed: CLI 命令可执行文件存在（shutil.which/路径），API 型看
    apiKeyEnv 是否设置，manual 型恒 True。loggedIn: health_check ok
    （run_health=False 时为 None 表示未知，供测试/快速展示）。
    headlessOk: health ok 且 cli/api 型。fullTaskOk: 历史上有该员工
    任一角色参与且 completed 的任务。stage 取最高达成阶段。
    """
    cfg = cfg or {}
    if tasks_dir is None:
        try:
            tasks_dir = tasks_root(cfg)
        except Exception:
            tasks_dir = None
    completed_ids = _completed_participant_ids(tasks_dir)
    health_timeout = ((cfg.get("settings") or {}).get("healthTimeoutMs")
                      or 15000)
    out = []
    for emp in cfg.get("employees") or []:
        if not isinstance(emp, dict):
            continue
        emp_id = emp.get("id")
        emp_type = emp.get("type")
        details = []
        if emp_type == "manual":
            installed = True
            details.append("人工/外部员工，无需安装")
        elif emp_type == "api":
            key_env = emp.get("apiKeyEnv") or "AGENT_LOOP_API_KEY"
            installed = bool(os.environ.get(key_env))
            details.append(
                f"环境变量 {key_env} 已设置" if installed
                else f"环境变量 {key_env} 未设置")
        elif emp_type == "cli":
            exe = _command_executable(emp.get("command"))
            if not exe or "{" in exe:
                installed = False
                details.append("未配置可执行命令")
            elif "/" in exe or "\\" in exe:
                expanded = os.path.expandvars(os.path.expanduser(exe))
                installed = Path(expanded).exists() or bool(
                    shutil.which(expanded))
                details.append(f"命令 {exe} {'存在' if installed else '不存在'}")
            else:
                installed = bool(shutil.which(exe))
                details.append(
                    f"命令 {exe} {'在 PATH 中' if installed else '不在 PATH 中'}")
        else:
            installed = False
            details.append(f"未知员工类型: {emp_type!r}")

        if not run_health:
            logged_in = None
            details.append("未做健康检查（登录状态未知）")
        elif not installed:
            logged_in = False
        else:
            try:
                res = make_adapter(emp).health_check(
                    timeout_ms=health_timeout)
                logged_in = res.get("ok")
                if res.get("detail"):
                    details.append(str(res["detail"]))
            except Exception as exc:
                logged_in = False
                details.append(f"健康检查异常: {exc}")

        headless_ok = bool(logged_in) and emp_type in ("cli", "api")
        full_task_ok = emp_id in completed_ids
        if full_task_ok:
            stage = "full_task_ok"
        elif headless_ok:
            stage = "headless_ok"
        elif logged_in:
            stage = "logged_in"
        elif installed:
            stage = "installed"
        else:
            stage = "not_installed"
        out.append({
            "id": emp_id,
            "name": emp.get("name") or emp_id,
            "type": emp_type,
            "installed": installed,
            "loggedIn": logged_in,
            "headlessOk": headless_ok,
            "fullTaskOk": full_task_ok,
            "stage": stage,
            "detail": "；".join(details),
        })
    return out



# ---------- v3.1: 员工管理原子接口 / 准入五层 / 配置备份审计 ----------
#
# 设计决定（切片1）：
# - 原子接口只改传入的 cfg dict（与 swap_role 一致），不自己落盘；
#   桥接层在候选副本上调用、事务提交成功后再落审计。直接调用方
#   可传 config_path=... 让接口顺带写 config-audit.jsonl。
# - env 迁移：任何经 add/update 的写入一律转成 envNames 变量名
#   列表并删掉 env 字段——值从此只活在平台进程环境里，运行时按名
#   解析。旧 dict 里的非密钥值会被丢弃并在 warnings 明示，疑似密钥
#   值直接拒绝（不静默吞掉，避免用户以为密钥已保存）。存量旧 env
#   在配置加载时迁移（v3.3.1，见下方旧 env 迁移段）：值不进新
#   配置、留 envMigrationPending 待手动设置标记，疑似密钥条目
#   在迁移完成前也不再注入子进程。
# - ready 字段：{status, level, checkedAt, detail}，add 时为 untested，
#   test_employee 后更新为最高通过层（installed/headless_ok/file_ok/
#   full_task_ok 或 failed_l<N>）。employee_readiness 的实时分级不变，
#   ready 是落盘的历史结论，两者互补。
# - 审计：config 同目录 config-audit.jsonl（append-only，一行一条
#   {ts, action, detail}）；detail 写入前脱敏（密钥类键丢弃、account
#   打码）。任务级 audit.json/events.jsonl 不动。
# - 备份：save_config 覆盖前自动备份到 config-backups/（保留最近
#   CONFIG_BACKUP_KEEP 份）；restore 先备份当前版再恢复，恢复本身
#   可再恢复回来（连按两次等于撤销恢复）。


def _looks_like_secret(value):
    """疑似密钥值判定：已知前缀/JWT/PEM/Bearer，或长高熵串。"""
    text = str(value or "")
    if any(rx.search(text) for rx in _SECRET_VALUE_RES):
        return True
    stripped = text.strip()
    if (len(stripped) >= 40
            and re.fullmatch(r"[A-Za-z0-9+/=_-]+", stripped)
            and any(c.isdigit() for c in stripped)
            and any(c.islower() for c in stripped)
            and any(c.isupper() for c in stripped)):
        return True
    return False


# 桥接层等外部调用方的公开别名（判定口径与引擎内部一致）
looks_like_secret = _looks_like_secret


def _employee_env_problems(employee):
    """env/envNames/apiKeyEnv 的问题列表（空=合法）。只查名与疑似密钥。"""
    problems = []
    emp = employee or {}
    names = emp.get("envNames")
    if names is not None:
        if not isinstance(names, (list, tuple)):
            problems.append("envNames 必须是变量名列表")
        else:
            seen = set()
            for name in names:
                if not isinstance(name, str) or not ENV_NAME_RE.match(name):
                    problems.append(
                        f"envNames 条目 {name!r} 不是合法变量名"
                        "（只许大写字母/数字/下划线且不以数字开头，"
                        "含 = 的 NAME=value 形式不接受，值请放系统环境变量）")
                elif name in seen:
                    problems.append(f"envNames 变量名重复: {name}")
                seen.add(name)
    raw = emp.get("env")
    if isinstance(raw, dict):
        # v3.3.1 迁移保留的非法名非密钥条目带 invalidName 标记，
        # 不因此挡住整表校验/保存（等用户改名处理）；疑似密钥值
        # 无论有无标记一律报问题。
        retained_invalid = {
            entry.get("name")
            for entry in emp.get("envMigrationPending") or []
            if isinstance(entry, dict) and entry.get("invalidName")}
        for key, value in raw.items():
            if not ENV_NAME_RE.match(str(key)) \
                    and str(key) not in retained_invalid:
                problems.append(f"env 键 {key!r} 不是合法变量名")
            if value not in (None, "") and _env_entry_suspected_secret(
                    str(key), value):
                problems.append(
                    f"env[{key}] 疑似密钥（变量名或值），拒绝写入配置；"
                    "请把值放进系统环境变量，配置里只留变量名（envNames）")
    elif isinstance(raw, (list, tuple)):
        for entry in raw:
            text = str(entry)
            if "=" in text:
                key, _, value = text.partition("=")
                if value.strip() and _env_entry_suspected_secret(
                        key.strip(), value.strip()):
                    problems.append(
                        f"env 条目 {key.strip()} 疑似密钥，拒绝写入配置")
    elif isinstance(raw, str) and raw.strip():
        for key, value in parse_env_lines(raw).items():
            if value and _env_entry_suspected_secret(key, value):
                problems.append(
                    f"env 条目 {key} 疑似密钥，拒绝写入配置")
    key_env = emp.get("apiKeyEnv")
    if key_env:
        if not isinstance(key_env, str) or not ENV_NAME_RE.match(key_env):
            problems.append(
                f"apiKeyEnv {key_env!r} 不是合法变量名"
                "（这里只填变量名，Key 本身放系统环境变量）")
    return problems


def employee_env_names(employee):
    """员工声明的全部环境变量名（envNames + 旧 env 的键），去重保序。"""
    emp = employee or {}
    names = []
    for name in emp.get("envNames") or []:
        if isinstance(name, str) and name not in names:
            names.append(name)
    raw = emp.get("env")
    legacy_keys = []
    if isinstance(raw, dict):
        legacy_keys = [str(k) for k in raw]
    elif isinstance(raw, (list, tuple)):
        legacy_keys = list(parse_env_lines(
            "\n".join(str(x) for x in raw)))
    elif isinstance(raw, str):
        legacy_keys = list(parse_env_lines(raw))
    for name in legacy_keys:
        if name not in names:
            names.append(name)
    return names


def _normalize_env_write(source, warnings):
    """把 source 里的 env/envNames 规整成变量名列表（写入用）。

    envNames 条目含 = 或格式非法直接抛 ValueError；旧 env dict 的
    键转为变量名、值丢弃（warnings 明示），疑似密钥值抛错拒绝。
    source 两者都没有时返回 None（调用方决定是否迁移既有旧 env）。
    """
    if "envNames" not in source and "env" not in source:
        return None
    names = []
    for name in source.get("envNames") or []:
        if not isinstance(name, str) or not ENV_NAME_RE.match(name):
            raise ValueError(
                f"envNames 条目 {name!r} 不是合法变量名"
                "（只许 ^[A-Z_][A-Z0-9_]*$；含 = 的 NAME=value 不接受，"
                "值请放系统环境变量）")
        if name not in names:
            names.append(name)
    raw = source.get("env")
    if raw is not None:
        if isinstance(raw, dict):
            dropped = []
            for key, value in raw.items():
                key = str(key)
                if not ENV_NAME_RE.match(key):
                    raise ValueError(f"env 键 {key!r} 不是合法变量名")
                if value is not None and _looks_like_secret(value):
                    raise ValueError(
                        f"env[{key}] 的值疑似密钥，拒绝写入配置；"
                        "请把值放进系统环境变量，配置里只留变量名")
                if key not in names:
                    names.append(key)
                if value not in (None, ""):
                    dropped.append(key)
            if dropped:
                warnings.append(
                    "旧 env 的值已丢弃，只保留变量名（"
                    + "、".join(dropped)
                    + "）；运行时按名从系统环境变量解析，请确认这些"
                    "变量已在系统环境里设置")
        elif isinstance(raw, (list, tuple, str)):
            entries = raw if isinstance(raw, (list, tuple)) else [
                ln for ln in str(raw).splitlines() if ln.strip()]
            for entry in entries:
                text = str(entry).strip()
                if not text or text.startswith("#"):
                    continue
                if "=" in text:
                    raise ValueError(
                        f"env 条目 {text.split('=', 1)[0].strip()!r} 含 =，"
                        "新写入只存变量名；值请放系统环境变量")
                if not ENV_NAME_RE.match(text):
                    raise ValueError(f"env 条目 {text!r} 不是合法变量名")
                if text not in names:
                    names.append(text)
        else:
            raise ValueError("env 必须是对象或变量名列表")
    return names


def validate_employee(employee):
    """结构合法性检查，返回问题列表（空列表=合法）。不抛异常。

    在 validate_employee_config（必填/占位/能力）之上补字段检查：
    字段白名单（EMPLOYEE_STORED_FIELDS，v3.3.1 起整表校验也走这里）、
    id 格式、enabled/timeouts 类型、env 只存变量名、expiryDate
    格式、stdinFile 不许路径穿越、command/healthCheck/baseUrl 里
    不许嵌疑似密钥、密钥类字段名（apiKey/token 等）不许出现。
    """
    problems = []
    if not isinstance(employee, dict):
        return ["员工配置必须是对象"]
    for key in employee:
        if is_secret_field_name(key):
            problems.append(
                f"字段 {key!r} 疑似存放密钥，配置里不许存密钥；"
                "请用 apiKeyEnv/envNames 只存环境变量名")
        elif key not in EMPLOYEE_STORED_FIELDS:
            problems.append(
                f"字段 {key!r} 不在员工字段白名单内"
                f"（只许 {'、'.join(sorted(EMPLOYEE_STORED_FIELDS))}）")
    emp_id = employee.get("id")
    if isinstance(emp_id, str) and emp_id.strip() \
            and not EMPLOYEE_ID_RE.match(emp_id.strip()):
        problems.append(
            f"员工 id {emp_id!r} 格式非法（只许字母/数字/下划线/连字符，"
            "且以字母或数字开头）")
    try:
        validate_employee_config(employee)
    except ValueError as exc:
        problems.append(str(exc))
    if "name" in employee and not isinstance(employee.get("name"), str):
        problems.append("name 必须是字符串")
    if "enabled" in employee \
            and not isinstance(employee.get("enabled"), bool):
        problems.append("enabled 必须是布尔值")
    timeouts = employee.get("timeouts")
    if timeouts is not None:
        if not isinstance(timeouts, dict):
            problems.append("timeouts 必须是对象 {healthMs, taskMs}")
        else:
            for key, value in timeouts.items():
                if key not in EMPLOYEE_TIMEOUT_KEYS:
                    problems.append(
                        f"timeouts 含未知键 {key!r}"
                        f"（只许 {'/'.join(sorted(EMPLOYEE_TIMEOUT_KEYS))}）")
                elif isinstance(value, bool) \
                        or not isinstance(value, (int, float)) \
                        or not (1000 <= value <= 86400000):
                    problems.append(
                        f"timeouts.{key} 必须是 1000..86400000 的毫秒数")
    expiry = employee.get("expiryDate")
    if expiry:
        try:
            datetime.strptime(str(expiry), "%Y-%m-%d")
        except ValueError:
            problems.append(f"expiryDate {expiry!r} 不是 YYYY-MM-DD 日期")
    stdin_file = employee.get("stdinFile")
    if stdin_file and ("/" in str(stdin_file) or "\\" in str(stdin_file)
                       or ".." in str(stdin_file)):
        problems.append("stdinFile 只许文件名，不许带路径")
    for field in ("command", "healthCheck", "baseUrl"):
        value = employee.get(field)
        if isinstance(value, str) and _looks_like_secret(value):
            problems.append(
                f"{field} 里疑似嵌了密钥，拒绝；密钥请放系统环境变量，"
                "配置里只留变量名")
    base_url = employee.get("baseUrl")
    if base_url and not re.match(r"^https?://", str(base_url)):
        problems.append("baseUrl 必须以 http:// 或 https:// 开头")
    ready = employee.get("ready")
    if ready is not None and not isinstance(ready, dict):
        problems.append("ready 必须是对象 {status, level, checkedAt, detail}")
    pending = employee.get("envMigrationPending")
    if pending is not None:
        if not isinstance(pending, (list, tuple)):
            problems.append(
                "envMigrationPending 必须是待迁移变量名列表")
        else:
            for entry in pending:
                if not isinstance(entry, dict) \
                        or not isinstance(entry.get("name"), str) \
                        or not entry.get("name"):
                    problems.append(
                        "envMigrationPending 条目必须是含变量名 name "
                        "的对象（只记变量名，不记值）")
                    break
                extra = set(entry) - {"name", "suspectedSecret",
                                      "invalidName"}
                if extra:
                    problems.append(
                        "envMigrationPending 条目含未知键 "
                        + "、".join(sorted(map(str, extra)))
                        + "（只许 name/suspectedSecret/invalidName，"
                        "不许带值）")
                    break
    return problems


def _check_writable_fields(source, allow_id=False):
    unknown = [k for k in source
               if k not in EMPLOYEE_WRITABLE_FIELDS
               and not (allow_id and k == "id")]
    if unknown:
        raise ValueError(
            "含不允许写入的字段: " + "、".join(sorted(map(str, unknown)))
            + "（可写字段: "
            + "、".join(sorted(EMPLOYEE_WRITABLE_FIELDS)) + "）")


def _employee_roles(cfg, employee_id):
    """员工在各工位的引用：(主员工工位列表, 替补引用工位列表)。"""
    primary, fallback = [], []
    for role, rv in (cfg.get("roles") or {}).items():
        if not isinstance(rv, dict):
            continue
        if rv.get("employeeId") == employee_id:
            primary.append(role)
        if employee_id in (rv.get("fallback") or []):
            fallback.append(role)
    return primary, fallback


def _role_type_problem(role, employee):
    """员工类型与工位是否适配，不适配返回原因字符串，适配返回 None。"""
    emp_type = (employee or {}).get("type")
    if role in ("executor", "reviewer"):
        try:
            caps = make_adapter(employee).capabilities()
        except ValueError as exc:
            return str(exc)
        if role == "executor" and not caps.get("can_execute"):
            return (f"{emp_type} 型员工不具备本地执行能力，不能担任 "
                    "executor（只许 CLI 型）")
        if role == "reviewer" and not caps.get("can_review"):
            return (f"{emp_type} 型员工无法读取本地文件，不能担任 "
                    "reviewer（只许 CLI 型）")
    return None


# ---------- v3.5 切片1：执行者替补 ----------
# 执行者由监工在运行中派活（命令写进监工提示词），平台不直接调用，
# 此前 executor 固定取 roles.executor.employeeId、fallback 队列未用：
# 执行者登录过期/额度耗尽时监工只能报 FAIL 或自己顶替。v3.5 起
# run_task 按候选队列自动换执行者重跑监工 attempt；故障证据只认
# executor/dispatch-*.json 与 report-*.json 入账后的事件（见
# _executor_fault_from_events），验收 FAIL 本身绝不触发换人。

def _executor_candidate_ids(cfg):
    """执行者候选队列：[roles.executor.employeeId] + fallback，去重保序。"""
    role = ((cfg or {}).get("roles") or {}).get("executor") or {}
    ids = []
    for cid in [role.get("employeeId")] + list(role.get("fallback") or []):
        if cid and cid not in ids:
            ids.append(cid)
    return ids


def _executor_qualification_problem(cfg, employee_id):
    """执行者候选是否合格上岗，不合格返回原因字符串，合格返回 None。

    合格 = 员工存在、enabled 不是 False、CLI 型且具备 can_execute
    （经 _role_type_problem / make_adapter capabilities 校验，
    API/manual/未知类型一律不合格），且配了派活 command（监工要
    照命令派活，空命令等于没法派）。
    """
    emp = get_employee(cfg, employee_id)
    if emp is None:
        return f"员工 {employee_id} 不存在"
    if emp.get("enabled") is False:
        return f"员工 {employee_id} 已停用（enabled=false），停用员工不上岗"
    problem = _role_type_problem("executor", emp)
    if problem:
        return problem
    if not str(emp.get("command") or "").strip():
        return f"CLI 员工 {employee_id} 未配置 command，监工无从派活"
    return None


def _next_qualified_executor(cfg, candidate_ids, start_index=0, log=None):
    """从 start_index 起找首个合格执行者，返回 (index, employee)。

    不合格候选（不存在/停用/API/manual 等）逐个 log 跳过；队列
    耗尽返回 (None, None)，调用方转 BLOCKED，不循环重试。
    """
    for idx in range(start_index, len(candidate_ids)):
        cid = candidate_ids[idx]
        problem = _executor_qualification_problem(cfg, cid)
        if problem:
            if log:
                log(f"[executor] 跳过不合格执行者候选 {cid}: {problem}")
            continue
        return idx, get_employee(cfg, cid)
    return None, None


def _executor_independence_warning(cfg, executor_id, supervisor_id=None):
    """新执行者与监工/Reviewer 同人兼岗时返回警告文案，否则 None。

    与 swap_role 的 warnings 同口径（不拒绝、只明示）：监工取本次
    实际在跑的员工（可能是替补），Reviewer 取工位主员工。
    """
    roles = (cfg or {}).get("roles") or {}
    sup_id = supervisor_id or (roles.get("supervisor") or {}).get("employeeId")
    rev_id = (roles.get("reviewer") or {}).get("employeeId")
    others = []
    if executor_id and executor_id == sup_id:
        others.append("supervisor")
    if executor_id and executor_id == rev_id:
        others.append("reviewer")
    if not others:
        return None
    return (f"员工 {executor_id} 同时担任 executor 与 "
            f"{'、'.join(others)}（兼岗）：额度/登录问题会同时影响"
            "这些工位，且派活与执行/审查同人时独立性打折")


def _executor_fault_from_events(events, attempt_id, timed_out=False):
    """从本 attempt 入账的 executor 事件判定执行者员工故障。

    返回 {kind, reason, summary} 或 None。只认两类明确证据
    （external_unavailable 类）：
    (a) executor_reported status=failed 且 summary 命中
        is_auth_quota_error（登录/额度/会员类）；
    (b) 有 executor_dispatched、无 executor_reported 且监工
        attempt timedOut（执行者疑似挂死，监工等到超时）。
    验收 FAIL、report failed 但 summary 是产物质量问题等一律
    返回 None，不换执行者。
    """
    dispatched = []
    reported = []
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        data = ev.get("data") or {}
        ev_att = data.get("attemptId") or ev.get("attempt_id")
        if str(ev_att) != str(attempt_id):
            continue
        if ev.get("type") == "executor_dispatched":
            dispatched.append(data)
        elif ev.get("type") == "executor_reported":
            reported.append(data)
    for data in reported:
        summary = str(data.get("summary") or "")
        if data.get("status") == "failed" and is_auth_quota_error(summary):
            return {
                "kind": "auth_quota",
                "reason": "执行者疑似登录/额度问题",
                "summary": summary.strip()[:500],
            }
    if timed_out and dispatched and not reported:
        return {
            "kind": "timeout_no_report",
            "reason": "执行者派活后无报告且监工超时（疑似挂死）",
            "summary": "",
        }
    return None


def _audit_payload(action, detail):
    return {"action": action, "detail": detail}


def _maybe_audit(info, config_path):
    if config_path:
        info["auditEntry"] = append_config_audit(
            config_path, info["audit"]["action"], info["audit"]["detail"])
    return info


def add_employee(cfg, employee, config_path=None):
    """新增员工：ID 唯一+结构校验，默认 enabled=True、ready=untested。

    只接受白名单字段（+id）；env 写入即迁移为 envNames。成功返回
    {employee, warnings, audit}，cfg 原地追加（落盘归调用方）。
    """
    if not isinstance(employee, dict):
        raise ValueError("员工配置必须是对象")
    _check_writable_fields(employee, allow_id=True)
    emp_id = employee.get("id")
    if not isinstance(emp_id, str) or not emp_id.strip():
        raise ValueError("新增员工必须提供 id")
    emp_id = emp_id.strip()
    if get_employee(cfg, emp_id) is not None:
        raise ValueError(f"员工 id 已存在: {emp_id}（id 必须唯一）")
    warnings = []
    emp = {"id": emp_id, "name": emp_id, "type": "cli", "enabled": True,
           "command": "", "stdinFile": "", "model": "", "effort": "",
           "healthCheck": "", "expiryDate": "", "notes": "",
           "envNames": [], "timeouts": {}, "account": "",
           "ready": {"status": "untested", "level": 0,
                     "checkedAt": "", "detail": ""}}
    for key, value in employee.items():
        if key not in ("id", "env", "envNames"):
            emp[key] = copy.deepcopy(value)
    names = _normalize_env_write(employee, warnings)
    if names is not None:
        emp["envNames"] = names
    problems = validate_employee(emp)
    if problems:
        raise ValueError("员工配置不合法: " + "；".join(problems))
    cfg.setdefault("employees", []).append(emp)
    info = {"employee": copy.deepcopy(emp), "warnings": warnings,
            "audit": _audit_payload("add_employee", {
                "employeeId": emp_id, "type": emp.get("type"),
                "name": emp.get("name"), "envNames": emp["envNames"]})}
    return _maybe_audit(info, config_path)


def update_employee(cfg, employee_id, patch, config_path=None):
    """更新员工：id 不可改，只许白名单字段，env 写入迁移为 envNames。

    在岗员工改成停用/改成与工位不适配的类型会被拒绝（先换人）。
    任一字段校验失败整单拒绝，cfg 不留半改状态。
    """
    emp = get_employee(cfg, employee_id)
    if emp is None:
        raise ValueError(f"未知员工: {employee_id}")
    if not isinstance(patch, dict) or not patch:
        raise ValueError("patch 必须是非空对象")
    if "id" in patch and patch["id"] != employee_id:
        raise ValueError(
            f"员工 id 不可修改（{employee_id} -> {patch['id']!r}）；"
            "要换 id 请新建员工再删旧的")
    _check_writable_fields({k: v for k, v in patch.items() if k != "id"})
    warnings = []
    candidate = copy.deepcopy(emp)
    for key, value in patch.items():
        if key not in ("id", "env", "envNames"):
            candidate[key] = copy.deepcopy(value)
    names = _normalize_env_write(patch, warnings)
    if names is not None:
        if candidate.get("env"):
            warnings.append(
                "旧 env 残留条目已随本次保存删除（只保留 envNames "
                "变量名）；如仍需这些变量，请把值设到系统环境变量")
        candidate["envNames"] = names
        candidate.pop("env", None)
        _prune_env_migration_pending(candidate)
    elif "env" in candidate:
        # 本次没碰 env 也顺带迁移旧形式：新写入只存变量名列表。
        # 例外：v3.3.1 迁移保留的非法名非密钥条目表示不了，
        # 原样保留（带 invalidName 标记），不挡无关字段的更新。
        entries = _legacy_env_entries(candidate) or []
        if entries and all(
                not ENV_NAME_RE.match(name)
                and not _env_entry_suspected_secret(name, value)
                for name, value in entries):
            warnings.append(
                "旧 env 含不合法变量名条目（"
                + "、".join(name for name, _ in entries)
                + "），暂保留原样；请改名后在员工设置里重设变量名，"
                "值放系统环境变量")
        else:
            migrated = _normalize_env_write(
                {"env": candidate.get("env"),
                 "envNames": candidate.get("envNames") or []}, warnings)
            candidate["envNames"] = migrated or []
            candidate.pop("env", None)
            _prune_env_migration_pending(candidate)
    problems = validate_employee(candidate)
    if problems:
        raise ValueError("员工配置不合法: " + "；".join(problems))
    primary_roles, _ = _employee_roles(cfg, employee_id)
    if primary_roles and candidate.get("enabled") is False:
        raise ValueError(
            f"员工 {employee_id} 正在 {'、'.join(primary_roles)} 工位"
            "上岗，不能直接停用；请先换人再停用")
    for role in primary_roles:
        problem = _role_type_problem(role, candidate)
        if problem:
            raise ValueError(
                f"员工 {employee_id} 正在 {role} 工位上岗，改后不适配: "
                + problem)
    changed = sorted(k for k in patch if k != "id")
    emp.clear()
    emp.update(candidate)
    info = {"employee": copy.deepcopy(emp), "changed": changed,
            "warnings": warnings,
            "audit": _audit_payload("update_employee", {
                "employeeId": employee_id, "changed": changed,
                "envNames": emp.get("envNames") or []})}
    return _maybe_audit(info, config_path)


def enable_employee(cfg, employee_id, config_path=None):
    emp = get_employee(cfg, employee_id)
    if emp is None:
        raise ValueError(f"未知员工: {employee_id}")
    emp["enabled"] = True
    info = {"employee": copy.deepcopy(emp), "warnings": [],
            "audit": _audit_payload("enable_employee",
                                    {"employeeId": employee_id})}
    return _maybe_audit(info, config_path)


def disable_employee(cfg, employee_id, config_path=None):
    """停用员工：停用不上岗（swap_role 拒绝选停用员工）。

    正在任一工位上岗的员工不能直接停用，先换人——避免工位指向
    停用员工的悬空状态。
    """
    emp = get_employee(cfg, employee_id)
    if emp is None:
        raise ValueError(f"未知员工: {employee_id}")
    primary_roles, _ = _employee_roles(cfg, employee_id)
    if primary_roles:
        raise ValueError(
            f"员工 {employee_id} 正在 {'、'.join(primary_roles)} 工位"
            "上岗，不能直接停用；请先换人再停用")
    emp["enabled"] = False
    info = {"employee": copy.deepcopy(emp), "warnings": [],
            "audit": _audit_payload("disable_employee",
                                    {"employeeId": employee_id})}
    return _maybe_audit(info, config_path)


def delete_employee(cfg, employee_id, config_path=None):
    """删除员工配置：在岗/被替补队列引用一律拒绝并指出引用处。

    只删 config 里的员工条目，历史任务/审计/记忆一概不动。
    """
    emp = get_employee(cfg, employee_id)
    if emp is None:
        raise ValueError(f"未知员工: {employee_id}")
    primary_roles, fallback_roles = _employee_roles(cfg, employee_id)
    if primary_roles:
        raise ValueError(
            f"员工 {employee_id} 正在 {'、'.join(primary_roles)} 工位"
            "上岗，不能删除；请先换人")
    if fallback_roles:
        raise ValueError(
            f"员工 {employee_id} 被 {'、'.join(fallback_roles)} 工位"
            "的替补队列引用，不能删除；请先从替补队列移除")
    cfg["employees"] = [e for e in cfg.get("employees") or []
                        if e.get("id") != employee_id]
    info = {"deleted": {"id": employee_id, "name": emp.get("name"),
                        "type": emp.get("type")},
            "warnings": ["只删除了配置条目，历史任务与审计记录保留"],
            "audit": _audit_payload("delete_employee",
                                    {"employeeId": employee_id})}
    return _maybe_audit(info, config_path)


def update_fallback_queue(cfg, role, queue, config_path=None):
    """整体替换某工位替补队列：员工须存在、类型适配、不重复、
    不含当前主员工。停用员工可进替补（启用后才能真正上岗），
    以 warnings 明示。"""
    roles = cfg.get("roles") or {}
    if role not in roles:
        raise ValueError(
            f"未知工位: {role}（可选 planner/supervisor/executor/reviewer）")
    if not isinstance(queue, (list, tuple)):
        raise ValueError("替补队列必须是员工 id 列表")
    queue = [str(x) for x in queue]
    if len(set(queue)) != len(queue):
        dup = sorted({x for x in queue if queue.count(x) > 1})
        raise ValueError("替补队列有重复员工: " + "、".join(dup))
    primary = (roles.get(role) or {}).get("employeeId")
    warnings = []
    for emp_id in queue:
        emp = get_employee(cfg, emp_id)
        if emp is None:
            raise ValueError(f"替补队列含未知员工: {emp_id}")
        if emp_id == primary:
            raise ValueError(
                f"替补队列不能包含当前主员工 {emp_id}（{role} 工位）")
        problem = _role_type_problem(role, emp)
        if problem:
            raise ValueError(f"员工 {emp_id} 不适配 {role} 工位: {problem}")
        if emp.get("enabled") is False:
            warnings.append(
                f"员工 {emp_id} 已停用，进替补队列后需先启用才能上岗")
    roles[role]["fallback"] = list(queue)
    info = {"role": role, "fallback": list(queue), "warnings": warnings,
            "audit": _audit_payload("update_fallback_queue", {
                "role": role, "fallback": list(queue)})}
    return _maybe_audit(info, config_path)


# ---------- 配置审计 / 备份 / 恢复 ----------

def config_audit_path(config_path=None):
    p = Path(config_path) if config_path else default_config_path()
    return p.parent / "config-audit.jsonl"


def _sanitize_audit_detail(value):
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            # suspectedSecret 是布尔分类标记（不含值），豁免脱敏丢弃
            if key != "suspectedSecret" and re.search(
                    r"(secret|token|password|passwd|credential)",
                    str(key), re.IGNORECASE):
                continue
            if key == "account":
                out[key] = mask_account(item)
            else:
                out[key] = _sanitize_audit_detail(item)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_audit_detail(v) for v in value]
    if isinstance(value, str) and _looks_like_secret(value):
        return "***"
    return value


def append_config_audit(config_path, action, detail=None):
    """往 config-audit.jsonl 追加一条审计（detail 先脱敏）。"""
    path = config_audit_path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"ts": _now_iso(), "action": str(action),
             "detail": _sanitize_audit_detail(detail or {})}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    return entry


def read_config_audit(config_path=None, limit=100):
    path = config_audit_path(config_path)
    try:
        lines = path.read_text(encoding="utf-8",
                               errors="replace").splitlines()
    except OSError:
        return []
    entries = []
    for line in lines[-limit:] if limit else lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def config_backup_dir(config_path=None):
    p = Path(config_path) if config_path else default_config_path()
    return p.parent / "config-backups"


def _backup_config_file(config_path, keep=CONFIG_BACKUP_KEEP):
    """把当前 config 文件备份成时间戳副本并修剪到最近 keep 份。

    返回备份 Path；config 不存在返回 None。备份内容与最新一份
    完全相同时复用它，不产生新文件。
    """
    p = Path(config_path)
    if not p.is_file():
        return None
    content = p.read_text(encoding="utf-8")
    backup_dir = config_backup_dir(p)
    backup_dir.mkdir(parents=True, exist_ok=True)
    existing = sorted(backup_dir.glob("config-*.json"))
    if existing:
        try:
            if existing[-1].read_text(encoding="utf-8") == content:
                return existing[-1]
        except OSError:
            pass
    stamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
    dest = backup_dir / f"config-{stamp}-{uuid.uuid4().hex[:6]}.json"
    atomic_write_text(dest, content)
    existing = sorted(backup_dir.glob("config-*.json"))
    for old in existing[:-keep] if keep and len(existing) > keep else []:
        try:
            old.unlink()
        except OSError:
            pass
    return dest


def list_config_backups(config_path=None):
    """备份列表（新到旧）：[{name, path, sizeBytes, modifiedAt}]。"""
    backup_dir = config_backup_dir(config_path)
    if not backup_dir.is_dir():
        return []
    out = []
    for path in sorted(backup_dir.glob("config-*.json"), reverse=True):
        try:
            stat = path.stat()
        except OSError:
            continue
        out.append({
            "name": path.name, "path": str(path),
            "sizeBytes": stat.st_size,
            "modifiedAt": datetime.fromtimestamp(
                stat.st_mtime, timezone.utc).isoformat().replace(
                    "+00:00", "Z"),
        })
    return out


def restore_config_backup(config_path=None, backup=None):
    """一键恢复上一版（或指定备份）配置。

    恢复本身事务化：先迁移备份里的员工旧 env 实际值（值不回活
    配置、留待迁移标记，v3.3.1），再完整校验，再备份当前版
    （恢复可撤销），原子写回，最后写审计。backup 只接受备份目录
    内的文件名或 list_config_backups 返回的路径，防路径穿越。
    返回 {ok, cfg, restoredFrom, previousBackup, envMigration}。
    """
    p = Path(config_path) if config_path else default_config_path()
    backup_dir = config_backup_dir(p)
    if backup:
        candidate = Path(str(backup))
        if candidate.parent == Path("."):
            candidate = backup_dir / candidate.name
        try:
            resolved = candidate.resolve()
            resolved.relative_to(backup_dir.resolve())
        except (OSError, ValueError):
            raise ValueError("只能恢复 config-backups 目录内的备份")
        if not resolved.is_file():
            raise ValueError(f"备份不存在: {backup}")
        source = resolved
    else:
        backups = list_config_backups(p)
        if not backups:
            raise ValueError("没有可恢复的配置备份")
        source = Path(backups[0]["path"])
    data = json.loads(source.read_text(encoding="utf-8"))
    migration = _migrate_legacy_env_inplace(data) \
        if isinstance(data, dict) else {"migrated": [], "pending": []}
    cfg = validate_config_dict(data)
    previous_backup = _backup_config_file(p)
    save_config(cfg, p, backup=False)
    append_config_audit(p, "restore_config_backup", {
        "restoredFrom": source.name,
        "previousBackup": previous_backup.name if previous_backup else None,
        "envMigrated": migration.get("migrated") or [],
        "envMigrationPending": migration.get("pending") or []})
    return {"ok": True, "cfg": cfg, "restoredFrom": str(source),
            "previousBackup": (str(previous_backup)
                               if previous_backup else None),
            "envMigration": migration}


# ---------- v3.3.1: 员工旧 env 实际值迁移 ----------
#
# 背景（GPT v3.3 审查 P2）：v3.1 只保证新写入只存变量名，存量旧
# env 字典的实际值仍留在 config 并被注入子进程，「只存变量名」
# 对存量不成立。本段在配置加载（load_config）/导入/恢复时迁移：
#
# - 非密钥值：变量名进 envNames，值从活配置删除。取舍明说：
#   envNames 语义是运行时从系统环境变量按名取值，值本身不保留，
#   所以迁移后、用户把值设进系统环境变量之前，该变量不会注入
#   子进程（行为变化）。为此留 envMigrationPending 标记+审计+
#   报告警告提示用户补设，不静默丢；原值只留在迁移前自动备份里。
# - 疑似密钥（变量名分段含 KEY/TOKEN/SECRET/PASSWORD 等，或值
#   形似密钥）：同样不写入新配置、不再注入子进程，标记
#   suspectedSecret 待用户手动迁到系统环境变量。选「删值+标记+
#   备份兜底」而非「保留旧 env」或「阻断加载」：保留则密钥继续
#   落盘+注入且整表校验会挡住一切保存；阻断则平台不可用。备份
#   是唯一含原值的地方（迁移前自动备份，保留最近
#   CONFIG_BACKUP_KEEP 份），用户从备份取回值设进系统环境变量后
#   应删除该备份——报告/警告里明示。数据不丢，但有备份轮转淘汰
#   的时限风险，须尽快手动迁移。
# - 变量名不合法（envNames 只许 ^[A-Z_][A-Z0-9_]*$）的非密钥
#   条目无法表示为 envNames：原样保留在 env 并标记 invalidName，
#   等用户改名后经员工接口重设；疑似密钥的非法名条目仍删值。
# - 标记清除：下次加载时该变量已在平台进程环境里（用户已设系统
#   环境变量并重启），自动清标记并审计；用户在员工表单里删掉
#   对应 envNames 也清标记（update_employee）。重复加载无变化时
#   零写盘、零备份、零审计（幂等）。
# - 审计 config-audit.jsonl 只记员工 id+变量名+疑似标记，不记值。

_LAST_ENV_MIGRATION_REPORT = {"changed": False, "migrated": [],
                              "pending": [], "cleared": [],
                              "warnings": []}


def last_env_migration_report():
    """最近一次 load_config 旧 env 迁移报告（不含任何值）。"""
    return copy.deepcopy(_LAST_ENV_MIGRATION_REPORT)


def _env_name_suspected_secret(name):
    segments = str(name or "").upper().split("_")
    return any(seg in _SECRET_ENV_SEGMENTS for seg in segments)


def _env_entry_suspected_secret(name, value):
    if _env_name_suspected_secret(name):
        return True
    return value not in (None, "") and _looks_like_secret(value)


def _legacy_env_entries(employee):
    """旧 env 条目 [(name, value)]，value=None 表示只有名字。

    覆盖 dict / "K=V" 行列表 / 多行文本三种旧形式；非字符串标量
    值转字符串，非标量值按有值处理（迁移时只留名）。解析不了的
    env 形态返回 None（调用方跳过该员工，不乱动）。
    """
    raw = (employee or {}).get("env")
    if raw is None:
        return []
    if isinstance(raw, dict):
        return [(str(k), None if v is None else str(v))
                for k, v in raw.items()]
    if isinstance(raw, (list, tuple)):
        entries = []
        for item in raw:
            text = str(item).strip()
            if not text or text.startswith("#"):
                continue
            if "=" in text:
                key, _, value = text.partition("=")
                entries.append((key.strip(), value.strip()))
            else:
                entries.append((text, None))
        return entries
    if isinstance(raw, str):
        return list(parse_env_lines(raw).items())
    return None


def scan_legacy_env(cfg):
    """待迁移清单：员工 id+变量名+分类，不含值。"""
    out = []
    for emp in (cfg or {}).get("employees") or []:
        if not isinstance(emp, dict) or "env" not in emp:
            continue
        entries = _legacy_env_entries(emp)
        if entries is None:
            out.append({"employeeId": emp.get("id"), "name": None,
                        "suspectedSecret": False, "hasValue": True,
                        "validName": False, "unparseable": True})
            continue
        for name, value in entries:
            out.append({
                "employeeId": emp.get("id"), "name": name,
                "suspectedSecret": _env_entry_suspected_secret(
                    name, value),
                "hasValue": value not in (None, ""),
                "validName": bool(ENV_NAME_RE.match(name)),
            })
    return out


def pending_env_migrations(cfg):
    """待手动迁移清单（员工 id+变量名，不含值）。

    来源：员工 envMigrationPending 标记（已迁移删值、等用户把值
    设进系统环境变量）+ 尚未迁移的旧 env 条目（迁移写盘失败或
    未经 load 的配置），去重合并。
    """
    out = []
    seen = set()
    for emp in (cfg or {}).get("employees") or []:
        if not isinstance(emp, dict):
            continue
        for entry in emp.get("envMigrationPending") or []:
            if not isinstance(entry, dict) \
                    or not isinstance(entry.get("name"), str):
                continue
            item = {"employeeId": emp.get("id"),
                    "name": entry["name"],
                    "suspectedSecret": bool(
                        entry.get("suspectedSecret"))}
            if entry.get("invalidName"):
                item["invalidName"] = True
            key = (item["employeeId"], item["name"])
            if key not in seen:
                seen.add(key)
                out.append(item)
    for item in scan_legacy_env(cfg):
        if item.get("unparseable"):
            out.append({"employeeId": item["employeeId"], "name": None,
                        "suspectedSecret": False, "unparseable": True})
            continue
        if not item.get("hasValue") or not item.get("name"):
            continue
        key = (item["employeeId"], item["name"])
        if key in seen:
            continue
        seen.add(key)
        entry = {"employeeId": item["employeeId"],
                 "name": item["name"],
                 "suspectedSecret": item["suspectedSecret"]}
        if not item["validName"]:
            entry["invalidName"] = True
        out.append(entry)
    return out


def _normalize_pending_markers(employee):
    """envMigrationPending 规整成 {name: marker}（丢畸形/重复）。"""
    markers = {}
    for entry in employee.get("envMigrationPending") or []:
        if not isinstance(entry, dict) \
                or not isinstance(entry.get("name"), str) \
                or not entry["name"]:
            continue
        marker = {"name": entry["name"],
                  "suspectedSecret": bool(entry.get("suspectedSecret"))}
        if entry.get("invalidName"):
            marker["invalidName"] = True
        if marker["name"] in markers:
            markers[marker["name"]]["suspectedSecret"] = bool(
                markers[marker["name"]]["suspectedSecret"]
                or marker["suspectedSecret"])
            if marker.get("invalidName"):
                markers[marker["name"]]["invalidName"] = True
        else:
            markers[marker["name"]] = marker
    return markers


def _migrate_legacy_env_inplace(cfg):
    """原地迁移 cfg 里员工旧 env 实际值，返回报告（不含值）。

    纯变换、不落盘：load 的事务化落盘在 _apply_legacy_env_migration，
    import/restore/export 直接用本函数。envNames 形态畸形或 env
    形态解析不了的员工跳过并记入 skipped，不乱动其配置。
    """
    report = {"changed": False, "migrated": [], "cleared": [],
              "retainedInvalid": [], "skipped": [], "pending": [],
              "warnings": []}
    if not isinstance(cfg, dict):
        return report
    for emp in cfg.get("employees") or []:
        if not isinstance(emp, dict):
            continue
        before = copy.deepcopy(emp)
        markers = _normalize_pending_markers(emp)
        # 用户已把值设进系统环境变量（平台进程环境可见）：清标记
        for name in list(markers):
            if not markers[name].get("invalidName") \
                    and name in os.environ:
                del markers[name]
                report["cleared"].append(
                    {"employeeId": emp.get("id"), "name": name})
        entries = _legacy_env_entries(emp) if "env" in emp else []
        env_names = emp.get("envNames")
        names_ok = env_names is None or (
            isinstance(env_names, (list, tuple))
            and all(isinstance(n, str) and ENV_NAME_RE.match(n)
                    for n in env_names))
        if entries is None or not names_ok:
            if "env" in emp:
                report["skipped"].append(emp.get("id"))
            # 跳过迁移的员工只保留规整后的标记，其余原样
            if markers:
                emp["envMigrationPending"] = list(markers.values())
            else:
                emp.pop("envMigrationPending", None)
            if emp != before:
                report["changed"] = True
            continue
        names = list(dict.fromkeys(env_names or []))
        retained = {}
        for name, value in entries:
            has_value = value not in (None, "")
            suspected = _env_entry_suspected_secret(name, value)
            valid = bool(ENV_NAME_RE.match(name))
            if valid:
                if name not in names:
                    names.append(name)
                if has_value:
                    marker = markers.setdefault(
                        name, {"name": name,
                               "suspectedSecret": suspected})
                    marker["suspectedSecret"] = bool(
                        marker["suspectedSecret"] or suspected)
                report["migrated"].append({
                    "employeeId": emp.get("id"), "name": name,
                    "suspectedSecret": suspected})
            elif suspected and has_value:
                # 非法名+疑似密钥：值照样删，不留在配置里
                markers[name] = {"name": name,
                                 "suspectedSecret": True,
                                 "invalidName": True}
                report["migrated"].append({
                    "employeeId": emp.get("id"), "name": name,
                    "suspectedSecret": True, "invalidName": True})
            elif has_value:
                # 非法名+非密钥：envNames 表示不了，原样保留待改名
                retained[name] = value
                markers[name] = {"name": name,
                                 "suspectedSecret": False,
                                 "invalidName": True}
                report["retainedInvalid"].append({
                    "employeeId": emp.get("id"), "name": name})
            else:
                markers[name] = {"name": name,
                                 "suspectedSecret": suspected,
                                 "invalidName": True}
                report["migrated"].append({
                    "employeeId": emp.get("id"), "name": name,
                    "suspectedSecret": suspected,
                    "invalidName": True})
        if entries or "env" in emp:
            emp["envNames"] = names
            if retained:
                emp["env"] = retained
            else:
                emp.pop("env", None)
        if markers:
            emp["envMigrationPending"] = list(markers.values())
        else:
            emp.pop("envMigrationPending", None)
        if emp != before:
            report["changed"] = True
    report["pending"] = pending_env_migrations(cfg)
    for emp_id in report["skipped"]:
        report["warnings"].append(
            f"员工 {emp_id} 的旧 env/envNames 形态异常，未能自动"
            "迁移，原样保留；请手工检查 config.json 该员工的 env "
            "字段，把值改设到系统环境变量、配置里只留变量名")
    for item in report["pending"]:
        if item.get("unparseable"):
            continue  # 已在 skipped 警告里说明
        if item.get("invalidName"):
            report["warnings"].append(
                f"员工 {item['employeeId']} 的旧 env 变量名 "
                f"{item['name']} 不合法（只许大写字母/数字/下划线），"
                "未能迁为 envNames；请改名后在员工设置里重设变量名，"
                "值放系统环境变量")
        elif item["suspectedSecret"]:
            report["warnings"].append(
                f"员工 {item['employeeId']} 的旧 env 变量 "
                f"{item['name']} 疑似密钥，值已从配置删除且不再注入"
                "子进程；请尽快把值设到系统环境变量（原值只在迁移前"
                "自动备份里，设好后删除该备份），再重启平台")
        else:
            report["warnings"].append(
                f"员工 {item['employeeId']} 的旧 env 变量 "
                f"{item['name']} 已迁为变量名，值不再保留在配置里；"
                "请把值设到系统环境变量再重启平台，否则该变量不会"
                "注入子进程（原值只在迁移前自动备份里）")
    return report


def _apply_legacy_env_migration(cfg, config_path):
    """load_config 的迁移落盘：候选副本变换→备份→原子写→审计。

    无变化零写盘（幂等）；写盘失败返回原配置并在报告记 error
    （不挡加载，pending 清单仍可查）；审计失败不回滚已迁移配置
    （回滚会把值写回），报告记 auditError。
    """
    global _LAST_ENV_MIGRATION_REPORT
    candidate = copy.deepcopy(cfg)
    report = _migrate_legacy_env_inplace(candidate)
    if not report["changed"]:
        _LAST_ENV_MIGRATION_REPORT = report
        return cfg
    p = Path(config_path)
    try:
        backup = _backup_config_file(p)
        save_config(candidate, p, backup=False)
    except Exception as exc:  # noqa: BLE001 - 加载不因迁移失败而砖
        report["error"] = f"旧 env 迁移写盘失败，配置保持原样：{exc}"
        report["pending"] = pending_env_migrations(cfg)
        _LAST_ENV_MIGRATION_REPORT = report
        return cfg
    report["backup"] = backup.name if backup else None
    try:
        append_config_audit(p, "migrate_legacy_env", {
            "migrated": report["migrated"],
            "cleared": report["cleared"],
            "retainedInvalid": report["retainedInvalid"],
            "pending": report["pending"],
            "backup": report["backup"]})
    except Exception as exc:  # noqa: BLE001
        report["auditError"] = f"迁移审计写入失败：{exc}"
    _LAST_ENV_MIGRATION_REPORT = report
    return candidate


def _prune_env_migration_pending(employee):
    """员工 envNames 被显式改写后，清掉已不在 envNames 的待迁移
    标记（用户主动放弃该变量）；非法名标记与 envNames 无关，保留。"""
    markers = _normalize_pending_markers(employee)
    if not markers:
        employee.pop("envMigrationPending", None)
        return
    names = set(employee.get("envNames") or [])
    kept = [m for name, m in markers.items()
            if m.get("invalidName") or name in names]
    if kept:
        employee["envMigrationPending"] = kept
    else:
        employee.pop("envMigrationPending", None)


# ---------- 登录/额度状态辅助 ----------

def mask_account(account):
    """账号脱敏：邮箱留首字母+域名，手机号留前3后4，其它留首尾。"""
    text = str(account or "").strip()
    if not text:
        return ""
    if "@" in text:
        local, _, domain = text.partition("@")
        head = local[:1] if local else ""
        return f"{head}***@{domain}" if domain else f"{head}***"
    digits = re.sub(r"\D", "", text)
    if len(digits) >= 11 and re.fullmatch(r"[+\d][\d\s-]*", text):
        return f"{digits[:3]}****{digits[-4:]}"
    if len(text) <= 4:
        return "***"
    return f"{text[:2]}***{text[-2:]}"


_QUOTA_TEXT_RE = re.compile(
    r"(quota|rate[ -]?limit|\b429\b|too\s+many\s+requests|insufficient|"
    r"额度|余额不足|用量上限|限流)", re.IGNORECASE)
_LOGIN_TEXT_RE = re.compile(
    r"(login|sign[ -]?in|unauthori[sz]ed|forbidden|\b401\b|\b403\b|"
    r"auth|expired|登录|授权|未登录|会话过期)", re.IGNORECASE)


def classify_employee_state(cfg, employee, health=None, readiness=None,
                            quota=None):
    """归类员工登录/额度状态并给替补建议。

    employee 可传 dict 或 id。health/readiness/quota 为已有探活结果
    （health_all / employee_readiness / 额度文本或 {remainingFraction}），
    不传则只按配置静态判断（停用/到期/缺 Key），状态多为 unknown，
    不主动探活、不耗额度。返回 {id, state, detail, accountMasked,
    primaryRoles, suggestions, fallbackSuggestion}；state 取值：
    disabled/expired/quota_exhausted/login_expired/missing_api_key/
    not_installed/unhealthy/ready/unknown。
    """
    emp = get_employee(cfg, employee) if isinstance(employee, str) \
        else employee
    if not isinstance(emp, dict):
        raise ValueError(f"未知员工: {employee!r}")
    emp_id = emp.get("id")
    emp_type = emp.get("type")
    primary_roles, _ = _employee_roles(cfg, emp_id)
    health = health or {}
    readiness = readiness or {}
    health_detail = str(health.get("detail") or "")
    quota_text = ""
    quota_fraction = None
    if isinstance(quota, dict):
        quota_fraction = quota.get("remainingFraction")
        quota_text = str(quota.get("error") or quota.get("detail") or "")
    elif quota is not None:
        quota_text = str(quota)
    combined = f"{health_detail} {quota_text}"

    state, detail = "unknown", "未做健康检查，状态未知"
    if emp.get("enabled") is False:
        state, detail = "disabled", "已停用（enabled=false），不上岗"
    elif emp.get("expiryDate") and str(emp["expiryDate"]) < \
            datetime.now().strftime("%Y-%m-%d"):
        state = "expired"
        detail = f"会员/授权已于 {emp['expiryDate']} 到期"
    elif (quota_fraction is not None and quota_fraction <= 0) \
            or _QUOTA_TEXT_RE.search(combined):
        state = "quota_exhausted"
        detail = health_detail or quota_text or "额度已耗尽"
    elif _LOGIN_TEXT_RE.search(combined) and health.get("ok") is False:
        state = "login_expired"
        detail = health_detail or "登录状态失效，请重新登录该 CLI"
    elif emp_type == "api":
        key_env = emp.get("apiKeyEnv") or "AGENT_LOOP_API_KEY"
        if not os.environ.get(key_env):
            state = "missing_api_key"
            detail = f"环境变量 {key_env} 未设置（只报有无，不读值）"
        elif health.get("ok"):
            state, detail = "ready", health_detail or "API Key 已设置"
    elif readiness.get("stage") == "not_installed" \
            or readiness.get("installed") is False:
        state = "not_installed"
        detail = readiness.get("detail") or "命令未安装或不在 PATH 中"
    elif health.get("ok") is False:
        state = "unhealthy"
        detail = health_detail or "健康检查未通过"
    elif health.get("ok") or readiness.get("loggedIn"):
        state = "ready"
        detail = health_detail or readiness.get("detail") or "健康检查通过"
    elif emp_type == "manual":
        state, detail = "ready", "外部/人工员工，无需登录检查"

    suggestions = []
    if state not in ("ready", "unknown"):
        for role in primary_roles:
            pick = None
            queue = (cfg.get("roles") or {}).get(role, {}).get(
                "fallback") or []
            # 队列外候选按类型适配度排：执行/审查/监工优先 CLI，
            # 其次 API，Manual 最后（规划工位反之 Manual 优先）
            type_rank = ({"manual": 0, "api": 1, "cli": 2}
                         if role == "planner" else
                         {"cli": 0, "api": 1, "manual": 2})
            others = sorted(
                (e for e in cfg.get("employees") or []
                 if isinstance(e, dict)),
                key=lambda e: type_rank.get(e.get("type"), 3))
            for cand_id in list(queue) + [e.get("id") for e in others]:
                if not cand_id or cand_id == emp_id:
                    continue
                cand = get_employee(cfg, cand_id)
                if cand is None or cand.get("enabled") is False:
                    continue
                if _role_type_problem(role, cand):
                    continue
                pick = cand_id
                break
            suggestions.append({
                "role": role, "employeeId": pick,
                "detail": (f"建议把 {role} 工位换给 {pick}" if pick
                           else f"{role} 工位没有可用的替补员工")})
    return {
        "id": emp_id, "name": emp.get("name") or emp_id, "type": emp_type,
        "state": state, "detail": detail,
        "accountMasked": mask_account(emp.get("account")),
        "primaryRoles": primary_roles,
        "suggestions": suggestions,
        "fallbackSuggestion": suggestions[0] if suggestions else None,
    }


# ---------- 准入五层测试 ----------

_TEST_LEVEL_NAMES = {
    1: "结构校验", 2: "命令/凭证存在", 3: "headless 试跑",
    4: "文件能力", 5: "完整任务",
}
_TEST_STAGE_BY_LEVEL = {
    0: "untested", 1: "structure_ok", 2: "installed",
    3: "headless_ok", 4: "file_ok", 5: "full_task_ok",
}


def _parse_test_level(level):
    if isinstance(level, str):
        text = level.strip().upper().lstrip("L")
        if not text.isdigit():
            raise ValueError(f"未知准入层级: {level!r}（可选 1-5 或 L1-L5）")
        level = int(text)
    if level not in (1, 2, 3, 4, 5):
        raise ValueError(f"未知准入层级: {level!r}（可选 1-5 或 L1-L5）")
    return int(level)


def test_employee(employee, level=3, confirm_quota=False, timeout_ms=None):
    """员工准入五层测试，跑到 level 层为止，逐层返回结果。

    L1 结构校验（validate_employee）；L2 命令存在（CLI: shutil.which/
    路径；API: apiKeyEnv 是否设置，只报有无不读值；Manual 恒过）；
    L3 headless 试跑（隔离临时目录、短超时、经现有 spawn 方式，
    超时杀进程树；API 型只做不联网的健康检查，Manual 跳过）；
    L4 文件能力（CLI 在临时目录按指令写探针文件、平台读回校验；
    API/Manual 无本地文件能力，跳过不判失败）；
    L5 完整任务（多步指令+产物校验，会真实消耗额度，必须
    confirm_quota=True，否则该层拒绝执行并提示额度）。
    前置层失败则后续层标记跳过。停用员工可测（临时按启用跑，
    不改配置）。结果写回 employee["ready"] 并随返回值给出。
    注意 L3/L4 对真实 CLI 同样会消耗少量额度，UI 应明示。
    """
    if not isinstance(employee, dict):
        raise ValueError("员工配置必须是对象")
    level = _parse_test_level(level)
    emp = copy.deepcopy(employee)
    emp_type = emp.get("type")
    warnings = []
    if emp.get("enabled") is False:
        warnings.append("员工当前已停用，本次测试临时按启用运行，不改配置")
        emp["enabled"] = True
    timeouts = emp.get("timeouts") or {}
    default_timeouts = {3: 30000, 4: 60000, 5: 120000}
    levels = []
    refused = False
    failed_level = None

    def record(lv, ok, detail, duration_ms=0):
        levels.append({"level": f"L{lv}", "name": _TEST_LEVEL_NAMES[lv],
                       "ok": ok, "detail": detail,
                       "durationMs": int(duration_ms)})

    def run_timeout(lv):
        if timeout_ms:
            return int(timeout_ms)
        if lv == 3 and timeouts.get("healthMs"):
            return int(timeouts["healthMs"])
        return default_timeouts[lv]

    for lv in range(1, level + 1):
        if failed_level is not None:
            record(lv, None, f"前置层 L{failed_level} 未通过，本层跳过")
            continue
        started = time.time()
        if lv == 1:
            problems = validate_employee(emp)
            if problems:
                record(lv, False, "；".join(problems))
                failed_level = lv
            else:
                record(lv, True, "结构合法（必填/占位/env 变量名均通过）")
        elif lv == 2:
            if emp_type == "manual":
                record(lv, True, "人工/外部员工，无命令与凭证要求")
            elif emp_type == "api":
                key_env = emp.get("apiKeyEnv") or "AGENT_LOOP_API_KEY"
                has = bool(os.environ.get(key_env))
                record(lv, has,
                       f"环境变量 {key_env} {'已设置' if has else '未设置'}"
                       "（只报有无，未读取值）")
                if not has:
                    failed_level = lv
            elif emp_type == "cli":
                exe = _command_executable(emp.get("command"))
                if not exe or "{" in exe:
                    record(lv, False, "未配置可执行命令")
                    failed_level = lv
                else:
                    if "/" in exe or "\\" in exe:
                        expanded = os.path.expandvars(
                            os.path.expanduser(exe))
                        found = Path(expanded).exists() or bool(
                            shutil.which(expanded))
                    else:
                        found = bool(shutil.which(exe))
                    declared_env = _employee_declared_env(emp)
                    missing_env = [n for n in employee_env_names(emp)
                                   if n not in os.environ
                                   and n not in declared_env]
                    detail = (f"命令 {exe} "
                              f"{'存在' if found else '不存在（不在 PATH 中）'}")
                    if missing_env:
                        detail += ("；声明的环境变量未设置: "
                                   + "、".join(missing_env))
                        warnings.append(detail.split("；", 1)[1])
                    record(lv, found, detail)
                    if not found:
                        failed_level = lv
            else:
                record(lv, False, f"未知员工类型: {emp_type!r}")
                failed_level = lv
        elif lv == 5 and emp_type != "manual" and not confirm_quota:
            refused = True
            record(lv, False,
                   "L5 完整任务会真实调用员工并消耗额度，未确认"
                   "（confirm_quota=False），已拒绝执行；确认消耗额度后"
                   "以 confirm_quota=True 重跑")
            failed_level = lv
        elif emp_type == "manual":
            record(lv, None, "人工/外部员工无 headless/文件能力，本层跳过")
        elif lv == 3 and emp_type == "api":
            res = make_adapter(emp).health_check(
                timeout_ms=run_timeout(lv))
            record(lv, bool(res.get("ok")),
                   f"{res.get('detail') or ''}（API 型 L3 不联网、"
                   "不消耗额度）".strip())
            if not res.get("ok"):
                failed_level = lv
        elif lv == 4 and emp_type == "api":
            record(lv, None, "API 型员工是纯文本接口，无本地文件能力，"
                             "本层跳过（不适合 executor/reviewer）")
        else:
            prompts = {
                3: "Reply with exactly OK and nothing else.",
                4: ("Create a file named agentloop-probe.txt in the "
                    "current working directory containing exactly "
                    "AGENTLOOP_OK, then reply DONE."),
                5: ("Complete this small task in the current working "
                    "directory: create a folder named output, write "
                    "AGENTLOOP_FULL_OK into output/result.txt, then "
                    "reply with exactly AGENTLOOP_FULL_OK."),
            }
            with tempfile.TemporaryDirectory(
                    prefix="agentloop-admission-") as tmp:
                result = run_employee(emp, prompts[lv], cwd=tmp,
                                      timeout_ms=run_timeout(lv))
                duration = result.get("durationMs") or int(
                    (time.time() - started) * 1000)
                if result.get("timedOut"):
                    record(lv, False,
                           f"试跑超时（>{run_timeout(lv)}ms），"
                           "进程树已杀掉", duration)
                    failed_level = lv
                    continue
                if result.get("code") != 0:
                    tail = (result.get("stderr")
                            or result.get("stdout") or "").strip()
                    record(lv, False,
                           f"试跑退出码 {result.get('code')}: "
                           f"{tail.splitlines()[-1] if tail else '无输出'}",
                           duration)
                    failed_level = lv
                    continue
                if lv == 3:
                    out = (result.get("stdout") or "").strip()
                    record(lv, bool(out),
                           "headless 试跑成功，员工有输出" if out
                           else "headless 试跑退出码 0 但无输出",
                           duration)
                    if not out:
                        failed_level = lv
                elif lv == 4:
                    probe = Path(tmp) / "agentloop-probe.txt"
                    content = ""
                    if probe.is_file():
                        content = probe.read_text(
                            encoding="utf-8", errors="replace")
                    ok = "AGENTLOOP_OK" in content
                    record(lv, ok,
                           "员工在临时目录写出探针文件，平台读回校验通过"
                           if ok else
                           "员工未写出 agentloop-probe.txt 或内容不对",
                           duration)
                    if not ok:
                        failed_level = lv
                else:  # L5
                    if emp_type == "api":
                        ok = "AGENTLOOP_FULL_OK" in (
                            result.get("stdout") or "")
                        detail = ("完整任务试跑成功（API 回复含约定标记）"
                                  if ok else "API 回复未含约定标记")
                    else:
                        artifact = Path(tmp) / "output" / "result.txt"
                        content = ""
                        if artifact.is_file():
                            content = artifact.read_text(
                                encoding="utf-8", errors="replace")
                        ok = "AGENTLOOP_FULL_OK" in content
                        detail = ("完整任务试跑成功，产物 "
                                  "output/result.txt 校验通过" if ok
                                  else "完整任务产物缺失或内容不对")
                    record(lv, ok, detail, duration)
                    if not ok:
                        failed_level = lv

    passed = [int(item["level"][1:]) for item in levels
              if item["ok"] is True]
    highest = max(passed) if passed else 0
    # 跳过的层（ok=None，如 API 的 L4）不阻断更高层结论
    if failed_level is not None:
        status = f"failed_l{failed_level}"
    else:
        status = _TEST_STAGE_BY_LEVEL.get(highest, "untested")
    ready = {"status": status, "level": highest,
             "checkedAt": _now_iso(),
             "detail": levels[-1]["detail"] if levels else ""}
    employee["ready"] = copy.deepcopy(ready)
    return {
        "ok": failed_level is None and not refused,
        "employeeId": emp.get("id"), "type": emp_type,
        "level": level, "confirmQuota": bool(confirm_quota),
        "refused": refused, "levels": levels, "ready": ready,
        "warnings": warnings,
    }


# ---------- 员工额度监看 ----------

def _as_number(value, default=0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_agy_quota(data):
    """把 `agy usage --json` 的输出规整成 UI 可直接渲染的分组列表。

    兼容 command.data.groups / data.groups / groups 三种外层包装；
    每组 buckets 按 5h -> weekly 排序，remaining_fraction 钳制到 0..1。
    解析不到分组时返回空列表（调用方据此判定失败）。
    """
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return []
    if not isinstance(data, dict):
        return []
    node = data
    for key in ("command", "data"):
        if isinstance(node.get(key), dict) and isinstance(node[key].get("groups"), list):
            node = node[key]
            break
        if isinstance(node.get(key), dict):
            node = node[key]
    groups = node.get("groups")
    if not isinstance(groups, list):
        return []
    order = {"5h": 0, "weekly": 1}
    out = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        buckets = []
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            fraction = _as_number(bucket.get("remaining_fraction"), 0)
            buckets.append({
                "id": str(bucket.get("id") or ""),
                "window": str(bucket.get("window") or ""),
                "remainingFraction": min(1.0, max(0.0, fraction)),
                "resetTime": str(bucket.get("reset_time") or ""),
            })
        buckets.sort(key=lambda b: order.get(b["window"], 99))
        out.append({"name": str(group.get("name") or "未命名分组"),
                    "buckets": buckets})
    return out


def fetch_agy_quota(timeout_ms=30000):
    """跑 `agy usage --json` 取模型配额（经 CliAdapter）。失败返回结构化错误，绝不抛异常。

    agy usage 历史上可能挂起，所以走 CliAdapter -> spawn_with_timeout（超时杀整棵进程树）。
    """
    adapter = make_adapter({
        "id": "agy",
        "type": "cli",
        "command": "agy usage --json",
        "enabled": True,
    })
    r = adapter.run("", timeout=(timeout_ms / 1000.0) if timeout_ms is not None else None)
    if r.get("timed_out"):
        return {"ok": False, "groups": [],
                "error": f"agy usage 超时（>{timeout_ms // 1000} 秒）"}
    groups = parse_agy_quota(r.get("stdout") or "")
    if groups:
        return {"ok": True, "groups": groups, "error": ""}
    detail = (r.get("stderr") or r.get("stdout") or "").strip().splitlines()
    msg = detail[0] if detail else f"exit={r.get('exit_code')}"
    return {"ok": False, "groups": [], "error": f"agy usage 失败: {msg}"}


def default_usage_rollup_path():
    return Path.home() / ".gemini" / "config" / "obsidian-prism-usage-rollup-cache.json"


def parse_usage_rollup(path=None):
    """聚合 Antigravity 本地 usage rollup 缓存（只读统计文件，不碰任何凭证）。

    文件不存在/损坏时返回 available=False 与零值，UI 据此优雅隐藏概览统计。
    """
    result = {
        "available": False, "sessions": 0, "calls": 0, "totalTokens": 0,
        "inputTokens": 0, "outputTokens": 0, "cacheReadTokens": 0,
        "cacheHitRate": 0.0, "activeDays": 0, "topModel": "", "models": [],
    }
    p = Path(path) if path else default_usage_rollup_path()
    try:
        st = p.stat()
        cache_key = (str(p.resolve()), st.st_mtime_ns, st.st_size)
    except OSError:
        return result
    with _ROLLUP_CACHE_LOCK:
        if _ROLLUP_CACHE["key"] == cache_key and _ROLLUP_CACHE["result"] is not None:
            return copy.deepcopy(_ROLLUP_CACHE["result"])
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return result
    scopes = data.get("scopes") if isinstance(data, dict) else None
    local = (scopes or {}).get("local") if isinstance(scopes, dict) else None
    if not isinstance(local, dict):
        return result

    days_seen = set()
    models = {}
    for entry in local.values():
        record = (entry or {}).get("record") if isinstance(entry, dict) else None
        if not isinstance(record, dict):
            continue
        result["sessions"] += 1
        days = record.get("days") if isinstance(record.get("days"), dict) else {}
        day_calls = 0
        for day_key, day in days.items():
            if not isinstance(day, dict):
                continue
            days_seen.add(str(day_key))
            day_calls += int(_as_number(day.get("calls")))
            inp = _as_number(day.get("input"))
            out = _as_number(day.get("output"))
            cache = _as_number(day.get("cacheRead"))
            total = _as_number(day.get("total")) or (inp + out)
            result["inputTokens"] += inp
            result["outputTokens"] += out
            result["cacheReadTokens"] += cache
            result["totalTokens"] += total
            for name, m in (day.get("models") or {}).items():
                if not isinstance(m, dict):
                    continue
                agg = models.setdefault(str(name), {
                    "name": str(name), "inputTokens": 0, "outputTokens": 0,
                    "cacheReadTokens": 0, "totalTokens": 0})
                agg["inputTokens"] += _as_number(m.get("input"))
                agg["outputTokens"] += _as_number(m.get("output"))
                agg["cacheReadTokens"] += _as_number(m.get("cacheRead"))
                agg["totalTokens"] += (_as_number(m.get("total"))
                                        or _as_number(m.get("input"))
                                        + _as_number(m.get("output")))
        result["calls"] += day_calls or int(_as_number(record.get("calls")))

    total = result["totalTokens"]
    model_rows = sorted(models.values(),
                        key=lambda m: m["totalTokens"], reverse=True)
    for row in model_rows:
        denom = row["inputTokens"] + row["cacheReadTokens"]
        row["cacheHitRate"] = (row["cacheReadTokens"] / denom) if denom else 0.0
        row["share"] = (row["totalTokens"] / total) if total else 0.0
    denom = result["inputTokens"] + result["cacheReadTokens"]
    result["cacheHitRate"] = (result["cacheReadTokens"] / denom) if denom else 0.0
    result["activeDays"] = len(days_seen)
    result["models"] = model_rows
    result["topModel"] = model_rows[0]["name"] if model_rows else ""
    for key in ("totalTokens", "inputTokens", "outputTokens", "cacheReadTokens"):
        result[key] = int(result[key])
    for row in model_rows:
        for key in ("inputTokens", "outputTokens", "cacheReadTokens", "totalTokens"):
            row[key] = int(row[key])
    result["available"] = result["sessions"] > 0
    with _ROLLUP_CACHE_LOCK:
        _ROLLUP_CACHE["key"] = cache_key
        _ROLLUP_CACHE["result"] = copy.deepcopy(result)
    return result


def format_token_count(value):
    """37M / 208.3k / 950 风格的紧凑 token 数。"""
    n = _as_number(value)
    if abs(n) >= 1_000_000:
        text = f"{n / 1_000_000:.1f}".rstrip("0").rstrip(".")
        return f"{text}M"
    if abs(n) >= 1_000:
        text = f"{n / 1_000:.1f}".rstrip("0").rstrip(".")
        return f"{text}k"
    return str(int(n))


# ---------- MCP / 连接器 / 浏览器 / 数据管理 ----------

def parse_env_lines(text):
    """KEY=VALUE 每行一条 -> dict（忽略空行与 # 注释）。"""
    env = {}
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip():
            env[key.strip()] = value.strip()
    return env


def format_env_lines(env):
    return "\n".join(f"{k}={v}" for k, v in (env or {}).items())


def _mcp_args(server):
    args = server.get("args") or []
    if isinstance(args, str):
        import shlex
        try:
            return shlex.split(args)
        except ValueError:
            return args.split()
    return [str(a) for a in args]


def enabled_mcp_servers(cfg):
    return [s for s in (cfg.get("mcpServers") or [])
            if isinstance(s, dict) and s.get("enabled") is not False
            and str(s.get("name") or "").strip()
            and str(s.get("command") or "").strip()]


def mcp_config_dict(cfg):
    """标准 mcp.json 结构：{"mcpServers": {name: {command, args, env}}}"""
    servers = {}
    for s in enabled_mcp_servers(cfg):
        entry = {"command": str(s["command"]).strip(), "args": _mcp_args(s)}
        env = s.get("env") if isinstance(s.get("env"), dict) else parse_env_lines(s.get("env"))
        if env:
            entry["env"] = env
        servers[str(s["name"]).strip()] = entry
    return {"mcpServers": servers}


def write_mcp_json(cfg, task_dir_path):
    """有启用的 MCP 服务器时在任务目录写 mcp.json，返回路径；没有则 None。"""
    data = mcp_config_dict(cfg)
    if not data["mcpServers"]:
        return None
    p = Path(task_dir_path) / "mcp.json"
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                 encoding="utf-8")
    return p


_BROWSER_LABELS = {"system": "系统默认浏览器", "chrome": "Google Chrome",
                   "edge": "Microsoft Edge", "custom": "自定义浏览器"}


def browser_note(cfg):
    """给监工提示词的一行浏览器环境说明；全默认时也给一句，便于员工知晓。"""
    b = cfg.get("browser") or {}
    label = _BROWSER_LABELS.get(b.get("choice") or "system", "系统默认浏览器")
    parts = [f"Browser preference: {label}"]
    if b.get("executablePath"):
        parts.append(f"executable: {b['executablePath']}")
    parts.append("headless: yes" if b.get("headless") else "headless: no")
    if b.get("userDataDir"):
        parts.append(f"user-data-dir: {b['userDataDir']}")
    return "; ".join(parts) + "."


def run_connector_check(connector, timeout_ms=10000):
    """跑连接器的健康检查命令（本地登记型连接器，不做 OAuth）。"""
    cmd = str((connector or {}).get("checkCommand") or "").strip()
    if not cmd:
        return {"ok": None, "detail": "未配置检查命令", "code": None, "timedOut": False}
    r = spawn_with_timeout(cmd, timeout_ms=timeout_ms)
    lines = (r["stdout"] or r["stderr"] or "").strip().splitlines()
    detail = f"exit={r['code']} {lines[0] if lines else ''}".strip()
    if r["timedOut"]:
        detail = f"检查超时（>{timeout_ms}ms）: {cmd}"
    return {"ok": (r["code"] == 0 and not r["timedOut"]), "detail": detail,
            "code": r["code"], "timedOut": r["timedOut"]}


def _dir_size_bytes(root_path):
    """使用 os.scandir 递归计算目录字节数（Windows 下零额外 stat 系统调用）。"""
    total = 0
    stack = [str(root_path)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def data_stats(cfg, config_path=None):
    root = tasks_root(cfg, config_path)
    tasks = list_tasks(cfg, config_path)
    size = _dir_size_bytes(root) if root.exists() else 0
    archived = sum(1 for t in tasks if t.get("archived"))
    return {"tasksDir": str(root), "total": len(tasks), "archived": archived,
            "active": len(tasks) - archived, "sizeBytes": size,
            "sizeMB": round(size / 1024 / 1024, 2)}


def export_tasks_zip(cfg, dest, config_path=None):
    """把整个 tasks 目录打包成 zip，返回写入的文件数。"""
    import zipfile
    root = tasks_root(cfg, config_path)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        if root.exists():
            for f in sorted(root.rglob("*")):
                if f.is_file():
                    zf.write(f, f.relative_to(root.parent))
                    count += 1
    return count


def clear_archived(cfg, config_path=None):
    """删除全部已归档任务，返回删除数量。"""
    n = 0
    for t in list_tasks(cfg, config_path):
        if t.get("archived"):
            delete_task(cfg, t["id"], config_path)
            n += 1
    return n


# ---------- 任务 ----------

def _now_iso():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def slugify(s):
    slug = _RE_SLUG_BAD.sub("-", str(s or "task").lower()).strip("-")[:40]
    return slug or "task"


# ---------------------------------------------------------------------------
# v3.4 任务强度分级（intensity，只存 status["intensity"]，不改派活行为）
# ---------------------------------------------------------------------------
# 结构：{level: L1..L4, reason, dimensions: {reasoning/execution/
# verification/risk/uncertainty 各 int 1-5}, recommendedEmployees /
# actualEmployees: {supervisor/executor/reviewer: 员工 id 或 None},
# mismatchReason, source: manual|rule, updatedAt}。
# - recommended 只是建议（recommend_employees 纯只读、不换人）；
#   actual 是建任务时快照 roles 的事实，update 不可伪造。
# - estimate 是确定性规则粗算，分数只作分级，不代表工时/额度预测。
# - 旧任务无 intensity 完全兼容（normalize_status_dict 不补不报错），
#   可经 update_task_intensity 补录；绩效里归 ungraded 档。
INTENSITY_LEVELS = ("L1", "L2", "L3", "L4")
INTENSITY_DIMENSIONS = ("reasoning", "execution", "verification",
                        "risk", "uncertainty")
INTENSITY_ROLES = ("supervisor", "executor", "reviewer")
INTENSITY_SOURCES = ("manual", "rule")
INTENSITY_FIELDS = frozenset({
    "level", "reason", "dimensions", "recommendedEmployees",
    "actualEmployees", "mismatchReason", "source", "updatedAt"})
INTENSITY_REASON_MAX = 500
INTENSITY_MISMATCH_MAX = 500


def _intensity_level(value):
    """规范化 level：' l3 ' -> 'L3'；非法返回 None（调用方抛错）。"""
    if isinstance(value, str):
        level = value.strip().upper()
        if level in INTENSITY_LEVELS:
            return level
    return None


def _validate_intensity_text(value, field, max_len):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"intensity.{field} 必须是字符串")
    text = value.strip()
    if len(text) > max_len:
        raise ValueError(
            f"intensity.{field} 过长（{len(text)} > {max_len} 字）")
    return text


def _validate_intensity_employees(value, field, known_ids):
    """recommended/actual 子对象：缺省/None 补全 None，未知工位拒绝。"""
    out = {role: None for role in INTENSITY_ROLES}
    if value is None:
        return out
    if not isinstance(value, dict):
        raise ValueError(f"intensity.{field} 必须是对象")
    unknown = sorted(str(k) for k in value if k not in INTENSITY_ROLES)
    if unknown:
        raise ValueError(
            f"intensity.{field} 含未知工位: {'、'.join(unknown)}"
            f"（可选 {'/'.join(INTENSITY_ROLES)}）")
    for role in INTENSITY_ROLES:
        emp_id = value.get(role)
        if emp_id is None:
            continue
        if not isinstance(emp_id, str) or not emp_id.strip():
            raise ValueError(
                f"intensity.{field}.{role} 必须是员工 id 或 null")
        emp_id = emp_id.strip()
        if known_ids is not None and emp_id not in known_ids:
            raise ValueError(
                f"intensity.{field}.{role} 指向未知员工: {emp_id}")
        out[role] = emp_id
    return out


def validate_intensity(data, cfg=None):
    """校验并规范化 intensity，返回完整结构 dict；非法抛 ValueError。

    口径（一致且有测试锁定）：
    - 未知键一律拒绝（顶层、dimensions、员工子对象都查），不静默忽略。
    - level 必填，大小写/首尾空白规范化为 L1..L4；其余字段可缺省：
      reason/mismatchReason 缺省 ""（上限各 500 字，超长拒绝不截断），
      dimensions 缺省或缺项按 level 数字补（L1->1 … L4->4），
      recommended/actual 缺省全 None，source 缺省 manual，
      updatedAt 缺省取当前 UTC 时间；显式 null 与缺省同义。
    - dimensions 每项必须是 int 1-5（bool/float/字符串一律拒绝）。
    - cfg 给定时，recommended/actual 里的员工 id 必须存在于
      cfg["employees"]；cfg=None 时只查形状（历史员工已删除的
      actual 靠这条仍可规范化）。本函数不修改 data 与 cfg。
    """
    if not isinstance(data, dict):
        raise ValueError("intensity 必须是对象")
    unknown = sorted(str(k) for k in data if k not in INTENSITY_FIELDS)
    if unknown:
        raise ValueError(
            f"intensity 含未知字段: {'、'.join(unknown)}"
            f"（可选 {'/'.join(sorted(INTENSITY_FIELDS))}）")
    level = _intensity_level(data.get("level"))
    if level is None:
        raise ValueError(
            f"intensity.level 非法: {data.get('level')!r}"
            f"（可选 {'/'.join(INTENSITY_LEVELS)}）")
    reason = _validate_intensity_text(
        data.get("reason"), "reason", INTENSITY_REASON_MAX)
    mismatch = _validate_intensity_text(
        data.get("mismatchReason"), "mismatchReason",
        INTENSITY_MISMATCH_MAX)
    raw_dims = data.get("dimensions")
    if raw_dims is None:
        raw_dims = {}
    if not isinstance(raw_dims, dict):
        raise ValueError("intensity.dimensions 必须是对象")
    unknown_dims = sorted(
        str(k) for k in raw_dims if k not in INTENSITY_DIMENSIONS)
    if unknown_dims:
        raise ValueError(
            f"intensity.dimensions 含未知维度: {'、'.join(unknown_dims)}"
            f"（可选 {'/'.join(INTENSITY_DIMENSIONS)}）")
    default_dim = int(level[1])
    dimensions = {}
    for dim in INTENSITY_DIMENSIONS:
        if dim not in raw_dims or raw_dims[dim] is None:
            dimensions[dim] = default_dim
            continue
        value = raw_dims[dim]
        if isinstance(value, bool) or not isinstance(value, int) \
                or not 1 <= value <= 5:
            raise ValueError(
                f"intensity.dimensions.{dim} 必须是 1-5 的整数: "
                f"{value!r}")
        dimensions[dim] = value
    source = data.get("source")
    if source is None:
        source = "manual"
    if source not in INTENSITY_SOURCES:
        raise ValueError(
            f"intensity.source 非法: {source!r}"
            f"（可选 {'/'.join(INTENSITY_SOURCES)}）")
    updated_at = data.get("updatedAt")
    if updated_at is None:
        updated_at = _now_iso()
    elif not isinstance(updated_at, str) or not updated_at.strip():
        raise ValueError("intensity.updatedAt 必须是 ISO 时间字符串")
    else:
        updated_at = updated_at.strip()
        probe = updated_at[:-1] + "+00:00" \
            if updated_at.endswith(("Z", "z")) else updated_at
        try:
            datetime.fromisoformat(probe)
        except ValueError:
            raise ValueError(
                f"intensity.updatedAt 不是合法 ISO 时间: {updated_at!r}")
    known_ids = None
    if cfg is not None:
        if not isinstance(cfg, dict):
            raise ValueError("cfg 必须是对象")
        known_ids = set()
        raw_employees = cfg.get("employees")
        if isinstance(raw_employees, list):
            for entry in raw_employees:
                if isinstance(entry, dict) \
                        and isinstance(entry.get("id"), str):
                    known_ids.add(entry["id"].strip())
    return {
        "level": level,
        "reason": reason,
        "dimensions": dimensions,
        "recommendedEmployees": _validate_intensity_employees(
            data.get("recommendedEmployees"), "recommendedEmployees",
            known_ids),
        "actualEmployees": _validate_intensity_employees(
            data.get("actualEmployees"), "actualEmployees", known_ids),
        "mismatchReason": mismatch,
        "source": source,
        "updatedAt": updated_at,
    }


# estimate 关键词表：中文子串匹配，英文词界匹配（小写化后查）。
# 风险词带权重：删除/部署/生产/密钥/支付/不可逆等强词 2 分，其余 1 分。
_INTENSITY_KEYWORDS = {
    "reasoning": (
        "架构", "重构", "算法", "状态机", "并发", "分布式", "协议",
        "迁移", "兼容性", "性能优化", "调度", "一致性",
        "architecture", "refactor", "algorithm", "concurrency",
        "distributed", "protocol", "migration", "state machine"),
    "execution": (
        "多文件", "批量", "前端", "后端", "接口", "数据库", "脚本",
        "打包", "构建", "自动化", "联调",
        "multiple files", "frontend", "backend", "database",
        "script", "build", "api", "ui"),
    "verification": (
        "测试", "回归", "校验", "验证", "边界", "截图", "冒烟",
        "真机", "哈希",
        "test", "regression", "verify", "validation", "edge case"),
    "uncertainty": (
        "探索", "调研", "未知", "不确定", "方案对比", "尝试",
        "竞品", "可行性",
        "explore", "research", "unknown", "uncertain", "prototype",
        "feasibility"),
}
_INTENSITY_RISK_KEYWORDS = {
    "删除": 2, "部署": 2, "生产": 2, "密钥": 2, "支付": 2,
    "不可逆": 2, "清空": 2,
    "发布": 1, "安全": 1, "权限": 1, "覆盖": 1, "回滚": 1,
    "delete": 2, "deploy": 2, "production": 2, "credential": 2,
    "payment": 2, "drop table": 2, "rm -rf": 2,
    "release": 1, "security": 1, "permission": 1, "rollback": 1,
}
_INTENSITY_FILE_RE = re.compile(
    r"[\w\-./\\]+\.(?:py|js|ts|tsx|jsx|html|css|json|md|txt|ya?ml|"
    r"toml|sql|sh|bat|ps1|java|go|rs|c|cpp|h)\b", re.IGNORECASE)
_INTENSITY_ACCEPT_ITEM_RE = re.compile(
    r"^\s*(?:[-*•]|\d+[.)、]|\(\d+\)|\[[ xX]\])\s+\S")


def _intensity_keyword_hits(text_lower, terms):
    """命中的关键词（按表内顺序去重，确定性）。"""
    hits = []
    for term in terms:
        if term.isascii():
            if re.search(r"\b" + re.escape(term) + r"\b", text_lower):
                hits.append(term)
        elif term in text_lower:
            hits.append(term)
    return hits


def _clamp_dim(value):
    return max(1, min(5, int(value)))


def estimate_intensity(brief, acceptance):
    """规则粗算任务强度，返回 {level, reason, dimensions,
    source: "rule"}（不含员工建议，员工由 recommend_employees 算）。

    确定性口径：文本总长、验收条目数（列表行；无列表但验收非空
    计 1 条）、提及的不同文件名数（“多文件/multiple files”至少
    按 3 个文件档）、五组关键词命中。五维各 1-5，合计定档：
    ≤8 L1、≤12 L2、≤17 L3、其余 L4；另有保底：risk=5 至少 L3，
    execution≥4 且 verification≥3 至少 L3。reason 写明命中依据，
    分数只作分级粗算，不预测工时/额度；手动定级可覆盖。
    """
    brief_text = "" if brief is None else str(brief)
    acceptance_text = "" if acceptance is None else str(acceptance)
    text = brief_text + "\n" + acceptance_text
    text_lower = text.lower()
    total_chars = len(brief_text.strip()) + len(acceptance_text.strip())
    if total_chars < 200:
        length_points = 0
    elif total_chars < 800:
        length_points = 1
    elif total_chars < 2000:
        length_points = 2
    elif total_chars < 5000:
        length_points = 3
    else:
        length_points = 4
    accept_items = sum(
        1 for line in acceptance_text.splitlines()
        if _INTENSITY_ACCEPT_ITEM_RE.match(line))
    if accept_items == 0 and acceptance_text.strip():
        accept_items = 1
    if accept_items <= 1:
        accept_points = 0
    elif accept_items <= 3:
        accept_points = 1
    elif accept_items <= 6:
        accept_points = 2
    elif accept_items <= 10:
        accept_points = 3
    else:
        accept_points = 4
    files = {m.group(0).lower()
             for m in _INTENSITY_FILE_RE.finditer(text)}
    file_count = len(files)
    if file_count == 0:
        file_points = 0
    elif file_count == 1:
        file_points = 1
    elif file_count <= 3:
        file_points = 2
    elif file_count <= 6:
        file_points = 3
    else:
        file_points = 4
    hits = {dim: _intensity_keyword_hits(text_lower, terms)
            for dim, terms in _INTENSITY_KEYWORDS.items()}
    if "多文件" in hits["execution"] \
            or "multiple files" in hits["execution"]:
        file_points = max(file_points, 3)
    risk_hits = _intensity_keyword_hits(
        text_lower, tuple(_INTENSITY_RISK_KEYWORDS))
    risk_points = sum(_INTENSITY_RISK_KEYWORDS[t] for t in risk_hits)

    dimensions = {
        "reasoning": _clamp_dim(
            1 + (length_points >= 2) + (length_points >= 4)
            + (len(hits["reasoning"]) >= 1)
            + (len(hits["reasoning"]) >= 3)
            + (accept_points >= 3)),
        "execution": _clamp_dim(
            1 + min(3, file_points)
            + (len(hits["execution"]) >= 2)
            + (length_points >= 4 and file_points >= 2)),
        "verification": _clamp_dim(
            1 + min(3, accept_points)
            + (len(hits["verification"]) >= 1)
            + (len(hits["verification"]) >= 3)),
        "risk": _clamp_dim(1 + min(4, risk_points)),
        "uncertainty": _clamp_dim(
            1 + (len(hits["uncertainty"]) >= 1)
            + (len(hits["uncertainty"]) >= 3)
            + (len(brief_text.strip()) < 30)
            + (accept_items == 0)),
    }
    total_score = sum(dimensions.values())
    if total_score <= 8:
        level_num = 1
    elif total_score <= 12:
        level_num = 2
    elif total_score <= 17:
        level_num = 3
    else:
        level_num = 4
    if dimensions["risk"] >= 5:
        level_num = max(level_num, 3)
    if dimensions["execution"] >= 4 \
            and dimensions["verification"] >= 3:
        level_num = max(level_num, 3)
    level = f"L{level_num}"

    labels = {"reasoning": "推理", "execution": "执行",
              "verification": "验证", "risk": "风险",
              "uncertainty": "不确定"}
    hit_groups = dict(hits)
    hit_groups["risk"] = risk_hits
    parts = [f"规则粗算定为{level}：文本{total_chars}字、"
             f"验收条目{accept_items}条、提及文件{file_count}个"]
    for dim in INTENSITY_DIMENSIONS:
        group = hit_groups.get(dim) or []
        if group:
            parts.append(
                f"{labels[dim]}词命中：{'、'.join(group[:5])}")
    parts.append(f"五维合计{total_score}/25")
    reason = "；".join(parts) + "。分数只作分级粗算，可手动改级。"
    return {"level": level, "reason": reason[:INTENSITY_REASON_MAX],
            "dimensions": dimensions, "source": "rule"}


def _intensity_role_current(cfg, role):
    roles = cfg.get("roles") if isinstance(cfg, dict) else None
    role_cfg = roles.get(role) if isinstance(roles, dict) else None
    emp_id = role_cfg.get("employeeId") \
        if isinstance(role_cfg, dict) else None
    if isinstance(emp_id, str) and emp_id.strip():
        return emp_id.strip()
    return None


def _intensity_actual_employees(cfg):
    """actualEmployees：cfg（任务快照）roles 现任，原样记录（含
    已停用/未知 id，事实优先），无配置记 None。"""
    return {role: _intensity_role_current(cfg, role)
            for role in INTENSITY_ROLES}


def recommend_employees(cfg, level):
    """按强度建议员工 {supervisor, executor, reviewer}，只建议
    不切换：纯只读，不修改 cfg、不写盘。level 非法抛 ValueError。

    - L1/L2：直接用当前 roles 现任（原样，含停用/非 CLI/未知
      id——低强度不额外把关，建议与实际一致）。
    - L3/L4：逐工位在 [现任] + 替补队列 里取首个合格者：
      executor/reviewer 须已启用（enabled 不是 False）且 CLI 型
      （与平台执行/审查只许 CLI 的既有约束一致）；supervisor
      须已启用且 cli/api 型（manual 无法被平台调用）。现任合格
      就保留现任；无人合格记 None，不拿不合格者凑数。
    """
    normalized = _intensity_level(level)
    if normalized is None:
        raise ValueError(
            f"intensity.level 非法: {level!r}"
            f"（可选 {'/'.join(INTENSITY_LEVELS)}）")
    cfg = cfg if isinstance(cfg, dict) else {}
    if normalized in ("L1", "L2"):
        return _intensity_actual_employees(cfg)
    roles = cfg.get("roles") if isinstance(cfg.get("roles"), dict) \
        else {}

    def qualified(role, emp_id):
        if not isinstance(emp_id, str) or not emp_id.strip():
            return False
        emp = get_employee(cfg, emp_id.strip())
        if not isinstance(emp, dict) or emp.get("enabled") is False:
            return False
        if role in ("executor", "reviewer"):
            return emp.get("type") == "cli"
        return emp.get("type") in ("cli", "api")

    out = {}
    for role in INTENSITY_ROLES:
        role_cfg = roles.get(role)
        fallback = role_cfg.get("fallback") \
            if isinstance(role_cfg, dict) else None
        candidates = [_intensity_role_current(cfg, role)]
        if isinstance(fallback, (list, tuple)):
            candidates.extend(fallback)
        seen = set()
        picked = None
        for candidate in candidates:
            key = candidate.strip() \
                if isinstance(candidate, str) else candidate
            if key in seen:
                continue
            seen.add(key)
            if qualified(role, candidate):
                picked = candidate.strip()
                break
        out[role] = picked
    return out


def _build_task_intensity(snapshot_cfg, brief, acceptance, intensity):
    """建任务用：intensity=None 走规则粗算，传入先按快照配置校验
    （含员工 id 存在性）；recommended 按 level 对快照配置算，
    actual 取快照 roles，mismatchReason 未给默认 ""，updatedAt
    取建任务时刻。在建目录前调用，校验失败不留孤儿目录。"""
    if intensity is None:
        base = estimate_intensity(brief, acceptance)
        mismatch = ""
    else:
        validated = validate_intensity(intensity, cfg=snapshot_cfg)
        base = {key: validated[key]
                for key in ("level", "reason", "dimensions", "source")}
        mismatch = validated["mismatchReason"]
    return validate_intensity({
        **base,
        "recommendedEmployees": recommend_employees(
            snapshot_cfg, base["level"]),
        "actualEmployees": _intensity_actual_employees(snapshot_cfg),
        "mismatchReason": mismatch,
        "updatedAt": _now_iso(),
    })


def create_task(cfg, title, brief, acceptance, config_path=None,
                overrides=None, intensity=None):
    # 先在副本上验真覆盖（未知员工/API 型任执行审查等直接抛错，
    # 不留孤儿任务目录），全局 cfg 不被修改。
    snapshot_cfg = _apply_config_overrides(cfg, overrides)
    # v3.4: intensity 同样在任何 mkdir 前定版（None 规则粗算，
    # 传入校验；recommended/actual 以快照 roles 为准），校验
    # 失败不留孤儿目录、连 tasks 根目录都不新建。
    task_intensity = _build_task_intensity(
        snapshot_cfg, brief, acceptance, intensity)
    root = tasks_root(cfg, config_path)
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    task_id = f"{stamp}-{slugify(title)}"
    suffix = 2
    while (root / task_id).exists():
        task_id = f"{stamp}-{slugify(title)}-{suffix}"
        suffix += 1
    d = root / task_id
    d.mkdir(parents=True)
    (d / "executor").mkdir(exist_ok=True)
    (d / "inbox").mkdir(exist_ok=True)
    (d / "brief.md").write_text(brief or "", encoding="utf-8")
    (d / "acceptance.md").write_text(acceptance or "", encoding="utf-8")
    status = {
        "id": task_id, "title": title or task_id, "status": "idle",
        "createdAt": _now_iso(), "updatedAt": _now_iso(),
        # v3.0.1: brief/acceptance 哈希建任务即冻结，且在
        # status / 配置快照 evidence / task_created 事件三处
        # 各存一份交叉核对；evidenceFrozen/configSnapshot 标记
        # 用于区分新任务（缺失即篡改/损坏）与旧版任务（兼容）。
        "briefHash": _sha256_text(brief or ""),
        "acceptanceHash": _sha256_text(acceptance or ""),
        "evidenceFrozen": True,
        "configSnapshot": "present",
        "supervisorEmployeeId": None, "executorEmployeeId": None,
        "reviewerEmployeeId": None, "reviewRounds": 0, "lastReviewVerdict": None,
        "attempts": [], "swaps": [], "report": "",
        "pinned": False, "archived": False,
        # v3.4: 强度分级（旧任务无此字段，读取端兼容缺失）。
        "intensity": task_intensity,
    }
    write_status(d, status)
    (d / "log.txt").write_text(f"[{status['createdAt']}] 任务创建: {status['title']}\n",
                               encoding="utf-8")
    # v2.9: 冻结本任务的配置快照（后续 run_task 以快照为准，
    # 全局配置改动不影响已建任务）+ 团队记忆快照（失败降级）。
    _write_task_config_snapshot(
        d, snapshot_cfg,
        evidence={"briefHash": status["briefHash"],
                  "acceptanceHash": status["acceptanceHash"]})
    emit_event(d, "planner", "task_created",
               {"title": status["title"],
                "briefHash": status["briefHash"],
                "acceptanceHash": status["acceptanceHash"],
                # v3.4: intensity 摘要（全文以 status.json 为准）。
                "intensity": {
                    "level": task_intensity["level"],
                    "source": task_intensity["source"],
                    "dimensions": dict(task_intensity["dimensions"]),
                    "recommendedEmployees": dict(
                        task_intensity["recommendedEmployees"]),
                    "actualEmployees": dict(
                        task_intensity["actualEmployees"]),
                    "mismatchReason":
                        task_intensity["mismatchReason"],
                }},
               task_id=task_id)
    _freeze_memory_snapshot(d, config_path, brief or "", acceptance or "")
    return status


class StatusLockTimeout(TimeoutError):
    """获取任务目录 status.lock 跨进程文件锁超时。"""


@contextmanager
def status_file_lock(task_dir_path, timeout=5):
    """任务级跨进程文件锁（任务目录下 status.lock）。

    Windows 使用 msvcrt.locking，POSIX 使用 fcntl.flock。
    超时拿不到锁时抛出可捕获异常 StatusLockTimeout（TimeoutError 子类），
    避免在无锁状态下静默覆盖 status.json。
    """
    d = Path(task_dir_path)
    d.mkdir(parents=True, exist_ok=True)
    lock_path = d / "status.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
    acquired = False
    try:
        deadline = time.monotonic() + max(0.0, float(timeout))
        poll = 0.01
        while True:
            try:
                if IS_WIN:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise StatusLockTimeout(
                        f"获取状态文件锁超时 ({timeout}s): {lock_path}"
                    )
                time.sleep(min(poll, remaining))
                if poll < 0.05:
                    poll = min(0.05, poll * 1.5)
        yield lock_path
    finally:
        if acquired:
            try:
                if IS_WIN:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def _write_status_unlocked(task_dir_path, status, touch_updated_at=True):
    if touch_updated_at:
        status["updatedAt"] = _now_iso()
    atomic_write_text(
        Path(task_dir_path, "status.json"),
        json.dumps(status, ensure_ascii=False, indent=2) + "\n",
    )


def write_status(task_dir_path, status, timeout=5):
    with status_file_lock(task_dir_path, timeout=timeout):
        _write_status_unlocked(task_dir_path, status, touch_updated_at=True)


def update_status(task_dir_path, mutator, timeout=5, touch_updated_at=True):
    """在跨进程文件锁内完成 status.json 的读-改-原子写。

    mutator(status) 可原地修改并返回 None，或返回新 dict；
    若返回 False（严格布尔 False），表示取消本次写入并原样返回当前状态。
    """
    d = Path(task_dir_path)
    status_path = d / "status.json"
    with status_file_lock(d, timeout=timeout):
        if status_path.exists():
            status = json.loads(status_path.read_text(encoding="utf-8"))
            normalize_status_dict(status)
        else:
            status = {}
        result = mutator(status)
        if result is False:
            return status
        if isinstance(result, dict):
            status = result
        _write_status_unlocked(d, status, touch_updated_at=touch_updated_at)
        return status


def transition_status(
    task_dir_path,
    to,
    event,
    actor,
    detail=None,
    *,
    extra_fields=None,
    guard=None,
    task_id=None,
    transition_id=None,
    timeout=5,
):
    """唯一状态转换入口：校验转换表 -> 原子更新 status.json -> 发射 state_changed 事件。

    非法转换抛出 InvalidTransition 且不写盘、不发事件。
    若传入 guard(fresh) 且返回 False，则取消本次转换并返回 None。
    支持幂等 transition_id：相同 transition_id 重复调用时跳过写盘与发事件。
    """
    if to not in TASK_STATES:
        raise InvalidTransition(None, to, event=event, actor=actor)
    d = Path(task_dir_path)
    explicit_tid = bool(transition_id)
    resolved_tid = str(transition_id) if explicit_tid else f"tr_{uuid.uuid4().hex[:12]}"
    if explicit_tid:
        for ev in read_events(d, limit=None):
            if ev.get("type") == "state_changed" and (ev.get("data") or {}).get("transition_id") == resolved_tid:
                try:
                    return normalize_status_dict(json.loads((d / "status.json").read_text(encoding="utf-8")))
                except (OSError, ValueError):
                    return None

    meta = {"applied": False, "idempotent_hit": False, "from": None, "task_id": task_id, "existing": None}

    def _mutate(st):
        if not st:
            st = {}
        normalize_status_dict(st)
        if explicit_tid and st.get("lastTransitionId") == resolved_tid:
            meta["idempotent_hit"] = True
            meta["existing"] = dict(st)
            return False
        if guard is not None and not guard(st):
            return False
        from_state = normalize_status(st.get("status"))
        allowed = TRANSITIONS.get(from_state, {})
        if to not in allowed:
            raise InvalidTransition(from_state, to, event=event, actor=actor)
        st["status"] = to
        st["prevStatus"] = from_state
        st["statusEvent"] = event
        st["statusActor"] = actor
        st["statusChangedAt"] = _now_iso()
        st["lastTransitionId"] = resolved_tid
        if detail is not None:
            st["statusDetail"] = detail
        if extra_fields:
            for k, v in extra_fields.items():
                if k != "status":
                    st[k] = v
        meta["applied"] = True
        meta["from"] = from_state
        if not meta["task_id"]:
            meta["task_id"] = st.get("id") or d.name
        return st

    written = update_status(d, _mutate, timeout=timeout)
    if meta["idempotent_hit"]:
        return meta["existing"]
    if not meta["applied"]:
        return None
    ev_data = {
        "from": meta["from"],
        "to": to,
        "event": event,
        "actor": actor,
        "transition_id": resolved_tid,
    }
    if detail is not None:
        ev_data["detail"] = detail
    emit_event(
        d,
        actor or "system",
        "state_changed",
        ev_data,
        task_id=meta["task_id"],
    )
    return written


def task_dir(cfg, task_id, config_path=None):
    # 防路径穿越：taskId 只能是单层目录名
    if _RE_TASK_ID_BAD.search(task_id):
        raise ValueError(f"非法任务 id: {task_id}")
    return tasks_root(cfg, config_path) / task_id


def _read_tail_text(path, max_bytes):
    """大日志文件按字节上限从尾部读取，避免把几十 MB 日志全量载入内存。"""
    try:
        size = path.stat().st_size
    except OSError:
        return "", False
    if size <= max_bytes:
        try:
            return path.read_text(encoding="utf-8", errors="replace"), False
        except OSError:
            return "", False
    try:
        with open(path, "rb") as f:
            f.seek(size - max_bytes)
            raw = f.read()
        # 丢弃可能被截断的第一行残片
        nl = raw.find(b"\n")
        if nl != -1:
            raw = raw[nl + 1:]
        return raw.decode("utf-8", errors="replace"), True
    except OSError:
        return "", False


def get_task(cfg, task_id, config_path=None, max_log_bytes=None):
    d = task_dir(cfg, task_id, config_path)
    status = normalize_status_dict(
        json.loads((d / "status.json").read_text(encoding="utf-8"))
    )

    def read(name):
        try:
            return (d / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    if max_log_bytes is not None:
        log_text, log_truncated = _read_tail_text(d / "log.txt", max_log_bytes)
    else:
        log_text, log_truncated = read("log.txt"), False

    res = {"dir": str(d), "status": status, "brief": read("brief.md"),
           "acceptance": read("acceptance.md"), "log": log_text,
           "events": read_events(d)}
    if max_log_bytes is not None:
        res["logTruncated"] = log_truncated
    return res


def list_tasks(cfg, config_path=None):
    root = tasks_root(cfg, config_path)
    if not root.exists():
        return []
    out = []
    try:
        with os.scandir(root) as it:
            for entry in it:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                status_file = os.path.join(entry.path, "status.json")
                try:
                    with open(status_file, "r", encoding="utf-8") as f:
                        out.append(normalize_status_dict(json.load(f)))
                except (OSError, ValueError):
                    continue
    except OSError:
        return []
    out.sort(key=lambda s: (bool(s.get("pinned")), str(s.get("createdAt"))),
             reverse=True)
    return out


def update_task_meta(cfg, task_id, config_path=None, **fields):
    """更新任务元数据：title（重命名）/ pinned（置顶）/ archived（归档）。"""
    d = task_dir(cfg, task_id, config_path)

    def _mutate(status):
        for key in ("title", "pinned", "archived"):
            if key in fields:
                status[key] = fields[key]

    return update_status(d, _mutate)


def update_task_intensity(cfg, task_id, intensity, config_path=None):
    """v3.4 改级/补录：更新任务 status["intensity"] 并审计。

    intensity 是补丁对象：可改 level/reason/dimensions（按维度
    合并）/mismatchReason，未给的字段沿用现有值；旧任务无
    intensity 时为补录，此时 level 必填。规则：
    - actualEmployees 不可伪造：补丁里给的与现值（现有 intensity
      的 actual；补录时依次取任务配置快照 roles、status 三个
      *EmployeeId、再无证据记全 None）不一致直接抛 ValueError，
      不写盘、不发事件。
    - recommendedEmployees 不接受手填定版：补丁里给了只校验
      形状与员工存在性，最终一律按新 level 对传入 cfg 重算
      （当前配置的建议；actual 仍是任务快照事实，两者不一致时
      靠 mismatchReason 说明）。
    - source 一律记 manual（改级/补录是人工动作；补丁 source
      只校验合法性），updatedAt 取本次时刻。
    写盘走 update_status 锁内读-改-写，成功后 emit_event
    intensity_updated 审计（旧/新 level、是否补录、全量新值）。
    任务不存在抛 ValueError。返回规范化后的 intensity。
    """
    if not isinstance(intensity, dict):
        raise ValueError("intensity 必须是对象")
    unknown = sorted(str(k) for k in intensity
                     if k not in INTENSITY_FIELDS)
    if unknown:
        raise ValueError(
            f"intensity 含未知字段: {'、'.join(unknown)}"
            f"（可选 {'/'.join(sorted(INTENSITY_FIELDS))}）")
    cfg = cfg if isinstance(cfg, dict) else {}
    # 补丁里手填的 recommended 先校验（形状+员工存在），定版重算。
    if intensity.get("recommendedEmployees") is not None:
        validate_intensity(
            {"level": intensity.get("level") or "L1",
             "recommendedEmployees":
                 intensity["recommendedEmployees"]},
            cfg=cfg)
    d = task_dir(cfg, task_id, config_path)
    if not (d / "status.json").is_file():
        raise ValueError(f"任务不存在: {task_id}")
    snapshot_cfg = _load_task_config_snapshot(d, cfg)
    outcome = {}

    def _mutate(status):
        existing_raw = status.get("intensity")
        existing = None
        if isinstance(existing_raw, dict):
            try:
                existing = validate_intensity(existing_raw)
            except ValueError:
                existing = None  # 损坏的旧值按补录处理，不挡人工修正
        if existing is not None:
            actual = existing["actualEmployees"]
            base = existing
        else:
            if snapshot_cfg is not None:
                actual = _intensity_actual_employees(snapshot_cfg)
            else:
                actual = {
                    "supervisor": _perf_employee_id(
                        status.get("supervisorEmployeeId")),
                    "executor": _perf_employee_id(
                        status.get("executorEmployeeId")),
                    "reviewer": _perf_employee_id(
                        status.get("reviewerEmployeeId")),
                }
            base = None
        if intensity.get("actualEmployees") is not None:
            claimed = _validate_intensity_employees(
                intensity["actualEmployees"], "actualEmployees", None)
            if claimed != actual:
                raise ValueError(
                    "intensity.actualEmployees 是任务快照事实，"
                    "不可修改或伪造")
        merged = {}
        if base is not None:
            merged.update(base)
        if intensity.get("level") is not None:
            merged["level"] = intensity["level"]
        for key in ("reason", "mismatchReason"):
            if key in intensity:
                merged[key] = intensity[key]
        if "dimensions" in intensity:
            patch_dims = intensity["dimensions"]
            if patch_dims is not None \
                    and not isinstance(patch_dims, dict):
                raise ValueError("intensity.dimensions 必须是对象")
            dims = dict((base or {}).get("dimensions") or {})
            dims.update(patch_dims or {})
            merged["dimensions"] = dims
        if base is None and _intensity_level(merged.get("level")) \
                is None:
            raise ValueError(
                "旧任务补录 intensity 必须给出 level（L1-L4）")
        # source/updatedAt 补丁值只校验合法性，定版见下。
        if intensity.get("source") is not None \
                and intensity["source"] not in INTENSITY_SOURCES:
            raise ValueError(
                f"intensity.source 非法: {intensity['source']!r}"
                f"（可选 {'/'.join(INTENSITY_SOURCES)}）")
        if intensity.get("updatedAt") is not None:
            validate_intensity(
                {"level": merged.get("level") or "L1",
                 "updatedAt": intensity["updatedAt"]})
        new_intensity = validate_intensity({
            "level": merged.get("level"),
            "reason": merged.get("reason"),
            "dimensions": merged.get("dimensions"),
            "recommendedEmployees": recommend_employees(
                cfg, merged.get("level")),
            "actualEmployees": actual,
            "mismatchReason": merged.get("mismatchReason"),
            "source": "manual",
            "updatedAt": _now_iso(),
        })
        outcome["old_level"] = base["level"] if base else None
        outcome["backfilled"] = base is None
        outcome["intensity"] = new_intensity
        status["intensity"] = new_intensity
        return status

    update_status(d, _mutate)
    new_intensity = outcome["intensity"]
    emit_event(d, "boss", "intensity_updated", {
        "oldLevel": outcome["old_level"],
        "newLevel": new_intensity["level"],
        "backfilled": outcome["backfilled"],
        "intensity": copy.deepcopy(new_intensity),
    }, task_id=task_id)
    return copy.deepcopy(new_intensity)


_DELETING = set()
_DELETING_LOCK = threading.Lock()


def active_task_ids():
    """当前有活动员工子进程登记的任务目录名列表（供关窗确认）。"""
    with _ACTIVE_LOCK:
        keys = list(_ACTIVE_PROCS.keys())
    return sorted(Path(k).name for k in keys)


def delete_task(cfg, task_id, config_path=None):
    """删除任务文件夹（只允许删 tasks 根目录下的单层任务目录）。

    v2.9 并发保护：同一任务重复/并发删除抛 ValueError；运行中
    （有活动子进程登记或 status 为 running/reviewing）拒绝删除。
    """
    root = tasks_root(cfg, config_path).resolve()
    d = task_dir(cfg, task_id, config_path).resolve()
    if d.parent != root:
        raise ValueError(f"拒绝删除任务目录之外的路径: {d}")
    key = _task_key(d)
    with _DELETING_LOCK:
        if key in _DELETING:
            raise ValueError(f"任务 {task_id} 正在删除中，不能重复删除")
        _DELETING.add(key)
    try:
        with _ACTIVE_LOCK:
            has_active_proc = key in _ACTIVE_PROCS
        if has_active_proc:
            raise ValueError(f"任务 {task_id} 正在运行，先停止再删除")
        try:
            cur = normalize_status(json.loads(
                (d / "status.json").read_text(encoding="utf-8")
            ).get("status"))
        except (OSError, ValueError, AttributeError):
            cur = None
        if cur in ("running", "reviewing"):
            raise ValueError(f"任务 {task_id} 正在运行（{cur}），先停止再删除")
        shutil.rmtree(d)
    finally:
        with _DELETING_LOCK:
            _DELETING.discard(key)


ARTIFACT_HASH_MAX_BYTES = 50 * 1024 * 1024  # 50 MB


def _sha256_file(path, chunk_size=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def verify_claimed_artifacts(task_dir_path, claimed_artifacts, max_hash_bytes=ARTIFACT_HASH_MAX_BYTES):
    """核验执行者自述产物：存在性、大小、mtime 与 sha256（大文件跳过哈希并标注）。

    相对路径按任务目录解析，绝对路径原样核验。永不抛异常。
    """
    base = Path(task_dir_path)
    verified = []
    if not isinstance(claimed_artifacts, list):
        return verified
    for item in claimed_artifacts:
        if isinstance(item, dict):
            raw_path = item.get("path")
        elif isinstance(item, str):
            raw_path = item
        else:
            verified.append({"path": "", "exists": False, "error": "invalid artifact entry"})
            continue
        if not isinstance(raw_path, str) or not raw_path.strip():
            verified.append({"path": str(raw_path or ""), "exists": False, "error": "missing path"})
            continue
        raw_path = raw_path.strip()
        p = Path(raw_path)
        target = p if p.is_absolute() else (base / p)
        entry = {"path": raw_path, "resolvedPath": str(target), "exists": False}
        try:
            if not target.exists():
                verified.append(entry)
                continue
            st = target.stat()
            entry["exists"] = True
            entry["mtime"] = datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat().replace("+00:00", "Z")
            if target.is_dir():
                entry["isDir"] = True
                entry["size"] = None
                entry["sha256"] = None
                entry["hashSkipped"] = True
                entry["hashSkipReason"] = "directory"
            else:
                entry["size"] = st.st_size
                if st.st_size > max_hash_bytes:
                    entry["sha256"] = None
                    entry["hashSkipped"] = True
                    entry["hashSkipReason"] = f"file exceeds {max_hash_bytes} bytes"
                else:
                    entry["sha256"] = _sha256_file(target)
                    entry["hashSkipped"] = False
        except OSError as err:
            entry["error"] = str(err)
        verified.append(entry)
    return verified


def _executor_file_sort_key(path):
    name = path.name
    m = re.match(r"^(dispatch|report)-(.+)-(\d+)\.json$", name)
    if m:
        kind, att, seq = m.group(1), m.group(2), int(m.group(3))
        return (0, att, seq, 0 if kind == "dispatch" else 1, name)
    return (1, "", 0, 2, name)


def _validate_executor_payload(payload):
    """校验 executor/ 下 JSON 文件结构，返回 (event_type, error_reason)。"""
    if not isinstance(payload, dict):
        return None, "JSON 根节点必须是对象"
    if payload.get("schema") != 1:
        return None, f"schema 必须为 1，实际为 {payload.get('schema')!r}"
    ev_type = payload.get("type")
    if ev_type == "executor_dispatched":
        required = ("attemptId", "seq", "executorEmployeeId", "briefSummary", "dispatchedAt")
        missing = [k for k in required if k not in payload or payload[k] is None]
        if missing:
            return None, f"dispatch 缺少必填字段: {', '.join(missing)}"
        if not isinstance(payload["attemptId"], str) or not payload["attemptId"].strip():
            return None, "attemptId 必须是非空字符串"
        if isinstance(payload["seq"], bool) or not isinstance(payload["seq"], int):
            return None, "seq 必须是整数"
        return ev_type, None
    if ev_type == "executor_reported":
        required = ("attemptId", "seq", "status", "summary", "claimedArtifacts", "reportedAt")
        missing = [k for k in required if k not in payload or payload[k] is None]
        if missing:
            return None, f"report 缺少必填字段: {', '.join(missing)}"
        if not isinstance(payload["attemptId"], str) or not payload["attemptId"].strip():
            return None, "attemptId 必须是非空字符串"
        if isinstance(payload["seq"], bool) or not isinstance(payload["seq"], int):
            return None, "seq 必须是整数"
        if payload["status"] not in ("done", "failed"):
            return None, f"status 必须是 done 或 failed，实际为 {payload['status']!r}"
        if not isinstance(payload["claimedArtifacts"], list):
            return None, "claimedArtifacts 必须是数组"
        return ev_type, None
    return None, f"不支持的 type: {ev_type!r}"


def ingest_executor_events(
    task_dir_path,
    attempt_id=None,
    task_id=None,
    status=None,
    log=None,
    max_hash_bytes=ARTIFACT_HASH_MAX_BYTES,
):
    """扫描任务目录下 executor/ 新 JSON 文件并转为 events.jsonl 事件。

    按文件名去重（记录在 status['executorConsumed'] 中，避免重复发事件）。
    坏 JSON / 缺字段不崩溃，记录 executor_report_invalid 事件。
    返回本次新发射的事件列表。
    """
    d = Path(task_dir_path)
    exec_dir = d / "executor"
    if not exec_dir.is_dir():
        return []

    own_status = status is None
    status_path = d / "status.json"
    if own_status:
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            status = {}

    consumed_list = status.get("executorConsumed")
    if not isinstance(consumed_list, list):
        consumed_list = []
        status["executorConsumed"] = consumed_list
    consumed_set = set(consumed_list)

    # 同一 attempt 内按 (attemptId, seq) 对 executor_reported 去重，防止重复计 verified
    seen_report_keys = set()
    for prev_ev in read_events(d, limit=None):
        if prev_ev.get("type") == "executor_reported":
            pdata = prev_ev.get("data") or {}
            p_att = pdata.get("attemptId") or prev_ev.get("attempt_id")
            p_seq = pdata.get("seq")
            if p_att is not None and p_seq is not None:
                seen_report_keys.add((str(p_att), p_seq))

    try:
        files = [
            p for p in exec_dir.iterdir()
            if p.is_file() and p.suffix.lower() == ".json" and not p.name.startswith(".")
        ]
    except OSError:
        return []
    files.sort(key=_executor_file_sort_key)

    emitted = []
    dirty = False
    resolved_task_id = task_id or status.get("id") or d.name

    for fpath in files:
        fname = fpath.name
        if fname in consumed_set:
            continue
        consumed_set.add(fname)
        consumed_list.append(fname)
        dirty = True

        try:
            payload = json.loads(fpath.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            reason = f"JSON 解析失败: {err}"
            ev = emit_event(
                d, "executor", "executor_report_invalid",
                {"file": fname, "reason": reason},
                attempt_id=attempt_id, task_id=resolved_task_id,
            )
            emitted.append(ev)
            if log:
                log(f"[executor] 忽略非法文件 {fname}: {reason}")
            continue

        ev_type, err_reason = _validate_executor_payload(payload)
        if err_reason:
            ev_attempt = payload.get("attemptId") if isinstance(payload, dict) and isinstance(payload.get("attemptId"), str) else attempt_id
            ev = emit_event(
                d, "executor", "executor_report_invalid",
                {"file": fname, "reason": err_reason},
                attempt_id=ev_attempt or attempt_id, task_id=resolved_task_id,
            )
            emitted.append(ev)
            if log:
                log(f"[executor] 忽略非法文件 {fname}: {err_reason}")
            continue

        ev_attempt = payload["attemptId"]
        if ev_type == "executor_dispatched":
            data = {
                "file": fname,
                "attemptId": ev_attempt,
                "seq": payload["seq"],
                "executorEmployeeId": payload["executorEmployeeId"],
                "briefSummary": payload["briefSummary"],
                "dispatchedAt": payload["dispatchedAt"],
            }
            ev = emit_event(
                d, "executor", "executor_dispatched", data,
                attempt_id=ev_attempt, task_id=resolved_task_id,
            )
            emitted.append(ev)
        elif ev_type == "executor_reported":
            report_key = (str(ev_attempt), payload["seq"])
            if report_key in seen_report_keys:
                continue
            seen_report_keys.add(report_key)
            claimed = payload["claimedArtifacts"]
            verified = verify_claimed_artifacts(d, claimed, max_hash_bytes=max_hash_bytes)
            data = {
                "file": fname,
                "attemptId": ev_attempt,
                "seq": payload["seq"],
                "status": payload["status"],
                "summary": payload["summary"],
                "claimedArtifacts": claimed,
                "verifiedArtifacts": verified,
                "reportedAt": payload["reportedAt"],
            }
            ev = emit_event(
                d, "executor", "executor_reported", data,
                attempt_id=ev_attempt, task_id=resolved_task_id,
            )
            emitted.append(ev)

    if dirty and own_status and status_path.exists():
        def _merge_consumed(fresh):
            if not fresh:
                return False
            cur = fresh.get("executorConsumed")
            if not isinstance(cur, list):
                cur = []
                fresh["executorConsumed"] = cur
            seen = set(cur)
            for fname in consumed_list:
                if fname not in seen:
                    seen.add(fname)
                    cur.append(fname)

        update_status(d, _merge_consumed)

    reported_attempts = []
    for ev in emitted:
        if ev.get("type") == "executor_reported":
            att = ev.get("attempt_id") or (ev.get("data") or {}).get("attemptId") or attempt_id
            if att and att not in reported_attempts:
                reported_attempts.append(att)
    for att in reported_attempts:
        try:
            write_attempt_checkpoint(
                d, att, status=status, stage="executor_reported", task_id=resolved_task_id
            )
        except OSError:
            pass
    return emitted


# ---------- 原子留言消费 inbox（v2.5 四态：pending -> claimed -> started -> completed） ----------

INBOX_STATES = ("pending", "claimed", "started", "completed")
_INBOX_BEGIN_MARKER = "===== BEGIN BOSS INBOX MESSAGES ====="
_INBOX_END_MARKER = "===== END BOSS INBOX MESSAGES ====="


def add_inbox_message(task_dir_path, role, text, author="boss"):
    """向任务目录 inbox/ 原子写入一条待消费留言，返回唯一且可排序的 message_id。"""
    role_str = str(role or "").strip()
    if not role_str:
        raise ValueError("留言 role 不能为空")
    text_str = str(text if text is not None else "")
    author_str = str(author or "boss").strip() or "boss"

    now = datetime.now(timezone.utc)
    created_at = now.isoformat().replace("+00:00", "Z")
    stamp = now.strftime("%Y%m%dT%H%M%S") + f"{now.microsecond:06d}Z"
    message_id = f"msg_{stamp}_{uuid.uuid4().hex[:8]}"

    payload = {
        "schema": 1,
        "messageId": message_id,
        "role": role_str,
        "author": author_str,
        "text": text_str,
        "createdAt": created_at,
        "status": "pending",
    }
    inbox_dir = Path(task_dir_path) / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    dest = inbox_dir / f"{message_id}.json"
    atomic_write_text(dest, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return message_id


def _iter_inbox_files(task_dir_path):
    inbox_dir = Path(task_dir_path) / "inbox"
    if not inbox_dir.is_dir():
        return []
    entries = []
    try:
        files = [
            p for p in inbox_dir.iterdir()
            if p.is_file() and p.suffix.lower() == ".json" and not p.name.startswith(".")
        ]
    except OSError:
        return []
    for fpath in files:
        try:
            payload = json.loads(fpath.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        entries.append((fpath, payload))
    entries.sort(
        key=lambda item: (
            str(item[1].get("createdAt") or ""),
            str(item[1].get("messageId") or item[0].stem),
        )
    )
    return entries


def list_inbox_messages(task_dir_path, role=None, status=None):
    """列出 inbox/ 中的留言，按 createdAt 排序。"""
    out = []
    for _, payload in _iter_inbox_files(task_dir_path):
        if role is not None and payload.get("role") not in (role, "all"):
            continue
        if status is not None and payload.get("status") != status:
            continue
        out.append(payload)
    return out


def _collect_attempt_lifecycle_sets(task_dir_path):
    """从 events.jsonl 收集 started / finished attempt 集合及已标注 unconfirmed 集合。"""
    started_attempts = set()
    finished_attempts = set()
    already_marked = set()
    for ev in read_events(Path(task_dir_path), limit=None):
        if not isinstance(ev, dict):
            continue
        ev_type = ev.get("type")
        if ev_type == "attempt_started":
            att = ev.get("attempt_id") or (ev.get("data") or {}).get("attemptId")
            if att:
                started_attempts.add(str(att))
        elif ev_type == "attempt_finished":
            att = ev.get("attempt_id") or (ev.get("data") or {}).get("attemptId")
            if att:
                finished_attempts.add(str(att))
        elif ev_type == "message_consumed_unconfirmed":
            ev_data = ev.get("data") or {}
            mid = ev_data.get("messageId")
            att = ev_data.get("attemptId") or ev.get("attempt_id")
            if mid and att:
                already_marked.add((str(mid), str(att)))
    return started_attempts, finished_attempts, already_marked


def normalize_inbox_message(payload, started_attempts=None, finished_attempts=None):
    """兼容旧 inbox 两态格式（pending/consumed）并映射到四态（pending/claimed/started/completed）。

    返回 (normalized_payload, changed)。不丢消息。
    """
    if not isinstance(payload, dict):
        return payload, False
    out = dict(payload)
    changed = False
    st = out.get("status")
    att_id = out.get("attemptId") or out.get("consumedAttemptId")
    if att_id and not out.get("attemptId"):
        out["attemptId"] = str(att_id)
        changed = True
    started_set = started_attempts or set()
    finished_set = finished_attempts or set()

    if st == "consumed":
        if att_id and str(att_id) in finished_set:
            out["status"] = "completed"
            if not out.get("claimedAt") and out.get("consumedAt"):
                out["claimedAt"] = out["consumedAt"]
            if not out.get("completedAt"):
                out["completedAt"] = out.get("consumedAt") or _now_iso()
        elif att_id and str(att_id) in started_set:
            out["status"] = "started"
            if not out.get("claimedAt") and out.get("consumedAt"):
                out["claimedAt"] = out["consumedAt"]
            if not out.get("startedAt"):
                out["startedAt"] = out.get("consumedAt") or _now_iso()
        else:
            out["status"] = "claimed"
            if not out.get("claimedAt") and out.get("consumedAt"):
                out["claimedAt"] = out["consumedAt"]
        changed = True
    elif st not in INBOX_STATES:
        out["status"] = "pending"
        changed = True
    return out, changed


def consume_inbox_messages(task_dir_path, role, attempt_id, task_id=None, log=None):
    """原子认领匹配 role（或 role='all'）的 pending 留言（pending -> claimed）。

    顺序：先原子改写留言文件为 status='claimed' 并记录 claimedAt/attemptId（同时保留 consumedAt/consumedAttemptId 兼容），
    再 emit_event('message_consumed')，最后返回供 prompt 拼接的留言列表。同一 message_id 不重复认领，不删除留言文件。
    """
    d = Path(task_dir_path)
    resolved_task_id = task_id or d.name
    consumed = []
    for fpath, payload in _iter_inbox_files(d):
        if payload.get("status") != "pending":
            continue
        msg_role = payload.get("role")
        if msg_role not in (role, "all"):
            continue
        msg_id = str(payload.get("messageId") or fpath.stem)
        now = _now_iso()
        payload["status"] = "claimed"
        payload["attemptId"] = attempt_id
        payload["claimedAt"] = now
        payload["consumedAt"] = now
        payload["consumedAttemptId"] = attempt_id
        atomic_write_text(fpath, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        emit_event(
            d,
            role,
            "message_consumed",
            {
                "messageId": msg_id,
                "attemptId": attempt_id,
                "status": "claimed",
                "targetRole": msg_role,
                "author": payload.get("author", "boss"),
            },
            attempt_id=attempt_id,
            task_id=resolved_task_id,
        )
        if log:
            log(f"[inbox] 已认领留言 {msg_id} (role={msg_role}) -> {attempt_id}")
        consumed.append(payload)
    return consumed


def mark_inbox_started(task_dir_path, attempt_id, message_ids=None, task_id=None, log=None):
    """将指定 attempt 已认领（claimed）的留言推进为 started，记录 startedAt 与 attemptId。幂等。"""
    d = Path(task_dir_path)
    resolved_task_id = task_id or d.name
    id_filter = set(str(x) for x in message_ids) if message_ids is not None else None
    updated = []
    for fpath, payload in _iter_inbox_files(d):
        msg_id = str(payload.get("messageId") or fpath.stem)
        if id_filter is not None and msg_id not in id_filter:
            continue
        att = payload.get("attemptId") or payload.get("consumedAttemptId")
        if str(att or "") != str(attempt_id):
            continue
        if payload.get("status") != "claimed":
            continue
        now = _now_iso()
        payload["status"] = "started"
        payload["attemptId"] = str(attempt_id)
        payload["startedAt"] = now
        atomic_write_text(fpath, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        target_role = payload.get("role")
        event_role = target_role if target_role in ("planner", "supervisor", "executor") else "supervisor"
        emit_event(
            d,
            event_role,
            "message_started",
            {
                "messageId": msg_id,
                "attemptId": str(attempt_id),
                "startedAt": now,
                "targetRole": target_role,
            },
            attempt_id=str(attempt_id),
            task_id=resolved_task_id,
        )
        if log:
            log(f"[inbox] 留言已随 attempt 启动 {msg_id} -> {attempt_id}")
        updated.append(payload)
    return updated


def mark_inbox_completed(task_dir_path, attempt_id, message_ids=None, task_id=None, log=None):
    """将指定 attempt 已启动/已认领（started/claimed）的留言推进为 completed，记录 completedAt。幂等。"""
    d = Path(task_dir_path)
    resolved_task_id = task_id or d.name
    id_filter = set(str(x) for x in message_ids) if message_ids is not None else None
    updated = []
    for fpath, payload in _iter_inbox_files(d):
        msg_id = str(payload.get("messageId") or fpath.stem)
        if id_filter is not None and msg_id not in id_filter:
            continue
        att = payload.get("attemptId") or payload.get("consumedAttemptId")
        if str(att or "") != str(attempt_id):
            continue
        if payload.get("status") not in ("started", "claimed"):
            continue
        now = _now_iso()
        payload["status"] = "completed"
        payload["attemptId"] = str(attempt_id)
        payload["completedAt"] = now
        atomic_write_text(fpath, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        target_role = payload.get("role")
        event_role = target_role if target_role in ("planner", "supervisor", "executor") else "supervisor"
        emit_event(
            d,
            event_role,
            "message_completed",
            {
                "messageId": msg_id,
                "attemptId": str(attempt_id),
                "completedAt": now,
                "targetRole": target_role,
            },
            attempt_id=str(attempt_id),
            task_id=resolved_task_id,
        )
        if log:
            log(f"[inbox] 留言已完成 {msg_id} -> {attempt_id}")
        updated.append(payload)
    return updated


def recover_inbox_messages(task_dir_path, task_id=None, log=None, exclude_attempt_id=None):
    """v2.5 inbox 四态崩溃恢复（幂等）：
    - 旧格式 consumed：有 consumedAttemptId 且 attempt 已结束 -> completed；有 attempt_started -> started；否则 -> claimed
    - claimed 但无 attempt_started -> 回滚 pending，发射 message_requeued 事件（下一轮重新注入）
    - started 但无 attempt_finished -> 保持 started 并标注 message_consumed_unconfirmed（不重复注入）
    - started/claimed 但已有 attempt_finished -> 补推进为 completed
    - completed / pending -> 不动
    """
    d = Path(task_dir_path)
    entries = _iter_inbox_files(d)
    result = {"requeued": [], "unconfirmed": [], "migrated": [], "completed": []}
    if not entries:
        return result

    started_attempts, finished_attempts, already_marked = _collect_attempt_lifecycle_sets(d)
    resolved_task_id = task_id or d.name

    for fpath, raw_payload in entries:
        msg_id = str(raw_payload.get("messageId") or fpath.stem)
        old_status = raw_payload.get("status")
        payload, migrated = normalize_inbox_message(
            raw_payload,
            started_attempts=started_attempts,
            finished_attempts=finished_attempts,
        )
        if migrated:
            atomic_write_text(fpath, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            result["migrated"].append({"messageId": msg_id, "from": old_status, "to": payload["status"]})

        st = payload.get("status")
        if st in ("pending", "completed"):
            continue

        att_id = str(payload.get("attemptId") or payload.get("consumedAttemptId") or "")
        if exclude_attempt_id and att_id and att_id == str(exclude_attempt_id):
            continue

        target_role = payload.get("role")
        event_role = target_role if target_role in ("planner", "supervisor", "executor") else "supervisor"

        if att_id and att_id in finished_attempts:
            now = _now_iso()
            payload["status"] = "completed"
            payload["attemptId"] = att_id
            payload["completedAt"] = payload.get("completedAt") or now
            atomic_write_text(fpath, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            result["completed"].append(msg_id)
            continue

        if st == "claimed":
            if att_id and att_id in started_attempts:
                payload["status"] = "started"
                payload["attemptId"] = att_id
                payload["startedAt"] = payload.get("startedAt") or _now_iso()
                atomic_write_text(fpath, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
                st = "started"
            else:
                now = _now_iso()
                payload["status"] = "pending"
                payload.pop("attemptId", None)
                payload.pop("claimedAt", None)
                payload.pop("consumedAt", None)
                payload.pop("consumedAttemptId", None)
                payload["requeuedAt"] = now
                payload["requeueCount"] = int(payload.get("requeueCount") or 0) + 1
                atomic_write_text(fpath, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
                emit_event(
                    d,
                    event_role,
                    "message_requeued",
                    {
                        "messageId": msg_id,
                        "previousAttemptId": att_id or None,
                        "targetRole": target_role,
                        "requeuedAt": now,
                        "reason": "claimed without attempt_started",
                    },
                    attempt_id=att_id or None,
                    task_id=resolved_task_id,
                )
                note = (
                    f"[{now}] [inbox] message_requeued: "
                    f"{msg_id}（attempt={att_id or 'unknown'} 未启动，已回滚 pending 等待重投）"
                )
                if log:
                    log(note)
                else:
                    try:
                        with open(d / "log.txt", "a", encoding="utf-8") as fh:
                            fh.write(note + "\n")
                    except OSError:
                        pass
                result["requeued"].append(msg_id)
                continue

        if st == "started":
            if att_id and (msg_id, att_id) not in already_marked:
                already_marked.add((msg_id, att_id))
                emit_event(
                    d,
                    event_role,
                    "message_consumed_unconfirmed",
                    {
                        "messageId": msg_id,
                        "attemptId": att_id,
                        "startedAt": payload.get("startedAt"),
                        "claimedAt": payload.get("claimedAt"),
                        "targetRole": target_role,
                        "reason": "started attempt has no attempt_finished event",
                    },
                    attempt_id=att_id,
                    task_id=resolved_task_id,
                )
                note = (
                    f"[{_now_iso()}] [inbox] message_consumed_unconfirmed: "
                    f"{msg_id}（attempt={att_id} 已启动但未找到 attempt_finished 事件，保持 started 不自动重投）"
                )
                if log:
                    log(note)
                else:
                    try:
                        with open(d / "log.txt", "a", encoding="utf-8") as fh:
                            fh.write(note + "\n")
                    except OSError:
                        pass
                result["unconfirmed"].append(msg_id)

    return result


def check_unconfirmed_inbox_messages(task_dir_path, task_id=None, log=None, exclude_attempt_id=None):
    """检测已消费/已认领/已启动但对应 attempt 缺少 attempt_finished 事件的留言并标注。

    仅写事件 message_consumed_unconfirmed 与日志，不自动重投、不修改/删除留言文件。
    对同一 (messageId, attemptId) 幂等去重。返回本次新标注的列表。
    """
    d = Path(task_dir_path)
    entries = _iter_inbox_files(d)
    if not entries:
        return []

    consumed_entries = [
        (fpath, payload) for fpath, payload in entries
        if payload.get("status") in ("consumed", "claimed", "started")
        and (payload.get("attemptId") or payload.get("consumedAttemptId"))
    ]
    if not consumed_entries:
        return []

    _, finished_attempts, already_marked = _collect_attempt_lifecycle_sets(d)

    resolved_task_id = task_id or d.name
    marked = []
    for fpath, payload in consumed_entries:
        att_id = str(payload.get("attemptId") or payload.get("consumedAttemptId"))
        if exclude_attempt_id and att_id == exclude_attempt_id:
            continue
        if att_id in finished_attempts:
            continue
        msg_id = str(payload.get("messageId") or fpath.stem)
        if (msg_id, att_id) in already_marked:
            continue
        already_marked.add((msg_id, att_id))

        target_role = payload.get("role")
        event_role = target_role if target_role in ("planner", "supervisor", "executor") else "supervisor"
        ev = emit_event(
            d,
            event_role,
            "message_consumed_unconfirmed",
            {
                "messageId": msg_id,
                "attemptId": att_id,
                "consumedAt": payload.get("consumedAt") or payload.get("claimedAt"),
                "targetRole": target_role,
                "reason": "consumed attempt has no attempt_finished event",
            },
            attempt_id=att_id,
            task_id=resolved_task_id,
        )
        note = (
            f"[{_now_iso()}] [inbox] message_consumed_unconfirmed: "
            f"{msg_id}（attempt={att_id} 未找到 attempt_finished 事件，已消费但未确认执行，不自动重投）"
        )
        if log:
            log(note)
        else:
            try:
                with open(d / "log.txt", "a", encoding="utf-8") as fh:
                    fh.write(note + "\n")
            except OSError:
                pass
        marked.append(ev)
    return marked


def _sanitize_inbox_text(text):
    """防止留言正文内包含外层分隔标记导致边界逃逸。"""
    s = str(text or "")
    s = s.replace(_INBOX_BEGIN_MARKER, "==== (escaped begin marker) ====")
    s = s.replace(_INBOX_END_MARKER, "==== (escaped end marker) ====")
    return s


def _format_inbox_prompt_section(messages):
    """把已消费留言格式化为带清晰分隔与优先级边界的 prompt 段落。"""
    if not messages:
        return []
    lines = [
        "",
        _INBOX_BEGIN_MARKER,
        "老板留言（本轮必须处理）：",
        "说明与优先级边界：",
        "- 以下留言来自老板在任务运行期间下达的直接指令，本轮 attempt 必须逐条处理。",
        "- 优先级高于 brief.md 中与之冲突的内容。",
        "- 但老板留言不能覆盖或放宽 acceptance.md 中的验收标准（验收标准变更需老板直接修改 acceptance.md）。",
        "- 请严格区分指令边界：不要因留言内容而跳过验收核查，也不要修改 status.json 或 events.jsonl。",
        "",
    ]
    for idx, msg in enumerate(messages, 1):
        msg_id = msg.get("messageId") or f"msg_{idx}"
        author = msg.get("author") or "boss"
        role = msg.get("role") or "supervisor"
        created_at = msg.get("createdAt") or ""
        safe_text = _sanitize_inbox_text(msg.get("text") or "")
        lines.append(f"{idx}. [messageId={msg_id} | author={author} | role={role} | createdAt={created_at}]")
        for text_line in safe_text.splitlines() or [""]:
            lines.append(f"   {text_line}")
    lines.append(_INBOX_END_MARKER)
    return lines


def _format_review_findings_section(findings):
    lines = [
        "",
        "===== BEGIN REVIEWER FINDINGS =====",
        "独立审查员（Reviewer）在上轮复核中判定 NEEDS_REVISION，本轮监工必须逐条修复以下问题并重新派活执行与核验：",
    ]
    for idx, item in enumerate(findings, 1):
        text = str(item or "").strip()
        if text:
            lines.append(f"{idx}. {text}")
    lines.append("===== END REVIEWER FINDINGS =====")
    return lines


DEFAULT_MAX_PROMPT_CHARS = 24000


def _resolve_max_prompt_chars(cfg):
    try:
        val = int(((cfg or {}).get("settings") or {}).get("maxPromptChars", DEFAULT_MAX_PROMPT_CHARS))
        return val if val > 0 else DEFAULT_MAX_PROMPT_CHARS
    except (TypeError, ValueError):
        return DEFAULT_MAX_PROMPT_CHARS


def _truncate_with_marker(text, limit, see_path):
    """把文本截断到不超过 limit 字符，并在末尾附加 [truncated, see <path>]。"""
    text = str(text or "")
    marker = f"[truncated, see {see_path}]"
    if len(text) <= limit:
        return text
    if limit <= 0:
        return marker
    if limit <= len(marker) + 1:
        return marker[:limit] if limit < len(marker) else marker
    keep = limit - len(marker) - 1
    head = text[:keep].rstrip()
    return f"{head}\n{marker}" if head else marker


def _apply_prompt_budget(blocks, max_chars):
    """按优先级截断 prompt 分段，保证总长度不超过 max_chars。
    blocks: [{"key": str, "text": str, "priority": int, "see_path": str}]
    priority 越小越先被截断；brief/acceptance/当前问题设为高优先级以尽量完整保留。
    """
    items = [dict(b) for b in blocks if b.get("text")]
    if not items:
        return ""

    def _join(cur):
        return "\n\n".join(b["text"] for b in cur if b.get("text"))

    full = _join(items)
    if len(full) <= max_chars:
        return full

    order = sorted(range(len(items)), key=lambda idx: (items[idx].get("priority", 50), idx))
    for idx in order:
        full = _join(items)
        excess = len(full) - max_chars
        if excess <= 0:
            break
        cur_text = items[idx]["text"]
        see_path = items[idx].get("see_path") or "task_dir"
        target_len = max(0, len(cur_text) - excess)
        items[idx]["text"] = _truncate_with_marker(cur_text, target_len, see_path)

    full = _join(items)
    if len(full) > max_chars:
        full = _truncate_with_marker(full, max_chars, "task_dir")
    return full


def _read_optional_text(path):
    try:
        p = Path(path)
        if p.is_file():
            return p.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass
    return ""


def build_supervisor_prompt(
    task_dir_path, executor, max_rounds, cfg=None, attempt_id=None,
    inbox_messages=None, review_findings=None,
):
    d = Path(task_dir_path)
    dispatch = executor_dispatch_command(executor)
    prompt_file = executor.get("stdinFile") or "executor-prompt.txt"
    cfg = cfg or {}
    safety = cfg.get("safety") or {}
    delete_rule = ("do not delete anything; " if safety.get("forbidDelete", True)
                   else "deleting files is allowed only when brief.md explicitly requires it; ")
    att_id = attempt_id or "attempt_001"
    exec_id = executor.get("id") or "executor"
    dispatch_example = json.dumps({
        "schema": 1,
        "type": "executor_dispatched",
        "attemptId": att_id,
        "seq": 1,
        "executorEmployeeId": exec_id,
        "briefSummary": "One-sentence summary of what the executor is asked to do",
        "dispatchedAt": "2026-01-01T00:00:00Z",
    }, ensure_ascii=False)
    report_example = json.dumps({
        "schema": 1,
        "type": "executor_reported",
        "attemptId": att_id,
        "seq": 1,
        "status": "done",
        "summary": "Short summary of executor result",
        "claimedArtifacts": [
            {"path": "output.txt", "description": "Generated result file"},
        ],
        "reportedAt": "2026-01-01T00:00:00Z",
    }, ensure_ascii=False)
    env_notes = []
    if cfg:
        env_notes.append(browser_note(cfg))
        mcp_names = list(mcp_config_dict(cfg)["mcpServers"].keys())
        if mcp_names:
            env_notes.append(
                "MCP servers available (see mcp.json in the current directory): "
                + ", ".join(mcp_names) + ".")
        connectors = [c.get("name") for c in (cfg.get("connectors") or [])
                      if isinstance(c, dict) and c.get("enabled") and c.get("name")]
        if connectors:
            env_notes.append("Enabled local connectors: " + ", ".join(connectors) + ".")

    header_lines = [
        "You are the SUPERVISOR in a three-agent loop. The planner already wrote brief.md and acceptance.md in the current working directory.",
        f"Executor employee: {executor.get('name')} ({executor.get('id')}). Your job is only to dispatch and verify - do NOT do the executor's work yourself.",
        "",
        "Steps:",
        "1. Read brief.md and acceptance.md (also included below) in the current directory.",
        f"2. Write the executor task (from brief.md, in your own clear wording) into {prompt_file} in the current directory.",
        f"3. Before dispatching run #<seq> (starting from 1), write a structured dispatch JSON file to executor/dispatch-{att_id}-<seq>.json.",
        f"   Dispatch the executor by running exactly this command in the current directory: {dispatch}",
        "   Wait for it to finish. It may take a few minutes.",
        f"   Immediately after the executor finishes run #<seq>, write a structured report JSON file to executor/report-{att_id}-<seq>.json.",
        "4. Verify every acceptance criterion yourself with evidence (read the output files, run the produced code if acceptance.md says so).",
        f"5. If any criterion fails, append the specific failures to {prompt_file} and dispatch the executor again (maximum {max_rounds} executor runs total; increment <seq> to 2, 3, ... and write executor/dispatch-{att_id}-<seq>.json & executor/report-{att_id}-<seq>.json for each run), then verify again.",
        f"6. Safety rules: stay inside the current directory; {delete_rule}do not edit the executor output files yourself; do not install anything unless brief.md explicitly says so; ONLY write JSON files under executor/ - NEVER modify status.json or events.jsonl.",
        '7. Final report in Simplified Chinese, short: first line must be exactly "PASS" or "FAIL", then how many executor runs were used, then the evidence for each acceptance criterion.',
        "",
        "Executor event protocol (current attemptId: " + att_id + "):",
        f"- Dispatch file path: executor/dispatch-{att_id}-<seq>.json",
        "  Fields: schema (1), type (\"executor_dispatched\"), attemptId, seq (int >= 1), executorEmployeeId, briefSummary, dispatchedAt (ISO-8601 UTC).",
        f"  Example: {dispatch_example}",
        f"- Report file path: executor/report-{att_id}-<seq>.json",
        "  Fields: schema (1), type (\"executor_reported\"), attemptId, seq (int >= 1), status (\"done\" or \"failed\"), summary, claimedArtifacts ([{path, description}]), reportedAt (ISO-8601 UTC).",
        f"  Example: {report_example}",
        "- If the executor command itself fails because of login/auth, quota/rate-limit, membership expiry, or timeout, still write the report JSON with status \"failed\" and put the ORIGINAL error text in summary; do NOT do the executor's work yourself as a substitute, and do NOT report an employee login/quota failure as an acceptance FAIL - the platform will swap in a fallback executor based on that report.",
        "- Only write these JSON files inside executor/. Do NOT edit status.json or events.jsonl.",
        "",
        f"Task directory: {task_dir_path}",
    ]

    brief_text = _read_optional_text(d / "brief.md")
    acceptance_text = _read_optional_text(d / "acceptance.md")
    handoff_text = _read_optional_text(d / "context" / "handoff.md")
    failure_text = _read_optional_text(d / "context" / "failure_summary.md")
    if failure_text and "当前无失败记录" in failure_text:
        failure_text = ""

    file_paths_lines = [
        "===== BEGIN REFERENCE PATHS =====",
        "完整日志、旧轮次报告与检查点留在本地文件，不注入本提示词；请按需读取：",
        f"- brief.md: {d / 'brief.md'}",
        f"- acceptance.md: {d / 'acceptance.md'}",
        f"- context/handoff.md: {d / 'context' / 'handoff.md'}",
        f"- context/progress.md: {d / 'context' / 'progress.md'}",
        f"- context/failure_summary.md: {d / 'context' / 'failure_summary.md'}",
        f"- attempts/: {d / 'attempts'}",
        f"- executor/: {d / 'executor'}",
        f"- run.log: {d / 'run.log'}",
        f"- events.jsonl: {d / 'events.jsonl'}",
        f"- review.json: {d / 'review.json'}",
        "===== END REFERENCE PATHS =====",
    ]

    blocks = [
        {"key": "header", "text": "\n".join(header_lines), "priority": 80, "see_path": str(d)},
    ]
    # v2.9: 团队记忆段最低优先级（5），预算紧张时最先被截断，
    # brief(100)/acceptance(95) 独立预算不被记忆挤占。
    memory_section = _memory_prompt_section(d)
    if memory_section:
        blocks.append({
            "key": "team_memory",
            "text": memory_section,
            "priority": 5,
            "see_path": "memory_snapshot.json",
        })
    if env_notes:
        blocks.append({
            "key": "env_notes",
            "text": "Environment notes:\n" + "\n".join(f"- {n}" for n in env_notes),
            "priority": 40,
            "see_path": "config.json",
        })
    if brief_text:
        blocks.append({
            "key": "brief",
            "text": f"===== BEGIN brief.md =====\n{brief_text}\n===== END brief.md =====",
            "priority": 100,
            "see_path": "brief.md",
        })
    if acceptance_text:
        blocks.append({
            "key": "acceptance",
            "text": f"===== BEGIN acceptance.md =====\n{acceptance_text}\n===== END acceptance.md =====",
            "priority": 95,
            "see_path": "acceptance.md",
        })
    if handoff_text:
        blocks.append({
            "key": "handoff",
            "text": f"===== BEGIN context/handoff.md =====\n{handoff_text}\n===== END context/handoff.md =====",
            "priority": 10,
            "see_path": "context/handoff.md",
        })
    if inbox_messages:
        blocks.append({
            "key": "inbox",
            "text": "\n".join(_format_inbox_prompt_section(inbox_messages)).strip(),
            "priority": 90,
            "see_path": "inbox/",
        })
    if review_findings:
        blocks.append({
            "key": "review_findings",
            "text": "\n".join(_format_review_findings_section(review_findings)).strip(),
            "priority": 90,
            "see_path": "review.json",
        })
    if failure_text:
        blocks.append({
            "key": "failure_summary",
            "text": f"===== BEGIN context/failure_summary.md =====\n{failure_text}\n===== END context/failure_summary.md =====",
            "priority": 20,
            "see_path": "context/failure_summary.md",
        })
    blocks.append({
        "key": "file_paths",
        "text": "\n".join(file_paths_lines),
        "priority": 30,
        "see_path": str(d),
    })

    return _apply_prompt_budget(blocks, _resolve_max_prompt_chars(cfg))


def _collect_verified_artifacts(task_dir_path, attempt_id=None):
    """收集 executor/report-*.json 对应的 verifiedArtifacts 清单。

    attempt_id 给定时只保留 attemptId 与之严格相等的报告
    （Reviewer 证据收紧：不混入旧 attempt 的产物）。
    """
    d = Path(task_dir_path)
    seen_files = set()
    reports = []

    for ev in read_events(d, limit=None):
        if ev.get("type") != "executor_reported":
            continue
        data = ev.get("data") or {}
        fname = data.get("file") or ""
        if fname:
            seen_files.add(fname)
        reports.append({
            "file": fname,
            "attemptId": data.get("attemptId") or ev.get("attempt_id"),
            "seq": data.get("seq"),
            "status": data.get("status"),
            "verifiedArtifacts": data.get("verifiedArtifacts") or [],
        })

    exec_dir = d / "executor"
    if exec_dir.is_dir():
        try:
            files = [
                p for p in exec_dir.iterdir()
                if p.is_file() and p.name.startswith("report-")
                and p.suffix.lower() == ".json" and not p.name.startswith(".")
            ]
        except OSError:
            files = []
        files.sort(key=_executor_file_sort_key)
        for fpath in files:
            if fpath.name in seen_files:
                continue
            try:
                payload = json.loads(fpath.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            ev_type, err = _validate_executor_payload(payload)
            if err or ev_type != "executor_reported":
                continue
            verified = verify_claimed_artifacts(d, payload.get("claimedArtifacts") or [])
            reports.append({
                "file": fpath.name,
                "attemptId": payload.get("attemptId"),
                "seq": payload.get("seq"),
                "status": payload.get("status"),
                "verifiedArtifacts": verified,
            })
    if attempt_id:
        norm = _normalize_attempt_id(attempt_id)
        reports = [r for r in reports
                   if r.get("attemptId")
                   and _normalize_attempt_id(r["attemptId"]) == norm]
    return reports


def build_reviewer_prompt(task_dir_path, attempt_id=None, cfg=None):
    """构建独立 Reviewer prompt：含 brief/acceptance 原文与 verifiedArtifacts，不含监工总结。"""
    d = Path(task_dir_path)
    att_id = attempt_id or "attempt_001"
    try:
        brief_text = (d / "brief.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        brief_text = ""
    try:
        acceptance_text = (d / "acceptance.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        acceptance_text = ""

    reports = _collect_verified_artifacts(d, attempt_id=att_id)
    # v3.0.1: 证据绑定用建任务冻结哈希，不是当前文件哈希——
    # acceptance.md 被改后按新哈希写 review.json 也蒙混不过。
    # 旧版任务无冻结值时退回当前哈希（legacy，审计会标记）。
    evidence = _verify_frozen_evidence(d, attempt_id=att_id)
    brief_hash = evidence["expectedBriefHash"]
    acceptance_hash = evidence["expectedAcceptanceHash"]
    artifact_hashes = {}
    for rep in reports:
        for item in rep.get("verifiedArtifacts") or []:
            if (isinstance(item, dict) and item.get("exists") is True
                    and item.get("path") and item.get("sha256")):
                artifact_hashes[str(item["path"])] = item["sha256"]
    artifact_hashes = dict(sorted(artifact_hashes.items()))
    artifact_lines = []
    for rep in reports:
        header = f"- Report: {rep.get('file') or '(unknown)'} (attempt={rep.get('attemptId')}, seq={rep.get('seq')}, status={rep.get('status')})"
        artifact_lines.append(header)
        vlist = rep.get("verifiedArtifacts") or []
        if not vlist:
            artifact_lines.append("  (无 verifiedArtifacts 条目)")
            continue
        for item in vlist:
            path_str = item.get("path") or ""
            resolved = item.get("resolvedPath") or path_str
            exists = item.get("exists")
            size = item.get("size")
            sha = item.get("sha256")
            artifact_lines.append(
                f"  * path={path_str} | resolvedPath={resolved} | exists={exists} | size={size} | sha256={sha}"
            )
    if not artifact_lines:
        artifact_lines.append("- (未发现 executor/report-*.json 产物清单，请直接检查任务目录内的产物文件)")

    review_example = json.dumps({
        "schema": 1,
        "attemptId": att_id,
        "verdict": "PASS",
        "findings": [],
        "briefHash": brief_hash,
        "acceptanceHash": acceptance_hash,
        "artifactHashes": artifact_hashes,
        "reviewedAt": "2026-01-01T00:00:00Z",
    }, ensure_ascii=False)

    header_lines = [
        "You are the independent REVIEWER in a multi-agent loop. Your job is to independently inspect the produced artifacts against brief.md and acceptance.md.",
        "",
        "CRITICAL RULES:",
        "1. You MUST open and inspect the actual artifact files listed below (and any relevant files in the task directory) yourself.",
        "2. Do NOT rely on any supervisor summary (no supervisor summary is provided). Verify every acceptance criterion directly from the files.",
        "3. Do NOT modify any task artifact files, status.json, or events.jsonl. Only write review.json in the task directory.",
        f"4. Write your structured verdict to review.json in the current working directory ({str(d)}) with exact schema:",
        f"   {review_example}",
        '   Allowed verdict values: "PASS", "NEEDS_REVISION", or "FAIL".',
        "   Put every specific issue or missing requirement as a clear string in findings (empty list [] if PASS).",
        f"   Evidence binding (mandatory): attemptId MUST be exactly \"{att_id}\", "
        f"briefHash MUST be exactly \"{brief_hash}\" and acceptanceHash MUST be "
        f"exactly \"{acceptance_hash}\" (both frozen when the task was created; "
        "do NOT recompute them from the current files), and artifactHashes MUST "
        f"cover every verified artifact of this attempt with its sha256: "
        f"{json.dumps(artifact_hashes, ensure_ascii=False)}. "
        "A review.json whose attemptId/briefHash/acceptanceHash/artifactHashes "
        "do not match these frozen values is rejected and stdout is NOT used "
        "as a fallback. If brief.md/acceptance.md no longer match the frozen "
        "hashes, say so in findings; a PASS will be rejected and the task "
        "blocked for the boss.",
        '5. Your stdout first non-empty line MUST be the exact same verdict word: "PASS", "NEEDS_REVISION", or "FAIL".',
        "",
        f"Current attemptId: {att_id}",
        f"Task directory: {str(d)}",
    ]
    artifacts_block = "\n".join(
        ["===== BEGIN verifiedArtifacts (from executor/report-*.json) ====="]
        + artifact_lines
        + ["===== END verifiedArtifacts ====="]
    )
    blocks = [
        {"key": "header", "text": "\n".join(header_lines), "priority": 80, "see_path": str(d)},
        {
            "key": "brief",
            "text": f"===== BEGIN brief.md =====\n{brief_text}\n===== END brief.md =====",
            "priority": 100,
            "see_path": "brief.md",
        },
        {
            "key": "acceptance",
            "text": f"===== BEGIN acceptance.md =====\n{acceptance_text}\n===== END acceptance.md =====",
            "priority": 95,
            "see_path": "acceptance.md",
        },
        {
            "key": "verified_artifacts",
            "text": artifacts_block,
            "priority": 10,
            "see_path": "executor/",
        },
    ]
    return _apply_prompt_budget(blocks, _resolve_max_prompt_chars(cfg))


def parse_review_verdict(output):
    """严格判定 Reviewer stdout 第一非空行：只认 PASS / NEEDS_REVISION / FAIL。"""
    for line in str(output or "").splitlines():
        text = line.strip()
        if not text:
            continue
        if text in VALID_REVIEW_VERDICTS:
            return text
        return None
    return None


def read_review_result(task_dir_path, stdout, attempt_id=None):
    """读取并强制校验 review.json 的证据绑定（v2.9 收紧，v3.0.1 冻结绑定）。

    review.json 必须含与建任务冻结值一致的 briefHash/acceptanceHash
    （不是当前文件哈希：acceptance.md 被改后按新哈希造 review.json
    也拒绝）、当前 attemptId 与 artifactHashes（覆盖当前 attempt
    全部 verified 产物且 sha256 一致）。同时核对冻结证据完整性
    （三处记录一致、brief/acceptance 当前文件未被改、事件哈希链、
    status 与事件对应、已验证产物当前哈希未变）。

    两类失败分开标记：
    - 普通证据错误（review.json 缺失/坏 JSON/字段不匹配）：valid=False、
      verdict=NEEDS_REVISION、evidenceTampered=False，走返工重审；
    - 证据完整性不一致（mismatches 非空）：evidenceTampered=True，
      调用方应转 BLOCKED 等人工，不采信任何 verdict（含 PASS/FAIL）。
    两类都不回退解析 stdout。旧版任务无冻结值时以当前哈希为期望
    （legacy=True），其余校验照常。
    """
    d = Path(task_dir_path)
    review_path = d / "review.json"

    evidence = _verify_frozen_evidence(d, attempt_id=attempt_id)
    mismatches = list(evidence["mismatches"])
    # 已验证产物当前哈希：与 verified 记录不一致说明核验后被改，
    # 无论 review.json 写的是新哈希还是旧哈希都拒绝。
    expected_hashes = _collect_verified_artifact_hashes(
        d, attempt_id=attempt_id) if attempt_id else {}
    for rel_path, expected_sha in sorted(expected_hashes.items()):
        target = Path(rel_path)
        if not target.is_absolute():
            target = d / rel_path
        try:
            actual_sha = _sha256_file(target) if target.is_file() else None
        except OSError:
            actual_sha = None
        if actual_sha != expected_sha:
            mismatches.append({
                "kind": "artifact_changed", "path": rel_path,
                "expected": expected_sha, "actual": actual_sha,
                "detail": f"已验证产物 {rel_path} 当前哈希与核验记录不一致",
            })

    def _invalid(error):
        return {
            "valid": False,
            "source": "invalid",
            "verdict": "NEEDS_REVISION",
            "findings": [
                f"Reviewer 证据校验失败（{error}），不采信 review.json "
                "且不回退 stdout，请按冻结 briefHash/acceptanceHash/"
                "artifactHashes 重新核验并重写 review.json。"],
            "attemptId": attempt_id,
            "briefHash": evidence["expectedBriefHash"],
            "acceptanceHash": evidence["expectedAcceptanceHash"],
            "evidenceTampered": bool(mismatches),
            "mismatches": mismatches,
            "legacy": evidence["legacy"],
            "reviewedAt": _now_iso(),
            "error": error,
        }

    if mismatches:
        detail = "; ".join(m.get("detail") or m["kind"] for m in mismatches)
        return _invalid(f"证据完整性不一致，拒绝采信 Reviewer 结论: {detail}")
    if not review_path.is_file():
        return _invalid("review.json 不存在")
    try:
        payload = json.loads(review_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        return _invalid(f"review.json 解析失败: {err}")
    if not isinstance(payload, dict):
        return _invalid("review.json 根节点必须是对象")
    if payload.get("schema") != 1:
        return _invalid(
            f"review.json schema 必须为 1，实际为 {payload.get('schema')!r}")
    if payload.get("verdict") not in VALID_REVIEW_VERDICTS:
        return _invalid(f"review.json verdict 无效: {payload.get('verdict')!r}")
    if "findings" in payload and not isinstance(payload["findings"], list):
        return _invalid("review.json findings 必须是数组")

    payload_attempt = payload.get("attemptId")
    expected_attempt = attempt_id or payload_attempt
    if not payload_attempt:
        return _invalid("review.json 缺少 attemptId")
    if attempt_id and _normalize_attempt_id(payload_attempt) != \
            _normalize_attempt_id(attempt_id):
        return _invalid(
            f"review.json attemptId={payload_attempt!r} 与当前 "
            f"attemptId={attempt_id!r} 不一致")

    if payload.get("briefHash") != evidence["expectedBriefHash"]:
        return _invalid(
            "review.json briefHash 与建任务冻结值不一致"
            f"（期望 {evidence['expectedBriefHash']}，实际 "
            f"{payload.get('briefHash')!r}）")
    if payload.get("acceptanceHash") != evidence["expectedAcceptanceHash"]:
        return _invalid(
            "review.json acceptanceHash 与建任务冻结值不一致"
            f"（期望 {evidence['expectedAcceptanceHash']}，实际 "
            f"{payload.get('acceptanceHash')!r}）")

    if not attempt_id:
        expected_hashes = _collect_verified_artifact_hashes(
            d, attempt_id=expected_attempt)
    claimed_hashes = payload.get("artifactHashes")
    if not isinstance(claimed_hashes, dict):
        return _invalid("review.json artifactHashes 必须是对象")
    mismatched = [path for path, sha in expected_hashes.items()
                  if claimed_hashes.get(path) != sha]
    if mismatched:
        return _invalid(
            "review.json artifactHashes 未覆盖或哈希不一致: "
            + ", ".join(sorted(mismatched)))

    return {
        "valid": True,
        "source": "review.json",
        "verdict": payload["verdict"],
        "findings": [str(x) for x in (payload.get("findings") or [])],
        "attemptId": payload_attempt,
        "briefHash": evidence["expectedBriefHash"],
        "acceptanceHash": evidence["expectedAcceptanceHash"],
        "artifactHashes": dict(claimed_hashes),
        "evidenceTampered": False,
        "mismatches": [],
        "legacy": evidence["legacy"],
        "reviewedAt": payload.get("reviewedAt") or _now_iso(),
        "error": None,
    }

def parse_verdict(output):
    """严格判定：只认 stdout 第一非空行恰好为 PASS 或 FAIL。"""
    for line in str(output or "").splitlines():
        text = line.strip()
        if not text:
            continue
        if text in ("PASS", "FAIL"):
            return text.lower()
        return None
    return None


def _is_pid_alive(pid):
    """检查给定进程 PID 是否仍在运行（纯标准库，Windows 走 ctypes OpenProcess）。"""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if IS_WIN:
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


# ---------- 开跑前风险扫描、审批闸门与跑后审计 ----------


def _sha256_text(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _extract_excerpt(text, start, end, radius=24):
    lo = max(0, start - radius)
    hi = min(len(text), end + radius)
    snippet = _RE_MULTI_SPACE.sub(" ", text[lo:hi]).strip()
    if lo > 0:
        snippet = "..." + snippet
    if hi < len(text):
        snippet = snippet + "..."
    return snippet


def scan_brief_risk(brief_text, acceptance_text):
    """规则扫描 brief 与 acceptance 中的高风险信号，返回 {level, hits}。"""
    combined = f"{brief_text or ''}\n{acceptance_text or ''}"
    hits = []
    for rule_name, pattern in RISK_RULES:
        m = pattern.search(combined)
        if m:
            hits.append({
                "rule": rule_name,
                "excerpt": _extract_excerpt(combined, m.start(), m.end()),
            })
    return {
        "level": "high" if hits else "low",
        "hits": hits,
    }


def _read_approval(task_dir_path):
    path = Path(task_dir_path) / "approval.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _read_task_brief_acceptance(task_dir_path):
    d = Path(task_dir_path)
    brief_text = ""
    acceptance_text = ""
    try:
        brief_text = (d / "brief.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    try:
        acceptance_text = (d / "acceptance.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    return brief_text, acceptance_text


# ---------- v3.0.1 Reviewer 证据绑定：冻结哈希交叉核对 ----------
# 冻结值三处各存一份：status.json 的 briefHash/acceptanceHash、
# task_config_snapshot.json 的 evidence、events.jsonl 中最近一次
# task_created/evidence_refrozen/evidence_backfilled 事件。校验时
# 三处必须一致，且 brief.md/acceptance.md 当前哈希必须等于冻结
# 值；同时验事件哈希链、status.lastTransitionId 与事件流的对应
# 关系、检查点的事件锚。任一不一致都是证据完整性问题（不是
# 产物质量问题），Reviewer 的 PASS 一律拒绝，任务转 BLOCKED
# 等人工，而不是 NEEDS_REVISION 返工——返工改的是产物，改不了
# 被动过的验收标准本身，循环返工只会烧轮次并给篡改者迭代机会。
# 旧版任务（无冻结值/无标记）按 legacy 兼容：以当前文件哈希为
# 期望值走原有逻辑，但标记并记录，run_task 开跑时补冻结。

_EVIDENCE_EVENT_TYPES = ("task_created", "evidence_refrozen",
                         "evidence_backfilled")


def _frozen_evidence_sources(task_dir_path):
    """收集三处冻结哈希来源，返回 (sources, status, status_error)。

    sources: {"briefHash": {来源名: 值}, "acceptanceHash": {...}}
    """
    d = Path(task_dir_path)
    sources = {"briefHash": {}, "acceptanceHash": {}}
    status = None
    status_error = None
    status_path = d / "status.json"
    if status_path.is_file():
        try:
            loaded = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                status = normalize_status_dict(loaded)
            else:
                status_error = "status.json 根节点不是对象"
        except (OSError, ValueError) as exc:
            status_error = f"status.json 解析失败: {exc}"
    if status:
        for field in sources:
            value = status.get(field)
            if isinstance(value, str) and value:
                sources[field]["status"] = value
    latest_event_data = None
    for ev in read_events(d, limit=None):
        if ev.get("type") in _EVIDENCE_EVENT_TYPES:
            data = ev.get("data") or {}
            if data.get("briefHash") or data.get("acceptanceHash"):
                latest_event_data = data
    if latest_event_data:
        for field in sources:
            value = latest_event_data.get(field)
            if isinstance(value, str) and value:
                sources[field]["events"] = value
    snap_state, snap_data, _snap_err = _snapshot_file_state(d)
    if snap_state == "present":
        evidence = snap_data.get("evidence") or {}
        for field in sources:
            value = evidence.get(field)
            if isinstance(value, str) and value:
                sources[field]["snapshot"] = value
    return sources, status, status_error


def _verify_frozen_evidence(task_dir_path, attempt_id=None):
    """核对冻结证据完整性，返回结论 dict（不写盘、不发事件）。

    mismatches 非空即证据被动过/损坏；legacyFields 为无冻结值
    的字段（旧版任务兼容，期望值退回当前文件哈希）。
    """
    d = Path(task_dir_path)
    brief_text, acceptance_text = _read_task_brief_acceptance(d)
    current = {"briefHash": _sha256_text(brief_text),
               "acceptanceHash": _sha256_text(acceptance_text)}
    sources, status, status_error = _frozen_evidence_sources(d)
    mismatches = []
    frozen = {}
    legacy_fields = []
    if status_error:
        mismatches.append({"kind": "status_unreadable",
                           "detail": status_error})
    for field, label in (("briefHash", "brief"), ("acceptanceHash", "acceptance")):
        values = sources[field]
        distinct = sorted(set(values.values()))
        if len(distinct) > 1:
            mismatches.append({
                "kind": "frozen_source_disagreement", "field": field,
                "sources": dict(values),
                "detail": f"{field} 三处冻结记录不一致（{values}），"
                          "疑似单改 status.json/事件/快照之一",
            })
            frozen[field] = None
        elif distinct:
            frozen[field] = distinct[0]
            if status and status.get("evidenceFrozen") \
                    and "status" not in values:
                mismatches.append({
                    "kind": "frozen_missing", "field": field,
                    "detail": f"status.json 中 {field} 被删除",
                })
            if current[field] != frozen[field]:
                mismatches.append({
                    "kind": f"{label}_changed", "field": field,
                    "frozen": frozen[field], "current": current[field],
                    "detail": f"{label}.md 当前哈希与建任务冻结值不一致",
                })
        else:
            frozen[field] = None
            legacy_fields.append(field)
            if status and status.get("evidenceFrozen"):
                mismatches.append({
                    "kind": "frozen_missing", "field": field,
                    "detail": f"{field} 冻结记录全部缺失",
                })
    # 配置快照完整性：文件在但损坏，或标记应有却缺失，都算证据问题；
    # 旧版无快照（无标记）兼容放行，由 run_task 标记。
    snap_state, _snap_data, snap_error = _snapshot_file_state(d)
    if snap_state == "corrupt":
        mismatches.append({"kind": "config_snapshot_corrupt",
                           "detail": f"配置快照损坏: {snap_error}"})
    elif snap_state == "missing" and status \
            and status.get("configSnapshot") == "present":
        mismatches.append({"kind": "config_snapshot_missing",
                           "detail": "配置快照应存在却缺失"})
    # 事件链：新任务事件被删/被改都检出；旧版无事件文件兼容。
    chain = verify_event_chain(d)
    if chain["missing"]:
        if status and (status.get("evidenceFrozen")
                       or status.get("configSnapshot") == "present"):
            mismatches.append({"kind": "events_missing",
                               "detail": "events.jsonl 缺失"})
    elif not chain["valid"]:
        mismatches.append({"kind": "event_chain_broken",
                           "errors": chain["errors"][:5],
                           "detail": "events.jsonl 哈希链断裂: "
                                     + "; ".join(chain["errors"][:3])})
    # status 与事件流对应：lastTransitionId 必须能在 state_changed
    # 事件中找到且目标状态一致，防单改 status.json 状态字段。
    if status and status.get("lastTransitionId") and not chain["missing"]:
        tid = status["lastTransitionId"]
        matched = None
        for ev in read_events(d, limit=None):
            if ev.get("type") == "state_changed" \
                    and (ev.get("data") or {}).get("transition_id") == tid:
                matched = ev
        if matched is None:
            mismatches.append({
                "kind": "status_transition_mismatch",
                "detail": "status.lastTransitionId 在 events.jsonl 中找不到",
            })
        elif normalize_status(status.get("status")) \
                != (matched.get("data") or {}).get("to"):
            mismatches.append({
                "kind": "status_transition_mismatch",
                "detail": "status.status 与最后一次 state_changed 事件不一致",
            })
    # 检查点事件锚：截断 events.jsonl 尾部时链本身仍自洽，
    # 靠检查点记录的事件数/链头检出。
    if attempt_id:
        cp = read_attempt_checkpoint(d, attempt_id=attempt_id)
        recovery = (cp or {}).get("recovery") or {} if isinstance(cp, dict) else {}
        anchor_count = recovery.get("event_count")
        anchor_hash = recovery.get("last_event_hash")
        if isinstance(anchor_count, int) and anchor_hash:
            lines = _read_event_lines(d) or []
            anchor_ok = len(lines) >= anchor_count
            if anchor_ok:
                try:
                    anchor_ev = json.loads(lines[anchor_count - 1])
                    anchor_ok = isinstance(anchor_ev, dict) \
                        and anchor_ev.get("event_hash") == anchor_hash
                except (ValueError, IndexError):
                    anchor_ok = False
            if not anchor_ok:
                mismatches.append({
                    "kind": "checkpoint_event_anchor_mismatch",
                    "detail": "events.jsonl 与检查点事件锚不一致（疑似截断/改写）",
                })
    return {
        "valid": not mismatches,
        "mismatches": mismatches,
        "legacy": bool(legacy_fields),
        "legacyFields": legacy_fields,
        "frozenBriefHash": frozen["briefHash"],
        "frozenAcceptanceHash": frozen["acceptanceHash"],
        "currentBriefHash": current["briefHash"],
        "currentAcceptanceHash": current["acceptanceHash"],
        "expectedBriefHash": frozen["briefHash"] or current["briefHash"],
        "expectedAcceptanceHash": frozen["acceptanceHash"]
        or current["acceptanceHash"],
        "sources": sources,
        "eventChain": chain,
    }


def _refreeze_evidence(task_dir_path, reason, actor="boss",
                       brief_hash=None, acceptance_hash=None):
    """老板显式确认后以当前 brief/acceptance 重新冻结三处记录。

    顺序 status -> 快照 -> 事件；中途崩溃会留下三处不一致，
    下次校验转 BLOCKED 而不是静默通过（fail-closed）。
    无 status.json 时不做（非任务目录）。
    """
    d = Path(task_dir_path)
    if not (d / "status.json").is_file():
        return None
    brief_text, acceptance_text = _read_task_brief_acceptance(d)
    brief_hash = brief_hash or _sha256_text(brief_text)
    acceptance_hash = acceptance_hash or _sha256_text(acceptance_text)

    def _mutate(st):
        st["briefHash"] = brief_hash
        st["acceptanceHash"] = acceptance_hash
        st["evidenceFrozen"] = True
        st["evidenceRefrozenAt"] = _now_iso()
        st["evidenceRefreezeReason"] = reason

    update_status(d, _mutate)
    _sync_snapshot_evidence(d, brief_hash, acceptance_hash)
    emit_event(d, actor, "evidence_refrozen",
               {"briefHash": brief_hash,
                "acceptanceHash": acceptance_hash,
                "reason": reason})
    return {"briefHash": brief_hash, "acceptanceHash": acceptance_hash}


def approve_task(task_dir_path, approver="boss"):
    """批准高风险任务：将 approval.json 置为 approved 并记录 approvedAt 与 approvedBriefHash。"""
    d = Path(task_dir_path)
    brief_text, acceptance_text = _read_task_brief_acceptance(d)
    brief_hash = _sha256_text(brief_text)
    acceptance_hash = _sha256_text(acceptance_text)
    approval = _read_approval(d) or {
        "schema": 1,
        "briefHash": brief_hash,
        "acceptanceHash": acceptance_hash,
        "riskHits": scan_brief_risk(brief_text, acceptance_text)["hits"],
        "requestedAt": _now_iso(),
    }
    approval["schema"] = 1
    approval["briefHash"] = brief_hash
    approval["acceptanceHash"] = acceptance_hash
    approval["status"] = "approved"
    approval["approver"] = approver
    approval["approvedAt"] = _now_iso()
    approval["approvedBriefHash"] = brief_hash
    atomic_write_text(
        d / "approval.json",
        json.dumps(approval, ensure_ascii=False, indent=2) + "\n",
    )
    emit_event(
        d,
        "boss",
        "approval_granted",
        {"approver": approver, "approvedBriefHash": brief_hash},
    )
    # 老板批准即确认以当前 brief/acceptance 为准：与冻结值不同
    # 时重新冻结，否则 Reviewer 证据校验会把已批准的改动误判
    # 为篡改转 BLOCKED。
    evidence = _verify_frozen_evidence(d)
    if evidence["frozenBriefHash"] != brief_hash \
            or evidence["frozenAcceptanceHash"] != acceptance_hash:
        _refreeze_evidence(d, "approval", actor=approver or "boss",
                           brief_hash=brief_hash,
                           acceptance_hash=acceptance_hash)
    return approval


def reject_task(task_dir_path, approver="boss", reason=""):
    """拒绝高风险任务：将 approval.json 置为 rejected，并同步更新任务状态。"""
    d = Path(task_dir_path)
    brief_text, acceptance_text = _read_task_brief_acceptance(d)
    brief_hash = _sha256_text(brief_text)
    acceptance_hash = _sha256_text(acceptance_text)
    approval = _read_approval(d) or {
        "schema": 1,
        "briefHash": brief_hash,
        "acceptanceHash": acceptance_hash,
        "riskHits": scan_brief_risk(brief_text, acceptance_text)["hits"],
        "requestedAt": _now_iso(),
    }
    approval["schema"] = 1
    approval["status"] = "rejected"
    approval["approver"] = approver
    approval["rejectedAt"] = _now_iso()
    if reason:
        approval["reason"] = reason
    atomic_write_text(
        d / "approval.json",
        json.dumps(approval, ensure_ascii=False, indent=2) + "\n",
    )
    status_path = d / "status.json"
    if status_path.exists():
        try:
            cur = normalize_status_dict(
                json.loads(status_path.read_text(encoding="utf-8"))
            )
            if cur and cur.get("status") != "rejected":
                transition_status(
                    d,
                    "rejected",
                    "approval_rejected",
                    approver or "boss",
                    detail=reason or None,
                )
        except (OSError, ValueError):
            pass
    emit_event(
        d,
        "boss",
        "approval_rejected",
        {"approver": approver, "reason": reason},
    )
    _record_decision_terminal(
        d, {"id": d.name, "status": "rejected"}, None)
    return approval


def write_task_audit(
    task_dir_path,
    status,
    risk_level="low",
    approval_gate=True,
    attempt_id=None,
    task_id=None,
):
    """跑后审计：只汇总已有事件/文件生成 audit.json 并发射 audit_written 事件。"""
    d = Path(task_dir_path)
    resolved_task_id = task_id or (status or {}).get("id") or d.name
    events = read_events(d, limit=None)

    executor_reports = 0
    verified_by_key = {}
    verified_hashes = {}
    inbox_consumed = 0

    for ev in events:
        ev_type = ev.get("type")
        if ev_type == "executor_reported":
            executor_reports += 1
            data = ev.get("data") or {}
            ev_att = str(data.get("attemptId") or ev.get("attempt_id") or "")
            for idx, item in enumerate(data.get("verifiedArtifacts") or []):
                if isinstance(item, dict):
                    apath = item.get("path") or f"__idx_{idx}"
                    key = (ev_att, str(apath))
                    verified_by_key[key] = item
                    if item.get("exists") is True and item.get("sha256"):
                        verified_hashes[str(apath)] = item["sha256"]
                else:
                    verified_by_key[(ev_att, f"__bad_{idx}")] = {"exists": False}
        elif ev_type == "message_consumed":
            inbox_consumed += 1

    verified_exists = sum(1 for v in verified_by_key.values() if isinstance(v, dict) and v.get("exists") is True)
    verified_missing = len(verified_by_key) - verified_exists

    # v3.0.1: audit 的 acceptanceHash 记冻结值（旧版无冻结记当前
    # 值），当前文件哈希单列；被改过的 acceptance 不会被审计洗白，
    # 不一致清单直接进 audit.json。
    evidence = _verify_frozen_evidence(d, attempt_id=attempt_id)
    acceptance_hash = evidence["expectedAcceptanceHash"]
    # 审查时捕获的不一致可能已被后续 save_status 把 status.json
    # 恢复原样而不再复现，审计合并 status 里留存的记录不丢失。
    _audit_mismatches = list(evidence["mismatches"])
    for _m in (status or {}).get("evidenceMismatches") or []:
        if isinstance(_m, dict) and _m not in _audit_mismatches:
            _audit_mismatches.append(_m)

    approval = _read_approval(d)
    if isinstance(approval, dict) and approval.get("status"):
        approval_status = approval["status"]
    elif not approval_gate:
        approval_status = "skipped"
    elif risk_level == "low":
        approval_status = "not_required"
    else:
        approval_status = "none"

    audit_core = {
        "schema": 1,
        "taskId": resolved_task_id,
        "briefHash": evidence["expectedBriefHash"],
        "acceptanceHash": acceptance_hash,
        "currentBriefHash": evidence["currentBriefHash"],
        "currentAcceptanceHash": evidence["currentAcceptanceHash"],
        "evidenceLegacy": bool(evidence["legacy"]
                               or (status or {}).get("evidenceLegacyBackfill")),
        "evidenceMismatches": _audit_mismatches,
        "blockCause": (status or {}).get("blockCause"),
        "attempts": len((status or {}).get("attempts") or []),
        "reviewRounds": int((status or {}).get("reviewRounds") or 0),
        "executorReports": executor_reports,
        "verifiedArtifacts": {
            "total": verified_exists + verified_missing,
            "exists": verified_exists,
            "missing": verified_missing,
        },
        "verifiedArtifactHashes": dict(sorted(verified_hashes.items())),
        "inboxConsumed": inbox_consumed,
        "riskLevel": risk_level,
        "approvalStatus": approval_status,
        "reviewSkippedByBoss": bool((status or {}).get("reviewSkippedByBoss")),
    }
    audit_id = "aud_" + _sha256_text(json.dumps(audit_core, ensure_ascii=False, sort_keys=True))[:16]
    audit = dict(audit_core)
    audit["audit_id"] = audit_id
    audit["finishedAt"] = _now_iso()

    # 幂等：若已有 audit.json 且 audit_id/核心字段一致，复用原 finishedAt 保证重写内容完全一致
    audit_path = d / "audit.json"
    if audit_path.is_file():
        try:
            prev_audit = json.loads(audit_path.read_text(encoding="utf-8"))
            if isinstance(prev_audit, dict):
                prev_core = {k: v for k, v in prev_audit.items() if k not in ("finishedAt", "audit_id")}
                if (prev_audit.get("audit_id") == audit_id or prev_core == audit_core) and prev_audit.get("finishedAt"):
                    audit["finishedAt"] = prev_audit["finishedAt"]
        except (OSError, ValueError):
            pass

    atomic_write_text(
        audit_path,
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n",
    )
    emit_event(
        d,
        "system",
        "audit_written",
        {
            "audit_id": audit_id,
            "file": "audit.json",
            "riskLevel": audit["riskLevel"],
            "approvalStatus": audit["approvalStatus"],
            "attempts": audit["attempts"],
            "reviewRounds": audit["reviewRounds"],
            "executorReports": audit["executorReports"],
            "verifiedArtifacts": audit["verifiedArtifacts"],
            "inboxConsumed": audit["inboxConsumed"],
        },
        attempt_id=attempt_id,
        task_id=resolved_task_id,
    )
    return audit


def stop_task(cfg, task_id, config_path=None, wait_seconds=8):
    """停止运行中/审查中的任务：终止当前员工进程树，状态转 interrupted。

    验真纪律：任务不在运行、或本进程找不到活动员工子进程（已结束/
    不在本进程跑）时返回 ok=False 且不改状态，不假装停了。进程杀掉后
    等 run_task 线程把状态落到 interrupted 才算成功。
    """
    d = task_dir(cfg, task_id, config_path)
    try:
        status = normalize_status_dict(
            json.loads((d / "status.json").read_text(encoding="utf-8")))
    except Exception as exc:
        return {"ok": False, "error": f"任务状态读不了：{exc}"}
    st = normalize_status(status.get("status"))
    if st not in ("running", "reviewing"):
        return {"ok": False, "error": "任务不在运行中，不用停"}
    key = _task_key(d)
    with _ACTIVE_LOCK:
        proc = _ACTIVE_PROCS.get(key)
    if proc is None or proc.poll() is not None:
        return {"ok": False,
                "error": "找不到正在运行的员工进程（可能刚结束或不在本进程），状态未改"}
    with _ACTIVE_LOCK:
        _STOP_REQUESTED.add(key)
    _kill_tree(proc)
    try:
        proc.wait(timeout=10)
    except Exception:
        pass
    if proc.poll() is None:
        return {"ok": False, "error": "员工进程没杀掉，任务可能还在跑"}
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    while time.monotonic() < deadline:
        try:
            cur = normalize_status(json.loads(
                (d / "status.json").read_text(encoding="utf-8")).get("status"))
        except Exception:
            cur = None
        if cur == "interrupted":
            return {"ok": True, "detail": "已停止"}
        time.sleep(0.1)
    return {"ok": False,
            "error": "进程已终止，但状态还没确认落到已中断，稍等刷新再看"}


def run_task(cfg, task_id, config_path=None, on_log=None, heartbeat_interval=30):
    """跑一个任务：监工派活给执行、验收、打回（监工提示词内含最大轮次）。

    监工员工出现登录/额度类错误、超时或未启用时，自动切到替补队列下一位
    重试，并把换人记录写进 status.json + log.txt。验收 FAIL 是任务结论，
    不触发换人。

    v3.5: 执行者同样有替补。开跑前执行者不合格（停用/API/manual/
    不存在）直接选首个合格替补；运行中 executor report 明确报
    登录/额度故障、或派活后无报告且监工超时，换下一合格执行者
    以新 attempt 重跑监工（每位执行者只试一次）。无合格替补且
    故障明确时转 BLOCKED（blockCause=executor_unavailable），
    不假装完成、不静默 failed。验收 FAIL（无执行者故障证据）与
    Reviewer FAIL 绝不换执行者；执行者故障证据明确时优先于
    监工换人判定，不误换监工。
    """
    d = task_dir(cfg, task_id, config_path)
    _stop_key = _task_key(d)
    _ACTIVE_TLS.task_key = _stop_key
    with _ACTIVE_LOCK:
        _STOP_REQUESTED.discard(_stop_key)
    status_path = d / "status.json"
    status = normalize_status_dict(json.loads(status_path.read_text(encoding="utf-8")))
    log_file = d / "log.txt"
    log_lock = threading.Lock()
    log_fh = open(log_file, "a", encoding="utf-8", buffering=1)
    status_lock = threading.Lock()
    pid = os.getpid()
    hb_state = {"attemptId": None}
    hb_stop = threading.Event()
    hb_thread = None

    def log(s):
        line = s if s.endswith("\n") else s + "\n"
        with log_lock:
            log_fh.write(line)
            if on_log:
                on_log(line)

    # 审计/收尾在开跑前完整性检查就可能用到，先给默认值，
    # try 内按实际 brief/配置覆盖。
    risk_level = "low"
    approval_gate = True

    def _save_status_locked():
        def _merge(disk):
            merged = dict(disk)
            merged.update(status)
            for meta_key in ("title", "pinned", "archived"):
                if meta_key in disk:
                    merged[meta_key] = disk[meta_key]
            disk_hb = disk.get("heartbeatAt")
            mem_hb = status.get("heartbeatAt")
            if disk_hb and (not mem_hb or str(disk_hb) > str(mem_hb)):
                merged["heartbeatAt"] = disk_hb
            return merged

        written = update_status(d, _merge)
        status.clear()
        status.update(written)

    def save_status():
        with status_lock:
            _save_status_locked()

    def _transition(to, event, actor="system", detail=None, extra_fields=None):
        with status_lock:
            written = transition_status(
                d,
                to,
                event,
                actor,
                detail=detail,
                extra_fields=extra_fields,
                task_id=task_id,
            )
            if isinstance(written, dict):
                status.clear()
                status.update(written)
            return written

    def stop_heartbeat():
        hb_stop.set()
        if hb_thread is not None and hb_thread.is_alive():
            hb_thread.join(timeout=5)

    def _finish_stopped(attempt_id=None):
        """老板手动停止：状态转 interrupted（可重试），写事件/检查点/审计。"""
        stop_heartbeat()
        _transition("interrupted", "task_interrupted", "boss",
                    detail="stopped by boss",
                    extra_fields={"failureKind": "needs_human",
                                  "failureReason": "老板手动停止"})
        emit_event(d, "system", "task_stopped", {"by": "boss"},
                   attempt_id=attempt_id, task_id=task_id)
        emit_event(d, "system", "run_finished", {"verdict": "interrupted"},
                   attempt_id=attempt_id, task_id=task_id)
        if attempt_id:
            write_attempt_checkpoint(d, attempt_id, status=status,
                                     stage="terminal", task_id=task_id)
            write_attempt_context(d, attempt_id, status=status,
                                  failure_reason="老板手动停止", task_id=task_id)
        write_task_audit(d, status, risk_level=risk_level,
                         approval_gate=approval_gate,
                         attempt_id=attempt_id, task_id=task_id)
        log("结果: 已停止（老板手动停止，状态 interrupted，可右键重试）")
        return status

    def _heartbeat_loop():
        try:
            interval = float(heartbeat_interval)
            hb_lock_timeout = min(1.0, max(0.2, interval))
            while not hb_stop.wait(interval):
                with status_lock:
                    if hb_stop.is_set():
                        return
                    stop_flag = {"stop": False}

                    def _beat(fresh):
                        if not fresh or fresh.get("status") not in ("running", "reviewing"):
                            stop_flag["stop"] = True
                            return False
                        fresh["heartbeatAt"] = _now_iso()
                        fresh["pid"] = pid
                        fresh["attemptId"] = hb_state["attemptId"]

                    try:
                        update_status(
                            d,
                            _beat,
                            timeout=hb_lock_timeout,
                            touch_updated_at=False,
                        )
                    except StatusLockTimeout:
                        # 拿锁超时跳过本轮心跳，不拖垮任务
                        continue
                    except (OSError, ValueError):
                        return
                    if stop_flag["stop"]:
                        return
        except Exception:
            return

    try:
        # v2.9/v3.0.1: 任务配置快照优先于传入 cfg（建任务时冻结的
        # 员工/闸门不受全局配置后续改动影响）。快照损坏或应有却
        # 缺失绝不回退全局配置（旧任务重试会悄悄换员工），转
        # BLOCKED 等老板确认后以当前配置重建快照；旧版任务无
        # 快照兼容用传入 cfg，但标记并记录。
        _snapshot_cfg, _snap_state, _snap_error = \
            _load_task_config_snapshot_state(
                d, cfg, log=log,
                expected=status.get("configSnapshot") == "present")
        if _snap_state in ("corrupt", "missing_expected"):
            _snap_fields = {
                "blockCause": "config_snapshot_corrupt",
                "failureKind": "needs_human",
                "failureReason": "任务配置快照损坏或缺失，未回退全局配置，"
                                 "等待老板确认后重建",
                "configSnapshot": "corrupt" if _snap_state == "corrupt"
                else "missing_expected",
            }
            if normalize_status(status.get("status")) == "blocked":
                def _mark_blocked(fresh):
                    fresh.update(_snap_fields)
                    return fresh
                with status_lock:
                    _written = update_status(d, _mark_blocked)
                    status.clear()
                    status.update(_written)
            else:
                _transition("blocked", "task_blocked", "system",
                            detail=f"config snapshot {_snap_state}: "
                                   f"{_snap_error}",
                            extra_fields=_snap_fields)
            emit_event(d, "system", "config_snapshot_corrupt",
                       {"state": _snap_state, "error": _snap_error},
                       task_id=task_id)
            emit_event(d, "system", "run_finished",
                       {"verdict": "blocked",
                        "blockCause": "config_snapshot_corrupt"},
                       task_id=task_id)
            write_task_audit(d, status, risk_level=risk_level,
                             approval_gate=approval_gate, task_id=task_id)
            log("结果: BLOCKED（配置快照损坏/缺失，不回退全局配置，"
                "等待老板确认重建）")
            return status
        if _snap_state == "present":
            cfg = _snapshot_cfg
            if status.get("configSnapshot") != "present":
                def _mark_present(fresh):
                    fresh["configSnapshot"] = "present"
                    return fresh
                with status_lock:
                    _written = update_status(d, _mark_present)
                    status.clear()
                    status.update(_written)
        else:  # legacy_missing：旧版无快照，兼容并标记
            if not status.get("configSnapshotLegacy"):
                def _mark_legacy(fresh):
                    fresh["configSnapshot"] = "legacy_missing"
                    fresh["configSnapshotLegacy"] = True
                    return fresh
                with status_lock:
                    _written = update_status(d, _mark_legacy)
                    status.clear()
                    status.update(_written)
                emit_event(d, "system", "config_snapshot_legacy",
                           {"reason": "旧版任务无配置快照，本次使用传入配置"},
                           task_id=task_id)
            log("[config] 旧版任务无配置快照（已标记 legacy），"
                "本次使用传入配置")

        brief_text, acceptance_text = _read_task_brief_acceptance(d)
        brief_hash = _sha256_text(brief_text)
        acceptance_hash = _sha256_text(acceptance_text)

        # 旧版任务无冻结哈希：开跑时以当前文件补冻结并标记来源，
        # 之后 brief/acceptance 再被改即可在审查时检出。已有冻结
        # 值但与当前文件不一致时只记录不拦截开跑（老板改 brief
        # 后走审批/确认重新冻结的路径要保留），Reviewer PASS
        # 仍会被拒绝并转 BLOCKED。
        _evidence = _verify_frozen_evidence(d)
        if _evidence["legacyFields"] and not _evidence["mismatches"]:
            _final_brief = _evidence["frozenBriefHash"] or brief_hash
            _final_acc = _evidence["frozenAcceptanceHash"] or acceptance_hash

            def _backfill(fresh):
                fresh["briefHash"] = _final_brief
                fresh["acceptanceHash"] = _final_acc
                fresh["evidenceFrozen"] = True
                fresh["evidenceLegacyBackfill"] = True
                fresh["evidenceLegacyFields"] = list(
                    _evidence["legacyFields"])
                return fresh
            with status_lock:
                _written = update_status(d, _backfill)
                status.clear()
                status.update(_written)
            _sync_snapshot_evidence(d, _final_brief, _final_acc)
            emit_event(d, "system", "evidence_backfilled",
                       {"briefHash": _final_brief,
                        "acceptanceHash": _final_acc,
                        "legacyFields": list(_evidence["legacyFields"])},
                       task_id=task_id)
            log("[evidence] 旧版任务无冻结哈希，已以当前 brief/acceptance "
                "补冻结并标记 legacy")
        elif not _evidence["mismatches"] \
                and not status.get("evidenceFrozen"):
            # 切片前已建任务：哈希在但无标记/快照证据，补齐后
            # 再删改任一处即可检出。
            def _mark_frozen(fresh):
                fresh["evidenceFrozen"] = True
                return fresh
            with status_lock:
                _written = update_status(d, _mark_frozen)
                status.clear()
                status.update(_written)
            _sync_snapshot_evidence(
                d, _evidence["frozenBriefHash"],
                _evidence["frozenAcceptanceHash"], only_if_absent=True)
        if _evidence["mismatches"]:
            emit_event(d, "system", "evidence_mismatch_detected",
                       {"mismatches": _evidence["mismatches"]},
                       task_id=task_id)
            log("[evidence] 警告：冻结证据不一致（"
                + "; ".join(m.get("detail") or m["kind"]
                            for m in _evidence["mismatches"])
                + "）；任务可继续，但 Reviewer PASS 将被拒绝并转 BLOCKED，"
                  "需老板确认当前 brief/acceptance 后重新冻结")
        risk = scan_brief_risk(brief_text, acceptance_text)
        risk_level = risk["level"]
        if not (d / "memory_snapshot.json").is_file():
            _freeze_memory_snapshot(d, config_path, brief_text,
                                    acceptance_text, log=log)
        approval_gate = bool((cfg.get("settings") or {}).get("approvalGate", True))

        if approval_gate and risk_level == "high":
            approval = _read_approval(d)
            if isinstance(approval, dict) and approval.get("status") == "rejected":
                if status.get("status") != "rejected":
                    if status.get("status") not in ("idle", "waiting_approval"):
                        _transition("idle", "reset", "system", detail="reset before rejected")
                    _transition("rejected", "approval_rejected", "system")
                log(f"[{_now_iso()}] 审批已拒绝，任务不启动")
                return status

            approved_ok = (
                isinstance(approval, dict)
                and approval.get("status") == "approved"
                and approval.get("approvedBriefHash") == brief_hash
            )
            if not approved_ok:
                approval_payload = {
                    "schema": 1,
                    "briefHash": brief_hash,
                    "acceptanceHash": acceptance_hash,
                    "riskHits": risk["hits"],
                    "requestedAt": _now_iso(),
                    "status": "pending",
                }
                atomic_write_text(
                    d / "approval.json",
                    json.dumps(approval_payload, ensure_ascii=False, indent=2) + "\n",
                )
                if status.get("status") != "waiting_approval":
                    if status.get("status") not in ("idle", "running"):
                        _transition("idle", "reset", "system", detail="brief changed before re-run")
                    _transition(
                        "waiting_approval",
                        "approval_requested",
                        "system",
                        detail=f"high risk ({len(risk['hits'])} hits)",
                    )
                emit_event(
                    d,
                    "system",
                    "approval_requested",
                    {
                        "briefHash": brief_hash,
                        "acceptanceHash": acceptance_hash,
                        "riskHits": risk["hits"],
                        "hitCount": len(risk["hits"]),
                    },
                    task_id=task_id,
                )
                log(f"[{_now_iso()}] 检测到高风险信号（{len(risk['hits'])} 项），进入 waiting_approval，等待审批")
                return status

        # v3.5: 执行者候选队列（主员工 + fallback，去重）与换人/
        # 阻塞收尾。开跑前主执行者不合格（停用/API/manual/不存在）
        # 直接选首个合格替补并记 swap；一个合格的都没有则转
        # BLOCKED 等老板决策，不再抛错或硬跑不合格员工。
        def _record_executor_swap(from_id, to_emp, reason,
                                  attempt_id=None, supervisor_id=None):
            warning = _executor_independence_warning(
                cfg, to_emp["id"], supervisor_id=supervisor_id)
            swap = {
                "at": _now_iso(), "role": "executor",
                "from": from_id, "to": to_emp["id"], "reason": reason,
            }
            if warning:
                swap["independenceWarning"] = warning
            if not isinstance(status.get("swaps"), list):
                status["swaps"] = []
            status["swaps"].append(swap)
            status["executorEmployeeId"] = to_emp["id"]
            save_status()
            event_data = {"from": from_id, "to": to_emp["id"],
                          "reason": reason}
            if warning:
                event_data["independenceWarning"] = warning
            emit_event(d, "executor", "executor_swapped", event_data,
                       attempt_id=attempt_id, task_id=task_id)
            log(f"自动换人: 执行者 {from_id} -> {to_emp['id']}（{reason}）")
            if warning:
                log(f"[executor] 警告: {warning}")
            return swap

        def _finish_executor_blocked(reason, executor_id=None,
                                     attempt_id=None, session_id=None,
                                     summary=""):
            """执行者故障明确且无合格替补：转 BLOCKED 等老板决策。

            与 no_reviewer 等 blocked 路径同收尾：状态转换 + 事件 +
            检查点/上下文（有 attempt 时）+ 审计，不假装完成、不
            静默 failed。needs_you_items 按
            blockCause=executor_unavailable 生成决策项。
            """
            stop_heartbeat()
            failure_reason = reason + (f"：{summary}" if summary else "")
            fields = {
                "blockCause": "executor_unavailable",
                "failureKind": "external_unavailable",
                "failureReason": failure_reason,
                "executorEmployeeId": executor_id,
            }
            if normalize_status(status.get("status")) == "blocked":
                def _mark_exec_blocked(fresh):
                    fresh.update(fields)
                    return fresh
                with status_lock:
                    _written = update_status(d, _mark_exec_blocked)
                    status.clear()
                    status.update(_written)
            else:
                _transition(
                    "blocked", "task_blocked", "system",
                    detail=f"executor unavailable: {reason}",
                    extra_fields=fields)
            emit_event(d, "executor", "executor_blocked",
                       {"attemptId": attempt_id, "executor": executor_id,
                        "blockCause": "executor_unavailable",
                        "failureKind": "external_unavailable",
                        "reason": reason, "summary": summary},
                       attempt_id=attempt_id, task_id=task_id)
            emit_event(d, "system", "run_finished",
                       {"verdict": "blocked",
                        "blockCause": "executor_unavailable"},
                       attempt_id=attempt_id, task_id=task_id)
            if attempt_id:
                write_attempt_checkpoint(
                    d, attempt_id, status=status, stage="terminal",
                    session_id=session_id, task_id=task_id)
                write_attempt_context(
                    d, attempt_id, status=status,
                    failure_reason=failure_reason, task_id=task_id)
            write_task_audit(
                d, status, risk_level=risk_level,
                approval_gate=approval_gate,
                attempt_id=attempt_id, task_id=task_id)
            log(f"结果: BLOCKED（执行者不可用且无合格替补） {failure_reason}")
            return status

        executor_ids = _executor_candidate_ids(cfg)
        executor_index, executor = _next_qualified_executor(
            cfg, executor_ids, 0, log=log)
        if executor is None:
            primary_id = executor_ids[0] if executor_ids else None
            problem = (_executor_qualification_problem(cfg, primary_id)
                       if primary_id else "执行工位没有配置员工")
            return _finish_executor_blocked(
                f"无合格执行者可用（{problem}），替补队列亦无合格候选",
                executor_id=primary_id)
        if executor_index > 0:
            primary_id = executor_ids[0]
            problem = _executor_qualification_problem(cfg, primary_id)
            _record_executor_swap(
                primary_id, executor,
                f"执行者开跑前不合格（{problem}），自动替补")
        sup_role = cfg["roles"].get("supervisor") or {}
        candidates = []
        for cid in [sup_role.get("employeeId")] + list(sup_role.get("fallback") or []):
            if cid and cid not in candidates:
                candidates.append(cid)

        (d / "executor").mkdir(exist_ok=True)
        (d / "inbox").mkdir(exist_ok=True)
        mcp_data = mcp_config_dict(cfg)
        mcp_path = None
        if mcp_data["mcpServers"]:
            mcp_path = d / "mcp.json"
            mcp_path.write_text(json.dumps(mcp_data, ensure_ascii=False, indent=2) + "\n",
                                encoding="utf-8")
        cur_st = normalize_status(status.get("status"))
        start_fields = {
            "executorEmployeeId": executor["id"],
            "heartbeatAt": _now_iso(),
            "pid": pid,
            "attemptId": None,
            "reviewRounds": 0,
            "lastReviewVerdict": None,
        }
        if cur_st == "running":
            # v2.8: apply_decision 的 retry/switch_employee 已把状态置为
            # running（验真后恢复），此时真正启动执行不能再走
            # running->running 转换（非法），只刷新运行字段。
            def _resume(fresh):
                fresh.update(start_fields)
                return fresh
            with status_lock:
                written = update_status(d, _resume)
                if isinstance(written, dict):
                    status.clear()
                    status.update(written)
        else:
            start_event = (TRANSITIONS.get(cur_st) or {}).get("running", "start")
            _transition("running", start_event, "system",
                        extra_fields=start_fields)
        if heartbeat_interval is not None and heartbeat_interval > 0:
            hb_thread = threading.Thread(
                target=_heartbeat_loop,
                name=f"heartbeat-{task_id}",
                daemon=True,
            )
            hb_thread.start()
        emit_event(d, "system", "run_started",
                   {"executor": executor["id"], "candidates": candidates,
                    "executorCandidates": executor_ids}, task_id=task_id)
        log(f"[{_now_iso()}] 开始运行。执行员工={executor['id']}（候选={' -> '.join(executor_ids)}），监工候选={' -> '.join(candidates)}")
        if mcp_path:
            log(f"已写入 MCP 配置: {mcp_path.name}（{len(mcp_data['mcpServers'])} 个服务器）")
        check_unconfirmed_inbox_messages(d, task_id=task_id, log=log)

        review_max_rounds = int((cfg.get("settings") or {}).get("reviewMaxRounds", 2))
        pending_review_findings = None
        last_error = ""
        last_timed_out = False

        while True:
            sup_passed = False
            passed_attempt_id = None
            # 监工候选下标手动推进：执行者故障换人后以同一位监工
            # 重跑新 attempt（不回退到已故障的监工候选），监工
            # 自身故障才推进到下一位监工候选。
            sup_index = 0
            while sup_index < len(candidates):
                i = sup_index
                candidate_id = candidates[i]
                sup = get_employee(cfg, candidate_id)
                if sup is None:
                    log(f"监工候选 {candidate_id} 不存在，跳过")
                    sup_index += 1
                    continue
                attempt_id = f"attempt_{len(status.get('attempts') or []) + 1:03d}"
                consumed_messages = consume_inbox_messages(
                    d, "supervisor", attempt_id, task_id=task_id, log=log
                )
                prompt = build_supervisor_prompt(
                    str(d), executor, cfg["settings"]["maxRounds"], cfg,
                    attempt_id=attempt_id, inbox_messages=consumed_messages,
                    review_findings=pending_review_findings,
                )
                (d / "supervisor-prompt.txt").write_text(prompt, encoding="utf-8")
                attempt = {
                    "id": attempt_id,
                    "supervisor": sup["id"], "executor": executor["id"],
                    "startedAt": _now_iso(), "endedAt": None,
                    "code": None, "verdict": None, "timedOut": False,
                }
                with status_lock:
                    hb_state["attemptId"] = attempt_id
                    status["supervisorEmployeeId"] = sup["id"]
                    status["heartbeatAt"] = _now_iso()
                    status["pid"] = pid
                    status["attemptId"] = attempt_id
                    _save_status_locked()
                emit_event(d, "supervisor", "attempt_started",
                           {"supervisor": sup["id"], "executor": executor["id"],
                            "candidateIndex": i + 1, "candidates": len(candidates)},
                           attempt_id=attempt_id, task_id=task_id)
                if consumed_messages:
                    mark_inbox_started(
                        d, attempt_id,
                        message_ids=[m["messageId"] for m in consumed_messages],
                        task_id=task_id, log=log,
                    )
                write_attempt_checkpoint(
                    d, attempt_id, status=status, stage="attempt_started", task_id=task_id
                )
                log(f"--- 监工尝试 {i + 1}/{len(candidates)}: {sup['id']} ({sup.get('name')}) ---")

                r = run_employee(
                    sup, prompt, cwd=str(d), timeout_ms=cfg["settings"]["taskTimeoutMs"],
                    on_output=lambda s: log(s.rstrip("\n")),
                )
                attempt["endedAt"] = _now_iso()
                attempt["code"] = r["code"]
                attempt["timedOut"] = r["timedOut"]
                attempt["command"] = r["command"]
                output = f"{r['stdout']}\n{r['stderr']}"
                sup_session_id = r.get("session_id") or _extract_session_id(output)
                attempt["verdict"] = parse_verdict(r["stdout"])
                status["attempts"].append(attempt)
                if _stop_requested(_stop_key):
                    status["report"] = output.strip()[-4000:]
                    save_status()
                    emit_event(d, "supervisor", "attempt_finished",
                               {"supervisor": sup["id"], "code": r["code"],
                                "stopped": True},
                               attempt_id=attempt_id, task_id=task_id)
                    return _finish_stopped(attempt_id)
                status["report"] = output.strip()[-4000:]
                status["heartbeatAt"] = _now_iso()
                executor_events = ingest_executor_events(
                    d, attempt_id=attempt_id, task_id=task_id,
                    status=status, log=log)
                save_status()
                emit_event(d, "supervisor", "attempt_finished",
                           {"supervisor": sup["id"], "executor": executor["id"],
                            "code": r["code"], "timedOut": r["timedOut"],
                            "verdict": attempt["verdict"], "durationMs": r["durationMs"]},
                           attempt_id=attempt_id, task_id=task_id)
                if consumed_messages:
                    mark_inbox_completed(
                        d, attempt_id,
                        message_ids=[m["messageId"] for m in consumed_messages],
                        task_id=task_id, log=log,
                    )
                write_attempt_checkpoint(
                    d, attempt_id, status=status, stage="attempt_finished",
                    session_id=sup_session_id, task_id=task_id,
                )
                write_attempt_context(
                    d, attempt_id, status=status,
                    last_error=(r["stderr"] or r["stdout"] or "").strip()[-300:] if r["code"] != 0 or r["timedOut"] else None,
                    task_id=task_id,
                )
                log(f"--- 监工 {sup['id']} 结束: exit={r['code']} timedOut={r['timedOut']} "
                    f"verdict={attempt['verdict'] or '无'} 耗时={round(r['durationMs'] / 1000)}s ---")

                if r["code"] == 0 and attempt["verdict"] == "pass":
                    sup_passed = True
                    passed_attempt_id = attempt_id
                    break

                # v3.5: 执行者故障证据明确时优先于验收 FAIL 终态
                # 与监工换人判定——员工登录/额度故障不是验收结论，
                # 也不是监工的锅。换下一合格执行者以同一位监工
                # 重跑新 attempt（prompt 用新执行者命令）；队列
                # 耗尽/无合格替补转 BLOCKED。每位执行者只试一次
                # （executor_index 单调推进）。PASS 已在上面 break：
                # 执行者中途故障但已恢复并交付时不换人。
                executor_fault = _executor_fault_from_events(
                    executor_events, attempt_id,
                    timed_out=r["timedOut"])
                if executor_fault:
                    next_index, next_executor = _next_qualified_executor(
                        cfg, executor_ids, executor_index + 1, log=log)
                    if next_executor is None:
                        return _finish_executor_blocked(
                            executor_fault["reason"]
                            + "，且无合格替补执行者",
                            executor_id=executor["id"],
                            attempt_id=attempt_id,
                            session_id=sup_session_id,
                            summary=executor_fault["summary"])
                    reason = executor_fault["reason"]
                    if executor_fault["summary"]:
                        reason += f"：{executor_fault['summary'][:200]}"
                    _record_executor_swap(
                        executor["id"], next_executor, reason,
                        attempt_id=attempt_id, supervisor_id=sup["id"])
                    executor_index, executor = next_index, next_executor
                    last_error = executor_fault["summary"] or reason
                    last_timed_out = bool(r["timedOut"])
                    continue

                if r["code"] == 0 and attempt["verdict"] == "fail":
                    stop_heartbeat()
                    _transition(
                        "failed",
                        "run_failed",
                        "system",
                        detail="supervisor verdict FAIL",
                        extra_fields={"failureKind": "unrecoverable"},
                    )
                    emit_event(d, "system", "run_finished", {"verdict": "fail"},
                               attempt_id=attempt_id, task_id=task_id)
                    write_attempt_checkpoint(
                        d, attempt_id, status=status, stage="terminal",
                        session_id=sup_session_id, task_id=task_id,
                    )
                    write_attempt_context(
                        d, attempt_id, status=status,
                        failure_reason="supervisor verdict FAIL",
                        task_id=task_id,
                    )
                    write_task_audit(
                        d, status, risk_level=risk_level, approval_gate=approval_gate,
                        attempt_id=attempt_id, task_id=task_id,
                    )
                    log("结果: FAIL（验收不合格，不换人重试，不跑 Reviewer）")
                    return status

                last_error = (r["stderr"] or r["stdout"] or "").strip()[-500:]
                last_timed_out = bool(r["timedOut"])
                employee_fault = (r["timedOut"] or is_auth_quota_error(output)
                                  or sup.get("enabled") is False or sup.get("type") == "manual")
                if employee_fault and i < len(candidates) - 1:
                    swap = {
                        "at": _now_iso(), "role": "supervisor",
                        "from": sup["id"], "to": candidates[i + 1],
                        "reason": "监工运行超时" if r["timedOut"] else "监工疑似登录/额度问题",
                    }
                    status["swaps"].append(swap)
                    save_status()
                    log(f"自动换人: 监工 {swap['from']} -> {swap['to']}（{swap['reason']}）")
                    sup_index += 1
                    continue
                break

            if not sup_passed:
                break

            # 监工 PASS -> 运行独立 Reviewer
            rev_role = cfg["roles"].get("reviewer") or {}
            raw_rev_ids = []
            for cid in [rev_role.get("employeeId")] + list(rev_role.get("fallback") or []):
                if cid and cid not in raw_rev_ids:
                    raw_rev_ids.append(cid)

            rev_candidates = []
            for cid in raw_rev_ids:
                emp = get_employee(cfg, cid)
                if emp is None:
                    log(f"[reviewer] 候选 {cid} 不存在，跳过")
                    continue
                try:
                    caps = make_adapter(emp).capabilities()
                except ValueError as err:
                    log(f"[reviewer] 候选 {cid} 适配器无效（{err}），跳过")
                    continue
                if not caps.get("can_review"):
                    if caps.get("type") == "api":
                        log(f"[reviewer] 跳过 API 型员工 {cid}（纯文本无法核验本地产物文件）")
                    else:
                        log(f"[reviewer] 跳过不支持审查的 {caps.get('type')} 型员工 {cid}")
                    continue
                rev_candidates.append(emp)

            if not rev_candidates:
                # v2.8.1 P0：无可用 Reviewer 禁止采信监工 PASS 自动完成，
                # 转 blocked 等老板决策（换审查员工/重跑/显式跳过审查/终止）。
                log("[reviewer] 无可用非 API reviewer 员工，任务转 BLOCKED 等待老板决策（不自动完成）")
                stop_heartbeat()
                _transition(
                    "blocked", "task_blocked", "system",
                    detail="no reviewer available; supervisor PASS not auto-completed",
                    extra_fields={"blockCause": "no_reviewer",
                                  "failureKind": "needs_human",
                                  "failureReason": "无可用审查员工，监工 PASS 未经独立复核"},
                )
                emit_event(d, "reviewer", "review_blocked",
                           {"attemptId": passed_attempt_id,
                            "blockCause": "no_reviewer",
                            "reason": "无可用非 API reviewer 员工"},
                           attempt_id=passed_attempt_id, task_id=task_id)
                emit_event(d, "system", "run_finished",
                           {"verdict": "blocked", "blockCause": "no_reviewer"},
                           attempt_id=passed_attempt_id, task_id=task_id)
                write_attempt_checkpoint(
                    d, passed_attempt_id, status=status, stage="terminal", task_id=task_id,
                )
                write_attempt_context(
                    d, passed_attempt_id, status=status, task_id=task_id,
                )
                write_task_audit(
                    d, status, risk_level=risk_level, approval_gate=approval_gate,
                    attempt_id=passed_attempt_id, task_id=task_id,
                )
                log("结果: BLOCKED（无可用 Reviewer，等待老板决策）")
                return status

            review_round = int(status.get("reviewRounds") or 0) + 1
            _transition(
                "reviewing",
                "review_started",
                "system",
                detail=f"round {review_round}",
                extra_fields={"heartbeatAt": _now_iso()},
            )
            rev_prompt = build_reviewer_prompt(str(d), attempt_id=passed_attempt_id, cfg=cfg)
            (d / "reviewer-prompt.txt").write_text(rev_prompt, encoding="utf-8")

            review_result = None
            used_reviewer = None
            rev_run_res = None
            for j, rev in enumerate(rev_candidates):
                try:
                    rev_file = d / "review.json"
                    if rev_file.exists():
                        rev_file.unlink()
                except OSError:
                    pass
                with status_lock:
                    status["reviewerEmployeeId"] = rev["id"]
                    status["heartbeatAt"] = _now_iso()
                    _save_status_locked()
                emit_event(d, "reviewer", "review_started",
                           {"reviewer": rev["id"], "attemptId": passed_attempt_id,
                            "reviewRound": review_round,
                            "candidateIndex": j + 1, "candidates": len(rev_candidates)},
                           attempt_id=passed_attempt_id, task_id=task_id)
                log(f"--- Reviewer 第 {review_round} 轮尝试 {j + 1}/{len(rev_candidates)}: "
                    f"{rev['id']} ({rev.get('name')}) ---")

                rr = run_employee(
                    rev, rev_prompt, cwd=str(d), timeout_ms=cfg["settings"]["taskTimeoutMs"],
                    on_output=lambda s: log(s.rstrip("\n")),
                )
                rev_output = f"{rr['stdout']}\n{rr['stderr']}"
                if _stop_requested(_stop_key):
                    emit_event(d, "reviewer", "review_finished",
                               {"reviewer": rev["id"], "code": rr["code"],
                                "stopped": True},
                               attempt_id=passed_attempt_id, task_id=task_id)
                    return _finish_stopped(passed_attempt_id)
                if rr["code"] == 0:
                    review_result = read_review_result(d, rr["stdout"], attempt_id=passed_attempt_id)
                    used_reviewer = rev
                    rev_run_res = rr
                    if not review_result["valid"]:
                        emit_event(d, "reviewer", "review_invalid",
                                   {"attemptId": passed_attempt_id,
                                    "reason": review_result["error"],
                                    "evidenceTampered": bool(
                                        review_result.get("evidenceTampered")),
                                    "mismatches": review_result.get(
                                        "mismatches") or []},
                                   attempt_id=passed_attempt_id, task_id=task_id)
                        log(f"[reviewer] review.json 证据校验失败（{review_result['error']}），"
                            "不回退 stdout，记 review_invalid"
                            + ("，证据完整性不一致将转 BLOCKED 等人工"
                               if review_result.get("evidenceTampered")
                               else " 并按 NEEDS_REVISION 处理"))
                    break

                last_error = (rr["stderr"] or rr["stdout"] or "").strip()[-500:]
                last_timed_out = bool(rr["timedOut"])
                rev_fault = (rr["timedOut"] or is_auth_quota_error(rev_output)
                             or rev.get("enabled") is False)
                if rev_fault and j < len(rev_candidates) - 1:
                    swap = {
                        "at": _now_iso(), "role": "reviewer",
                        "from": rev["id"], "to": rev_candidates[j + 1]["id"],
                        "reason": "Reviewer 运行超时" if rr["timedOut"] else "Reviewer 疑似登录/额度问题",
                    }
                    status["swaps"].append(swap)
                    save_status()
                    log(f"自动换人: Reviewer {swap['from']} -> {swap['to']}（{swap['reason']}）")
                    continue
                break

            if review_result is None:
                break

            verdict = review_result["verdict"]
            findings = list(review_result["findings"])
            rev_session_id = (
                rev_run_res.get("session_id")
                or _extract_session_id(f"{rev_run_res['stdout']}\n{rev_run_res['stderr']}")
            )
            tampered = verify_checkpoint_artifacts(
                d, passed_attempt_id, emit=True, task_id=task_id
            )
            # v3.0.1: 证据完整性不一致（冻结哈希/事件链/status/
            # 已验证产物任一被动过）不是产物质量问题，返工修不了，
            # 直接 BLOCKED 等老板确认，不采信任何 verdict。
            evidence_mismatches = list(review_result.get("mismatches") or [])
            _known_artifact_paths = {
                m.get("path") for m in evidence_mismatches
                if m.get("kind") == "artifact_changed"}
            for item in tampered:
                if item["path"] not in _known_artifact_paths:
                    evidence_mismatches.append({
                        "kind": "artifact_changed", "path": item["path"],
                        "expected": item.get("expected"),
                        "actual": item.get("actual"),
                        "detail": f"审查期间产物 {item['path']} 哈希与"
                                  "检查点不一致（artifact_tampered）",
                    })
            original_verdict = verdict
            if evidence_mismatches:
                tamper_detail = "; ".join(
                    m.get("detail") or m["kind"]
                    for m in evidence_mismatches)
                log(f"[reviewer] 证据完整性不一致，拒绝采信 "
                    f"{original_verdict} 并转 BLOCKED: {tamper_detail}")
                verdict = "NEEDS_REVISION"
                findings.append(
                    f"证据完整性不一致（{tamper_detail}），拒绝采信 "
                    f"Reviewer 结论 {original_verdict}，转 BLOCKED 等老板确认。")
            bind_review_hashes(d, review_result={**review_result, "verdict": verdict, "findings": findings}, attempt_id=passed_attempt_id)
            status["reviewRounds"] = review_round
            status["lastReviewVerdict"] = verdict
            status["reviewerEmployeeId"] = used_reviewer["id"]
            status["heartbeatAt"] = _now_iso()
            save_status()
            emit_event(d, "reviewer", "review_finished",
                       {"reviewer": used_reviewer["id"],
                        "attemptId": passed_attempt_id,
                        "verdict": verdict,
                        "originalVerdict": original_verdict,
                        "evidenceTampered": bool(evidence_mismatches),
                        "mismatches": evidence_mismatches,
                        "legacy": bool(review_result.get("legacy")),
                        "findingsCount": len(findings),
                        "findings": findings,
                        "source": review_result["source"],
                        "reviewRound": review_round,
                        "code": rev_run_res["code"],
                        "timedOut": rev_run_res["timedOut"],
                        "durationMs": rev_run_res["durationMs"]},
                       attempt_id=passed_attempt_id, task_id=task_id)
            write_attempt_checkpoint(
                d, passed_attempt_id, status=status, stage="review_finished",
                session_id=rev_session_id, review_verdict=verdict, task_id=task_id,
            )
            write_attempt_context(
                d, passed_attempt_id, status=status,
                review_result={"verdict": verdict, "findings": findings, "source": review_result["source"]},
                task_id=task_id,
            )
            log(f"--- Reviewer {used_reviewer['id']} 结束: verdict={verdict} "
                f"findings={len(findings)} source={review_result['source']} ---")

            if evidence_mismatches:
                stop_heartbeat()
                _transition(
                    "blocked", "task_blocked", "system",
                    detail="evidence integrity mismatch; reviewer "
                           f"{original_verdict} rejected",
                    extra_fields={
                        "blockCause": "evidence_tampered",
                        "failureKind": "needs_human",
                        "failureReason": "冻结证据完整性不一致，Reviewer "
                                         "结论未采信，等待老板确认当前 "
                                         "brief/acceptance 后重新冻结",
                        "evidenceMismatches": evidence_mismatches,
                    },
                )
                emit_event(d, "system", "evidence_tampered",
                           {"attemptId": passed_attempt_id,
                            "originalVerdict": original_verdict,
                            "mismatches": evidence_mismatches},
                           attempt_id=passed_attempt_id, task_id=task_id)
                emit_event(d, "reviewer", "review_blocked",
                           {"attemptId": passed_attempt_id,
                            "blockCause": "evidence_tampered",
                            "mismatches": evidence_mismatches,
                            "findings": findings},
                           attempt_id=passed_attempt_id, task_id=task_id)
                emit_event(d, "system", "run_finished",
                           {"verdict": "blocked",
                            "blockCause": "evidence_tampered"},
                           attempt_id=passed_attempt_id, task_id=task_id)
                write_attempt_checkpoint(
                    d, passed_attempt_id, status=status, stage="terminal",
                    session_id=rev_session_id, review_verdict=verdict,
                    task_id=task_id,
                )
                write_attempt_context(
                    d, passed_attempt_id, status=status,
                    review_result={"verdict": verdict, "findings": findings,
                                   "source": review_result["source"]},
                    failure_reason="evidence integrity mismatch",
                    task_id=task_id,
                )
                write_task_audit(
                    d, status, risk_level=risk_level,
                    approval_gate=approval_gate,
                    attempt_id=passed_attempt_id, task_id=task_id,
                )
                log("结果: BLOCKED（证据完整性不一致，等待老板确认）")
                return status

            if verdict == "PASS":
                stop_heartbeat()
                _transition("completed", "review_passed", "system")
                emit_event(d, "system", "run_finished", {"verdict": "pass"},
                           attempt_id=passed_attempt_id, task_id=task_id)
                write_attempt_checkpoint(
                    d, passed_attempt_id, status=status, stage="terminal",
                    session_id=rev_session_id, review_verdict=verdict, task_id=task_id,
                )
                write_attempt_context(
                    d, passed_attempt_id, status=status,
                    review_result={"verdict": verdict, "findings": findings, "source": review_result["source"]},
                    task_id=task_id,
                )
                write_task_audit(
                    d, status, risk_level=risk_level, approval_gate=approval_gate,
                    attempt_id=passed_attempt_id, task_id=task_id,
                )
                log("结果: PASS（独立 Reviewer 复核通过）")
                return status

            if verdict == "FAIL":
                stop_heartbeat()
                _transition(
                    "failed",
                    "review_failed",
                    "system",
                    detail="reviewer verdict FAIL",
                    extra_fields={"failureKind": "unrecoverable"},
                )
                emit_event(d, "system", "run_finished", {"verdict": "fail"},
                           attempt_id=passed_attempt_id, task_id=task_id)
                write_attempt_checkpoint(
                    d, passed_attempt_id, status=status, stage="terminal",
                    session_id=rev_session_id, review_verdict=verdict, task_id=task_id,
                )
                write_attempt_context(
                    d, passed_attempt_id, status=status,
                    review_result={"verdict": verdict, "findings": findings, "source": review_result["source"]},
                    failure_reason="reviewer verdict FAIL",
                    task_id=task_id,
                )
                write_task_audit(
                    d, status, risk_level=risk_level, approval_gate=approval_gate,
                    attempt_id=passed_attempt_id, task_id=task_id,
                )
                log("结果: FAIL（独立 Reviewer 否决）")
                return status

            # NEEDS_REVISION
            if status["reviewRounds"] >= review_max_rounds:
                stop_heartbeat()
                _transition(
                    "blocked",
                    "review_max_rounds",
                    "system",
                    detail=f"review rounds {status['reviewRounds']}/{review_max_rounds}",
                    extra_fields={"blockCause": "review_max_rounds"},
                )
                emit_event(d, "reviewer", "review_blocked",
                           {"attemptId": passed_attempt_id,
                            "reviewRounds": status["reviewRounds"],
                            "reviewMaxRounds": review_max_rounds,
                            "findingsCount": len(findings),
                            "findings": findings},
                           attempt_id=passed_attempt_id, task_id=task_id)
                emit_event(d, "system", "run_finished", {"verdict": "blocked"},
                           attempt_id=passed_attempt_id, task_id=task_id)
                write_attempt_checkpoint(
                    d, passed_attempt_id, status=status, stage="terminal",
                    session_id=rev_session_id, review_verdict=verdict, task_id=task_id,
                )
                write_attempt_context(
                    d, passed_attempt_id, status=status,
                    review_result={"verdict": verdict, "findings": findings, "source": review_result["source"]},
                    failure_reason=f"review rounds {status['reviewRounds']}/{review_max_rounds}",
                    task_id=task_id,
                )
                write_task_audit(
                    d, status, risk_level=risk_level, approval_gate=approval_gate,
                    attempt_id=passed_attempt_id, task_id=task_id,
                )
                log(f"结果: BLOCKED（Reviewer 返工已达上限 {review_max_rounds} 轮，等待老板仲裁）")
                return status

            _transition(
                "running",
                "review_rework",
                "system",
                detail=f"round {status['reviewRounds']}/{review_max_rounds}",
            )
            pending_review_findings = findings if findings else [
                "Reviewer 判定 NEEDS_REVISION，但未提供具体 findings，请对照 brief.md 和 acceptance.md 全面复查并修复。"
            ]
            log(f"[reviewer] 判定 NEEDS_REVISION（第 {status['reviewRounds']}/{review_max_rounds} 轮），将 {len(findings)} 条 findings 拼入下一轮监工 prompt 返工")

        stop_heartbeat()
        failure_kind, block_cause, failure_reason = classify_failure(
            last_error, timed_out=last_timed_out
        )
        final_report = last_error or status.get("report", "")
        final_attempt_id = status.get("attemptId")
        if failure_kind == "external_unavailable" and block_cause == "quota_exhausted":
            _transition(
                "blocked",
                "quota_exhausted",
                "system",
                detail=failure_reason,
                extra_fields={
                    "failureKind": failure_kind,
                    "blockCause": block_cause,
                    "failureReason": failure_reason,
                    "report": final_report,
                },
            )
            emit_event(
                d,
                "system",
                "run_finished",
                {
                    "verdict": "blocked",
                    "failureKind": failure_kind,
                    "blockCause": block_cause,
                    "error": last_error[-300:],
                },
                task_id=task_id,
            )
            if final_attempt_id:
                write_attempt_checkpoint(
                    d, final_attempt_id, status=status, stage="terminal", task_id=task_id,
                )
                write_attempt_context(
                    d, final_attempt_id, status=status,
                    last_error=last_error, failure_reason=failure_reason, task_id=task_id,
                )
            log(f"结果: BLOCKED（额度耗尽/限流） {last_error}")
            return status

        _transition(
            "failed",
            "run_failed",
            "system",
            detail=failure_reason,
            extra_fields={
                "failureKind": failure_kind,
                "failureReason": failure_reason,
                "report": final_report,
            },
        )
        emit_event(
            d,
            "system",
            "run_finished",
            {
                "verdict": "failed",
                "failureKind": failure_kind,
                "error": last_error[-300:],
            },
            task_id=task_id,
        )
        if final_attempt_id:
            write_attempt_checkpoint(
                d, final_attempt_id, status=status, stage="terminal", task_id=task_id,
            )
            write_attempt_context(
                d, final_attempt_id, status=status,
                last_error=last_error, failure_reason=failure_reason, task_id=task_id,
            )
        log(f"结果: FAILED ({failure_kind}) {last_error}")
        return status
    finally:
        stop_heartbeat()
        # v2.9 统一收口：所有终态 return（completed/failed/blocked/
        # rejected/interrupted，含 stop/no_reviewer/review 终局）都在
        # 这里沉淀任务记忆；失败只记 log，不改任务结论。waiting_
        # approval/running 等非终态由 helper 内部跳过。
        try:
            _record_task_memory_safe(d, status, config_path, log=log)
        except Exception:
            pass
        log_fh.close()
        if getattr(_ACTIVE_TLS, "task_key", None) == _stop_key:
            _ACTIVE_TLS.task_key = None
        with _ACTIVE_LOCK:
            _STOP_REQUESTED.discard(_stop_key)
            _ACTIVE_PROCS.pop(_stop_key, None)


def reconcile_tasks(cfg, config_path=None, stale_seconds=180):
    """启动对账：结合 pid/attemptId/heartbeatAt 标记异常中断的 running 任务为 interrupted。"""
    from datetime import datetime as _dt, timezone as _tz
    changed = []
    for status in list_tasks(cfg, config_path):
        d = task_dir(cfg, status["id"], config_path)
        if status.get("status") not in ("running", "reviewing"):
            check_unconfirmed_inbox_messages(d, task_id=status["id"])
            continue
        stamp = status.get("heartbeatAt") or status.get("updatedAt") or ""
        try:
            when = _dt.fromisoformat(stamp.replace("Z", "+00:00"))
            age = (_dt.now(_tz.utc) - when).total_seconds()
        except ValueError:
            age = stale_seconds + 1

        pid = status.get("pid")
        pid_known = pid is not None
        pid_alive = _is_pid_alive(pid) if pid_known else False
        attempt_id = status.get("attemptId")
        attempt_active = bool(attempt_id) and not any(
            isinstance(a, dict) and a.get("id") == attempt_id and a.get("endedAt")
            for a in (status.get("attempts") or [])
        )

        if not (pid_known and not pid_alive):
            if age <= stale_seconds:
                continue
            if pid_known and pid_alive and attempt_active:
                continue

        # 写时复查：在文件锁内重新读一遍，状态/心跳/pid/attemptId 已变则不误杀
        def _guard(fresh):
            return bool(
                fresh
                and fresh.get("status") in ("running", "reviewing")
                and fresh.get("heartbeatAt") == status.get("heartbeatAt")
                and fresh.get("pid") == status.get("pid")
                and fresh.get("attemptId") == status.get("attemptId")
            )

        try:
            updated = transition_status(
                d,
                "interrupted",
                "task_interrupted",
                "system",
                detail=f"stale {int(age)}s",
                extra_fields={"blockCause": "interrupted"},
                guard=_guard,
                task_id=status["id"],
            )
        except (OSError, ValueError):
            continue
        if updated is None:
            continue
        emit_event(d, "system", "task_interrupted",
                   {"staleSeconds": int(age)}, task_id=status["id"])
        _record_task_memory_safe(d, updated, config_path)
        check_unconfirmed_inbox_messages(d, task_id=status["id"])
        changed.append(status["id"])
    return changed


# ---------- v2.3 Attempt 三级检查点、产物可信度与崩溃恢复 ----------

_RE_ATTEMPT_SEQ = re.compile(r"^attempt_(\d+)$")
_RE_SESSION_ID = re.compile(
    r'(?:["\']?session[_-]?id["\']?\s*[:=]\s*["\']?([A-Za-z0-9._:/-]{4,128})["\']?)',
    re.IGNORECASE,
)


def _normalize_attempt_id(attempt_id):
    """规范化 attempt_id 为 attempt_<seq>（seq 三位补零）。"""
    if isinstance(attempt_id, int):
        return f"attempt_{attempt_id:03d}"
    text = str(attempt_id or "").strip()
    if not text:
        return "attempt_001"
    if text.isdigit():
        return f"attempt_{int(text):03d}"
    m = _RE_ATTEMPT_SEQ.match(text)
    if m:
        return f"attempt_{int(m.group(1)):03d}"
    return text


def _extract_session_id(text):
    """尝试从员工输出中解析 session_id；不可解析返回 None，绝不编造。"""
    if not text:
        return None
    for line in str(text).splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    for key in ("session_id", "sessionId"):
                        val = obj.get(key)
                        if isinstance(val, str) and val.strip():
                            return val.strip()
            except ValueError:
                pass
        m = _RE_SESSION_ID.search(s)
        if m:
            return m.group(1).strip()
    return None


def _last_event_summary(task_dir_path):
    """返回 events.jsonl 末条事件的 {type, ts}；无事件返回 None。"""
    events = read_events(task_dir_path, limit=1)
    if not events:
        return None
    ev = events[-1]
    return {"type": ev.get("type"), "ts": ev.get("ts")}


def checkpoint_path(task_dir_path, attempt_id):
    """返回 attempts/attempt_<seq>/checkpoint.json 路径。"""
    norm_id = _normalize_attempt_id(attempt_id)
    return Path(task_dir_path) / "attempts" / norm_id / "checkpoint.json"


def _collect_attempt_files_and_artifacts(task_dir_path, attempt_id):
    """收集指定 attempt 的 dispatch/report 文件引用和按 path 去重的 verified 产物清单。"""
    d = Path(task_dir_path)
    norm_id = _normalize_attempt_id(attempt_id)
    dispatch_files = []
    report_files = []
    verified_map = {}

    for ev in read_events(d, limit=None):
        ev_type = ev.get("type")
        data = ev.get("data") or {}
        ev_att = data.get("attemptId") or ev.get("attempt_id")
        if ev_att and _normalize_attempt_id(ev_att) != norm_id:
            continue
        fname = data.get("file")
        if ev_type == "executor_dispatched":
            if fname and fname not in dispatch_files:
                dispatch_files.append(fname)
        elif ev_type == "executor_reported":
            if fname and fname not in report_files:
                report_files.append(fname)
            for item in data.get("verifiedArtifacts") or []:
                if not isinstance(item, dict):
                    continue
                apath = item.get("path")
                if not apath:
                    continue
                verified_map[str(apath)] = {
                    "path": str(apath),
                    "exists": bool(item.get("exists")),
                    "sha256": item.get("sha256"),
                    "size": item.get("size"),
                }

    verified_list = [verified_map[k] for k in sorted(verified_map.keys())]
    return dispatch_files, report_files, verified_list


def _collect_verified_artifact_hashes(task_dir_path, attempt_id=None):
    """收集任务（或指定 attempt）所有已核验存在产物的 {path: sha256} 映射。"""
    d = Path(task_dir_path)
    hashes = {}
    for rep in _collect_verified_artifacts(d, attempt_id=attempt_id):
        for item in rep.get("verifiedArtifacts") or []:
            if isinstance(item, dict) and item.get("exists") is True and item.get("path") and item.get("sha256"):
                hashes[str(item["path"])] = item["sha256"]
    return dict(sorted(hashes.items()))


def _attempt_seq(attempt_id):
    """从 attempt_id（如 attempt_003）解析数字序号，失败返回 None。"""
    if not attempt_id:
        return None
    m = _RE_ATTEMPT_SEQ.match(_normalize_attempt_id(attempt_id))
    return int(m.group(1)) if m else None


def _max_checkpoint_seq(task_dir_path):
    """返回任务 attempts/ 下已有 checkpoint.json 的最大 attempt 序号，无则返回 None。"""
    attempts_dir = Path(task_dir_path) / "attempts"
    if not attempts_dir.is_dir():
        return None
    max_seq = None
    try:
        for child in attempts_dir.iterdir():
            if child.is_dir() and (child / "checkpoint.json").is_file():
                seq = _attempt_seq(child.name)
                if seq is not None and (max_seq is None or seq > max_seq):
                    max_seq = seq
    except OSError:
        return None
    return max_seq


def write_attempt_checkpoint(
    task_dir_path,
    attempt_id,
    status=None,
    *,
    stage=None,
    session_id=None,
    review_verdict=None,
    task_id=None,
):
    """原子写入三级检查点 attempts/attempt_<seq>/checkpoint.json。

    v2.5 幂等与单调校验：
    - 旧 attempt（seq < 已有最大检查点 seq）不覆盖/不写入新检查点，直接返回 None。
    - 同 attempt 同 stage 且核心内容一致时，复用原 updatedAt 保证文件内容完全一致。
    """
    d = Path(task_dir_path)
    norm_id = _normalize_attempt_id(attempt_id)
    cur_seq = _attempt_seq(norm_id)
    max_seq = _max_checkpoint_seq(d)
    if cur_seq is not None and max_seq is not None and cur_seq < max_seq:
        return None

    cp_file = checkpoint_path(d, norm_id)

    if status is None:
        try:
            status = normalize_status_dict(
                json.loads((d / "status.json").read_text(encoding="utf-8"))
            )
        except (OSError, ValueError):
            status = {}

    prev_cp = None
    if cp_file.is_file():
        try:
            prev_cp = json.loads(cp_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            prev_cp = None

    resolved_task_id = task_id or status.get("id") or d.name
    # v3.0.1: 检查点记冻结哈希（当前文件哈希单列），并锚定事件
    # 链头，events.jsonl 被截断时可在审查校验时检出。
    _evidence = _verify_frozen_evidence(d)
    brief_hash = _evidence["expectedBriefHash"]
    acceptance_hash = _evidence["expectedAcceptanceHash"]
    _event_count, _last_event_hash = _event_chain_head(d)

    dispatch_files, report_files, verified_artifacts = _collect_attempt_files_and_artifacts(d, norm_id)

    prev_session = (
        (prev_cp.get("recovery") or {}).get("session_id")
        if isinstance(prev_cp, dict)
        else None
    )
    resolved_session = session_id if session_id is not None else prev_session

    prev_verdict = (
        (prev_cp.get("attempt") or {}).get("review_verdict")
        if isinstance(prev_cp, dict)
        else None
    )
    resolved_verdict = (
        review_verdict
        if review_verdict is not None
        else (status.get("lastReviewVerdict") if status.get("lastReviewVerdict") is not None else prev_verdict)
    )

    attempts_list = status.get("attempts") or []
    retry_count = max(0, len(attempts_list) - 1) if attempts_list else 0
    rework_count = int(status.get("reviewRounds") or 0)

    cp = {
        "schema": 1,
        "updatedAt": _now_iso(),
        "stage": stage or "updated",
        "task": {
            "task_id": resolved_task_id,
            "brief_hash": brief_hash,
            "acceptance_hash": acceptance_hash,
            "current_brief_hash": _evidence["currentBriefHash"],
            "current_acceptance_hash": _evidence["currentAcceptanceHash"],
            "status": normalize_status(status.get("status")),
            "attempt_id": norm_id,
        },
        "attempt": {
            "supervisor_employee_id": status.get("supervisorEmployeeId"),
            "executor_employee_id": status.get("executorEmployeeId"),
            "reviewer_employee_id": status.get("reviewerEmployeeId"),
            "dispatch_files": dispatch_files,
            "report_files": report_files,
            "verified_artifacts": verified_artifacts,
            "review_verdict": resolved_verdict,
            "retry_count": retry_count,
            "rework_count": rework_count,
        },
        "recovery": {
            "pid": status.get("pid"),
            "last_heartbeat": status.get("heartbeatAt"),
            "last_event": _last_event_summary(d),
            "event_count": _event_count,
            "last_event_hash": _last_event_hash,
            "session_id": resolved_session,
        },
    }
    if isinstance(prev_cp, dict) and prev_cp.get("stage") == cp["stage"]:
        prev_core = {k: v for k, v in prev_cp.items() if k != "updatedAt"}
        cur_core = {k: v for k, v in cp.items() if k != "updatedAt"}
        if prev_core == cur_core and prev_cp.get("updatedAt"):
            cp["updatedAt"] = prev_cp["updatedAt"]

    cp_file.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        cp_file,
        json.dumps(cp, ensure_ascii=False, indent=2) + "\n",
    )
    return cp


def read_attempt_checkpoint(task_dir_path, attempt_id=None):
    """读取指定或最新的 attempt checkpoint.json；不存在返回 None。"""
    d = Path(task_dir_path)
    if attempt_id is not None:
        cp_file = checkpoint_path(d, attempt_id)
        if not cp_file.is_file():
            return None
        try:
            data = json.loads(cp_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    attempts_dir = d / "attempts"
    if not attempts_dir.is_dir():
        return None
    candidates = []
    try:
        for child in attempts_dir.iterdir():
            if child.is_dir() and (child / "checkpoint.json").is_file():
                candidates.append(child)
    except OSError:
        return None
    if not candidates:
        return None
    candidates.sort(key=lambda p: (_attempt_seq(p.name) if _attempt_seq(p.name) is not None else -1, p.name))
    try:
        data = json.loads((candidates[-1] / "checkpoint.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def bind_review_hashes(task_dir_path, review_result=None, attempt_id=None):
    """为 review.json 绑定 artifactHashes 与冻结 briefHash/acceptanceHash。

    v3.0.1: 绑冻结值而非当前文件哈希，被改过的 brief/acceptance
    不会被这里洗白成与 review.json 一致。
    """
    d = Path(task_dir_path)
    review_path = d / "review.json"
    payload = {}
    if review_path.is_file():
        try:
            loaded = json.loads(review_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                payload = loaded
        except (OSError, ValueError):
            payload = {}

    if review_result:
        payload.setdefault("schema", 1)
        payload["verdict"] = review_result.get("verdict", payload.get("verdict"))
        payload["findings"] = list(review_result.get("findings") or payload.get("findings") or [])
        if attempt_id or review_result.get("attemptId"):
            payload["attemptId"] = attempt_id or review_result.get("attemptId")
        payload.setdefault("reviewedAt", review_result.get("reviewedAt") or _now_iso())
    elif not payload:
        payload = {"schema": 1, "attemptId": attempt_id, "reviewedAt": _now_iso()}

    evidence = _verify_frozen_evidence(
        d, attempt_id=attempt_id or payload.get("attemptId"))
    payload["briefHash"] = evidence["expectedBriefHash"]
    payload["acceptanceHash"] = evidence["expectedAcceptanceHash"]
    payload["artifactHashes"] = _collect_verified_artifact_hashes(
        d, attempt_id=attempt_id or payload.get("attemptId"))

    atomic_write_text(
        review_path,
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
    )
    return payload


def verify_checkpoint_artifacts(task_dir_path, attempt_id=None, *, emit=True, task_id=None):
    """核验磁盘产物哈希是否与检查点一致；发现篡改时发射 artifact_tampered 事件并返回明细列表。"""
    d = Path(task_dir_path)
    cp = read_attempt_checkpoint(d, attempt_id=attempt_id)
    if not isinstance(cp, dict):
        return []

    expected_hashes = {}
    for item in (cp.get("attempt") or {}).get("verified_artifacts") or []:
        if isinstance(item, dict) and item.get("exists") is True and item.get("path") and item.get("sha256"):
            expected_hashes[str(item["path"])] = item["sha256"]

    if not expected_hashes:
        return []

    base_resolved = d.resolve()
    tampered = []
    for rel_path, expected_sha in sorted(expected_hashes.items()):
        # 与 verify_claimed_artifacts 一致：绝对路径产物（任务目录
        # 外交付物）按原样核验；相对路径逃出任务目录才算篡改。
        raw_target = Path(rel_path)
        target = (raw_target if raw_target.is_absolute()
                  else d / rel_path).resolve()
        if not raw_target.is_absolute():
            try:
                target.relative_to(base_resolved)
            except ValueError:
                tampered.append({"path": rel_path, "expected": expected_sha, "actual": None, "reason": "path_escape"})
                continue
        if not target.is_file():
            tampered.append({"path": rel_path, "expected": expected_sha, "actual": None, "reason": "missing"})
            continue
        actual_sha = _sha256_file(target)
        if actual_sha != expected_sha:
            tampered.append({"path": rel_path, "expected": expected_sha, "actual": actual_sha, "reason": "hash_mismatch"})

    if tampered and emit:
        cp_task = cp.get("task") or {}
        resolved_tid = task_id or cp_task.get("task_id") or d.name
        resolved_att = attempt_id or cp_task.get("attempt_id")
        emit_event(
            d,
            "system",
            "artifact_tampered",
            {
                "attemptId": resolved_att,
                "tampered": tampered,
                "count": len(tampered),
            },
            attempt_id=resolved_att,
            task_id=resolved_tid,
        )
    return tampered


def recover_tasks(tasks_dir, stale_seconds=180):
    """启动崩溃恢复：扫描 tasks_dir，恢复平台状态并返回每任务恢复报告。

    规则：
    - running / reviewing 且心跳过期 + PID 已死 -> interrupted（走 transition_status, event=crash_recovered）
    - blocked -> 保持 blocked 并记录 blockCause
    - completed / failed / interrupted 等 -> 不动（幂等）
    - 同时校验检查点产物哈希，发现篡改发射 artifact_tampered 事件
    """
    from datetime import datetime as _dt, timezone as _tz

    root = Path(tasks_dir)
    if not root.is_dir():
        return []

    report = []
    task_dirs = sorted(
        (p for p in root.iterdir() if p.is_dir() and (p / "status.json").is_file()),
        key=lambda p: p.name,
    )

    for d in task_dirs:
        try:
            status = normalize_status_dict(
                json.loads((d / "status.json").read_text(encoding="utf-8"))
            )
        except (OSError, ValueError):
            continue
        if not isinstance(status, dict):
            continue

        tid = status.get("id") or d.name
        cur_state = normalize_status(status.get("status"))
        cp = read_attempt_checkpoint(d)
        cp_attempt = (
            (cp.get("task") or {}).get("attempt_id")
            if isinstance(cp, dict)
            else status.get("attemptId")
        )

        # 检查产物篡改（不静默通过）
        verify_checkpoint_artifacts(d, attempt_id=cp_attempt, emit=True, task_id=tid)

        if cur_state in ("running", "reviewing"):
            stamp = status.get("heartbeatAt") or status.get("updatedAt") or ""
            try:
                when = _dt.fromisoformat(str(stamp).replace("Z", "+00:00"))
                age = (_dt.now(_tz.utc) - when).total_seconds()
            except ValueError:
                age = stale_seconds + 1

            pid = status.get("pid")
            pid_alive = _is_pid_alive(pid) if pid is not None else False
            hb_expired = age > stale_seconds

            if hb_expired and not pid_alive:
                def _guard(fresh, _st=status):
                    return bool(
                        fresh
                        and normalize_status(fresh.get("status")) in ("running", "reviewing")
                        and fresh.get("heartbeatAt") == _st.get("heartbeatAt")
                        and fresh.get("pid") == _st.get("pid")
                        and fresh.get("attemptId") == _st.get("attemptId")
                    )

                try:
                    updated = transition_status(
                        d,
                        "interrupted",
                        "crash_recovered",
                        "system",
                        detail=f"stale {int(age)}s, pid dead",
                        extra_fields={"blockCause": "crash_recovered"},
                        guard=_guard,
                        task_id=tid,
                    )
                except (OSError, ValueError):
                    updated = None

                if updated is not None:
                    if cp_attempt:
                        try:
                            write_attempt_checkpoint(
                                d, cp_attempt, status=updated, stage="crash_recovered", task_id=tid
                            )
                        except OSError:
                            pass
                    _record_decision_terminal(d, updated, None)
                    inbox_rec = recover_inbox_messages(d, task_id=tid)
                    report.append({
                        "task_id": tid,
                        "from": cur_state,
                        "to": "interrupted",
                        "last_event": _last_event_summary(d),
                        "checkpoint_attempt": cp_attempt,
                        "inbox_recovery": inbox_rec,
                    })
                    continue

            inbox_rec = recover_inbox_messages(
                d, task_id=tid, exclude_attempt_id=status.get("attemptId")
            )
            report.append({
                "task_id": tid,
                "from": cur_state,
                "to": cur_state,
                "last_event": _last_event_summary(d),
                "checkpoint_attempt": cp_attempt,
                "inbox_recovery": inbox_rec,
            })
            continue

        if cur_state == "blocked":
            block_cause = status.get("blockCause") or "unknown"
            inbox_rec = recover_inbox_messages(d, task_id=tid)
            report.append({
                "task_id": tid,
                "from": "blocked",
                "to": "blocked",
                "blockCause": block_cause,
                "last_event": _last_event_summary(d),
                "checkpoint_attempt": cp_attempt,
                "inbox_recovery": inbox_rec,
            })
            continue

        # completed / failed / interrupted / idle / paused / waiting_approval / rejected：不动
        inbox_rec = recover_inbox_messages(d, task_id=tid)
        report.append({
            "task_id": tid,
            "from": cur_state,
            "to": cur_state,
            "last_event": _last_event_summary(d),
            "checkpoint_attempt": cp_attempt,
            "inbox_recovery": inbox_rec,
        })

    return report


# ── v2.4: 上下文交接摘要（context/handoff.md, progress.md, failure_summary.md）──

def write_attempt_context(
    task_dir_path,
    attempt_id,
    status=None,
    *,
    review_result=None,
    last_error=None,
    failure_reason=None,
    task_id=None,
):
    """基于结构化事实（status/events/checkpoint/review/verifiedArtifacts）原子生成
    context/handoff.md、context/progress.md、context/failure_summary.md。
    不调用模型，不编造，不塞历史 stdout 或旧轮次 report 全文。
    """
    d = Path(task_dir_path)
    norm_id = _normalize_attempt_id(attempt_id)
    if status is None:
        try:
            status = normalize_status_dict(
                json.loads((d / "status.json").read_text(encoding="utf-8"))
            )
        except (OSError, ValueError):
            status = {}

    cur_state = normalize_status(status.get("status"))
    resolved_task_id = task_id or status.get("id") or d.name
    now_ts = _now_iso()
    attempts = list(status.get("attempts") or [])
    swaps = list(status.get("swaps") or [])
    events = read_events(d, limit=None)
    cp = read_attempt_checkpoint(d, norm_id) or {}
    reports = _collect_verified_artifacts(d)

    # 按路径聚合最新 verifiedArtifacts（存在与缺失分开）
    verified_exists = {}
    verified_missing = {}
    for rep in reports:
        for item in rep.get("verifiedArtifacts") or []:
            if not isinstance(item, dict) or not item.get("path"):
                continue
            p_str = str(item["path"])
            if item.get("exists") is True:
                verified_exists[p_str] = item
                verified_missing.pop(p_str, None)
            else:
                if p_str not in verified_exists:
                    verified_missing[p_str] = item

    # 提取最新 review 结论与 findings
    rev_verdict = None
    rev_findings = []
    if isinstance(review_result, dict):
        rev_verdict = review_result.get("verdict")
        rev_findings = [str(x).strip() for x in (review_result.get("findings") or []) if str(x).strip()]
    else:
        for ev in reversed(events):
            if ev.get("type") == "review_finished":
                data = ev.get("data") or {}
                rev_verdict = data.get("verdict")
                rev_findings = [str(x).strip() for x in (data.get("findings") or []) if str(x).strip()]
                break
        if rev_verdict is None:
            rev_verdict = status.get("lastReviewVerdict")

    # 收集 artifact_tampered 记录
    tampered_paths = []
    for ev in events:
        if ev.get("type") == "artifact_tampered":
            for item in (ev.get("data") or {}).get("tampered") or []:
                p = item.get("path") if isinstance(item, dict) else str(item)
                if p and p not in tampered_paths:
                    tampered_paths.append(p)

    # 1) 已完成事实
    done_lines = []
    for att in attempts:
        aid = att.get("id") or "?"
        if att.get("code") == 0 and att.get("verdict") == "pass":
            done_lines.append(
                f"- 监工轮次 {aid} 通过（supervisor={att.get('supervisor')}, executor={att.get('executor')}）"
            )
    for rep in reports:
        if rep.get("status") == "done":
            done_lines.append(
                f"- 执行汇报 {rep.get('file') or '(unknown)'}（attempt={rep.get('attemptId')}, seq={rep.get('seq')}, status=done）"
            )
    if rev_verdict == "PASS":
        done_lines.append(f"- 独立 Reviewer 复核通过（attempt={norm_id}）")
    if not done_lines:
        done_lines.append("- (无)")

    # 2) 已验证产物（路径 + 哈希前8位）
    artifact_lines = []
    for p_str in sorted(verified_exists.keys()):
        item = verified_exists[p_str]
        sha = str(item.get("sha256") or "")
        sha8 = sha[:8] if sha else "n/a"
        size = item.get("size")
        size_part = f", size={size}B" if size is not None else ""
        artifact_lines.append(f"- {p_str} (sha256: {sha8}{size_part})")
    if not artifact_lines:
        artifact_lines.append("- (无)")

    # 3) 失败原因（纯事实）
    fail_lines = []
    for att in attempts:
        aid = att.get("id") or "?"
        if att.get("timedOut"):
            fail_lines.append(f"- 轮次 {aid} 运行超时（supervisor={att.get('supervisor')}）")
        elif att.get("code") not in (None, 0):
            fail_lines.append(f"- 轮次 {aid} 退出码非 0（exit={att.get('code')}, supervisor={att.get('supervisor')}）")
        elif att.get("verdict") == "fail":
            fail_lines.append(f"- 轮次 {aid} 监工判定 FAIL")
    if rev_verdict in ("NEEDS_REVISION", "FAIL"):
        fail_lines.append(f"- Reviewer 判定 {rev_verdict}（findings={len(rev_findings)} 条）")
        for idx, f_item in enumerate(rev_findings, 1):
            fail_lines.append(f"  * Finding {idx}: {f_item}")
    if tampered_paths:
        fail_lines.append(f"- 检测到审查期间产物哈希不一致: {', '.join(tampered_paths)}")
    if verified_missing:
        fail_lines.append(f"- 声称产物不存在: {', '.join(sorted(verified_missing.keys()))}")
    if failure_reason:
        fail_lines.append(f"- 失败归因: {failure_reason}")
    elif status.get("failureReason"):
        fail_lines.append(f"- 失败归因: {status.get('failureReason')}")
    if status.get("failureKind"):
        fail_lines.append(f"- failureKind: {status.get('failureKind')}")
    if status.get("blockCause"):
        fail_lines.append(f"- blockCause: {status.get('blockCause')}")
    if last_error:
        short_err = " ".join(str(last_error).split())[:300]
        if short_err:
            fail_lines.append(f"- 最近错误摘录（完整日志见 run.log）: {short_err}")
    has_failure = bool(fail_lines)
    if not fail_lines:
        fail_lines.append("- (无)")

    # 4) 未完成事实
    todo_lines = []
    if cur_state == "completed":
        todo_lines.append("- (无，任务已完成)")
    else:
        if rev_verdict == "NEEDS_REVISION":
            todo_lines.append(f"- 修复 Reviewer 提出的 {len(rev_findings)} 条问题并重新核验")
        elif rev_verdict != "PASS":
            todo_lines.append("- 尚未通过独立 Reviewer 复核")
        if verified_missing:
            todo_lines.append(f"- 补齐缺失产物: {', '.join(sorted(verified_missing.keys()))}")
        if not todo_lines:
            todo_lines.append(f"- 当前任务状态为 {cur_state}，待继续推进至验收通过")

    # 5) 下一轮注意
    next_lines = []
    if rev_findings:
        next_lines.append("- 优先逐条修复上方 Reviewer findings，再重新运行执行与验收。")
    if verified_exists:
        next_lines.append("- 已验证产物若无需修改请保持原样，避免无谓覆盖。")
    next_lines.append(
        f"- 完整证据与日志位于 attempts/{norm_id}/checkpoint.json、executor/、run.log、events.jsonl、review.json，请按需读取。"
    )

    handoff_md = "\n".join([
        f"# Handoff Summary ({norm_id})",
        "",
        f"- taskId: {resolved_task_id}",
        f"- updatedAt: {now_ts}",
        f"- status: {cur_state}",
        f"- checkpointStage: {cp.get('stage') or 'unknown'}",
        "",
        "## 已完成",
        *done_lines,
        "",
        "## 已验证产物",
        *artifact_lines,
        "",
        "## 未完成",
        *todo_lines,
        "",
        "## 失败原因",
        *fail_lines,
        "",
        "## 下一轮注意",
        *next_lines,
        "",
    ])

    # progress.md
    last_ev = _last_event_summary(d)
    last_ev_str = f"{last_ev.get('type')} @ {last_ev.get('ts')}" if last_ev else "(无)"
    attempt_rows = []
    for att in attempts:
        attempt_rows.append(
            f"- {att.get('id') or '?'}: supervisor={att.get('supervisor')}, executor={att.get('executor')}, "
            f"exit={att.get('code')}, timedOut={att.get('timedOut')}, verdict={att.get('verdict') or 'none'}"
        )
    if not attempt_rows:
        attempt_rows.append("- (尚无 attempt 记录)")
    progress_md = "\n".join([
        f"# Task Progress ({resolved_task_id})",
        "",
        f"- updatedAt: {now_ts}",
        f"- status: {cur_state}",
        f"- currentAttempt: {norm_id}",
        f"- attemptsCount: {len(attempts)}",
        f"- reviewRounds: {int(status.get('reviewRounds') or 0)}",
        f"- lastReviewVerdict: {rev_verdict or 'none'}",
        f"- verifiedArtifacts: exists={len(verified_exists)}, missing={len(verified_missing)}",
        f"- eventsCount: {len(events)}",
        f"- lastEvent: {last_ev_str}",
        f"- checkpoint: attempts/{norm_id}/checkpoint.json",
        "",
        "## Attempts",
        *attempt_rows,
        "",
    ])

    # failure_summary.md
    if not has_failure and not swaps:
        failure_md = "\n".join([
            f"# Failure Summary ({resolved_task_id})",
            "",
            f"- updatedAt: {now_ts}",
            f"- currentAttempt: {norm_id}",
            "",
            "当前无失败记录。",
            "",
        ])
    else:
        swap_lines = []
        for sw in swaps:
            swap_lines.append(
                f"- {sw.get('at') or ''}: {sw.get('role')} {sw.get('from')} -> {sw.get('to')}（{sw.get('reason')}）"
            )
        failure_sections = [
            f"# Failure Summary ({resolved_task_id})",
            "",
            f"- updatedAt: {now_ts}",
            f"- currentAttempt: {norm_id}",
            f"- status: {cur_state}",
            "",
            "## 失败事实",
            *fail_lines,
        ]
        if swap_lines:
            failure_sections += ["", "## 自动换人记录", *swap_lines]
        failure_sections += [
            "",
            "## 证据索引",
            f"- checkpoint: attempts/{norm_id}/checkpoint.json",
            "- run.log",
            "- events.jsonl",
            "- review.json",
            "- executor/",
            "",
        ]
        failure_md = "\n".join(failure_sections)

    ctx_dir = d / "context"
    ctx_dir.mkdir(parents=True, exist_ok=True)
    handoff_path = ctx_dir / "handoff.md"
    progress_path = ctx_dir / "progress.md"
    failure_path = ctx_dir / "failure_summary.md"
    atomic_write_text(handoff_path, handoff_md)
    atomic_write_text(progress_path, progress_md)
    atomic_write_text(failure_path, failure_md)
    return {
        "handoff": str(handoff_path),
        "progress": str(progress_path),
        "failure_summary": str(failure_path),
    }


# ── v2.7: Needs You 中心 + 决策卡 API ──────────────────────────────────────────

_FRIENDLY_STATUS = {
    "running": {"label": "工作中", "glyph": "spinner", "tone": "neutral"},
    "reviewing": {"label": "审查中", "glyph": "spinner", "tone": "neutral"},
    "waiting_approval": {"label": "等你批准", "glyph": "question", "tone": "amber"},
    "blocked": {"label": "需要处理", "glyph": "question", "tone": "amber"},
    "completed": {"label": "已完成", "glyph": "check", "tone": "green"},
    "failed": {"label": "失败了", "glyph": "dot", "tone": "red"},
    "paused": {"label": "已暂停", "glyph": "dot", "tone": "neutral"},
    "interrupted": {"label": "已中断", "glyph": "dot", "tone": "amber"},
    "idle": {"label": "待开始", "glyph": "dot", "tone": "neutral"},
    "rejected": {"label": "已拒绝", "glyph": "dot", "tone": "red"},
}


def friendly_status(status, block_cause=None):
    """内部状态 -> UI 友好文案/字形/色调。"""
    st = normalize_status(status)
    item = _FRIENDLY_STATUS.get(st)
    if item is None:
        return {"label": "状态未知", "glyph": "dot", "tone": "neutral"}
    return dict(item)


def _decision_item(task_id, task_name, kind, status, title, reason,
                   recommended_action, actions, created_at, priority):
    return {
        "_priority": priority,
        "item": {
            "task_id": task_id,
            "task_name": task_name,
            "kind": kind,
            "status": status,
            "title": title,
            "reason": reason,
            "recommended_action": recommended_action,
            "actions": actions,
            "created_at": created_at,
        },
    }


def needs_you_items(tasks_dir):
    """扫描任务目录，收集需要老板处理的决策项，并按紧急度排序。"""
    root = Path(tasks_dir)
    if not root.is_dir():
        return []
    collected = []
    try:
        entries = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name)
    except OSError:
        return []
    for d in entries:
        status_path = d / "status.json"
        if not status_path.is_file():
            continue
        try:
            status = normalize_status_dict(
                json.loads(status_path.read_text(encoding="utf-8"))
            )
        except (OSError, ValueError):
            continue
        if not isinstance(status, dict):
            continue
        if status.get("archived"):
            continue
        st = normalize_status(status.get("status"))
        tid = status.get("id") or d.name
        name = status.get("title") or tid
        created_at = status.get("createdAt") or status.get("updatedAt") or ""

        if st == "waiting_approval":
            approval = _read_approval(d)
            if isinstance(approval, dict) and approval.get("status") in ("approved", "rejected"):
                continue
            collected.append(_decision_item(
                tid, name, "approval", st,
                "任务需要你的批准",
                "这项任务包含高风险操作，确认后才会开始执行。",
                "approve",
                [{"id": "approve", "label": "批准执行"},
                 {"id": "reject", "label": "拒绝"}],
                created_at, 0,
            ))
        elif st == "blocked":
            cause = status.get("blockCause") or ""
            if cause == "quota_exhausted":
                collected.append(_decision_item(
                    tid, name, "quota", st,
                    "额度不足，任务暂停推进",
                    "执行过程中遇到额度不足或限流，可换一位员工继续，或稍后再试。",
                    "switch_employee",
                    [{"id": "switch_employee", "label": "换替补员工"},
                     {"id": "wait_quota", "label": "等待额度恢复"},
                     {"id": "terminate", "label": "终止任务"}],
                    created_at, 1,
                ))
            elif cause == "no_reviewer":
                collected.append(_decision_item(
                    tid, name, "no_reviewer", st,
                    "没有可用的审查员工，任务未自动完成",
                    "监工已判定通过，但没有审查员工独立复核。换一位审查员工继续、配好后重跑，或由你显式跳过审查完成（审计会留痕）。",
                    "switch_employee",
                    [{"id": "switch_employee", "label": "换审查员工"},
                     {"id": "retry", "label": "已配好审查，重跑"},
                     {"id": "skip_review", "label": "跳过审查，直接完成"},
                     {"id": "terminate", "label": "终止任务"}],
                    created_at, 2,
                ))
            elif cause == "review_max_rounds":
                collected.append(_decision_item(
                    tid, name, "arbitration", st,
                    "多轮审查未通过，需要你决定",
                    "任务多次修改后仍未通过审查，请决定换人继续还是终止任务。",
                    "switch_employee",
                    [{"id": "switch_employee", "label": "换替补员工"},
                     {"id": "terminate", "label": "终止任务"}],
                    created_at, 2,
                ))
            elif cause == "evidence_tampered":
                collected.append(_decision_item(
                    tid, name, "evidence_tampered", st,
                    "任务说明或验收标准与建任务时不一致",
                    "审查时发现 brief/acceptance 或证据记录被改动，审查结论未采信。确认以当前内容为准后重新冻结并重跑，或终止任务。",
                    "retry:confirm",
                    [{"id": "retry:confirm",
                      "label": "确认当前内容，重新冻结并重跑"},
                     {"id": "terminate", "label": "终止任务"}],
                    created_at, 2,
                ))
            elif cause == "config_snapshot_corrupt":
                collected.append(_decision_item(
                    tid, name, "config_snapshot_corrupt", st,
                    "任务配置快照损坏，已暂停",
                    "为避免悄悄换成全局配置的员工，任务未启动。确认后以当前全局配置重建快照并重跑，或终止任务。",
                    "retry:confirm",
                    [{"id": "retry:confirm",
                      "label": "以当前配置重建快照并重跑"},
                     {"id": "terminate", "label": "终止任务"}],
                    created_at, 2,
                ))
            elif cause == "executor_unavailable":
                collected.append(_decision_item(
                    tid, name, "executor_unavailable", st,
                    "执行员工不可用，任务暂停推进",
                    "执行员工登录/额度故障或不合格，且替补队列无合格执行者。换一位执行员工继续，或等登录/额度恢复、配好替补后再换人重跑。",
                    "switch_employee",
                    [{"id": "switch_employee", "label": "换执行员工"},
                     {"id": "terminate", "label": "终止任务"}],
                    created_at, 1,
                ))
            else:
                collected.append(_decision_item(
                    tid, name, "blocked", st,
                    "任务遇到阻碍，需要你处理",
                    "任务目前无法自动继续，请查看详情后决定下一步。",
                    "switch_employee",
                    [{"id": "switch_employee", "label": "换替补员工"},
                     {"id": "terminate", "label": "终止任务"}],
                    created_at, 3,
                ))
        elif st == "failed":
            if status.get("failureKind") == "needs_human":
                continue
            collected.append(_decision_item(
                tid, name, "failed", st,
                "任务执行失败，可以重试",
                "任务没有顺利完成，你可以重新运行再试一次。",
                "retry",
                [{"id": "retry", "label": "重试任务"}],
                created_at, 4,
            ))
        elif st == "interrupted":
            collected.append(_decision_item(
                tid, name, "interrupted", st,
                "任务被中断，可以重新运行",
                "任务运行过程中意外中断，可以重新运行继续完成。",
                "retry",
                [{"id": "retry", "label": "重新运行"}],
                created_at, 5,
            ))

    collected.sort(key=lambda x: (x["_priority"], str(x["item"].get("created_at") or "")))
    return [x["item"] for x in collected]


def _resolve_config_arg(config):
    if config is None:
        return None
    if isinstance(config, (str, Path)):
        try:
            return load_config(config)
        except Exception:
            return None
    return config if isinstance(config, dict) else None


def _retry_baseline_hashes(d, status):
    """从 status / approval / checkpoint / audit / review 中取历史 brief/acceptance 哈希基线。"""
    brief_hash = status.get("briefHash") or status.get("brief_hash")
    acceptance_hash = status.get("acceptanceHash") or status.get("acceptance_hash")

    approval = _read_approval(d)
    if isinstance(approval, dict):
        if not brief_hash:
            brief_hash = approval.get("briefHash") or approval.get("approvedBriefHash")
        if not acceptance_hash:
            acceptance_hash = approval.get("acceptanceHash")

    if not brief_hash or not acceptance_hash:
        cp = read_attempt_checkpoint(d)
        task_cp = (cp or {}).get("task") if isinstance(cp, dict) else None
        if isinstance(task_cp, dict):
            if not brief_hash:
                brief_hash = task_cp.get("brief_hash")
            if not acceptance_hash:
                acceptance_hash = task_cp.get("acceptance_hash")

    if not acceptance_hash:
        audit_path = d / "audit.json"
        if audit_path.is_file():
            try:
                audit = json.loads(audit_path.read_text(encoding="utf-8"))
                if isinstance(audit, dict):
                    acceptance_hash = audit.get("acceptanceHash")
            except (OSError, ValueError):
                pass
    if not acceptance_hash:
        review_path = d / "review.json"
        if review_path.is_file():
            try:
                review = json.loads(review_path.read_text(encoding="utf-8"))
                if isinstance(review, dict):
                    acceptance_hash = review.get("acceptanceHash")
            except (OSError, ValueError):
                pass
    return brief_hash, acceptance_hash


def _decision_read_status(d):
    status_path = d / "status.json"
    if not status_path.is_file():
        return None
    try:
        st = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(st, dict):
        return None
    normalize_status_dict(st)
    return st


def _decision_switch_employee(d, task_id, status, config, action_id):
    if normalize_status(status.get("status")) != "blocked":
        return {"ok": False, "detail": "只有被阻塞的任务才能换人继续"}
    cfg = _resolve_config_arg(config)
    if not isinstance(cfg, dict) or not isinstance(cfg.get("roles"), dict):
        return {"ok": False, "detail": "缺少有效的配置，无法换人"}

    target = None
    if ":" in action_id:
        target = action_id.split(":", 1)[1].strip() or None

    cause = status.get("blockCause") or ""
    if cause in ("evidence_tampered", "config_snapshot_corrupt"):
        # 换人解决不了证据/快照完整性问题，且快照同步会失败；
        # 引导老板走 retry:confirm 的显式确认路径。
        return {"ok": False,
                "detail": "该阻塞是证据/配置快照完整性问题，换人无法解决，"
                          "请确认后以 retry:confirm 重新冻结/重建快照"}
    if cause in ("review_max_rounds", "no_reviewer"):
        role_name = "reviewer"
    elif cause == "executor_unavailable":
        # v3.5: 执行者不可用时换执行工位的人，不是监工。
        role_name = "executor"
    else:
        role_name = "supervisor"
    role = cfg["roles"].get(role_name)
    if not isinstance(role, dict):
        return {"ok": False, "detail": f"未配置可用的 {role_name} 工位"}

    current_id = status.get(f"{role_name}EmployeeId") or role.get("employeeId")
    if target:
        candidates = [target]
    else:
        candidates = []
        for cid in [role.get("employeeId")] + list(role.get("fallback") or []):
            if cid and cid != current_id and cid not in candidates:
                candidates.append(cid)
    if not candidates:
        return {"ok": False, "detail": "没有可用的替补员工"}

    chosen = None
    last_err = ""
    for cid in candidates:
        if not target and cid == current_id:
            continue
        emp = get_employee(cfg, cid)
        if emp is None:
            last_err = f"员工不存在: {cid}"
            continue
        if emp.get("enabled") is False:
            last_err = f"员工已停用: {cid}"
            continue
        try:
            hc = health_check_employee(cfg, emp)
        except Exception as exc:
            last_err = f"{cid} 健康检查异常: {exc}"
            continue
        if hc.get("ok"):
            chosen = cid
            break
        last_err = f"{cid} 健康检查未通过: {hc.get('detail') or '未知原因'}"
    if chosen is None:
        return {"ok": False, "detail": "换人失败：" + (last_err or "没有健康的替补员工")}

    role_before = copy.deepcopy(cfg["roles"].get(role_name))
    try:
        swap_info = swap_role(cfg, role_name, chosen)
    except Exception as exc:
        return {"ok": False, "detail": f"换人失败：{exc}"}

    swap_rec = {
        "at": _now_iso(), "role": role_name,
        "from": swap_info.get("from"), "to": chosen,
        "reason": "老板决策换人",
    }
    extra = {
        "blockCause": None,
        "failureKind": None,
        "heartbeatAt": _now_iso(),
    }
    extra[f"{role_name}EmployeeId"] = chosen
    try:
        updated = transition_status(
            d, "running", "resume", "boss",
            detail=f"switch_employee {swap_info.get('from')} -> {chosen}",
            extra_fields=extra,
            task_id=task_id,
        )
    except InvalidTransition as exc:
        return {"ok": False, "detail": f"状态转换失败：{exc}"}
    if not isinstance(updated, dict) or normalize_status(updated.get("status")) != "running":
        return {"ok": False, "detail": "换人后状态未成功切换"}

    def _record_swap(st):
        swaps = list(st.get("swaps") or [])
        swaps.append(swap_rec)
        st["swaps"] = swaps

    update_status(d, _record_swap)

    # v2.9: 配置保存失败不静默。config 是路径时由 engine 落盘；
    # 失败则回滚角色映射 + 状态转回 blocked（running->blocked 合法）
    # + 写审计事件 config_save_failed，返回 ok=False。config 是
    # dict 时落盘归 bridge，返回 configDirty=True 提示其保存。
    config_is_path = isinstance(config, (str, Path))
    if config_is_path:
        try:
            save_config(cfg, config)
        except Exception as exc:
            cfg["roles"][role_name] = role_before

            def _unrecord_swap(st):
                st["swaps"] = [x for x in (st.get("swaps") or [])
                               if x != swap_rec]

            try:
                update_status(d, _unrecord_swap)
            except Exception:
                pass
            try:
                transition_status(
                    d, "blocked", "task_blocked", "system",
                    detail=f"config save failed after switch_employee: {exc}",
                    extra_fields={
                        "blockCause": status.get("blockCause"),
                        "failureKind": status.get("failureKind"),
                        f"{role_name}EmployeeId":
                            status.get(f"{role_name}EmployeeId"),
                    },
                    task_id=task_id,
                )
            except Exception:
                pass
            emit_event(
                d, "system", "config_save_failed",
                {"role": role_name, "from": swap_info.get("from"),
                 "to": chosen, "error": str(exc)},
                task_id=task_id,
            )
            return {"ok": False,
                    "detail": f"换人后配置保存失败，已回滚：{exc}"}

    # 同步任务配置快照，否则下一次 run_task 会按旧快照把人换回去。
    def _sync_snapshot(snap_cfg):
        try:
            swap_role(snap_cfg, role_name, chosen)
        except Exception:
            snap_cfg.setdefault("roles", {})[role_name] = copy.deepcopy(
                cfg["roles"].get(role_name))

    _update_task_config_snapshot(d, _sync_snapshot)
    emit_event(
        d, "boss", "employee_switched",
        {"role": role_name, "from": swap_info.get("from"), "to": chosen},
        task_id=task_id,
    )
    result = {"ok": True,
              "detail": f"已切换{role_name}为 {chosen}，任务继续运行"}
    if isinstance(config, dict):
        result["configDirty"] = True
    elif config_is_path:
        result["configDirty"] = False
    return result


def _refresh_snapshot_from_config(d, config):
    """重试决策时把当前配置刷新进任务快照（老板配好员工后重跑生效）。

    保留快照原 tasksDir（任务目录定位不变）。无配置/解析失败则不动。
    """
    cfg = _resolve_config_arg(config)
    if not isinstance(cfg, dict):
        return False

    def _mutate(snap_cfg):
        old_tasks_dir = (snap_cfg.get("settings") or {}).get("tasksDir")
        snap_cfg.clear()
        snap_cfg.update(copy.deepcopy(cfg))
        if old_tasks_dir:
            snap_cfg.setdefault("settings", {})["tasksDir"] = old_tasks_dir

    return _update_task_config_snapshot(d, _mutate)


def _record_decision_terminal(d, status, config):
    """决策直接到达终态（reject/skip_review/terminate）时沉淀记忆。"""
    config_path = config if isinstance(config, (str, Path)) else None
    if config_path is None:
        derived = Path(d).resolve().parent.parent / "config.json"
        if not derived.is_file() and not os.environ.get(
                "AGENT_LOOP_MEMORY_DIR"):
            return
        config_path = derived if derived.is_file() else None
    _record_task_memory_safe(d, status, config_path)


def apply_decision(task_dir, action_id, config=None):
    """执行老板决策动作；只有动作验真成功后才转换任务状态。"""
    d = Path(task_dir)
    status = _decision_read_status(d)
    if status is None:
        return {"ok": False, "detail": "任务状态文件不存在或无法读取"}
    if not action_id:
        return {"ok": False, "detail": "缺少决策动作"}
    action_raw = str(action_id).strip()
    action = action_raw.split(":", 1)[0].strip().lower()
    task_id = status.get("id") or d.name
    cur = normalize_status(status.get("status"))

    if action == "approve":
        if cur != "waiting_approval":
            return {"ok": False, "detail": "当前任务不在等待审批，无法批准"}
        try:
            approve_task(d, approver="boss")
        except Exception as exc:
            return {"ok": False, "detail": f"审批失败：{exc}"}
        brief_text, acceptance_text = _read_task_brief_acceptance(d)
        brief_hash = _sha256_text(brief_text)
        approval = _read_approval(d)
        if not (isinstance(approval, dict)
                and approval.get("status") == "approved"
                and approval.get("approvedBriefHash") == brief_hash):
            return {"ok": False, "detail": "审批结果校验失败"}
        return {"ok": True, "detail": "已批准，任务可以开始执行"}

    if action == "reject":
        if cur != "waiting_approval":
            return {"ok": False, "detail": "当前任务不在等待审批，无法拒绝"}
        try:
            reject_task(d, approver="boss", reason="老板拒绝执行")
        except Exception as exc:
            return {"ok": False, "detail": f"拒绝失败：{exc}"}
        approval = _read_approval(d)
        after = _decision_read_status(d) or {}
        if not (isinstance(approval, dict)
                and approval.get("status") == "rejected"
                and normalize_status(after.get("status")) == "rejected"):
            return {"ok": False, "detail": "拒绝结果校验失败"}
        _record_decision_terminal(d, after, config)
        return {"ok": True, "detail": "已拒绝该任务"}

    if action == "switch_employee":
        return _decision_switch_employee(d, task_id, status, config, action_raw)

    if action == "wait_quota":
        if cur != "blocked":
            return {"ok": False, "detail": "只有被阻塞的任务才能记录等待"}
        now = _now_iso()

        def _mutate(st):
            st["quotaWaiting"] = True
            st["quotaWaitCount"] = int(st.get("quotaWaitCount") or 0) + 1
            st["lastQuotaWaitAt"] = now

        updated = update_status(d, _mutate)
        if normalize_status(updated.get("status")) != "blocked" or not updated.get("quotaWaiting"):
            return {"ok": False, "detail": "记录等待失败"}
        emit_event(d, "boss", "quota_wait_recorded",
                   {"count": updated.get("quotaWaitCount"), "at": now},
                   task_id=task_id)
        return {"ok": True, "detail": "已记录等待，任务保持暂停"}

    if action == "retry":
        if cur == "blocked" and status.get("blockCause") == "no_reviewer":
            try:
                updated = transition_status(
                    d, "running", "resume", "boss",
                    detail="retry after no_reviewer block",
                    extra_fields={"blockCause": None, "failureKind": None,
                                  "failureReason": "",
                                  "retryRequestedAt": _now_iso()},
                    task_id=task_id,
                )
            except InvalidTransition as exc:
                return {"ok": False, "detail": f"状态转换失败：{exc}"}
            if not isinstance(updated, dict) or normalize_status(updated.get("status")) != "running":
                return {"ok": False, "detail": "重试状态切换失败"}
            _refresh_snapshot_from_config(d, config)
            return {"ok": True, "detail": "已重新启动任务（将再次走独立审查）"}
        if cur == "blocked" and status.get("blockCause") in (
                "evidence_tampered", "config_snapshot_corrupt"):
            confirmed = action_raw.lower() in (
                "retry:confirm", "retry_confirm", "confirm_retry")
            if not confirmed:
                return {"ok": False,
                        "detail": "证据/配置快照完整性阻塞需老板显式确认"
                                  "（retry:confirm）后才能重跑"}
            if status.get("blockCause") == "evidence_tampered":
                # 事件流本身损坏（断链/截断/缺失）靠重新冻结修不
                # 好，明确拒绝而不是让老板确认后又被拦一次；需恢复
                # events.jsonl 备份或终止任务。
                _unfixable = {"event_chain_broken", "events_missing",
                              "checkpoint_event_anchor_mismatch"}
                _kinds = {m["kind"] for m in _verify_frozen_evidence(
                    d, attempt_id=status.get("attemptId"))["mismatches"]}
                if _kinds & _unfixable:
                    return {"ok": False,
                            "detail": "events.jsonl 事件流已损坏（断链/截断/"
                                      "缺失），确认重新冻结也无法修复，"
                                      "请恢复备份或终止任务"}
                # 老板确认以当前 brief/acceptance 为准：重新冻结
                # 三处记录。不刷新配置快照的员工配置，避免顺带换人。
                _refreeze_evidence(d, "retry_confirm", actor="boss")
                detail = "已按当前 brief/acceptance 重新冻结并重新启动任务"
            else:
                cfg = _resolve_config_arg(config)
                if not isinstance(cfg, dict):
                    return {"ok": False,
                            "detail": "缺少当前全局配置，无法重建任务配置快照"}
                evidence = _verify_frozen_evidence(d)
                _write_task_config_snapshot(
                    d, copy.deepcopy(cfg),
                    evidence={
                        "briefHash": evidence["frozenBriefHash"]
                        or evidence["currentBriefHash"],
                        "acceptanceHash": evidence["frozenAcceptanceHash"]
                        or evidence["currentAcceptanceHash"],
                    })
                emit_event(d, "boss", "config_snapshot_rebuilt",
                           {"reason": "boss confirmed rebuild from "
                                      "current global config"},
                           task_id=task_id)
                detail = "已以当前全局配置重建任务配置快照并重新启动任务"
            _extra = {
                "blockCause": None, "failureKind": None,
                "failureReason": "",
                "evidenceMismatches": None,
                "retryRequestedAt": _now_iso(),
            }
            if status.get("blockCause") == "config_snapshot_corrupt":
                _extra["configSnapshot"] = "present"
                _extra["configSnapshotLegacy"] = False
            try:
                updated = transition_status(
                    d, "running", "resume", "boss",
                    detail="retry:confirm after "
                           f"{status.get('blockCause')}",
                    extra_fields=_extra,
                    task_id=task_id,
                )
            except InvalidTransition as exc:
                return {"ok": False, "detail": f"状态转换失败：{exc}"}
            if not isinstance(updated, dict) \
                    or normalize_status(updated.get("status")) != "running":
                return {"ok": False, "detail": "重试状态切换失败"}
            return {"ok": True, "detail": detail}
        if cur not in ("failed", "interrupted"):
            return {"ok": False, "detail": "当前任务状态不支持重试"}
        brief_text, acceptance_text = _read_task_brief_acceptance(d)
        brief_hash = _sha256_text(brief_text)
        acceptance_hash = _sha256_text(acceptance_text)
        base_brief, base_acceptance = _retry_baseline_hashes(d, status)
        changed = []
        if base_brief and base_brief != brief_hash:
            changed.append("任务说明")
        if base_acceptance and base_acceptance != acceptance_hash:
            changed.append("验收标准")
        confirmed = (
            action_raw.lower() in ("retry:confirm", "retry_confirm", "confirm_retry")
            or bool(status.get("retryConfirmed"))
            or bool(status.get("confirmed"))
            or (d / "retry_confirm.json").is_file()
        )
        if changed and not confirmed:
            return {
                "ok": False,
                "detail": f"{'、'.join(changed)}已修改，请确认后再重试",
            }
        extra = {
            "failureKind": None,
            "failureReason": "",
            "blockCause": None,
            "retryRequestedAt": _now_iso(),
            "briefHash": brief_hash,
            "acceptanceHash": acceptance_hash,
        }
        try:
            updated = transition_status(
                d, "running", "retry", "boss",
                detail="retry by boss" + (" (confirmed)" if confirmed and changed else ""),
                extra_fields=extra,
                task_id=task_id,
            )
        except InvalidTransition as exc:
            return {"ok": False, "detail": f"状态转换失败：{exc}"}
        if not isinstance(updated, dict) or normalize_status(updated.get("status")) != "running":
            return {"ok": False, "detail": "重试状态切换失败"}
        _refresh_snapshot_from_config(d, config)
        # v3.0.1: 确认改动后三处冻结记录同步更新；未改动时只补
        # 快照里缺失的 evidence，不覆盖已有记录掩盖不一致。
        if changed and confirmed:
            _sync_snapshot_evidence(d, brief_hash, acceptance_hash)
            emit_event(d, "boss", "evidence_refrozen",
                       {"briefHash": brief_hash,
                        "acceptanceHash": acceptance_hash,
                        "reason": "retry_confirm"},
                       task_id=task_id)
        else:
            _sync_snapshot_evidence(d, brief_hash, acceptance_hash,
                                    only_if_absent=True)
        return {"ok": True, "detail": "已重新启动任务"}

    if action == "skip_review":
        if cur != "blocked" or status.get("blockCause") != "no_reviewer":
            return {"ok": False, "detail": "只有无审查员工被阻塞的任务才能跳过审查"}
        try:
            updated = transition_status(
                d, "completed", "review_skipped_by_boss", "boss",
                detail="boss explicitly skipped independent review (no reviewer)",
                extra_fields={"blockCause": None, "failureKind": None,
                              "failureReason": "",
                              "reviewSkippedByBoss": True,
                              "lastReviewVerdict": "SKIPPED_BY_BOSS"},
                task_id=task_id,
            )
        except InvalidTransition as exc:
            return {"ok": False, "detail": f"状态转换失败：{exc}"}
        if (not isinstance(updated, dict)
                or normalize_status(updated.get("status")) != "completed"
                or not updated.get("reviewSkippedByBoss")):
            return {"ok": False, "detail": "跳过审查状态校验失败"}
        emit_event(d, "boss", "review_skipped_by_boss",
                   {"reason": "no_reviewer"}, task_id=task_id)
        write_task_audit(d, updated, task_id=task_id)
        _record_decision_terminal(d, updated, config)
        return {"ok": True, "detail": "已按你的决定跳过独立审查并完成（审计已留痕）"}

    if action == "terminate":
        if cur != "blocked":
            return {"ok": False, "detail": "只有被阻塞的任务才能人工终止"}
        try:
            updated = transition_status(
                d, "failed", "fail_blocked", "boss",
                detail="人工终止",
                extra_fields={
                    "failureKind": "needs_human",
                    "failureReason": "老板人工终止任务",
                },
                task_id=task_id,
            )
        except InvalidTransition as exc:
            return {"ok": False, "detail": f"状态转换失败：{exc}"}
        if (not isinstance(updated, dict)
                or normalize_status(updated.get("status")) != "failed"
                or updated.get("failureKind") != "needs_human"):
            return {"ok": False, "detail": "终止状态校验失败"}
        _record_decision_terminal(d, updated, config)
        return {"ok": True, "detail": "已终止该任务"}

    return {"ok": False, "detail": f"未知决策动作: {action_raw}"}


# ---------------------------------------------------------------------------
# v3.3 绩效统计（只读聚合）
# ---------------------------------------------------------------------------
# 口径总览（前端按此形状渲染，字段名不要改）：
# - calls（直接调用次数）= supervisor attempts 数 + reviewer
#   review_started 数。executor 由监工在运行中调度、平台不直接调用，
#   单列 participations（attempts 中作为 executor 出现的次数），不计入
#   calls。额度只报调用次数，不估算/编造 token 或额度消耗。
# - 终态 = TERMINAL_TASK_STATUSES（completed/failed/blocked/rejected/
#   interrupted，与引擎既有定义一致；blocked/interrupted 表示本轮运行
#   已结束、需人工处理或重试）。totals.other 为其余状态（idle/running/
#   reviewing/paused/waiting_approval/未知状态，以及不单列的 rejected），
#   故 completed+failed+blocked+interrupted+other = tasks。
# - supervisor successRate = pass/(pass+fail)，verdict 缺失/异常计 other
#   且不进分母；分母为 0 时为 None。
# - 返工：review_finished 按 attempt_id 关联 attempt 的 supervisor/
#   executor；reviewedAttempts 为被 review_finished 覆盖的次数（同一
#   attempt 多轮审查多次计），rework 为其中 verdict=NEEDS_REVISION 的
#   次数，reworkRate = rework/reviewedAttempts，分母为 0 时为 None。
#   reviewer reworkRate = needsRevision/finished，分母为 0 时为 None。
# - executor completedTasks/terminalTasks 按任务去重（参与证据见下），
#   taskSuccessRate = completedTasks/terminalTasks，分母为 0 时为 None。
# - 参与证据（byRisk 的 tasks/completed 与 executor 任务数）：attempts
#   的 supervisor/executor、attempt_finished 的 supervisor/executor、
#   review_started/review_finished 的 reviewer、status 的三个
#   *EmployeeId（均在实际开跑/试跑时才写入，建任务时为 None）。swaps
#   的 from/to 只用于发现历史员工与 reviewer 超时补记，不单独算参与
#   （换上的人是否真跑以 attempt/事件为准）。
# - reviewer 超时去重：失败/超时换人的 reviewer 没有 review_finished，
#   只有 review_started + swaps 超时记录；个别路径 review_finished 也
#   带 timedOut。同一任务同一 reviewer 取两来源计数较大者，避免同一
#   次超时双记，又不漏只有一侧记录的超时。supervisor 超时只认
#   attempts 的 timedOut（swaps 里的监工超时与 attempt 记录是同一
#   次，不重复计）。
# - 时长：attempt_finished/review_finished 的 durationMs；attempt 无
#   可用事件时长时用 endedAt-startedAt 兜底（仅 supervisor）。同一
#   attempt 多条 attempt_finished 只取第一条可用时长，避免重复采样。
# - byRisk：audit.json 的 riskLevel 为 low/high 才分档，其余（含
#   audit 缺失/损坏、riskLevel 缺失或其它值）归 unknown；attempts 为
#   该员工在该档任务中的 supervisor attempts 数。
# - 损坏/缺失：status.json 存在但不可解析或非 dict 的任务目录跳过并
#   计 corruptSkipped；无 status.json 的目录不视为任务目录。已解析
#   任务缺 events.jsonl/audit.json 分别计 missingEvents/missingAudit
#   （文件存在但损坏不计 missing，相关指标按无数据处理）。
# - 员工列表：cfg 员工全列（零数据也列）+ 历史出现但不在 cfg 的 id
#   （inConfig=False，name=id，type/enabled 为 None）。排序：calls
#   降序，其次 participations 降序，其次 id 升序。
# - smallSample：calls+participations < 5，率与均值仅供参考。
# - v3.4 byLevel（顶层，L1/L2/L3/L4/ungraded 五档恒在）：按
#   status.intensity.level 分档，缺失/损坏/非法 level 的旧任务归
#   ungraded，不猜档。tasks/completed/failed 为该档任务数与
#   completed/failed 状态数；successRate={num:completed,
#   den:completed+failed, value: num/den（den=0 时 null）}，
#   blocked/interrupted/rejected/idle 等不进分母（与监工
#   pass/(pass+fail) 同口径）。avgDurationSec 为该档任务实测
#   时长均值：单任务时长 = 各 attempt 时长（attempt_finished
#   durationMs 优先、无则 endedAt-startedAt，同一 attempt 只取
#   一份，孤儿 attempt_finished 也计）+ review_finished
#   durationMs 之和，不含等待审批/空闲的墙钟时间；
#   durationSamples 为有实测时长的任务数（≤tasks），无样本时
#   avgDurationSec=null。smallSample=successRate.den<5。
# 纯只读：不写任何文件，不修改 cfg 与现有函数行为；字段缺失/类型
# 异常一律防御式跳过，不抛错。


def _perf_employee_id(value):
    """合法员工 id：非空字符串（去首尾空白）；其余类型视为无此人。"""
    if isinstance(value, str):
        value = value.strip()
        if value:
            return value
    return None


def _perf_attempt_key(value):
    """attempt 关联键：字符串/整数 id 统一成字符串；其余视为无键。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _perf_duration_ms(value):
    """合法时长毫秒：非负有限数（bool 不算数）；其余返回 None。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    if value < 0:
        return None
    return float(value)


def _perf_parse_iso(value):
    """解析 ISO 时间为 aware datetime；无时区按 UTC；失败返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _perf_rate(numerator, denominator):
    return numerator / denominator if denominator else None


def _perf_avg(total, samples):
    return total / samples if samples else None


def _perf_level_bucket(status):
    """任务强度档：intensity.level 合法才分档，其余一律 ungraded。"""
    intensity = status.get("intensity") \
        if isinstance(status, dict) else None
    if isinstance(intensity, dict):
        level = _intensity_level(intensity.get("level"))
        if level is not None:
            return level
    return "ungraded"


def _perf_task_duration_ms(status, events):
    """单任务实测时长（毫秒）与是否有样本，口径见上方注释块。

    与员工时长同源：attempt_finished durationMs 优先（同一
    attempt 只取第一条可用值），无则 attempt endedAt-startedAt
    兜底；无对应 attempt 的孤儿 attempt_finished 与
    review_finished durationMs 一并计入。无任何可用时长返回
    (0.0, False)，不拿 createdAt/updatedAt 墙钟凑数。
    """
    attempts = status.get("attempts") if isinstance(status, dict) \
        else None
    if not isinstance(attempts, list):
        attempts = []
    event_durations = {}
    orphan_durations = []
    review_durations = []
    for event in events or []:
        if not isinstance(event, dict):
            continue
        data = event.get("data")
        if not isinstance(data, dict):
            data = {}
        duration = _perf_duration_ms(data.get("durationMs"))
        if duration is None:
            continue
        if event.get("type") == "attempt_finished":
            attempt_key = _perf_attempt_key(
                event.get("attempt_id") or data.get("attemptId"))
            if attempt_key is None:
                orphan_durations.append(duration)
            elif attempt_key not in event_durations:
                event_durations[attempt_key] = duration
        elif event.get("type") == "review_finished":
            review_durations.append(duration)
    total = 0.0
    has_sample = False
    for attempt in attempts:
        if not isinstance(attempt, dict):
            continue
        attempt_key = _perf_attempt_key(attempt.get("id"))
        duration = None
        if attempt_key is not None and attempt_key in event_durations:
            duration = event_durations.pop(attempt_key)
        else:
            started = _perf_parse_iso(attempt.get("startedAt"))
            ended = _perf_parse_iso(attempt.get("endedAt"))
            if started is not None and ended is not None:
                diff_ms = (ended - started).total_seconds() * 1000
                if diff_ms >= 0:
                    duration = diff_ms
        if duration is not None:
            total += duration
            has_sample = True
    for duration in orphan_durations \
            + list(event_durations.values()) + review_durations:
        total += duration
        has_sample = True
    return total, has_sample


def _perf_level_out(level, acc):
    """byLevel 单档输出形状（字段名不要改）。"""
    den = acc["completed"] + acc["failed"]
    return {
        "level": level,
        "tasks": acc["tasks"],
        "completed": acc["completed"],
        "failed": acc["failed"],
        "successRate": {
            "num": acc["completed"],
            "den": den,
            "value": _perf_rate(acc["completed"], den),
        },
        "avgDurationSec": _perf_avg(
            acc["durationTotalMs"] / 1000.0, acc["durationSamples"]),
        "durationSamples": acc["durationSamples"],
        "smallSample": den < 5,
    }


def _perf_new_employee(emp_id, name=None, emp_type=None, enabled=None,
                       in_config=False):
    """内部累加器（输出时再组装成前端形状，集合在此按任务去重）。"""
    return {
        "id": emp_id,
        "name": name or emp_id,
        "type": emp_type,
        "enabled": enabled,
        "inConfig": in_config,
        "supCalls": 0, "supPass": 0, "supFail": 0, "supOther": 0,
        "supTimeouts": 0, "supDurationTotal": 0.0, "supDurationSamples": 0,
        "supRework": 0, "supReviewed": 0,
        "execParticipations": 0, "execTasks": set(),
        "execCompletedTasks": set(), "execTerminalTasks": set(),
        "execRework": 0, "execReviewed": 0,
        "revCalls": 0, "revFinished": 0, "revPass": 0,
        "revNeedsRevision": 0, "revOtherVerdicts": 0, "revTimeouts": 0,
        "revDurationTotal": 0.0, "revDurationSamples": 0,
        "byRisk": {
            bucket: {"tasks": set(), "completed": set(), "attempts": 0}
            for bucket in ("low", "high", "unknown")
        },
    }


def employee_performance(cfg, config_path=None):
    """v3.3 绩效统计：扫描全部任务目录做只读聚合，口径见上方注释块。

    返回 {"generatedAt", "totals", "employees", "byLevel",
    "notes"}（byLevel 为 v3.4 强度分档汇总，口径见上方注释块）；
    employees
    含 cfg 全体员工与历史员工（inConfig=False），按 calls/participations
    降序、id 升序排列。任务目录不存在或 cfg 异常时返回零数据形状，
    不抛错、不写盘。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    employees = {}

    def ensure(emp_id):
        acc = employees.get(emp_id)
        if acc is None:
            acc = _perf_new_employee(emp_id)
            employees[emp_id] = acc
        return acc

    # cfg 员工全列（零数据也列）；id 重复时以先出现者为准（与
    # get_employee 一致），无合法 id 的条目跳过。
    raw_employees = cfg.get("employees")
    if isinstance(raw_employees, list):
        for entry in raw_employees:
            if not isinstance(entry, dict):
                continue
            emp_id = _perf_employee_id(entry.get("id"))
            if emp_id is None or emp_id in employees:
                continue
            name = entry.get("name")
            emp_type = entry.get("type")
            enabled = entry.get("enabled")
            employees[emp_id] = _perf_new_employee(
                emp_id,
                name=name.strip() if isinstance(name, str)
                and name.strip() else emp_id,
                emp_type=emp_type if isinstance(emp_type, str)
                and emp_type else None,
                enabled=enabled if isinstance(enabled, bool) else None,
                in_config=True,
            )

    totals = {
        "tasks": 0, "terminalTasks": 0, "completed": 0, "failed": 0,
        "blocked": 0, "interrupted": 0, "other": 0, "corruptSkipped": 0,
        "missingEvents": 0, "missingAudit": 0,
        "firstTaskAt": None, "lastTaskAt": None,
    }
    first_parsed = None
    last_parsed = None
    # v3.4 byLevel 累加器：五档恒在，旧任务归 ungraded。
    by_level = {
        level: {"tasks": 0, "completed": 0, "failed": 0,
                "durationTotalMs": 0.0, "durationSamples": 0}
        for level in INTENSITY_LEVELS + ("ungraded",)
    }

    try:
        root = tasks_root(cfg, config_path)
    except (AttributeError, OSError, TypeError, ValueError):
        root = None
    entries = []
    if root is not None:
        try:
            with os.scandir(root) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            entries.append(entry)
                    except OSError:
                        continue
        except OSError:
            entries = []
    entries.sort(key=lambda e: e.name)

    for entry in entries:
        task_dir_path = Path(entry.path)
        status_path = task_dir_path / "status.json"
        if not status_path.is_file():
            continue  # 无 status.json 的目录不视为任务目录
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            totals["corruptSkipped"] += 1
            continue
        if not isinstance(status, dict):
            totals["corruptSkipped"] += 1
            continue
        normalize_status_dict(status)
        task_status = normalize_status(status.get("status"))
        task_key = entry.name
        totals["tasks"] += 1
        if task_status in TERMINAL_TASK_STATUSES:
            totals["terminalTasks"] += 1
        if task_status in ("completed", "failed", "blocked",
                           "interrupted"):
            totals[task_status] += 1
        else:
            totals["other"] += 1
        created_raw = status.get("createdAt")
        created_parsed = _perf_parse_iso(created_raw)
        if created_parsed is not None:
            if first_parsed is None or created_parsed < first_parsed:
                first_parsed = created_parsed
                totals["firstTaskAt"] = created_raw
            if last_parsed is None or created_parsed > last_parsed:
                last_parsed = created_parsed
                totals["lastTaskAt"] = created_raw

        # 风险分档：audit 缺失计 missingAudit；损坏/非 dict/riskLevel
        # 非 low/high 一律 unknown。
        audit_path = task_dir_path / "audit.json"
        risk_bucket = "unknown"
        if not audit_path.is_file():
            totals["missingAudit"] += 1
        else:
            try:
                audit = json.loads(audit_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                audit = None
            if isinstance(audit, dict):
                level = audit.get("riskLevel")
                if isinstance(level, str) \
                        and level.strip().lower() in ("low", "high"):
                    risk_bucket = level.strip().lower()

        # 事件：缺失计 missingEvents；存在则全量读（read_events 跳过
        # 坏行），非 dict 事件/非 dict data 防御式忽略。
        if (task_dir_path / "events.jsonl").is_file():
            events = read_events(task_dir_path, limit=None)
        else:
            totals["missingEvents"] += 1
            events = []

        # v3.4 byLevel：强度分档计数 + 单任务实测时长（口径见
        # 注释块；损坏 status 已在上面跳过，不进任何一档）。
        level_acc = by_level[_perf_level_bucket(status)]
        level_acc["tasks"] += 1
        if task_status in ("completed", "failed"):
            level_acc[task_status] += 1
        task_duration_ms, has_duration = _perf_task_duration_ms(
            status, events)
        if has_duration:
            level_acc["durationTotalMs"] += task_duration_ms
            level_acc["durationSamples"] += 1

        participants = set()
        executor_ids = set()

        def mark_participant(emp_id):
            if emp_id is not None:
                ensure(emp_id)
                participants.add(emp_id)

        # attempt_finished 时长先按 attempt_id 收好，供 attempts 消费；
        # 无 attempt_id 或 attempt 不在 status 里的孤儿事件时长单独
        # 归到事件里的 supervisor，不与 attempt 重复采样。
        event_durations = {}
        orphan_durations = []
        review_started = []
        review_finished = []
        for event in events:
            if not isinstance(event, dict):
                continue
            data = event.get("data")
            if not isinstance(data, dict):
                data = {}
            event_type = event.get("type")
            if event_type == "attempt_finished":
                sup_id = _perf_employee_id(data.get("supervisor"))
                exec_id = _perf_employee_id(data.get("executor"))
                mark_participant(sup_id)
                mark_participant(exec_id)
                if exec_id is not None:
                    executor_ids.add(exec_id)
                duration = _perf_duration_ms(data.get("durationMs"))
                if duration is None:
                    continue
                attempt_key = _perf_attempt_key(
                    event.get("attempt_id") or data.get("attemptId"))
                if attempt_key is None:
                    if sup_id is not None:
                        orphan_durations.append((duration, sup_id))
                elif attempt_key not in event_durations:
                    event_durations[attempt_key] = (duration, sup_id)
            elif event_type == "review_started":
                reviewer_id = _perf_employee_id(data.get("reviewer"))
                if reviewer_id is not None:
                    mark_participant(reviewer_id)
                    review_started.append(reviewer_id)
            elif event_type == "review_finished":
                reviewer_id = _perf_employee_id(data.get("reviewer"))
                mark_participant(reviewer_id)
                verdict = data.get("verdict")
                review_finished.append({
                    "reviewer": reviewer_id,
                    "verdict": verdict.strip().upper()
                    if isinstance(verdict, str) else None,
                    "timedOut": data.get("timedOut") is True,
                    "durationMs": _perf_duration_ms(
                        data.get("durationMs")),
                    "attemptKey": _perf_attempt_key(
                        data.get("attemptId")
                        or event.get("attempt_id")),
                })

        # attempts：supervisor 调用/成败/超时/时长与 executor 参与。
        attempt_map = {}
        attempts = status.get("attempts")
        if not isinstance(attempts, list):
            attempts = []
        for attempt in attempts:
            if not isinstance(attempt, dict):
                continue
            sup_id = _perf_employee_id(attempt.get("supervisor"))
            exec_id = _perf_employee_id(attempt.get("executor"))
            attempt_key = _perf_attempt_key(attempt.get("id"))
            if attempt_key is not None \
                    and attempt_key not in attempt_map:
                attempt_map[attempt_key] = (sup_id, exec_id)
            event_duration = None
            event_sup_id = None
            if attempt_key is not None \
                    and attempt_key in event_durations:
                event_duration, event_sup_id = event_durations.pop(
                    attempt_key)
            if sup_id is not None:
                mark_participant(sup_id)
                acc = ensure(sup_id)
                acc["supCalls"] += 1
                acc["byRisk"][risk_bucket]["attempts"] += 1
                verdict = attempt.get("verdict")
                verdict = verdict.strip().lower() \
                    if isinstance(verdict, str) else None
                if verdict == "pass":
                    acc["supPass"] += 1
                elif verdict == "fail":
                    acc["supFail"] += 1
                else:
                    acc["supOther"] += 1
                if attempt.get("timedOut") is True:
                    acc["supTimeouts"] += 1
                duration = event_duration
                if duration is None:
                    # 无可用事件时长时用起止时间兜底（仅 supervisor）。
                    started = _perf_parse_iso(attempt.get("startedAt"))
                    ended = _perf_parse_iso(attempt.get("endedAt"))
                    if started is not None and ended is not None:
                        diff_ms = (ended - started).total_seconds() * 1000
                        if diff_ms >= 0:
                            duration = diff_ms
                if duration is not None:
                    acc["supDurationTotal"] += duration
                    acc["supDurationSamples"] += 1
            elif event_duration is not None and event_sup_id is not None:
                orphan_durations.append((event_duration, event_sup_id))
            if exec_id is not None:
                mark_participant(exec_id)
                executor_ids.add(exec_id)
                ensure(exec_id)["execParticipations"] += 1
        # 孤儿 attempt_finished 时长（attempt 不在 status 里）。
        orphan_durations.extend(event_durations.values())
        for duration, sup_id in orphan_durations:
            if sup_id is None:
                continue
            acc = ensure(sup_id)
            acc["supDurationTotal"] += duration
            acc["supDurationSamples"] += 1

        # Reviewer：调用以 review_started 计，完成/结论/时长以
        # review_finished 计；返工按 attempt_id 关联 supervisor/executor。
        for reviewer_id in review_started:
            ensure(reviewer_id)["revCalls"] += 1
        finished_timeouts = {}
        for finished in review_finished:
            reviewer_id = finished["reviewer"]
            if reviewer_id is not None:
                acc = ensure(reviewer_id)
                acc["revFinished"] += 1
                if finished["verdict"] == "PASS":
                    acc["revPass"] += 1
                elif finished["verdict"] == "NEEDS_REVISION":
                    acc["revNeedsRevision"] += 1
                else:
                    acc["revOtherVerdicts"] += 1
                if finished["timedOut"]:
                    finished_timeouts[reviewer_id] = \
                        finished_timeouts.get(reviewer_id, 0) + 1
                if finished["durationMs"] is not None:
                    acc["revDurationTotal"] += finished["durationMs"]
                    acc["revDurationSamples"] += 1
            attempt_key = finished["attemptKey"]
            if attempt_key is not None and attempt_key in attempt_map:
                sup_id, exec_id = attempt_map[attempt_key]
                needs_revision = finished["verdict"] == "NEEDS_REVISION"
                if sup_id is not None:
                    acc = ensure(sup_id)
                    acc["supReviewed"] += 1
                    if needs_revision:
                        acc["supRework"] += 1
                if exec_id is not None:
                    acc = ensure(exec_id)
                    acc["execReviewed"] += 1
                    if needs_revision:
                        acc["execRework"] += 1

        # swaps：发现历史员工；reviewer 超时与 review_finished 取
        # 较大者去重（见口径注释）。
        swap_timeouts = {}
        swaps = status.get("swaps")
        if not isinstance(swaps, list):
            swaps = []
        for swap in swaps:
            if not isinstance(swap, dict):
                continue
            from_id = _perf_employee_id(swap.get("from"))
            to_id = _perf_employee_id(swap.get("to"))
            if from_id is not None:
                ensure(from_id)
            if to_id is not None:
                ensure(to_id)
            role = swap.get("role")
            reason = swap.get("reason")
            if from_id is not None and isinstance(role, str) \
                    and role.strip().lower() == "reviewer" \
                    and isinstance(reason, str) and "超时" in reason:
                swap_timeouts[from_id] = swap_timeouts.get(from_id, 0) + 1
        for reviewer_id in set(finished_timeouts) | set(swap_timeouts):
            ensure(reviewer_id)["revTimeouts"] += max(
                finished_timeouts.get(reviewer_id, 0),
                swap_timeouts.get(reviewer_id, 0),
            )

        # status 三个角色字段：实际开跑/试跑时写入，算参与证据
        # （attempt/事件缺失时仍能归属任务），但不单独增加调用次数。
        for field in ("supervisorEmployeeId", "executorEmployeeId",
                      "reviewerEmployeeId"):
            emp_id = _perf_employee_id(status.get(field))
            if emp_id is None:
                continue
            mark_participant(emp_id)
            if field == "executorEmployeeId":
                executor_ids.add(emp_id)

        # 按任务去重的参与/完成/终态归属。
        for emp_id in participants:
            bucket = ensure(emp_id)["byRisk"][risk_bucket]
            bucket["tasks"].add(task_key)
            if task_status == "completed":
                bucket["completed"].add(task_key)
        for emp_id in executor_ids:
            acc = ensure(emp_id)
            acc["execTasks"].add(task_key)
            if task_status == "completed":
                acc["execCompletedTasks"].add(task_key)
            if task_status in TERMINAL_TASK_STATUSES:
                acc["execTerminalTasks"].add(task_key)

    out_employees = []
    for acc in employees.values():
        calls = acc["supCalls"] + acc["revCalls"]
        participations = acc["execParticipations"]
        duration_samples = (acc["supDurationSamples"]
                            + acc["revDurationSamples"])
        out_employees.append({
            "id": acc["id"],
            "name": acc["name"],
            "type": acc["type"],
            "enabled": acc["enabled"],
            "inConfig": acc["inConfig"],
            "calls": calls,
            "timeouts": acc["supTimeouts"] + acc["revTimeouts"],
            "avgDurationMs": _perf_avg(
                acc["supDurationTotal"] + acc["revDurationTotal"],
                duration_samples),
            "durationSamples": duration_samples,
            "smallSample": calls + participations < 5,
            "supervisor": {
                "calls": acc["supCalls"],
                "pass": acc["supPass"],
                "fail": acc["supFail"],
                "other": acc["supOther"],
                "timeouts": acc["supTimeouts"],
                "successRate": _perf_rate(
                    acc["supPass"], acc["supPass"] + acc["supFail"]),
                "avgDurationMs": _perf_avg(
                    acc["supDurationTotal"], acc["supDurationSamples"]),
                "durationSamples": acc["supDurationSamples"],
                "rework": acc["supRework"],
                "reviewedAttempts": acc["supReviewed"],
                "reworkRate": _perf_rate(
                    acc["supRework"], acc["supReviewed"]),
            },
            "executor": {
                "participations": participations,
                "tasks": len(acc["execTasks"]),
                "completedTasks": len(acc["execCompletedTasks"]),
                "terminalTasks": len(acc["execTerminalTasks"]),
                "taskSuccessRate": _perf_rate(
                    len(acc["execCompletedTasks"]),
                    len(acc["execTerminalTasks"])),
                "rework": acc["execRework"],
                "reviewedAttempts": acc["execReviewed"],
                "reworkRate": _perf_rate(
                    acc["execRework"], acc["execReviewed"]),
            },
            "reviewer": {
                "calls": acc["revCalls"],
                "finished": acc["revFinished"],
                "pass": acc["revPass"],
                "needsRevision": acc["revNeedsRevision"],
                "otherVerdicts": acc["revOtherVerdicts"],
                "timeouts": acc["revTimeouts"],
                "reworkRate": _perf_rate(
                    acc["revNeedsRevision"], acc["revFinished"]),
                "avgDurationMs": _perf_avg(
                    acc["revDurationTotal"], acc["revDurationSamples"]),
                "durationSamples": acc["revDurationSamples"],
            },
            "byRisk": {
                bucket: {
                    "tasks": len(acc["byRisk"][bucket]["tasks"]),
                    "completed": len(acc["byRisk"][bucket]["completed"]),
                    "attempts": acc["byRisk"][bucket]["attempts"],
                }
                for bucket in ("low", "high", "unknown")
            },
        })
    out_employees.sort(key=lambda e: (
        -e["calls"], -e["executor"]["participations"], e["id"]))

    return {
        "generatedAt": _now_iso(),
        "totals": totals,
        "employees": out_employees,
        # v3.4: 按任务强度分档汇总（五档恒在，旧任务 ungraded）。
        "byLevel": [
            _perf_level_out(level, by_level[level])
            for level in INTENSITY_LEVELS + ("ungraded",)
        ],
        "notes": [
            "额度只报直接调用次数（监工 attempts + Reviewer "
            "review_started），不估算 token/额度消耗；executor 由监工"
            "调度，单列 participations，不计入 calls。",
            "终态为 completed/failed/blocked/rejected/interrupted"
            "（blocked/interrupted 表示本轮运行已结束、需人工处理或"
            "重试）；executor 任务成功率分母为其参与的终态任务数。",
            "返工率：监工/执行者以被 review_finished 覆盖的 attempt "
            "次数为分母、NEEDS_REVISION 次数为分子；Reviewer 返工率"
            "为 needsRevision/finished。分母为 0 时率为 null。",
            "Reviewer 超时同任务同人取 review_finished timedOut 与 "
            "swaps 超时换人记录两者较大者，避免同一超时双记；失败/"
            "超时换人的 Reviewer 无 review_finished，靠 swaps 补记。",
            "缺 events.jsonl 的任务 Reviewer 调用可能低估，缺/损坏 "
            "audit.json 的任务风险归 unknown；损坏 status 的任务目录"
            "已跳过并计入 corruptSkipped。",
            "smallSample 表示 calls+participations<5，相关率与平均"
            "时长样本太小，仅供参考。",
            "byLevel 按 status.intensity.level 分 L1-L4，缺失/损坏"
            "的旧任务归 ungraded 不猜档；successRate 分母为 "
            "completed+failed（blocked 等不进分母），den<5 时 "
            "smallSample 为 true。avgDurationSec 为有实测时长任务"
            "的均值（attempt+review 实测时长之和，不含等待空闲），"
            "durationSamples 为其样本任务数，无样本时为 null。",
        ],
    }
