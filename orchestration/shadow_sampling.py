"""Isolated pre-close sampling and post-close research snapshots."""
from datetime import datetime, time as wall_time
import logging
from queue import Empty, Queue
from threading import Event, Thread
import time

import pandas as pd

from data_provider.kline_provider import KlineProvider
from data_provider.tencent_fetcher import TencentFetcher
from screening.ranking_mode import rank_candidates

logger = logging.getLogger(__name__)


def completed_bars(frame, observed):
    if frame is None or frame.empty:
        return pd.DataFrame()
    column = next((name for name in ("datetime", "time") if name in frame), None)
    if column is None:
        return pd.DataFrame()
    # Both provider paths describe bars with the ending timestamp.
    ends = pd.to_datetime(frame[column])
    valid = (ends.dt.date == observed.date()) & (ends <= observed)
    return (frame.loc[valid].assign(bar_end=ends[valid])
            .sort_values("bar_end").drop_duplicates("bar_end"))


def volume_pct(frame, count):
    column = "volume" if "volume" in frame else "vol"
    if frame.empty or column not in frame:
        return None
    total = frame[column].sum()
    return float(frame[column].tail(count).sum() / total * 100) if total > 0 else None


def tail_metrics(frame, observed):
    completed = completed_bars(frame, observed)
    if completed.empty:
        return {}
    # Match the formal S2 legacy cutoff, while calculating the strict field
    # from every completed bar. Ascending end labels also exclude partial bars.
    cutoff = pd.Timestamp(observed).floor("5min")
    legacy = completed[completed["bar_end"] < cutoff]
    strict = KlineProvider.compute_late_metrics(completed)
    old = KlineProvider.compute_late_metrics(legacy)
    return {
        "last_5min_volume_pct": old["last_5min_volume_pct"],
        "last_bar_volume_pct": strict["last_bar_volume_pct"],
        "last_bar_end_time": completed["bar_end"].iloc[-1].isoformat(),
        "late_volume_ratio": strict["late_volume_ratio"],
    }


def _minute_samples(codes, cutoff):
    """Best-effort optional fields, collected alongside the primary quote and bar requests."""
    ready = Queue()
    stop = Event()

    def collect():
        try:
            provider = KlineProvider()
            for code in codes:
                if stop.is_set() or datetime.now() >= cutoff:
                    return
                try:
                    observed = datetime.now()
                    minute = completed_bars(provider.load_1min(code), observed)
                    recent = minute.tail(3)
                    if (len(recent) == 3
                            and recent["bar_end"].diff().dropna().eq(pd.Timedelta(minutes=1)).all()
                            and observed.replace(second=0, microsecond=0) == recent["bar_end"].iloc[-1]):
                        ready.put((code, volume_pct(minute, 3)))
                except Exception:
                    logger.warning("RANK 1-minute bars unavailable for %s", code, exc_info=True)
        except Exception:
            logger.warning("RANK 1-minute sampling failed", exc_info=True)

    Thread(target=collect, daemon=True).start()
    return ready, stop


def _sample(rows, cfg, config, index_history, trading_day, cutoff):
    provider = KlineProvider()
    codes = [row["code"] for row in rows]
    minute_samples = {}
    optional = _minute_samples(codes, cutoff) if config.rank_use_1min else None
    try:
        observed = datetime.now()
        bars = provider.load_5min_batch(codes)
        quotes = {quote.code: quote for quote in TencentFetcher().fetch_codes(codes)}
    finally:
        if optional:
            ready, stop = optional
            stop.set()
            while True:
                try:
                    code, value = ready.get_nowait()
                    minute_samples[code] = value
                except Empty:
                    break
    metrics = {}
    fresh_rows = []
    for row in rows:
        code = row["code"]
        quote = quotes.get(code)
        values = tail_metrics(bars.get(code), observed)
        if config.rank_use_1min:
            values["last_3min_volume_pct"] = minute_samples.get(code)
        metrics[code] = values
        refreshed = dict.fromkeys(("last_5min_volume_pct", "last_bar_volume_pct",
                                   "last_bar_end_time", "late_volume_ratio"))
        refreshed.update(values)
        if quote is not None:
            refreshed.update({field: getattr(quote, field) for field in (
                "price", "turnover", "turnover_rate", "volume", "vol_ratio", "change_pct",
                "limit_up", "is_st", "is_suspended",
            )})
        fresh_rows.append({**row, **refreshed, "rank_quote_fresh": quote is not None})
    eligible = [row for row in fresh_rows if row["rank_quote_fresh"] and row["last_bar_end_time"]]
    result = rank_candidates(eligible, cfg, decision_date=trading_day,
                             index_overnight_returns=index_history.copy())
    result["sample_count"] = len(eligible)
    if codes and not eligible:
        result["status"] = "data_failed"
    return result, fresh_rows, metrics


def run_final_shadow(rows, cfg, index_history, config, store, results, health, day, iteration):
    """Only this coordinator may publish. Late provider responses are discarded."""
    result, metrics = {"status": "empty_pool", "picks": []}, {}
    status = None
    decision_time = config.rank_final_time
    try:
        deadline = datetime.combine(day, wall_time.fromisoformat(config.decision_deadline))
        target = datetime.combine(day, wall_time.fromisoformat(decision_time))
        if datetime.now() >= deadline or target >= deadline:
            status = "deadline_skipped"
        elif rows:
            delay = (target - datetime.now()).total_seconds()
            if delay > 0:
                time.sleep(delay)
            remaining = (deadline - datetime.now()).total_seconds()
            if remaining <= 0:
                status = "deadline_skipped"
            else:
                responses = Queue(maxsize=1)

                def collect():
                    try:
                        responses.put((None, _sample(rows, cfg, config, index_history,
                                                     day.strftime("%Y%m%d"), deadline)))
                    except Exception as exc:
                        responses.put((exc, None))

                Thread(target=collect, daemon=True).start()
                try:
                    error, sample = responses.get(timeout=max(0, (deadline - datetime.now()).total_seconds()))
                    if datetime.now() >= deadline:
                        status = "deadline_timeout"
                    elif error:
                        raise error
                    else:
                        result, rows, metrics = sample
                except Empty:
                    status = "deadline_timeout"
    except Exception as exc:
        logger.warning("RANK final sampling failed", exc_info=True)
        result = {"status": "error", "error": str(exc), "picks": []}
    if status:
        logger.warning("RANK final sampling %s", status)
        result = {"status": status, "picks": []}
    try:
        if store is not None:
            store.write_stage_snapshot(
                trading_date=day.strftime("%Y%m%d"), stage="RANK", iteration=iteration,
                codes=[row["code"] for row in rows], quotes=rows, late_metrics=metrics,
                filter_result={"ranking_shadow": result,
                               "passed_codes": [pick["code"] for pick in result["picks"]]},
                data_quality={"data_health": health, "sample": "final"},
                decision_time=decision_time,
            )
    except Exception as exc:
        logger.warning("RANK snapshot failed", exc_info=True)
        result = {"status": "error", "error": str(exc), "picks": []}
    results["ranking_shadow"] = result


def record_post_close(store, observed, provider=None):
    try:
        if observed.time() < wall_time(15, 5):
            return {"status": "skipped"}
        day = observed.strftime("%Y%m%d")
        records = store.read_stage_snapshots(day, "RANK")
        if not records or not records[-1]["codes"]:
            return {"status": "empty_pool"}
        rank = records[-1]
        codes = rank["codes"]
        frames = (provider or KlineProvider()).load_5min_batch(codes)
        metrics = {}
        for code in codes:
            frame = completed_bars(frames.get(code), observed)
            value = None
            if (len(frame) == 48
                    and frame["bar_end"].iloc[-1].time() == wall_time(15, 0)):
                value = volume_pct(frame, 1)
            metrics[code] = {"close_bar_volume_pct": value}
        store.write_stage_snapshot(
            trading_date=day, stage="RANK_POST", iteration=rank["iteration"],
            codes=codes, late_metrics=metrics, decision_time=observed.isoformat(),
            data_quality={"rank_run_id": rank["run_id"], "rank_fetched_at": rank["fetched_at"]},
        )
        return {"status": "ok"}
    except Exception as exc:
        logger.warning("RANK_POST failed", exc_info=True)
        return {"status": "error", "error": str(exc)}
