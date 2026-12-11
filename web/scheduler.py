"""APScheduler integration for daily 14:35 pipeline + 15:30 P&L update."""

from __future__ import annotations

import logging
import os
from datetime import datetime, date
from flask import Flask

logger = logging.getLogger(__name__)


def _scheduled_log(run_id: int, stage: str, level: str, message: str) -> None:
    from web.models import db, PipelineLog

    db.session.add(PipelineLog(
        run_id=run_id,
        stage=stage,
        level=level,
        message=message,
        timestamp=datetime.now(),
    ))
    db.session.commit()


def _prepare_scheduled_run(today: date):
    from web.models import db, PipelineRun

    existing = PipelineRun.query.filter_by(trading_date=today).first()
    if existing and existing.status in ("running", "pending"):
        return None, f"Pipeline is already running today ({today})"

    if existing:
        # Overwrite earlier completed/failed runs with fresh scheduled execution
        from web.services.pipeline_service import restart_pipeline_run
        if not restart_pipeline_run(existing):
            return None, 'Pipeline generation changed; retry later'
        run = existing
    else:
        run = PipelineRun(
            trading_date=today,
            status="running",
            started_at=datetime.now(),
        )
        db.session.add(run)
    db.session.commit()
    return run, ""


def _execute_scheduled_pipeline(app: Flask) -> None:
    """Run the scheduled pipeline once, reusing failed same-day runs."""
    with app.app_context():
        from web.models import db, PipelineRun
        from web.services.pipeline_service import PipelineService, save_pipeline_results, finish_pipeline_run

        today = date.today()

        if today.weekday() >= 5:
            app.logger.info(f"{today} is weekend, skipping pipeline")
            return

        run, skip_reason = _prepare_scheduled_run(today)
        if run is None:
            app.logger.info(skip_reason)
            return

        _scheduled_log(run.id, "SYS", "INFO", f"Scheduled pipeline starting for {today}")
        app.logger.info(f"Scheduled pipeline starting for {today}")

        def on_log(stage: str, level: str, message: str):
            _scheduled_log(run.id, stage, level, message)

        try:
            service = PipelineService(log_callback=on_log)
            service.run_id = run.id
            results = service.run(test_mode=False)
            if results.get("error"):
                raise RuntimeError(str(results["error"]))

            save_pipeline_results(run.id, results)

            finish_pipeline_run(run.id, 'completed', results, service)

            app.logger.info(f"Pipeline completed for {today}")

        except Exception as e:
            import traceback

            app.logger.error(f"Pipeline failed for {today}: {e}")
            app.logger.error(traceback.format_exc()[-500:])
            _scheduled_log(run.id, "SYS", "ERROR", f"Scheduled pipeline failed: {e}")
            _scheduled_log(run.id, "SYS", "ERROR", traceback.format_exc()[-500:])
            try:
                finish_pipeline_run(run.id, 'failed', locals().get('results', {}), locals().get('service'))
            except Exception:
                pass


def _run_shadow_job(app, *, post_close):
    try:
        from pathlib import Path
        from zoneinfo import ZoneInfo
        from data_provider.snapshot_store import SnapshotStore
        from orchestration.config import SystemConfig
        from web.models import SystemConfig as DbConfig

        with app.app_context():
            config = SystemConfig()
            now = datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
            day = now.strftime("%Y%m%d")
            configured_root = (DbConfig.query.filter_by(key="live.live_snapshot_dir").first()
                               or DbConfig.query.filter_by(key="live_snapshot_dir").first())
            root = configured_root.value if configured_root else config.live_snapshot_dir
            store = SnapshotStore(root)
            if post_close:
                from orchestration.shadow_sampling import record_post_close
                result = record_post_close(store, now)
            else:
                from analysis.shadow_tracker import LivePriceSource
                from tools.shadow_tracker import write_report
                report = write_report(root, LivePriceSource(), Path("reports/shadow") / day,
                                      day, costs=config.get_shadow_costs())
                result = {"status": "ok", "report": str(report)}
    except Exception as exc:
        app.logger.warning("Shadow job failed (post_close=%s)", post_close, exc_info=True)
        result = {"status": "error", "error": str(exc)}
    app.config["RANK_POST_STATUS" if post_close else "SHADOW_TRACKER_STATUS"] = result
    return result


def init_scheduler(app: Flask) -> None:
    """Set up APScheduler for daily auto-execution on trading days.

    Jobs:
    - 14:35 — Pipeline execution (S0 → S4)
    - 15:30 — Update simulated positions P&L and recommendation tracking
    - 16:00 — Update recommendation tracking (fallback, after data settles)

    Called from app factory after DB is ready.
    """
    if os.getenv("WEB_SCHEDULER_ENABLED", "true").lower() not in ("true", "1", "yes"):
        app.config["SCHEDULER_ACTIVE"] = False
        app.logger.info("APScheduler disabled by WEB_SCHEDULER_ENABLED")
        return

    try:
        from apscheduler.schedulers.background import BackgroundScheduler
    except ImportError:
        app.config["SCHEDULER_ACTIVE"] = False
        app.logger.warning("APScheduler not installed — daily auto-run disabled")
        return

    scheduler = BackgroundScheduler(daemon=True)

    # ── 14:35 Pipeline Job ─────────────────────────────────

    def daily_pipeline_job():
        _execute_scheduled_pipeline(app)

    # ── 15:30 P&L Update Job ───────────────────────────────

    def daily_pnl_update():
        with app.app_context():
            from web.services.simulation_service import SimulationService

            today = date.today()
            if today.weekday() >= 5:
                return

            app.logger.info(f"Running daily P&L update for {today}")
            try:
                pos = SimulationService.update_all_open_positions()
                track = SimulationService.update_recommendation_tracking()
                app.logger.info(
                    f"P&L update: {pos['updated']} updated, "
                    f"{pos['stopped_out']} stopped, {pos['take_profit']} took profit, "
                    f"{track} tracking records"
                )
            except Exception as e:
                app.logger.error(f"P&L update failed: {e}")

    # ── Register Jobs ──────────────────────────────────────

    scheduler.add_job(
        daily_pipeline_job,
        "cron",
        hour=14,
        minute=35,
        timezone="Asia/Shanghai",
        misfire_grace_time=300,  # allow 5 min late
        id="daily_pipeline",
        name="Daily Late Session Pipeline",
        replace_existing=True,
    )

    scheduler.add_job(
        daily_pnl_update,
        "cron",
        hour=15,
        minute=30,
        timezone="Asia/Shanghai",
        misfire_grace_time=300,
        id="daily_pnl_update",
        name="Daily P&L and Tracking Update",
        replace_existing=True,
    )

    # ── Intraday Price Refresh (every 30 min during market hours) ──

    def intraday_price_refresh():
        with app.app_context():
            from web.services.simulation_service import SimulationService
            from datetime import date as _date

            today = _date.today()
            if today.weekday() >= 5:
                return
            now_hour = datetime.now().hour
            if now_hour < 9 or now_hour > 15:
                return

            app.logger.info(f"Intraday price refresh at {datetime.now().strftime('%H:%M')}")
            try:
                pos = SimulationService.update_all_open_positions()
                track = SimulationService.update_recommendation_tracking()
                app.logger.info(
                    f"Intraday: {pos['updated']} updated, "
                    f"{pos['stopped_out']} stopped, {pos['take_profit']} took profit"
                )
            except Exception as e:
                app.logger.error(f"Intraday refresh failed: {e}")

    scheduler.add_job(
        intraday_price_refresh,
        "cron",
        hour="9-15",
        minute="0,30",
        timezone="Asia/Shanghai",
        misfire_grace_time=120,
        id="intraday_price_refresh",
        name="Intraday Price Refresh (every 30 min)",
        replace_existing=True,
    )

    from orchestration.config import SystemConfig

    config = SystemConfig()
    for enabled, job, hour, minute, post_close in (
        (config.rank_post_close_enabled, "rank_post_close", 15, 5, True),
        (config.shadow_tracker_enabled, "shadow_tracker", 16, 10, False),
    ):
        if enabled:
            scheduler.add_job(
                _run_shadow_job, "cron", args=[app], kwargs={"post_close": post_close},
                day_of_week="mon-fri", hour=hour, minute=minute, timezone="Asia/Shanghai",
                id=job, max_instances=1, misfire_grace_time=300, replace_existing=True,
            )

    scheduler.start()
    app.config["SCHEDULER_ACTIVE"] = True
    app.config["SCHEDULER"] = scheduler
    app.config["SCHEDULER_NEXT_RUN_TIME"] = scheduler.get_job("daily_pipeline").next_run_time
    app.logger.info("APScheduler started (Asia/Shanghai): pipeline at 14:35, P&L at 15:30, intraday refresh :00/:30")
    app.logger.info(f"Scheduler running: {scheduler.running}, next: {scheduler.get_job('daily_pipeline').next_run_time}")
