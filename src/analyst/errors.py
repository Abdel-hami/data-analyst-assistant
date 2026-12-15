"""Expected service errors, safe to return through the API."""


class ServiceError(Exception):
    status_code = 400
    code = "invalid_request"


class NotFound(ServiceError):
    status_code = 404
    code = "not_found"


class SessionBusy(ServiceError):
    status_code = 409
    code = "session_busy"


class CapacityExceeded(ServiceError):
    status_code = 429
    code = "capacity_exceeded"


class PolicyError(Exception):
    """An operation violated an application policy or resource bound."""
