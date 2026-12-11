"""Daily shadow returns and cash-accounted overlapping portfolios."""
from dataclasses import dataclass
from datetime import datetime
import json
from math import isfinite, sqrt
from pathlib import Path
from statistics import fmean, stdev
from typing import Protocol

from data_provider.snapshot_store import SnapshotStore

INDEXES = {"zz1000": "IDX_ZZ1000", "hs300": "IDX_HS300"}
BENCHMARKS = ("s2", *INDEXES)
HORIZONS = {"r_on": (1, 0), "r_1c": (1, 1), "r_3c": (3, 1), "r_5c": (5, 1), "gap_rule": (1, None)}


class PriceSource(Protocol):
    def get_daily_bars(
        self, codes: list[str], start: str, end: str,
    ) -> dict[str, dict[str, tuple[float, float, float, float]]]: ...


class JsonPriceSource:
    def __init__(self, path):
        self.data = json.loads(Path(path).read_text(encoding="utf-8-sig"))

    def get_daily_bars(self, codes, start, end):
        return {
            code: {day: tuple(bar) for day, bar in self.data.get(code, {}).get("raw", {}).items()
                   if start <= day <= end}
            for code in codes
        }


class LivePriceSource:
    def __init__(self, provider=None, index_fetcher=None):
        if provider is None:
            from data_provider.kline_provider import KlineProvider
            provider = KlineProvider(cache_dir="data/kline_cache/shadow")
        if index_fetcher is None:
            from data_provider.http_kline import fetch_shadow_index_daily
            index_fetcher = fetch_shadow_index_daily
        self.provider = provider
        self.index_fetcher = index_fetcher

    def get_daily_bars(self, codes, start, end):
        days = (datetime.strptime(end, "%Y%m%d") - datetime.strptime(start, "%Y%m%d")).days + 1
        stocks = [code for code in codes if code not in INDEXES.values()]
        frames = self.provider.load_daily_batch(stocks, bars=days) if stocks else {}
        for code in INDEXES.values():
            if code in codes:
                frames[code] = self.index_fetcher(code, days)
        result = {}
        for code, frame in frames.items():
            if frame is None or frame.empty:
                continue
            result[code] = {
                day: (o, c, h, l)
                for t, o, c, h, l in frame[["datetime", "open", "close", "high", "low"]]
                .itertuples(index=False, name=None)
                if start <= (day := str(t)[:10].replace("-", "")) <= end
            }
        return result


@dataclass(frozen=True)
class CostModel:
    commission_rate: float = 0.00025
    min_commission: float = 5.0
    stamp_duty_sell: float = 0.0005
    transfer_fee: float = 0.00001
    slippage_bps_buy: float = 5.0
    slippage_bps_sell: float = 5.0
    notional_per_stock: float = 20_000.0

    def fees(self, amount, *, sell=False):
        if not amount:
            return 0.0
        return (max(self.min_commission, amount * self.commission_rate)
                + amount * (self.transfer_fee + (self.stamp_duty_sell if sell else 0)))

    def buy(self, price, budget):
        """Return shares and cash outflow including commission."""
        if budget <= self.min_commission:
            return 0.0, 0.0
        amount = min((budget - self.min_commission) / (1 + self.transfer_fee),
                     budget / (1 + self.transfer_fee + self.commission_rate))
        shares = amount / (price * (1 + self.slippage_bps_buy / 10_000))
        return shares, amount + self.fees(amount)

    def sell(self, price, shares):
        amount = price * shares * (1 - self.slippage_bps_sell / 10_000)
        return amount - self.fees(amount)

    def net_return(self, entry, exit_price):
        shares, cost = self.buy(entry, self.notional_per_stock)
        return self.sell(exit_price, shares) / cost - 1 if cost else None


PRESETS = {
    "default": CostModel(),
    "low_cost": CostModel(commission_rate=0.0001, min_commission=0,
                          slippage_bps_buy=2, slippage_bps_sell=2),
}


def latest_rank_records(root):
    store = SnapshotStore(root, run_id="shadow_tracker")
    if not store.root.exists():
        return {}
    records = {}
    for folder in sorted(store.root.iterdir()):
        day = folder.name
        if not folder.is_dir() or len(day) != 8 or not day.isascii() or not day.isdigit():
            continue
        rows = store.read_stage_snapshots(day, "RANK")
        if rows:
            records[day] = rows[-1]
    return records


def _price(bar, field):
    value = bar[field] if bar and len(bar) > field else None
    return value if isinstance(value, (int, float)) and isfinite(value) and value > 0 else None


def _mean(values):
    valid = [value for value in values if value is not None]
    return fmean(valid) if valid else None


def _returns(bars, day, forward):
    entry = _price(bars.get(day), 1)
    values = {}
    for name, (offset, field) in HORIZONS.items():
        bar = bars.get(forward[offset - 1]) if len(forward) >= offset else None
        if field is None:
            opening = _price(bar, 0)
            exit_price = (opening if opening < entry else _price(bar, 1)) if opening and entry else None
        else:
            exit_price = _price(bar, field)
        values[name] = (entry, exit_price)
    return values


def _gross(entry, exit_price):
    return exit_price / entry - 1 if entry and exit_price else None


def _independent(records, prices, calendar, costs):
    positions = {day: i for i, day in enumerate(calendar)}
    details, daily, selections = [], [], {}
    for day, record in sorted(records.items()):
        rank = record["filter_result"].get("ranking_shadow", {})
        picks = list(dict.fromkeys(pick["code"] for pick in rank.get("picks", [])))
        selections[day] = picks
        i = positions.get(day)
        forward = calendar[i + 1:i + 6] if i is not None else []
        pool = dict.fromkeys(record["codes"])

        def price_returns(code):
            return _returns(prices.get(code, {}), day, forward)

        pick_returns = {code: price_returns(code) for code in picks}
        pool_returns = {code: price_returns(code) for code in pool}
        index_returns = {name: price_returns(code) for name, code in INDEXES.items()}
        for code, exits in pick_returns.items():
            bars = prices.get(code, {})
            row = {"day": day, "code": code, "d_close": _price(bars.get(day), 1)}
            for offset in range(1, 6):
                target = forward[offset - 1] if len(forward) >= offset else None
                row[f"d{offset}_date"] = target
                for field, column in enumerate(("open", "close", "high", "low")):
                    row[f"d{offset}_{column}"] = _price(bars.get(target), field)
            for name, (entry, exit_price) in exits.items():
                row[name] = _gross(entry, exit_price)
                row[f"{name}_status"] = _maturity(i, forward, name, row[name])
                for cost, model in costs.items():
                    row[f"{name}_{cost}"] = model.net_return(entry, exit_price) if row[name] is not None else None
            details.append(row)

        for name in HORIZONS:
            nets = {}
            pairs = [exits[name] for exits in pick_returns.values()]
            available = sum(_gross(*pair) is not None for pair in pairs)
            for cost, model in costs.items():
                if available == len(picks) and picks:
                    nets[cost] = _mean(model.net_return(*pair) for pair in pairs)
                else:
                    nets[cost] = None
            pool_values = [_gross(*exits[name]) for exits in pool_returns.values()]
            benchmarks = {"s2": _mean(pool_values),
                          **{key: _gross(*exits[name]) for key, exits in index_returns.items()}}
            status = _maturity(i, forward, name, nets[next(iter(costs))]) if picks else "无选股"
            row = {"day": day, "horizon": name, "status": status, "rank_status": rank.get("status"),
                   "picks": len(picks), "priced_picks": available, "s2_pool": len(pool),
                   "priced_s2": sum(value is not None for value in pool_values),
                   "gross": _mean(_gross(*pair) for pair in pairs) if available == len(picks) else None,
                   **benchmarks}
            for cost, net in nets.items():
                row[f"net_{cost}"] = net
                for key, bench in benchmarks.items():
                    row[f"excess_{cost}_{key}"] = net - bench if net is not None and bench is not None else None
            daily.append(row)
    return details, daily, selections


def _maturity(index, forward, horizon, result):
    if index is None:
        return "缺交易日"
    if len(forward) < HORIZONS[horizon][0]:
        return "未到期"
    return "缺价格" if result is None else "已到期"


@dataclass
class Position:
    code: str
    shares: float
    due: int
    mark: float


def _overlap(selections, prices, calendar, holding, model, initial):
    cash, previous_nav = initial, initial
    positions = []
    for i, day in enumerate(calendar):
        picks = selections.get(day, [])
        closes = {code: _price(prices.get(code, {}).get(day), 1)
                  for code in set(picks).union(position.code for position in positions)}
        bought, sold, renewed, stale = 0.0, 0.0, 0, 0
        retained = []
        renewal_exposure = {}
        for position in positions:
            price = closes[position.code]
            if price is None:
                stale += 1
            else:
                position.mark = price
            if position.due <= i and position.code in picks:
                position.due = i + holding
                renewed += 1
                renewal_exposure[position.code] = (renewal_exposure.get(position.code, 0)
                                                   + position.mark * position.shares)
            if position.due <= i and price is not None:
                cash += model.sell(price, position.shares)
                sold += price * position.shares * (1 - model.slippage_bps_sell / 10_000)
            else:
                retained.append(position)
        positions = retained
        exposure = sum(position.mark * position.shares for position in positions)
        if picks:
            # A renewal occupies capital. In particular, fully invested portfolios
            # may be unable to fund all new picks without selling existing holdings.
            target = (cash + exposure) / holding / len(picks)
            budgets = {code: max(0, target - renewal_exposure.get(code, 0)) for code in picks}
            required = sum(budgets.values())
            scale = min(1, max(cash, 0) / required) if required else 0
            for code, budget in budgets.items():
                price = closes[code]
                if price is None:
                    continue
                shares, outflow = model.buy(price, budget * scale)
                if shares > 0:
                    cash -= outflow
                    bought += price * shares * (1 + model.slippage_bps_buy / 10_000)
                    positions.append(Position(code, shares, i + holding, price))
        nav = cash + sum(position.shares * position.mark for position in positions)
        yield {"day": day, "holding": holding, "nav": nav / initial,
               "net": nav / previous_nav - 1, "turnover": (bought + sold) / previous_nav,
               "buy_amount": bought, "sell_amount": sold, "renewals": renewed,
               "positions": len(positions), "stale_positions": stale, "cash": cash}
        previous_nav = nav


def track(records, source: PriceSource, end, costs=None):
    costs = PRESETS if costs is None else costs
    records = {day: record for day, record in records.items() if day <= end}
    if not records:
        return [], [], []
    start = min(records)
    codes = set(INDEXES.values())
    for record in records.values():
        codes.update(record["codes"])
        codes.update(pick["code"] for pick in record["filter_result"].get("ranking_shadow", {}).get("picks", []))
    prices = source.get_daily_bars(sorted(codes), start, end)
    index_days = set().union(*(prices.get(code, {}) for code in INDEXES.values()))
    calendar = sorted(day for day in (index_days or set().union(*prices.values())) if start <= day <= end)
    details, daily, selections = _independent(records, prices, calendar, costs)
    overlaps = []
    for cost, model in costs.items():
        initial = model.notional_per_stock * max((len(picks) for picks in selections.values()), default=0)
        for holding in (1, 3, 5):
            if initial > 0:
                overlaps.extend(dict(row, preset=cost) for row in
                                _overlap(selections, prices, calendar, holding, model, initial))
    return details, daily, overlaps


def paired_summary(values):
    values = [value for value in values if value is not None]
    average = _mean(values)
    deviation = stdev(values) if len(values) > 1 else 0
    return len(values), average, average * sqrt(len(values)) / deviation if deviation else None
