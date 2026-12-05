"""PFE Radar — Azure Function App (Python v2 model).

One timer-triggered function pilots the API's daily maintenance:
at 06:20 UTC every day it asks the production API (on the Azure VM)
to re-synchronise its Azure AI Search index and to delete the
offers whose stated expiry has passed. The VM's own systemd timers
keep doing the same jobs independently — this function is the
serverless pilot on top, not a replacement.

Configuration (Function App application settings):

- ``PFE_RADAR_API_URL`` — base URL of the API,
  e.g. ``http://68.210.144.14:8000``
- ``PFE_RADAR_ADMIN_KEY`` — the API's ``ADMIN_KEY`` value, sent as
  the ``X-Admin-Key`` header.

Deploy: publish this folder to the ``pfe-radar-func`` Function App
(Flex Consumption, Python 3.11). Not deployed by the build — see
the project README for the deployment state.
"""

from __future__ import annotations

import logging
import os

import azure.functions as func
import requests

app = func.FunctionApp()

# The endpoints to call, in order: refresh the search index first so
# it never points at offers the cleanup is about to remove for long.
ADMIN_ENDPOINTS = ("/admin/sync-search", "/admin/cleanup")
REQUEST_TIMEOUT_SECONDS = 120


@app.timer_trigger(
    schedule="0 20 6 * * *",
    arg_name="timer",
    run_on_startup=False,
    use_monitor=True,
)
def daily_maintenance(timer: func.TimerRequest) -> None:
    """Call the API's admin endpoints once a day (06:20 UTC)."""
    if timer.past_due:
        logging.warning("Timer is past due; running the maintenance anyway.")

    api_url = (os.environ.get("PFE_RADAR_API_URL") or "").rstrip("/")
    admin_key = os.environ.get("PFE_RADAR_ADMIN_KEY") or ""
    if not api_url or not admin_key:
        logging.error(
            "PFE_RADAR_API_URL / PFE_RADAR_ADMIN_KEY are not configured; "
            "daily maintenance skipped."
        )
        return

    headers = {"X-Admin-Key": admin_key}
    for path in ADMIN_ENDPOINTS:
        url = f"{api_url}{path}"
        try:
            response = requests.post(
                url, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS
            )
        except requests.RequestException:
            logging.exception("POST %s failed (transport error)", url)
            continue
        logging.info(
            "POST %s -> HTTP %s: %s",
            url,
            response.status_code,
            response.text[:500],
        )
