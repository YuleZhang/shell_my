# Codex account pool

A single-process, loopback-only HTTP Responses gateway for Codex CLI. The
client keeps a fixed local credential; the gateway owns upstream credentials,
session affinity, quota snapshots, and a private SQLite usage ledger.

## 中文使用流程

首次使用需要先安装模块、完成私有接入，再启动网关。安装公共模块不会自动导入现有账号，也不会自动生成真实额度查询适配器。

1. 在 `shell_my` 仓库根目录安装：

   ```sh
   python3 -m pip install --user ./codex_pool
   codex-pool --help
   ```

2. 在仓库外准备私有配置。默认配置目录为 `~/.config/codex-pool/`；设置了 `XDG_CONFIG_HOME` 时使用该目录下的 `codex-pool/`。
   - `config.json`：真实 API 地址、默认模型、币种、账号别名和优先级、额度查询适配器命令。完整字段示例见下文。
   - `credentials.json`：账号别名到真实凭据的映射；应从现有凭据文件在本机导入，不把 Key 粘贴到对话、命令行参数或仓库。
   - 私有额度查询适配器：按下文 stdin/stdout 契约查询实际计费池，返回余额和真实周期标识。示例中的适配器路径不是已提供的可执行程序。
   - 两个 JSON 文件权限为 `0600`。明确指定哪些账号是 `low`，不要猜测名单。实际耗尽错误码也需要验证后配置，否则不会按任意 429 自动换账号。

3. 完成私有接入后，一次性生成原生 Codex profile，再在终端 A 启动网关：

   ```sh
   codex-pool profile
   TZ=Asia/Shanghai codex-pool serve
   ```

   `profile` 为 Codex 0.178.0+ 创建 `$CODEX_HOME/pool.config.toml`（默认 `~/.codex/pool.config.toml`），写入本地网关地址、默认模型、`medium` reasoning effort 及本地访问令牌，权限为 `0600`，不修改 `config.toml`。已有不同内容的 profile 不会被覆盖。生成 profile 不查询额度。

   `serve` 首次启动会执行一次全账户额度查询，之后每天 00:00 刷新，并在周一 08:00 再刷新一次；上述时区使这两个时间按北京时间执行。进程需要持续运行；`Ctrl+C` 停止网关，但保留 SQLite 绑定和账本。再次启动会沿用状态。

4. 在终端 B 查看状态，等首次刷新结束，再从项目目录启动 Codex：

   ```sh
   codex-pool status
   cd /path/to/your/project
   codex -p pool
   ```

   正常情况下 `refresh_in_progress` 为 `false`，至少一个普通账号有已知正余额，且 `quota_error` 为 `0`。`status` 本身不会触发查询。日常沿用原生 `codex`，通过 `-p pool` 选择本地网关；模型、权限及其它参数按 Codex 原有方式使用。

   手动立即刷新一次全账户 usage：

   ```sh
   codex-pool refresh
   codex-pool status
   ```

   `refresh` 要求网关正在运行，提交后台刷新后立即返回；已有刷新进行时沿用该轮，不另起查询。它复用定时刷新的失败重试和重启恢复机制，不改变定时刷新时间或会话绑定。命令成功表示请求已接受，查询是否成功以 `status` 为准。`codex-pool refresh --json` 返回 `{"started": true}`（新一轮）或 `{"started": false}`（已有一轮进行中）。

5. 恢复会话或让多个新会话共享账号：

   ```sh
   codex -p pool resume --last
   codex -p pool resume SESSION_ID
   codex -p pool -c 'model_providers.codex_pool.http_headers.X-Codex-Pool-Group="task-a"'
   ```

   原生子会话和 fork 的关系自动识别，无需额外参数。手动关联不同新会话时使用相同的 `X-Codex-Pool-Group`，恢复时可省略该覆盖项。不要把所有任务都放进同一个 group，否则会减少跨账号均衡分配的机会。

6. 查看用量、预算与真实额度记录：

   ```sh
   codex-pool status
   codex-pool status --json
   codex-pool report
   codex-pool report --period month
   codex-pool report --period all --json
   codex-pool report --month 2026-01
   codex-pool report --month 2026-01 --json
   ```

   `status` 默认按普通/备用账号分组显示剩余额度进度条、剩余/总额、绑定会话数及刷新结果；`--json` 保留机器可读输出。进度条显示额度快照，查询失败时保留的旧值标为 `STALE`，未知额度不会显示为零。状态会显示最近尝试时间、快照时间、失败类型和下次刷新时间；仍有额度查询错误时汇总不会显示 `COMPLETE`。月度真实消费缺少结算证据时显示待结算，不按完整总额呈现。

   `report` 默认汇总本周全池成功请求的 Token 实况、费用估算与预测。异常与进行中请求单独计数，原始账本保留所有请求。本期估算按各模型的可定价用量计算，余额校准样本用于推算单价，不重复加到本期费用中；`--period month` 选择本月，`--period all` 选择全部记录。Token 使用 K/M/B 缩写，未知金额显示 `—`，部分费用标记 `*`，不代表免费；`--json` 保留完整数值、请求覆盖率、按日期/账号/模型的账本和校准明细。

   普通报告的“余额校准与真实消费”模块汇总近 30 天校准样本与当前自然月的全账户真实消费，只显示月度合计、覆盖率和状态，不逐账户展开。校准样本消费增量用于单价校准，与全账户月度累计消费分别展示，不相加；月度消费包含网关外消费，不按请求估算。`--month YYYY-MM` 只返回该月真实额度数据，不包含 Token 预算或预测；它与 `--period` 互斥，月份必须严格为有效的四位年份和两位月份。覆盖缺失、快照过期或尚未结算时只显示已观察部分合计，当前月未最终结算和历史月待结算会明确区分；没有上游最终结算证据就保持待结算，未知金额不会变成 0。月度不会因本地时间跨月而静默清零，真实周期以上游快照为准。池中后续的账号切换不需要重新启动 CLI。

### 沿用已有 profile 和历史会话

Codex 0.178.0 禁止在 resume 时更换历史会话的 provider ID。已有直连会话不能直接通过使用 `codex_pool` provider 的 `pool` profile 恢复。可以保留原 profile 名称及 `model_provider`，在该 profile 内覆盖原 provider 的 `base_url` 为本地网关地址，同时替换成本地访问令牌，并使用 `wire_api = "responses"`、`requires_openai_auth = false`、`supports_websockets = false`、`request_max_retries = 0`、`stream_max_retries = 0`。这些私有字段可从生成的 pool profile 复制，provider 表名改为原 ID；不要将真实令牌写入命令行或仓库。

这样仍使用 `codex -p <原profile> resume <会话ID>`，后续请求会统一通过网关记账，不需要修改历史会话文件。接入前明确旧会话应绑定哪个账号，导入绑定时保留 parent/fork 的会话族关系和已有绑定。已有的 `codex_pool` 会话继续使用 pool profile；历史直连消耗不会自动补入账本。配置更改需要重新启动相应客户端才能生效。

账号绑定不导入历史会话的累计 token 或费用。每条账本记录只使用经过网关的新请求及其响应 usage；恢复后若新请求重新发送历史上下文，上游本次计入的输入和缓存读取 token 属于该次请求的开销，不能只按新输入的文字长度记账。

常见阻塞：找不到命令时检查安装环境及 `~/.local/bin` 是否在 `PATH`；配置文件错误时检查私有文件路径和权限；无法连接本地网关时先确认终端 A 的进程仍在；`quota_error=1` 时检查私有额度适配器，不通过反复重启触发全量查询。

若整个 Home 目录也是 Git 仓库，默认路径同样会触发 `Keep private configuration and state outside Git checkouts`。将配置目录、状态目录和 profile 文件实际存放到仓库外，再用软链接连接默认路径；检查按解析后的真实路径执行。

将私有 `config.json` 中对应账号设为 `"priority": "low"` 即可最后使用，恢复普通优先级用 `"normal"`。配置在网关启动时读取，修改后需等运行中的请求结束再重启网关。优先级影响新分配，不强制迁移已有正余额会话；只有所有普通账号均已确认耗尽，才会启用低优先级账号。

## Routing contract

- Balance **new session families** across normal-priority accounts, preferring
  fewer recent bindings, then lower quota utilization and observed consumption. Existing sessions are
  sticky. The twelve-hour window counts recent active bindings for new-family
  balancing; it is **not a rotation timer**. Positive-balance sessions do not
  rotate, even after twelve hours. Confirmed exhaustion permits an immediate switch.
- Resume uses the original session binding, persisted across gateway restarts.
  Explicit groups and parent session IDs let related sessions share an account.
  Never infer relatedness from the working directory.
- Quota exhaustion permits an automatic early switch. HTTP 402 or a configured,
  verified upstream zero-balance error marks an account exhausted. A generic
  429, transport failure, authentication failure, or quota-query failure cannot.
  Confirmed exhaustion stays sticky within the billing period, even if a delayed
  quota snapshot reports a positive balance. Only a new period clears it. The
  status view preserves both the reported balance and the exhaustion flag.
- Low-priority accounts are eligible for new bindings only when **all normal
  accounts are known exhausted**. Unknown balances do not unlock reserves.
  Replenishment does not evict existing positive-balance bindings.
- Refresh all configured accounts daily at 00:00 and again at Monday 08:00 in
  the gateway process's local timezone, or on first startup/use after a deadline. Initial setup
  requires one full snapshot. Within a sweep, only failed accounts retry, with
  two seconds between attempts, up to twenty retries after the initial query.
  Successful accounts are not queried again. Persisted per-account attempts and
  completion flags let a restart resume the same sweep without resetting the cap.
  After the cap, failed accounts remain visibly unknown/stale until the next
  scheduled sweep or outgoing-account update; successful accounts remain usable.
  Status and report only read cached data and never initiate retries.
- `codex-pool refresh` submits an authenticated, empty `POST /pool/refresh` to
  start a fresh all-account sweep in the background, including after retry
  exhaustion. Concurrent refresh requests reuse the active sweep. HTTP 202
  returns `{"started": true}` for a new sweep or `{"started": false}` for an
  existing one. Check `codex-pool status` for completion and account failures;
  acceptance does not mean every quota query succeeded. Scheduled deadlines
  and existing session bindings are preserved.
- Otherwise query **only the outgoing account** when attempting to replace an
  exhausted binding, including after an HTTP 402.
  Select the destination from cached data. Status, ordinary resume,
  successful model calls, and new positive-balance bindings do not query quota individually.
- A healthy session may remain on an account indefinitely. Exact equal spending
  is incompatible with this affinity requirement; balancing is best effort when
  assigning new families, not per-request round robin.

## Boundaries and accounting

Only `/v1/responses`, `/v1/responses/compact`, and local model discovery are
supported. SSE bytes and tool-call content pass through. Upstream redirects are
not followed. Server-side `previous_response_id` requests are rejected because
they can depend on the original credential. The native profile requests HTTP Responses
with websocket support disabled.

HTTP 402 marks the account exhausted and triggers a switch regardless of the
response body or configured `zero_balance_codes`. The outgoing account's quota
is refreshed for accounting; a delayed positive balance or failed query does
not prevent switching. Configured quota error codes also identify exhaustion
on other HTTP statuses, except StepGo code `40005`, which requires HTTP 402.
The report counts rejected attempts and
session-family binding switches separately: several families leaving one
exhausted account can produce several switches without new rejected requests.
It shows the latest ten switches and failure
categories. JSON includes all switches in the selected period under `switches`
and counts under `budget.failure_reasons`. Historical HTTP rejections keep
their original classifications.

An upstream rejection confirmed as quota exhaustion allows retrying another
eligible account selected from cached balances before any response is sent downstream.
Each account is attempted at most once per request. If no eligible untried
account remains, the gateway returns HTTP 503 `pool_unavailable_check_status`.
A partially streamed or
ambiguously timed-out request is never replayed by the gateway. Credential
rotation cannot recover an interrupted response. Account-bound encrypted
reasoning or other provider-specific references require upstream compatibility
validation; the gateway does not rewrite them or silently drop context.

Each request records account alias, requested and returned model, session family,
timestamps, endpoint, outcome, input/cached-input/cache-write/output/reasoning
token counts, currency, and cost.
Cached input is a subset of input; reasoning is a subset of output. They are not
added twice. Missing usage is unknown, not a measured zero.

There are three separate cost records:

1. **Request actual cost**: recorded only when a verified response field supplies
   the charge in the configured currency. Standard Responses usage does not
   guarantee a monetary charge field. Configure `actual_cost_field` relative to
   the response object only after verifying the provider's meaning and units.
2. **Estimated cost**: optional model prices per million tokens. Kept separate
   from actual charges and never used as proof of a zero balance. Cache-write
   requests retain unknown estimates until their provider-specific pricing is
   supported; their token counts and supplied actual charges are still recorded.
3. **Account reconciliations**: signed same-period cumulative-used deltas between quota
   snapshots. These are account-level actual deltas, possibly including other
   tools' usage or billing corrections. They cannot be truthfully split among models without a per-request
   billing source. Do not add these deltas to request charges.

`report` groups requests by local day, account, and model, with unknown-cost
counts and account-level reconciliations separately. SQLite retains individual
requests and snapshots for later budget analysis. It stores no prompts, tool
arguments, response text, API keys, or upstream addresses.

### Balance calibration and budget reports

Set `"calibration_exclusive": true` in private configuration only when account
spending goes exclusively through this gateway. Calibration reuses existing
   scheduled and outgoing-account quota updates; it introduces no periodic polling or
report-triggered queries. With this option enabled, startup backfills accounts
without samples from historical snapshots up to the first live anchor. Verify
that the historical window also had exclusive use. Direct usage can inflate
the inferred rate. Backfill does not change request charges.

Only same-period, same-budget positive deltas with usable tokens for one model
establish prices. A zero delta can reflect delayed billing. Live calibration waits
for in-flight requests and two quiet minutes except at a switch. Exhaustion and
HTTP 402/403/502 rejections are excluded from calibration. Among the remaining
requests, failures (including 503 and interruptions) or missing token details
count once each as anomalies. Only complete token breakdowns supply tokens.
Below 10% is low risk. At 10% or above the sample is high risk and still
contributes to the estimated price. The model risk uses pooled counts.

Cache hit rate is total cache reads divided by input tokens with known cache
counts. Zero input displays as unknown. The gateway records recognized reasoning
efforts on new requests. JSON includes counts by effort, and pricing remains
model-wide. Historical rows without effort are marked unknown.

The report prefers explicitly configured input/cached-input/output prices. When
those are absent, it computes a token-weighted blended rate from accepted balance
samples in the last 30 days: `sum(CNY) / sum(input + output) * 1,000,000`.
It displays the contributing sample IDs in JSON, sample/request counts, time
range, and input/cache-read/cache-write/output mix. Cache-write tokens are part
of input, never added to total tokens twice. This rate describes that observed workload;
it does not identify independent input/output/cache prices. Calibration estimates
never become per-request actual charges, and account deltas are not added to
request costs.

Model comparisons apply current configured prices or sampled blended rates to
the selected period's known token workload. Weekly and monthly forecasts assume
the same average volume per calendar day (including inactive days), using seven
days and the current month's length respectively. Observation starts at the first
successful request in the selected period; forecasts below 24 hours are provisional.
A zero-length observation has no forecast. Week reporting begins Monday 00:00 in the gateway timezone,
independently of scheduled quota refreshes. Unknown token breakdowns are
excluded with visible coverage counts. Cache-write workloads can use calibrated
blended rates; configured input/read/output tariffs alone cannot price writes.
Changing
models can change output length, cache hits, and reasoning usage, so these are
budget scenarios, not guaranteed charges. Report-time estimates revalue known
historical tokens using the current price evidence without overwriting recorded
historical charges or estimates.

### Real monthly upstream quota spend

The report's request-cost section and forecasts are estimates based on token
usage and configured or calibrated prices. They are separate from the monthly
upstream quota section, which sums actual cumulative-used observations across
all configured accounts, including usage outside this gateway. That aggregate is
not a per-request dollar estimate and must not be added to request charges.

Monthly coverage names missing, stale, and unsettled accounts. A subtotal is
never presented as a complete total while coverage or settlement is pending.
Unknown values remain unknown rather than becoming zero. The current month is
normally unfinalized; older months remain visibly pending settlement until
finalized upstream evidence exists. Local month rollover never silently resets
the ledger or fabricates settlement.

## Installation and private configuration

Requirements: Linux/macOS, Python 3.8+, standard-library SQLite and POSIX file
locking. There are **no runtime Python dependencies**. Client use needs Codex
0.178.0+ with native `<name>.config.toml` profiles; quota retrieval needs the
executable in `quota_command`, checked at runtime. Build tooling uses setuptools
and wheel.

```sh
python3 -m pip install ./codex_pool
```

Keep all runtime inputs **outside any Git checkout**. Configuration and
credentials must be owned by the current user with mode 0600. The state directory
must have mode 0700. Default locations respect `XDG_CONFIG_HOME` and
`XDG_DATA_HOME`, falling back to `~/.config/codex-pool` and
`~/.local/share/codex-pool`.

Example configuration structure (replace placeholders only in your private file):

```json
{
  "upstream_base_url": "https://api.example.invalid/v1",
  "credentials_file": "~/.config/codex-pool/credentials.json",
  "accounts": [
    {"id": "primary-a", "priority": "normal"},
    {"id": "primary-b", "priority": "normal"},
    {"id": "reserve-a", "priority": "low"}
  ],
  "quota_command": ["/absolute/path/to/private-quota-adapter"],
  "currency": "USD",
  "model": "your-model-id",
  "port": 8767
}
```

`credentials.json` maps the configured aliases to their upstream credential
strings. Populate it directly in the private directory, never in shell command
arguments or a checked-in example. `upstream_headers`, `zero_balance_codes`,
`actual_cost_field`, and `prices_per_million` are optional private configuration.
Each model price has `input`, `cached_input`, and `output` monetary rates in the
single configured currency. Do not place credentials in extra headers.

The **private quota adapter** is the provider-specific boundary. The public
module contains no provider domains, account list, billing-plan names, or key
formats. It starts the adapter without a shell, passing one JSON object on stdin
containing `account`, `api_key`, and `upstream_base_url`. The adapter must query
the intended billing pool and write this normalized JSON to stdout:

```json
{
  "total": "100.00",
  "used": "20.00",
  "remaining": "80.00",
  "period_id": "budget:2026-01",
  "billing_month": "2026-01",
  "currency": "USD"
}
```

Use decimal strings, a stable identifier for the billing period, and one
currency. The adapter has a 30-second timeout; nonzero exit or malformed output
leaves quota unknown/stale. Its stdout/stderr and exceptions are never printed.
Provider plan eligibility and actual charge attribution remain the adapter's
responsibility; a local profile name cannot force a provider's billing pool.

For real calendar-month reports, `used` must be the upstream cumulative spend
for `billing_month` (`YYYY-MM`), never a locally estimated amount. A monthly
suffix in `period_id` can identify legacy monthly snapshots. Opaque or nonmonthly
periods remain usable for routing, but their monthly attribution is unknown and
visible in status; a weekly quota must not be assigned to a calendar month.
Each observation replaces the previous cumulative amount for its account and
billing period. A reset starts a new month's record without subtracting from the
previous month. Existing observations are preserved as unfinalized.

Adapters with verified historical billing evidence may optionally return a
`history` list of records with the same monetary fields, `period_id`,
`billing_month`, `currency`, and a boolean `finalized`. Only provider-confirmed
settlement may set `finalized` to true. Daily current-period observations alone
do not establish a previous month's final bill; a midnight query can already
return the new period. The report retains the last confirmed old-period amount
and shows pending settlement rather than filling a gap with an estimate.

## Usage

```sh
codex-pool profile
codex-pool serve
codex-pool refresh
codex-pool status
codex -p pool
codex -p pool resume SESSION_ID
codex -p pool -m another-model
codex-pool report
```

Run `serve` in one persistent terminal or an existing user service manager.
Its file lock prevents two processes using the same state. Set the service's
local timezone appropriately for daily 00:00 and Monday 08:00. `profile` creates the private
`$CODEX_HOME/pool.config.toml` (default `~/.codex/pool.config.toml`) without
modifying the base `config.toml`, sessions, or permission settings. Repeating it
is idempotent when its contents match; a differing existing file is preserved
and reported. The profile is selected by native `codex -p pool`, including
`resume`, `fork`, `exec`, and normal model/permission flags.

Native child/fork lineage normally needs no additional configuration. To group
otherwise independent sessions, use a native configuration override:

```sh
codex -p pool -c 'model_providers.codex_pool.http_headers.X-Codex-Pool-Group="project-task"'
```

`X-Codex-Pool-Parent` may similarly specify a known parent thread ID. Resume a
grouped session without the override, or supply the same group. A conflicting
group is rejected, including when a child or fork has already established the
parent's family before its first request.

Native identity is read from `client_metadata.thread_id` / `thread-id`, with
`session_id` / `session-id` as fallbacks. Native parent-thread metadata and
`forked_from_thread_id` inside the JSON `x-codex-turn-metadata` field join related
sessions. Turn IDs are not mistaken for thread IDs. If a client version sends no
identity, an explicit stable group header is required. Related sessions without
verifiable lineage use the group or parent header. An existing direct-upstream
session needs a one-time resume with `codex -p pool` and receives its first
pool binding then.

Protocol references: official Codex release `rust-v0.178.0`,
[provider configuration](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/model-provider-info/src/lib.rs),
[session metadata](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/core/src/responses_metadata.rs),
and [SSE usage](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/codex-api/src/sse/responses.rs).
That release uses ordinary `/responses` with a compaction trigger for native
remote compaction; `/responses/compact` is also passed through for compatible clients.

The local gateway token is generated into a private file and copied only into
the mode-0600 native profile, using Codex's supported bearer-token field. No key
is printed or included in command arguments. The profile contains no upstream
credentials or addresses. Upstream credentials are used only for gateway and
private quota-adapter requests. HTTP access logs are disabled and errors use fixed,
non-sensitive messages. Status/report are authenticated loopback endpoints.

## Verification

```sh
cd codex_pool
python3 -m unittest discover -s tests -v
# Optional: exercise installed Codex against the same loopback fixtures, including resume.
CODEX_POOL_NATIVE_TEST=1 python3 -m unittest discover -s tests -v
```

Tests use generated credentials and synthetic balances, a controlled clock, and
loopback upstreams. They must not access live account endpoints or import private
client settings. Validate your provider's error codes, billing period fields,
streaming behavior, and cross-account context compatibility before live use.
