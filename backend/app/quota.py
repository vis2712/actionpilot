"""Daily limits on agent runs. Each run makes several LLM calls, so on a public demo where anyone can sign up these
limits stop one user (or a script) from using up the whole day's LLM quota. Set either limit to 0 to turn it off."""

from uuid import UUID

from fastapi import HTTPException, status

from app.config import settings
from app.db import get_pool


async def claim_run(owner_id: str, meeting_id: str | UUID) -> None:
    """Raises 429 if a daily limit is reached; otherwise records one agent run for `owner_id`."""
    async with get_pool().connection() as conn:
        if settings.max_runs_per_user_per_day or settings.max_runs_per_day:
            cur = await conn.execute(
                """SELECT count(*) FILTER (WHERE owner_id = %s) AS mine, count(*) AS everyone
                   FROM agent_runs WHERE created_at > now() - interval '1 day'""",
                (owner_id,),
            )
            used = await cur.fetchone()
            if settings.max_runs_per_user_per_day and used["mine"] >= settings.max_runs_per_user_per_day:
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    f"Daily limit reached ({settings.max_runs_per_user_per_day} agent runs per day). "
                    "Try again tomorrow.",
                )
            if settings.max_runs_per_day and used["everyone"] >= settings.max_runs_per_day:
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    "This demo has reached its daily limit of agent runs. Please try again tomorrow.",
                )
        await conn.execute("INSERT INTO agent_runs (owner_id, meeting_id) VALUES (%s, %s)", (owner_id, meeting_id))
