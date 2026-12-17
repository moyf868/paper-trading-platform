# 学生多空 baseline

两个入口各跑一轮就退出。默认 dry-run，标准输出为一份 JSON 报告，重试日志和最终错误写到标准错误。脚本不切换账户提交权限，不安装定时任务，也不等待下一轮。

| 入口 | 固定账户 | 目标 |
| --- | --- | --- |
| `scripts/baseline_long_student1.py` | DEV001 · student1@example.test | 买入无对应永续的 Alpha 现货，保留旧仓 |
| `scripts/baseline_short_student2.py` | DEV002 · student2@example.test | 对同时有 Alpha 现货的 USDT 永续等额做空 |

## 离线复现

在项目根目录使用项目的 Python 3.12+ 环境。两个脚本依赖同目录的 `baseline_common.py` 和项目内的 `paper` 包。以下命令使用模拟输入，不读凭证、不联网。第一条同时验证默认模式。

```bash
python scripts/baseline_long_student1.py --fixture qa/baseline-fixture.json
python scripts/baseline_short_student2.py --dry-run --fixture qa/baseline-fixture.json
python -m pytest -q tests/test_baseline.py
```

样本中两个账户权益均为 110。多头保留 2343.422306 个 ALPHA_1005，按参考价和步长计算的交易量为 0。两个新币各分配 110/3。空头原名义 100，浮盈 10 后规模为 90，退池项归零，两只在池永续各分配 −45。旧样本没有 `min_notional` 字段，脚本不猜门槛。单测另用带逐币门槛的契约、模拟盘口和模拟 HTTP 验证过滤与重试。

## 读取平台

不传 `--fixture` 时用项目已有的 httpx 访问 `https://43.246.198.211`。分别从进程环境变量 `BASELINE_DEV001_KEY`、`BASELINE_DEV002_KEY` 读取平台 Bearer 密钥。也可通过 `BASELINE_CREDENTIALS` 指定只读登录文件，默认用项目根目录的 `private/server-debug-login.json`，按 `credentials` 中的学生角色、账号和邮箱选取。服务器文件名以实际部署为准。不要在命令行、crontab 或报告中填写密钥。

```bash
python scripts/baseline_long_student1.py --dry-run
python scripts/baseline_short_student2.py --dry-run
```

脚本读取 v3 的 `me`、账户 `signal-contract`、账户 `summary` 和 `data/summary`，核对身份、快照、估值时点、持仓价格和权益。无凭证或数据不一致时返回非零退出码，不回退到模拟输入。

使用真实行情时，预览和提交都会通过独立的匿名客户端逐个预检盘口。多头新买、有正数最低名义门槛的多头退出和空头调仓（含开仓、退出）请求与执行器相同的 1000 档，其余请求五档。第一遍结束后，只复查交叉、空、无效或过期的盘口。连续两次不合格的无仓标的列入 `skipped_books`，本轮权重填零，按剩余币数 N 重新等权。下次运行重新检查。网络故障或限频会中止本轮。离线样本和模拟行情不访问币安。

已有仓位即使目标为零也需要有效盘口。若其盘口持续异常，`blockers` 会列出 `held_book_unavailable`，脚本不提交。执行器会独立采样 1000 档盘口。批量采样时若交叉盘口在有限重试后仍未恢复，本次任务失败并保留拒绝证据，服务继续运行。

输出的 `signal.targets` 覆盖契约全部产品。序号为 `last_sequence + 1`，预览不占用序号。只有显式指定 `--live`、未使用离线输入、`blockers` 为空且复查账户未变时，才会向 `POST /api/v3/signals` 提交一次模拟交易信号。它可能改变平台持仓，接收回执不保证成交。未到 `next_allowed_at`、提交关闭或持仓不可交易时只展示阻断原因。脚本不重发信号。

### 等待当小时行情

[数据中心](../paper/data_center.py) 按标的显示已入库的最新小时。[采集器](../paper/live_collector.py) 遍历市场和产品、准备研究快照后才发布，遇到 `DATABASE_BUSY` 后重试还会推迟发布。整点后，持仓报价可能已更新，而契约仍指向上一小时尚在 75 分钟有效期内的快照。判断发布时间应看契约的 `snapshot_published_at`，实时 `data/summary.published_at` 记录的是采集任务的更新时间。

两个入口读取平台时都以 `data/summary.server_time` 判断当前整点。以下情况等 **60 秒** 后重新读取 `signal-contract`、账户 `summary` 和 `data/summary`，含第一次共 **5 次**，最多等待 4 次。

- 契约返回 HTTP 503 且错误码为 `RESEARCH_NOT_READY`，或行情明确标记 `research_ready=false`，或契约截止小时仍在上一小时。
- 契约返回 HTTP 503，错误码为 `LIVE_INPUTS_NOT_READY`，且 `blockers` 列表包含 `RESEARCH_SNAPSHOT_MISSING_OR_STALE`。此时按 `RESEARCH_NOT_READY` 重试。若仅有 `NO_PRODUCT_WITH_VERIFIED_INPUTS`，立即失败。
- 非零持仓缺报价、报价的 `last_cutoff_ms` 与契约不一致，或账户明确列出该持仓缺少估值。

重试日志包含次数、原因和等待秒数，恢复或耗尽时记录最终 `data_cutoff_at` 和 `snapshot_published_at`（UTC，未取得契约时为 null）。前四次仅记录等待，第五次仍失败才输出 `error` 并退出。身份、序号、权益校验和无关 HTTP 错误立即失败。提交前的账户复查和 POST 均在重试范围之外。`--fixture` 只检查一次，不会等待。

## 币池和权重

- 契约已按 [market.py](../paper/market.py) 筛选 USDT 交易对。Alpha 行是 `BINANCE_ALPHA:…:SPOT`，永续行是 `BINANCE_UM:…:PERP`。按 [alpha_fees.py](../paper/alpha_fees.py) 的 `alpha_identity` 核对 Alpha ID、链和地址，用 `cex_asset` 或唯一的 `symbol` 匹配非指数永续的 `base_asset`。公共规则提供抵押身份，缺少逐币的官方永续对照表。仅靠币名的匹配列在 `mapping.symbol_only`，身份缺失、重名、疑似倍率合约列在 `mapping.unresolved`，不据此新开仓。
- `zero_only` 代表该行只能填零，仍然算已上市。例如永续暂不可交易也能让对应现货退出多头池。N 只统计当轮可以设置非零目标的该方向产品。已退市但仍持有的行必须填零，若持仓缺少必要价格或权益无法计算则整轮停止。
- **DEV001** 用 `summary.valuation.equity` 作为本轮 E0。新币等额买入，每币最多 `E0/N`。已持有的默认按 `数量 × 同小时现货收盘价 / E0` 恢复目标权重，向上取到 12 位小数以免同价时少一个步长。上线永续的旧仓计划退出，低于该币最低名义金额时保留。对 ALPHA_1005，仅同名时保留旧仓，明确配对时只预览退出并阻止提交。没有新买和退出时跳过提交。
- **DEV002** 用调仓前全部空头的 `Σ(|数量| × 同小时标记收盘价)` 计算 S，含本轮将退出的仓位。首次没有空头持仓时，假设以 `S = E0` 起步。退出项填零，其余按新 N 分配，每币目标名义为 `−S/N`，权重为 `−S/(N × E0)`。N 为零时不建仓。永续开仓只从现金扣手续费，平台单独检查保证金，因此不套用现货买入预算。

### 多空两端的小额调整过滤

[行情规则](../paper/market.py) 将每个交易对的 `MIN_NOTIONAL` 或 `NOTIONAL` 归一为 `signal-contract.instruments[].min_notional`，没有该规则时平台填 0。[执行器](../paper/service.py) 用盘口中间价重估权益，将 12 位小数的目标权重换算为数量，按步长向零截断目标数量，再向零截断目标与当前持仓的差额。对非零差额，按买卖方向[逐档试算](../paper/domain.py)成交名义，不含手续费。**严格小于该币门槛**才触发 `min_notional`。例如某币门槛为 5 USDT，4.95 会被过滤，5 会保留。

报告中的 `skipped_min_notional_count` 是过滤笔数，`skipped_min_notional` 按标的列出原动作、预计调整名义和门槛。空头始终输出这两项，多头在契约带有门槛字段时输出。离线无盘口时使用同小时参考价，新仓缺少参考价时用计划名义估算。

#### 空头

- 先按原规则确定 S、N 和以 E0 为分母的权重。预检将原始 `summary.state` 和全部非零持仓（含退出项）的盘口中间价传给执行器使用的 [`valuation`](../paper/domain.py)。它从 `cash` 出发，按账户持仓原顺序逐项累加 `数量 × (中间价 − 持仓均价)`。在 60 位有效数字下，从 E0 加减价差推算可能引入末位误差，使整步边界上的目标数量偏差一个步长。
- 用预检权益将原权重换算为目标数量，按执行器的两次截断规则算出差额。开仓、加空按买盘逐档试卖，减空、退出按卖盘逐档试买。达标项保留原目标，达标退出仍填零。过滤小单不改变 N，也不把金额重新分给其他币。
- 低于门槛的已有仓位改为 `hold`，权重按 `当前带符号数量 × 预检中间价 / 预检权益` 计算，向远离零的方向取到 12 位小数，避免少保一个步长。无仓标的填零，保留完整的 v3 目标列表。
- 生成信号时，用同一份预检权益和各币中间价复算最终权重对应的差额。保仓差额必须为零，达标项的方向和数量必须与过滤时一致。若出现 `hold_rounding_changes_lots` 或 `adjustment_delta_changed`，整批不提交。
- 即使门槛为 0 或缺省，也会检查截断后的差额。此时零差额不计入过滤笔数。过滤后全为保仓或零差额时，`blockers` 会列出 `no_short_adjustments` 或已有阻断原因，不发 POST，不占用序号。

[`tests/test_baseline.py`](../tests/test_baseline.py) 中的两条 `test_short_boundary_` 回归测试让预检与本地撮合使用相同盘口。反例 A 中 BLUE 保仓差额为零，OLD 退出和 RED 开仓完成。反例 B 中 BLUE 买回 0.04，名义为 6.0604 USDT，超过 5 USDT 门槛，RED 保仓。执行器会独立重新采样，盘口变化仍可能让保仓产生小额差额并导致整批取消。

#### 多头

- 新买低于门槛时目标填零。单个薄盘口在自身可买上限仍不达标时，先将其排除，避免它压低其他币的买入额。退出低于门槛时改为 `hold`，不把未卖出的仓位计入回款。
- 预检时按全部现货持仓的盘口中间价重算预计权益。如果按收盘价保持的权重会产生低于门槛的非零差额，也改用 `持仓数量 × 预检中间价 / 预检权益` 保持数量。报告中这类持仓有 `reference_source=preview_midpoint` 和 `reference_equity`。
- 即使 `min_notional` 为 0 或缺省，也按最终权重、预计权益和步长检查新买数量。截断为零时目标填零，不计入 `new_count`，也不计入低于门槛的笔数。同批可执行的新买和退出照常保留。
- 过滤后仅剩保仓或零差额时，`blockers` 会包含 `no_new_or_exiting_positions`，不发 POST。

### 多头新买预算

1. 执行器先减仓再买入。退出仓位按步长向下取整，按预检可见买盘估算回款并扣除卖出手续费。现金加预计净回款后预留 10%，剩余为含费预算 `B`，对应报告的 `new_buy_cost_budget`。有新买但可用资金为零时阻止提交。
2. 设本轮过滤小单前的新买候选数为 M（`initial_new_count`）。按每币 `min(E0/N, B/M)` 除以盘口中间价估算数量，逐档试买，以实际触及的最高卖价估算整笔成本。每个新币的成本系数为 `(1 + 费率) × 最高触及卖价 / 盘口中间价`。优先取契约的 `fee_rule.rate`，缺失时按 0.1% 预留。即使买入手续费从收到的币扣除，预算也会预留等值现金。离线无盘口时买入价格比取 1，卖出按参考价估算。
3. 先排除在自身上限仍达不到门槛的新币。其余候选的等额目标名义为 `min(E0/N, B/M, B/Σ成本系数, 可见深度上限)`，求和只含剩余候选。若试买耗尽卖盘仍不够，则以该币的可见总卖量乘中间价限制等额名义，多币不足时取最小值。目标名义除以 E0 后向下取到 12 位小数，按最终权重再检查门槛。

v3 只接收完整权重，执行时[重新用盘口中间价估值和换算数量](../docs/09-simulated-execution.md)。预检后价格变化可能导致旧仓数量漂移。盘口变薄、价格跳升或卖出回款减少仍可能超出缓冲。

## 部署和核验

保持现有北京时间多头每小时第 5 分钟、空头第 35 分钟。已启用多头过滤的环境本次一起替换 `scripts/baseline_common.py` 和 `scripts/baseline_short_student2.py`。新版空头脚本依赖共用模块传入原始账户状态并复核最终差额。多头入口和平台无需替换。文档、测试和离线样本报告可单独同步。不要上传 `private/`、`data/`、`.env`、凭据、数据库或虚拟环境。

在项目根目录先跑上述单测和离线预览，再用服务器已有的凭据配置运行两个入口的 `--dry-run`。核对账户、`dry_run=true`、`submitted=false`、持仓目标和阻断原因。两端都检查过滤明细、保留仓的 `estimated_delta_at_reference` 以及未被过滤的正常调仓。若正在等待快照，核对标准错误中的次数、最终截止和发布时间。
