class AppError(Exception):
    def __init__(self, status_code: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


def bad_request(message: str, code: str = "bad_request", **details) -> AppError:
    return AppError(400, code, message, details)


def unauthorized(message: str = "Authentication required", code: str = "unauthorized") -> AppError:
    return AppError(401, code, message)


def forbidden(message: str = "Forbidden", code: str = "forbidden", **details) -> AppError:
    return AppError(403, code, message, details)


def not_found(message: str = "Not found", code: str = "not_found") -> AppError:
    return AppError(404, code, message)


def conflict(message: str, code: str = "conflict", **details) -> AppError:
    return AppError(409, code, message, details)


def kyc_required(action: str) -> AppError:
    return AppError(
        403,
        "kyc_required",
        f"Identity verification must be approved before you can {action}.",
        {"next_step": "Complete KYC (NIN or BVN plus liveness) and wait for approval."},
    )
