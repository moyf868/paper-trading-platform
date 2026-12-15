# PM 后台处理与公网入口

[总览](../README.md) · [服务器运维](20-server-deployment.md) · [PM 计算](12-portfolio-margin.md)

2026-12-07。本轮公网 HTTPS 已配置；PM 增加了后台结算与风险订单实现，但**没有宣称完整 PM 已可上线，也没有解除永续发布关卡**。

## 公网访问

| 入口 | 地址 |
|---|---|
| 学生 | <https://43.246.198.211/student> |
| 教师 / Admin | <https://43.246.198.211/teacher> |
| 状态 | <https://43.246.198.211/health/ready> |

使用原有 `private/server-debug-login.json` 中的开发账号。公网入口不依赖本机 SSH 隧道；45 名真实学生未导入或通知。

此前版本 `20261207T135707Z`：本地及服务器各 89 项测试通过；公网网页 / API 真实 Alpha 成交、教师同步、越权隔离和证书续期演练通过。新标签页无需重新输入密钥即可恢复 CSRF；旧版会话升级后需正常重新登录一次。实际浏览器在新标签页提交的信号 `DEV001-96aa5c9e-6b43-4b0c-94d4-1355202b3da6` 已完成，教师端看到相同第 6 条记录及盘口图。当时盘口见 [截图](../qa/public-execution-book.jpg)；当前部署与公共来源验收见 [最新课程版本与验收](23-fixed-course-pm.md)。

Nginx 将 HTTPS 转发到仅监听本机的应用端口；HTTP 重定向 HTTPS。证书来自 Let's Encrypt，IP 短期证书每四小时检查续期，续期后校验并重载 Nginx。已实际签发，并通过续期演练。参见 [Let's Encrypt 的 IP 证书说明](https://letsencrypt.org/2026/03/11/shorter-certs-certbot)。Cookie 使用 Secure、HttpOnly、SameSite=Strict，网页写操作仍校验 Origin 与 CSRF。

## 本轮代码完成的处理

```mermaid
flowchart LR
 A[已成交永续的历史产品] --> B[每 30 秒收集真实资金费事件]
 B --> C[按发生时刻恢复持仓并幂等入账]
 C --> D[UTC 午夜利息与更正]
 D --> E[追加修订小时成绩]
 E --> F[每 5 秒检查 PM 风险]
 F --> G[系统调仓记录 / 同份执行盘口]
 G --> H[学生与教师共同账本]
```

| 部分 | 实现与边界 |
|---|---|
| 资金费 | 开过又平掉的产品仍采集；分页补历史，重读近七天检查更正；实际事件时刻、费率与标记价来自 API，不用 1h K 线推算。更早更正需另做全历史核对 |
| 利息 | 午夜同一时刻资金费先结算；按历史负现金与适用日利率扣款，免息额度不是最大负余额；迟到资金费引起的利息变化追加差额，不重写旧账 |
| 重启 | 资金费成功入账后才推进游标；后台进度单独保存，金融事实仍在不可改写的账本。故障时不采样、成交或入账；恢复后先核对事件，旧学生目标作废 |
| 兑换路径 | 已写入按合格抵押资产排序、逐档计算偿债数量、真实盘口卖出与同资产债务抵销的路径。现由固定课程版提供最大负余额参数 |
| 清算路径 | 已写入先永续后抵押资产、系统来源记录、单份盘口及清算费字段的路径。系统清算按 IOC 可用深度试算；学生提交仍是全成或零成交 |
| 界面 | 两端同一成交页显示系统处置原因、清算费及资金费/利息列表；学生只能读自己的记录，教师读本班记录 |

代码：[pm_runtime.py](../paper/pm_runtime.py)、[service.py](../paper/service.py)。确定性测试覆盖并发边界、重复入账、午夜顺序、迟到更正、故障停服、部分清算、兑换与教师同步；这些测试使用明确标记的夹具，不是公共来源全流程验收。

## 上一版的未完成项（历史记录）

以下记录对应公共快照尚未补齐时的版本，现已由[固定课程 PM](23-fixed-course-pm.md)替代；不得据此判断当前交易状态。

| 必需输入 / 行为 | 当前证据与缺口 |
|---|---|
| 普通行情 | 公开接口无需密钥；服务器 Alpha / UM 盘口、K 线和资金费接口已成功 |
| 公共 PM 规则 | 私有账户依赖已移除；抵押表、身份、美元指数和日期对应利率仍待补齐官方公共快照 |
| 官方标准费率 | 官网 VIP 公开表已核验普通用户 USDT taker 0.05%；公共保证金档位已增加匿名采集。详见 [公共规则架构](22-public-rules-architecture.md) |
| 最大负余额 | 官方说明自动兑换机制，但当前没有取得逐资产最大负余额的有效表；配置保持 null，不能用 1,000 USDT 免息门槛冒充 |
| 兑换规则版本 | 当前 FAQ 写 90% 与优先高抵押率；旧公告写 80% 与随机选择。代码按较新的 FAQ 设计，但启用前仍须核验当期表与适用版本 |
| 清算接管 | Binance 的 IOC 剩余仓位可能进入交易所接管 / ADL。外部盘口不能证明这部分成交价。当前只实现可观察盘口部分；债务无可执行抵押时明确停止并报告，未伪造保险基金代偿 |
| 最终验收 | 仍需完整公共规则样本、持续资金费与利息的服务器验收、清算费与接管边界复核。仅修改开关不能完成这些验证 |

出处：[普通 PM 账户接口](https://developers.binance.com/en/docs/catalog/advanced-trading-derivatives-trading-portfolio-margin/api/rest-api/account)、[负余额与自动兑换](https://www.binance.com/en/support/faq/detail/c1df531bb7c44ea2a10919a74fd84f5e)、[旧公告](https://www.binance.com/en/support/announcement/detail/e477e186929742b780a34d4be2a1bcd2)、[清算流程](https://www.binance.com/en/support/faq/detail/d0c3558829fa41eabeeaf3c32dbe1dad)、[费率说明](https://www.binance.com/en/support/faq/detail/360033544231)。

旧严格模式参数文件：[pm-policy.json](../config/pm-policy.json)，现仅供诊断；默认课程参数来自 [course-pm.json](../config/course-pm.json)。`maximum_negative_usdt: null` 和未核验状态是有意保留的缺口，不是可直接上线的默认参数。平台不再读取 Binance 凭证或私有账户端点。最新来源、缺项与维护命令见 [公共规则架构](22-public-rules-architecture.md)。
