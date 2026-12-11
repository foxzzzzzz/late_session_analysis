"""S2 数据健康判定，用于实盘记录和离线回放。"""
from dataclasses import dataclass
from datetime import date, datetime, time

from screening.ranking_mode import positive_metric


@dataclass(frozen=True)
class DataHealthConfig:
    failed_coverage: float = 0.50
    degraded_coverage: float = 0.80
    min_rounds: int = 2
    window_start: str = "14:50"
    window_end: str = "14:55"
    completion_grace_seconds: int = 60


def in_s2_window(observed: time, cfg: DataHealthConfig) -> bool:
    return time.fromisoformat(cfg.window_start.zfill(5)) <= observed <= time.fromisoformat(cfg.window_end.zfill(5))


def assess_s2_health(candidates, *, rounds, in_window, final_time,
                     expected_count, cfg=DataHealthConfig()):
    """用最后一轮的输入覆盖率与全阶段观测判断健康情况。"""
    covered = sum(
        any(positive_metric(row.get(key)) is not None
            for key in ("last_5min_volume_pct", "late_volume_ratio"))
        for row in candidates
    )
    count = len(candidates)
    coverage = covered / count if count else None
    failed, degraded = [], []
    if not rounds:
        failed.append("missing_s2")
    elif not count:
        if expected_count:
            failed.append("missing_quotes")
        else:
            degraded.append("empty_upstream_pool")
    if coverage is not None:
        if coverage < cfg.failed_coverage:
            failed.append("low_late_metrics_coverage")
        elif coverage < cfg.degraded_coverage:
            degraded.append("partial_late_metrics_coverage")
    if rounds and rounds < cfg.min_rounds:
        degraded.append("few_rounds")
    if rounds and in_window is False:
        degraded.append("no_round_in_window")
    if final_time is not None:
        end = time.fromisoformat(cfg.window_end.zfill(5))
        late_by = datetime.combine(date.min, final_time) - datetime.combine(date.min, end)
        if late_by.total_seconds() > cfg.completion_grace_seconds:
            failed.append("final_round_after_grace")
        elif late_by.total_seconds() > 0:
            degraded.append("final_round_after_window")
    return {
        "status": "failed" if failed else "degraded" if degraded else "ok",
        "reasons": failed + degraded,
        "coverage": coverage,
        "covered": covered,
        "candidate_count": count,
        "expected_count": expected_count,
        "rounds": rounds,
        "in_window": in_window,
    }
