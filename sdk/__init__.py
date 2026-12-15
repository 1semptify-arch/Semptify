"""
Semptify Python SDK

A comprehensive Python client for the Semptify 5.0 API.
Provides typed access to all Semptify services for tenant rights protection.

Usage:
    from sdk import SemptifyClient

    client = SemptifyClient(
        base_url="http://localhost:8000",
        signed_cookie="<user_id>.<server-issued-signature>",
    )

    # Upload a document
    doc = client.documents.upload("eviction_notice.pdf")

    # Get AI analysis
    analysis = client.copilot.analyze_case()
"""

from .auth import AuthClient
from .briefcase import BriefcaseClient
from .client import SemptifyClient
from .complaints import ComplaintClient
from .copilot import CopilotClient
from .documents import DocumentClient
from .exceptions import (
    AuthenticationError,
    NotFoundError,
    RateLimitError,
    SemptifyError,
    SemptifyPermissionError,
    ServerError,
    StorageRequiredError,
    UnsupportedOperationError,
    ValidationError,
)
from .timeline import TimelineClient
from .vault import VaultClient, VaultDocument

__version__ = "5.0.0"
__all__ = [
    "SemptifyClient",
    "AuthClient",
    "DocumentClient",
    "TimelineClient",
    "CopilotClient",
    "ComplaintClient",
    "BriefcaseClient",
    "VaultClient",
    "VaultDocument",
    "SemptifyError",
    "AuthenticationError",
    "SemptifyPermissionError",
    "NotFoundError",
    "ValidationError",
    "RateLimitError",
    "ServerError",
    "StorageRequiredError",
    "UnsupportedOperationError",
]
