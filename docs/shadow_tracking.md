# 尾盘影子排序和前向跟踪

影子模式只记录排序样本与模拟收益，无下单入口。S3/S4 继续使用正式 S2 筛选结果。正式管线记录各阶段逾期情况，正式推荐仍照常生成。

## 开启与时间配置

在运行环境中设置下列变量，并启用实盘快照（`ENABLE_LIVE_SNAPSHOTS=true`）。Web 定时任务另需启用 `WEB_SCHEDULER_ENABLED`。时间以交易服务器的上海本地时间为准，Web 定时任务显式使用上海时区。

| 配置 | 默认值 | 用途 |
| --- | --- | --- |
| `S2_WINDOW_START` | `14:50` | 更早启动的扫描为预热。零通过时休眠后重新扫描原始代码。 |
| `S2_WINDOW_END` | `14:55` | 现有 S2 轮询截止。 |
| `S2_HEALTH_WINDOW_START` | `14:50` | 健康检查窗口起点。 |
| `DECISION_DEADLINE` | `14:56:30` | 阶段晚于该时刻完成时写入 `timing.too_late_to_trade`，也是补采的发布截止。 |
| `RANK_MODE_ENABLED` | `false` | 开启影子排序。 |
| `RANK_FINAL_TIME` | `14:55:40` | 允许最终采样的最早时刻。 |
| `LATE_WINDOW_STRICT` | `false` | 开启后排序用最后一根完成 bar 的指标。两种口径都存档。 |
| `RANK_USE_1MIN` | `false` | 尝试通过 TDX 补采最近三根完成的 1 分钟线。 |
| `RANK_POST_CLOSE_ENABLED` | `false` | Web 在 15:05 为当日 RANK 输入池补录收盘 bar。 |
| `SHADOW_TRACKER_ENABLED` | `false` | Web 在 16:10 更新前向收益。 |

`RANK_TOP_K` 控制选股上限，默认 5。`RANK_W_TAIL`、`RANK_W_TURNOVER`、`RANK_W_VOL_RATIO` 默认均为 1，排序偏好高尾盘成交集中度、低换手和低量比。`RANK_MARKET_SWITCH` 默认关闭。开启时检查最近 `RANK_MARKET_LOOKBACK` 个交易日的中证1000隔夜均值，低于 `RANK_MARKET_THRESHOLD` 时空仓，默认分别为 5 日与 0 个百分点。

S2 结束后，独立 daemon 线程按原 S2 排序输入池补拉 5 分钟线和腾讯快照，正式流程无需等待。超时或过期的样本带状态写入快照，逾期返回的行情不会发布为选股结果。`test_mode` 仍使用单轮 S2 已有数据。TDX 1 分钟线依据现有 `client.bars` 频率接口接入，实时可用性有待验证。

## 每日数据

- `RANK` 记录旧口径 `last_5min_volume_pct`、最新完成 bar 的 `last_bar_volume_pct` 和 `last_bar_end_time`，以及 `late_volume_ratio`。尾盘 5 分钟占比沿用成交额优先口径。可选的 `last_3min_volume_pct` 为最近三根连续完成 bar 占当日采样时点累计成交量的比例。
- `RANK_POST` 关联当日最后一条 RANK，补录当日 14:55–15:00 bar（含集合竞价）占全天成交量的比例。当天 48 根 bar 齐全时计算，供收盘后研究。
- `reports/shadow/YYYYMMDD/` 包含 `report.md`、`trades.csv`、`daily.csv`、`overlap.csv`。前向跟踪均使用当日最后一条 RANK 和未经复权的日线。CSV 提供买入日收盘、后续五个交易日 OHLC、隔夜、1/3/5 日收盘以及低开即开盘退出的净毛收益。逐期标记未到期和缺价，独立统计只计入全部 picks 均可定价的成熟篮子。S2 基准等权计入可定价的排序输入池成员。
- 重叠组合初始资金为样本最大 picks 数乘单股预算。每个交易日按净值的 `1/N` 计算等权投入目标，使用可用现金。到期仍在 picks 的仓位续持 N 日，其市值计入当天该股投入目标。持仓缺收盘价时保留近期估值并延迟卖出。净值含当前持仓和现金，双边换手用成交金额除以前日净资产。

默认成本预设通过 `SHADOW_COMMISSION_RATE`、`SHADOW_MIN_COMMISSION`、`SHADOW_STAMP_DUTY_SELL`、`SHADOW_TRANSFER_FEE`、`SHADOW_SLIPPAGE_BPS_BUY`、`SHADOW_SLIPPAGE_BPS_SELL`、`SHADOW_NOTIONAL_PER_STOCK` 配置。低成本预设采用万一佣金、零最低佣金和买卖各 2 bps 滑点，沿用相同印花税、过户费和预算。费用按每笔实际模拟成交金额计算。仓位采用连续股数，价格模型未包含整手、成交容量或公司行为调整。

离线校验可从本地克隆根目录运行以下命令，合成快照只写临时目录，四份结果写入指定输出目录。

```powershell
../py314/python.exe tools/shadow_tracker.py --synthetic --snapshots ../server_20261130/live_snapshots --prices ../server_20261130/prices.json --end 20261130 --output ../shadow_offline_20261212
```

## 前向积累两到三个月后的评估

- 以相同交易日配对评估排序净收益。对 S2 池和预先固定的普通个股等权样本，目标为日均超额均超过 +0.15%，且 t > 2。普通个股样本需要额外指定，当前报告内置 S2 池和两个指数基准。
- 固定排序权重、候选池与成本预设，比对最后一根完成 bar 和旧口径的收益差异，并检查 `last_bar_end_time` 覆盖到 14:55 的比例。单独研究 RANK_POST 的收盘集合竞价信息。
- 用同批成熟信号检验 3 日和 5 日持有相对隔夜是否显著改善，结合日均资金收益、重叠净值和换手。报告的普通配对 t 值用于初筛，长持有期信号共享收益日期，判断显著性时应考虑序列相关。
