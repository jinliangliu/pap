# codex 网关

把 `codex exec` 包成 HTTP，让 PAP 用一个普通连接器就能调用 codex。

## 为什么是「网关」而不是「改沙箱」

PAP 的沙箱跑不了 codex，不是配置问题，是三条安全前提同时成立
（见 `docs/SANDBOX.md`）：

| 沙箱现状 | codex 的要求 | 冲突 |
|---|---|---|
| `--network none`（`deploy/sandbox/runtime.py:125`） | 必须访问模型 API | 开网 = 拆隔离前提 |
| 语言白名单只有 python/javascript（`app/core/config.py:113`） | 要跑一个 CLI 进程 | 要加 shell |
| `/work`、`/tmp` 挂载 `noexec`（`runtime.py:130`） | 要执行二进制 | 要放开 noexec |
| 工具 30 秒 / 任务 120 秒 | 一次改代码动辄十几分钟 | 要提两个数量级 |

四条全改，等于把沙箱铲掉。所以 codex 留在**沙箱之外**，由本服务在自己的进程里
调 CLI；PAP 只看到两个普通 HTTP 端点。

**关键收益：模型密钥留在网关，永不进入 PAP 的库、日志与模型上下文。**
PAP 只拿一个到网关的 Bearer。

## 这一层不做什么

不做审批、不做审计、不做租户隔离、不做权限判断。**这些全在 PAP 侧。**

网关不是权威，它只是执行器。任何「谁能调、调几次、花多少钱」的判断落到这里，
就等于造了第二套权限体系，而那一套不受 PAP 的审批链约束。

## 启动

```bash
export CODEX_GATEWAY_TOKEN="$(openssl rand -hex 24)"   # 必填，没有就不启动
export CODEX_GATEWAY_PORT=8899
export CODEX_GATEWAY_HOST=127.0.0.1
export CODEX_GATEWAY_WORKSPACE_ROOT=/var/lib/codex-gateway
export CODEX_GATEWAY_CONCURRENCY=2
python deploy/codex-gateway/gateway.py
```

网关自己要有 codex 的模型凭据：`CODEX_HOME=/etc/codex`（里面放 `auth.json`）
或 `OPENAI_API_KEY`。**不要**把凭据配成 PAP 的连接器凭据——那样平台就持有了
模型密钥，等于把这次架构选择的好处又送回去。

依赖复用主项目（`fastapi` + `uvicorn`），不单独维护一份 requirements；
需要独立部署时用同一个虚拟环境，或按 `pyproject.toml` 里这两项自行安装。

### 模型 id 必须是代理真实提供的名字

`~/.codex/config.toml` 里写错模型名不会在启动时报错，而是在第一次调用时回
`503 No available channel for model <name>`。这个错误看着像代理故障，实际是
名字不存在。

先查清单再写配置：

```bash
curl -s https://<代理>/v1/models -H "Authorization: Bearer $OPENAI_API_KEY" \
  | python -c "import json,sys; print([m['id'] for m in json.load(sys.stdin)['data']])"
```

注意 codex 0.172 要求 `wire_api = "responses"`，只支持 chat-completions 的模型
即使出现在清单里也用不了。

### 可执行文件找不到时

`_resolve_codex()` 依次尝试 `CODEX_GATEWAY_CODEX_BIN`、`codex.cmd`、`codex`。
npm 安装被打断时常出现「包在、shim 没了」的半装状态——三个 `codex*` 被改名成
`.codex-XXXX`，命令直接消失。此时指到真实二进制即可：

```
CODEX_GATEWAY_CODEX_BIN=C:\Users\<user>\AppData\Roaming\npm\node_modules\@openai\codex\node_modules\@openai\codex-win32-x64\vendor\x86_64-pc-windows-msvc\bin\codex.exe
```

如果连它都报 `WinError 193`（不是有效的 Win32 应用程序），说明二进制本身写坏了，
只能重装：`npm i -g @openai/codex`。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `CODEX_GATEWAY_TOKEN` | 无（必填） | 调用方 Bearer；空值拒绝启动 |
| `CODEX_GATEWAY_HOST` / `PORT` | `127.0.0.1` / `8899` | 默认只监听回环，对外必须走反向代理 + TLS |
| `CODEX_GATEWAY_CONCURRENCY` | 2 | 同时执行的作业数 |
| `CODEX_GATEWAY_QUEUE_LIMIT` | 8 | 超出直接 429，不无限排队 |
| `CODEX_GATEWAY_JOB_TIMEOUT` | 900 | 墙钟上限，到点 kill |
| `CODEX_GATEWAY_KEEP_WORKSPACE` | false | 排障时置 true 保留工作区 |
| `CODEX_GATEWAY_CODEX_BIN` | 自动查找 | Windows 上是 `codex.cmd` |

## 接口

### `POST /run`

```json
{
  "session_id": "conv-8f3a",
  "prompt": "在 src/ 下给 parse() 加空值处理，并补一条测试",
  "files": "{\"src/parser.py\": \"...\", \"tests/test_parser.py\": \"...\"}",
  "timeout_seconds": 600,
  "wait_seconds": 90
}
```

- `session_id` 可选，但**只要涉及多轮就必须传**。语义见下节。
- `files` 可以是映射，也可以是 **JSON 字符串**。必须支持字符串：PAP 的自定义
  工具参数只有 `string/integer/number/boolean`（`app/schemas/custom_tool.py:15`），
  表达不了嵌套对象。
- `wait_seconds > 0` 时同步等待，最多 110 秒。**PAP 的自定义工具超时上限是
  120 秒**（`app/schemas/custom_tool.py:71`），所以同步模式只能覆盖短任务。
- 返回：`job_id`、`session_id`、`status`、`summary`、`changed_files`、`diff`、`exit_code`。
- 同步响应里超过 100k 字符的 `diff` 会被清空并置 `diff_truncated=true`——
  工具结果会进模型上下文，几十万字符的补丁会直接把窗口打满。

### 会话：同会话排队，跨会话并行

| 维度 | 行为 |
|---|---|
| 同一 `session_id` 的多个 prompt | **串行排队**，FIFO，一次只跑一个 |
| 不同 `session_id` | **并行**，受 `CONCURRENCY` 限制 |
| 未传 `session_id` | 一次性作业，并行，工作区用完即删 |

三条配套语义：

1. **工作区跨作业保留**。同一会话共用一棵代码树，第二个 prompt 看到的是第一个
   改过的结果。换目录续接等于让它看一棵空树。
2. **续接同一 codex 会话**。首次作业从启动横幅抓 `session id: <uuid>`，之后用
   `codex exec resume <uuid> <prompt>` 接上，上下文不断。
3. **每次作业的 patch 只含自己改的**。作业结束后把当前状态提交成新基线，
   下一次 diff 从新基线算起；否则第二次调用会把第一次的改动再报一遍。

**排队上限**：单会话 `CODEX_GATEWAY_SESSION_QUEUE_LIMIT`（默认 8），超了直接 429。
同一会话堆几十个 prompt 说明调用方在批量灌任务——那应该开多个会话并行，
而不是排一条长龙。

**为什么锁要在并发额度之外**：先拿会话锁、再抢全局并发槽。顺序反过来的话，
「同一会话的第 2 个作业」会占着全局槽干等第 1 个跑完，两个会话就能把并发吃满，
第三个会话永远排在门外。

### `GET /jobs/{job_id}`

异步查询，返回体与 `/run` 同形。用于 `wait_seconds` 到期时返回 `running` 之后续查。

### `POST /jobs/{job_id}/cancel`

尽力而为。已经在飞行的模型请求无法撤回，取消只保证不再算作成功。

### `GET /healthz`

不校验令牌：编排系统没有凭据，它只需要知道进程活着。

### `POST /debug/echo`

把请求原样回显，用于排查「PAP 到底把参数发成了什么形状」。不做任何执行。

## 产物：patch 是唯一可信的东西

每个作业在独立临时目录里 `git init` + 提交基线，结束后 `git add -A` 取
`git diff --cached`。这份 patch 就是 PAP 回读核验的依据——没有可回读的差异，
审批单会停在 `EXECUTED` 而没有结论（见 `docs/APPROVALS.md`）。

工作区默认在作业结束后删除：patch 已经提取进内存，留着只会把磁盘占满。

## PAP 侧配置

### 1. 连接器

```
POST /api/v1/connectors
{
  "name": "codex",
  "display_name": "Codex 编码代理",
  "kind": "http",
  "base_url": "https://codex-gw.example.com",
  "auth_type": "bearer",
  "timeout_seconds": 120
}
```

然后写凭据（就是 `CODEX_GATEWAY_TOKEN` 的值）：

```
PUT /api/v1/connectors/codex/credential
{"secret": "<CODEX_GATEWAY_TOKEN>"}
```

### 2. 工具一：提交作业（写操作，走审批）

```
POST /api/v1/admin/tools
{
  "name": "codex_submit",
  "display_name": "交给 Codex 改代码",
  "description": "把一个编码任务和当前代码树交给 Codex 执行。返回 job_id；若 110 秒内完成则直接返回结论与改动清单。耗时任务请随后用 codex_job_status 查询。",
  "method": "POST",
  "url": "/run",
  "risk_level": "write",
  "timeout_seconds": 115,
  "params": [
    {"name": "prompt", "location": "body", "type": "string", "required": true,
     "description": "要它做什么。写清目标与边界，不要写实现步骤。"},
    {"name": "session_id", "location": "body", "type": "string", "required": false,
     "description": "会话标识。同一会话的多个 prompt 会串行执行并接续上下文，不同会话并行。通常传当前 conversation_id。"},
    {"name": "files", "location": "body", "type": "string", "required": false,
     "description": "代码树，JSON 字符串：{\"相对路径\": \"文件内容\"}。首次提交时给；同一会话的后续 prompt 可以省略，沿用已有工作区。"},
    {"name": "wait_seconds", "location": "body", "type": "integer", "required": false,
     "description": "同步等待秒数，最大 110。默认 0 = 立即返回 job_id。"}
  ]
}
```

**`risk_level` 必须是 `write`。** codex 会改文件、会跑命令，把它标成 `read`
就能绕过整条审批链——这是这个集成里最容易犯的错。

### 3. 工具二：查询作业（只读）

```
POST /api/v1/admin/tools
{
  "name": "codex_job_status",
  "display_name": "查询 Codex 作业",
  "description": "按 job_id 查询 Codex 作业的状态、结论与改动清单。只用于 codex_submit 返回 running 之后续查，不要重复提交同一个任务。",
  "method": "GET",
  "url": "/jobs/{job_id}",
  "risk_level": "read",
  "timeout_seconds": 30,
  "params": [
    {"name": "job_id", "location": "path", "type": "string", "required": true,
     "description": "codex_submit 返回的作业标识。"}
  ]
}
```

两个工具的 URL 都写相对路径，由连接器的 `base_url` 补全、凭据也从连接器取。

### 4. 给谁用

- 想当**工具**用：把 `codex_submit` / `codex_job_status` 加进某个 agent 的
  `allowed_tools`，并打开 `can_write`。
- 想当**同事**用：新建一个 agent（职责写「我负责改代码」），只给它这两个工具，
  再让主智能体委派过去。委派比逐次审批更适合整轮授权。

## 无人值守下的行为

数字员工半夜调 `codex_submit` → 写操作 → 无审批单可用 → 任务落 `NEEDS_HUMAN`，
进「待我处理」。这是刻意的：**自动批准 codex 改代码，等于让它无人监督地改生产文件。**

要让它真在夜里干活，正确做法是先给它一个「只读 + 出 patch」的变体
（`--sandbox read-only` + 只返回 diff），人早上审 patch；而不是把审批关掉。

## 排查

| 现象 | 原因 |
|---|---|
| `401` | 令牌不匹配；确认 PAP 连接器凭据与 `CODEX_GATEWAY_TOKEN` 一致 |
| `429` | 全局队列满，或同一 `session_id` 排队超过上限 |
| `503 No available channel for model <x>` | 模型 id 不在代理清单里，见上节 |
| `WinError 193` / `Exec format error` | codex 安装损坏（二进制写了一半），重装 |
| `error: You've hit your usage limit` | 账号额度耗尽，与网关无关；换凭据或等恢复 |
| `status: timeout` | 超过 `JOB_TIMEOUT`。调大它，或把任务拆小 |
| `changed_files` 为空但 `summary` 有内容 | codex 只回答没改文件。检查 prompt 是否要求「动手改」 |
| `404` on `/jobs/{id}` | 作业已过 `JOB_TTL`（默认 1 小时），或换了进程（作业表在内存） |

## 已知边界

- **单进程**：作业表在内存。多副本要换共享存储，否则 A 提交、B 查询会 404。
- **无认证分级**：一个令牌能跑任何 prompt。要按用户隔离，就得在前面加一层
  带身份的代理，或者干脆给每个租户单独部署一个网关。
- **无成本计量**：codex 的 token 用量没有回传，`cost_micros` 仍然是空的。
  要算钱只能按作业时长粗估。
