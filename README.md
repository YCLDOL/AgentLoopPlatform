# 三 Agent 闭环平台（原生桌面版）

你当老板，三个工位干活：**规划**写派活单+验收单，**监工**派活给**执行**、验收、不合格打回重干（默认最多 2 轮），最后汇报 PASS/FAIL。

这是原生 Windows 桌面软件：PyQt5 + PyQt-Fluent-Widgets（Win11 Fluent 设计组件，带悬停/按压动画与平滑滚动）+ PyInstaller 打包成单个 `AgentLoopPlatform.exe`，双击直接启动，不开网页、不套壳。若运行环境没装 PyQt-Fluent-Widgets，界面会自动回退原生 Qt 控件，功能不变。界面仿 Codex 桌面端布局：左侧深色边栏（新任务 + 任务历史 + 员工健康），右侧顶部工位下拉、中间对话式日志流、底部圆角输入框。

核心设计：**工位固定，员工可换**。反重力会员到期、额度耗尽时，不用改流程——顶部「监工」下拉选另一个员工一键换上；监工运行中出现登录/额度类错误时，平台还会自动切到替补队列里的下一位重试。

员工只有两类：**CLI 型 Agent**（能自己读写文件、跑命令，如反重力 `agy`、WorkBuddy 的 `codebuddy`）和 **API 型员工**（OpenAI 兼容接口，纯文本进出，适合规划/终审）。平台不包含任何本地模型。

## 默认阵容

| 工位 | 主员工 | 替补队列 |
|---|---|---|
| 规划 | 外部规划（Muse/人工把派活单投进任务文件夹） | OpenAI 兼容 API（未启用） |
| 监工 | 反重力 Antigravity（`agy -p … --effort low --dangerously-skip-permissions --mode auto`） | OpenAI 兼容 API（未启用） |
| 执行 | WorkBuddy（`Get-Content executor-prompt.txt -Raw \| codebuddy -p -y --model deepseek-v4.1-flash --effort low`） | 无（建议尽快配一位） |

> 替补里的 API 员工默认未启用：启用它（填 baseUrl/模型 + 设置环境变量放 Key）或再加一位 CLI 员工（如 Codex、Claude Code，见下文），自动替补才真正有后备。执行工位目前没有替补，是 MVP 的已知短板。

## 打包成 exe（在 Windows 上）

前提：Python 3.13+ + PyQt5 + PyQt-Fluent-Widgets + PyInstaller（本机已装），`agy`、`codebuddy` 已安装并登录。装依赖（清华源）：

```bat
py -m pip install PyQt5 PyQt-Fluent-Widgets PyInstaller -i https://pypi.tuna.tsinghua.edu.cn/simple
```

双击 `build.bat`，或手动：

```bat
py -m PyInstaller --onefile --windowed --clean --name AgentLoopPlatform app.py
```

产物是 `dist\AgentLoopPlatform.exe`。把 exe 拷到任意文件夹双击运行即可：首次运行会在 **exe 同目录**自动生成 `config.json`，任务存在同目录 `tasks\` 下，exe 本身不依赖其它文件。备份/迁移就是拷 exe + `config.json` + `tasks\`。

不想打包、直接跑源码：`py app.py`（config/tasks 在 `app.py` 同目录）。

引擎自测（假员工，不耗任何额度）：`py test_engine.py`

## 界面说明

- **左侧边栏**：大「＋ 新任务」按钮、任务历史（状态圆点：绿 PASS / 红 FAIL·出错 / 黄 运行中 / 灰 待运行，点选查看派活单、验收单和完整日志）、员工健康圆点、左下角「设置」入口。任务可右键置顶/重命名/归档/删除，归档会话在设置里管理。
- **顶部工位下拉**：「监工」「执行」两个 pill 下拉显示当前员工，选另一个即一键换人并保存；旧员工自动进替补队列头部，换错了能换回来。旁边的「健康检查」刷新全部员工状态。
- **中间日志流**：对话式消息（系统/规划/监工分角色标注），任务运行时实时滚动。
- **底部输入框**：任务标题 + 「派活单 / 验收单」两个页签，点「运行」创建并开跑。
- **设置（左下角）**：左导航 + 右内容页，含「通用」（液态玻璃效果开关、最大返工轮数、超时、默认思考档）、「工位与员工」（规划/监工/执行三工位换人 + 替补队列 + 员工库编辑）、「已归档会话」（恢复/打开/删除）、「MCP 服务器」（登记后任务运行时自动写 `mcp.json` 进任务目录）、「连接器」（本地登记 + 健康检查命令测试，不做 OAuth、不存凭证）、「浏览器」（选择/headless/用户数据目录，写进监工提示词）、「数据管理」（打开任务文件夹、导出任务 zip、清空归档、配置导入导出）、「安全与权限」（禁止删除、运行前确认）、「关于」。
- **液态玻璃风**：Qt 原生半透明层叠 + 顶部高光描边，Windows 上尝试 DWM 亚克力/云母背景；窗口保持不透明深色保证可读。设置「通用」里可开关，即时生效。

## 一次任务怎么跑

1. 创建任务 → 生成 `tasks/<id>/`，含 `brief.md`、`acceptance.md`、`status.json`、`log.txt`。
2. 引擎按执行员工的配置生成派活命令，写进监工提示词（落盘为任务目录里的 `supervisor-prompt.txt`），调用监工员工。提示词经环境变量传入，不拼进命令行，避免 PowerShell 引号问题。
3. 监工把执行任务写进 `executor-prompt.txt`，在终端里派活给执行员工，逐条验收，不合格打回（轮次上限 `settings.maxRounds`，默认 2）。
4. 监工最终汇报第一行 PASS/FAIL → 引擎据此定任务状态。
5. 若监工进程超时、或输出像登录失效/额度耗尽（关键词匹配），引擎自动换替补队列下一位监工重试，换人记录写进 `status.json` 的 `swaps` 和 `log.txt`。验收 FAIL 是任务结论，不触发换人。

## 换人机制

- **手动**：顶部下拉（监工/执行快捷）或设置「工位与员工」里三工位下拉一键换。旧主员工进替补队列头部。
- **自动**：仅监工工位。触发条件：运行超时，或输出命中登录/授权/额度/会员类关键词，或主员工未启用。逐个尝试替补队列，全部失败才把任务标为出错。
- **健康检查**：每位员工一条 `healthCheck` 命令（如 `agy login --status`、`codebuddy --version`），带超时（`settings.healthTimeoutMs`，默认 15 秒）。注意不要把 `agy usage` 当健康检查，它曾挂起 90 秒以上。

## 加一位新员工（以 Codex / Claude Code 为例）

在 `config.json` 的 `employees` 里加一条，再到顶部下拉选它（或把它加进某工位的 `fallback`）：

```json
{
  "id": "codex",
  "name": "Codex CLI",
  "type": "cli",
  "enabled": true,
  "command": "codex exec {prompt}",
  "stdinFile": "",
  "model": "",
  "effort": "",
  "healthCheck": "codex --version",
  "expiryDate": "",
  "notes": "命令模板按该 CLI 的无头模式文档填写，接入前先在终端手动验证一次。"
}
```

命令模板占位符：`{prompt}` 提示词（引擎经环境变量传入，避免引号/换行问题）、`{model}`、`{effort}`、`{promptFile}`、`{cwd}`。若该 CLI 支持从 stdin 读提示词，把 `stdinFile` 设为 `executor-prompt.txt`，引擎会用管道方式调用（Windows 下即 `Get-Content executor-prompt.txt -Raw | <命令>`，与 WorkBuddy 的已验证方式一致）。`--model {model}` / `--effort {effort}` 在值为空时会自动整段去掉。

API 型员工：`type: "api"`，填 `baseUrl`（OpenAI 兼容，如 `https://api.deepseek.com/v1`）、`model`、`apiKeyEnv`（存 Key 的**环境变量名**），把 `enabled` 改为 `true`，并在系统环境变量里设置该变量。**Key 绝不写进 config.json、代码或日志。**

## 安全边界

- 任务只在自己的 `tasks/<id>/` 目录里跑；监工提示词写死：不删文件、不改执行产出、不出目录、不装东西（派活单明说除外）。
- 监工/执行都带跳过权限确认的开关（`--dangerously-skip-permissions` / `-y`），这是无人值守自动化的前提，也意味着**派活单的范围就是安全边界**——写清禁区，别把重要目录直接当任务目录。
- 所有子进程都有超时（任务默认 30 分钟、健康检查默认 15 秒），超时整棵进程树杀掉（Windows 用 `taskkill /T /F`）。
- 无账号系统、无云端、无自动更新；全部状态是 exe 同目录的 `config.json` + `tasks/` 文件。
- API Key 只从环境变量读；日志记录命令模板和员工输出，不记录 Key。

## 已知限制（MVP）

- 自动替补只覆盖监工工位；执行员工登录/额度出问题时任务会 FAIL/出错，需要手动在顶部下拉换人后重跑。
- API 型员工纯文本进出，不能自己派活/改文件：顶替监工时只能做文本审查，真正的派活闭环需要 CLI 型员工。
- 替补队列顺序、新增员工目前要编辑 `config.json`（界面可改已有员工字段和换主员工）。
- 文件构成：`app.py` 界面、`engine.py` 引擎（纯标准库、无 Qt 依赖）、`config.default.json` 默认配置参考（首次运行自动生成 `config.json`）、`build.bat` 打包、`test_engine.py` 引擎自测。

## 第三方组件与许可证

- **PyQt-Fluent-Widgets**（qfluentwidgets，界面组件库）：GPLv3 许可证，仅限非商用。本项目引用它做 UI 层，公开分发时请遵守 GPLv3（保留许可证声明、源码开放）。项目地址：https://github.com/zhiyiYo/PyQt-Fluent-Widgets
- **PyQt5**：GPLv3 / 商业双授权，本项目按 GPLv3 使用。

## 版本记录

### 性能优化（2026-12-14）

引擎层（`engine.py`）：

- 健康检查改为线程池并行（保持原顺序），多员工耗时从累加变为单次最慢耗时。
- 任务运行期间保持单个行缓冲日志句柄并加线程锁，避免逐行开关文件、消除双线程写日志竞争；启动任务只读 `status.json`。
- 目录扫描与大小统计改用 `os.scandir()`，复用目录枚举的 stat 信息，减少 Windows 磁盘 syscall。
- 大日志支持尾部按字节读取（`get_task(..., max_log_bytes=...)`），打开历史任务不全量读入内存。
- 本地用量聚合按 `(path, mtime_ns, size)` 缓存，高频正则预编译。

UI 层（`app.py`）：

- 健康点脉冲定时器仅在任务运行期间启动，空闲零重绘。
- 实时日志 50ms 批处理合并同角色气泡，消息流上限 200 块；历史任务切换禁用重绘、日志只读尾部 256 KB。
- 启动时健康/额度刷新延后到首帧后；额度面板按需懒渲染；字体与样式表缓存。
- 设置弹窗按需加载页面，目录统计与打包导出移至后台线程；任务签名 O(1) 单目录计算。

验证：语法编译通过；引擎自测 52/52 通过；并行健康检查 4×150ms 约 155ms（原串行约 600ms）；用量缓存命中约 4.64ms → 0.85ms。

### 基础架构升级 V1（2026-12-15）

- 结构化事件流 `events.jsonl`：每条含 event_id/task_id/attempt_id/role/type/timestamp/data；事件只记录发生过什么，`status.json` 仍是权威状态。
- 原子写入：同目录临时文件 + fsync + os.replace，status/config 都走它。
- 严格判定：只认监工 stdout 第一非空行恰好为 PASS/FAIL，不再正则猜结论。
- 心跳与启动对账：运行中写 heartbeatAt，启动时 running 且心跳过期的任务标记 interrupted（写时复查防误杀）。
- attempt_id 轮次追踪：每次监工尝试有独立 id，事件可追溯到具体轮次。
- 兼容现有任务目录，不引入数据库，不改派活方式与三工位架构。
