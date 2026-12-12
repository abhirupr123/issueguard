"""Errors the API turns into HTTP responses, plus job failures.

PermanentJobError is not an HTTP error. It tells the worker the same bytes
will fail again, so retrying on a timer would only waste attempts.
"""


class IPOLensError(Exception):
    status_code = 400
    code = "bad_request"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class BadRequest(IPOLensError):
    status_code = 400
    code = "bad_request"


class Unauthorized(IPOLensError):
    status_code = 401
    code = "unauthorized"


class Forbidden(IPOLensError):
    status_code = 403
    code = "forbidden"


class NotFound(IPOLensError):
    status_code = 404
    code = "not_found"


class Conflict(IPOLensError):
    status_code = 409
    code = "conflict"


class PayloadTooLarge(IPOLensError):
    status_code = 413
    code = "payload_too_large"


class UnsupportedMedia(IPOLensError):
    status_code = 415
    code = "unsupported_media"


class QueueSaturated(IPOLensError):
    """The caller should retry after workers drain the queue.

    Raised before any blob write or database insert for that request.
    """

    status_code = 503
    code = "queue_saturated"

    def __init__(self, message: str, *, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PermanentJobError(Exception):
    """The payload itself is wrong. A backoff will not fix it."""


class StorageIntegrityError(Exception):
    """The bytes do not match the content address, or a write would replace them.

    Re-putting the same bytes is not an error. A different payload under an
    existing sha256, a key that is not the sha256 of the payload, or a file
    whose bytes no longer hash to its name is an integrity failure.
    """
