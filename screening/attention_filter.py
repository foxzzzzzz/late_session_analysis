"""S1 高换手率和高量比排除规则。"""
from dataclasses import dataclass

import pandas as pd


@dataclass
class AttentionFilterConfig:
    enabled: bool = False
    mode: str = "percentile"
    quantile: float = 0.20
    use_turnover_rate: bool = True
    use_vol_ratio: bool = True
    max_turnover_rate: float = 0.0
    max_vol_ratio: float = 0.0
    min_pool_size: int = 10


def apply_attention_exclusion(contexts, cfg: AttentionFilterConfig) -> list:
    """按原顺序保留未命中者，只在被排除对象上标记命中的指标。"""
    pool = list(contexts)
    if not cfg.enabled:
        return pool
    if cfg.mode not in ("percentile", "absolute"):
        raise ValueError(f"Unknown attention exclusion mode: {cfg.mode}")
    if cfg.mode == "percentile":
        if not 0 <= cfg.quantile <= 1:
            raise ValueError("Attention exclusion quantile must be between 0 and 1")
        if len(pool) < cfg.min_pool_size:
            return pool

    reasons = [[] for _ in pool]
    metrics = (
        ("turnover_rate", cfg.use_turnover_rate, cfg.max_turnover_rate),
        ("vol_ratio", cfg.use_vol_ratio, cfg.max_vol_ratio),
    )
    for field, enabled, maximum in metrics:
        if not enabled or (cfg.mode == "absolute" and maximum <= 0):
            continue
        values = pd.to_numeric(pd.Series([getattr(ctx, field, None) for ctx in pool]), errors="coerce")
        values = values.where(values.gt(0) & values.lt(float("inf")))
        if cfg.mode == "percentile":
            hits = values.rank(pct=True).gt(1 - cfg.quantile)
        else:
            hits = values.gt(maximum)
        for i in hits.index[hits]:
            reasons[i].append(field)

    retained = []
    for ctx, fields in zip(pool, reasons):
        if fields:
            ctx.data_quality_flags["attention_excluded"] = ",".join(fields)
        else:
            retained.append(ctx)
    return retained
