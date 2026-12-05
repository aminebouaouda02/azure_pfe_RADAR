"""Pytest bootstrap: makes the project root importable (``import app``).

Also pins the managed-layer settings to "not configured": a developer
machine (or the production VM) may carry a real ``.env`` with Azure
credentials, and ``app.config`` loads it at import time — without
this, tests would silently call the live services. Tests that
exercise the configured paths monkeypatch them explicitly. Empty
strings are used (rather than deleting the variables) so the
``load_dotenv`` call in :mod:`app.config` cannot re-fill them.
"""

import os

os.environ["AZURE_SEARCH_ENDPOINT"] = ""
os.environ["AZURE_SEARCH_API_KEY"] = ""
os.environ["AZURE_STORAGE_CONNECTION_STRING"] = ""
os.environ["KEYVAULT_URI"] = ""
os.environ["ADMIN_KEY"] = ""
