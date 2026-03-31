from __future__ import annotations


class ServiceError(Exception):
	def __init__(
		self,
		message: str,
		*,
		status_code: int = 500,
		code: str | None = None,
		retryable: bool | None = None,
		details: dict | None = None,
	) -> None:
		super().__init__(message)
		self.message = message
		self.status_code = status_code
		self.code = code
		self.retryable = retryable
		self.details = details or {}

	def to_problem_details(self) -> dict:
		payload: dict = {
			"title": self.code or "error",
			"status": self.status_code,
			"detail": self.message,
		}
		if self.details:
			payload.update(self.details)
		return payload


class ValidationError(ServiceError):
	def __init__(self, message: str, *, code: str = "validation_error", details: dict | None = None):
		super().__init__(message, status_code=400, code=code, details=details)


class UnauthorizedError(ServiceError):
	def __init__(self, message: str = "Unauthorized", *, code: str = "unauthorized"):
		super().__init__(message, status_code=401, code=code)


class NotFoundError(ServiceError):
	def __init__(self, message: str = "Not found", *, code: str = "not_found"):
		super().__init__(message, status_code=404, code=code)


class ConflictError(ServiceError):
	def __init__(self, message: str = "Conflict", *, code: str = "conflict"):
		super().__init__(message, status_code=409, code=code)


class UnprocessableError(ServiceError):
	def __init__(self, message: str = "Unprocessable", *, code: str = "unprocessable"):
		super().__init__(message, status_code=422, code=code)


class DependencyError(ServiceError):
	def __init__(
		self,
		message: str,
		*,
		code: str = "dependency_error",
		retryable: bool | None = None,
		details: dict | None = None,
	):
		super().__init__(
			message,
			status_code=503,
			code=code,
			retryable=retryable,
			details=details,
		)

