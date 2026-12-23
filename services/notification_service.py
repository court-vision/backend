"""
The alert sender (cv_core.notifications, on the shared tables through cv_core.db.alerts) with this
service's settings: its Resend key and address, and its push key.
"""

from cv_core.db.alerts import AlertSender

from core.settings import settings


class NotificationService(AlertSender):
    """The sender with this service's settings (read when it is made)."""

    def __init__(self):
        super().__init__(settings)
