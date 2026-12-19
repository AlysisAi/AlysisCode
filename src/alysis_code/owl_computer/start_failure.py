"""Why a computer service could not start, as a fixed code the app explains in the person's language.

Both the owl computer service (``alysis computer serve``) and old Owls' local service report a
failed start this way.
"""

from __future__ import annotations

import errno


def start_failure_code(error: BaseException) -> str:
    """Why the service could not start, as a code the app shows in the person's language.

    Only a fixed code crosses to the app: exception text can carry paths or settings, and the
    app has to explain the failure in its own words and language anyway.
    """
    text = str(error).lower()
    disk_full = (
        (
            isinstance(error, OSError)
            and (error.errno == errno.ENOSPC or getattr(error, "winerror", None) in (39, 112))
        )
        or "disk is full" in text
        or "no space left" in text
    )
    if disk_full:
        return "disk_full"
    if isinstance(error, OSError):
        return "storage"
    if isinstance(error, ValueError):
        return "settings"
    return "internal"
