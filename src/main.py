from __future__ import annotations

from fastapi import FastAPI

from api.routes import router
from api.errors import install_exception_handlers


def create_app() -> FastAPI:
	app = FastAPI(title="DocInsights API", version="1.0.0")
	install_exception_handlers(app)
	app.include_router(router)
	return app


app = create_app()


if __name__ == "__main__":
	import uvicorn
	uvicorn.run(app, host="localhost", port=8000)