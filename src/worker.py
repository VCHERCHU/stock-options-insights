"""Cloudflare Workers entry point.

Bridges the Workers runtime to the same FastAPI app that runs locally. Two jobs:

  1. Point app.db at the D1 binding for the duration of each request.
  2. Copy Worker secrets into os.environ, because the app reads configuration
     from there and Workers has no process environment of its own.

Everything else - routes, templates, maths - is the unmodified app package.
"""

import os

import asgi
from workers import WorkerEntrypoint

from app import backend
from app.main import app

# Secrets and vars that the app expects to find in the environment. Copied on the
# first request; a Worker isolate is reused, so this happens once per cold start.
_ENV_KEYS = ("ANTHROPIC_API_KEY", "SESSION_SECRET", "COOKIE_SECURE")

_env_loaded = False


def _load_env(env) -> None:
    global _env_loaded
    if _env_loaded:
        return
    for key in _ENV_KEYS:
        value = getattr(env, key, None)
        if value is not None:
            os.environ[key] = str(value)
    _env_loaded = True


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        _load_env(self.env)

        # Bind D1 for this request. ContextVars are per-task, so concurrent
        # requests in the same isolate cannot see each other's backend.
        database = getattr(self.env, "DB", None)
        if database is not None:
            backend.set_backend(backend.D1Backend(database))

        return await asgi.fetch(app, request, self.env)
