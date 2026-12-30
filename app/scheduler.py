"""Pay-cycle scheduler.

The expected salary date never triggers a split. Splits are triggered by confirmed salary credits.
The scheduler handles missed runs (confirmed credits without an automatic split), reconciles
pending transfers with the provider, and retries failed transfers within the attempt limit.
"""

import logging

from apscheduler.schedulers.background import BackgroundScheduler

from app.core.config import get_settings
from app.db.session import SessionLocal
from app.providers import get_email_provider, get_payment_provider
from app.services.splits import process_missed_splits, reconcile_pending_transfers, retry_failed_transfers

logger = logging.getLogger(__name__)


def run_maintenance() -> dict:
    db = SessionLocal()
    payments = get_payment_provider()
    email = get_email_provider()
    try:
        missed = process_missed_splits(db, payments, email)
        db.commit()
        reconciled = reconcile_pending_transfers(db, payments, email)
        db.commit()
        retried = retry_failed_transfers(db, payments, email)
        db.commit()
        result = {"missed_splits": missed, "reconciled": reconciled, "retried": retried}
        logger.info("scheduler maintenance %s", result)
        return result
    except Exception:
        db.rollback()
        logger.exception("scheduler maintenance failed")
        return {"error": True}
    finally:
        db.close()


def start_scheduler() -> BackgroundScheduler | None:
    s = get_settings()
    if not s.scheduler_enabled:
        return None
    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(run_maintenance, "interval", minutes=s.scheduler_interval_minutes, id="paysplit-maintenance",
                      max_instances=1, coalesce=True)
    scheduler.start()
    return scheduler
