"""GTS Agency Python SDK. Build an ``agency_sdk.client.AgencyClient`` to call the platform.

The names below are re-exported for convenience; importing the package stays light (DTOs only).
"""

from agency_sdk.delegates.files_dto import FilesUploadError, UploadLimits
from agency_sdk.delegates.graphs_dto import KnowledgeGraphEntry, KnowledgeGraphList
from agency_sdk.delegates.locks_dto import (
    AcquireResult,
    LockAuthError,
    LockBackendUnavailable,
    LockError,
    LockLeaseEnded,
    LockOutcomeUnknown,
    LockQuotaExceeded,
    LockRateLimited,
    LockValidationError,
    RenewResult,
)

__all__ = [
    "AcquireResult",
    "FilesUploadError",
    "KnowledgeGraphEntry",
    "KnowledgeGraphList",
    "LockAuthError",
    "LockBackendUnavailable",
    "LockError",
    "LockLeaseEnded",
    "LockOutcomeUnknown",
    "LockQuotaExceeded",
    "LockRateLimited",
    "LockValidationError",
    "RenewResult",
    "UploadLimits",
]
