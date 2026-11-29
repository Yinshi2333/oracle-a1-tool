# oracle-a1-tool

Oracle Cloud **Always Free** 额度内抢 Ampere A1 实例的工具集（保守模式）。

> 与网站仓库 [`Yinshi2333/myinshi`](https://github.com/Yinshi2333/myinshi) 完全分开：
> 那边只放网页代码，这里只放运维脚本，互不干扰。

## 免费额度（2026-06-15 起）

| 项目 | 额度 |
|---|---|
| A1 算力 | **2 OCPU / 12 GB 合计**（每月 1,500 OCPU 小时 + 9,000 GB 小时） |
| 块存储 | 200 GB 合计（含引导卷），另 5 个卷备份 |
| 公网 IPv4 | 每台实例的第一个临时公网 IP 免费 |
| 出站流量 | 10 TB / 月 |

脚本对 `ocpus > 2`、`mem > 12`、`boot > 200` **直接拒绝执行**，从代码层面避免产生费用。

## 行为特征

- 每 **9 分钟**尝试一次（±45 秒随机抖动）
- 最多运行 **3 天**，超时自动退出
- 成功立即停止，**绝不删除实例**
- 创建时自动分配公网 IPv4（`assign_public_ip=True`）
- 日志：`~/.oci-a1/retry.log`

## 文件

| 文件 | 作用 |
|---|---|
| `oci-setup-key.sh` | 在机器上生成 OCI API 密钥对（私钥不出本机） |
| `oci-a1-retry.py` | 抢容量主程序（依赖 `pip3 install oci`） |
| `A1抢容量教程.md` | 完整操作手册 |

## 快速开始

```bash
# 1) 生成密钥，把打印出的公钥登记到 Oracle 控制台
bash oci-setup-key.sh

# 2) 写好 ~/.oci/config（user / fingerprint / tenancy / region）
# 3) 装 SDK
sudo pip3 install oci

# 4) 只检查，不创建
python3 oci-a1-retry.py --dry-run

# 5) 后台开抢
nohup python3 oci-a1-retry.py >/dev/null 2>&1 &
```

## 常用命令

```bash
tail -f ~/.oci-a1/retry.log        # 看进展
pkill -f oci-a1-retry.py           # 停止
```

## 三条禁忌

| 别做 | 原因 |
|---|---|
| 把间隔改成几秒一次 | 触发 API 限流，长期可能被标记 |
| 反复创建又删除实例 | 最典型的滥用特征，容易招人工审核 |
| 用多个账号轮流刷 | 违反免费层条款，封号风险高 |

## 许可

个人自用，不提供任何形式的可用性保证。
