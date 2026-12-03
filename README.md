# US Auto Trader — 美股自动交易系统（moomoo 马来西亚）

每天扫描你 moomoo 自选股里的 **US 分组**，加上 **`universe.txt`** 里的 60 只各行业大盘股（共约 86 只），按规则自动买卖。默认用**模拟盘**，切实盘需要你自己确认。

> **免责声明 / Disclaimer:** 个人学习项目，不构成投资建议。自动交易可能造成真实亏损，使用风险自负；请先在模拟盘充分测试。
> Personal hobby project, not investment advice. Automated trading can lose real money; use at your own risk and test on a paper account first.

## 安装

支持 **Windows** 和 **macOS**（macOS 版未经实机测试，欢迎反馈；Linux 未适配）。需要 Python 3.12+，以及已登录的 [moomoo OpenD](https://www.moomoo.com/download/OpenAPI)（默认 `127.0.0.1:11111`）。

### Windows

```powershell
python -m venv C:\tmp\qtvenv
```

```powershell
C:\tmp\qtvenv\Scripts\pip install -r requirements.txt
```

`Start US Auto Trader.bat` 默认使用 `C:\tmp\qtvenv`，换了路径就改一下这个文件。运行数据存在 `%LOCALAPPDATA%\USAutoTrader\state`。

### macOS

用 [python.org](https://www.python.org/downloads/macos/) 的安装包装 Python（自带窗口用的 Tk；如果用 Homebrew，还要 `brew install python-tk`）。在项目文件夹里：

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

然后在 Finder 里双击 **`start.command`**（第一次如果被拦，右键 → 打开）。会开一个终端窗口，交易期间别关。

- 运行数据存在 `~/Library/Application Support/USAutoTrader/state`。
- 自动交易时用系统自带的 `caffeinate` 防止空闲休眠；合上笔记本盖子还是会休眠。

`universe.txt` 可以直接编辑，一行一只股票，`#` 开头的是注释。每加一只新股票，会占用 moomoo 历史数据额度（每 30 天 100 只）里的 1 个名额，目前还剩约 13 个。

## 使用

1. 打开 moomoo OpenD 并登录。
2. 双击 **`Start US Auto Trader.bat`**。
3. 点 **Start auto-trading**。窗口要一直开着，关掉就停止交易。

| 标签页 | 作用 |
|---|---|
| Positions | 持仓、成本、止损价、盈亏 |
| Today's plan | 今天的买卖计划（点 Scan now 可只预览不下单） |
| Orders | 所有订单记录和原因 |
| Research | 回测、比较 4 个策略、自动优化参数，一键采用 |
| Settings | 策略、仓位、止损、风控、Telegram 通知 |
| Log | 运行日志 |

## 策略

| 名称 | 思路 | 特点 |
|---|---|---|
| `rsi` | 上升趋势里抄短线超跌，反弹就卖 | 胜率高（约 65%），但每次赚得少，总收益低 |
| `sma` | 均线交叉跟趋势 | 胜率低，靠少数大涨 |
| `mom` | 动量：持有过去半年涨得最强的 | 胜率低，回撤大 |
| `breakout` | 突破过去 N 天新高买入，跌破 M 天新低卖出 | 风险调整后收益好，回撤偏大 |
| `multi` | 多因子：每天把所有股票横向打分，每月初换成总分最高的一批 | 8 个因子可选；`top` 大于持仓上限时作为缓冲，跌出前 `top` 名才卖 |

**多因子的 8 个因子**（都只用价格数据，能诚实回测）：
- `mom`：12-1 月动量，即过去一年涨幅，剔除最近一个月
- `mom3`：3 个月涨幅
- `trend`：股价高出 200 日均线多少
- `high52`：离 52 周高点多近
- `vol`：波动率，越低越好
- `beta`：相对整个股票池的 β，越低越好
- `maxret`：近一个月最大单日涨幅，越低越好，用来避开"彩票股"
- `rev`：近 5 天跌得多的，赌短期反弹

**优化方法是"前向选择"**，不穷举所有组合：先逐个测试单因子，留下最好的那个，然后每次尝试再加一个，只有训练期夏普提高至少 0.02 才保留。最终结果（100 只股票）是**只保留动量**，加任何第二个因子训练期都变差。完整对比见 `state/factor_selection.csv`。

**规则（回测和实盘完全一致）：** 信号消失就卖 → 跌破成本 8% 止损（之后要等信号重置才能再买）→ 新信号按分数排序补满最多 5 只，每只 20%。

## 研究：怎么避免"回测很美、实盘很惨"

- **训练 / 测试分开：** 参数只在 2017–2023 的数据上挑选，2024 年至今的数据不参与挑选，只用来检验。
- **按夏普比率排序**（每承担一份风险换来多少收益），不按胜率，因为胜率很容易被刷高。
- **已知偏差：** 自选股是你今天挑的，过去几年涨得好的股票占比偏高，所以回测结果会偏乐观，实际收益要打折看。

## 可靠性

- **交易日历：** 用 moomoo 的美股交易日历，节假日不交易，半天交易日 13:00 收盘也能识别。
- **未成交订单：** 5 分钟没成交就撤单，按最新价重下剩下的股数，最多 3 次，部分成交也能处理。
- **止损：** 交易时段每分钟检查一次。
- **出错不退出：** OpenD 掉线或程序出错会自动重试，不会退出。
- **重启不丢状态：** 今天交易过没有、还在跟踪的订单、止损冷却名单都保存在 `state/` 里。

## Telegram 通知（可选）

1. 在 Telegram 找 **@BotFather** → 发送 `/newbot` → 复制得到的 token。
2. 给你新建的 bot 随便发一条消息。
3. 在 Settings 里粘贴 token → 点 **Find my chat id** → **Save settings** → **Send test alert**。

会通知：下单、成交、放弃未成交的单、触发止损、程序出错（同一种错误 30 分钟内只发一次）、每日扫描结果。

## 紧急停止

点 **Pause orders**，或在文件夹里放一个名为 `STOP` 的文件：不再下新单，也不做止损和重新挂单。

## 实盘

点右上角 **Switch to LIVE…**，输入 `LIVE` 确认，并在 OpenD 里自己解锁交易。实盘状态不会保存，每次打开都是模拟盘。建议先在模拟盘跑几周，并调小仓位。

## 命令行（可选）

```powershell
C:\tmp\qtvenv\Scripts\python -m qtrader compare
```

```powershell
C:\tmp\qtvenv\Scripts\python -m qtrader optimize --strategy breakout
```

```powershell
C:\tmp\qtvenv\Scripts\python -m pytest -q tests
```

注：命令行用的是策略默认参数，在窗口里调好的参数只在窗口版生效。

## 文件

`qtrader/` 是程序代码：
- `strategy.py`：策略
- `backtest.py`：回测和优化
- `engine.py`：实盘引擎
- `risk.py`：风控
- `broker.py`：连接 moomoo
- `notify.py`：通知
- `app.py`：窗口

`state/` 是运行数据：日志、订单记录、设置、行情缓存。

依赖装在 `C:\tmp\qtvenv`：pandas、numpy、moomoo-api、sv-ttk、pytest。

## 已知限制

- moomoo 历史数据每 30 天最多查 100 只股票，自选股不要加太多。
- 上市时间太短的股票，数据不够计算指标，会被跳过。
- 这个模拟账户里的所有持仓都会被程序管理，请把它专门留给本程序。
- 不构成投资建议，过去的表现不代表未来。
