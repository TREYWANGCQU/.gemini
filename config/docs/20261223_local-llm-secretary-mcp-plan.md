# 本地小模型 24h 秘书机制与 Ollama MCP Server 实施方案

> 阶段：`/verifier` 实机核查与测速已完成，已按核查结论修订为可执行基线（可进入 `/builder` 落地代码与配置）  
> 说明：因 `C:\Users\Reaticle\.gemini\config\docs` 触发平台内置保护边界拒绝写入，修订版已持久化至会话 Artifact 目录；请手动覆盖同步至 [20261223_local-llm-secretary-mcp-plan.md](file:///c:/Users/Reaticle/.gemini/config/docs/20261223_local-llm-secretary-mcp-plan.md)。

---

## Locked Decisions（已确认架构决策）

1. **MCP Server 依赖架构**：纯 Python stdlib + `httpx` 零外部依赖 stdio JSON-RPC 2.0（直接使用 `C:\Python314\python.exe` `3.14.4`，启动快、免维护 venv）。
2. **24h 秘书调度底座与投递地址**：复用现有 Antigravity `sidecars`（`CRON_TZ=Asia/Shanghai` + 确定性 Python 闸门 + `mailgun` MCP），发件人 `y.wang@reaticle.com`，**收件目的地址统一为 `reaticle@icloud.com`**；敏感原文仅在本地 Python 脚本直连 Ollama 处处理，严禁进入云端 Sidecar Agent 上下文。
3. **本地模型与零重载契约**：固定使用本地已就绪的 `nsfw-lab-27b:latest`（即 **Qwen3.8-27B-Heretic**，来源 [nsfw-lab-27b.Modelfile](file:///D:/ai/研究与思路/config/nsfw-lab-27b.Modelfile#L3-L5)：`0bserverx/Qwen3.8-27B-Heretic-Abliterated-Uncensored-GGUF` / `RVN-Q4_K_M-multilingual.gguf`，`15.41 GB`，固化 `num_ctx 98304`），保留 `OLLAMA_MODEL` 环境变量以便日后扩展。**MCP Server 默认不传 `num_ctx`**，严格维持与 VS Code Copilot / Python CLI 的零重载共享。
4. **防拖慢默认策略**：交互式 MCP 默认 `reasoning_effort = "none"`（`"think": false`，实测热驻留 `0.45s` / `52.81 tok/s`），仅在明确需要摘要或深度推演时显式切至 `"low"` / `"medium"` / `"xhigh"`（内部将 `"high"` 映射为 `"xhigh"`，规避模板 HTTP 500）。

---

## Goal Description

### Objectives
1. **业务目标（24h 个人秘书 + 高密度邮件推送）**：结合汪杨在「重庆征信（商务/报告/邮件）」与「重庆大学（科研/论文/数据）」双线并行的工作模式，充分利用本地 RTX 4090 上的 **Qwen3.8-27B-Heretic**（`nsfw-lab-27b:latest`），构建**低成本、数据不出域、不拖慢前台工作、可 24h 异步运行**的个人秘书管线，定期（或事件触发）通过 `reaticle.com` 邮件通道向 **`reaticle@icloud.com`** 发送**高密度、可执行、零废话**的简报邮件。
2. **技术路径（轻量 Python MCP Server + 推理强度动态切换）**：设计一个轻量级 Python stdio MCP Server，连接本地 Ollama (`http://127.0.0.1:11434`) 上的 `nsfw-lab-27b:latest`（`Qwen3.8-27B-Heretic`），提供 Antigravity `mcp_config.json` 配置片段与 `none` / `low` / `medium` / `xhigh`（含 `high -> xhigh` 兼容映射）`reasoning_effort` 切换契约。

### Constraints & Hard Boundaries

| 边界维度 | 物理 / 协议硬约束 | 对架构设计的强制影响 |
| :--- | :--- | :--- |
| **显存与零重载硬约束** | `NVIDIA GeForce RTX 4090`（`24564 MiB`）；加载 `nsfw-lab-27b:latest`（`num_ctx 98304` + `OLLAMA_FLASH_ATTENTION=1` + `OLLAMA_KV_CACHE_TYPE=q8_0`）后实测 `21686 MiB` 已用（`21.18 GiB`）、**剩余 `2457 MiB`（`2.40 GiB`）**，`100% GPU` | 1. **禁止传 `num_ctx`** 覆盖 Modelfile 固化的 `98304`（避免 KV Cache 重建与模型重载）；<br>2. 仅支持**单模型驻留**；定时任务与交互式调用须错峰并做空闲显存预检，避免前台开 Blender/ComfyUI 时溢出到 CPU。 |
| **Ollama API 与模板兼容** | 原生 `/api/chat` 的 `think` 参数受 `RVN-Q4_K_M-multilingual.gguf` 内置 `gguf_chat_template` 约束：**仅支持 `false` / `"low"` / `"medium"` / `"xhigh"`（默认）**；**实测传入 `"high"` 会触发 HTTP 500 Jinja Exception** | MCP Server 必须做显式映射：`none -> false`、`low -> "low"`、`medium -> "medium"`、`high -> "xhigh"`、`xhigh -> "xhigh"`；并推荐直连原生 `/api/chat` 以精确控制 `think`、`keep_alive` 与 `options`。 |
| **速度与延迟护栏** | 实测热驻留 `~50–53 tok/s`，但冷启动加载 **`11.94s`**；且开启思考后耗时成倍上升（同一短题：`false` `0.45s` / `"low"` `3.40s` / `"medium"` `8.93s`） | 1. 默认 `reasoning_effort="none"`（`"think": false`）；<br>2. 禁止自动劫持常规主对话（仅显式点名调用）；<br>3. 后台任务须避开交互高峰并在运行前检查显卡负载。 |
| **MCP 传输协议** | Antigravity 通过 stdio（`stdin`/`stdout`）运行 MCP Server，严格要求 `stdout` 仅输出合法 JSON-RPC 2.0 帧 | 所有诊断日志、异常堆栈、Ollama 超时重试信息**必须全部写入 `stderr`**，严禁 `print()` 污染 `stdout`。 |
| **邮件外发与隐私门禁** | 遵循 [reaticle-mail/SKILL.md](file:///C:/Users/Reaticle/.gemini/config/plugins/reaticle-mail/skills/reaticle-mail/SKILL.md)：入站用 `gmail` skill，出站默认 Mailgun `post-v3-domain-messages`（`domain: reaticle.com`, `from: y.wang@reaticle.com`） | 1. 24h 自动秘书邮件**仅限发送至 `to: ["reaticle@icloud.com"]`**（沿用 [life2027-watchdog/sidecar.json](file:///C:/Users/Reaticle/.gemini/config/sidecars/life2027-watchdog/sidecar.json) 自提醒豁免 HITL 先例）；任何其他收件人仍严守人工确认（HITL）；<br>2. 必须带去重/冷却（Cooldown）与空转静默门禁（无增量则不发信）；<br>3. 敏感原文由本地 Python 脚本直连 Ollama 脱敏压缩，**禁止经云端 Sidecar Agent 中转**。 |
| **OS 睡眠与常驻边界** | Windows 工作站若进入睡眠/休眠，本地 Ollama 与定时任务均中断 | 24h 机制需区分「Antigravity `sidecars` 调度」（依赖宿主进程）与「Windows Task Scheduler + 电源策略/Wake Timer」（纯离线常驻）。 |

---

## Fact Grounding & Prerequisites (事实锚定与前置验证)

### Verified Local Facts（本轮 `/verifier` 已实测确认）
- **GPU 与显存（空载）**：`NVIDIA GeForce RTX 4090`，总 `24564 MiB`，空闲 `21924–21943 MiB`（桌面已占 `~2.18 GiB`）。
- **Ollama 版本与环境变量**：`ollama version is 0.40.25`（`C:\Users\Reaticle\AppData\Local\Programs\Ollama\ollama.exe`）；已全局配置 `OLLAMA_MODELS=D:\ai\model`、`OLLAMA_FLASH_ATTENTION=1`、`OLLAMA_KV_CACHE_TYPE=q8_0`。
- **本地模型实态（已核查 Modelfile 与 `ollama show`）**：
  - `nsfw-lab-27b:latest`（ID `f828bcc8a42a`）：即 **Qwen3.8-27B-Heretic**（来源 [nsfw-lab-27b.Modelfile](file:///D:/ai/研究与思路/config/nsfw-lab-27b.Modelfile#L1-L16)：`D:/ai/model/RVN-Q4_K_M-multilingual.gguf`，`15.41 GB`，固化 `num_ctx 98304`、`num_predict -1`、`stop "<|im_end|>"` / `"<|im_start|>"`；Capabilities 含 `tools` / `thinking` / `completion`）。*注：`ollama show` 显示 `architecture: qwen35`、`26.9B` 仅因该 GGUF 复用 `qwen35` 架构标识，无需再执行 `ollama pull qwen3.8:27b`。*
  - `nsfw-lab-27b:qwen35-backup`（ID `b416e158c540`，`num_ctx 65536`）：旧版 `Qwen3.5-27B-heretic.i1-Q4_K_M.gguf`（`15.4 GB`）回滚标签。
  - `D:\ai\model\` 另存未注册的 `Qwythos-9B-Claude-Mythos-5-1M-Q8_0.gguf`（`8.87 GB`）。
- **实机单次测速与显存探针结果**（脚本：[ollama_speed_probe.py](file:///C:/Users/Reaticle/.gemini/antigravity/brain/068f37d1-b87a-4f4e-9120-465b58fd03ec/scratch/ollama_speed_probe.py)，不传 `num_ctx`，同短题 `1+2+3+4+5`）：

| 测试项 | `think` 参数 | 总耗时 | 加载耗时 | Prompt / Eval Tokens | 速度 (`tok/s`) | 思考字符数 | 结果 |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| 冷启动 | `false` | `12.66s` | `11.94s` | 39 / 12 | `44.56` | 0 | OK |
| 热驻留 | `false` | `0.45s` | `0.00s` | 39 / 15 | `52.81` | 0 | OK |
| 热驻留 | `"low"` | `3.40s` | `0.01s` | 67 / 153 | `50.32` | 194 | OK |
| 热驻留 | `"medium"` | `8.93s` | `0.00s` | 37 / 430 | `49.80` | 495 | OK |
| 热驻留 | `"high"` | — | — | — | — | — | **`HTTP 500` Jinja Exception**（仅支持 `xhigh`/`medium`/`low`） |

  - 加载后 `nvidia-smi`：`21686 MiB` 已用（`21.18 GiB`）/ `2457 MiB` 空闲（`2.40 GiB`）；`ollama ps`：`20 GB`、`100% GPU`、`98304`、`llamacpp`。卸载后恢复至 `2200 MiB` 已用。
- **Python 与包管理工具**：`C:\Python314\python.exe`（`Python 3.14.4`，已装 `httpx`、`requests`；**未装** `mcp`、`ollama`、`pydantic`）；`uv.exe` 位于 `C:\Users\Reaticle\.local\bin\uv.exe`；`C:\Users\Reaticle\.gemini\config\mcp_servers` 尚待创建。
- **现有 MCP 配置**：[mcp_config.json](file:///C:/Users/Reaticle/.gemini/config/mcp_config.json) 已注册 `chrome-devtools-mcp`、`exa-search`、`mailgun`、`reaticle-blender`。
- **现有定时自动化底座**：`C:\Users\Reaticle\.gemini\config\sidecars\` 已部署多个 `builtin: "schedule"` 边车任务（如 [life2027-watchdog/sidecar.json](file:///C:/Users/Reaticle/.gemini/config/sidecars/life2027-watchdog/sidecar.json)），原生支持 `CRON_TZ=Asia/Shanghai` + `agentapi new-conversation` + `agent_permissions.access_grants`。

### Prerequisites & Unverified Assumptions（前置依赖与待核销假设）
- **[Unverified Assumption]** `"think": "xhigh"` 在真实晨报/周报长文本上的耗时、思考 token 长度及输出质量尚未实测（建议仅用于夜间/周末离线批处理）。
- **[Unverified Assumption]** 当前主机 Windows 电源计划是否允许夜间不睡眠 / 仅熄屏常驻，待用户确认。
- **[Unverified Assumption]** 用户日常邮件中是否已通过 Cloudflare Email Routing 稳定将 `@reaticle.com` 转发至 Gmail，供入站只读聚合使用（按 `reaticle-mail` 文档假定为是）。
- **[Unverified Assumption]** `num_ctx 98304` 在多任务（如浏览器/Blender 并行）与长文本 Prefill 叠加下的峰值显存余量尚未压测（当前空载静态仅余 `2.40 GiB`）。

---

## Proposed Changes

### 1. 整体架构：云端大模型 × 本地 27B 秘书 × 确定性探针分工

```mermaid
flowchart LR
    subgraph Sources["本地与入站数据源（零敏感外泄）"]
        G["Gmail 只读增量<br/>(未读/重点线程)"]
        W["本地工作区变更<br/>(Git 提交/TODO/文档)"]
        S["既有 Sidecar 状态<br/>(如 relationship-state.json)"]
    end

    subgraph Gate["第一层：确定性 Python 预采集、闸门与隐私直连"]
        P["collect_digest_inputs.py<br/>去重 / 冷却 / 增量判定 / 显存预检"]
    end

    subgraph LocalLLM["第二层：本地 Ollama (RTX 4090 24GB)"]
        O["nsfw-lab-27b:latest (Qwen3.8-27B-Heretic)<br/>不传 num_ctx（继承 98304）/ think: false|low|medium|xhigh"]
    end

    subgraph MCP["交互通道：轻量 Python MCP Server"]
        M["ollama_qwen_mcp.py<br/>stdio JSON-RPC 2.0（仅显式调用）"]
    end

    subgraph Delivery["第三层：Sidecar 投递（仅收脱敏摘要）"]
        SC["Antigravity Sidecar Agent<br/>仅接收 shouldSendEmail + 脱敏摘要"]
        MG["Mailgun MCP<br/>y.wang@reaticle.com -> reaticle@icloud.com"]
    end

    G --> P
    W --> P
    S --> P
    P -->|"无增量或显存不足 -> 静默退出"| End["Skip"]
    P -->|"有增量 -> 本地直连 /api/chat 压缩"| O
    O -->|"仅输出脱敏高密度 HTML/Text"| SC
    SC --> MG
    M <-->|"按需直连 /api/chat（不传 num_ctx）"| O
```

#### 本地小模型高价值定位（避免错误用法）
- **最适合本地 27B 的 5 类高频秘书任务**：
  1. **高密度晨报 / 晚报蒸馏**（每天 08:30 / 21:30）：把过去 12–24h 的未读邮件摘要、Git 变更、待办漂移压缩为一屏 **≤ 300 字结论 + Top 3 行动项 + 风险红灯** 的邮件。
  2. **隐私敏感草稿预处理**：征信/合同/内部会议纪要/个人复盘等**不宜直接送往公网云模型**的文本，先用本地 27B 做脱敏摘要、结构化字段提取与要点聚类。
  3. **长文本/批量初筛（省云端额度）**：大批量邮件分类、文献摘要初筛、日志异常聚类（`think=false` / `low` 极速批处理），仅将真正需要深度裁决的 10% 升级给云端主模型。
  4. **离线/夜间批处理**：在人休息时用 `think="xhigh"` 对周度笔记、代码仓库提交历史做慢速盘点，次日早上直接看结果邮件。
  5. **作为 Antigravity 的专用 MCP 子工具**：在主对话中显式委派「用本地 27B 润色/脱敏/抽取/对比」。
- **不适合本地 27B 的任务**：强实时多轮复杂工具编排、跨 10+ 仓库的深度架构裁决（交给云端主模型更稳、更快）。

---

### 2. 高密度秘书邮件契约（防骚扰 + 高信噪比）

1. **三段式极简结构（阅读耗时 ≤ 60 秒）**：
   - `【今日决断 Top 3】`：每条 1 句话，格式 `[项目/领域] 动作 + 截止/阻塞点 + 推荐选项`。
   - `【增量雷达】`：仅列**发生变化**的项（新邮件需回复、仓库滞后/冲突、里程碑逾期），无变化项一律折叠或省略。
   - `【已代劳/已过滤】`：一行统计（如“已过滤 14 封通知类邮件，3 条低优动态待周末汇总”）。
2. **发信硬门禁（防疲劳）**：
   - **No Delta, No Email**：确定性脚本先做 diff/状态检测；若当日无新邮件且无超期预警，**严禁调用 LLM、严禁发邮件**。
   - **收件白名单硬编码**：`from: "y.wang@reaticle.com"`、`to: ["reaticle@icloud.com"]`。
   - **时间窗约束**：
     - 晨报（`08:30 Asia/Shanghai`）：行动聚焦（当日 Top 3 + 昨日遗留）。
     - 实时急件哨兵（每 30–60 分钟纯脚本扫一遍，仅当命中高优白名单发件人/关键词/逾期红线时才唤醒本地 27B 压缩并触发邮件，带 `4h` 同事件冷却）。
     - 周报（每周日 `20:00`）：趋势复盘（`think="xhigh"`）。

---

### 3. 轻量 Python MCP Server 设计契约

#### 目标文件位置
- `c:\Users\Reaticle\.gemini\config\mcp_servers\ollama_qwen_mcp.py`

#### 暴露工具（Tools）矩阵（最小完备集）
1. **`ollama_chat`**：向本地 Ollama 发送单轮/多轮对话，支持显式指定 `reasoning_effort`（`"none" | "low" | "medium" | "high" | "xhigh"`）、`model`（默认读环境变量）、`system`、`temperature`、`keep_alive` 与 `include_thinking`（默认 `false`，避免冗长思考草稿撑爆主模型上下文）。**默认不传 `num_ctx`**（严格继承 Modelfile 固化值 `98304`）；仅当显式传入且带强制确认标志时才透传。
2. **`ollama_digest_to_brief`**：专用高密度压缩工具（固定输出「Top 3 决断 / 增量雷达 / 风险与过滤统计」Markdown，默认 `reasoning_effort="low"` 或 `"none"`）。
3. **`ollama_health`**：只读探针，调用 `/api/tags`、`/api/show` 与 `/api/ps`，返回 Ollama 在线状态、当前驻留模型、显存/GPU 比例及 `thinking` 能力。

#### `none` / `low` / `medium` / `xhigh` 切换参数契约（已按实测模板修复）
| 档位 | MCP 入参 `reasoning_effort` | 原生 Ollama `/api/chat` 映射 | `num_predict` 建议 | 实测短题耗时 / 适用场景 |
| :--- | :--- | :--- | :--- | :--- |
| **关闭（默认）** | `"none"` | `"think": false` | 不强行截断（或 `-1`） | **`0.45s`**（热）；快筛、邮件分类、字段提取、格式转换、交互式问答 |
| **低** | `"low"` | `"think": "low"` | 不强行截断（含思考 token） | **`3.40s`**（热，153 tok）；日常晨报压缩、单封邮件要点提炼 |
| **中** | `"medium"` | `"think": "medium"` | 不强行截断（含思考 token） | **`8.93s`**（热，430 tok）；跨文档摘要、技术方案对比、脱敏草稿生成 |
| **高（兼容映射）** | `"high"` | **`"think": "xhigh"`** | 不强行截断（含思考 token） | 内部映射规避 Jinja `HTTP 500`；复杂报告审阅 |
| **超高（离线）** | `"xhigh"` | `"think": "xhigh"` | 不强行截断（含思考 token） | 夜间/周末离线深度推演（慎用于交互场景） |

> **关键说明**：
> - Ollama `/api/chat` 的 `num_predict` 为**思考 token + 正文 token 总预算**；若强行设小（如 `1024` / `2048`），可能出现思考耗尽预算、正文为空的情况。因此默认沿用 Modelfile 的 `num_predict -1`（不截断），仅在调用方显式指定时才传入。
> - MCP Server 支持 **3 层优先级覆盖**：`单次 tool call 入参 reasoning_effort` > `环境变量 OLLAMA_DEFAULT_REASONING_EFFORT` > `硬编码默认值 "none"`。

#### `mcp_config.json` 配置片段契约（待 `/builder` 落地）
```json
// config/mcp_config.json (追加至 mcpServers 对象内)
{
  "mcpServers": {
    "ollama-qwen": {
      "command": "C:\\Python314\\python.exe",
      "args": [
        "C:\\Users\\Reaticle\\.gemini\\config\\mcp_servers\\ollama_qwen_mcp.py"
      ],
      "env": {
        "OLLAMA_HOST": "http://127.0.0.1:11434",
        "OLLAMA_MODEL": "nsfw-lab-27b:latest",
        "OLLAMA_DEFAULT_REASONING_EFFORT": "none",
        "OLLAMA_KEEP_ALIVE": "10m",
        "OLLAMA_TIMEOUT_SEC": "180"
      }
    }
  }
}
```
> **推理强度环境变量切换速查**（默认不传 `num_ctx`；只需修改 `OLLAMA_DEFAULT_REASONING_EFFORT` 即可切换全局默认档位，单次调用仍可动态覆盖）：
> - 关闭思考（零拖慢默认）：`"OLLAMA_DEFAULT_REASONING_EFFORT": "none"`
> - 低推理（摘要/要点）：`"OLLAMA_DEFAULT_REASONING_EFFORT": "low"`
> - 中推理（均衡分析）：`"OLLAMA_DEFAULT_REASONING_EFFORT": "medium"`
> - 超高推理（离线复盘）：`"OLLAMA_DEFAULT_REASONING_EFFORT": "xhigh"`（传 `"high"` 也会自动映射为 `"xhigh"`）

> **防拖慢与显存驻留提示**：
> - `OLLAMA_NUM_CTX` **刻意不配置、请求体默认不传 `num_ctx`**，保证与 VS Code Copilot / Python CLI 共用 `98304` 零重载。
> - `OLLAMA_KEEP_ALIVE: "10m"` 平衡显存回收与冷启动（`11.94s`）；如高频交互可调至 `"30m"`，批处理脚本若需跑完即释放显存可单次传 `keep_alive: 0`。
> - 仅在**显式点名**（隐私脱敏、批量快筛、离线摘要）时调用 `ollama-qwen` MCP，严禁将其作为常规云端主对话的默认前置/后置步骤。

---

### 4. Work Breakdown Structure (WBS)

| 波次 | 任务 | 产出 / 影响路径 | 拓扑 |
| :--- | :--- | :--- | :--- |
| **W1** | 前置边界确认（无 `ollama pull`） | 确认 `xhigh` 在真实摘要载荷下的耗时、Windows 电源夜间不睡眠策略、以及 Cloudflare 转发 Gmail 链路 | `Single` |
| **W2** | 编写轻量 Python MCP Server 脚本（纯 stdlib + `httpx`） | `c:\Users\Reaticle\.gemini\config\mcp_servers\ollama_qwen_mcp.py`（默认不传 `num_ctx`、含 `high -> xhigh` 映射与 `stderr` 日志隔离） | `Single` |
| **W3** | 增量更新 `mcp_config.json` 并完成 stdio 冒烟测试 | `c:\Users\Reaticle\.gemini\config\mcp_config.json`（使用 `C:\Python314\python.exe`） | `Single` |
| **W4** | 部署 24h 秘书第一版（本地直连 Ollama 预采集脚本 + `sidecar.json` + 邮件模板） | `config/sidecars/local-secretary-digest/sidecar.json`（显式声明 `agent_permissions.access_grants`: `command(python)`、`mcp(mailgun/post-v3-domain-messages)` 等，`to: ["reaticle@icloud.com"]`）+ `scripts/collect_digest_inputs.py`（直连 `/api/chat`、含显存预检与单卡锁） | `Single` |

> **Execution Topology Recommendation**：任务规模清晰且存在强前后依赖（先确认边界，再写脚本、改配置、验证），默认采用 **`Single`** 单会话串行流（`/builder` → `/verifier`）。

---

## Verification Plan

### Acceptance Criteria
1. `ollama_qwen_mcp.py` 通过 stdio MCP 握手（`initialize` -> `tools/list` -> `tools/call`）且 `stdout` 无任何非 JSON-RPC 杂音。
2. `ollama_health` 可正确识别本地 Ollama 在线状态、`nsfw-lab-27b:latest`（`Qwen3.8-27B-Heretic`）及 `/api/ps` 驻留比例。
3. 请求体默认**不包含 `num_ctx`**；与 VS Code Copilot / Python CLI 交替调用时，`ollama ps` 与服务日志无 KV Cache 重建或模型重载。
4. 分别以 `reasoning_effort="none" | "low" | "medium" | "high" | "xhigh"` 调用 `ollama_chat`，请求体中映射为 `false | "low" | "medium" | "xhigh" | "xhigh"`，**0 次 HTTP 500 Jinja 异常**，且返回延迟与思考 token 呈现符合梯度。
5. 默认不把思考草稿泄入主对话响应（`include_thinking=false`）。
6. 24h 秘书管道在「无增量」或「空闲显存不足」场景下严格静默（`shouldSendEmail=false`，0 LLM 调用、0 邮件发出）；发信仅允许 `from: "y.wang@reaticle.com"` → **`to: ["reaticle@icloud.com"]`**，且敏感原文未进入云端 Sidecar Agent 上下文。

### Failure Mode Defenses
- **Ollama 未启动或端口不可达**：MCP 工具返回结构化错误 JSON（含 `ollama serve` 提示），不崩溃退出 stdio 会话。
- **单卡 24GB 显存争用/超时/CPU 卸载**：配置 HTTP timeout（`180s`）、`keep_alive`（`10m`）与跨进程文件锁；批处理脚本运行前检查 `nvidia-smi` 空闲显存（不足则跳过），错开交互高峰期。
- **邮件轰炸**：引入 `lastSentAt` 冷却状态文件与去重指纹（SHA-256），相同摘要内容 24h 内禁止重发。
