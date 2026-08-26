"""Cloudflare Workers entry point.

Bridges the Workers runtime to the same FastAPI app that runs locally. Three jobs:

  1. Point app.db at the D1 binding, for a request or for a Cron Trigger.
  2. Copy Worker secrets into os.environ, because the app reads configuration
     from there and Workers has no process environment of its own.
  3. Run the daily settle and earnings-refresh jobs when their cron fires.

Everything else - routes, templates, maths - is the unmodified app package.
"""

import os

import asgi
from workers import WorkerEntrypoint

from app import backend, jobs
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


def _bind(env) -> None:
    """Prepare the environment and bind D1 for the current task.

    ContextVars are per-task, so concurrent requests in the same isolate cannot
    see each other's backend, and a cron firing mid-request cannot steal one.
    """
    _load_env(env)
    database = getattr(env, "DB", None)
    if database is not None:
        backend.set_backend(backend.D1Backend(database))


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        _bind(self.env)
        return await asgi.fetch(app, request, self.env)

    async def scheduled(self, controller, *_unused):
        """Run the job belonging to the cron that fired.

        `*_unused` absorbs the env and ctx arguments the runtime passes to the
        module-style handler; on this class they are already `self.env` and
        `self.ctx`, so the extras are ignored rather than depended upon.

        Nothing is caught here. An exception marks the run failed in the
        Cron Triggers dashboard, which is the only way a silently skipped
        settlement would ever be noticed.

        The summary is logged rather than returned: Cloudflare discards a
        scheduled handler's return value, and handing a Python dict back across
        the JS boundary is one more thing that can fail for no gain.
        """
        _bind(self.env)
        summary = await jobs.run_cron(controller.cron)
        for line in summary["lines"]:
            print(line)
