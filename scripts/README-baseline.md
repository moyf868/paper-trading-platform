# 学生多空 baseline

两个入口各跑一轮就退出。默认 dry-run，只向标准输出写 JSON。脚本不切换账户提交权限，不安装定时任务，也不等待下一轮。

| 入口 | 固定账户 | 目标 |
| --- | --- | --- |
| `scripts/baseline_long_student1.py` | DEV001 · student1@example.test | 买入无对应永续的 Alpha 现货，保留旧仓 |
| `scripts/baseline_short_student2.py` | DEV002 · student2@example.test | 对同时有 Alpha 现货的 USDT 永续等额做空 |

## 离线复现

在项目根目录使用项目的 Python 3.12+ 环境。两个脚本依赖同目录的 `baseline_common.py` 和项目内的 `paper` 包。以下命令使用模拟输入，不读凭证、不联网。第一条同时验证默认模式。

```bash
python scripts/baseline_long_student1.py --fixture qa/baseline-fixture.json > qa/baseline-long-dry-run.json
python scripts/baseline_short_student2.py --dry-run --fixture qa/baseline-fixture.json > qa/baseline-short-dry-run.json
python -m pytest -q tests/test_baseline.py
```

样本中两个账户权益均为 110。多头保留 2343.422306 个 ALPHA_1005，按参考价和步长计算的交易量为 0。两个新币各分配 110/3。空头原名义 100，浮盈 10 后规模为 90，退池项归零，两只在池永续各分配 −45。数字仅用于验证计算。

## 读取平台

不传 `--fixture` 时用项目已有的 httpx 访问 `https://43.246.198.211`。分别从进程环境变量 `BASELINE_DEV001_KEY`、`BASELINE_DEV002_KEY` 读取平台 Bearer 密钥。也可通过 `BASELINE_CREDENTIALS` 指定只读登录文件，默认用项目根目录的 `private/server-debug-login.json`，按 `credentials` 中的学生角色、账号和邮箱选取。服务器文件名以实际部署为准。不要在命令行、crontab 或报告中填写密钥。

```bash
python scripts/baseline_long_student1.py --dry-run
python scripts/baseline_short_student2.py --dry-run
```

脚本读取 v3 的 `me`、账户 `signal-contract`、账户 `summary` 和 `data/summary`，核对身份、快照、估值时点、持仓价格和权益。无凭证或数据不一致时返回非零退出码，不回退到模拟输入。

使用真实行情时，预览和提交都会通过独立的匿名客户端逐个预检盘口。多头新买请求与执行器相同的 1000 档，已有仓位和空头仍请求五档。第一遍结束后，只复查交叉、空、无效或过期的盘口。连续两次不合格的无仓标的列入 `skipped_books`，本轮权重填零，按剩余币数 N 重新等权。下次运行重新检查。网络故障或限频会中止本轮。离线样本和模拟行情不访问币安。

已有仓位即使目标为零也需要有效盘口。若其盘口持续异常，`blockers` 会列出 `held_book_unavailable`，脚本不提交。执行器会独立采样 1000 档盘口。批量采样时若交叉盘口在有限重试后仍未恢复，本次任务失败并保留拒绝证据，服务继续运行。

输出的 `signal.targets` 覆盖契约全部产品。序号为 `last_sequence + 1`，预览不占用序号。只有显式指定 `--live`、未使用离线输入、`blockers` 为空且复查账户未变时，才会向 `POST /api/v3/signals` 提交一次模拟交易信号。它可能改变平台持仓，接收回执不保证成交。未到 `next_allowed_at`、提交关闭或持仓不可交易时只展示阻断原因。脚本不重发信号。

## 币池和权重

- 契约已按 [market.py](../paper/market.py) 筛选 USDT 交易对。Alpha 行是 `BINANCE_ALPHA:…:SPOT`，永续行是 `BINANCE_UM:…:PERP`。按 [alpha_fees.py](../paper/alpha_fees.py) 的 `alpha_identity` 核对 Alpha ID、链和地址，用 `cex_asset` 或唯一的 `symbol` 匹配非指数永续的 `base_asset`。公共规则提供抵押身份，缺少逐币的官方永续对照表。仅靠币名的匹配列在 `mapping.symbol_only`，身份缺失、重名、疑似倍率合约列在 `mapping.unresolved`，不据此新开仓。
- `zero_only` 代表该行只能填零，仍然算已上市。例如永续暂不可交易也能让对应现货退出多头池。N 只统计当轮可以设置非零目标的该方向产品。已退市但仍持有的行必须填零，若持仓缺少必要价格或权益无法计算则整轮停止。
- **DEV001** 用 `summary.valuation.equity` 作为本轮 E0。新币等额买入，每币最多 `E0/N`。已持有的按 `数量 × 同小时现货收盘价 / E0` 恢复目标权重，向上取到 12 位小数以免同价时少一个步长。上线永续的旧仓目标为零。对 ALPHA_1005，仅同名时保留旧仓，明确配对时只预览退出并阻止提交。没有新买和退出时跳过提交。
- **DEV002** 用调仓前全部空头的 `Σ(|数量| × 同小时标记收盘价)` 计算 S，含本轮将退出的仓位。首次没有空头持仓时，假设以 `S = E0` 起步。退出项填零，其余按新 N 分配，每币目标名义为 `−S/N`，权重为 `−S/(N × E0)`。N 为零时不建仓。永续开仓只从现金扣手续费，平台单独检查保证金，因此不套用现货买入预算。

### 多头新买预算

1. 执行器先减仓再买入。退出仓位按步长向下取整，按预检可见买盘估算回款并扣除卖出手续费。现金加预计净回款后预留 10%，剩余为含费预算 `B`，对应报告的 `new_buy_cost_budget`。有新买但可用资金为零时阻止提交。
2. 设本轮新买数量为 M。按每币 `min(E0/N, B/M)` 除以盘口中间价估算数量，逐档试买，以实际触及的最高卖价估算整笔成本。每个新币的成本系数为 `(1 + 费率) × 最高触及卖价 / 盘口中间价`。优先取契约的 `fee_rule.rate`，缺失时按 0.1% 预留。即使买入手续费从收到的币扣除，预算也会预留等值现金。离线无盘口时买入价格比取 1，卖出按参考价估算。
3. 每个新币的目标名义为 `min(E0/N, B/Σ成本系数, 可见深度上限)`，求和只含新买标的。若试买耗尽卖盘仍不够，则以该币的可见总卖量乘中间价限制所有新买的等额名义，多币不足时取最小值。旧仓保持原规则，跳过的标的仍填零。目标名义除以 E0 后向下取到 12 位小数，得到目标权重。

v3 只接收完整权重，执行时[重新用盘口中间价估值和换算数量](../docs/09-simulated-execution.md)。预检后价格变化可能导致旧仓数量漂移。盘口变薄、价格跳升或卖出回款减少仍可能超出缓冲。

## 每小时调用示例

按派活说明，服务器由 `hkquant-paper-debug.service` 运行平台，尚无 baseline crontab。以下仅为建议的每小时只读预览，未安装。部署时需把 `RELEASE_ID` 换成含脚本的版本目录，并核对私有文件路径。

```cron
BASELINE_RELEASE=/home/ubuntu/paper-trading-platform/releases/RELEASE_ID
BASELINE_CREDENTIALS=/home/ubuntu/paper-trading-platform/private/server-debug-login.json
35 * * * * /home/ubuntu/paper-trading-platform/venv/bin/python "$BASELINE_RELEASE/scripts/baseline_long_student1.py" --dry-run
37 * * * * /home/ubuntu/paper-trading-platform/venv/bin/python "$BASELINE_RELEASE/scripts/baseline_short_student2.py" --dry-run
```
