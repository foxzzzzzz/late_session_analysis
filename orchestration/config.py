"""系统配置管理 — YAML + .env"""
import json
import os
import logging
from dataclasses import dataclass, field
from typing import Optional
from pathlib import Path

from screening.attention_filter import AttentionFilterConfig
from screening.ranking_mode import RankingConfig
from orchestration.data_health import DataHealthConfig

logger = logging.getLogger(__name__)


@dataclass
class SystemConfig:
    """尾盘分析系统全局配置"""

    # === 数据源 ===
    data_providers: list[str] = field(default_factory=lambda: ["tencent", "sector_based", "sina", "efinance", "akshare"])
    target_sectors: list[str] = field(default_factory=list)
    rate_limit_min_sleep: float = 1.5
    rate_limit_max_sleep: float = 3.0

    # === 市场状态 ===
    regime_mode: str = "auto"              # auto / bull / bear / neutral
    _regime_overrides: dict = field(default_factory=lambda: {})  # 由 __post_init__ 填充

    # === LLM ===
    llm_provider: str = ""
    llm_model: str = ""
    llm_api_key: str = ""
    llm_api_base: str = ""
    llm_max_tokens: int = 4096
    llm_temperature: float = 0.3
    llm_timeout: int = 30
    llm_batch_timeout: float = 30.0  # 整批旁路预算，含排队、限流、公告和模型；与股票数无关
    llm_thinking_enabled: bool = False  # DeepSeek旁路默认关闭思考，其他提供商不下发此参数
    llm_max_retries: int = 0           # 默认不重试，避免失败时放大单股耗时
    llm_evidence_max_items: int = 3   # 每股最多接纳的公告原文条数
    llm_evidence_max_chars: int = 4000  # 每条原文摘录字符上限
    llm_evidence_timeout: float = 5.0  # 公告列表/正文每次HTTP超时(秒)
    llm_evidence_lookback_days: int = 3  # 公告证据回看自然日数
    llm_max_workers: int = 4         # 旁路并发数
    capital_missing_threshold_offset: float = -10.0  # 保留原有资金缺失阈值偏移

    # === 筛选阈值 ===
    l1_min_turnover: float = 50_000_000
    l1_min_turnover_rate: float = 1.0
    l1_min_price: float = 5.0
    l1_max_price: float = 100.0

    l2_volume_ratio: float = 1.2       # 尾盘量比 (14:30后 / 13:00-14:30)
    l2_last5min_vol_pct: float = 5.0   # 最后5分钟量占比(%)
    l2_late_rally_pct: float = 2.0     # 尾盘拉升最低涨幅(%)
    l2_recovery_drop: float = 3.0
    l2_recovery_rise: float = 1.5
    l2_active_buy_pct: float = 55.0
    l2_late_active_buy_ratio_min: float = 45.0  # 尾盘实时active_buy_ratio最低(%)
    l2_require_capital: bool = True    # 资金流向是否作为硬门槛 (false=仅评分使用)
    l2_min_pass: int = 10              # L2 最低通过数，不足时自动放宽资金条件
    l2_big_order_net_min: float = 0    # 大单净流入下限(万元)
    l2_big_order_ratio_mult: float = 1.3  # 尾盘大单占比 / 全天平均
    l2_cancel_rate_max: float = 30.0   # 最大撤单率(%)
    l2_require_orderbook: bool = False  # 盘口数据作为硬门槛 (MVP阶段不启用)

    l3_sector_rank_top_pct: float = 30.0
    l3_min_history_win: float = 40.0  # 近5日收阳率最低要求(%)
    l3_max_volatility: float = 0.60   # 最大波动率(20日标准差, 小数)
    l3_vol_ratio_min: float = 1.1       # 量比下限
    l3_vol_ratio_max: float = 2.0       # 量比上限
    l3_ma5_close_ratio_min: float = 1.0  # 收盘/MA5 最低比率
    l3_ma5_low_ratio_min: float = 0.98   # 最低价/MA5 最低比率

    l4_high_threshold: float = 85.0    # strong_buy (超强信号, 策略 >85)
    l4_medium_threshold: float = 60.0   # watch 下限
    l4_buy_threshold: float = 75.0      # buy (强信号, 策略 75-85)
    l4_max_high_attention: int = 15     # strong_buy 最大输出数
    l4_max_total_output: int = 30       # 最大输出总数

    # === L4 A维度: 尾盘强度 (max 30) ===
    l4_late_price_tiers: str = '[[4.0,8],[2.0,6],[1.0,4],[0.0,2]]'           # 尾盘涨幅阶梯 [阈值,分数]
    l4_vol_ratio_tiers: str = '[[3.0,8],[2.0,6],[1.5,4],[1.0,2]]'            # 尾盘放量倍数阶梯
    l4_last5min_bonus_tiers: str = '[[15.0,1.0],[10.0,0.5]]'                 # 最后5分钟量占比加成
    l4_big_order_tiers: str = '[[0.3,8],[0.2,6],[0.1,4]]'                    # 大单占比阶梯
    l4_big_order_net_score: float = 2.0                                       # 大单净流入>0基础分
    l4_bid_ask_tiers: str = '[[2.0,6],[1.5,4],[1.0,2]]'                      # 买卖挂单比阶梯

    # === L4 B维度: K线形态 (max 25) ===
    l4_yang_days_tiers: str = '[[4,8],[3,6],[2,4],[1,2]]'                    # 近4天阳线天数阶梯
    l4_close_rise_tiers: str = '[[4,7],[3,5],[2,3],[1,1]]'                   # 连续收盘上涨天数阶梯
    l4_volatility_penalty_tiers: str = '[[0.40,-2],[0.30,-1]]'               # 波动率惩罚阶梯 [阈值(小数,如0.30=30%),扣分]
    l4_body_amplifying_score: float = 5.0                                     # 实体放大得分
    l4_yang_no_amplify_score: float = 2.0                                     # 阳线多但未放大得分
    l4_broke_high_score: float = 5.0                                          # 突破前高得分
    l4_breakout_score: float = 3.0                                            # 异动类型=breakout得分

    # === L4 C维度: 资金面 (max 20) ===
    l4_flow_net_tiers: str = '[[1000,10],[500,7],[100,4]]'                   # 主力净流入阶梯(万元)
    l4_flow_net_positive_score: float = 2.0                                   # 主力净流入>0基础分
    l4_flow_ratio_score: float = 5.0                                          # 大单占比>=0.2加分
    l4_active_buy_tiers: str = '[[60,5],[55,3]]'                              # 主动买入占比阶梯
    l4_northbound_tiers: str = '[[70,3],[55,1]]'                              # 北向情绪阶梯

    # === L4 D维度: 均线系统 (max 15) ===
    l4_ma_alignment_scores: str = '{"bullish":8,"above_ma5":5,"bottom_area":3,"low_above_ma5":2}'  # 均线排列评分
    l4_ma5_accel_score: float = 4.0                                           # MA5加速得分
    l4_price_ma5_tiers: str = '[[1.01,3],[1.005,2],[1.0,1]]'                 # 收盘/MA5比率阶梯

    # === L4 E维度: 市场环境 (max 10) ===
    l4_sector_perf_tiers: str = '[[3,6],[1,4],[0,2],[-1,1]]'                 # 板块涨跌幅阶梯
    l4_concept_weight: float = 0.4                                            # 概念分权重
    l4_concept_max: float = 4.0                                               # 概念分上限(有analyzer)
    l4_hot_concept_per_item: float = 1.5                                      # 每概念基础分(无analyzer)
    l4_hot_concept_max: float = 4.0                                           # 概念分上限(无analyzer)
    l4_leader_bonus: float = 1.0                                              # 龙头效应附加分

    # === Rule Scorer（历史兼容参数，不再充当LLM输出） ===
    rule_late_price_tiers: str = '[[4,3],[2,2],[1,1]]'                        # 尾盘涨幅信号 [阈值,权重]
    rule_vol_ratio_tiers: str = '[[2.5,3],[1.5,2],[1.0,1]]'                  # 量比信号
    rule_big_order_tiers: str = '[[0.3,3]]'                                   # 大单信号 (ratio>=0.3且net>0→3分)
    rule_big_order_net_score: float = 1.0                                     # 大单净流入>0基础分
    rule_ma_bullish_score: float = 2.0                                        # 多头排列得分
    rule_ma_good_score: float = 1.0                                           # 技术面良好得分
    rule_decision_tiers: str = '[[8,"buy","A"],[5,"buy","B"],[3,"hold","B"]]'  # 决策阶梯 [最低分,决策,置信度]
    rule_default_decision: str = '["skip","C"]'                               # 默认决策 [决策,置信度]

    # === Pipeline 时间窗口 ===
    s2_window_start: str = "14:50"
    decision_deadline: str = "14:56:30"
    s2_window_end: str = "14:55"   # S2 尾盘异常扫描截止
    s3_window_end: str = "14:57"   # S4 L4评分循环截止 (原S3循环已取消, S4复用此截止时间)

    # === 报告 ===
    report_output_dir: str = "./reports"
    enable_md_to_image: bool = False
    enable_live_snapshots: bool = True
    live_snapshot_dir: str = "./live_snapshots"

    # === 并行 ===
    max_data_workers: int = 3

    # === 资金流向 (新浪 + 东财降级) ===
    enable_capital_flow: bool = True
    max_capital_enrich: int = 300  # S3资金流向富化上限，控制API调用量和时效性

    # === 北向资金情绪 ===
    enable_northbound: bool = True

    # === S0 板块预筛选 ===
    s0_top_n: int = 3
    s0_max_n: int = 5
    s0_min_stocks: int = 200
    s0_sector_count_normal: int = 8  # 牛市/中性动态板块数，0为固定板块
    s0_sector_count_bear: int = 10   # 熊市扩展: 动态选取top-10涨幅行业

    # === S1 K线形态预筛选 ===
    kline_min_atr_pct: float = 2.0         # ATR/Close 最低(%)
    kline_max_atr_pct: float = 8.5         # ATR/Close 最高(%)
    kline_max_consecutive_up: int = 5      # 最多连涨天数
    kline_max_up_in_9days: int = 6         # 近9天最多涨几天
    kline_max_single_day_pct: float = 6.5  # 单日涨幅上限(%)
    kline_min_yang_ratio_4d: float = 0.50  # 近4天阳线占比最低 (2/4, 熊市放宽)
    kline_min_consecutive_close_rise: int = 3  # 至少连续N天收盘上涨
    kline_min_close_rise_pct: float = 0.3  # 连续上涨每天最低涨幅(%)
    kline_max_atr_multiple: float = 2.0    # 单日涨幅 <= N倍ATR
    kline_max_drop_ratio: float = 0.5      # R2: 涨幅骤降判定 (后一天/前一天 < 0.5)
    kline_max_consecutive_decline: int = 3  # R2: 连续递减天数阈值
    kline_max_consecutive_body_shrink: int = 3  # R2: 阳线实体连续缩小天数阈值
    kline_max_upper_shadow_ratio: float = 0.6  # R2: 上影线占实体比上限

    # === 时间循环间隔 (秒) ===
    s1_loop_interval: int = 180   # S1 K线扫描: 每3分钟
    s2_loop_interval: int = 60    # S2 尾盘异常: 每1分钟
    s3_loop_interval: int = 30    # S3 均线验证: 每30秒

    # === 调度 ===
    schedule_enabled: bool = False
    schedule_time: str = "14:35"

    # === S1 注意力排除实验 ===
    attn_exclude_enabled: bool = False
    attn_exclude_mode: str = "percentile"
    attn_exclude_quantile: float = 0.20
    attn_exclude_use_turnover: bool = True
    attn_exclude_use_vol_ratio: bool = True
    attn_exclude_max_turnover_rate: float = 0.0
    attn_exclude_max_vol_ratio: float = 0.0
    attn_exclude_min_pool: int = 10

    # === S2 数据健康及影子排序 ===
    s2_health_window_start: str = "14:50"
    s2_health_failed_coverage: float = 0.50
    s2_health_degraded_coverage: float = 0.80
    s2_health_min_rounds: int = 2
    s2_health_completion_grace_seconds: int = 60
    rank_final_time: str = "14:55:40"
    rank_use_1min: bool = False
    rank_post_close_enabled: bool = False
    shadow_tracker_enabled: bool = False
    shadow_commission_rate: float = 0.00025
    shadow_min_commission: float = 5.0
    shadow_stamp_duty_sell: float = 0.0005
    shadow_transfer_fee: float = 0.00001
    shadow_slippage_bps_buy: float = 5.0
    shadow_slippage_bps_sell: float = 5.0
    shadow_notional_per_stock: float = 20_000.0
    rank_mode_enabled: bool = False
    rank_top_k: int = 5
    rank_w_tail: float = 1.0
    rank_w_turnover: float = 1.0
    rank_w_vol_ratio: float = 1.0
    rank_market_switch: bool = False
    rank_market_lookback: int = 5
    rank_market_threshold: float = 0.0
    late_window_strict: bool = False

    def get_data_health_config(self) -> DataHealthConfig:
        return DataHealthConfig(
            failed_coverage=self.s2_health_failed_coverage,
            degraded_coverage=self.s2_health_degraded_coverage,
            min_rounds=self.s2_health_min_rounds,
            window_start=self.s2_health_window_start,
            window_end=self.s2_window_end,
            completion_grace_seconds=self.s2_health_completion_grace_seconds,
        )

    def get_shadow_costs(self):
        from dataclasses import fields, replace
        from analysis.shadow_tracker import CostModel, PRESETS

        default = CostModel(**{field.name: getattr(self, f"shadow_{field.name}")
                               for field in fields(CostModel)})
        low_cost = replace(PRESETS["low_cost"], stamp_duty_sell=default.stamp_duty_sell,
                           transfer_fee=default.transfer_fee, notional_per_stock=default.notional_per_stock)
        return {"default": default, "low_cost": low_cost}

    def get_ranking_config(self) -> RankingConfig:
        return RankingConfig(
            enabled=self.rank_mode_enabled,
            top_k=self.rank_top_k,
            w_tail=self.rank_w_tail,
            w_turnover=self.rank_w_turnover,
            w_vol_ratio=self.rank_w_vol_ratio,
            use_strict_tail=self.late_window_strict,
            market_switch=self.rank_market_switch,
            market_lookback=self.rank_market_lookback,
            market_threshold=self.rank_market_threshold,
        )

    def get_attention_filter_config(self) -> AttentionFilterConfig:
        return AttentionFilterConfig(
            enabled=self.attn_exclude_enabled,
            mode=self.attn_exclude_mode,
            quantile=self.attn_exclude_quantile,
            use_turnover_rate=self.attn_exclude_use_turnover,
            use_vol_ratio=self.attn_exclude_use_vol_ratio,
            max_turnover_rate=self.attn_exclude_max_turnover_rate,
            max_vol_ratio=self.attn_exclude_max_vol_ratio,
            min_pool_size=self.attn_exclude_min_pool,
        )

    def __post_init__(self):
        self._init_regime_overrides()
        self._load_from_env()

    def _load_from_env(self):
        """从环境变量加载配置"""
        # 数据源优先级
        dp_env = os.getenv("DATA_PROVIDER_PRIORITY", "")
        if dp_env:
            self.data_providers = [s.strip() for s in dp_env.split(",") if s.strip()]

        # 目标板块
        sectors_env = os.getenv("TARGET_SECTORS", "")
        if sectors_env:
            self.target_sectors = [s.strip() for s in sectors_env.split(",") if s.strip()]

        self.rate_limit_min_sleep = float(os.getenv("RATE_LIMIT_MIN_SLEEP", str(self.rate_limit_min_sleep)))
        self.rate_limit_max_sleep = float(os.getenv("RATE_LIMIT_MAX_SLEEP", str(self.rate_limit_max_sleep)))

        if not self.llm_provider:
            self.llm_provider = os.getenv("LLM_PROVIDER", "deepseek")
        if not self.llm_model:
            self.llm_model = os.getenv("LLM_MODEL", "deepseek-chat")
        if not self.llm_api_key:
            self.llm_api_key = os.getenv("LLM_API_KEY", "")
        if not self.llm_api_base:
            self.llm_api_base = os.getenv("LLM_API_BASE", "")

        self.llm_max_tokens = int(os.getenv("LLM_MAX_TOKENS", str(self.llm_max_tokens)))
        self.llm_temperature = float(os.getenv("LLM_TEMPERATURE", str(self.llm_temperature)))
        self.llm_timeout = int(os.getenv("LLM_TIMEOUT", str(self.llm_timeout)))
        self.llm_batch_timeout = max(0.01, float(os.getenv('LLM_BATCH_TIMEOUT', str(self.llm_batch_timeout))))
        self.llm_thinking_enabled = os.getenv('LLM_THINKING_ENABLED', str(self.llm_thinking_enabled)).lower() in ('true', '1', 'yes')
        self.llm_max_retries = max(0, int(os.getenv('LLM_MAX_RETRIES', str(self.llm_max_retries))))
        for key in ('llm_evidence_max_items', 'llm_evidence_max_chars',
                    'llm_evidence_lookback_days', 'llm_max_workers'):
            setattr(self, key, max(1, int(os.getenv(key.upper(), str(getattr(self, key))))))
        self.llm_evidence_timeout = max(0.1, float(os.getenv('LLM_EVIDENCE_TIMEOUT', str(self.llm_evidence_timeout))))
        self.capital_missing_threshold_offset = float(os.getenv(
            'CAPITAL_MISSING_THRESHOLD_OFFSET', str(self.capital_missing_threshold_offset)))

        self.l1_min_turnover = float(os.getenv("L1_MIN_TURNOVER", str(self.l1_min_turnover)))
        self.l1_min_turnover_rate = float(os.getenv("L1_MIN_TURNOVER_RATE", str(self.l1_min_turnover_rate)))
        self.l1_min_price = float(os.getenv("L1_MIN_PRICE", str(self.l1_min_price)))
        self.l1_max_price = float(os.getenv("L1_MAX_PRICE", str(self.l1_max_price)))

        self.attn_exclude_enabled = os.getenv(
            "ATTN_EXCLUDE_ENABLED", str(self.attn_exclude_enabled)
        ).lower() in ("true", "1", "yes")
        self.attn_exclude_mode = os.getenv(
            "ATTN_EXCLUDE_MODE", self.attn_exclude_mode
        ).strip().lower()
        self.attn_exclude_quantile = float(os.getenv(
            "ATTN_EXCLUDE_QUANTILE", str(self.attn_exclude_quantile)
        ))
        self.attn_exclude_use_turnover = os.getenv(
            "ATTN_EXCLUDE_USE_TURNOVER", str(self.attn_exclude_use_turnover)
        ).lower() in ("true", "1", "yes")
        self.attn_exclude_use_vol_ratio = os.getenv(
            "ATTN_EXCLUDE_USE_VOL_RATIO", str(self.attn_exclude_use_vol_ratio)
        ).lower() in ("true", "1", "yes")
        self.attn_exclude_max_turnover_rate = float(os.getenv(
            "ATTN_EXCLUDE_MAX_TURNOVER_RATE", str(self.attn_exclude_max_turnover_rate)
        ))
        self.attn_exclude_max_vol_ratio = float(os.getenv(
            "ATTN_EXCLUDE_MAX_VOL_RATIO", str(self.attn_exclude_max_vol_ratio)
        ))
        self.attn_exclude_min_pool = int(os.getenv(
            "ATTN_EXCLUDE_MIN_POOL", str(self.attn_exclude_min_pool)
        ))

        self.l2_volume_ratio = float(os.getenv("L2_VOLUME_RATIO", str(self.l2_volume_ratio)))
        self.l2_last5min_vol_pct = float(os.getenv("L2_LAST5MIN_VOLUME_PCT", str(self.l2_last5min_vol_pct)))
        self.l2_late_rally_pct = float(os.getenv("L2_LATE_RALLY_PCT", str(self.l2_late_rally_pct)))
        self.l2_active_buy_pct = float(os.getenv("L2_ACTIVE_BUY_PCT", str(self.l2_active_buy_pct)))
        self.l2_recovery_drop = float(os.getenv("L2_LATE_RECOVERY_DROP", str(self.l2_recovery_drop)))
        self.l2_recovery_rise = float(os.getenv("L2_LATE_RECOVERY_RISE", str(self.l2_recovery_rise)))
        self.l2_require_capital = os.getenv("L2_REQUIRE_CAPITAL", str(self.l2_require_capital)).lower() != "false"
        self.l2_min_pass = int(os.getenv("L2_MIN_PASS", str(self.l2_min_pass)))
        self.l2_big_order_net_min = float(os.getenv("L2_BIG_ORDER_NET_MIN", str(self.l2_big_order_net_min)))
        self.l2_big_order_ratio_mult = float(os.getenv("L2_BIG_ORDER_RATIO_MULT", str(self.l2_big_order_ratio_mult)))
        self.l2_cancel_rate_max = float(os.getenv("L2_CANCEL_RATE_MAX", str(self.l2_cancel_rate_max)))
        self.l2_require_orderbook = os.getenv("L2_REQUIRE_ORDERBOOK", str(self.l2_require_orderbook)).lower() in ("true","1")

        self.l3_sector_rank_top_pct = float(os.getenv("L3_SECTOR_RANK_TOP", str(self.l3_sector_rank_top_pct)))
        self.l3_min_history_win = float(os.getenv("L3_HISTORY_WIN_RATE", str(self.l3_min_history_win)))
        self.l3_vol_ratio_min = float(os.getenv("L3_VOL_RATIO_MIN", str(self.l3_vol_ratio_min)))
        self.l3_vol_ratio_max = float(os.getenv("L3_VOL_RATIO_MAX", str(self.l3_vol_ratio_max)))
        self.l3_max_volatility = float(os.getenv("L3_MAX_VOLATILITY", str(self.l3_max_volatility)))
        self.l3_ma5_close_ratio_min = float(os.getenv("L3_MA5_CLOSE_RATIO_MIN", str(self.l3_ma5_close_ratio_min)))
        self.l3_ma5_low_ratio_min = float(os.getenv("L3_MA5_LOW_RATIO_MIN", str(self.l3_ma5_low_ratio_min)))

        report_dir = os.getenv("REPORT_OUTPUT_DIR", "")
        if report_dir:
            self.report_output_dir = report_dir
        self.enable_live_snapshots = os.getenv(
            "ENABLE_LIVE_SNAPSHOTS", str(self.enable_live_snapshots)
        ).lower() != "false"
        self.live_snapshot_dir = os.getenv("LIVE_SNAPSHOT_DIR", self.live_snapshot_dir)

        self.enable_northbound = os.getenv("ENABLE_NORTHBOUND", "true").lower() != "false"
        self.max_capital_enrich = int(os.getenv("MAX_CAPITAL_ENRICH", str(self.max_capital_enrich)))

        # S0
        self.s0_top_n = int(os.getenv("S0_TOP_N", str(self.s0_top_n)))
        self.s0_max_n = int(os.getenv("S0_MAX_N", str(self.s0_max_n)))
        self.s0_min_stocks = int(os.getenv("S0_MIN_STOCKS", str(self.s0_min_stocks)))
        self.s0_sector_count_normal = int(os.getenv(
            "S0_SECTOR_COUNT_NORMAL", str(self.s0_sector_count_normal)
        ))

        # S1 K线
        self.kline_min_atr_pct = float(os.getenv("KLINE_MIN_ATR_PCT", str(self.kline_min_atr_pct)))
        self.kline_max_atr_pct = float(os.getenv("KLINE_MAX_ATR_PCT", str(self.kline_max_atr_pct)))
        self.kline_max_consecutive_up = int(os.getenv("KLINE_MAX_CONSECUTIVE_UP", str(self.kline_max_consecutive_up)))
        self.kline_max_up_in_9days = int(os.getenv("KLINE_MAX_UP_IN_9DAYS", str(self.kline_max_up_in_9days)))
        self.kline_max_single_day_pct = float(os.getenv("KLINE_MAX_SINGLE_DAY_PCT", str(self.kline_max_single_day_pct)))
        self.kline_min_yang_ratio_4d = float(os.getenv("KLINE_MIN_YANG_RATIO_4D", str(self.kline_min_yang_ratio_4d)))
        self.kline_min_consecutive_close_rise = int(os.getenv("KLINE_MIN_CONSECUTIVE_CLOSE_RISE", str(self.kline_min_consecutive_close_rise)))
        self.kline_min_close_rise_pct = float(os.getenv("KLINE_MIN_CLOSE_RISE_PCT", str(self.kline_min_close_rise_pct)))
        self.kline_max_atr_multiple = float(os.getenv("KLINE_MAX_ATR_MULTIPLE", str(self.kline_max_atr_multiple)))
        self.kline_max_drop_ratio = float(os.getenv("KLINE_MAX_DROP_RATIO", str(self.kline_max_drop_ratio)))
        self.kline_max_consecutive_decline = int(os.getenv("KLINE_MAX_CONSECUTIVE_DECLINE", str(self.kline_max_consecutive_decline)))
        self.kline_max_consecutive_body_shrink = int(os.getenv("KLINE_MAX_CONSECUTIVE_BODY_SHRINK", str(self.kline_max_consecutive_body_shrink)))
        self.kline_max_upper_shadow_ratio = float(os.getenv("KLINE_MAX_UPPER_SHADOW_RATIO", str(self.kline_max_upper_shadow_ratio)))

        # L4 tier fields (JSON string → parse → re-serialize to normalize)
        for attr in [a for a in dir(self) if a.startswith("l4_") and a.endswith("_tiers")]:
            env_key = attr.upper()
            raw = os.getenv(env_key, "")
            if raw:
                try:
                    parsed = json.loads(raw)
                    setattr(self, attr, json.dumps(parsed))
                except json.JSONDecodeError:
                    pass
        for attr in ["l4_ma_alignment_scores"]:
            env_key = attr.upper()
            raw = os.getenv(env_key, "")
            if raw:
                try:
                    parsed = json.loads(raw)
                    setattr(self, attr, json.dumps(parsed))
                except json.JSONDecodeError:
                    pass
        self.l4_big_order_net_score = float(os.getenv("L4_BIG_ORDER_NET_SCORE", str(self.l4_big_order_net_score)))
        self.l4_body_amplifying_score = float(os.getenv("L4_BODY_AMPLIFYING_SCORE", str(self.l4_body_amplifying_score)))
        self.l4_yang_no_amplify_score = float(os.getenv("L4_YANG_NO_AMPLIFY_SCORE", str(self.l4_yang_no_amplify_score)))
        self.l4_broke_high_score = float(os.getenv("L4_BROKE_HIGH_SCORE", str(self.l4_broke_high_score)))
        self.l4_breakout_score = float(os.getenv("L4_BREAKOUT_SCORE", str(self.l4_breakout_score)))
        self.l4_flow_net_positive_score = float(os.getenv("L4_FLOW_NET_POSITIVE_SCORE", str(self.l4_flow_net_positive_score)))
        self.l4_flow_ratio_score = float(os.getenv("L4_FLOW_RATIO_SCORE", str(self.l4_flow_ratio_score)))
        self.l4_ma5_accel_score = float(os.getenv("L4_MA5_ACCEL_SCORE", str(self.l4_ma5_accel_score)))
        self.l4_concept_weight = float(os.getenv("L4_CONCEPT_WEIGHT", str(self.l4_concept_weight)))
        self.l4_concept_max = float(os.getenv("L4_CONCEPT_MAX", str(self.l4_concept_max)))
        self.l4_hot_concept_per_item = float(os.getenv("L4_HOT_CONCEPT_PER_ITEM", str(self.l4_hot_concept_per_item)))
        self.l4_hot_concept_max = float(os.getenv("L4_HOT_CONCEPT_MAX", str(self.l4_hot_concept_max)))
        self.l4_leader_bonus = float(os.getenv("L4_LEADER_BONUS", str(self.l4_leader_bonus)))

        # Rule scorer
        for attr in [a for a in dir(self) if a.startswith("rule_") and a.endswith("_tiers")]:
            env_key = attr.upper()
            raw = os.getenv(env_key, "")
            if raw:
                try:
                    parsed = json.loads(raw)
                    setattr(self, attr, json.dumps(parsed))
                except json.JSONDecodeError:
                    pass
        self.rule_big_order_net_score = float(os.getenv("RULE_BIG_ORDER_NET_SCORE", str(self.rule_big_order_net_score)))
        self.rule_ma_bullish_score = float(os.getenv("RULE_MA_BULLISH_SCORE", str(self.rule_ma_bullish_score)))
        self.rule_ma_good_score = float(os.getenv("RULE_MA_GOOD_SCORE", str(self.rule_ma_good_score)))
        raw_rule_def = os.getenv("RULE_DEFAULT_DECISION", "")
        if raw_rule_def:
            try:
                self.rule_default_decision = json.dumps(json.loads(raw_rule_def))
            except json.JSONDecodeError:
                pass

        # Pipeline time windows
        self.s2_window_end = os.getenv("S2_WINDOW_END", self.s2_window_end)
        self.s3_window_end = os.getenv("S3_WINDOW_END", self.s3_window_end)

        for key, parse in (
            ("s2_window_start", str),
            ("decision_deadline", str),
            ("rank_final_time", str),
            ("shadow_commission_rate", float),
            ("shadow_min_commission", float),
            ("shadow_stamp_duty_sell", float),
            ("shadow_transfer_fee", float),
            ("shadow_slippage_bps_buy", float),
            ("shadow_slippage_bps_sell", float),
            ("shadow_notional_per_stock", float),
            ("s2_health_window_start", str),
            ("s2_health_failed_coverage", float),
            ("s2_health_degraded_coverage", float),
            ("s2_health_min_rounds", int),
            ("s2_health_completion_grace_seconds", int),
            ("rank_top_k", int),
            ("rank_w_tail", float),
            ("rank_w_turnover", float),
            ("rank_w_vol_ratio", float),
            ("rank_market_lookback", int),
            ("rank_market_threshold", float),
        ):
            raw = os.getenv(key.upper())
            if raw is not None:
                setattr(self, key, parse(raw))
        for key in ("rank_mode_enabled", "rank_market_switch", "late_window_strict",
                    "rank_use_1min", "rank_post_close_enabled", "shadow_tracker_enabled"):
            raw = os.getenv(key.upper())
            if raw is not None:
                setattr(self, key, raw.lower() in ("1", "true", "yes"))

        # 时间循环
        self.s1_loop_interval = int(os.getenv("S1_LOOP_INTERVAL", str(self.s1_loop_interval)))
        self.s2_loop_interval = int(os.getenv("S2_LOOP_INTERVAL", str(self.s2_loop_interval)))
        self.s3_loop_interval = int(os.getenv("S3_LOOP_INTERVAL", str(self.s3_loop_interval)))

        # 市场状态
        self.regime_mode = os.getenv("REGIME_MODE", self.regime_mode)
        regime_json = os.getenv("REGIME_OVERRIDES", "")
        if regime_json:
            try:
                self._regime_overrides = json.loads(regime_json)
            except json.JSONDecodeError:
                pass
        # 也支持单参数覆盖: REGIME_BULL_KLINE_MIN_YANG_RATIO_4D=0.75
        for key, val in os.environ.items():
            if key.startswith("REGIME_BULL_") or key.startswith("REGIME_BEAR_"):
                parts = key.split("_", 2)  # REGIME_BULL_xxx → ["REGIME", "BULL", "xxx"]
                if len(parts) == 3:
                    regime_dir = parts[1].lower()  # "bull" or "bear"
                    param = parts[2].lower()
                    try:
                        parsed = float(val) if "." in val or val.lstrip("-").isdigit() else val
                    except ValueError:
                        parsed = val
                    self._regime_overrides.setdefault(regime_dir, {})[param] = parsed

    def _init_regime_overrides(self):
        """初始化牛熊双阈值默认覆盖值"""
        if self._regime_overrides:
            return  # 已从 env 加载
        self._regime_overrides = {
            "bull": {
                # K-line: 牛市候选多, 收紧形态要求挑强股
                "kline_min_yang_ratio_4d": 0.75,
                "kline_min_consecutive_close_rise": 3,
                "kline_max_atr_pct": 9.0,
                "kline_max_consecutive_up": 4,
                "kline_max_single_day_pct": 7.5,
                "kline_min_close_rise_pct": 0.2,
                "kline_max_atr_multiple": 2.5,
                # L2: 跟风资金多, 降低量价门槛
                "l2_volume_ratio": 1.1,
                "l2_last5min_vol_pct": 4.0,
                "l2_late_rally_pct": 1.5,
                "l2_recovery_drop": 2.5,
                "l2_recovery_rise": 1.0,
                "l2_active_buy_pct": 50.0,
                "l2_late_active_buy_ratio_min": 55.0,
                "l2_big_order_ratio_mult": 1.1,
                # L3: 收紧波动/量比/胜率要求 (候选充足可挑精品)
                "l3_max_volatility": 0.55,
                "l3_vol_ratio_min": 1.2,
                "l3_min_history_win": 50.0,
                "l3_vol_ratio_max": 1.8,
                # L4: 同中性 (牛市高分自然通过，不需降门槛)
                "l4_high_threshold": 85.0,
                "l4_buy_threshold": 75.0,
                "l4_medium_threshold": 60.0,
            },
            "bear": {
                # K-line: 收紧波动/涨幅限制, 放宽形态要求 (熊市信号稀缺)
                "kline_min_yang_ratio_4d": 0.25,
                "kline_min_consecutive_close_rise": 1,
                "kline_max_atr_pct": 7.0,
                "kline_max_up_in_9days": 5,
                "kline_max_single_day_pct": 5.5,
                "kline_max_atr_multiple": 1.5,
                # L2: 熊市也需要足够的候选量，避免最低保障每轮触发
                "l2_volume_ratio": 1.2,
                "l2_last5min_vol_pct": 4.5,
                "l2_late_rally_pct": 1.0,
                "l2_active_buy_pct": 50.0,
                "l2_late_active_buy_ratio_min": 50.0,
                "l2_big_order_ratio_mult": 1.3,
                "l2_recovery_drop": 2.5,
                "l2_recovery_rise": 1.0,
                # L3: 放宽波动/量比/胜率要求 (候选稀缺不能卡太死)
                "l3_max_volatility": 0.65,
                "l3_vol_ratio_min": 1.0,
                "l3_min_history_win": 30.0,
                "l3_vol_ratio_max": 2.5,
                # L4: 降低推荐阈值 (熊市分数天然低, 需降门槛保证推荐输出)
                "l4_high_threshold": 72.0,
                "l4_buy_threshold": 62.0,
                "l4_medium_threshold": 48.0,
            },
        }

    def _regime_value(self, attr: str, regime: str):
        """获取指定市场状态下的参数值"""
        if regime in ("bull", "bear"):
            override = self._regime_overrides.get(regime, {}).get(attr)
            if override is not None:
                return override
        return getattr(self, attr)

    def resolve_regime(self, force: str = None, sector_performance: dict = None) -> str:
        """解析当前应使用的市场状态

        Args:
            force: 手动指定值 (bull/bear/neutral), 覆盖自动判定
            sector_performance: {行业名: 涨跌幅%} 用于市场宽度因子
        Returns:
            "bull" | "bear" | "neutral"
        """
        if force and force != "auto":
            return force
        if self.regime_mode != "auto":
            return self.regime_mode
        from screening.market_regime import determine_regime
        return determine_regime(sector_performance=sector_performance)

    def need_llm(self) -> bool:
        """是否配置了LLM"""
        return bool(self.llm_api_key)

    def get_screening_configs(self, regime: str = None):
        """导出为各层配置对象

        Args:
            regime: "bull" | "bear" | "neutral" | None (=neutral)
        """
        if regime is None:
            regime = "neutral"
        rv = lambda attr: self._regime_value(attr, regime)

        from screening.layer1_access import L1Config
        from screening.layer2_anomaly import L2Config
        from screening.layer3_technical import L3Config
        from screening.layer4_scoring import L4Config
        from screening.layer_kline import KlineConfig
        from analysis.rule_scorer import RuleScorerConfig

        return {
            'l1': L1Config(
                min_turnover=self.l1_min_turnover,
                min_turnover_rate=self.l1_min_turnover_rate,
                min_price=self.l1_min_price,
                max_price=self.l1_max_price,
            ),
            'kline': KlineConfig(
                min_atr_pct=self.kline_min_atr_pct,
                max_atr_pct=rv("kline_max_atr_pct"),
                max_consecutive_up=rv("kline_max_consecutive_up"),
                max_up_in_9days=rv("kline_max_up_in_9days"),
                max_single_day_pct=rv("kline_max_single_day_pct"),
                min_yang_ratio_4d=rv("kline_min_yang_ratio_4d"),
                min_consecutive_close_rise=rv("kline_min_consecutive_close_rise"),
                min_close_rise_pct=rv("kline_min_close_rise_pct"),
                max_atr_multiple=rv("kline_max_atr_multiple"),
                max_drop_ratio=self.kline_max_drop_ratio,
                max_consecutive_decline=self.kline_max_consecutive_decline,
                max_consecutive_body_shrink=self.kline_max_consecutive_body_shrink,
                max_upper_shadow_ratio=self.kline_max_upper_shadow_ratio,
            ),
            'l2': L2Config(
                volume_ratio_min=rv("l2_volume_ratio"),
                last_5min_vol_pct_min=rv("l2_last5min_vol_pct"),
                late_rally_min=rv("l2_late_rally_pct"),
                recovery_drop_min=rv("l2_recovery_drop"),
                recovery_rise_min=rv("l2_recovery_rise"),
                active_buy_ratio_min=rv("l2_active_buy_pct"),
                late_active_buy_ratio_min=rv("l2_late_active_buy_ratio_min"),
                require_capital=self.l2_require_capital,
                big_order_net_min=self.l2_big_order_net_min,
                big_order_ratio_mult=rv("l2_big_order_ratio_mult"),
                cancel_rate_max=self.l2_cancel_rate_max,
                require_orderbook=self.l2_require_orderbook,
            ),
            'l3': L3Config(
                sector_rank_top_pct=self.l3_sector_rank_top_pct,
                min_history_win_rate=rv("l3_min_history_win"),
                max_volatility=rv("l3_max_volatility"),
                vol_ratio_min=rv("l3_vol_ratio_min"),
                vol_ratio_max=rv("l3_vol_ratio_max"),
                ma5_close_ratio_min=self.l3_ma5_close_ratio_min,
                ma5_low_ratio_min=self.l3_ma5_low_ratio_min,
            ),
            'l4': L4Config(
                high_attention_threshold=rv("l4_high_threshold"),
                medium_attention_threshold=rv("l4_medium_threshold"),
                buy_threshold=rv("l4_buy_threshold"),
                max_high_attention=self.l4_max_high_attention,
                max_total_output=self.l4_max_total_output,
                late_price_tiers=json.loads(self.l4_late_price_tiers),
                vol_ratio_tiers=json.loads(self.l4_vol_ratio_tiers),
                last5min_bonus_tiers=json.loads(self.l4_last5min_bonus_tiers),
                big_order_tiers=json.loads(self.l4_big_order_tiers),
                big_order_net_score=self.l4_big_order_net_score,
                bid_ask_tiers=json.loads(self.l4_bid_ask_tiers),
                yang_days_tiers=json.loads(self.l4_yang_days_tiers),
                close_rise_tiers=json.loads(self.l4_close_rise_tiers),
                volatility_penalty_tiers=json.loads(self.l4_volatility_penalty_tiers),
                body_amplifying_score=self.l4_body_amplifying_score,
                yang_no_amplify_score=self.l4_yang_no_amplify_score,
                broke_high_score=self.l4_broke_high_score,
                breakout_score=self.l4_breakout_score,
                flow_net_tiers=json.loads(self.l4_flow_net_tiers),
                flow_net_positive_score=self.l4_flow_net_positive_score,
                flow_ratio_score=self.l4_flow_ratio_score,
                active_buy_tiers=json.loads(self.l4_active_buy_tiers),
                northbound_tiers=json.loads(self.l4_northbound_tiers),
                ma_alignment_scores=json.loads(self.l4_ma_alignment_scores),
                ma5_accel_score=self.l4_ma5_accel_score,
                price_ma5_tiers=json.loads(self.l4_price_ma5_tiers),
                sector_perf_tiers=json.loads(self.l4_sector_perf_tiers),
                concept_weight=self.l4_concept_weight,
                concept_max=self.l4_concept_max,
                hot_concept_per_item=self.l4_hot_concept_per_item,
                hot_concept_max=self.l4_hot_concept_max,
                leader_bonus=self.l4_leader_bonus,
            ),
            'rule_scorer': RuleScorerConfig(
                late_price_tiers=json.loads(self.rule_late_price_tiers),
                vol_ratio_tiers=json.loads(self.rule_vol_ratio_tiers),
                big_order_tiers=json.loads(self.rule_big_order_tiers),
                big_order_net_score=self.rule_big_order_net_score,
                ma_bullish_score=self.rule_ma_bullish_score,
                ma_good_score=self.rule_ma_good_score,
                decision_tiers=json.loads(self.rule_decision_tiers),
                default_decision=json.loads(self.rule_default_decision),
            ),
        }
