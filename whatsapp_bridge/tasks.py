"""Celery tasks for scheduled multi-tenant WhatsApp birthday wishes."""

from celery import shared_task

from .services import dispatch_scheduled_whatsapp_messages, queue_due_birthday_wishes


@shared_task(name="whatsapp_bridge.queue_due_birthday_wishes")
def queue_due_birthday_wishes_task():
    return queue_due_birthday_wishes()


@shared_task(name="whatsapp_bridge.dispatch_scheduled_whatsapp_messages")
def dispatch_scheduled_whatsapp_messages_task():
    return dispatch_scheduled_whatsapp_messages()
