# DocOps Logic V2 改造执行计划（基于真实生产遥测）

- **目标仓库**：`codex-docops-logic`（本仓库）
- **基线提交**：`fbf6f46`（注：当前工作区包含尚未提交的 `v5097` 公共版本服务改动：`M README.md`、`M scripts/dol.py`、`?? scripts/versioning.py`、`?? skills/version/`、`?? tests/test_versioning.py`；**执行本计划前请先保留/提交该部分改动，切勿回滚**）
- **实证来源**：`offline-bundle` 宿主仓库 4 个月生产运行数据（`2026-07-30` 至 `2026-11-25`，74 个活跃日）及本仓库源码逐行审计
- **制定日期**：`2026-11-25`
- **硬性约束**：
  - 保持 Python 3.11+ **纯标准库（零第三方依赖）**
  - 保持 Windows / Linux / macOS 跨平台兼容与 Codex / Kimi Code 双宿主兼容
  - 保持 `.codex-plugin/plugin.json`、`kimi.plugin.json`、`hooks/hooks.json` 与 `tests/test_plugin_contract.py` 契约一致（如需升级版本号 `0.3.0 -> 0.4.0`，同步更新双 manifest 与契约测试）
  - 保持历史证据 append-only 可追溯，迁移操作必须先做 SHA-256 备份，永不静默丢弃历史字节
  - 保留并加固现有 `version` 原子分配服务与 `exchange` 跨代理审计协议

---

## 1. 问题诊断与量化基线

在 `offline-bundle` 多会话并行工程实践中，DocOps 的**高价值确定性组件**（`versioning.py` 原子发号与账本、`cumulative_candidate_head.json` 等单点机器锚点、`compact` 文档预算、`ch`+`va` 显式验证）已证实有效；但以下 **8 类结构性缺陷** 导致了严重的正确性事故、性能退化与 Token 负收益：

| # | 生产实测现象（`offline-bundle/.docops/`） | 量化指标 | 本仓库根因位置 |
|---|---|---|---|
| 1 | **`SessionStart` 注入 Token 爆炸**（与低 Token 目标完全相反） | 单次启动注入 **27,890 字符 / ~9,470 tokens** | `scripts/dol.py:647-651` 取最新 20 条非 `ret` 卡片；生产中最新 20 条全是未晋升、单条 1,000+ 字符的 `cand` 实验流水账 |
| 2 | **`ev.jsonl` 并发损坏与 $O(N^2)$ 性能雪崩** | 体积 **7.92 MB / 68,561 行**；**295 个重复事件 ID**；`2026-11-07` 出现 **297 字节尾部 NUL 损坏**（需人工截断恢复） | `scripts/dol.py:98-102`、`176-185`：**无文件锁、无原子写**，且每次 `append_event()` 都调用 `read_jsonl()` **全量解析整个 `ev.jsonl`** 仅为了算 `len(events) + 1` |
| 3 | **`PostToolUse` 写入 87.3% 纯噪音** | **59,826 / 68,561（87.3%）** 为 `cmd`；排名第 1 是 `Bash:PYTHONNOUSERSITE=1`（10,756 次） | `hooks/post_tool_use.py:15-20` 每次工具调用都写 `ev.jsonl`；`hooks/hook_common.py:115-125` `_executable_name()` 未跳过 POSIX `VAR=val` 环境变量前缀 |
| 4 | **`dol prom` 自产非法事件 + `validate` 与 `lint` 脱节** | `dol validate` 报 **300 项错误**（295 重复 ID + 4 `invalid stage` + 1 `invalid event type`），但 `dol lint --soft` 返回 **`{"ok": true}`** | `scripts/dol.py:1263` `run_promote()` 写入 `st=to_status`（`"acc"`/`"ret"`），与 `scripts/dol.py:1036` 校验 `st` 必须匹配 `^s[0-9]{2}$` 直接冲突；`EVENT_TYPES` 缺少 `note`；`run_lint()` 未覆盖完整性/状态冲突/悬挂版本 |
| 5 | **`k.jsonl` 只写不审且即将触及 ID 溢出** | 771 张唯一卡片中 **750 张（97.3%）永久为 `cand`**，仅 19 张（2.4%）为 `acc`；均长 690 字符、最长 1,745 字符；`L` 已达 `L641`，满 `L1000` 将直接导致 `validate` 失败 | `scripts/dol.py:49` `CARD_ID_RE = ^[RCLXDESPAQ][0-9]{3}$` 仅限 3 位；`add_card()`（`1187-1200`）无长度上限/无去重/无工作流标签；`run_promote()`（`1257`）禁止退役 `acc` 且无批量清理 |
| 6 | **多文件状态脑裂、健康度误翻绿与文档漂移** | `s.md` 表头 `health: green`、正文写 `healthred`；`handoff.md` 写 `health: yellow`（滞后 4 天）；`docs/current/status.md` 滞后 20 天；`docs/current/` 膨胀至 **17 文件 / 1,675 行**（8 个 > 120 行）；历史 `L447` 因过时交接引发重复启动任务 | `scripts/dol.py:1120-1122` 任意 `va pass` 无条件把全局 `s.md` `health` 翻绿；单文件 `s.md` 缺乏多工作流隔离；`compact` 与 `R008`（`513-534`、`662-679`）仅检查 2 个文件忽略其余 15 个 |
| 7 | **悬挂 `active` 版本无法闭环 + 硬编码宿主路径** | `experiment_versions.json` 积压 **19 个长期未关闭的 `active` 版本** | `scripts/versioning.py:265-268` `cancel` 仅允许 `reserved` 且 0 绑定，无法退役废弃的 `active` 版本；`versioning.py:95,160` 硬编码了 `ise14-nph/workspace/ISE/...` |
| 8 | **`R005` / `R006` / `R007` 规则逻辑永久失效** | 仓库只要执行过 1 次 `hf upd`，`R005` 终身失效；只要有 1 条 `fail.*` 或 `cmd.*` 卡片，`R006`/`R007` 终身失效 | `scripts/dol.py:1368` 用全历史 `any(hf)` 而非对比最新时间戳；`1379,1384` 用全局前缀匹配直接短路 |

---

## 2. 总体架构决策（已确认）

1. **事件与遥测分层**：`.docops/ev.jsonl` 回归纯粹的**低频高价值语义审计日志**；`PostToolUse` 默认不再写 `ev.jsonl`，仅在 `.docops/projection.yaml` 显式配置 `telemetry.tool_trace: true` 时写入独立、带上限轮转的 `.docops/tool_trace.jsonl`（默认上限 2,000 行 / 256 KB）。`hooks/hooks.json` 与 `kimi.plugin.json` 仍保留 `PostToolUse` 入口以维持插件契约，未开启时 `post_tool_use.py` 走极速 no-op。
2. **统一并发控制原语**：将 `O_CREAT | O_EXCL` 排他锁（带 PID/时间戳与超时退避，永不暴力抢锁）和 `mkstemp + fsync + os.replace` 原子写抽象为公共基础设施，覆盖 `.docops/` 下全部读写状态与 JSONL 追加。
3. **双层状态模型（全局摘要 + 并行工作流隔离）**：
   - 保留 `.docops/s.md` 作为全局摘要、总健康度与全局锁（`health_lock`）锚点；
   - 新增可选的 `.docops/workstreams/<ws>.json` 存放各并行会话独立的 `stage` / `health` / `last_ch` / `last_va` / `blk` / `next` / `active_version` / `updated`；
   - 当全局处于 `health_lock`（如生产隔离/阻断）时，局部工作流的 `va pass` 只更新该工作流状态，**绝不覆写全局 `health`**。
4. **硬预算上下文注入**：`SessionStart` 与新增的 `dol brief` 命令默认仅注入 `st == "acc"` 的知识卡，受 `retention.session_context_max_tokens`（默认 `1500`）硬性截断。
5. **通用无损迁移**：提供 `dol migrate --dry-run | --apply` 命令，面向所有存量仓库（包括 `offline-bundle`）安全完成 `cmd` 归档、历史重复 ID 规范化、`prom.st` 修复与 `cand` 清理报告。

---

## 3. 分阶段实施任务清单

建议按以下 5 个 Phase 顺序拆分为独立可测试的提交/PR 落地；每个 Phase 完成后运行完整测试套件并保持绿灯。

---

### Phase 1（P0）：并发安全、$O(1)$ 事件追加与切断 87.3% 工具噪音

**涉及文件**：
- `scripts/dol.py`
- `scripts/versioning.py`（如抽共享锁工具，可放 `scripts/_io.py` 或由两处保持同语义实现）
- `hooks/post_tool_use.py`
- `hooks/hook_common.py`
- `schemas/ev.schema.json`
- `tests/test_dol.py`、`tests/test_hooks.py`、`tests/test_windows_compat.py`

#### 具体改动规格

1. **排他锁与原子写（`scripts/dol.py`）**：
   - 新增 `@contextmanager def docops_lock(path: Path, timeout: float = 15.0)`：
     - 使用 `os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)`；写入 `pid=<pid> ts=<iso>\n` 并 `fsync`；超时抛出带 lock 路径的可操作错误（**绝不自动删除未知锁**）。
   - `write_file_atomic(path: Path, text: str)`（目前位于 `dol.py:1536`，仅 `exchange` 使用）改进为使用 `tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)` + `flush` + `os.fsync` + `os.replace`（POSIX 下同步 `fsync` 父目录），防止同一目录并发写 `.tmp` 互相踩踏。
   - `write_state()`、`update_state()`、`cmd_hf_upd()`、`run_compact()` 均改为加锁 + `write_file_atomic()`。
   - `append_event()`、`add_card()`、`run_promote()` 均改为加锁写入，追加前校验文件末尾字节（若非空且不以 `\n` 结尾则先补 `\n`，防止拼接断行），写入后 `flush + os.fsync`。

2. **$O(1)$ 单调事件发号（`scripts/dol.py`）**：
   - 放宽 `EVENT_ID_RE = re.compile(r"^ev[0-9]{6,}$")`（6 位及以上，向后兼容现有 `ev000001` 且支持百万级）。
   - 在 `docops_lock(docops_dir(root) / ".ev.lock")` 保护内实现 `next_event_id(root: Path) -> str`：
     - 维护 `.docops/.ev_seq`（纯整数文本，原子写更新）；
     - 首次启动或 `.ev_seq` 缺失/小于文件尾部 ID 时，通过**逆向 seek 读取 `ev.jsonl` 最后 64 KB**（找不到有效行时才回退扫描）提取最大数值 `max_num`，保证发号 `max(seq, max_num) + 1` 严格单调递增；
     - **严禁再在 `append_event()` 中调用 `read_jsonl(event_path(root))` 全量解析**。

3. **修复 `dol prom` 写入非法 `st` 与补齐 `note` 事件（`scripts/dol.py`、`schemas/ev.schema.json`）**：
   - `scripts/dol.py:42`：`EVENT_TYPES` 增加 `"note"`。
   - `scripts/dol.py:1263`：`run_promote()` 改为：
     ```python
     event = append_event("prom", root, card=card_id, card_st=to_status)
     ```
   - `scripts/dol.py:1034-1046`（`validate_workspace()`）：
     - 校验 `card_st` 若存在必须在 `{"acc", "ret"}`；
     - 补充对 `ev.jsonl` / `k.jsonl` 原始字节中 `\x00`（NUL 字节）的显式检测与定位报错；
     - 新增 `dol note --msg "..." [--owner ...] [--ws ...] [--ref evNNNNNN]` CLI 子命令，用于向语义日志追加合法的纠正/说明事件。
   - `schemas/ev.schema.json`：更新 `id.pattern` 为 `^ev[0-9]{6,}$`，`ty.enum` 加入 `"note"`，补充可选属性 `card_st`、`ws`、`ver`、`owner`、`summary`、`evidence`、`legacy_id`。

4. **切断 `PostToolUse` 对 `ev.jsonl` 的写入并修复签名解析（`hooks/post_tool_use.py`、`hooks/hook_common.py`）**：
   - `hooks/post_tool_use.py`：
     - 读取 `projection.yaml` 中 `telemetry.tool_trace`（默认 `False`）。若为 `False`，直接返回 `0`（不触碰磁盘、不加载 `ev.jsonl`）。
     - 若为 `True`，追加到独立文件 `.docops/tool_trace.jsonl`（带 `.tool_trace.lock` 锁，超过 `telemetry.tool_trace_max_lines` 默认 `2000` 行时原子截断保留最新 50% 行）。
   - `hooks/hook_common.py:115-125`（`_executable_name()`）：
     - 循环跳过前导的 POSIX 环境变量赋值 token（`re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tok)`）以及 `env` / `sudo` / `&` / `call`，使 `PYTHONNOUSERSITE=1 python script.py` 正确提取为 `Bash:python`。
   - `scripts/dol.py:2319-2324`（`dol ev add`）：保留 CLI 兼容，但支持 `--target trace|ev`（当 `--ty cmd` 时默认路由至 `tool_trace.jsonl`，除非显式 `--target ev`）。

---

### Phase 2（P0）：止血 `SessionStart` 9,470 Token 爆炸与 `k.jsonl` 生命周期治理

**涉及文件**：
- `scripts/dol.py`
- `hooks/session_start.py`
- `schemas/k.schema.json`
- `skills/kb/SKILL.md`、`skills/prom/SKILL.md`
- `tests/test_dol.py`、`tests/test_hooks.py`

#### 具体改动规格

1. **重构 `render_session_context()`（`scripts/dol.py:616-660`）**：
   - 新增参数 `max_tokens: int | None = None`、`workstream: str | None = None`、`include_cand: bool = False`。
   - 默认从 `projection.yaml` 读取 `retention.session_context_max_tokens`（默认 `1500`）。
   - 内容装配与预算分配策略（严格保底总估算 token `<= max_tokens`）：
     1. **`DOCOPS STATE`**：渲染 `s.md` 非空字段；其中 `next` 与 `blk` 在注入时按单字段上限截断（默认各 `<= 320` 字符，超长附 `...(see .docops/s.md)`）。若存在活跃 workstream（`.docops/workstreams/*.json`），追加紧凑的一行工作流索引（如 `WS: mmcm(v5094,active) pll(v5096,active)`）。
     2. **`DOCOPS RULES`**：保留阻塞规则（`sev=b`）完整输出；非阻塞规则可折叠或受预算裁剪。
     3. **`DOCOPS KB (ACC)`**：**默认仅注入 `st == "acc"` 的最新有效卡片**（按最新优先填充，直至剩余 token 预算耗尽）。
     4. **`DOCOPS KB SUMMARY`**：末尾输出一行统计摘要，例如：`acc_shown=19 acc_total=19 cand_omitted=750 (run 'dol kb list --st cand')`。不再把大段未晋升 `cand` 倾倒进会话启动上下文！

2. **加固 `k.jsonl` 写入约束与 ID 正则（`scripts/dol.py`、`schemas/k.schema.json`）**：
   - `CARD_ID_RE = re.compile(r"^[RCLXDESPAQ][0-9]{3,}$")`（支持 3 位及以上，消除满 `999` 崩溃风险）。
   - `add_card()` 增强：
     - 支持参数 `ws: str | None = None`、`src: str | None = None`、`max_value_len: int = 280`、`allow_long: bool = False`；
     - 默认拒绝 `len(value) > 280` 的写入，返回明确指引：`knowledge card value exceeds 280 chars; put detailed logs in docs/experiments/ and keep only reusable takeaway in k.jsonl`（保留 `--force-long` 仅作应急逃生阀）；
     - 写入 `ts: now_iso()` 便于后续按年龄清理；
     - 若存在相同 `(ty, k)` 且最新状态不为 `ret`、且 `v` 相同，幂等返回已有卡片 ID 而不重复追加。
   - `default_projection_yaml()` 与 `ensure_agents()` 中的 `read_order`：将 `.docops/k.jsonl:last20` 更新为 `.docops/k.jsonl:acc`（同时提示优先使用 `dol brief`）。

3. **补全知识卡治理 CLI（`scripts/dol.py`）**：
   - `run_promote(card_id, to_status, root, reason=None)`：
     - 允许 `cand -> acc`、`cand -> ret`，并**新增允许 `acc -> ret`**（当 `--to ret` 时记录可选 `--reason`，方便淘汰过时规则）；仅禁止对已经处于目标状态的卡片做无意义重复写入。
   - 新增 `dol kb list [--st cand|acc|ret|all] [--ty L|C|R|...] [--ws <ws>] [--limit 20]`：只读查看去重后的最新卡片视图。
   - 新增 `dol kb prune --older-than-days <N> [--st cand] [--dry-run | --apply] [--reason "..."]`：
     - 根据卡片 `ts`（若老卡片缺失 `ts`，可从 `ev.jsonl` 中对应 `ty=="kb"` 且 `card==id` 的事件补查时间戳，仍缺失则按位置/显式 `--include-undated` 控制），批量以 append-only 方式追加 `st="ret"` 行退役僵尸 `cand` 卡片，并在 `ev.jsonl` 记一条汇总 `prom`（`action="prune"`, `count=N`）事件。

---

### Phase 3（P1）：统一单一真相源、支持多工作流并行与消除文档漂移

**涉及文件**：
- `scripts/dol.py`
- `schemas/s.schema.json`
- `templates/s.md`、`templates/handoff.md`
- `hooks/stop.py`
- `tests/test_dol.py`、`tests/test_hooks.py`

#### 具体改动规格

1. **保护全局 `health` 不被局部 `va pass` 静默翻绿（`scripts/dol.py`、`schemas/s.schema.json`）**：
   - `s.md` 新增可选字段 `health_lock`（如 `red:production-nas-quarantined` 或空字符串），加入 `STATE_ORDER`。
   - 新增命令 `dol state set [--health green|yellow|red] [--stat active|blocked|done|paused] [--blk "..."] [--next "..."] [--lock-health "red:reason" | --unlock-health]`。
   - 修改 `cmd_va_add()`（`scripts/dol.py:1117-1125`）：
     - 若 `state.get("health_lock")` 非空（或传入了 `--ws` 且与主线隔离），**禁止自动将全局 `s.md` 的 `health` 覆盖为 `green`**；返回 JSON 中附带 `"global_health_locked": true` 与当前全局 `health` 值。

2. **原生多工作流状态隔离（`.docops/workstreams/<ws>.json`）**：
   - 工作流名遵循 `^[a-z0-9][a-z0-9._-]{0,63}$`（校验防路径穿越）。
   - 每个工作流 JSON 结构：
     ```json
     {
       "ws": "vx485t",
       "stat": "active",
       "health": "green",
       "st": "s18",
       "ver": "v5126",
       "last_ch": "ev068560",
       "last_va": "ev068561",
       "blk": "",
       "next": "Hand off 485t_Sheet1_XDL_sources_review.md",
       "owner": "vx485t-thread",
       "updated": "2026-11-25T02:01:39Z"
     }
     ```
   - 新增命令组 `dol ws`：
     - `dol ws set <ws> [--stat ...] [--health ...] [--st sNN] [--ver vNNNN] [--blk ...] [--next ...] [--owner ...]`
     - `dol ws list [--stat active|blocked|done|paused]`
     - `dol ws show <ws>`
     - `dol ws close <ws> [--note "..."]`
   - `dol ch add` / `dol va add` 支持 `--ws <ws>`：更新 `.docops/workstreams/<ws>.json` 的 `last_ch` / `last_va` / `health` / `updated`，不再污染其他并行线程或覆写全局 `next`。

3. **消除 `s.md` / `handoff.md` / `docs/current/` 漂移**：
   - `cmd_hf_upd()`（`scripts/dol.py:1128-1154`）改进：
     - 渲染 `handoff.md` 时自动汇总所有 `stat == "active"` 的 `workstreams/*.json` 表格，严格从 `s.md` + `workstreams/*.json` 派生 `health` / `blk` / `next`；
     - 支持 `--sync-current` 标志（或 `projection.yaml` 中 `retention.sync_current_on_hf: true`），同步刷新受管的 `docs/current/status.md` 与 `docs/current/next_steps.md`（若文件已含 `<!-- docops-managed-current:v1 -->` 标记则安全原位更新，否则保持只读或先做快照归档）。

4. **扩展 `compact` 与 `R008` 覆盖整个 `docs/current/` 目录（`scripts/dol.py:513-541, 662-679`）**：
   - `projection.yaml` 新增配置键（均带向后兼容默认值）：
     - `retention.current_max_files: 8`（设为 `0` 可关闭计数检查）
     - `retention.current_other_max_lines: 120`
   - `compact_budget_issues()` 除检查 `status.md` 与 `next_steps.md` 外，扫描 `layers.current.path` 下的全部 `*.md` 文件：
     - 超过 `current_max_files` 时报告 `docs.current.file_count` 告警（列出按行数降序的目录文件）；
     - 非 `status.md`/`next_steps.md` 的文件若超过 `current_other_max_lines`，报告 `docs.current.other_budget` 告警（建议移入 `docs/topics/`、`docs/experiments/` 或 `docs/archive/`；`compact --apply` **不自动改写**这些非受管文件，仅对其报告）。

---

### Phase 4（P1）：升级 `lint` 为真正的健康守门员 + 完善 `versioning.py`

**涉及文件**：
- `scripts/dol.py`
- `scripts/versioning.py`
- `tests/test_dol.py`、`tests/test_versioning.py`

#### 具体改动规格

1. **修复现有 3 条失效规则（`scripts/dol.py:1335-1386`）**：
   - **R001（`ch` 需后续 `va`）**：按 `event.get("ws", "default")` 分组计算每个工作流的 `last_ch` 与 `last_good_va`，防止线程 A 的 `va` 掩盖线程 B 未验证的 `ch`。
   - **R005（`pause.days > 1` 需 `hf`）**：
     - 改为计算 `latest_semantic_event_ts`（排除 `cmd`/`hf`）与 `latest_hf_ts`（取 `ev.jsonl` 中最后一个 `hf` 与 `.docops/handoff.md` 的 `updated` 较新者）之差；
     - 若存在 `hf` 之后的语义事件且距今超过 `1` 天（或 `s.md` 更新时间晚于 `handoff.md` 超过 24 小时），立即触发 `R005`（`sev: w`）。
   - **R006 / R007**：
     - 改为仅检查最近窗口（默认最近 100 条语义事件；`R007` 仅在 `tool_trace.jsonl` 存在时扫描其最近 500 条），并且按具体 `card_key` 精确比对 `card_key not in keys`，不再因历史上存在过任意一条 `fail.*` 或 `cmd.*` 而永久失效。

2. **新增 4 条高价值确定性健康规则（`scripts/dol.py` `run_lint()`）**：
   - **R009（数据完整性快检，`sev: b`）**：
     - 检测 `ev.jsonl` / `k.jsonl` 是否含 NUL 字节、JSON 解析错误或重复事件 ID（可在单次线性扫描中完成，对 8,000 行语义日志耗时 `< 15 ms`；若检测到历史未迁移的旧重复 ID，输出精确数量并提示 `dol migrate --dry-run`）。
   - **R010（状态/交接/当前文档一致性与鲜度，`sev: w`）**：
     - 检查 `.docops/handoff.md` 若存在：其 `health` 与 `s.md` 不一致，或 `handoff.md` 的 `updated` 落后 `s.md` 超过 `retention.max_handoff_skew_hours`（默认 `24` 小时）；
     - 检查 `s.md` 若 `health_lock` 激活（如 `red:...`）或 `blk` 含阻断标记却 `health == "green"`；
     - 检查 `docs/current/status.md` 的 `Last updated:` 若存在且落后 `s.md` 超过 `retention.max_current_skew_days`（默认 `7` 天）。
   - **R011（悬挂版本检测，`sev: w`）**：
     - 若存在 `.docops/versions.json` 或 `.docops/experiment_versions.json`（只读检测，绝不自动创建），调用 `versioning.py` 列出超过 `versioning.stale_days`（默认 `7` 天）仍处于 `reserved`/`active` 状态的版本数量与列表，提示运行 `dol version stale` 并按需 `finish` / `retire`。
   - **R012（知识库与 `docs/current/` 膨胀警戒，`sev: w`）**：
     - 检查 `k.jsonl` 去重后的最新卡片：`cand` 数量 > 50 且 `cand` 占比 > 80% 时告警，提示 `dol kb prune --older-than-days 14 --dry-run`；
     - 检查 `docs/current/` 文件总数与非受管文件行数超标（联动 Phase 3 的 `compact_budget_issues()`）。
   - **兼容说明**：`c.yaml` 中未显式列出 `R009`–`R012` 的旧仓库默认以 `sev: w`（`R009` 为 `sev: b`）启用，并可通过在 `c.yaml` 中设置 `disabled: true` 显式关闭单条规则。

3. **解耦并完善 `scripts/versioning.py`**：
   - **消除硬编码宿主路径（`versioning.py:85-105, 159-163`）**：
     - 优先读取 `.docops/projection.yaml` 的 `versioning.registry`、`versioning.adapter`、`versioning.receipt_dir`；
     - 仅当上述键未配置、且 `.docops/experiment_versions.json` 已存在且 `ise14-nph/workspace/ISE/scripts/experiment_version_registry.py` 存在时，才作为 legacy 回退自动挂接（保证 `offline-bundle` 零破坏兼容，同时其他任何仓库均可自由配置自定义 adapter）。
   - **新增 `dol version stale [--days 7] [--workstream <ws>]`**：
     - 只读列出处于 `reserved`/`active` 状态且最后一次账本活动（或回退到 `receipt` 文件 mtime / 未知时间）早于 `N` 天的版本清单。
   - **新增 `dol version retire <version> --owner <owner> --reason "<why>" [--force-active]`**：
     - 允许将废弃的 `reserved` 或 `active`（需显式 `--force-active`）版本安全转为 `retired`；
     - **保留全部已有 `artifact_bindings`**（只增不删），向 `version_ledger.events` 追加 `action="retire"` 与 `reason`，并在锁内执行 `validate + atomic_write`；
     - 若存在 adapter 且 adapter 提供 `retire_version()` 则优先调用，否则安全更新 `row["status"] = "retired"` 并经过 `adapter.validate_registry()` 校验。

---

### Phase 5（P2）：降低高频使用仪式感、按需上下文打包与存量迁移工具

**涉及文件**：
- `scripts/dol.py`
- `README.md`
- `skills/*/SKILL.md`（按需更新现有 skill，如有新增 skill 遵守 `name: docops-*` 契约）
- `tests/test_dol.py`

#### 具体改动规格

1. **增强 `ch` / `va` 参数 + 原子组合命令 `dol record`**：
   - `dol ch add` 新增可选参数：`--ws <ws>`、`--ver <vNNNN>`、`--summary "..."`。
   - `dol va add` 新增可选参数：`--ws <ws>`、`--ver <vNNNN>`、`--cmd "..."`、`--evidence <path>`、`--summary "..."`。
   - 新增 `dol record --stage sNN --slug <slug> --result pass|fail|mix|def [--ws <ws>] [--ver <vNNNN>] [--cmd "..."] [--summary "..."] [--evidence <path>]`：
     - 在单次事务锁内原子写入 `ch` + `va` 两条语义事件、更新 `s.md` / `workstreams/<ws>.json`，并在输出 JSON 中直接附带软 lint 状态，将日常 3~4 次 CLI 调用压缩为 **1 次调用**。

2. **新增按需上下文打包器 `dol brief`**：
   - `dol brief [--ws <ws>] [--max-tokens 1500] [--json]`：
     - 复用 Phase 2 的硬预算引擎，输出：全局状态 + 目标 workstream 详情 + 该 workstream 当前活跃版本（调用 `versioning.py` 只读） + 关键阻塞规则 + 匹配的 `acc` 知识卡 + 建议按需打开的文档指针。
     - 让智能体在任意宿主（包括不触发 `SessionStart` hook 的环境）都能通过 1 条命令获得 `< 1,500 tokens` 的精准启动包。

3. **新增无损存量迁移工具 `dol migrate --dry-run | --apply`**：
   - 面向已有大量历史数据的仓库提供幂等、可审计、可回滚的清理能力：
     - `--dry-run`（默认）：只读分析并输出 JSON 报告（可归档 `cmd` 条数与字节缩减量、待修复的 `prom.st` 条数、历史重复事件 ID 数量、超期 `cand` 卡片数量、迁移前后预估 `validate` 错误数）。
     - `--apply`：
       1. 在锁内先将原始 `.docops/ev.jsonl`、`.docops/k.jsonl` 完整备份至 `.docops/archive/migrations/<YYYYMMDDTHHMMSSZ>/`，写入含原文件 SHA-256 的 `manifest.json`；
       2. 将 `ev.jsonl` 中所有 `ty == "cmd"` 抽离归档至 `.docops/archive/migrations/<ts>/cmd_events.jsonl`；
       3. 对保留的语义事件修复 `ty == "prom"` 的 `st -> card_st`，并对历史重复 ID 顺序重分配唯一 `evNNNNNN`（原冲突 ID 保留在 `legacy_id` 字段），同步更新 `.docops/.ev_seq` 与 `s.md` 中的 `last_ch` / `last_va` 指针；
       4. 可选参数 `--prune-cand-days <N>`：在显式传入时追加退役行清理超期 `cand` 卡片（默认不改写 `k.jsonl`，安全第一）；
       5. 迁移结束后自动运行 `validate_workspace()`，仅当 `ok == True` 时原子替换目标文件，否则保留原文件不落盘。

---

## 4. 验证与回归测试计划

### 4.1 自动化测试命令（本仓库）

```bash
python -m unittest discover -s tests -v && python -m compileall -q scripts hooks
```

### 4.2 必须新增的测试用例矩阵

| 测试文件 | 新增用例 | 核心断言 |
|---|---|---|
| `tests/test_dol.py` | `test_concurrent_append_event_and_state_integrity` | 16 并发子进程各写 20 次（320 次并发）：**0 重复 ID、0 NUL 字节、0 JSON 损坏**，`validate_workspace()["ok"] is True` |
| `tests/test_dol.py` | `test_append_event_is_o1_on_large_log` | 预置 70,000 行 `ev.jsonl`，单次 `append_event` 耗时 `< 50 ms` 且不触发全量反序列化 |
| `tests/test_dol.py` | `test_promote_event_passes_validate_and_supports_acc_to_ret` | `dol prom` 写入 `card_st` 后 `validate` 通过；支持 `acc -> ret` 与 `L1000` 4 位 ID |
| `tests/test_dol.py` | `test_kb_length_cap_dedup_and_prune` | 拒绝 > 280 字符的 `v`；同 `(ty, k, v)` 幂等；`kb prune --dry-run/--apply` 正确退役超期 `cand` |
| `tests/test_dol.py` | `test_health_lock_and_workstream_isolation` | `health_lock` 激活时，局部 `va pass --ws sub` 不覆写全局 `health: red`；`R001` 按 `ws` 独立校验 |
| `tests/test_dol.py` | `test_lint_rules_r005_and_r009_to_r012` | 精准检出：旧 `hf` 过期、`s.md`/`handoff.md` 冲突、NUL/重复 ID、悬挂 `active` 版本、`docs/current/` 文件数超限与 `cand` 占比超限 |
| `tests/test_dol.py` | `test_record_brief_and_migrate_roundtrip` | `dol record` 原子落盘 `ch+va`；`dol brief --max-tokens 1500` 严守预算；`dol migrate --apply` 备份 SHA-256 且迁移后 `validate` 归零 |
| `tests/test_hooks.py` | `test_post_tool_use_default_noop_and_optin_trace_rotation` | 默认不写 `ev.jsonl`；开启 `telemetry.tool_trace: true` 后写 `tool_trace.jsonl` 并轮转；`PYTHONNOUSERSITE=1 python a.py` -> `Bash:python` |
| `tests/test_hooks.py` | `test_session_start_enforces_token_budget_and_omits_cand` | 注入 200 条 1,200 字符 `cand` + 10 条 `acc`：`SessionStart` 仅输出 `acc` 且 `estimated_tokens <= 1500` |
| `tests/test_versioning.py` | `test_version_stale_retire_and_configurable_adapter` | `version stale` 准确识别超期版本；`version retire --force-active` 保留绑定并记 ledger；自定义 `projection.yaml` adapter 无需硬编码路径 |
| `tests/test_windows_compat.py` | `test_atomic_write_and_lock_semantics` | 验证 `docops_lock` 超时不抢锁、跨平台 `write_file_atomic` 正常替换 |
| `tests/test_plugin_contract.py` | 现有全部契约测试 | 双 manifest、skills 前缀、hooks 列表与 Windows 启动器全绿 |

---

## 附录 A：`offline-bundle` 存量数据只读沙箱回放与迁移验收清单

> **注意**：在 `codex-docops-logic` 改造验证阶段，**严禁直接修改 `/home/lee/offline-bundle/.docops/` 生产目录**。请先复制只读沙箱副本回放验证；待插件升级上线后，再由 `offline-bundle` 仓库按相同步骤执行正式迁移。

### A.1 沙箱回放命令

```bash
rm -rf /tmp/docops-replay-test && mkdir -p /tmp/docops-replay-test/.docops
cp -a /home/lee/offline-bundle/.docops/. /tmp/docops-replay-test/.docops/
mkdir -p /tmp/docops-replay-test/ise14-nph/workspace/ISE/docs/current
cp -a /home/lee/offline-bundle/ise14-nph/workspace/ISE/docs/current/. \
      /tmp/docops-replay-test/ise14-nph/workspace/ISE/docs/current/

cd /tmp/docops-replay-test
python /home/lee/Codes/codex-docops-logic/scripts/dol.py brief --max-tokens 1500
python /home/lee/Codes/codex-docops-logic/scripts/dol.py lint --soft
python /home/lee/Codes/codex-docops-logic/scripts/dol.py migrate --dry-run
python /home/lee/Codes/codex-docops-logic/scripts/dol.py migrate --apply
python /home/lee/Codes/codex-docops-logic/scripts/dol.py validate
```

### A.2 量化验收门槛（Before vs After）

| 验收项 | 改造前实测（`offline-bundle`） | 改造后验收标准（沙箱回放） |
|---|---|---|
| `SessionStart` 注入体积 | 27,890 chars / **9,470 tokens** | **<= 1,500 tokens**（降幅 >= 84%） |
| 单次工具调用写入 `ev.jsonl` | +1 条 `cmd` + 全量解析 7.92 MB | **0 写入**（默认）；语义事件追加 `< 50 ms` |
| `migrate --apply` 后 `ev.jsonl` | 7.92 MB / 68,561 行（87.3% 噪音） | **~1.0 MB / ~8,735 行**（原始 59,826 条 `cmd` 完整归档且有 SHA-256 清单） |
| `dol validate` 错误数 | **300 个错误**（295 重复 ID + 4 `prom.st` + 1 `note`） | **0 个错误** |
| `dol lint --soft`（迁移前沙箱） | 误报 `ok: true`（漏报全部异常） | 准确检出：`R009`（完整性）、`R010`（`s.md`/`handoff.md` 健康与鲜度冲突）、`R011`（19 个超期 `active` 版本）、`R012`（750 条 `cand` 占比 97.3% 与 `docs/current/` 17 文件超限） |
| 16 进程并发压测 | 历史出现 295 重复 ID + 297 NUL 字节 | **0 重复 ID、0 字节损坏** |

### A.3 宿主仓库后续人工裁决项（仅在正式迁移 `offline-bundle` 时执行）

1. 运行 `dol version stale --days 7` 审阅当前 19 个悬挂 `active` 版本（其中正在活跃推进的如 `v5094` / `v5096` 保持 `active`，其余确认废弃的历史版本通过 `dol version retire <vNNNN> --owner ... --reason ... --force-active` 闭环）。
2. 运行 `dol kb prune --older-than-days 14 --dry-run` 审阅 750 条历史 `cand` 卡片，将确有价值的晋升为 `acc`，其余批量 `ret`。
3. 为全局隔离状态设置 `dol state set --lock-health "red:canonical-production-nas-quarantined"`，并拆分各活跃线程到 `workstreams/<ws>.json`，再运行 `dol hf upd --sync-current` 统一 `s.md`、`handoff.md` 与 `docs/current/status.md`。
