# AgentLoopPlatform — 多 Agent 闭环桌面平台

你当老板，四个工位干活：**规划**写派活单 + 验收单，**监工**派活给**执行**并逐条验收，**审查**按验收契约独立判定，不合格打回重干（默认最多 2 轮），最后汇报 PASS / FAIL。

核心设计：**工位固定，员工可换**。某个 AI 会员到期、额度耗尽时，不用改流程——在界面里把该工位的员工一键换成另一个即可；监工运行中出现登录 / 额度类错误时，平台还会自动切到替补队列里的下一位重试。

当前版本 **v3.5**：前端为 pywebview + 系统 WebView2 网页渲染（C 版对话式界面），引擎为纯 Python 标准库。旧 Qt 版 `app.py` 保留在仓库中作回退，不再是默认入口。

v3.5 新增执行者替补与桌面 Mock E2E：执行者额度耗尽/登录过期/派活挂死或开跑前不合格时自动换替补队列中首个合格的现有员工（已启用 CLI）重跑，验收 FAIL 不换人，无合格替补转 BLOCKED 等老板决策，换人记录在任务详情可见；`e2e_desktop_mock.py` 真窗口验证 JS→bridge→engine→推送→重启恢复全链路（`--headless-bridge` 为 CI 可跑的无窗口模式，无 GUI 时明确 SKIP）。v3.4 新增任务强度分级记录：建任务记录 L1–L4 等级、理由、五维分数（推理/执行/验收/风险/不确定性）、推荐员工与实际派发；未手动分级时规则粗算（理由写明依据），高级配置可手动定级、详情可改分级；推荐只给建议不自动切换/拆分/调优，绩效统计可按强度分档（旧任务归未分级，样本少如实标注）。v3.3.1 为安全收紧版（GPT v3.3 审查整改）：桥接层 `save_config` 拒绝 employees/connectors/roles 整表写入与未知段（员工走原子接口、工位走换人/替补接口），settings/browser/safety 白名单校验、mcpServers 只许开关既有服务器；整表导入/恢复走完整校验（员工字段白名单、密钥字段名拒绝、mcp/connectors 白名单）。存量旧 `env` 实际值在配置加载时自动迁移：只留变量名进 `envNames`、值删出活配置、留「待迁移」标记提醒把值设进系统环境变量（设好后标记自动清除），迁移事务化保存+自动备份+审计（只记变量名）。状态栏/设置页新增「进程清理保护」三态显示（已启用/不可用/非 Windows 不适用），Job Object 失败不再只留日志。前端移除全部内联事件 handler，动态数据只走 data-* + 事件委托。v3.3 新增员工绩效统计：设置「绩效统计」页按历史任务记录（status/events/audit）聚合每位员工的调用次数、超时、平均耗时、监工成功率、返工率、执行完成率、审查打回率与按风险等级分档表现；额度只报调用次数、不估算 token，样本少时明确标注，历史员工（已不在配置）单列。v3.1 为员工管理界面：设置里可添加/编辑/停用/删除员工、调整四工位主员工与替补队列、跑准入五层测试（L3 以上才算就绪）、查看登录状态与就绪 chips，配置保存自动备份可一键恢复，员工环境变量只存变量名（`envNames`）不存值。v3.0.2 修复员工卡宽度塌缩。v3.0.1 为可靠性与无障碍收尾：界面对比度修复、配置保存事务化、Reviewer 证据冻结绑定与事件哈希链、任务配置快照损坏时阻断而非静默回退、新手引导 Mock 审查员工适配。v3.0 新增记忆候选审核（冲突检查、确认入库/拒绝弃用/取代旧决策、审计与撤销回滚）、任务详情「员工知道什么」记忆快照展开、新手引导（就绪步骤、安装登录指引、Mock/真实示例任务）。v2.9 团队共享记忆一期、任务级配置快照、Reviewer 证据强制校验、员工就绪四态检测等见 CHANGELOG。

## 快速开始

1. 到 [Releases](../../releases) 下载最新版 `AgentLoopPlatform.exe`（Windows，系统需有 WebView2 Runtime，Windows 11 自带）。
2. 把 exe 放到任意文件夹双击运行。首次运行会在 exe 同目录自动生成 `config.json`，任务存在同目录 `tasks\` 下；备份 / 迁移就是拷 exe + `config.json` + `tasks\`。
3. 准备员工：平台本身不含任何模型，员工是你自己已安装并登录的 AI CLI（见下）。没有员工账号时平台只能打开界面，不能真正跑任务。

## 员工类型

- **CLI 型 Agent**：能自己读写文件、跑命令，如 Antigravity `agy`、WorkBuddy `codebuddy`、Codex、Claude Code。监工、执行、审查工位需要 CLI 型员工。
- **API 型员工**：OpenAI 兼容接口，纯文本进出，适合规划 / 终审类文本工作，不能自己派活或改文件。
- **Manual（外部规划）**：派活单由外部 AI 或人工写好后投进任务文件夹，平台不调用任何模型。规划工位默认就是这种，所以没有规划专用账号也能用。

默认阵容（`config.default.json`，可改）：

| 工位 | 主员工 | 替补队列 |
| --- | --- | --- |
| 规划 | 外部规划（Manual） | OpenAI 兼容 API（未启用） |
| 监工 | Antigravity（`agy` CLI） | OpenAI 兼容 API（未启用） |
| 执行 | WorkBuddy（`codebuddy` CLI） | 无 |
| 审查 | Antigravity（`agy` CLI） | 无 |

> 替补里的 API 员工默认未启用：启用它（填 baseUrl / 模型 + 用环境变量放 Key）或再加一位 CLI 员工，自动替补才真正有后备。执行与审查工位目前没有替补，是已知短板。

## 界面说明（v3.5）

- **对话式任务流**：任务像群聊卡片流呈现（老板派活 → 监工汇报 → 执行产物 → 审查结论），决策卡插在流末，需要你拍板时直接在卡片上选。
- **任务分组**：需要处理 / 正在工作 / 最近完成 / 暂停或失败 / 历史；顶部注意力条汇总等你处理的事。
- **左栏**：任务列表可右键置顶 / 重命名 / 归档 / 删除，运行 / 重试与停止互斥显示；分隔线可拖拽缩放（200–480px，宽度持久化）。
- **设置**：独立窗口，左分类导航（通用 / 员工与额度 / 绩效统计 / 团队记忆 / MCP 工具 / 已归档 / 数据 / 新手引导 / 关于）；深 / 浅双主题（macos_dark / macos_light）。团队记忆页可审核候选（冲突提示、确认/拒绝/撤销）；新手引导页串就绪步骤与示例任务；「员工与额度」页可添加/编辑/停用/删除员工、换工位主员工与替补队列、跑准入五层测试、恢复配置备份；「绩效统计」页展示员工历史绩效（调用/超时/耗时/成功率/返工率，带样本量）。
- **额度面板**：显示员工额度与用量，异步刷新、先显缓存旧值，不阻塞界面。

## 一次任务怎么跑

1. 创建任务 → 生成 `tasks/<id>/`，含 `brief.md`（派活单）、`acceptance.md`（验收单）、`status.json`、`log.txt`、`events.jsonl`。
2. 引擎按监工员工的配置生成派活命令写进监工提示词（`supervisor-prompt.txt`），调用监工员工；提示词经环境变量 / stdin 传入，不拼进命令行。
3. 监工把执行任务写进 `executor-prompt.txt`，在终端里派活给执行员工，逐条验收，不合格打回（轮次上限 `settings.maxRounds`，默认 2）。
4. 审查工位按验收契约独立判定，产物哈希绑定，结论写入 `review.json`；最终汇报第一行 PASS / FAIL 决定任务状态。
5. 若监工进程超时，或输出命中登录失效 / 额度耗尽关键词，引擎自动换替补队列下一位监工重试，换人记录写进 `status.json` 的 `swaps` 和 `log.txt`。验收 FAIL 是任务结论，不触发换人。

引擎的可靠性设计：统一状态机（十状态转换表）、30 秒心跳 + PID 对账、原子写入与跨进程文件锁、三级检查点与崩溃恢复、留言 inbox 四态幂等、上下文瘦身交接（摘要是索引，原始产物才是证据）、审批闸门哈希绑定。细节见 [CHANGELOG](CHANGELOG.md)。

## 加一位新员工（以 Codex / Claude Code 为例）

在设置「员工与额度」点「添加员工」按向导填写保存，再跑准入测试（L3 以上通过才算就绪），然后在工位下拉里选它上岗（或加入替补队列）。也可以直接在 `config.json` 的 `employees` 里加一条，字段如下：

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

命令模板占位符：`{prompt}` 提示词（经环境变量传入，避免引号 / 换行问题）、`{model}`、`{effort}`、`{promptFile}`、`{cwd}`。若该 CLI 支持从 stdin 读提示词，把 `stdinFile` 设为 `executor-prompt.txt`，引擎会用管道方式调用。`--model {model}` / `--effort {effort}` 在值为空时会自动整段去掉。

API 型员工：`type: "api"`，填 `baseUrl`（OpenAI 兼容）、`model`、`apiKeyEnv`（存 Key 的**环境变量名**），把 `enabled` 改为 `true`，并在系统环境变量里设置该变量。**Key 绝不写进 config.json、代码或日志。**

## 从源码运行 / 打包

- 直接跑源码：`py web_app.py`（config / tasks 在同目录；需先装 pywebview）。
- 打包 exe（Windows）：双击 `build.bat`，它会装 pywebview + PyInstaller 并打包 `web_app.py`，产物 `dist\AgentLoopPlatform.exe`，依赖系统 WebView2 Runtime，不内带 Chromium。
- 引擎自测（假员工，不耗任何额度）：`py test_engine.py`。
- Qt 回退版：`app.py`（PyQt5 + PyQt-Fluent-Widgets），需手动打包，默认构建不包含它。

文件构成：`web_app.py` 网页渲染入口、`bridge.py` 前后端桥接（只映射引擎函数，不写第二套业务逻辑）、`web-ui/` 前端页面、`engine.py` 引擎（纯标准库）、`app.py` Qt 回退版、`config.default.json` 默认配置参考、`test_engine.py` 引擎自测。

## 安全边界

- 任务只在自己的 `tasks/<id>/` 目录里跑；监工提示词写死：不删文件、不改执行产出、不出目录、不装东西（派活单明说除外）。
- 监工 / 执行都带跳过权限确认的开关（如 `--dangerously-skip-permissions` / `-y`），这是无人值守自动化的前提，也意味着**派活单的范围就是安全边界**——写清禁区，别把重要目录直接当任务目录。操作级授权（逐条命令审批）是当前架构的已知上限，平台做的是任务级闸门 + 审计。
- 所有子进程都有超时（任务默认 30 分钟、健康检查默认 15 秒），超时整棵进程树杀掉（Windows 用 `taskkill /T /F`）。
- 无账号系统、无云端、无自动更新；全部状态是 exe 同目录的 `config.json` + `tasks/` 文件。
- API Key 只从环境变量读；日志记录命令模板和员工输出，不记录 Key。
- CLI 员工子进程只继承环境变量白名单（系统必需 + 代理 + 员工配置显式声明的 `env`），平台进程里的 API Key 等无关变量不会传给员工（v2.8.1）。
- 没有可用审查员工时，监工 PASS 不会自动完成：任务转入等待决策，由老板换审查员工 / 重跑 / 显式跳过审查（审计留痕）/ 终止（v2.8.1）。

- **Antigravity 条款（2026-12-16 核实官方条款第 6 条）**：通过受支持接口运行未修改的 Antigravity harness 是允许的，包括第三方 UI 包装、被其他 harness 作为工具/子 agent 调用、CLI headless 模式；禁止把 Antigravity 凭证/OAuth token 拿到官方运行时之外的第三方软件里用、修改/绕过运行时或把 harness 当原始模型代理、共享/拼池/转售个人权益。本平台只以 headless CLI 方式调用未修改的 `agy`、不接触其凭证，属于条款明示允许的用法；违规后果为 Antigravity 访问被暂停（可申诉），不影响 Google 账号整体。来源：https://antigravity.google/terms

## 已知限制

- 自动替补只覆盖监工工位；执行 / 审查员工出问题时任务会 FAIL / 出错，需要手动换人后重跑。
- API 型员工纯文本进出，不能当执行 / 审查替补。
- 新手引导只展示安装/登录指引、不代装代登录：新用户仍需自己准备并登录至少一位 CLI 员工。

## 第三方组件与许可证

- **pywebview**：BSD 许可证；界面渲染依赖系统 **Microsoft Edge WebView2 Runtime**。
- Qt 回退版 `app.py` 使用 **PyQt-Fluent-Widgets**（GPLv3，仅限非商用）与 **PyQt5**（GPLv3 / 商业双授权）；默认构建不包含它们，使用回退版时请遵守相应许可证。

## 版本记录

见 [CHANGELOG.md](CHANGELOG.md)（v1 → v3.5）。各版本 exe 在 [Releases](../../releases)。
