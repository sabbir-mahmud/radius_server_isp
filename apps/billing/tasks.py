"""Billing background tasks."""

import logging

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(ignore_result=True)
def generate_invoices_task():
    """Raise invoices for auto-renew subscribers approaching period end.

    Idempotent: a subscriber with an open invoice already covering the coming
    period is skipped, so running twice in a day does not double-bill.
    """
    from .services import generate_invoices

    created = generate_invoices()
    if created:
        logger.info('raised %s invoice(s)', len(created))
    return len(created)
