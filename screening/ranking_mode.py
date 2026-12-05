"""仅用决策时可见的候选字段计算影子排序。"""
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from decimal import Decimal
from math import isfinite
from numbers import Real
from statistics import fmean


@dataclass(frozen=True)
class RankingConfig:
    enabled: bool = False
    top_k: int = 5
    w_tail: float = 1.0
    w_turnover: float = 1.0
    w_vol_ratio: float = 1.0
    use_strict_tail: bool = False
    min_pool: int = 10
    market_switch: bool = False
    market_lookback: int = 5
    market_threshold: float = 0.0


def positive_metric(value):
    if isinstance(value, Real) and not isinstance(value, bool):
        if isfinite(value) and value > 0:
            return value
    return None


def overnight_returns(bars, calendar):
    """输入日期升序，bar 为 (open, close, ...)，收益按开盘日记账，单位为百分点。"""
    result = {}
    for previous, day in zip(calendar, calendar[1:]):
        close = positive_metric(bars.get(previous, (None, None))[1])
        opening = positive_metric(bars.get(day, (None, None))[0])
        result[day] = (opening / close - 1) * 100 if close is not None and opening is not None else None
    return result


def _market_sample(index_overnight_returns, cfg, decision_date):
    # 使用开盘日键，D-1 收盘至 D 开盘已知。
    days = sorted(day for day in index_overnight_returns if day <= decision_date)
    if cfg.market_lookback < 1 or len(days) < cfg.market_lookback or days[-1] != decision_date:
        return []
    sample = [index_overnight_returns[day] for day in days[-cfg.market_lookback:]]
    return sample if all(isinstance(value, Real) and isfinite(value) for value in sample) else []


def market_switch_allows(index_overnight_returns, cfg, *, decision_date):
    if not cfg.market_switch:
        return True
    sample = _market_sample(index_overnight_returns, cfg, decision_date)
    return not sample or fmean(sample) >= cfg.market_threshold


def _risk_checks(row):
    excluded, unknown = [], []
    for field in ("is_st", "is_suspended", "has_bad_news", "is_unlock_date"):
        value = row.get(field)
        if value is True:
            excluded.append(field)
        elif value is not False:
            unknown.append(field)
    price = positive_metric(row.get("price"))
    limit = positive_metric(row.get("limit_up"))
    if price is None or limit is None:
        unknown.append("at_limit_up")
    elif abs(Decimal(str(price)) - Decimal(str(limit))) < Decimal("0.005"):
        excluded.append("at_limit_up")
    streak = row.get("consecutive_limit_ups")
    if (isinstance(streak, Real) and not isinstance(streak, bool)
            and isfinite(streak) and streak >= 0):
        if streak > 1:
            excluded.append("consecutive_limit_ups")
    else:
        unknown.append("consecutive_limit_ups")
    return excluded, unknown


def _percentile(value, ordered, *, missing):
    if value is None:
        return missing
    # 与平均并列名次 / 有效样本数一致。
    return (bisect_left(ordered, value) + bisect_right(ordered, value) + 1) / (2 * len(ordered))


def rank_candidates(candidates, cfg, *, decision_date, index_overnight_returns=None,
                    tail_field=None):
    """排序和过滤均返回可审计的结果。tail_field 用于历史代理指标。"""
    tail = tail_field or ("last_bar_volume_pct" if cfg.use_strict_tail else "last_5min_volume_pct")
    result = {
        "status": "disabled",
        "tail_field": tail,
        "input_count": len(candidates),
        "eligible_count": 0,
        "market": "off",
        "picks": [],
        "excluded": {},
        "unknown_risks": {},
        "missing_metrics": {},
    }
    if not cfg.enabled:
        return result

    eligible = []
    for row in candidates:
        code = row["code"]
        excluded, unknown = _risk_checks(row)
        if unknown:
            result["unknown_risks"][code] = unknown
        if excluded:
            result["excluded"][code] = excluded
        else:
            eligible.append(row)
    result["eligible_count"] = len(eligible)
    fields = (tail, "turnover_rate", "vol_ratio")
    values = {
        row["code"]: [positive_metric(row.get(field)) for field in fields]
        for row in eligible
    }
    result["missing_metrics"] = {
        code: [field for field, value in zip(fields, metrics) if value is None]
        for code, metrics in values.items() if None in metrics
    }

    if cfg.market_switch:
        history = index_overnight_returns or {}
        if not _market_sample(history, cfg, decision_date):
            result.update(market="unavailable", market_reason="insufficient_index_history")
        elif not market_switch_allows(history, cfg, decision_date=decision_date):
            result.update(status="market_blocked", market="blocked")
            return result
        else:
            result["market"] = "allowed"
    if len(eligible) < cfg.min_pool:
        result["status"] = "small_pool"
        return result

    distributions = [sorted(v[i] for v in values.values() if v[i] is not None) for i in range(3)]
    weights = (cfg.w_tail, -cfg.w_turnover, -cfg.w_vol_ratio)
    scored = []
    for code, metrics in values.items():
        parts = {
            field: weight * _percentile(value, ordered, missing=missing)
            for field, weight, value, ordered, missing in
            zip(fields, weights, metrics, distributions, (0.0, 1.0, 1.0))
        }
        scored.append({"code": code, "score": sum(parts.values()), "components": parts})
    scored.sort(key=lambda row: (-row["score"], row["code"]))
    result.update(status="ok", picks=scored[:max(0, cfg.top_k)])
    return result
