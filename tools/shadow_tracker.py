"""Write forward tracking reports or reproduce the historical validation."""
import argparse
from collections import Counter
import csv
from datetime import datetime
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from analysis.shadow_tracker import (
    BENCHMARKS, HORIZONS, PRESETS, JsonPriceSource, LivePriceSource,
    latest_rank_records, paired_summary, track,
)
from data_provider.snapshot_store import SnapshotStore
from screening.ranking_mode import RankingConfig, rank_candidates


def synthetic_rank(source_root, destination):
    source = SnapshotStore(source_root, run_id="replay")
    output = SnapshotStore(destination, run_id="synthetic")
    cfg = RankingConfig(enabled=True)
    for folder in sorted(source.root.iterdir()):
        day = folder.name
        if not folder.is_dir() or len(day) != 8 or not day.isascii() or not day.isdigit():
            continue
        records = source.read_stage_snapshots(day, "S2")
        if not records:
            continue
        final = records[-1]
        result = rank_candidates(final["quotes"], cfg, decision_date=day)
        output.write_stage_snapshot(
            trading_date=day, stage="RANK", iteration=final["iteration"],
            codes=list(dict.fromkeys(quote["code"] for quote in final["quotes"])),
            quotes=final["quotes"], late_metrics=final["late_metrics"],
            filter_result={"ranking_shadow": result}, data_quality={"synthetic": True},
            fetched_at=final["fetched_at"], decision_time=final["decision_time"],
        )


def _csv(path, rows, fallback):
    fields = list(dict.fromkeys(key for row in rows for key in row)) or fallback
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def _pct(value):
    return "—" if value is None else f"{value:.3%}"


def markdown(records, daily, overlap, costs, end, synthetic=False):
    title = "# 影子跟踪离线口径检查" if synthetic else "# 影子模式前向收益跟踪"
    lines = [title, ""]
    if synthetic:
        lines.extend([
            "本报告为历史数据复算的口径检查，前向收益需要从实盘 RANK 快照另行积累。",
            "逐日取最后一条历史 S2，用旧口径尾盘成交额占比、Top 5、关闭市场门控生成合成 RANK。",
            "该样本无法验证 14:55 完整 bar 的采样覆盖或收盘集合竞价时点的成交可得性。", "",
        ])
    statuses = Counter(record["filter_result"].get("ranking_shadow", {}).get("status", "unknown")
                       for record in records.values() if record["trading_date"] <= end)
    sample_dates = sorted(day for day in records if day <= end)
    dates = f"{sample_dates[0]} 至 {sample_dates[-1]}" if sample_dates else "无"
    missing_days = [row["day"] for row in daily
                    if row["horizon"] == "r_on" and row["status"] == "缺交易日"]
    calendar_note = ("有选股且缺价格日历的信号日 " + "、".join(missing_days) + "，已排除。"
                     if missing_days else "")
    lines.extend([
        f"截至 {end}。RANK 日期 {dates}，共 {sum(statuses.values())} 天。"
        + "、".join(f"{key} {count} 天" for key, count in sorted(statuses.items())),
        calendar_note,
        "",
        "独立持有按信号日归属。毛基准采用同日完整 S2 排序输入池中的可定价成分等权，以及中证1000、沪深300。",
        "策略整篮子已到期且有价格时纳入，超额只用与各基准都有收益的日期。t 为配对超额的普通样本 t 值。",
        "",
        "## 每日独立组合",
        "",
        "| 退出 | 成本 | 到期天数 | 未到期 | 平均净收益 | S2 超额 / t | 中证1000 超额 / t | 沪深300 超额 / t |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for horizon in HORIZONS:
        rows = [row for row in daily if row["horizon"] == horizon]
        pending = sum(row["status"] == "未到期" for row in rows)
        for preset in costs:
            n, net, _ = paired_summary(row[f"net_{preset}"] for row in rows)
            comparisons = []
            for benchmark in BENCHMARKS:
                count, excess, t = paired_summary(row[f"excess_{preset}_{benchmark}"] for row in rows)
                t_text = "—" if t is None else f"{t:.2f}"
                comparisons.append(f"{_pct(excess)} / {t_text}（{count} 天）" if count else "—")
            lines.append("| " + " | ".join([horizon, preset, str(n), str(pending), _pct(net), *comparisons]) + " |")
    lines.extend([
        "", "## 重叠组合", "",
        "余额与持仓按交易日收盘记账。续持和缺价持仓按最近可用收盘价估值，期末按市值计入尚未卖出的持仓。",
        "换手按双边成交金额除以前一交易日净资产，均值包含无交易日。",
        "",
        "| 持有 | 成本 | 交易日数 | 期末净值 | 累计净收益 | 日均净收益 | 日均换手 | 续持笔数 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for holding in (1, 3, 5):
        for preset in costs:
            rows = [row for row in overlap if row["holding"] == holding and row["preset"] == preset]
            if not rows:
                lines.append(f"| {holding} 日 | {preset} | 0 | — | — | — | — | 0 |")
                continue
            count, net, _ = paired_summary(row["net"] for row in rows)
            _, turnover, _ = paired_summary(row["turnover"] for row in rows)
            nav = rows[-1]["nav"]
            renewals = sum(row["renewals"] for row in rows)
            lines.append(f"| {holding} 日 | {preset} | {count} | {nav:.4f} | {_pct(nav - 1)} | "
                         f"{_pct(net)} | {_pct(turnover)} | {renewals} |")
    lines.extend(["", "## 成本参数", "",
                  "| 预设 | 佣金 | 最低佣金 | 卖出印花税 | 过户费 | 买/卖滑点 bps | 单股金额 |",
                  "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"])
    for preset, cost in costs.items():
        lines.append(f"| {preset} | {_pct(cost.commission_rate)} | {cost.min_commission:g} | "
                     f"{_pct(cost.stamp_duty_sell)} | {_pct(cost.transfer_fee)} | "
                     f"{cost.slippage_bps_buy:g}/{cost.slippage_bps_sell:g} | {cost.notional_per_stock:g} |")
    return "\n".join(lines) + "\n"


def write_report(root, source, output, end, *, costs=None, synthetic=False):
    costs = PRESETS if costs is None else costs
    records = latest_rank_records(root)
    details, daily, overlap = track(records, source, end, costs)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    _csv(output / "trades.csv", details, ["day", "code"])
    _csv(output / "daily.csv", daily, ["day", "horizon", "status"])
    _csv(output / "overlap.csv", overlap, ["day", "holding", "preset", "nav"])
    report = output / "report.md"
    report.write_text(markdown(records, daily, overlap, costs, end, synthetic), encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshots", type=Path, required=True)
    prices = parser.add_mutually_exclusive_group(required=True)
    prices.add_argument("--prices", type=Path)
    prices.add_argument("--live", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--end", default=datetime.now().strftime("%Y%m%d"))
    parser.add_argument("--synthetic", action="store_true", help="从历史 S2 生成临时合成 RANK")
    args = parser.parse_args()
    if args.synthetic and not args.prices:
        parser.error("--synthetic requires --prices")
    if args.live:
        from orchestration.config import SystemConfig
        source = LivePriceSource()
        costs = SystemConfig().get_shadow_costs()
    else:
        source, costs = JsonPriceSource(args.prices), PRESETS
    if args.synthetic:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="synthetic_rank_", dir=args.output.parent) as temporary:
            synthetic_rank(args.snapshots, temporary)
            report = write_report(temporary, source, args.output, args.end, costs=costs, synthetic=True)
    else:
        report = write_report(args.snapshots, source, args.output, args.end, costs=costs)
    print(report)


if __name__ == "__main__":
    main()
