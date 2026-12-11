from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from analysis.shadow_tracker import CostModel, LivePriceSource, PRESETS, track
from data_provider.snapshot_store import SnapshotStore
from orchestration import shadow_sampling as sampling


def bars(day, end, frequency="5min"):
    times = pd.date_range(f"{day} 09:35", f"{day} {end}", freq=frequency)
    times = times[(times.hour < 11) | ((times.hour == 11) & (times.minute <= 30))
                  | (times.hour > 13) | ((times.hour == 13) & (times.minute >= 5))]
    return pd.DataFrame({"datetime": times, "close": 10, "high": 10, "volume": 100})


def rank_record(day, picks):
    return {"trading_date": day, "codes": ["A", "B"], "filter_result": {
        "ranking_shadow": {"status": "ok", "picks": [{"code": code} for code in picks]},
    }}


def test_tracker_uses_market_days_gaps_and_actual_fees():
    sessions = ["20261126", "20261127", "20261130", "20261201", "20261202", "20261203"]
    source = Mock()
    source.get_daily_bars.return_value = {
        "A": dict(zip(sessions, [(10, 10, 10, 10), (9, 11, 11, 9), (12, 12, 12, 12),
                                (13, 13, 13, 13), (14, 14, 14, 14), (15, 15, 15, 15)])),
        "B": {day: (10, 10, 10, 10) for day in sessions},
        "IDX_ZZ1000": {day: (10, 10, 10, 10) for day in sessions},
    }
    records = {sessions[i]: rank_record(sessions[i], ["A"]) for i in [0, 1]}
    details, daily, overlap = track(records, source, sessions[-1])
    first = details[0]
    assert first["r_on"] == pytest.approx(-0.1)
    assert first["gap_rule"] == pytest.approx(-0.1)
    assert first["r_1c"] == pytest.approx(0.1)
    assert first["r_3c"] == pytest.approx(0.3)
    assert first["r_5c"] == pytest.approx(0.5)
    assert first["d2_date"] == "20261130"
    assert first["d1_high"] == 11 and first["d1_low"] == 9
    assert details[1]["r_5c_status"] == "未到期"
    assert details[1]["r_5c_default"] is None

    row = next(row for row in daily if row["day"] == sessions[0] and row["horizon"] == "r_1c")
    assert row["s2"] == pytest.approx(0.05)
    assert row["excess_default_s2"] == pytest.approx(row["net_default"] - 0.05)
    assert row["net_default"] < row["net_low_cost"] < row["gross"]

    renewal = next(row for row in overlap if row["day"] == sessions[1]
                   and row["preset"] == "default" and row["holding"] == 1)
    assert renewal["renewals"] == 1 and renewal["turnover"] == 0
    sale = next(row for row in overlap if row["day"] == sessions[2]
                and row["preset"] == "default" and row["holding"] == 1)
    assert sale["sell_amount"] > 0


def test_minimum_commission_and_buy_budget():
    shares, outflow = CostModel().buy(10, 1000)
    amount = shares * 10 * 1.0005
    assert outflow == pytest.approx(1000)
    assert outflow - amount == pytest.approx(5 + amount * 0.00001)
    assert CostModel().net_return(10, 10) < PRESETS["low_cost"].net_return(10, 10)


def test_live_source_with_mock_providers():
    provider = Mock()
    frame = pd.DataFrame({"datetime": ["2026-11-25", "2026-11-26"],
                          "open": [9, 10], "close": [10, 11], "high": [10, 12], "low": [8, 9]})
    provider.load_daily_batch.return_value = {"000001": frame}
    indices = Mock(return_value=frame)
    result = LivePriceSource(provider, indices).get_daily_bars(["000001", "IDX_HS300"],
                                                               "20261126", "20261130")
    assert result == {code: {"20261126": (10, 11, 12, 9)} for code in ["000001", "IDX_HS300"]}
    provider.load_daily_batch.assert_called_once_with(["000001"], bars=5)
    indices.assert_called_once_with("IDX_HS300", 5)


def test_final_metrics_and_post_close_separate(tmp_path):
    frame = bars("2026-11-27", "15:00")
    observed = datetime(2026, 11, 27, 14, 55, 40)
    values = sampling.tail_metrics(frame, observed)
    assert values["last_bar_end_time"] == "2026-11-27T14:55:00"
    assert values["last_5min_volume_pct"] == round(200 / 46, 2)
    assert values["last_bar_volume_pct"] == round(100 / 47, 2)

    store = SnapshotStore(tmp_path)
    record = dict(rank_record("20261127", ["A"]), stage="RANK", iteration=1)
    store.write_stage_snapshot(**record)
    provider = Mock()
    provider.load_5min_batch.return_value = {"A": frame, "B": frame.iloc[:-1]}
    assert sampling.record_post_close(store, observed, provider)["status"] == "skipped"
    assert sampling.record_post_close(store, datetime(2026, 11, 27, 15, 5), provider)["status"] == "ok"
    post = store.read_stage_snapshots("20261127", "RANK_POST")[-1]
    assert post["late_metrics"]["A"]["close_bar_volume_pct"] == pytest.approx(100 / 48)
    assert post["late_metrics"]["B"]["close_bar_volume_pct"] is None
    assert store.read_stage_snapshots("20261127", "RANK")[-1]["late_metrics"] == {}


@pytest.mark.parametrize(("target", "expected"), [("14:57", "deadline_skipped"), ("14:55", "error")])
def test_final_worker_marks_skip_and_error(monkeypatch, target, expected):
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 11, 27, 14, 55, 45)
    monkeypatch.setattr(sampling, "datetime", clock)
    sample = Mock(side_effect=RuntimeError("feed error"))
    monkeypatch.setattr(sampling, "_sample", sample)
    config = SimpleNamespace(rank_final_time=target, decision_deadline="14:56:30")
    store, results = Mock(), {}
    sampling.run_final_shadow([{"code": "A"}], None, {}, config, store, results, {},
                              date(2026, 11, 27), 1)
    assert results["ranking_shadow"]["status"] == expected
    assert store.write_stage_snapshot.call_args.kwargs["filter_result"]["ranking_shadow"]["status"] == expected
    assert sample.called == (expected == "error")


def test_final_worker_times_out_without_publishing_late_sample(monkeypatch):
    from queue import Empty

    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 11, 27, 14, 55, 45)
    monkeypatch.setattr(sampling, "datetime", clock)
    queue = Mock()
    queue.get.side_effect = Empty
    monkeypatch.setattr(sampling, "Queue", Mock(return_value=queue))
    monkeypatch.setattr(sampling, "Thread", Mock())
    config = SimpleNamespace(rank_final_time="14:55:40", decision_deadline="14:56:30")
    store, results = Mock(), {}
    sampling.run_final_shadow([{"code": "A"}], None, {}, config, store, results, {},
                              date(2026, 11, 27), 1)
    assert queue.get.call_args.kwargs["timeout"] == 45
    assert results["ranking_shadow"]["status"] == "deadline_timeout"
    assert store.write_stage_snapshot.call_count == 1

def test_final_sampler_refreshes_only_captured_codes(monkeypatch):
    from screening.ranking_mode import RankingConfig

    observed = datetime(2026, 11, 27, 14, 55, 40)
    frame = bars("2026-11-27", "15:00")
    clock = Mock(wraps=datetime)
    clock.now.return_value = observed
    monkeypatch.setattr(sampling, "datetime", clock)
    provider = Mock()
    provider.load_5min_batch.return_value = {"A": frame}
    monkeypatch.setattr(sampling, "KlineProvider", Mock(return_value=provider))
    # The pure tail calculation is already exercised separately.
    values = {
        "last_bar_end_time": "2026-11-27T14:55:00", "last_bar_volume_pct": 2.13,
    }
    monkeypatch.setattr(sampling, "tail_metrics", lambda bars, observed: values if bars is not None else {})
    quote = SimpleNamespace(code="A", price=11, turnover=100, turnover_rate=2,
                            volume=100, vol_ratio=1, change_pct=1, limit_up=12,
                            is_st=False, is_suspended=False)
    tencent = Mock()
    tencent.fetch_codes.return_value = [quote]
    monkeypatch.setattr(sampling, "TencentFetcher", Mock(return_value=tencent))
    cfg = RankingConfig(enabled=True, min_pool=1, use_strict_tail=True)
    original = [{"code": "A", "price": 10}, {"code": "B", "price": 9}]
    result, rows, metrics = sampling._sample(
        original, cfg, SimpleNamespace(rank_use_1min=False), {}, "20261127",
        datetime(2026, 11, 27, 14, 56, 30),
    )
    provider.load_5min_batch.assert_called_once_with(["A", "B"])
    tencent.fetch_codes.assert_called_once_with(["A", "B"])
    assert original == [{"code": "A", "price": 10}, {"code": "B", "price": 9}]
    assert rows[0]["price"] == 11 and rows[0]["rank_quote_fresh"]
    assert rows[1]["last_bar_volume_pct"] is None and not rows[1]["rank_quote_fresh"]
    assert result["picks"][0]["code"] == "A"
    assert metrics["A"]["last_bar_end_time"] == "2026-11-27T14:55:00"
