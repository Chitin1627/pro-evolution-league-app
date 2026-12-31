import asyncio
import logging
from typing import Optional

import httpx

logger = logging.getLogger(__name__)


class LeagueApiClient:
    """Used once per week at `deadline + 5s` to try waking Render before NeonDB fallback."""

    def __init__(self, base_url: str, bot_secret: str, timeout: float = 60.0) -> None:
        self._base_url = (base_url or "").strip().rstrip("/")
        headers = {"Accept": "application/json"}
        if bot_secret:
            headers["X-Bot-Secret"] = bot_secret
        self._client: Optional[httpx.AsyncClient] = (
            httpx.AsyncClient(
                base_url=self._base_url,
                headers=headers,
                timeout=timeout,
            )
            if self._base_url
            else None
        )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def wake_render_for_cutoff(self, matchweek: int) -> bool:
        """
        Attempt GET /api/matches on Render (with 1 retry) so Render clears its RAM cache
        and enforces auto-draws. Returns False cleanly if Render blocks the IP (403),
        times out, or is unconfigured so the bot can execute its NeonDB fallback.
        """
        if self._client is None:
            return False

        for attempt in range(2):
            try:
                resp = await self._client.get(
                    "/api/matches", params={"matchweek": matchweek}
                )
                if 200 <= resp.status_code < 300:
                    return True
                logger.warning(
                    "Render wakeup returned HTTP %s on attempt %d",
                    resp.status_code,
                    attempt + 1,
                )
            except Exception as exc:
                logger.warning(
                    "Render wakeup failed on attempt %d: %s", attempt + 1, exc
                )

            if attempt == 0:
                await asyncio.sleep(3.0)

        return False
