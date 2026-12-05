from dataclasses import replace
from datetime import time

import pandas as pd
import pytest

from data_provider import http_kline
from data_provider.kline_provider import KlineProvider
from orchestration.config import SystemConfig
from orchestration.data_health import assess_s2_health, in_s2_window, DataHealthConfig
from screening.ranking_mode import RankingConfig, market_switch_allows, rank_candidates


def candidate(code, tail, turnover, ratio, **risk):
    return {"code": code, "last_5min_volume_pct": tail, "turnover_rate": turnover,
            "vol_ratio": ratio, "price": 10.0, "limit_up": 11.0, **risk}


def rank(rows, cfg):
    return rank_candidates(rows, cfg, decision_date="20261130")


def test_score_direction_and_weights():
    rows = [candidate("A", 5, 2, 2), candidate("B", 10, 3, 3)]
    cfg = RankingConfig(enabled=True, min_pool=2, top_k=1)
    result = rank(rows, cfg)
    assert [pick["code"] for pick in result["picks"]] == ["A"]
    assert result["picks"][0]["components"] == {
        "last_5min_volume_pct": 0.5, "turnover_rate": -0.5, "vol_ratio": -0.5,
    }
    heavier = rank(rows, replace(cfg, w_tail=3))
    assert [pick["code"] for pick in heavier["picks"]] == ["B"]
    assert heavier["picks"][0]["score"] == 1


def test_strict_tail_missing_penalty_and_ties():
    cfg = RankingConfig(enabled=True, min_pool=1, use_strict_tail=True)
    rows = [
        candidate("B", 100, 1, 1, last_bar_volume_pct=5),
        candidate("A", 1, 1, 1, last_bar_volume_pct=5),
        candidate("C", 100, 0, float("nan")),
    ]
    result = rank(rows, cfg)
    assert [pick["code"] for pick in result["picks"]] == ["A", "B", "C"]
    assert result["missing_metrics"]["C"] == ["last_bar_volume_pct", "turnover_rate", "vol_ratio"]
    assert result["picks"][-1]["score"] == -2


def test_risk_filtering_and_small_pool():
    rows = [
        candidate("st", 10, 2, 1, is_st=True),
        candidate("halt", 10, 2, 1, is_suspended=True),
        candidate("limit", 10, 2, 1),
        candidate("border", 10, 2, 1),
        candidate("news", 10, 2, 1, has_bad_news=True),
        candidate("unlock", 10, 2, 1, is_unlock_date=True),
        candidate("streak", 10, 2, 1, consecutive_limit_ups=2),
    ]
    rows[2]["price"] = 10.996
    rows[3]["price"] = 10.995
    cfg = RankingConfig(enabled=True, min_pool=1)
    result = rank(rows, cfg)
    assert result["excluded"] == {
        "st": ["is_st"], "halt": ["is_suspended"], "limit": ["at_limit_up"],
        "news": ["has_bad_news"], "unlock": ["is_unlock_date"], "streak": ["consecutive_limit_ups"],
    }
    assert [pick["code"] for pick in result["picks"]] == ["border"]
    assert "has_bad_news" in result["unknown_risks"]["border"]
    assert rank(rows, replace(cfg, min_pool=2))["status"] == "small_pool"
    assert rank(rows, RankingConfig())["status"] == "disabled"


def test_market_switch_uses_opening_day_and_ignores_future():
    cfg = RankingConfig(enabled=True, min_pool=1, market_switch=True, market_lookback=2)
    day = "20261127"
    history = {"20261126": -2, day: 1, "20261130": 10}
    assert not market_switch_allows(history, cfg, decision_date=day)
    result = rank_candidates([candidate("A", 1, 1, 1)], cfg, decision_date=day,
                             index_overnight_returns=history)
    assert result["status"] == "market_blocked"
    history[day] = 2
    assert market_switch_allows(history, cfg, decision_date=day)
    result = rank_candidates([candidate("A", 1, 1, 1)], cfg, decision_date=day,
                             index_overnight_returns={"20261126": -2, "20261130": 10})
    assert result["market"] == "unavailable"
    assert result["market_reason"] == "insufficient_index_history"
    assert result["status"] == "ok"


def test_zz1000_daily_fetch_is_cut_at_decision_date(monkeypatch):
    def fake_fetch(symbol, scale, bars):
        assert (symbol, scale, bars) == ("sh000852", 240, 4)
        return pd.DataFrame({
            "datetime": pd.to_datetime(["20261125", "20261126", "20261127", "20261130"]),
            "open": [100, 101, 98, 1000], "close": [100, 100, 100, 1000],
        })

    monkeypatch.setattr(http_kline, "_fetch", fake_fetch)
    assert http_kline.fetch_zz1000_overnight(2, "20261127") == pytest.approx({
        "20261126": 1.0, "20261127": -2.0,
    })


@pytest.mark.parametrize("covered,rounds,observed,expected,reasons", [
    (10, 2, time(14, 54), "ok", set()),
    (6, 1, time(14, 45), "degraded",
     {"partial_late_metrics_coverage", "few_rounds", "no_round_in_window"}),
    (4, 2, time(14, 54), "failed", {"low_late_metrics_coverage"}),
    (10, 2, time(14, 56), "degraded", {"final_round_after_window"}),
    (10, 2, time(14, 56, 1), "failed", {"final_round_after_grace"}),
])
def test_data_health(covered, rounds, observed, expected, reasons):
    cfg = DataHealthConfig()
    candidates = [{"late_volume_ratio": 1.0}] * covered + [{}] * (10 - covered)
    result = assess_s2_health(candidates, rounds=rounds,
                             in_window=in_s2_window(observed, cfg) or rounds > 1,
                             final_time=observed, expected_count=10, cfg=cfg)
    assert result["status"] == expected
    assert set(result["reasons"]) == reasons
    assert result["coverage"] == covered / 10


def test_data_health_distinguishes_missing_quotes_from_empty_input():
    options = dict(rounds=2, in_window=True, final_time=time(14, 54))
    assert assess_s2_health([], expected_count=3, **options)["status"] == "failed"
    assert assess_s2_health([], expected_count=0, **options)["status"] == "degraded"


@pytest.mark.parametrize("times,volumes,amounts,old_raw,strict_pct", [
    (["14:45", "14:50"], [100, 300], [900, 2100], 400, 70),
    (["14:50"], [300], [2100], 300, 100),
])
def test_latest_completed_bar_fields_keep_old_window(times, volumes, amounts, old_raw, strict_pct):
    frame = pd.DataFrame({
        "datetime": pd.to_datetime([f"2026-11-27 {stamp}" for stamp in times]),
        "close": 10, "high": 10, "volume": volumes, "turnover": amounts,
    })
    metrics = KlineProvider.compute_late_metrics(frame)
    assert metrics["last_5min_volume"] == old_raw
    assert metrics["last_5min_volume_pct"] == 100
    assert metrics["last_bar_volume"] == 300
    assert metrics["last_bar_volume_pct"] == strict_pct


def test_config_env_overrides(monkeypatch):
    monkeypatch.setenv("RANK_MODE_ENABLED", "true")
    monkeypatch.setenv("RANK_TOP_K", "3")
    monkeypatch.setenv("RANK_W_TURNOVER", "1.5")
    monkeypatch.setenv("RANK_MARKET_SWITCH", "yes")
    monkeypatch.setenv("LATE_WINDOW_STRICT", "true")
    monkeypatch.setenv("S2_HEALTH_FAILED_COVERAGE", "0.6")
    config = SystemConfig()
    cfg = config.get_ranking_config()
    assert cfg.enabled and cfg.market_switch and cfg.use_strict_tail
    assert cfg.top_k == 3 and cfg.w_turnover == 1.5
    assert config.get_data_health_config().failed_coverage == 0.6
