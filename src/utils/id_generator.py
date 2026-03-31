from __future__ import annotations

import os
import time


_CROCKFORD32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _encode_crockford_base32(value: int, length: int) -> str:
	chars = []
	for _ in range(length):
		chars.append(_CROCKFORD32[value & 31])
		value >>= 5
	return "".join(reversed(chars))


def new_ulid() -> str:
	"""Generate a ULID (26 chars, Crockford base32).

	This is a simplified implementation sufficient for ID generation (no monotonicity).
	"""

	timestamp_ms = int(time.time() * 1000)
	if timestamp_ms >= (1 << 48):
		timestamp_ms = timestamp_ms % (1 << 48)
	randomness = int.from_bytes(os.urandom(10), "big")
	ulid_int = (timestamp_ms << 80) | randomness
	return _encode_crockford_base32(ulid_int, 26)


def new_document_id() -> str:
	return f"doc_{new_ulid()}"


def new_process_job_id() -> str:
	return f"proc_{new_ulid()}"


def new_export_job_id() -> str:
	return f"exp_{new_ulid()}"


def new_summary_job_id() -> str:
	return f"sum_{new_ulid()}"

