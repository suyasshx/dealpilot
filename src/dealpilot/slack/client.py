"""Slack Web API client (the few methods we use), over httpx.

Slack quirks handled here:
- Errors come back as HTTP 200 with {"ok": false, "error": "..."}; we raise on those.
- Rate limits are HTTP 429 with Retry-After; we raise a transient error so the job retries.
"""

from typing import Any, Protocol

import httpx

from dealpilot.core.config import Settings

# Errors where a retry can't help (bad token, missing scope, unknown channel).
_PERMANENT = {
    "invalid_auth", "not_authed", "account_inactive", "token_revoked", "missing_scope",
    "channel_not_found", "not_in_channel", "is_archived", "invalid_blocks", "user_not_found",
}  # fmt: skip


class SlackError(Exception):
    def __init__(self, method: str, error: str, retry_after: float | None = None) -> None:
        super().__init__(f"Slack {method} failed: {error}")
        self.error = error
        self.retry_after = retry_after

    @property
    def permanent(self) -> bool:
        return self.error in _PERMANENT


class SlackClient(Protocol):
    async def post_message(
        self, channel: str, text: str, blocks: list[dict[str, Any]]
    ) -> tuple[str, str]:
        """Returns (channel_id, ts): what is needed to update the message later."""
        ...

    async def update_message(
        self, channel: str, ts: str, text: str, blocks: list[dict[str, Any]]
    ) -> None: ...

    async def open_view(self, trigger_id: str, view: dict[str, Any]) -> None: ...

    async def respond(self, response_url: str, text: str) -> None:
        """A short ephemeral reply to the user who clicked (only they see it)."""
        ...


class HttpSlackClient:
    def __init__(self, token: str, base_url: str, http: httpx.AsyncClient | None = None) -> None:
        self._http = http or httpx.AsyncClient(timeout=10)
        self._base = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"}

    async def _call(self, method: str, body: dict[str, Any]) -> dict[str, Any]:
        response = await self._http.post(f"{self._base}/{method}", json=body, headers=self._headers)
        if response.status_code == 429:
            retry_after = float(response.headers.get("Retry-After", "1"))
            raise SlackError(method, "ratelimited", retry_after)
        response.raise_for_status()
        data: dict[str, Any] = response.json()
        if not data.get("ok"):
            raise SlackError(method, str(data.get("error", "unknown_error")))
        return data

    async def post_message(
        self, channel: str, text: str, blocks: list[dict[str, Any]]
    ) -> tuple[str, str]:
        data = await self._call(
            "chat.postMessage", {"channel": channel, "text": text, "blocks": blocks}
        )
        return str(data["channel"]), str(data["ts"])

    async def update_message(
        self, channel: str, ts: str, text: str, blocks: list[dict[str, Any]]
    ) -> None:
        await self._call(
            "chat.update", {"channel": channel, "ts": ts, "text": text, "blocks": blocks}
        )

    async def open_view(self, trigger_id: str, view: dict[str, Any]) -> None:
        await self._call("views.open", {"trigger_id": trigger_id, "view": view})

    async def respond(self, response_url: str, text: str) -> None:
        # The URL comes from the (signed) payload; still, only ever post to Slack itself.
        if httpx.URL(response_url).host != "hooks.slack.com":
            raise SlackError("respond", "response_url is not a hooks.slack.com URL")
        await self._http.post(
            response_url,
            json={"response_type": "ephemeral", "replace_original": False, "text": text},
        )


def build_slack_client(settings: Settings) -> SlackClient | None:
    """None without a bot token: reviews are then only logged (use `dealpilot review`)."""
    if settings.slack_bot_token is None:
        return None
    return HttpSlackClient(settings.slack_bot_token.get_secret_value(), settings.slack_api_base_url)
