# 任务：编写学生一多头 / 学生二空头 baseline 脚本（不实际下单）

## 工作树
`/workspace/paper-trading-platform`

这是 paper-trading-platform 在云电脑上的工作副本。最终脚本也需要落到 A324 Windows 项目：
`C:\Users\96101\Desktop\Quant课程视频\paper-trading-platform`
（本 bot 会在框架完成后负责把产物同步到 Windows；你优先在本工作树写好。）

## 目标
写两个可被服务器 crontab / systemd timer **每小时调用一次** 的独立脚本（脚本内部不要写 sleep 循环或自定时器；每次进程启动执行一轮后退出）：

1. **多头 baseline** → 账户 DEV001 / student1@example.test
2. **空头 baseline** → 账户 DEV002 / student2@example.test

建议路径（若更合适可调整，但请在最终报告写明）：
- `scripts/baseline_long_student1.py`（或多头命名清晰的等价路径）
- `scripts/baseline_short_student2.py`
- 可选共享模块：`scripts/baseline_common.py`（认证、拉合约、构造信号、dry-run）
- 可选说明：`scripts/README-baseline.md`（如何被 cron 调用、环境变量、dry-run）

## 平台事实（请你读代码/文档核实，不要猜）
- 公网：`https://43.246.198.211`（学生 API 信号协议 v3）
- 提交：`POST /api/v3/signals`，认证 Bearer（平台密钥，不是 Binance 密钥）
- 契约：`GET /api/v3/accounts/{account_id}/signal-contract` 取币池、必填产品、序号、`next_allowed_at` 等
- 权重：以账户净权益 E0 为分母的十进制字符串；Alpha 权重非负；永续正多负空
- 完整目标：一条信号需覆盖契约要求的全部必填行；退出币池但仍有持仓的产品保留零目标行
- 凭证：服务器 `/home/ubuntu/paper-trading-platform/private/server-debug-login.json`；本地可能有 `private/`。**不要把密钥写入脚本、git、报告或 stdout**。用环境变量或只读 private 路径，并确保 .gitignore 已忽略 private/
- 参考实现：`qa/run_live_flow.py`、`qa/public_acceptance.py`、`qa/course_pm_status.py`、docs/08、09、17、18、20、22、23
- 服务器现状：仅有 systemd `hkquant-paper-debug.service`，**目前没有 crontab**。部署根目录 `/home/ubuntu/paper-trading-platform`，releases 在 `releases/`
- SSH 只读排查可用（密钥不在工作树）：主机 43.246.198.211，用户 ubuntu。你可用只读命令了解币池/账户，但**禁止**向生产提交真实信号、禁止改 cron、禁止改持仓

## 多头规则（DEV001）
- Scope：币安 Alpha **现货独有**、**尚未上线合约** 的代币。一旦上线合约 → 移出 Scope 并卖出（目标权重 0）。只能买现货，不能去合约做空。
- 每小时一轮：新符合条件的币加入 Scope 并买入；已持有且上了合约的卖出。
- **买入后一直持有**。已持有的币 **不因新币加入而减仓/再平衡**。
- 新买入占比 = 1/N，N = **买入当时** Scope 内币数（含新币）。例：Scope 100 → 买 1/100；再进一个 → 新币买 1/101。
- **总资金 = 账户权益（含复利）**。权益 100→110 时，新投入按 110 算。
- 注意：协议权重是相对整户权益的目标权重。实现时必须读懂平台是「完整目标权重」还是「增量」；若接口是完整目标，需要把「已持仓不减仓 + 新币按 1/N 买入」正确翻译成完整目标向量（可能意味着现金/未分配权重下降，而旧仓目标权重随权益变化自然漂移——请按用户规则与协议语义实现，并在报告解释）。
- DEV001 现有验收残留仓位 `ALPHA_1005USDT` 约 2343.422306：**不要平掉**，除非它已因「上了合约」而不再属于多头 Scope；即使用户未决定是否清仓，本任务也不得主动清掉。

## 空头规则（DEV002）
- Scope：同时在 **Alpha 现货** 与 **币安期货/永续** 上的币。从任一边剔除 → 移出 Scope 并平掉。
- 每小时等权 rebalance 空头。
- **不算账户复利**。分配基数 = **当前做空总规模**（notional 绝对值之和一类口径），不是账户权益。
- 用户确认方向：空头赚钱 → 投入金额变少；空头亏钱 → 投入金额变多。例：原做空总规模 100U，整体盈利 10U → 规模 90U，每个币 90U×1/N，而不是权益 110U×1/N。
- **假设（写进报告）**：若当前还没有任何空头仓位，首次开仓用账户权益作为初始做空规模。
- 范围变化后，按变化后的当前做空总规模与变化后的 N 做等权再平衡。
- 协议上应提交永续负权重；请核实 instrument_id 命名（Alpha 现货 vs 永续）。

## Alpha vs 合约 Scope 判定
请从现有 market / public-rules / signal-contract / live_collector 等实现中找出可靠判定：
- 哪些是 Alpha 现货
- 哪些有对应 USDT 永续
- 「Alpha 独有现货、无合约」与「现货+合约都有」如何区分
不要硬编码一小撮币；应用平台已有币池/规则数据。若数据不足，在 dry-run 报告中明确缺口，并给出最小可行判定。

## 执行边界（硬性）
1. **默认 dry-run**：脚本必须支持 `--dry-run`（建议默认就是 dry-run），打印将提交的完整目标/权重/N/权益或做空规模，**不调用会真实下单的 POST**，或调用前必须显式 `--live` 且本任务验证阶段不得使用 `--live`。
2. **不要启用** 服务器每小时定时任务；最多在文档里写好建议的 crontab 行，不要 `crontab -` 安装。
3. **不要** 提交真实订单、不要改学生持仓、不要清 DEV001 残留仓。
4. **不要** 上传/提交 private/、data/、.env、凭据、数据库、venv；不要把密码写进报告。
5. **不要** 主动 git push / 改 GitHub，除非为实现所必需（本任务不需要）。
6. 可写单元测试或本地模拟验证（mock 契约与持仓）；验证记录写入 `qa/` 下合适的 json/md（不含密钥）。

## 验证要求
- 在 dry-run 下跑通两个脚本至少一轮（可对公网只读拉契约/持仓/行情；禁止 live 提交）。
- 验证报告说明：如何计算 N、权益、做空总规模、每个币目标权重/名义；有没有下单（应无）。
- 若公网只读也需要密钥，从 private 读取但不要打印密钥。

## 交付物
1. 两个脚本 + 必要共享代码
2. 简短 README：如何在服务器用 cron 每小时调用、环境变量、dry-run vs live
3. dry-run 验证输出摘要（可存 `qa/baseline-long-dry-run.json` / `qa/baseline-short-dry-run.json`）
4. 最终给调度者的中文总结，必须包含：
   - 脚本路径（工作树路径）
   - 多头/空头下单数量或权重计算公式（权益、做空总规模、N 定义）
   - 如何被每小时调用；现有定时任务是什么；为何还没启用
   - 验证做了什么、有没有下单
   - 仍未决定、会影响上线的事项
   - 首次空头用权益作初始规模的假设

## 实现提示
- 信号有 10 秒限频与递增 sequence；dry-run 也要能算出下一 sequence，但不要提交。
- 多头「不减仓」与「完整目标权重」可能冲突时，优先满足用户文字规则，并在报告解释你的翻译。
- 保持脚本可在服务器 venv 中 `python scripts/...` 直接跑；依赖尽量用项目已有 httpx/requests 等。


---

## Commander 规划摘要（请执行并落地代码）
seat=commander provider=openai requested_model=gpt-6.2-sol actual_model=gpt-6.2-sol
---
本次未能启动执行席位：当前会话没有命令执行工具，也无法调用框架的派活接口。按项目规则，不能绕过执行席位直接读取或修改仓库。因此，**脚本、README 和验证记录均未生成，两套 dry-run 也尚未执行**。本次未访问生产、未提交信号或订单、未改动持仓或定时任务。

恢复派活后，拟在 `/workspace/paper-trading-platform` 下交付：

- `scripts/baseline_long_student1.py`、`scripts/baseline_short_student2.py`，以及必要的共享模块
- `scripts/README-baseline.md`
- `qa/baseline-long-dry-run.json`、`qa/baseline-short-dry-run.json`

**待实现和验证的计算口径**（不是已核实的平台行为）：

| 策略 | 完整目标权重 |
|---|---|
| DEV001 多头 | `N` 为当轮符合条件的 Alpha 独有现货数。新币目标权重为 `1/N`，名义金额为 `E0/N`；符合继续持有条件的旧仓，以保持原数量所对应的当前名义金额除以 `E0`，而不是重新等权。仅在确认已上线合约时，才按该规则将退出币目标归零；不能因分类数据缺失而清掉 `ALPHA_1005USDT`。 |
| DEV002 空头 | `N` 为当轮同时满足 Alpha 现货与对应 USDT 永续条件的币数。以再平衡前的当前空头绝对名义金额之和 `S` 为规模，每个在池永续目标权重为 `-S/(N×E0)`，退出项目标为零。**首次没有任何空头仓位时，假设 `S = E0`**；已有空头后，不用账户权益替代 `S`。 |

计划由 cron 或 systemd timer **每小时启动一次**，每个脚本只跑一轮并退出，默认 dry-run。按你提供的现状，服务器只有 `hkquant-paper-debug.service`，没有 crontab；本次未独立核实，也未启用任何定时任务。

上线前仍需核实三点：平台能否可靠区分“确实没有永续”和“映射数据缺失”；完整目标协议使用什么估值和精度来保持旧仓数量；当多头保留旧仓后现金不足以按 `1/N` 买入全部新币时，应跳过整轮还是允许部分买入。最后一项未定前，不应擅自减旧仓或缩小新币目标。


请直接在工作树实现脚本、README、dry-run 验证产物，并给出中文最终总结。不要再只做规划。