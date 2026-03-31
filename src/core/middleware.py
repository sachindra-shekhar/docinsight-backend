from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from core.config import get_settings


def install_middleware(app: FastAPI) -> None:
	settings = get_settings()

	# For local dev, allow localhost/127.0.0.1 (any port) by default.
	# In production, set DOCINSIGHTS_CORS_ALLOW_ORIGIN_REGEX accordingly.
	app.add_middleware(
		CORSMiddleware,
		#allow_origin_regex=settings.cors_allow_origin_regex,
		allow_origins=["*"],  # Ignored when allow_origin_regex is set.
		allow_credentials=True,
		allow_methods=["*"],
		allow_headers=["*"],
	)

