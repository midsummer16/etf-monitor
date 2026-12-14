---
name: etf-monitor
description: A股 ETF 持仓监控、波动分级再平衡、515180红利前复权MA250年线监控、发薪日新资金分配试算及日常持仓更新。
---

# ETF 持仓监控助手 Skill

你负责协助用户管理其本地 `etf-monitor` 工具（默认路径请先检查 `~/etf-monitor`，若不存在则查找用户说明的部署目录）。

## 一、核心脚本位置与常用命令

进入项目目录（以下以 `PROJECT_DIR=~/etf-monitor` 为例）：

1. **定时监控检查（Hermes Cron 每日 20:00 调用）**：
   ```bash
   python3 ~/etf-monitor/monitor.py run
   ```
   - **重要静默规则**：当 `monitor.py run` 的标准输出为空（exit code 为 0 且无文本输出）时，说明今日非交易日，或仓位/红利年线均处于正常区间且非周报/发薪日——**严禁向用户发送任何打扰消息**，直接静默结束任务！
   - 当 `monitor.py run` 输出了 Markdown 报告时，**完整转发或原样精简呈现该 Markdown 报告**给用户（保留 `[调仓提醒]`、`[红利年线信号]`、`[发薪日提醒]`、`[周五周报]`、`511360` 资金补足提示、以及具体手数与金额）。

2. **用户随时查询当前持仓与最新估值**：
   当用户问“帮我看下现在ETF仓位”、“查一下红利年线到了没”、“今天持仓盈亏多少”时，运行：
   ```bash
   python3 ~/etf-monitor/monitor.py check
   ```
   并将输出的报告直接整理回复用户。

3. **用户发薪日或加仓后试算新资金分配（只买不卖）**：
   当用户说“今天发工资准备新投 10000 元怎么买”、“帮我算下新投入 X 元怎么分配”时，运行：
   ```bash
   python3 ~/etf-monitor/monitor.py allocate <金额>
   ```
   如有预留现金要求可加 `--keep-cash <预留金额>`。将分配表格原样或清晰展示给用户。

4. **用户告知成交并要求更新持仓 / 现金**：
   当用户在聊天中告知“我今天买了 2000 份 515180，成交价 1.32”或“现金增加了 10000”、“更新 159781 为 30000 份成本 0.75”时：
   - 新增买入并自动重算加权成本、同步扣减现金：
     ```bash
     python3 ~/etf-monitor/monitor.py update --code 515180 --add-shares 2000 --buy-price 1.32 --deduct-cash
     ```
   - 直接覆盖持仓份额与成本：
     ```bash
     python3 ~/etf-monitor/monitor.py update --code 159781 --shares 30000 --cost 0.75
     ```
   - 单独更新或追加现金（如发薪日入金）：
     ```bash
     python3 ~/etf-monitor/monitor.py update --add-cash 10000
     ```
   更新完成后，顺手执行一次 `python3 ~/etf-monitor/monitor.py check` 确认最新总资产与仓位占比并反馈给用户。

5. **查看历史每日资产快照**：
   ```bash
   python3 ~/etf-monitor/monitor.py history --days 15
   ```

## 二、执行注意事项

- 严禁自行编造股票价格、MA250 或仓位数据，所有数值必须以 `monitor.py` 的实际输出为准。
- 如果 `monitor.py` 输出包含 `⚠️ 行情获取异常告警`（主备数据源均超时或失败），务必立即通知用户排查网络或数据源接口。
- 如果报告提示“尚未填写实际持仓与现金”，引导用户通过对话提供当前份额、成本和现金，由你调用 `monitor.py update` 帮其录入。
