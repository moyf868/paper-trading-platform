# 部署目标服务器与 SSH 连接记录

> 当前应用版本与真实永续验收见[固定课程 PM](23-fixed-course-pm.md)。连接方式不变；公网学生 / 教师入口已使用 HTTPS。

[返回总览](../README.md) · [实现与验收](18-pm-alpha-execution.md)

记录时间：2026-12-07，北京时间。**已验证 SSH 登录；本次仅记录连接信息，未部署应用。**

| 项目 | 已确认信息 |
|---|---|
| 用途 | 本平台计划使用的部署服务器 |
| 公网地址 | `43.246.198.211` |
| SSH 用户 / 端口 | `ubuntu` / TCP `22` |
| 登录后主机名 | `10-40-161-68` |
| 本机连接方式 | 经已有 HTTP 代理 `127.0.0.1:7897` 建立 SSH 隧道 |
| 认证 | 本机已有 SSH 密钥，免密登录已通过 |
| 主机身份校验 | ED25519 指纹已核对，并保存到本机 `~/.ssh/known_hosts` |
| 应用部署目录、服务、域名、HTTPS | 尚未在此次连接中检查或配置 |
| 永续 API | 用户说明服务器可以访问；仍需从服务器实际验证 |

## 本机 Windows PowerShell 连接命令

依赖本机代理正在运行，以及已安装的 Git for Windows `connect.exe`。以下配置仅作用于本次 SSH 命令，不修改全局 SSH 配置：

```powershell
ssh -o 'ProxyCommand="C:/Program Files/Git/mingw64/bin/connect.exe" -H 127.0.0.1:7897 %h %p' -o BatchMode=yes -o StrictHostKeyChecking=yes -o KexAlgorithms=curve25519-sha256 -o ConnectTimeout=20 ubuntu@43.246.198.211
```

这条命令在本机运行。`127.0.0.1:7897` 是本机代理地址，不是服务器的代理配置；不应直接复制到服务器的 Binance API 环境变量中。换电脑时需要该电脑自己的已授权密钥和可用连接路径。

## 已核对的服务器身份

用户从服务器控制台提供的 ED25519 指纹：

```text
SHA256:1KfvS+7tNN+Dr1AVm+k+OOCJrThN7MXp17CkPBaMDXE
```

对应主机公钥：

```text
ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKk00Eg/+73PN2sB+Gg5kNs+LnDgzawlve458y8bxuoc
```

已在本机计算该公钥指纹并确认完全匹配，再保存信任记录。上述内容是服务器公钥；本文件不包含客户端私钥、密码或学生平台密钥。后续若主机密钥变化，应重新核对原因及服务器身份，不关闭严格校验。

## 实际连接结果

2026-12-07 通过上述代理命令执行只读检查：

```sh
printf 'SSH_OK\n'; whoami; hostname
```

退出码 `0`，返回：

```text
SSH_OK
ubuntu
10-40-161-68
```

此前未设置 `ProxyCommand` 的直连多次在 TCP 22 阶段超时；Windows 系统代理没有自动被 SSH 使用。显式使用 HTTP 代理后，主机身份校验与免密登录均成功。因此后续从本机连接应复用以上已验证命令，无需重复添加公钥。

连接成功不等于部署完成。本次未安装服务器软件、上传项目、修改防火墙、启动应用或验证 Binance 永续行情；正式部署后的路径、服务状态和验收结果应另行追加记录。


## 2026-12-07 后续连接复查

用户授权从服务器检查 Binance API。严格主机校验保持开启：代理通道三次在 SSH 握手前关闭；直接连接曾成功执行 `python3 --version`，返回 `Python 3.10.12`。随后两次通过直连执行只读 API 检查脚本均在连接阶段超时，未取得服务器侧 Binance 返回结果。不能将 SSH 超时记为 Binance 接口失败。

[本轮记录](../qa/server-api-connectivity.json) · [只读 API 检查脚本](../qa/server_api_probe.py)。脚本仅使用 Python 标准库，可通过 SSH 标准输入执行，不需要在服务器安装依赖；本次未部署应用或修改服务器配置。


## 2026-12-07 15:20 北京时间：代理连接与公共 API 验证成功

再次使用本文原有 HTTP ProxyCommand、严格主机身份校验和免密密钥，成功通过代理执行检查脚本，SSH 退出码 0。此前失败期间，代理日志曾记录上游节点连接超时；不能据此判定服务器不可达。

服务器侧 8 项公共接口均返回 HTTP 200：Alpha 币池（291 个 USDT 产品）、ALPHA_1005USDT 的已收盘 1h K 线和盘口；永续币池（522 个 USDT PERPETUAL 产品）、BTCUSDT 的已收盘 1h 成交 K 线、标记价 K 线、盘口和资金费。两份抽查盘口均未交叉。币池已枚举，但行情仅抽查上述两个产品，不代表全部产品逐个验证。

历史记录：当时仍按私有 PM 接口设计，未配置凭证、未验证账户费率。此依赖现已移除，见 [公共规则架构](22-public-rules-architecture.md)。本次只读测试，不部署、不提交信号、不恢复本地交易服务。结果见 [服务器 API 检查记录](../qa/server-api-connectivity.json)。
