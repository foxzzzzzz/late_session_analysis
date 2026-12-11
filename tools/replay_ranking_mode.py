"""离线比较原策略、注意力排除与 S2 影子排序。"""
import argparse
from collections import Counter
from dataclasses import replace
from datetime import datetime
from itertools import product
import json
import math
from pathlib import Path
import sys

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from data_provider.snapshot_store import SnapshotStore
from orchestration.data_health import DataHealthConfig, assess_s2_health, in_s2_window
from screening.attention_filter import AttentionFilterConfig
from screening.ranking_mode import RankingConfig, overnight_returns, rank_candidates
from tools.replay_attention_exclusion import (
    LAYERS, bar_price, excluded_pairs, fmt, last_snapshot, returns, t_stat, table,
)


ORIGINAL = "原策略"
EXCLUDED = "排除 OR 30%"
TAILS = {"last_5min_volume_pct": "旧窗口", "late_volume_ratio": "单根代理"}
RANKINGS = {
    f"Top{k} · {label} · 市场{'开' if market else '关'}":
        (RankingConfig(enabled=True, top_k=k, market_switch=market), field)
    for k, (field, label), market in product((3, 5, 10), TAILS.items(), (False, True))
}
DEFAULT_RANKING = "Top5 · 旧窗口 · 市场关"


def load_snapshots(root):
    store = SnapshotStore(root, run_id="replay")
    pools, members, details = {}, {}, {}
    for folder in sorted(root.iterdir()):
        day = folder.name
        if not (folder.is_dir() and len(day) == 8 and day.isascii() and day.isdigit()):
            continue
        s1 = last_snapshot(folder / "S1")
        if s1 is None:
            continue
        s4 = last_snapshot(folder / "S4")
        rows = store.read_stage_snapshots(day, "S2")
        s2 = rows[-1] if rows else {}
        final_run = [row for row in rows if row.get("run_id") == s2.get("run_id")]
        quotes = {quote["code"]: quote for quote in s2.get("quotes", [])}
        metrics = s2.get("late_metrics", {})
        passed = set(s2.get("filter_result", {}).get("passed_codes", []))
        quality = s2.get("data_quality", {})
        cfg = replace(DataHealthConfig(), window_end=s2.get("decision_time") or "14:55")
        times = [datetime.fromisoformat(row["fetched_at"]).time() for row in final_run]
        rounds = max((row["iteration"] for row in final_run), default=0)
        health = quality.get("data_health")
        if health is None:
            health = assess_s2_health(
                [metrics.get(code, {}) for code in quotes],
                rounds=rounds,
                in_window=any(in_s2_window(observed, cfg) for observed in times) if times else None,
                final_time=times[-1] if times else None,
                expected_count=len(s2.get("codes", [])),
                cfg=cfg,
            )
        pools[day] = {quote["code"]: quote for quote in s1["quotes"]}
        members[day] = {
            "S1": set(pools[day]),
            "S2": set(quotes).intersection(passed),
            "S4": {quote["code"] for quote in s4["quotes"]} if s4 is not None else set(),
        }
        details[day] = {
            "quotes": quotes,
            "s2_records": len(rows),
            "metrics_count": len(metrics),
            "fetched_at": times[-1].isoformat() if times else "—",
            "s1_fetched_at": s1["fetched_at"][11:19],
            "source": quality.get("data_source", "—"),
            "capital": quality.get("capital_data_date", "—"),
            "health": health,
        }
    return pools, members, details


def gross_returns(prices, days, next_days):
    return pd.DataFrame(
        {code: [returns(history.get("qfq", {}), day, next_days[day])[0] for day in days]
         for code, history in prices.items()},
        index=days, dtype=float,
    )


def membership_returns(selections, gross):
    return {day: gross.loc[day].reindex(sorted(codes)).dropna()
            for day, codes in selections.items()}


def daily_net(selections, priced, days, cost, *, cash):
    daily = {day: priced[day].mean() - cost for day in days if len(priced[day])}
    if cash:
        daily.update({day: 0.0 for day in days if not selections[day]})
    return pd.Series(daily, dtype=float).sort_index()


def summary(selections, priced, days, cost, benchmarks, *, cash):
    trades = pd.concat([priced[day] for day in days]) if days else pd.Series(dtype=float)
    net = trades - cost
    daily = daily_net(selections, priced, days, cost, cash=cash)
    excess = [(daily - benchmark.reindex(daily.index)).dropna() for benchmark in benchmarks]
    return (
        sum(bool(len(priced[day])) for day in days), len(daily), len(trades),
        sum(len(selections[day]) for day in days), fmt(trades.mean()), fmt(net.mean()),
        fmt(net.gt(0).mean() * 100 if len(net) else math.nan),
        fmt(daily.mean()), fmt(t_stat(daily)),
        *(item for series in excess for item in (fmt(series.mean()), fmt(t_stat(series)))),
    )


def write_summary(lines, keys, selections, priced, days, benchmarks, cost):
    rows = []
    for name in keys:
        for cash, label in ((True, "空仓 0"), (False, "仅出票")):
            rows.append((name, label, *summary(
                selections[name], priced[name], days, cost, benchmarks[name], cash=cash,
            )))
    table(lines, ("策略", "无票日", "交易日", "统计日", "有效股票次", "出票股票次",
                  "个股毛 %", "个股净 %", "净胜率 %", "按日净 %", "净 t",
                  "宽基超额 pp", "t", "中证1000超额 pp", "t", "S2池超额 pp", "t"), rows)


def write_health(lines, details, members, days, single_zero, failed_all):
    empty_metrics = sum(not details[day]["metrics_count"] for day in single_zero)
    combined = sum(details[day]["source"] == "tencent" and details[day]["capital"] == "today"
                   for day in single_zero)
    early_low = sum({"no_round_in_window", "low_late_metrics_coverage"}.issubset(
        details[day]["health"]["reasons"]) for day in single_zero)
    lines.extend((
        f"- 全部快照中有 {len(single_zero)} 个单轮且零通过日。{early_low} 日没有窗口内记录且尾盘覆盖率低于 50%，其中 {empty_metrics} 日的 late_metrics 整体为空。{combined} 日仍显示 data_source=tencent、capital_data_date=today，这两个标记反映量价行情与资金数据日期，无法证明 5 分钟线可用。",
        "- 现有 S2 循环进入后立即跑首轮，时间逻辑只检查截止点。L2 要求量能的配置下，缺失尾盘指标留下的 0 无法通过量能门槛。资金条件放宽仍保留量价要求。L2 零通过触发提前退出，因此这些日子未等到窗口内重试。快照缺少 5 分钟线请求状态和服务端错误，数据源失败、延迟及过早取数的贡献只能推测。",
        "- 默认最后一轮尾盘指标两字段至少一个为正才算覆盖。低于 50%、缺 S2、预期有股但无行情或超过截止后 60 秒完成宽限算故障。覆盖低于 80%、轮数少于两轮、没有窗口内记录或在宽限内完成会降级。宽限取默认轮询间隔，用于容纳截止前开始、刚过截止才落盘的轮次。旧快照覆盖以最后一轮 quotes 关联 late_metrics，缓存可能包含此前轮次的值。新管线健康只认该轮新计算的数据。",
    ))
    rows = []
    for day in sorted(set(single_zero) | set(failed_all)):
        info = details[day]
        health = info["health"]
        rows.append((day, "是" if day in days else "否", health["status"], health["rounds"],
                     info["fetched_at"], f'{health["covered"]}/{health["candidate_count"]}',
                     info["metrics_count"], len(members[day]["S2"]), info["source"], info["capital"],
                     "、".join(health["reasons"])))
    table(lines, ("快照日", "可评估", "健康", "末次运行轮数", "末条时间", "有效/候选",
                  "late_metrics条目", "S2通过", "行情源", "资金日期", "原因"), rows)


def build_report(root, prices, cost):
    pools, members, details = load_snapshots(root)
    calendar = sorted(prices["IDX_SH"]["raw"])
    next_days = dict(zip(calendar, calendar[1:]))
    days = [day for day in sorted(members) if day in next_days]
    if len(days) < 2:
        raise ValueError("至少需要两个有后续交易日的快照日")

    gross = gross_returns(prices, days, next_days)
    broad = gross.loc[:, ~gross.columns.str.startswith("IDX_")].mean(axis=1)
    zz1000 = gross["IDX_ZZ1000"]
    market = overnight_returns(prices["IDX_ZZ1000"]["qfq"], calendar)
    candidates = {day: set(details[day]["quotes"]) for day in days}
    candidate_gross = pd.Series({day: row.mean() for day, row in membership_returns(candidates, gross).items()})
    exclusions = excluded_pairs(pools, AttentionFilterConfig(enabled=True, quantile=0.30))
    original = {
        f"{mode} · {label}": {
            day: {code for code in members[day][stage]
                  if mode == ORIGINAL or (day, code) not in exclusions}
            for day in days
        }
        for mode in (ORIGINAL, EXCLUDED)
        for stage, label in LAYERS.items()
    }
    rank_selections = {name: {} for name in RANKINGS}
    rank_statuses = {name: Counter() for name in RANKINGS}
    failed = [day for day in days if details[day]["health"]["status"] == "failed"]
    clean = [day for day in days if day not in failed]
    for day in clean:
        quotes = list(details[day]["quotes"].values())
        for name, (cfg, field) in RANKINGS.items():
            result = rank_candidates(quotes, cfg, decision_date=day,
                                     index_overnight_returns=market, tail_field=field)
            rank_selections[name][day] = {row["code"] for row in result["picks"]}
            rank_statuses[name][result["status"]] += 1
            if result["market"] == "unavailable":
                rank_statuses[name]["market_unavailable"] += 1
    selections = original | rank_selections
    priced = {name: membership_returns(picks, gross) for name, picks in selections.items()}
    benchmarks = {
        name: (broad, zz1000, candidate_gross if name in RANKINGS else pd.Series(dtype=float))
        for name in selections
    }

    first, second = days[:len(days) // 2], days[len(days) // 2:]
    front = [day for day in first if day in clean]
    back = [day for day in second if day in clean]
    if not front or not back:
        raise ValueError("前后半段均需至少一个无数据故障的可评估日")

    def net_series(name, period, cash=True):
        return daily_net(selections[name], priced[name], period, cost, cash=cash)

    def broad_excess(name, period):
        daily = net_series(name, period)
        return (daily - broad.reindex(daily.index)).dropna()

    # 只使用训练段的空仓计零宽基超额选型。并列沿用网格顺序。
    chosen = max(RANKINGS, key=lambda name: broad_excess(name, front).mean())
    oos = broad_excess(chosen, back)
    reference = broad_excess(DEFAULT_RANKING, clean)
    s4 = f"{ORIGINAL} · S4 全部"
    excluded_s4 = f"{EXCLUDED} · S4 全部"
    failed_all = [day for day, info in details.items() if info["health"]["status"] == "failed"]
    single_zero = [day for day, info in details.items()
                   if info["s2_records"] == 1 and not members[day]["S2"]]
    zz_bars = prices["IDX_ZZ1000"]["qfq"]
    start_close = bar_price(zz_bars.get(days[0]), 1)
    end_close = bar_price(zz_bars.get(next_days[days[-1]]), 1)
    index_change = (end_close / start_close - 1) * 100 if start_close and end_close else math.nan

    lines = [
        "# S2 影子排序三方快照回放", "",
        f"- {len(details)} 个快照日中，{len(days)} 日符合交易日历且有下一交易日。健康判定识别出 {len(failed_all)} 个快照故障日，其中 {len(failed)} 日原本可计收益，排序统计剔除后剩 {len(clean)} 日。",
        f"- 在共同的 {len(clean)} 个无数据故障可评估日上，空仓计零时，原策略 S4 按日净收益为 {fmt(net_series(s4, clean).mean())}%，排除规则 S4 为 {fmt(net_series(excluded_s4, clean).mean())}%，默认 Top5 排序为 {fmt(net_series(DEFAULT_RANKING, clean).mean())}%。",
        f"- 默认 Top5 相对宽基个股超额为 {fmt(reference.mean())} 个百分点（t={fmt(t_stat(reference))}），同日宽基个股隔夜毛收益均值为 {fmt(broad.reindex(clean).mean())}%。",
        f"- 前半段按宽基超额选出「{chosen}」，后半段 {len(oos)} 个配对日按日净收益为 {fmt(net_series(chosen, back).mean())}%，宽基超额为 {fmt(oos.mean())} 个百分点（t={fmt(t_stat(oos))}）。其中实际成交 {len(net_series(chosen, back, cash=False))} 日。",
        "", "## 回放口径", "",
        f"- 用上证指数 raw 日期作为交易日历。按当日 qfq 收盘买入、下一交易日 qfq 开盘卖出，往返成本 {fmt(cost)} 个百分点。按日净收益和所有 t 值基于日内个股等权序列。个股毛、净均值和净胜率基于有效股票次。净胜定义为扣成本后严格大于零。",
        "- 取各阶段最后一条记录。S1 和 S4 采用快照 quotes，S2 通过取 passed_codes 与 quotes 交集。排除组在同日 S1 池应用生产版任一指标进入前 30% 的规则，再从各层移除这些代码。",
        "- 排序使用 S2 最后一轮全部 quotes、等权重及最小有效池 10。历史代理 late_volume_ratio 是最新单根 bar 相对午后基线的比值。市场开关读取中证1000截至决策日开盘的最近五个隔夜收益，均值低于 0 时空仓。",
        "- 空仓 0 是主口径。仅出票口径只统计有有效成交价的出票日。若出票缺价则剔除该股票次，当天全部出票均无有效价则该日收益缺失。历史缺少 S4 阶段时可见出票数记为 0。",
        "- 超额为策略日净收益减当日参照毛收益。宽基个股是价格文件中所有有当日两腿价格的非 IDX_* 个股等权组合。中证1000及完整 S2 候选池均按毛收益计算，以有共同收益的日期配对。空仓日仍减去当日参照收益。日序列不足两日或方差为零时，t 值记为 —。",
        "", "## 三方对比（共同可评估日）",
    ]
    write_summary(lines, selections, selections, priced, clean, benchmarks, cost)
    lines.extend(("", "## 原策略与排除规则（全可评估日，含故障日）"))
    write_summary(lines, original, selections, priced, days, benchmarks, cost)

    lines.extend(("", "## 前后半段与样本外", "",
                  f"以 {len(days)} 个可评估日按日期对半切分。前段 {first[0]} 至 {first[-1]}，后段 {second[0]} 至 {second[-1]}。剔除故障日后分别为 {len(front)} 和 {len(back)} 日。按前半段空仓计 0 的宽基超额均值选型，并列取网格中靠前者。"))
    rows = []
    for name in selections:
        row = [name]
        for period in (front, back):
            active = net_series(name, period, cash=False)
            series = net_series(name, period)
            excess = broad_excess(name, period)
            row.extend((len(active), fmt(active.mean()), fmt(series.mean()),
                        fmt(excess.mean()), fmt(t_stat(excess))))
        rows.append(row)
    table(lines, ("策略", "前段交易日", "前段仅出票净 %", "前段空仓计零净 %", "前段宽基超额 pp", "t",
                  "后段交易日", "后段仅出票净 %", "后段空仓计零净 %", "后段宽基超额 pp", "t"), rows)
    lines.extend(("", f"**锁定变体「{chosen}」的后半段结果**"))
    write_summary(lines, (chosen, s4, excluded_s4), selections, priced, back, benchmarks, cost)

    lines.extend(("", "## 按月", "", "使用共同可评估日。宽基超额和 t 使用空仓计零口径。"))
    rows = []
    for month in sorted({day[:6] for day in days}):
        period = [day for day in clean if day.startswith(month)]
        for name in selections:
            daily = net_series(name, period)
            excess = broad_excess(name, period)
            active = net_series(name, period, cash=False)
            rows.append((month, name, len(period), len(active), fmt(active.mean()), fmt(daily.mean()),
                         fmt(excess.mean()), fmt(t_stat(excess))))
    table(lines, ("月份", "策略", "可评估日", "交易日", "仅出票净 %", "空仓计零净 %", "宽基超额 pp", "t"), rows)

    lines.extend(("", "## 每日出票数与 S4 重合", "",
                  "出票分布按快照成员数统计，包含缺价股票。重合率是排序选股与原策略 S4 同日同股的次数，除以排序总出票股票次。"))
    rows = []
    for name, picks in selections.items():
        distribution = Counter(len(picks[day]) for day in clean)
        overlap = sum(len(picks[day] & members[day]["S4"]) for day in clean)
        count = sum(len(picks[day]) for day in clean)
        status = rank_statuses.get(name, {})
        rows.append((name, "、".join(f"{size} 只 × {n} 日" for size, n in sorted(distribution.items())),
                     f"{overlap}/{count}（{fmt(overlap / count * 100)}%）" if name in RANKINGS and count else "—",
                     status.get("small_pool", "—"), status.get("market_blocked", "—"),
                     status.get("market_unavailable", "—")))
    table(lines, ("策略", "实际出票数分布", "与原 S4 重合", "小池日", "市场关仓日", "指数缺失降级日"), rows)

    lines.extend(("", "## 数据故障分析", ""))
    write_health(lines, details, members, days, single_zero, failed_all)
    lines.extend(("", "### 原策略在可评估故障日的表现"))
    write_summary(lines, (f"{ORIGINAL} · {label}" for label in LAYERS.values()),
                  selections, priced, failed, benchmarks, cost)

    outside_calendar = [day for day in details if day not in calendar]
    no_exit = [day for day in details if day in calendar and day not in next_days]
    after_close = sum(details[day]["s1_fetched_at"] > "15:00:00" for day in days)
    lines.extend(("", "## 数据局限", "",
                  "- 典型末条快照在约 14:54。此时未完成 5 分钟 bar 被丢弃，旧窗口包含相邻两根 bar，尾盘指标实际覆盖约 14:40–14:50。该时点看不到 14:50 后及收盘集合竞价的成交，较晚的快照可能已纳入 14:55 bar。",
                  f"- 排序单独排除 {len(failed)} 个收益可评估故障日。未纳入收益评估的日历外快照为 {', '.join(outside_calendar) or '无'}，缺下一交易日为 {', '.join(no_exit) or '无'}。有 {after_close} 个可评估日的末条 S1 快照在 15:00 后，原策略和排除组保留这些快照成员。",
                  "- 回放范围限于 S1 快照池。S0、L1、K 线逻辑的改动无法重跑，后续筛选的补位也无法重现。历史 S2 利空、解禁、ST、停牌和连续涨停字段缺失时视为未知并跳过对应条件，涨停价仍按快照可见字段检查。S3 的利空和解禁信息无法完整回填。",
                  "- 排序指标方向来自同一批数据的样本内发现。前后半段能检验选型的时间顺序，仍需要线上影子模式前向验证。",
                  f"- 样本约四个月，期间中证1000按样本首日收盘到末笔卖出日收盘变动 {fmt(index_change)}%，只覆盖单一下跌行情。宽基个股范围受价格文件股票覆盖限制，收盘价假设也无法验证真实成交。"))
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
