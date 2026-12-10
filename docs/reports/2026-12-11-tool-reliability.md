# 工具可靠性修复与验收 · 2026-12-11

## 五项修复

| 问题 | 实现 | 验收 |
| --- | --- | --- |
| 模型反复查资料，迟迟不给现场结果 | Skill 首屏收敛为复用已授权来源、一次有界本机首调、按具体缺口读一条记忆。保留宿主选择、accessibility flags 和遮挡排障操作卡 | 三个独立 Codex CLI 合成任务的真实调用和夹具审计一致，R1 直接读取字段，R2 无精确记忆时直接枚举原生子窗口，R3 缺严格参数时停止派发 |
| 源码、服务和客户端能力加载缺少核验 | 三端 Skill 同步后逐文件核对 SHA-256，HTTP 的 19 个工具 schema 和 description 与源码逐项比较；新增 CLI 新任务验收器 | 当前 19 项工具契约一致，严格夹具返回 `not_started`；客户端逐端实测见下节 |
| 后台要求只靠提示，provider 仍可能抢焦 | 12 个桌面相关工具增加严格布尔参数 `strict_background`，严格请求在任何桌面 I/O、观察钩子和 worker 派发前拒绝潜在副作用路线 | 逐工具回归将桌面入口设为失败哨兵，确认严格拒绝前没有调用；仅保留原生元数据与桌面状态例外 |
| 整窗定位截断，作用域和身份变化难以可靠判断 | `invoke_pattern` 增加 `expected_url` 和 `max_scan`，通过独立 UIA client 解析唯一文档并复核根、文档、目标身份。`read_document` 改为逐元素缓存和本地扫描预算 | 整窗不完整、文档内唯一控件、重复目标、替换元素、PID/URL 变化、超时和扫描耗尽均有回归；隔离 Edge 动作后独立读回 `93 → 94` |
| 记忆缺少下一步和停止条件 | 沿用 summary 字段，固定条件、首调、别重试、改变什么才试的顺序。新增独立合成夹具方案，保留旧方案和未解决项 | 定向 recall 完整读回同一 revision，新增方案维持 rank 0、`uses_foreground=true` |

补充修复了启动结果中的过期展示提示、`reveal` 的句柄及进程生命周期重验、
`ScrollIntoView` 返回 False 的失败语义，以及 scoped provider 超时的 `unknown` 状态。

## 回归与真实 Edge 夹具

安装环境 Python 执行 `-B -W ignore::ResourceWarning -m unittest discover -s tests -p "test_*.py" -q`，
552 项通过。参数拒绝与验收输出超限用例会生成预期拒绝结果，既有 FastMCP `inputSchema`
弃用提示仍存在。

`tests/live_edge_field.py` 在私有非输入桌面启动实际 Edge `158.0.4370.61`，使用临时配置和离线合成页。
原生枚举确认目标字段需要另一条读取路线，文档读回核对了错误 URL、身份模式、行截断、密码排除及字段 `93`。
scoped 动作先验证严格生产请求被拒绝，再在已独立核验的隔离执行器中完成获授权的普通调用，独立读回 `94`。
本次记录 172 个输入桌面样本、0 次桌面切换、0 个前台或焦点事件，清理后 Job 活动进程为 0，临时目录已删除。

独立 CLI 回放保存了三组提示、实际 tool call/result 和服务端夹具审计。原始 summary 将缺少 Python
finally 退出事件计为失败，随后通过六个已记录进程 PID 的独立退出核验修正评分，最终 3/3。
更早一次 R2 选择 `with_tree=true` 的失败保留在回放说明中。当前每个情境各一轮有效样本。
验收脚本统一复用挂起创建、先绑定 Job 再恢复的执行器，版本与注册预检限时 20 秒，
路由回放限时 120 秒。退出或超时后终止自有进程树并核对归零，清理未确认时无法通过。
新增回归覆盖正常退出、非零退出、超时及根进程退出后的遗留子进程清理。

## 三端部署

Codex、Claude、DSH 及安装运行目录的 7 份 Skill 资源逐文件 hash 一致。现有计划任务启动最终 helper，
监听 `127.0.0.1:8765`，19 个工具的 schema 和 description 与源码一致。
部署备份位于 `.superpowers/deploy-strict-scope-20261211-001120`。

三个客户端均有通过临时 `deskweft` HTTP 配置发出一次合成
`read_document(strict_background=true)` 的证据。实际工具事件及对应返回均已核对，
通过任务的退出码为 0，Job 清理后活动进程为 0。

| 客户端 | 验收入口与条件 | 证据 |
| --- | --- | --- |
| Codex | bundled CLI 继承完整本机模型路由，本次调用级配置只开放目标工具并明确授权 | `codex.json` |
| Claude | 独立 MCP 配置和工具白名单曾通过，最近两次复测零工具调用 | `claude.json`、`client-attempts.json` |
| DSH | headless 临时配置使用 `insert` 注册 MCP，临时引用本机 Codex 已授权 Responses 路由 | `dsh.json` |

DSH 默认 headless 路由报告 `MISSING_CREDENTIAL`，desktop 使用 workbuddy。
验收中的临时路由通过子进程环境变量引用既有凭据。DSH 自动补齐的可选参数按在线 schema
核对类型及默认值，核心参数、未知字段和额外调用均严格校验。
stdout 或 stderr 超过验收上限直接判未验证，避免前缀中的合格记录掩盖尾部额外调用。

早期认证、工具授权和参数匹配失败，以及一次 DSH 响应后超时、两次 Claude 零调用的记录，
保存在 `client-attempts.json`。这些是历史模型回放样本，不是当前部署判据。

### 改用无模型验收

- **工具是否可用**：默认运行进程内 MCP 自检；加 `--deployed` 核对三端持久注册，再向
  本机 MCP 端点查询完整工具描述并与源码比较。契约不匹配时不执行探针；匹配后仅做一次
  合成严格拒绝探针，不启动应用。该路径不启动模型或 Agent，实测 19 项匹配。另用 Codex
  和 Claude 的 `mcp get deskweft` 核对了注册，Claude 回报 Connected。DSH 检查的是
  desktop 持久配置，不把配置或服务结果当成已有任务已刷新元数据的证明。
- **Claude 零调用**：复现中客户端已连接、初始化目录含目标工具，但第一轮模型只回复工具
  不可用，以正常终态结束，没有发出工具请求。通过样本与此并存；模型回复不能代替注册证据，
  是否在外部模型链路中丢失 schema 未证实。没有为确认工具存在继续调用模型。
- **DSH 超时**：旧任务的同一调用 ID 已返回预期拒绝；23 ms 后开始模型续轮，约 77 秒后
  续轮出现 `TRANSPORT / terminated` 并开始重试，外层截止时仍无客户端终态。不是等待
  DeskWeft 工具结果或 MCP 清理；哪一端关闭上游连接不明。可选回放的临时 Responses
  profile 改为单次尝试超时 40 秒、不重试，区分工具前后超时和失败终态。策略与诊断有离线
  回归，未重新发起外部模型请求来验证提供方。

可选的模型行为回放需要用户另行授权并明确传入 `--live-model` 或 `-LiveModel`，否则不会启动。
合成提示不等于无模型、无账单。可选回放只有看到唯一且关联的工具事件、正常终态、正常退出和
Job 清理后才通过。默认部署验收的脱敏报告为 `protocol.json`，DSH 历史时间线摘要见
`dsh-provider-timeout.json`。后续完整无模型回归通过 560 项。

## 执行边界

严格模式当前采用派发前拒绝策略。普通调用沿用 `strict_background=false` 默认值以兼容已有调用者；
严格后台任务必须传 true，缺参数的客户端须先重载或报告部署缺口。
已有任务可能缓存早期工具元数据，新任务验收覆盖重新加载后的客户端入口。

`max_scan` 限制每轮本地访问元素数，唯一文档发现仍调用 provider 的 FindAll，其内部工作受 worker 总超时约束。
文档身份复核及 `reveal` 身份重验与实际动作之间均存在时间间隔，动作效果须独立验证。
隔离夹具证据适用于记录中的版本和条件，用户现有会话的实时防抢焦能力仍待独立验证。

记忆新增方案为 `msedge@158.0.4370.61 / isolated-document-scoped-action`，revision 为
`573f19b7291a5587b9f8e06f10849716da4a9e2f8e8fd92ef50d4b2efe4b9a28`。
