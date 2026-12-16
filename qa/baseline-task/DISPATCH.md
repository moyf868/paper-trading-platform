实现学生一多头 / 学生二空头 baseline 脚本。完整需求见 qa/baseline-task/PROMPT.md 与 qa/baseline-task/TASK.md（均在工作树内，请先读）。

目标（脚本内不要 sleep/定时器；每次进程启动跑一轮后退出，供服务器 cron 每小时调用）：
1) scripts/baseline_long_student1.py → DEV001 / student1@example.test
2) scripts/baseline_short_student2.py → DEV002 / student2@example.test
可选 scripts/baseline_common.py、scripts/README-baseline.md
qa/baseline-long-dry-run.json、qa/baseline-short-dry-run.json

多头：Scope=Alpha 现货独有且无合约；上合约则移出并卖出；买入后一直持有、不因新币减仓再平衡；新币买入占比=1/N（N=当时 Scope 币数）；总资金=账户权益（复利）。DEV001 现有 ALPHA_1005USDT 残留仓约 2343：不要主动平掉（除非已确认上了合约而不再属于 Scope）。

空头：Scope=同时有 Alpha 现货与期货/永续；任一边剔除则平掉；每小时等权 rebalance；分配基数=当前做空总规模 S（非权益）；空头赚钱则 S 变小、亏钱则 S 变大。例：原 S=100 盈利 10→S=90，每币 90/N。首次无空头仓时假设 S=E0（写入报告）。范围变化后按新 S 与新 N 再平衡。

平台：https://43.246.198.211 ，POST /api/v3/signals，GET /api/v3/accounts/{id}/signal-contract；Bearer 平台密钥（从 private/ 或环境变量读，禁止打印/写入报告/git）。参考 qa/run_live_flow.py 等。服务器目前只有 systemd hkquant-paper-debug.service，无 crontab——文档写建议 cron 行，但不要安装 cron、不要 --live 提交。

硬性：默认 --dry-run（建议默认 dry-run）；验证阶段禁止真实下单；不要启用定时；不要清残留仓；不要提交 private/data/.env/凭证/db/venv；不要 git push。

从现有 market/public-rules/signal-contract 找出 Alpha 现货 vs 永续判定，勿硬编码少量币。注意完整目标权重协议 vs「旧仓不减仓」的翻译，并在中文总结解释。

交付后用中文总结：脚本路径；多头/空头计算公式（E0、S、N）；如何被每小时调用、现有定时任务、为何未启用；验证做了什么、有无下单；未决事项；首次空头用权益作 S 的假设。