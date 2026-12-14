# A股 ETF 持仓监控脚本 (`etf-monitor`)

专为 **Hermes Agent** 设计的轻量级 A股 ETF 持仓与仓位再平衡监控工具。

## 核心特性

1. **统一总资产分母**：`总资产 = 159781 + 510300 + 515180 + 511360 + 可用现金`。
2. **广义现金联合监控**：`511360`（短融ETF）与 `可用现金` 在报表中独立展示明细，在仓位阈值上合并为 `广义现金(30% ± 5%)` 整体监控。
3. **波动率分级带宽 + 精准再平衡**：
   - `159781`（双创50ETF，高波）：目标 `25%`，带宽 `±6.25%`（`18.75% ~ 31.25%`）
   - `510300`（沪深300ETF，中波）：目标 `25%`，带宽 `±4.50%`（`20.50% ~ 29.50%`）
   - `515180`（100红利ETF，低波）：目标 `20%`，带宽 `±3.00%`（`17.00% ~ 23.00%`）
   - 越界触发时按 `100` 份一手取整计算拉回目标所需的买卖份数，并受 `min_trade_amount`（默认 `1000` 元）门槛过滤碎单。
4. **红利 (`515180`) 前复权 MA250 年线专项监控**：
   - 自动拉取前复权 250 日均线并计算乖离率 `BIAS250`。
   - 低于年线 `-3%` 触发低吸提醒（`-8%` 深度低吸），高于 `+15%` 触发偏热警戒；与仓位阈值同向触发时标记**强加仓 / 强止盈共振信号**。
5. **实盘优化项全支持**：
   - **T+0 资金补足提示**：买入金额超过可用现金时，自动计算需卖出多少份 `511360` 补足资金。
   - **疑似分红除息提醒**：对比前复权与不复权收盘价比例变化，发现除息跳空时提醒核对现金和成本价。
   - **每日快照与周报对比**：自动记录 `data/history.csv`，每周最后一个交易日（默认周五，遇节假日自动提前到本周最后交易日）生成本周变动对比周报。
   - **月度发薪日提醒 + 只买不卖试算**：每月 `10` 号（遇周末/法定节假日顺延至下一交易日）提醒投入新资金，配合 `allocate` 命令计算只买不卖的补缺口分配方案。
6. **轻量多源行情直连**：东方财富为主源，腾讯财经为备源，新浪财经为应急兜底源（均失效时主动发异常告警）。

---

## 目录结构

```text
etf-monitor/
├── monitor.py                     # CLI 主入口
├── portfolio.yaml                 # 持仓份额、成本价、现金、目标权重、发薪日配置
├── holidays.yaml                  # 2025-2027 A股法定节假日休市日历
├── requirements.txt               # 极简依赖（PyYAML, requests）
├── data/                          # 运行时自动生成 history.csv（快照）与 state.json（发薪日状态）
├── etf_monitor/                   # 核心 Python 包
│   ├── config.py                  # 配置读取校验 & 保注释更新
│   ├── calendar_utils.py          # Asia/Shanghai 交易日、最后交易日、顺延发薪日判定
│   ├── market_data.py             # 东财 -> 腾讯 -> 新浪 多源行情与前复权K线
│   ├── strategy.py                # 仓位评估、MA250年线、511360联动、只买不卖分配
│   ├── history.py                 # 每日快照落盘与周报对比
│   ├── report.py                  # Markdown 报告 & JSON 格式化
│   └── cli.py                     # 子命令实现
├── hermes-skill/etf-monitor/
│   └── SKILL.md                   # 给 Hermes 安装的 Skill 定义
└── tests/                         # 单元测试套件
```

---

## 部署到另一台 Ubuntu + Hermes 机器的步骤

### 1. 拷贝目录并安装依赖

将整个 `etf-monitor` 文件夹拷贝到目标 Ubuntu 机器的 `~/etf-monitor`：

```bash
cd ~/etf-monitor
python3 -m pip install -r requirements.txt
chmod +x ~/etf-monitor/monitor.py
```

*(若目标机器使用 `uv` 或虚拟环境，确保定时任务调用对应的 `python3` 即可。)*

### 2. 填入真实持仓、成本价和现金

方式 A：直接编辑 `~/etf-monitor/portfolio.yaml`，把 `cash` 以及每个标的的 `shares`、`cost_price` 改为券商真实数据。

方式 B：使用交互式命令行录入：

```bash
python3 ~/etf-monitor/monitor.py update --interactive
```

### 3. 先做一次离线演练与实时查仓测试

```bash
# 1) 离线演练报告排版（不依赖网络，不修改任何数据）
python3 ~/etf-monitor/monitor.py test-notify --mock

# 2) 实时拉取行情查看当前真实持仓状态（不写入快照）
python3 ~/etf-monitor/monitor.py check
```

### 4. 安装 Hermes Skill

将自带的 Skill 复制到目标机器的 Hermes Skill 目录：

```bash
mkdir -p ~/.hermes/skills
cp -r ~/etf-monitor/hermes-skill/etf-monitor ~/.hermes/skills/
```

安装后，你可以直接在聊天工具里对 Hermes 说：
- “帮我看下今天的 ETF 持仓”
- “本月发工资了，新投入 10000 元怎么分配？”
- “我今天以 1.32 买了 2000 份 515180，帮我更新持仓和现金”

### 5. 配置 Hermes Cron 定时任务（每天收盘后 5 小时执行）

A股 15:00 收盘，收盘后 5 小时即 **北京时间 `20:00`**。在目标 Ubuntu 机器执行以下命令添加 Hermes 定时任务（假设目标机器本机时区已设为 `Asia/Shanghai`，或通过 `TZ=Asia/Shanghai` 运行）：

```bash
hermes cron add "etf-daily-monitor" \
  --schedule "0 20 * * 1-5" \
  --deliver telegram \
  --prompt "请使用 etf-monitor skill，运行命令：python3 ~/etf-monitor/monitor.py run 。如果命令标准输出为空（没有任何内容），说明今天是非交易日或一切正常无需打扰，请静默结束不要发送任何消息；如果输出了 Markdown 监控报告，请将报告内容直接推送给我。"
```

*(提示：将 `--deliver telegram` 替换为你实际使用的 Hermes 通道，如 `discord`、`slack` 等；如果服务器时区为 UTC 而非北京时间，`20:00 CST` 对应 `12:00 UTC`，请将 `--schedule` 改为 `"0 12 * * 1-5"`，脚本内部本身仍严格按 `Asia/Shanghai` 判定日期与周五。)*

---

## 常用 CLI 命令速查

```bash
# 定时入口（静默除非满足：周报日 / 仓位超限 / 红利年线信号 / 发薪日 / 疑似除息 / 行情异常）
python3 monitor.py run
python3 monitor.py run --dry-run --force-notify      # 试运行并强制打印报告
python3 monitor.py run --dry-run --date 2026-12-11   # 模拟特定日期运行

# 随时手动查仓（不改 history.csv 和 state.json）
python3 monitor.py check

# 发薪日新增资金“只买不卖”分配试算
python3 monitor.py allocate 10000
python3 monitor.py allocate 10000 --keep-cash 500    # 留 500 元现金，其余尽量配置

# 快捷更新持仓与现金
python3 monitor.py update --code 159781 --shares 30000 --cost 0.72
python3 monitor.py update --code 515180 --add-shares 2000 --buy-price 1.32 --deduct-cash
python3 monitor.py update --add-cash 10000

# 查看最近 15 条历史净值/资产快照
python3 monitor.py history --days 15
```

---

## 年度维护提示

- 每年 **12 月下旬** 沪深交易所发布次年休市安排后，将新增非周末休市日期补充到 `holidays.yaml` 即可（本版本已预置 **2025、2026、2027** 三年完整日历）。
- 如需增删 ETF 标的或调整目标比例/带宽，直接编辑 `portfolio.yaml`，无需改动代码。
