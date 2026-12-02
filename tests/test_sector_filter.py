import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from data_provider.sector_filter import SectorFilter
from orchestration.config import SystemConfig
from orchestration.pipeline import LateSessionPipeline


@pytest.fixture
def pipeline(monkeypatch):
    monkeypatch.delenv('S0_SECTOR_COUNT_NORMAL', raising=False)
    monkeypatch.delenv('S0_MIN_STOCKS', raising=False)
    monkeypatch.delenv('TARGET_SECTORS', raising=False)
    monkeypatch.setattr(SectorFilter, '_load_baostock_cache', lambda self: {
        'J66 货币金融服务': ['000001', '000002'],
        'C15 酒、饮料和精制茶制造业': ['000002', '000003'],
        'J67 资本市场服务': ['000004', '000005'],
    })
    monkeypatch.setattr(SectorFilter, '_get_constituent_stocks_via_akshare', Mock(return_value=[]))
    pipeline = LateSessionPipeline.__new__(LateSessionPipeline)
    pipeline.config = SystemConfig(target_sectors=['证券'], s0_min_stocks=2)
    pipeline.preloader = SimpleNamespace(sector_performance={'银行': 3.0, '白酒': 2.0})
    pipeline.regime = 'neutral'
    pipeline.tracker = Mock()
    pipeline.funnel = SimpleNamespace(stats={})
    pipeline._log_low_count = Mock()
    return pipeline


@pytest.mark.parametrize('regime', ['bull', 'neutral'])
def test_normal_market_uses_current_industry_ranking(pipeline, regime, caplog):
    pipeline.regime = regime
    pipeline.config.s0_sector_count_normal = 1
    with caplog.at_level(logging.INFO):
        first = pipeline._run_stage0()
        assert pipeline._s0_sector_map == {'000001': '银行', '000002': '银行'}
        pipeline.preloader.sector_performance['白酒'] = 4.0
        second = pipeline._run_stage0()

    assert first == ['000001', '000002']
    assert second == ['000002', '000003']
    assert pipeline._s0_sector_map == {'000002': '白酒', '000003': '白酒'}
    assert pipeline.funnel.stats['s0_count'] == 2
    pipeline.tracker.stage_end.assert_called_with('S0_板块预筛选', 2)
    assert "S0 目标板块 (1个): ['银行']" in caplog.text
    assert "S0 目标板块 (1个): ['白酒']" in caplog.text


def test_normal_market_deduplicates_and_preserves_first_sector(pipeline):
    pipeline.config.s0_sector_count_normal = 2

    assert pipeline._run_stage0() == ['000001', '000002', '000003']
    assert pipeline._s0_sector_map == {'000001': '银行', '000002': '银行', '000003': '白酒'}


@pytest.mark.parametrize('performance', [{}, {'银行': 3.0, '白酒': float('nan')}])
def test_normal_market_falls_back_when_ranking_is_insufficient(pipeline, performance, caplog):
    pipeline.preloader.sector_performance = performance
    pipeline.config.s0_sector_count_normal = 2
    with caplog.at_level(logging.INFO):
        assert pipeline._run_stage0() == ['000004', '000005']

    assert '行业行情不足' in caplog.text and '回退固定板块' in caplog.text
    assert "S0 目标板块 (1个): ['证券']" in caplog.text


def test_normal_market_falls_back_after_constituent_supplement(pipeline, caplog):
    pipeline.config.s0_sector_count_normal = 1
    pipeline.config.s0_min_stocks = 3
    pipeline.config.target_sectors = ['证券', '白酒']
    with caplog.at_level(logging.INFO):
        assert pipeline._run_stage0() == ['000004', '000005', '000002', '000003']

    SectorFilter._get_constituent_stocks_via_akshare.assert_called_once_with(['银行'])
    assert pipeline._s0_sector_map == {
        '000004': '证券', '000005': '证券', '000002': '白酒', '000003': '白酒',
    }
    assert '动态板块成分股不足 (2/3 只)，回退固定板块' in caplog.text
    assert "S0 目标板块 (2个): ['证券', '白酒']" in caplog.text


def test_normal_market_retains_dynamic_sectors_when_supplement_reaches_minimum(pipeline):
    pipeline.config.s0_sector_count_normal = 1
    pipeline.config.s0_min_stocks = 3
    sector_filter = SectorFilter(pipeline.preloader, pipeline.config)

    def supplement(sectors):
        sector_filter.stock_sector_map['000003'] = sectors[0]
        return ['000002', '000003']

    sector_filter._get_constituent_stocks_via_akshare = supplement
    codes, mapping = sector_filter.filter(max_sectors=1, fallback_to_fixed=True)

    assert codes == ['000001', '000002', '000003']
    assert set(mapping.values()) == {'银行'}


def test_bear_market_keeps_existing_top_ten_behavior(pipeline, caplog):
    pipeline.regime = 'bear'
    pipeline.config.s0_sector_count_normal = 1
    pipeline.preloader.sector_performance.update({f'行业{i}': 0.0 for i in range(8)})
    pipeline.preloader.sector_performance['证券'] = -1.0
    with caplog.at_level(logging.INFO):
        assert pipeline._run_stage0() == ['000001', '000002', '000003']

    assert 'S0 目标板块 (10个)' in caplog.text
    assert '回退固定板块' not in caplog.text


def test_bear_market_still_expands_to_keyword_industries_when_ranking_missing(pipeline, caplog):
    pipeline.regime = 'bear'
    pipeline.preloader.sector_performance = {}

    assert set(pipeline._run_stage0()) == {'000001', '000002', '000003', '000004', '000005'}
    assert 'S0 熊市回退: 因缺少行业行情数据，扩展至全部' in caplog.text


def test_normal_market_count_is_configurable_and_zero_selects_fixed(pipeline, monkeypatch, caplog):
    assert pipeline.config.s0_sector_count_normal == 8
    monkeypatch.setenv('S0_SECTOR_COUNT_NORMAL', '0')
    pipeline.config = SystemConfig(target_sectors=['证券'], s0_min_stocks=2)
    with caplog.at_level(logging.INFO):
        assert pipeline._run_stage0() == ['000004', '000005']

    assert pipeline.config.s0_sector_count_normal == 0
    assert "S0 目标板块 (1个): ['证券']" in caplog.text
    assert '回退固定板块' not in caplog.text
