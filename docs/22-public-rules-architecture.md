# 公共行情、公共规则、本地账本

[返回总览](../README.md) · [PM 计算](12-portfolio-margin.md) · [服务器访问](20-server-deployment.md)

2026-12-08：默认采用[全班统一的固定 PM 课程快照](23-fixed-course-pm.md)。学生和管理员都不需要 Binance API 密钥；平台登录密钥仅用于本平台。本文说明公共来源架构，具体数值与课程适用期见链接。

```mermaid
flowchart LR
  A[匿名公开行情\n币池 / K线 / 盘口 / 资金费] --> D[数据中心]
  B[官方公共规则\n来源 + 时间 + 哈希 + 适用范围] --> D
  S[学生网页或 API\n目标仓位] --> C[信号中心\n校验 / 限频 / 去重]
  C --> E[模拟执行\n一份真实盘口 + 规则版本]
  D --> E
  E --> L[本地模拟账本\n仓位 / 费用 / 盈亏]
  L --> T[学生看自己 / 教师看全班]
```

## 当前规则来源与覆盖

| 输入 | 公共来源 / 保存方式 | 当前状态 |
|---|---|---|
| Alpha 费率 | [官方公告](https://www.binance.com/en/support/announcement/detail/c58cbaf282ac45819f470176bdc17f3b)；原有 `alpha-fees.json` | BSC 已核验 0.01%；其余链缺项拒单 |
| USDT 永续标准费率 | [官网 VIP 公开费率表](https://www.binance.com/en/vip-institutional-services?tab=holder)；`config/public-rules.json` | 普通用户公开费率，课程覆盖 COIN / INDEX / PREMARKET：maker 0.02%、taker 0.05%。市价模拟取 taker，USDT 扣费 |
| USDT 永续标准档位 | [官网公共档位接口](https://www.binance.com/bapi/futures/v1/friendly/future/common/brackets) | 匿名 GET；按合约保存全部档位，固定到课程版本 |
| 普通 PM 抵押表 | 官方 retail-tiered-collateral-rate | 已保存 526 种资产的完整阶梯，不混用 PM Pro |
| Alpha 抵押身份 | 官方 Alpha 公开代币表 | 固定 688 条身份记录，85 条可映射；名单外贡献零属于课程规则 |
| PM 美元指数 | 官方 portfolio-asset-price | 执行与风控实时获取；USDT 不固定假设为 1 美元 |
| 负余额日利率 | 官方公共 VIP 0 表 | 固定 0.0096% / 日，按课程生效区间计算，不冒充交易所历史实际利率 |
| 最大负余额 | 官方公开负余额表 | 固定 5,000,000 USDT，免息额另为 1,000 USDT |

公开费率是全班统一的普通用户标准，不使用任何管理员的 VIP 等级、账户特惠、BNB 折扣或真实余额。v2 课程配置明确将币种、指数、盘前三类 USDT 永续纳入统一费率，范围扩展记录在课程政策中，官方观察原件保持原样。费率快照是官网数据的结构化摘录，明确标注人工观察方式，不冒充已归档网页 HTML。

固定课程模式已补齐以上来源；清算采用真实可见盘口，保留剩余债务，不虚构保险基金赔付。具体覆盖与验收边界见 [课程规则](23-fixed-course-pm.md)。

## 快照可靠性

以下 TTL 与运行目录指针规则适用于严格快照诊断模式。**默认固定课程模式**从 `config/course-pm.json` 及同目录快照读取固定版本，不按原始采集 TTL 自动失效；动态价格的新鲜度仍严格检查。导入运行目录或定时刷新不能覆盖固定课程参数。

| 字段 / 行为 | 作用 |
|---|---|
| `source`、`method` | 官方 HTTPS 来源；区分匿名接口原件与公开页面结构化观察 |
| `captured_ms`、`effective_ms` | 采集时间与该快照开始适用的时间；未取得官方生效日时，从观察时刻起使用，不倒填历史 |
| `valid_until_ms` | 平台要求重核的截止时间，不代表 Binance 宣布规则失效 |
| `raw`、`raw_hash`、`values`、`version` | 原始返回或明确标注的观察记录、解析结果及内容哈希 |
| 保存 | `data/public-rules/snapshots/<version>.json` 不覆盖；校验后原子切换单项指针 |
| 更新失败 | 保留原版本与原截止时间；过期后禁止消费，不延长 TTL、不退回旧配置 |
| 成交复核 | 费率随执行证据保存；PM 规则原件另存证据并引用版本，账本仍只记已成交结果 |
| 价格新鲜度 | 美元指数最多 60 秒，永续标记价最多 15 秒；静态档位快照最多 24 小时 |

两端「数据中心 → 官方公共规则」可查看版本、时间、官方来源与缺项；接口为 `GET /api/v3/data/public-rules`，需本平台登录。这里的规则在师生间共享，个人盘口仍保持原来的账户权限。

## 维护命令

```bash
# 不访问私人账户；检查当前规则
python -m paper.cli public-rules-check

# 严格模式匿名更新档位；固定课程模式返回当前固定版本
python -m paper.cli public-rules-refresh

# 导入已核对的官方公共规则文件；校验来源、字段、时间与哈希
python -m paper.cli public-rules-import --file /path/to/reviewed-public-snapshot.json

# 公开规则与真实行情的组合只读检查；不提交信号
python -m paper.cli pm-check
```

快照格式和校验器见 [public_rules.py](../paper/public_rules.py)。离线制作文件使用其中 `snapshot(kind, source, raw, values, captured_ms, valid_until_ms, method=...)`，然后导入。导入权限属于服务器维护者；哈希证明内容完整，不替代维护者对来源、数值和适用 PM 模式的核对。网页和学生 API 没有规则写入入口。

`PAPER_PUBLIC_RULES_DIR` 可设置共享目录；容器 API、worker、collector 必须指向同一挂载目录。部署服务不再加载旧 Binance 凭证环境文件，程序没有签名逻辑或账户端点，匿名请求路径采用白名单。不会创建真实订单、借款或转账。

## 上一版实际验证（历史记录）

最新课程版验收见 [课程 PM 记录](../qa/course-pm-acceptance.json)，下列历史结果保持原样。

部署版本 `20261207T153052Z`，本地与服务器各 99 项测试通过。服务器匿名采集保存了 939 个 USDT 合约档位条目；这是公共表的条目数，实际可交易币池仍由 exchangeInfo 筛选。已验证两端规则 API 一致、学生/教师页面实际显示同一来源和版本，以及私人路径与他人账户访问隔离。

[本地测试](../qa/public-rules-tests.xml) · [服务器测试](../qa/deployment/server-public-rules-tests.xml) · [规则采集](../qa/public-rules-server.json) · [公网验收](../qa/public-deployment-status.json) · [学生截图](../qa/public-rules-student.jpg) · [教师截图](../qa/public-rules-teacher.jpg)

网页会话路径已提交真实 Alpha 信号 `real-alpha-web-1796658464733`，成交完成，教师持仓、历史及单份盘口与学生一致。该条是 HTTP 会话 + CSRF 的端到端测试；本轮浏览器实际点击检查的是两端数据中心规则表。

Bearer API 信号 `real-alpha-api-1796658569504` 也已完成。两条端到端记录：[网页会话](../qa/public-rules-alpha-web-acceptance.json)、[API](../qa/public-rules-alpha-api-acceptance.json)。服务器对照当前 exchangeInfo 的 522 个 USDT 永续，公共档位覆盖 522/522。币池含 COIN、INDEX、PREMARKET 三种类型；标准费率只映射 COIN，其余继续标明费率适用范围未核验。
