"""Log logins, logouts, and failed logins (I180). Usernames only, never passwords."""

import logging

from django.contrib.auth.signals import user_logged_in, user_logged_out, user_login_failed
from django.dispatch import receiver

logger = logging.getLogger("catalog.auth")


@receiver(user_logged_in)
def log_login(sender, request, user, **kwargs):
    logger.info("Login: %s", user.username)


@receiver(user_logged_out)
def log_logout(sender, request, user, **kwargs):
    logger.info("Logout: %s", user.username if user else "unknown")


@receiver(user_login_failed)
def log_login_failed(sender, credentials, request=None, **kwargs):
    # Django already replaces the password in `credentials` with stars; we only log the username.
    logger.warning("Failed login for username %r", credentials.get("username", ""))
