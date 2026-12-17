# Changelog

## v3.5
### 桌面 Mock E2E + 执行者替补
- **执行者替补**：执行工位替补队列真正生效——执行者额度耗尽/登录过期（executor 报告 status=failed 且命中登录/额度错误）、派活后挂死（有 dispatched 无 reported 且监工超时）、或开跑前主执行者不合格（停用/API/manual/不存在）时，自动换替补队列中首个合格员工（已启用 CLI、具备执行能力，只用现有员工互替）以同一位监工重跑；每位执行者只试一次。验收 FAIL（监工/Reviewer）绝不换人；执行者故障明确时不误换监工。换人写 status swaps + executor_swapped 事件 + 审计，任务详情可见；新执行者与监工/Reviewer 同人时标注独立性警告。无合格替补转 BLOCKED（executor_unavailable）等老板决策（Needs You 可换执行员工恢复），不假装完成
- **监工提示词**：执行者因登录/额度/超时失败时要求报告写 status=failed 并带原始错误，不要顶替执行、不要把员工故障写成验收 FAIL，平台据此换替补
- **桌面 Mock E2E**：新增 `e2e_desktop_mock.py`——真窗口模式（本地桌面跑）启动 pywebview 窗口加载前端，经 JS 调 bridge 建任务、Mock 员工执行产出、Reviewer PASS、校验 UI 收到推送且 DOM 显示完成，再以新进程重启应用校验状态/事件一致；`--headless-bridge` 模式不起窗口走同一链路（CI 可跑，不验证 JS/WebView 本身）。隔离临时目录+Mock 员工，不碰真实配置、不耗额度；无 GUI/无 pywebview 时明确 SKIP（退出码 2）不假绿。CI 跑 headless 链路（AGENT_LOOP_E2E_SKIP_DESKTOP=1）
- 测试十一组全过：test_engine 196 + test_memory_v29 76 + test_memory_v30 53 + test_onboarding_v30 41 + test_bridge_v301 25 + test_employee_v31 62 + test_performance_v33 29 + test_v331 100（Windows 98）+ test_intensity_v34 78 + test_executor_fallback_v35 40 + test_e2e_v35 29，共 729 项（Windows 727），CI 一并跑

## v3.4
### 任务强度分级记录（只记录与推荐，不自动派活）
- **分级结构**：建任务即记录 `intensity`——等级 L1–L4、理由、五维分数（推理/执行/验收/风险/不确定性，各 1–5）、推荐员工与实际派发（监工/执行/审查）、不一致理由、来源（手动/规则粗算）；分数只作分类依据，不假装统计意义
- **规则粗算**：未手动分级时按文本长度、验收条目、提及文件数与关键词确定性粗算，理由写明命中依据；高级配置可选 L1–L4 手动定级，任务详情可改分级（审计事件记录，实际派发不可伪造）
- **推荐只建议**：L1/L2 推荐现任工位员工，L3/L4 推荐现任/替补中首个合格者（执行/审查须已启用 CLI），不自动切换、不自动拆分、不自动组合验收、不按绩效调优
- **绩效按强度分档**：绩效统计新增 L1–L4+未分级分档（任务/完成/失败/成功率带分子分母/平均耗时/样本量），旧任务归「未分级」不猜档，样本少如实标注
- 测试九组全过：test_engine 196 + test_memory_v29 76 + test_memory_v30 53 + test_onboarding_v30 41 + test_bridge_v301 25 + test_employee_v31 62 + test_performance_v33 29 + test_v331 100（Windows 98）+ test_intensity_v34 78，共 660 项（Windows 658），CI 一并跑

## v3.3.1
### 安全收紧（GPT v3.3 审查整改）
- **整表写入收紧**：桥接层 `save_config` 拒绝 employees/connectors/roles 整表与未知段，settings/browser/safety 走白名单校验，mcpServers 只许开关既有服务器的 enabled；员工增删改走原子接口、工位走换人/替补队列接口，正常设置保存与 MCP 开关不受影响
- **整表校验完整化**：配置导入/恢复走完整 `validate_config_dict`——员工字段白名单、ID 格式、密钥类字段名拒绝，mcpServers/connectors 字段白名单+类型校验
- **旧 env 实际值迁移**：存量员工旧 `env`（dict 或 `K=V` 行）在配置加载时自动迁移——非密钥与疑似密钥都只留变量名进 `envNames`、值删出活配置、留 `envMigrationPending` 待迁移标记，事务化保存+自动备份+审计（只记变量名、不记值），重复加载幂等；用户把值设进系统环境变量后标记自动清除，前端状态栏/设置页提示待迁移清单
- **进程清理保护可见**：Job Object kill-on-close 三态（已启用/不可用/非 Windows 不适用）经 `get_state.processCleanup` 带出，状态栏与设置页展示，失败不再只留 stderr 静默 fail-open
- **前端事件委托**：index.html 移除全部内联 handler 属性与 `.onclick` 赋值，动态数据只走 data-* + addEventListener 事件委托
- 测试八组全过：test_engine 196 + test_memory_v29 76 + test_memory_v30 53 + test_onboarding_v30 41 + test_bridge_v301 25 + test_employee_v31 62 + test_performance_v33 29 + test_v331 100（其中 2 项为非 Windows 专属，Windows 上 98），共 582 项（Windows 580），CI 一并跑

## v3.3
### 员工绩效统计
- **绩效聚合**：引擎新增只读 `employee_performance`，扫描历史任务的 `status.json` / `events.jsonl` / `audit.json` 聚合每位员工绩效，不新造埋点、不写盘；损坏任务跳过并计数，缺失记录如实提示
- **指标口径**：调用次数（监工 attempts + 审查 review_started；执行为被监工调度，单列参与次数）、超时次数（审查超时 swaps 与事件双来源去重）、平均耗时（带样本量）、监工成功率（pass/(pass+fail)）、返工率（按 attempt 关联审查 NEEDS_REVISION）、执行任务完成率、审查打回率；额度只报调用次数，绝不估算 token 用量
- **按风险等级分档**：任务记录无类型字段，按 audit 风险等级（低/高/未分类）展示参与任务、完成数与监工轮次，未分类单列不藏
- **样本诚实**：所有比率带分子/分母，分母为 0 显示「暂无样本」；调用+参与 < 5 的员工标「样本少，仅供参考」；已不在配置的历史员工单列展示
- **设置页**：新增「绩效统计」分类（员工卡指标网格 + 角色明细表 + 风险分档表 + 口径说明），延续深/浅主题与对比度 token，滚动不回跳、长文本限宽
- 测试七组全过：test_engine 196 + test_memory_v29 76 + test_memory_v30 53 + test_onboarding_v30 41 + test_bridge_v301 25 + test_employee_v31 62 + test_performance_v33 29，共 482 项，CI 一并跑

## v3.1
### 员工管理界面
- **员工管理原子接口**：新增/编辑/启用/停用/删除员工与替补队列调整均为引擎原子接口（白名单字段、id 不可改、事务化保存+审计）；在岗或被替补队列引用的员工拒绝停用/删除，须先换人/移出队列
- **添加/编辑向导**：设置「员工与额度」可直接添加员工（先校验、再确认权限警告、然后保存），不再需要手改 `config.json`；员工卡提供编辑/停用/删除/准入测试等操作
- **准入五层测试**：L1–L5 逐层检测（结构校验→命令/凭证存在→headless 试跑→文件能力→完整任务，L5 耗额度须显式确认）；L3 以上通过才算就绪、未就绪员工上岗时明确警告，结论落盘 `ready`
- **岗位与替补**：四工位主员工下拉换人、替补队列加入/移除/排序；兼岗与类型不适配（监工/执行/审查只许 CLI 型）给出警告或拒绝
- **配置备份与恢复**：每次保存配置自动备份上一版到 `config-backups/`（保留最近若干份）；设置页可一键恢复上一版或指定备份，恢复本身先备份当前版、可再恢复回来
- **登录状态与就绪 chips**：员工卡按类型展示已安装/已登录/headless/完整任务就绪 chips 与登录状态分类（未登录/登录过期/缺 API Key 等）及登录指引、替补建议；Manual/API 型员工的 chips 按其类型适配，不误报 CLI 登录状态
- **env 只存变量名**：员工环境变量改用 `envNames` 只存变量名、值放系统环境变量运行时按名解析；旧 `env` 写入时自动迁移为变量名列表，含 `NAME=value` 或疑似密钥值的条目一律拒绝，密钥不落配置
- 测试六组全过：test_engine 196 + test_memory_v29 76 + test_memory_v30 53 + test_onboarding_v30 41 + test_bridge_v301 25 + test_employee_v31 62，共 453 项，CI 一并跑

## v3.0.2
- **员工卡宽度塌缩修复**：员工与额度页右侧健康详情为长字符串时挤压左侧内容成竖排单字；右侧详情限宽 38% 并允许任意断行，左侧保持弹性宽度，就绪 chips 不换行断字

## v3.0.1
### 可靠性与无障碍收尾
- **界面对比度修复（apple-design 审计）**：浅色 muted 文字、徽标、深色主按钮等配色提升至 WCAG/HIG 4.5:1 对比度；补 `prefers-reduced-motion`、可见焦点框（focus-visible），徽标字号提升至不低于 10pt 等效
- **配置保存事务化**：改配置一律先在候选副本上校验/变更，写盘成功才替换内存配置；写盘失败保留旧内存配置并明确报错，不再出现内存新、磁盘旧的不一致
- **Reviewer 证据冻结绑定**：验收单哈希在任务创建/派活时冻结，Reviewer 结论绑定冻结哈希校验，不再按当前 acceptance.md 重算；事件日志加哈希链，篡改可检出
- **任务配置快照损坏阻断**：task_config_snapshot.json 损坏时任务转 BLOCKED 等老板处理，不再静默回退全局配置
- **新手引导 Mock 适配**：Mock 演示的审查员工适配新证据校验，示例任务全闭环可跑通
- 测试五组全过：test_engine 196 + test_memory_v29 76 + test_memory_v30 53 + test_onboarding_v30 41 + test_bridge_v301 25，CI 一并跑

## v3.0
### 共享记忆二期 + 新手引导
- **记忆候选审核**：candidate 与已验证项目记忆做冲突检查（关键词重叠+极性判定，设置页标出冲突条目）；老板确认→Verified 入库（保留来源/创建者/时间/关联产物，置信度提升留痕）、拒绝→Deprecated 保留历史；新条目可取代旧决策（旧条目标 deprecated 并链 supersededBy）；每次审核写 `memory/audit.jsonl`，可撤销回滚恢复 candidate；deprecated 一律不注入新任务
- **「为什么员工知道这件事」**：任务详情展示建任务时冻结的记忆快照条目，可展开看来源/状态/置信度/冻结时间
- **新手引导**：设置页「新手引导」把员工就绪四态串成五步（安装→登录→headless→示例→完成）；agy/CodeBuddy 安装与登录指引只展示不代装；示例任务一键跑通：Mock 演示假员工全闭环不耗额度，真实模式只创建不自动运行并明确额度警告
- **Antigravity 条款核实**：官方条款第 6 条明示允许 headless CLI / 被其他 harness 作为子 agent 调用未修改的 harness；禁止凭证外用、运行时改造当模型代理、权益拼池。结论写入 README 安全边界
- 测试新增 test_memory_v30（53）+ test_onboarding_v30（41），CI 一并跑

## v2.9
### 团队共享记忆一期 + 信任收紧
- **共享记忆（memory.py 独立模块）**：项目记忆 JSON（19 条种子：架构/已否决/约束/偏好/教训/规范，每条带来源/置信度/事实或推断/状态）、任务记忆 JSON（终态自动生成 candidate，不自动升项目记忆）、建任务冻结 `memory_snapshot.json`（selectedIds/hash/预算/截断标记）、注入监工提示词预算项目≤2000字+任务≤2000字+总≤4000字整条保留丢弃、记忆是参考数据不是指令不能覆盖审批/验收、设置页「团队记忆」只读展示
- **任务级配置快照**：快速创建的员工/审批选择存 `task_config_snapshot.json`，不再改全局配置；run_task 读快照
- **删除任务并发保护**：运行中/并发删除拒绝
- **决策配置保存失败不静默**：换人后保存失败回滚角色与状态、审计 `config_save_failed`、明确报错不假装恢复
- **Reviewer 证据收紧**：只看当前 attempt 产物；review.json 强制 attemptId+acceptanceHash+产物哈希匹配，不匹配不采信且不回退 stdout
- **关窗进程清理**：有运行中任务关窗先确认；Windows Job Object kill-on-close，平台退出时系统杀员工进程树
- **员工就绪检测**：已安装/已登录/headless 通过/完整任务通过四态，设置页展示
- 测试 160→179（test_engine）+ 76（test_memory_v29）

## v2.8.1
### 安全修复（外部代码审查 P0）
- **CLI 员工环境变量白名单**：子进程不再继承平台进程全部 `os.environ`，只传系统必需（PATH/SystemRoot/TEMP/USERPROFILE/APPDATA 等）+ 代理变量 + 员工配置显式声明的 `env`；平台进程里的 API Key 等无关变量不再暴露给 CLI 员工。API 型员工仍只读自己的 `apiKeyEnv`
- **无 Reviewer 禁止自动完成**：审查工位无可用非 API 员工时，监工 PASS 不再直接标完成，任务转 `blocked`（`blockCause=no_reviewer`）等老板决策：换审查员工 / 配好后重跑 / 显式跳过审查（审计标记 `reviewSkippedByBoss`）/ 终止。Needs You 决策卡同步支持
- **README 更新到 v2.8 现状**：pywebview + WebView2、四工位、Releases 快速开始、安全边界与已知限制（旧 README 仍描述 Qt 时代）
- **修复 `config.default.json`**：agy 员工重复的 `stdinFile` 键（空串覆盖了 `supervisor-prompt.txt`，新用户监工可能收不到提示词）
- 测试 152→160

## v2.8
### 网页渲染前端（pywebview + WebView2）
- **C 版对话式前端**：任务像群聊卡片流（老板派活→监工汇报→执行产物→审查结论），四工位细轨道、决策卡插流末、需要你/正在工作/最近完成/历史分组、底部注意力条
- **桥接层 bridge.py**：只映射 engine 现有函数（任务/运行/决策/留言/员工/额度/设置/数据），js_api 加锁，长任务后台线程+事件推送，同任务防重入，额度异步+缓存先显旧值
- **决策验真**：apply_decision 失败不改状态、前端明确报错；approve/switch/retry 成功后真正启动执行（引擎补 run_task 从 running 恢复的最小修复+测试，149/149）
- **深/浅双主题**：旧 config 主题兼容（macos_dark/light，旧主题按明暗迁移），C 版默认浅色不覆盖已有 config；设置/员工/额度面板、置顶/重命名/归档/删除/导出/统计入口保留
- Qt 版 app.py 保留为回退，不删；exe 改为 web_app.py 入口打包（系统 WebView2，不带 Chromium）
- **界面细节（用户反馈）**：全局禁横向滚动条；归档任务移出主界面、收进设置「已归档」区（可恢复/删除）；设置删字体/字号行；左侧任务右键菜单（置顶/重命名/归档/删除，圆角毛玻璃+自定义弹窗）；删详情顶部按钮排；右键菜单加运行/重试与停止（运行中互斥显示，停止杀员工进程树、状态转 interrupted 可重试，验真不假装停了）

- **设置界面左右布局**：左分类导航（通用/员工与额度/MCP 工具/已归档/数据/关于）+ 右内容区，平时不全部展开；已归档进分类才看列表，行式布局+恢复/删除图标按钮
- **设置细节修复**：确认弹窗改独立层，已归档里删除/恢复后停留在设置已归档分类、只原地刷新列表与角标（不再跳回主页）；设置页明度分层（左导航最深→内容区→卡片浮起→hover/选中再一档，深浅双主题）
- **左栏拖拽缩放**：主界面分隔线可左右拖（200–480px、hover 高亮、双击恢复默认 264），宽度写回 config `settings.sidebarWidth`（与 Qt 版同字段），启动时恢复
- **设置独立窗口**：设置改为第二个原生窗口（同 index.html `?view=settings` 只渲染设置），可拖出主窗口外；已开则聚焦切分类不重复开；共享同一 Bridge，事件推送两个窗口，设置里改主题/归档/删除后主窗口自动刷新；普通小弹窗（重命名/删除确认）按住标题可在窗口内拖动，双击回居中；Mock/浏览器回退页内可拖面板

## v2.7
### UI P0：状态语言与 Needs You
- **友好状态语言**：内部状态与用户文案分离（工作中/等你批准/需要处理/已完成…），颜色只表状态
- **Needs You 决策 API**：needs_you_items 收集审批/额度/仲裁/失败/中断并按紧急度排序；apply_decision 验真后才改状态（approve/reject/switch_employee/wait_quota/retry/terminate）
- **主界面层级**：任务分组（需要处理/正在工作/最近完成/暂停或失败/历史）、两行任务行、注意力条、底部状态栏额度小条、一句话快速创建（高级配置折叠）
- 测试 134→148

## v2.6
### Employee Adapter 接口
- **统一适配器协议**：health_check / run / capabilities，CliAdapter / ApiAdapter / ManualAdapter 三实现，make_adapter 工厂
- **配置校验**：validate_employee_config 校验必填字段、命令占位符白名单、角色能力（API 型不能当执行/审查）
- 现有 config.json 零改动兼容；测试 129→134

## v2.5
### Inbox 四态与幂等
- **留言四态**：pending→claimed→started→completed，崩溃恢复时 claimed 回滚重排、started 未完成不重投并标注未确认
- **幂等**：transition_id 重复调用不重复写盘/发事件；audit 内容哈希 id；checkpoint 序号单调守卫
- 测试 124→129

## v2.4
### 上下文瘦身与交接
- **context/ 交接文件**：handoff.md / progress.md / failure_summary.md 由引擎按结构化事实生成（摘要是索引，原始产物才是证据）
- **提示词预算**：监工/审查提示词只带 brief/验收/交接/当前问题/文件路径，maxPromptChars 上限截断并标注原文路径
- 测试 118→124

## v2.3
### 检查点与崩溃恢复
- **三级检查点**：attempts/attempt_<seq>/checkpoint.json（任务/尝试/恢复三层），关键节点原子写入
- **崩溃恢复**：recover_tasks 把失联 running/reviewing 标 interrupted，blocked 保持，重复恢复幂等；核心目标：任何时候崩溃，重启后不丢失任务事实、不错误宣布完成
- **产物防篡改**：恢复与审查时校验 verified 产物哈希，review.json/audit.json 绑定 artifactHashes 与 acceptanceHash
- 测试 109→118

## v2.2
### 统一状态机
- **十状态转换表**：idle/running/paused/blocked/waiting_approval/reviewing/completed/failed/interrupted/rejected，transition_status 为唯一转换入口，非法转换不写盘
- **异常四分类**：recoverable / unrecoverable / needs_human / external_unavailable；额度/限流转 blocked 等待而非失败
- 旧状态值自动归一化（created/pass/fail/error）；UI 状态色/文案同步
- 测试 103→109

## v2.1.1
### 崩溃修复
- 员工额度面板点击卡顿崩溃防御：渲染异常保护、去掉页签淡入动画、折叠动画引用修复
- 全局崩溃日志 crash.log + 错误弹窗，不再静默退出

## v2.1
### 四工位 UI
- **四工位工作窗口**：规划/监工/执行/审查四卡，员工名、状态 pill、事件流、最近结论；工位/日志视图切换
- **留言与审批入口**：给监工留言（下一轮消费）、waiting_approval 风险列表与批准/拒绝、blocked 横幅、心跳秒数
- **苹果式圆角与一体性**：圆角五档统一、全边缘深色面、状态语义色、工位身份色
- **五版低调主题**：午夜蓝/石墨/紫灰深空/墨绿/灰白，设置中切换
- **字体替换与大小调节**：界面/等宽字体读系统已安装字体，大小 85%–130%

## v2

### Batch 2 Engine
- **30 秒心跳线程 + PID 对账**：后台 30 秒定时写入运行心跳，并结合进程 PID 对账识别失联/僵尸执行
- **执行者事件协议（`claimed` / `verified`）**：规范执行者任务认领与校验上报事件流
- **原子留言 `inbox`**：实现原子写入的任务留言收件箱机制，避免并发写冲突与半写入
- **独立 Reviewer 返工控制**：引入独立 Reviewer 评审闭环，返工上限 2 次，超限自动转入 `blocked`
- **审批闸门哈希绑定 + 跑后审计**：高风险操作审批与内容哈希强绑定，并补充执行后审计校验

### 稳定性与验收修复
- **跨进程 `status.json` 文件锁**：为 `status.json` 读写增加跨进程文件锁，保障并发状态一致性
- **真实员工验收修复**：修复 `agy` prompt 传参问题，改为经 `stdin` 传入

### 测试与范围说明
- **单元测试**：`test_engine.py` 103/103 全部通过
- **UI 未变**：本次发布聚焦引擎层升级，界面保持不变（四工位窗口后续独立发布）

## v1

- **events.jsonl 事件流**：引入结构化追加写事件日志，完整记录任务生命周期与状态流转
- **原子写入**：关键状态与配置文件采用临时文件写入 + 原子替换，避免中途崩溃导致文件损坏
- **严格判定**：收紧验收与结果判定逻辑，消除模糊匹配与误判
- **心跳对账**：增加运行态心跳与状态对账机制，及时发现失联/僵尸执行并恢复一致性
- **attempt_id**：为每次执行尝试分配独立 `attempt_id`，隔离重试上下文与产物归属
- **schema 版本**：引入持久化数据结构 `schema` 版本字段，为后续平滑迁移奠定基础
- **性能优化**：引擎与 UI 链路性能优化（并行健康检查、加载与渲染提速）
