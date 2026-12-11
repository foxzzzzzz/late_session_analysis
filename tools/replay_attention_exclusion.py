"""离线回放 S1 注意力排除规则，并生成 Markdown 报告。"""
import argparse
import json
import math
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from screening.attention_filter import AttentionFilterConfig, apply_attention_exclusion


LAYERS = {"S1": "S1 池", "S2": "S2 通过", "S4": "S4 全部"}
INDEXES = {"IDX_ZZ1000": "中证1000", "IDX_HS300": "沪深300"}
BASELINE = "基线"
VARIANTS = {
    f"{label} {quantile:.0%}": AttentionFilterConfig(
        enabled=True,
        quantile=quantile,
        use_turnover_rate=use_turnover,
        use_vol_ratio=use_ratio,
    )
    for label, use_turnover, use_ratio in (
        ("仅换手率", True, False),
        ("仅量比", False, True),
        ("两者 OR", True, True),
    )
    for quantile in (0.10, 0.20, 0.30)
}


def last_snapshot(stage_dir):
    path = max(stage_dir.glob("*.jsonl"), default=None)
    if path is None:
        return None
    last_line = None
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                last_line = line
    return json.loads(last_line) if last_line is not None else None


def load_memberships(root):
    pools = {}
    members = {}
    after_close = []
    day_dirs = sorted(
        path for path in root.iterdir()
        if path.is_dir() and len(path.name) == 8 and path.name.isascii() and path.name.isdigit()
    )
    for day_dir in day_dirs:
        day = day_dir.name
        s1 = last_snapshot(day_dir / "S1")
        if s1 is None:
            continue
        if s1["fetched_at"][11:19] > "15:00:00":
            after_close.append(day)
        pools[day] = {quote["code"]: quote for quote in s1["quotes"]}
        members[day] = {"S1": set(pools[day])}
        s2 = last_snapshot(day_dir / "S2")
        if s2 is not None:
            s2_codes = {quote["code"] for quote in s2["quotes"]}
            members[day]["S2"] = s2_codes.intersection(s2["filter_result"]["passed_codes"])
        s4 = last_snapshot(day_dir / "S4")
        if s4 is not None:
            members[day]["S4"] = {q["code"] for q in s4["quotes"]}
    return pools, members, after_close, len(day_dirs)


def bar_price(bar, index):
    value = bar[index] if bar is not None and len(bar) > index else None
    return value if value is not None and math.isfinite(value) and value > 0 else None


def returns(qfq, day, next_day):
    current_close = bar_price(qfq.get(day), 1)
    next_bar = qfq.get(next_day)
    next_open = bar_price(next_bar, 0)
    next_close = bar_price(next_bar, 1)
    if current_close is None or next_open is None:
        return None, None, next_open is None
    gross_open = (next_open / current_close - 1) * 100
    gross_close = (next_close / current_close - 1) * 100 if next_close is not None else None
    return gross_open, gross_close, False


def price_memberships(members, prices, next_days, cost):
    rows = []
    for day, layers in members.items():
        for layer, codes in layers.items():
            for code in sorted(codes):
                gross_open, gross_close, missing_next_open = returns(
                    prices.get(code, {}).get("qfq", {}), day, next_days.get(day)
                )
                rows.append((day, layer, code, gross_open, gross_close, missing_next_open))
    frame = pd.DataFrame(rows, columns=[
        "day", "layer", "code", "gross_open", "gross_close", "missing_next_open",
    ])
    frame["net_open"] = frame["gross_open"].astype(float) - cost
    frame["net_close"] = frame["gross_close"].astype(float) - cost
    return frame


def excluded_pairs(pools, cfg):
    excluded = set()
    for day, quotes in pools.items():
        contexts = [
            SimpleNamespace(code=code, turnover_rate=quote.get("turnover_rate"),
                            vol_ratio=quote.get("vol_ratio"), data_quality_flags={})
            for code, quote in quotes.items()
        ]
        kept_codes = {ctx.code for ctx in apply_attention_exclusion(contexts, cfg)}
        excluded.update((day, code) for code in quotes.keys() - kept_codes)
    return excluded


def t_stat(series):
    if len(series) < 2 or series.nunique() < 2:
        return math.nan
    return series.mean() * math.sqrt(len(series)) / series.std()


def daily_return(frame):
    return frame.groupby("day")["net_open"].mean()


def best_s1_variant(paired, days):
    means = pd.Series({name: paired[name, "S1"].reindex(days).mean() for name in VARIANTS}).dropna()
    if means.empty:
        raise ValueError("没有可用于选择 S1 最优变体的配对收益")
    return means.idxmax()


def fmt(value):
    return f"{value:.3f}" if math.isfinite(value) else "—"


def table(lines, headers, rows):
    lines.extend(("", f"| {' | '.join(headers)} |", f"| {' | '.join(['---'] * len(headers))} |"))
    lines.extend(f"| {' | '.join(map(str, row))} |" for row in rows)


def build_report(root, prices, cost):
    pools, members, after_close, snapshot_days = load_memberships(root)
    calendar = sorted(prices["IDX_SH"]["raw"])
    next_days = dict(zip(calendar, calendar[1:]))
    rows = price_memberships(members, prices, next_days, cost)
    membership_pairs = pd.MultiIndex.from_frame(rows[["day", "code"]])
    selected_rows = {BASELINE: rows}
    for name, cfg in VARIANTS.items():
        selected_rows[name] = rows[~membership_pairs.isin(excluded_pairs(pools, cfg))]

    valid = {name: frame.dropna(subset=["net_open"]) for name, frame in selected_rows.items()}
    daily = {
        (name, layer): daily_return(frame[frame["layer"].eq(layer)])
        for name, frame in valid.items()
        for layer in LAYERS
    }
    days = list(daily[BASELINE, "S1"].index)
    if len(days) < 2:
        raise ValueError("回放至少需要两个有有效 S1 收益的交易日")
    first, second = days[:len(days) // 2], days[len(days) // 2:]
    paired = {
        (name, layer): (daily[name, layer] - daily[BASELINE, layer]).dropna()
        for name in valid
        for layer in LAYERS
    }
    best = best_s1_variant(paired, days)
    chosen = best_s1_variant(paired, first)
    oos = {layer: paired[chosen, layer].reindex(second).dropna() for layer in LAYERS}
    missing_open = int(rows["missing_next_open"].sum())
    missing_current = int(rows["net_open"].isna().sum()) - missing_open
    best_s1 = paired[best, "S1"]
    lines = [
        "# S1 注意力排除快照回放",
        "",
        f"- 全样本按 S1 配对超额排序，「{best}」居首。{len(best_s1)} 个配对日平均超额为 {fmt(best_s1.mean())} 个百分点，t 值为 {fmt(t_stat(best_s1))}。S1 按日净收益从 {fmt(daily[BASELINE, 'S1'].mean())}% 升至 {fmt(daily[best, 'S1'].mean())}%。",
        f"- 同一全样本变体在 S2 通过和 S4 全部的配对超额分别为 {fmt(paired[best, 'S2'].mean())} 和 {fmt(paired[best, 'S4'].mean())} 个百分点，t 值分别为 {fmt(t_stat(paired[best, 'S2']))} 和 {fmt(t_stat(paired[best, 'S4']))}。S4 基线有 {len(daily[BASELINE, 'S4'])} 个收益日，其中 {len(paired[best, 'S4'])} 日可配对。",
        f"- 前半段选中「{chosen}」。后半段 S1、S2、S4 配对超额分别为 {fmt(oos['S1'].mean())}、{fmt(oos['S2'].mean())}、{fmt(oos['S4'].mean())} 个百分点，S1 样本外 t 值为 {fmt(t_stat(oos['S1']))}。",
        f"- 快照有 {snapshot_days} 个日期目录，其中 {len(pools)} 日有 S1 记录，{len(days)} 日有有效 S1 隔夜收益。三层合计剔除 {missing_open} 笔缺少次日开盘价或下一交易日的样本，另剔除 {missing_current} 笔买入收盘价无效的样本。",
        "",
        "## 回放口径",
        "",
        f"- 取各日各阶段按文件名排序的最后一个 JSONL 文件中的最后一条记录。S1 用全部 quotes，S2 取 quotes 与 passed_codes 的交集，S4 取全部 quotes。评估从有 S1 记录的日期开始，S1 中有 {len(after_close)} 日的最后一条记录在 15:00 后生成。",
        "- 在完整 S1 池上调用生产筛选，再按成员关系从各层移除同日同代码。未重跑 L2/L3/L4，忽略 L2 最低通过数放宽和 L4 Top30 补位等二阶影响。收盘价仅用于模拟成交。",
        f"- 用上证指数 raw 日期作为交易日历，以当日 qfq 收盘价买入、下一交易日 qfq 开盘价卖出，扣除往返成本 {fmt(cost)} 个百分点。次日收盘净均值为有效隔夜样本中另有次日收盘价者的等权均值。",
        "- 按日等权先在日内对个股取均值，再对交易日取均值。配对超额以同一层基线为参照，只在双方均有收益的日期上计算。t 值使用日序列的样本标准差，样本不足两日或零方差时记为 —。剔除比例以该层全部快照股票次为分母，在价格缺失剔除之前计算。",
        "",
        "## 网格回放",
    ]
    grid = []
    for layer, label in LAYERS.items():
        base_count = len(rows[rows["layer"].eq(layer)])
        for name, frame in valid.items():
            trades = frame[frame["layer"].eq(layer)]
            portfolio = daily[name, layer]
            excess = paired[name, layer]
            removals = base_count - int(selected_rows[name]["layer"].eq(layer).sum())
            grid.append((
                label, name, len(portfolio), len(trades),
                fmt(trades["gross_open"].mean()), fmt(trades["net_open"].mean()),
                fmt(trades["net_open"].gt(0).mean() * 100),
                fmt(portfolio.mean()), fmt(t_stat(portfolio)),
                len(excess), fmt(excess.mean()), fmt(t_stat(excess)),
                fmt(removals / base_count * 100 if base_count else math.nan),
                fmt(trades["net_close"].mean()),
            ))
    table(lines, (
        "层级", "变体", "交易日", "股票次", "毛均值 %", "净均值 %", "净胜率 %",
        "按日净 %", "净 t", "配对日", "配对超额 pp", "超额 t", "剔除 %", "次日收盘净 %",
    ), grid)

    lines.extend(("", "## 前后半段与样本外", "",
                  f"按有有效 S1 隔夜收益的交易日排序对半切分。前半段 {first[0]} 至 {first[-1]}（{len(first)} 日），后半段 {second[0]} 至 {second[-1]}（{len(second)} 日）。"))
    split = []
    for layer, label in LAYERS.items():
        for name in VARIANTS:
            front, back = (paired[name, layer].reindex(period).dropna() for period in (first, second))
            split.append((label, name, len(front), fmt(front.mean()), fmt(t_stat(front)),
                          len(back), fmt(back.mean()), fmt(t_stat(back))))
    table(lines, ("层级", "变体", "前半配对日", "前半超额 pp", "前半 t",
                  "后半配对日", "后半超额 pp", "后半 t"), split)

    lines.extend(("", f"只按前半段 S1 配对超额选中 **{chosen}**。下表双方按日净收益均使用同一组后半段配对日。"))
    table(lines, ("层级", "后半配对日", "基线按日净 %", "选中变体按日净 %", "配对超额 pp", "超额 t"), (
        (label, len(oos[layer]), fmt(daily[BASELINE, layer].reindex(oos[layer].index).mean()),
         fmt(daily[chosen, layer].reindex(oos[layer].index).mean()),
         fmt(oos[layer].mean()), fmt(t_stat(oos[layer])))
        for layer, label in LAYERS.items()
    ))

    lines.extend(("", f"## S1 分月对比（基线与「{chosen}」）"))
    monthly = []
    for month in sorted({day[:6] for day in days}):
        month_days = [day for day in days if day.startswith(month)]
        excess = paired[chosen, "S1"].reindex(month_days).dropna()
        monthly.append((
            f"{month[:4]}-{month[4:]}", len(excess),
            fmt(daily[BASELINE, "S1"].reindex(excess.index).mean()),
            fmt(daily[chosen, "S1"].reindex(excess.index).mean()),
            fmt(excess.mean()), fmt(t_stat(excess)),
        ))
    table(lines, ("月份", "配对日", "基线按日净 %", "选中变体按日净 %", "配对超额 pp", "超额 t"), monthly)

    lines.extend(("", "## 同期指数与价格覆盖", "",
                  "指数以有有效 S1 隔夜收益的交易日为参照，使用前复权收盘到次日开盘毛收益。"))
    indexes = []
    for code, name in INDEXES.items():
        qfq = prices.get(code, {}).get("qfq", {})
        series = pd.Series(
            [returns(qfq, day, next_days.get(day))[0] for day in days], dtype=float
        ).dropna()
        indexes.append((name, len(series), fmt(series.mean())))
    table(lines, ("指数", "交易日", "隔夜毛均值 %"), indexes)

    coverage = []
    for layer, label in LAYERS.items():
        frame = rows[rows["layer"].eq(layer)]
        priced = valid[BASELINE][valid[BASELINE]["layer"].eq(layer)]
        bad_next = int(frame["missing_next_open"].sum())
        coverage.append((label, sum(layer in layers for layers in members.values()),
                         len(frame), len(priced), bad_next, len(frame) - len(priced) - bad_next,
                         int(priced["net_close"].isna().sum())))
    table(lines, ("层级", "快照日", "原始股票次", "有效隔夜股票次", "缺次日开盘或下一交易日",
                  "其余缺买入收盘价", "有效隔夜中缺次日收盘价"), coverage)
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshots", type=Path, required=True)
    parser.add_argument("--prices", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cost", type=float, default=0.20, help="往返成本，单位为百分点")
    args = parser.parse_args()
    if not math.isfinite(args.cost) or args.cost < 0:
        parser.error("--cost 必须是非负有限数值")
    with args.prices.open(encoding="utf-8") as stream:
        prices = json.load(stream)
    report = build_report(args.snapshots, prices, args.cost)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(report, encoding="utf-8")
    print(args.out)


if __name__ == "__main__":
    main()
