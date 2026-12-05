from types import SimpleNamespace

from orchestration.config import SystemConfig
from screening.attention_filter import AttentionFilterConfig, apply_attention_exclusion


def make_ctx(turnover_rate=None, vol_ratio=None):
    return SimpleNamespace(turnover_rate=turnover_rate, vol_ratio=vol_ratio, data_quality_flags={})


def test_disabled_keeps_contexts_and_flags():
    pool = [make_ctx(i, i) for i in range(1, 11)]
    assert apply_attention_exclusion(pool, AttentionFilterConfig()) == pool
    assert all(not ctx.data_quality_flags for ctx in pool)


def test_percentile_excludes_only_ranks_above_cutoff():
    pool = [make_ctx(i, 11 - i) for i in range(1, 11)]
    cfg = AttentionFilterConfig(enabled=True, use_vol_ratio=False)
    assert apply_attention_exclusion(pool, cfg) == pool[:8]
    assert pool[7].data_quality_flags == {}
    assert pool[8].data_quality_flags == {"attention_excluded": "turnover_rate"}


def test_percentile_uses_average_rank_for_ties():
    pool = [make_ctx(i) for i in range(1, 8)] + [make_ctx(8) for _ in range(3)]
    cfg = AttentionFilterConfig(enabled=True, quantile=0.10, use_vol_ratio=False)
    assert apply_attention_exclusion(pool, cfg) == pool


def test_percentile_or_and_reasons():
    pool = [make_ctx(i, i) for i in range(1, 11)]
    pool[0].vol_ratio = 12
    pool[8].vol_ratio = 1
    cfg = AttentionFilterConfig(enabled=True)
    assert apply_attention_exclusion(pool, cfg) == pool[1:8]
    assert [pool[i].data_quality_flags["attention_excluded"] for i in (0, 8, 9)] == [
        "vol_ratio", "turnover_rate", "turnover_rate,vol_ratio",
    ]


def test_missing_and_nonpositive_values_are_ignored_in_percentile_ranks():
    missing = [make_ctx(i, 0) for i in (None, 0, -1, float("nan"), float("inf"))]
    missing.append(SimpleNamespace(data_quality_flags={}))
    valid = [make_ctx(i) for i in range(1, 6)]
    cfg = AttentionFilterConfig(enabled=True)
    assert apply_attention_exclusion(missing + valid, cfg) == missing + valid[:-1]
    assert all(not ctx.data_quality_flags for ctx in missing)


def test_small_pool_skips_percentile():
    pool = [make_ctx(i, i) for i in range(1, 10)]
    assert apply_attention_exclusion(pool, AttentionFilterConfig(enabled=True)) == pool
    assert all(not ctx.data_quality_flags for ctx in pool)


def test_absolute_mode_uses_strict_threshold_even_for_small_pool():
    pool = [make_ctx(4, 2), make_ctx(5, 1), make_ctx(None, 3), make_ctx(0, None)]
    cfg = AttentionFilterConfig(enabled=True, mode="absolute", max_turnover_rate=4)
    assert apply_attention_exclusion(pool, cfg) == [pool[0], pool[2], pool[3]]
    cfg.max_vol_ratio = 2
    cfg.use_turnover_rate = False
    assert apply_attention_exclusion(pool, cfg) == [pool[0], pool[1], pool[3]]
    assert pool[2].data_quality_flags == {"attention_excluded": "vol_ratio"}


def test_system_config_loads_attention_environment(monkeypatch):
    settings = {
        "ATTN_EXCLUDE_ENABLED": "yes",
        "ATTN_EXCLUDE_MODE": "absolute",
        "ATTN_EXCLUDE_QUANTILE": "0.3",
        "ATTN_EXCLUDE_USE_TURNOVER": "false",
        "ATTN_EXCLUDE_USE_VOL_RATIO": "1",
        "ATTN_EXCLUDE_MAX_TURNOVER_RATE": "5",
        "ATTN_EXCLUDE_MAX_VOL_RATIO": "2",
        "ATTN_EXCLUDE_MIN_POOL": "12",
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    assert SystemConfig().get_attention_filter_config() == AttentionFilterConfig(
        enabled=True,
        mode="absolute",
        quantile=0.3,
        use_turnover_rate=False,
        max_turnover_rate=5,
        max_vol_ratio=2,
        min_pool_size=12,
    )
