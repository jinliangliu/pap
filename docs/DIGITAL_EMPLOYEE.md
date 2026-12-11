# 数字员工：下一阶段规划

> 本文是规划稿与设计。**P0 已落地**（2026-12-07），P1–P3 仍是规划。
> 落地范围：`schedules.agent_name`/`purpose`、`agents.shift_json`、
> `agent_turn` 执行分支、无人值守的 `needs_human` 收尾、控制台班次设置。
> 上线前必须设 `AGENT_TURN_ENABLED=true`，默认关闭（见 §5.5）。
> 落地按第 7 节分期推进，不要跳过 P0 直接做看板。

## 0. 一句话

**数字员工 = 有岗位的 Agent。** 三件事缺一不可：它自己会按时开工、会在没有人叫它的时候
把结果找到该看的人、干过的活留下可考核的凭证。形象、语音、实时视频都不在这一层。

这个定义不是修辞。它决定了 P0 必须先打通「没有人提问也能跑完一轮」——
去掉这一条，剩下的只是一个更聪明的助手，不是员工。

![数字员工：三处缺口与四段推进](architecture/08-digital-employee.svg)

## 1. 先划清边界：它不是数字人

用户提的「豆包数字员工」有两类完全不同的东西被同一个词包住了。分开说：

| | 实时数字人（不做） | 数字员工（本文范围） |
|---|---|---|
| 交付物 | 会说话的形象、口型、表情 | 一件被办完的事、一份按时出现的结论 |
| 核心指标 | 延迟（首帧、口型对齐）、拟真度 | 办成率、按时率、成本、谁批的 |
| 失败长什么样 | 表情不自然、音画不同步 | 该报的没报、报了但没人看见、办错了还没人知道 |
| 依赖 | GPU、TTS、ASR、视频链路 | 调度、任务、身份、审批、观测 |
| PAP 现状 | 零（没有 TTS/ASR，没有 ffmpeg，服务器无 GPU） | 骨架已七成（见第 2 节） |

两者唯一的重叠是「都用了 Agent 这个词」。把它们混在一起排期，会得到一条
「先买 GPU、先接语音」的路，而那条路上的每一步都不改善「活干完了没有」。

**明确不在本文范围**：形象渲染、语音合成与识别、实时视频、拟人化人格扮演、
主动推销式打扰（没人要它做的事它自己去找话说）。

## 2. 现有的骨架：七成已经有了

这一阶段不是从零搭，是把已有的零件接成一条回路。已核实的能力（含代码位置）：

| 能力 | 现状 | 位置 |
|---|---|---|
| 岗位即数据 | `agents` 一行：名字、职责、工具边界、读写开关、委派预算、启停 | `app/models/agent.py` |
| 工具边界 | 目录**按边界裁剪**：无授权、无 Scope、无站点的工具模型根本看不到 | `app/tools/gateway.py` `list_available_for_context` |
| 只读/可写 | 每个 Agent 一个 `can_write`；只读时写工具在目录里就不出现 | 同上 `_has_access` |
| 写前停 | 写操作生成审批单，冻结当时的边界快照，跨两次请求 | `app/services/approval_service.py` |
| 写后核验 | 写工具必须声明 `verifier`，执行后回读；未声明时 `verify()` 返 `None`，不得声称已核验 | `app/tools/gateway.py:569` `verify` |
| 记事 | 长期偏好、梦境整理、按可见性过滤 | `app/services/memory_service.py` |
| 委派 | `delegate_to_agent` + 子集判定 + 深度/环/预算 | `app/agents/nodes.py` |
| 观测 | 每轮一条 trace，含 `agent_name`、token、工具名 | `app/models/observability.py` |
| 调度底座 | 5 段 cron 解析、幂等窗口、advisory lock 单实例、`next_fire_at` 推进 | `app/services/schedule_service.py` |
| 任务底座 | 状态机 + 重试 + `UNKNOWN` 终态 + 幂等键 | `app/services/task_service.py` |

**注意最后两行的措辞**：调度与任务都齐，但它们**不通向 Agent**。这是本阶段全部工作的起点。

## 3. 三处真实缺口（都有代码证据）

### 3.1 岗位：`agents` 没有「班次」，`schedules` 没有「是谁」

- `Schedule` 的字段是 `workspace_id` + `kind` + `cron` + `task_template_json`，
  **没有 `agent_id` 或 `agent_name`**（`app/models/task.py:322` 起）。
- 调度触发后走 `create_task(kind=TaskKind.SCHEDULE)`，
  `task_runner_service._execution_plan` 只接受 `compute.kind ∈ {document, code}`
  （`app/services/task_runner_service.py:495`），**没有「跑一个 Agent」这个分支**。

直接后果：现在能定时「生成一份 docx」，不能定时「让现场作业这个岗位去看一遍报警」。
后者才是数字员工。

### 3.2 主动性：只有请求驱动，没有别的入口

- `ChatService.handle_message` 需要一个 `Identity`（`app/services/chat_service.py:393`）。
  这本身不是问题——`Identity` 是个普通 dataclass，后台可以构造。
- 问题在于**没有任何人调用它**：除了 `POST /api/v1/chat` 与入向 MCP 的
  `pap_delegate`（那也是外部请求驱动），没有第三个入口。
- `maintenance_loop` 每 30 秒跑一次清扫与过期，但**不产生对话轮次**
  （`app/workers/maintenance.py`）。
- 而且即使手动构造一次后台对话，也**没有投递路径**：结果只会落在该用户的会话列表里，
  没有任何机制把它推到人眼前（见 3.3）。

### 3.3 交付：投递的闭集里没有「通知人」

- `delivery_service.deliver_task_output` 的投递方式是**调一个写工具**
  （`delivery: {tool_name, arguments}`），且走 `gateway.execute_approved`。
  （`app/services/delivery_service.py:259`）
- 也就是说：现在的「定时投递」= 定时调一次外部系统的写接口。它不能「把结论写进某个人的会话」，
  更不能「在 IM 里 @ 他」。
- 会话本身有 `channel` 字段，但取值只有 `api` / `studio`
  （`app/services/chat_service.py:69` `_channel_of`），控制台按它分流
  （`console.js:2348` 对话台只取 `channel=api`）。没有「由某个岗位发起」这一档。

**这三处合起来的症状很具体**：你没法让平台在早上八点自己看一眼、把结论发给你。
所有能力都在，缺的是把它们串起来的那根线。

## 4. 还有三件必须先说清的代价

不做这三件事，数字员工一上线就会以三种方式坏掉。

### 4.1 无人值守 × 写操作 × 审批 300 秒 = 必然过期

`approval_expire_seconds` 默认 **300**（`app/core/config.py:60`）。
一个凌晨 3 点自己开工的岗位，如果中途要做写操作，审批单在 3:05 过期，
这一轮变成 `EXPIRED`，而**没有人知道它在等**。

这不是缺陷，是设计约束：写操作必须有人确认，这条不能为「无人值守」让步。
所以方案不是延长超时，而是**把「需要人」变成一种正常终态**：

- 岗位默认 `can_write=False`（只读巡检）。要写，就得人在场；
- 无人值守的一轮遇到写操作，**不生成审批单**，直接以
  `needs_human` 收尾，结论是「我查到 X，要做 Y，需要你批」；
- 人看到这条结论后**在正常对话里发起**那次写操作——那时有人在场，300 秒够用。

这条会写进 P0 的验收：**跑一个写操作，在不批的情况下，必须得到一条
「待你处理」而不是一张 5 分钟后过期的审批单**。

### 4.2 单轮成本：12–17k prompt tokens，且没有提示词缓存

线上实测（`obs_traces`，近 14 天）：平均 **17,292** prompt tokens / 轮，
单次 `llm.call` 的 attrs 里 `prompt_tokens` 是 12,425。「每次工具调用都重发整份
system（3,492 字符）+ 44 个工具的清单」，没有 `cache_control`。

对数字员工这是硬约束，因为它是**乘法**：一天 24 轮 × 一个岗位 = 每天 40 万 token 起。
三件事必须一起做：

1. **岗位的工具边界必须收窄到能干活的最小集**（不是可选项）。`field-ops` 现在配 3 个工具，
   这就是范本；默认 `assistant` 是 `allowed_tools=null`（全开），不能拿它当数字员工。
2. **按岗位注入更短的 system**。现在 `SYSTEM_PROMPT` 是 3,492 字符（规划器用），
   `CHAT_SYSTEM_PROMPT` 只有 307 字符（业务助手用）。岗位走后者那条路，不要走前者。
3. **成本必须记账**。`obs_traces.cost_micros` 这一列已经在，但 `with_cost=0`——
   近 14 天**没有一条**填了成本（模型单价未配，见 `docs/TODO.md` M4）。
   数字员工没有成本数，就没法回答「这个岗位值不值」。

### 4.3 岗位不是「一个更长的提示词」

最容易走偏的一步：把「你是现场作业员，每天检查报警」写成一段 `instruction`，
然后指望它自己按时开工。**不会**。`instruction` 只进提示词，不产生触发。

岗位是一个**结构**，至少四段，缺一段就不成立：

| 段 | 落点 | 不说清会怎样 |
|---|---|---|
| 职责 | 现有 `agents.description` + `instruction` | 模型不知道边界，会去干别人的活 |
| 班次 | **新增**：`schedules.agent_name` + `purpose` | 没有触发，等于没有这个岗位 |
| 工具与写入权限 | 现有 `allowed_tools` + `can_write` | 权限过宽，一次误操作就是事故 |
| 交付对象 | **新增**：结果送给谁、以什么形式 | 干完了没人知道，等于没干 |

## 5. 设计：把三处缺口补成一条回路

### 5.1 一处新表，三处小改（不新建一套体系）

**核心判断：不新建 `digital_employees` 表。** 岗位就是 `agents` 的一行——
这是平台既有的定位（「智能体不是代码里的函数，而是数据库里的一行」），
新建一张表会让「一个人两套权限」这种账永远算不清。

改动集中在四处，都是加字段/加分支，不改既有语义：

| 位置 | 改动 | 为什么在这里 |
|---|---|---|
| `schedules` | 加 `agent_name`（可空）、`purpose`（`task` / `agent_turn`） | 复用现有 cron、幂等窗口、advisory lock；加一列不改老行语义。用岗位名不用 UUID：`agents.name` 租户内已唯一，触发时不必多查一次库；改名后悬空由服务层落 FAILED，不静默跑错人 |
| `agents` | 加 `shift_json`（班次描述，冗余便于展示）、`delivery_json`（交付对象） | 岗位属性跟着 Agent 走，避免第二处事实 |
| `task_runner_service` | 新增分支：`agent_turn` 类型的 schedule 任务**不进沙箱**，改调 `ChatService` | 唯一有资格「跑一轮对话」的地方，别在调度器里重写一份 |
| `conversations.channel` | 新增取值 `agent`（由岗位发起），控制台对话台默认**不显示**，另设「岗位收件箱」 | 已有字段、已有过滤习惯，加一个值不影响老数据 |

`agent_turn` 的执行路径（P0 的关键，五步）：

```
cron 触发 → create_task(kind=SCHEDULE, purpose=agent_turn)
         → 构造 Identity（user_id = 岗位的 owner，roles/scopes 现取）
         → ChatService.handle_message(thread=岗位固定 thread, message=岗位的「上班指令」)
         → 结果 markdown 写回该 thread 的 assistant 消息
         → 若 needs_human：写一条「待处理」（P1）
```

**「上班指令」不是用户提问**，是岗位自己的开场白，例如：
「现在是你 08:00 的巡检。按职责检查过去 8 小时的报警，只读。查到异常就给结论，
没有异常就说没有。」这句话由 `shift_json` 生成，不由模型自由发挥——
否则每天说法不一样，考核就没法比。

### 5.2 `Identity` 从哪来（这是最容易做错的一步）

后台构造 `Identity` 有三个必须守住的点：

1. **不能提权**。`user_id` 是这个岗位的 **owner**（谁建的岗位、谁负责它），
   `roles` / `scopes` **每次触发时现取**，不查快照。撤了权，下一轮立即降级。
   这条与 `delivery_service` 现在的做法一致（`_current_permissions` 现取）。
2. **不能拿管理员豁免**。`is_platform_admin=False` 写死。
   否则一个岗位管理员建的巡检岗位会跳过所有站点授权。
3. **租户上下文必须显式绑定**。`create_task(..., context=copy_context())` +
   `bind_tenant()`，与 `schedule_service._fire_one` 现有写法相同。
   **漏了这一步会以错误的租户身份写库**（这条在 `MEMORY.md` 里有前科）。

### 5.3 交付：三个层级，从「落库」到「找人」

不要一上来就做 IM 推送。按「人能不能看见」分三层，每层独立可用：

| 层 | 做法 | 前置 | 解决什么 |
|---|---|---|---|
| L1 落库 | 结论写进该岗位固定的 thread | 无（P0 自带） | 「它干过什么」有据可查 |
| L2 收件箱 | 控制台新增「待我处理」列表：跨岗位汇总 `needs_human` + 今日结论 | 无（P0 之后即可） | 「它跑完了我不知道」 |
| L3 外推 | 走现有 **MCP 入向**（`pap_delegate` 已有 await 语义）+ 一个「推送」交付器 | 有真实外部系统 | 「我不在控制台时也要知道」 |

**L3 不要自建 IM 机器人。** 平台已经有出向连接器（能调外部系统的工具）与
入向 MCP（外部能调平台）。要在企业微信/飞书里收到消息，正确做法是配一个
「发消息」的写工具，由岗位在结束时调它——这样它自动继承审批、限流、审计、回读核验。
自建一套推送通道等于把这四样全部重建一遍，而且建在平台之外。

### 5.4 考核：只有四个数，多一个都是自欺

`obs_traces` 已经有每轮的 `agent_name`、`llm_calls`、`tool_calls`、token、状态。
岗位看板只回答四个问题：

| 指标 | 口径 | 别滑向哪 |
|---|---|---|
| 按时率 | `started_at` 与 `next_fire_at` 的差 ≤ 阈值 | 不要把「重试成功」算回按时 |
| 办成率 | 终态 `completed` / 总轮次，`needs_human` **单列** | 不要把 `needs_human` 算失败——那是正常终态 |
| 人工介入率 | 每轮里出现过审批或追问的比例 | 这是**质量信号**，不是越低越好 |
| 成本 | Σ `prompt_tokens` × 单价（先补 M4 的单价配置） | 不要用「平均耗时」替代成本 |

**明确不做**：给岗位打「绩效分」。`docs/DESIGN.md` §5 已经拒绝过 eval 评分层，
理由对岗位同样成立——「它在干什么」与「它干得好不好」混在一起，两件事的可信度会一起下降。
上面四个数是**事实**，不是评分。

### 5.5 与现有能力的边界（三条不能破）

1. **审批不因无人值守而放宽。** 你不批，它就不写。它只会告诉你「我要写，等你」。
2. **边界只收窄不放宽。** 岗位的权限 = owner 的权限 ∩ 岗位边界。
   岗位不能被授予 owner 没有的 scope，也不能靠委派绕开。
3. **可回退。** `AGENT_TURN_ENABLED=false`（**默认值**）时：`purpose=agent_turn` 的调度直接跳过、
   `channel=agent` 的会话不展示、看板隐藏。老路径（document/code 定时）一行不改。

## 6. 验收：每条都要能反向验证

沿用 `docs/DESIGN.md` §7 的规矩——**把实现去掉，测试必须变红**。

| 验收 | 破坏方式 | 期望 |
|---|---|---|
| 岗位能自己开工 | 不给 `schedules.agent_name` | 那一轮根本不该产生 |
| 身份不提权 | 把 `roles/scopes` 改成快照 | 撤权后下一轮仍用旧权限 → 断言失败 |
| 租户不串 | 去掉 `bind_tenant` | 写库抛 `TenantIsolationError` |
| 无人值守不卡审批 | 让它生成审批单 | 5 分钟后 `EXPIRED`，且无人知晓 → 断言「必须是 needs_human」 |
| 交付不落空 | 去掉 L1 写回 | 该 thread 查不到 assistant 消息 |
| 成本可算 | 把 `cost_micros` 留空 | 「岗位日成本」返回 `null`，界面必须显示「未配置」而不是 0 |
| 可回退 | 把 `AGENT_TURN_ENABLED` 置 false | 岗位班次任务落 FAILED(AGENT_UNAVAILABLE)，老的 document 定时不受影响 |

**第四个是最重要的一条。** 它不是功能测试，是「这个设计有没有把无人值守与审批的冲突
想清楚」的测试。想不清楚，就会做出一个「半夜三点静默失败」的系统。

## 7. 四段推进

判据是**上一段暴露的问题**，不是日期。

### P0 能自己开工（最小闭环）—— 已落地

- `schedules.agent_name` + `purpose`；`agent_turn` 分支走 `ChatService`
- 岗位固定 thread + 上班指令由 `shift_json` 生成
- **只读**为前提（`can_write` 可为真，但 P0 的验收只测只读路径）
- 无人值守遇写操作 → `needs_human` 终态，不生成审批单
- 控制台：智能体编辑弹窗内「班次」一栏（cron + 时区 + 上班指令），
  卡片上显示已排班的 cron

落地位置：

| 改动 | 文件 |
|---|---|
| 数据层（两列 + 两枚举 + 一个终态） | `app/models/task.py` · `app/models/agent.py` |
| 迁移 | `alembic/versions/b7e4c2a90f15_digital_employee_shift.py` |
| 执行链 | `app/services/agent_turn_service.py` |
| 调度透传 | `app/services/schedule_service.py` `_fire_one` |
| 任务分支 | `app/services/task_runner_service.py` `_run_agent_turn` |
| 无人值守收尾 | `app/agents/nodes.py` `create_and_wait_approval` |
| 班次接口 | `GET/PUT /api/v1/agents/{ref}/shift` |
| 界面 | `static/console/assets/console.js` 智能体弹窗与卡片 |
| 验收 | `tests/integration/test_agent_shift.py` · `test_agent_shift_api.py` |

**开工判据**：出现「每天/每周固定要看一次」的诉求，且答案多数时候一样。
**完成判据**：一个只读岗位连续跑 7 天，每天 08:00 出一条结论，
没有一次静默失败，成本可读。

> 尚未做的两件（下一轮）：L2「待我处理」列表、`cost_micros` 单价配置。
> 没有单价，「成本可读」这条完成判据无法判定。

### P1 会找人

- 「待我处理」列表（跨岗位汇总 `needs_human` + 今日结论 + 一键跳到对话）
- `channel=agent` 在对话台默认隐藏，避免把人的会话列表淹掉
- L3 外推**只做接口**：允许岗位在结束时调一个「发消息」写工具（走审批链）

**开工判据**：P0 跑起来后出现「它跑完了我不知道」。
**完成判据**：跑了一周的岗位，人**没有一次**需要主动去翻会话才知道结果。

### P2 可考核

- 岗位看板：四个数（按时率 / 办成率 / 人工介入率 / 成本）
- 补 `model_providers` 单价 → `cost_micros` 开始有值（这是 `TODO.md` M4 的第一项）
- 一条 trace 详情里能看出「这一轮是哪个班次触发的」

**开工判据**：两个以上岗位同时在跑，且有人问「哪个岗位在空转」。
**完成判据**：能回答「这个岗位上个月花了多少钱、办成多少件事」，且数字可追到 trace。

### P3 岗位化

- 一岗多人（按站点/时段分片）、交接（上一班留下的未完成事项）
- 按岗定权限（不再只靠 owner 的权限）
- 岗位模板：从一份定义一键建岗（复用 `studio_*` 的创建路径）

**开工判据**：一个岗位的活已经需要两个人分。在此之前都是过度设计。

## 8. 明确不做

| 不做 | 理由 |
|---|---|
| 形象 / 语音 / 实时视频 | 不改善「活干完了没有」，只增加幻觉面与 GPU 成本（本机无 GPU） |
| 自动批准 | 无人值守恰恰是**最不能**放松审批的场景 |
| 岗位绩效分 | 与 `DESIGN.md` §5 拒绝 eval 层的理由相同 |
| 自建 IM 推送通道 | 应复用一个「发消息」写工具，白拿审批/审计/回读；自建等于重建四样 |
| 让岗位自由决定「要不要上班」 | 触发必须是 cron 或显式调用。模型判断「今天要不要巡检」是不可复现的 |
| 多岗位自由群聊协作 | 已有 A2A 委派；「几个岗位在群里互相商量」没有可验收的产出 |

## 9. 已知边界（落地前要认的账）

- **单机 cron 精度**：`next_fire_at` 逐分钟扫描、30 秒一轮巡检，实际触发误差在分钟级。
  要求秒级准点的场景不适用。
- **会话会变长**：岗位 thread 每天加一轮，一年 365 轮。压缩会介入，
  但「岗位的历史结论」与「对话上下文」是两回事，P2 要考虑把结论另存为可检索的台账。
- **成本随岗位数线性增长**，没有共享前缀缓存（未做 `cache_control`）。
  岗位数超过 10 个时，这一项会变成首要成本，届时要先做提示词缓存再谈扩岗。
- **`needs_human` 需要人真的会看**。收件箱没人打开，等于没有交付。P1 的验收必须
  包含「一周内人实际打开过几次」，否则这个功能只是心理安慰。

## 10. 相关文件

- [`DESIGN.md`](DESIGN.md) §5（明确不做）、§7（反向验证）
- [`AGENTS.md`](AGENTS.md) 智能体边界与治理
- [`A2A.md`](A2A.md) 委派子集语义
- [`CONTEXT.md`](CONTEXT.md) 长对话压缩（岗位 thread 会用到）
- [`OBSERVABILITY.md`](OBSERVABILITY.md) trace 与 `agent_name`
- `app/models/task.py` · `app/services/schedule_service.py` · `app/services/task_runner_service.py`
