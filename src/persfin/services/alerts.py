"""Outgoing alerts and health signals for unattended runs."""

import httpx

from persfin.core.config import get_settings


def send_alert(title: str, message: str) -> None:
    """Send a push alert through ntfy. Never include account details.

    Raises:
        ValueError: If no ntfy URL is configured.
        httpx.HTTPError: If the alert could not be delivered.
    """
    url = get_settings().ntfy_url
    if url is None:
        raise ValueError("NTFY_URL is not configured")
    with httpx.Client(timeout=15) as client:
        response = client.post(
            url.get_secret_value(),
            content=message.encode(),
            headers={"Title": title},
        )
        response.raise_for_status()


def signal_healthy() -> None:
    """Tell the external monitor that a sync completed, if one is configured."""
    url = get_settings().healthcheck_url
    if url is None:
        return
    with httpx.Client(timeout=15) as client:
        client.get(url.get_secret_value()).raise_for_status()
