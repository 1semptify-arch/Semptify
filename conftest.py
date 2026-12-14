"""Pytest process bootstrap.

This file is intentionally import-light: pytest loads it before importing test
modules or the ``app`` package. The settings layer evaluates environment
variables at import time, so test mode must be enabled here rather than inside
individual test modules.
"""

import os

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SECURITY_MODE", "open")
