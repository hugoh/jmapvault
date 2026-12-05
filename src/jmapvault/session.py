from urllib.parse import urlsplit

import httpx
from jmap.aio import AsyncJMAPClient
from jmap.discovery import WELL_KNOWN_PATH

from jmapvault.config import ProfileConfig
from jmapvault.retry import build_retry_policy


def session_url_for(server: str) -> str:
    if urlsplit(server).path in ("", "/"):
        return f"{server.rstrip('/')}{WELL_KNOWN_PATH}"
    return server


async def connect(profile: ProfileConfig, auth: httpx.Auth) -> AsyncJMAPClient:
    policy = build_retry_policy(profile.retries)
    experimental = "calendars" in profile.types
    if profile.server:
        return await AsyncJMAPClient.connect(
            session_url_for(profile.server),
            auth=auth,
            retry_policy=policy,
            experimental=experimental,
        )
    return await AsyncJMAPClient.discover(
        profile.user, auth=auth, retry_policy=policy, experimental=experimental
    )
