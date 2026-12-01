"""Local Fluxer MCP server using the instance's documented HTTP API."""

import json
import mimetypes
import os
import re
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
from mcp.server.fastmcp import FastMCP

from .realtime import Gateway
from .video import VideoPublisher

mcp = FastMCP("fluxer")
ORIGIN = "https://fluxer.com"
TOKEN_FILE = Path.home() / ".config/fluxer-mcp/token"


def snowflake(value: str) -> str:
    if not re.fullmatch(r"[0-9]{1,25}", value):
        raise ValueError("ID must contain only digits.")
    return value


def token() -> str:
    value = os.environ.get("FLUXER_TOKEN", "").strip()
    if not value:
        try:
            value = TOKEN_FILE.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            raise ValueError(f"Fluxer token missing: save it in {TOKEN_FILE}") from None
    if not value or "\n" in value or "\r" in value:
        raise ValueError("Fluxer token is empty or has an invalid format.")
    return value


async def request(method: str, path: str, *, params=None, payload=None):
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
        discovery = await client.get(ORIGIN + "/.well-known/fluxer")
        discovery.raise_for_status()
        api = discovery.json()["endpoints"]["api_public"].rstrip("/")
        parsed = urlsplit(api)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "fluxer.com"
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "Unexpected Fluxer API address; refusing to send the token."
            )
        response = await client.request(
            method,
            f"{api}/v1{path}",
            headers={"Authorization": token(), "X-Fluxer-Features": "channel_threads"},
            params=params,
            json=payload,
        )
        if not response.is_success:
            # Never include response body or headers: they may contain sensitive details.
            raise ValueError(
                f"Fluxer API returned HTTP {response.status_code} for {path}."
            )
        return response.json() if response.content else None


@mcp.tool()
async def get_user_info() -> dict:
    """Get the authenticated Fluxer account's public identity."""
    user = await request("GET", "/users/@me")
    return {
        k: user.get(k)
        for k in ("id", "username", "global_name", "discriminator", "bot")
        if k in user
    }


@mcp.tool()
async def list_guilds() -> list:
    """List Fluxer communities the authenticated account belongs to."""
    return await request("GET", "/users/@me/guilds")


@mcp.tool()
async def list_guild_channels(guild_id: str) -> list:
    """List accessible channels in a Fluxer community by numeric ID."""
    return await request("GET", f"/guilds/{snowflake(guild_id)}/channels")


@mcp.tool()
async def list_private_channels() -> list:
    """List the account's private conversations."""
    return await request("GET", "/users/@me/channels")


@mcp.tool()
async def list_messages(channel_id: str, limit: int = 20, before: str = "") -> list:
    """Read recent messages in a channel; limit is 1–100, optional before is a message ID."""
    if not 1 <= limit <= 100:
        raise ValueError("Limit must be between 1 and 100.")
    params = {"limit": limit}
    if before:
        params["before"] = snowflake(before)
    return await request(
        "GET", f"/channels/{snowflake(channel_id)}/messages", params=params
    )


@mcp.tool()
async def send_message(
    channel_id: str, content: str, reply_to_message_id: str = ""
) -> dict:
    """Send a message to a Fluxer channel. Only use when explicitly requested by the user."""
    if not content.strip():
        raise ValueError("Message content must not be empty.")
    payload = {"content": content, "allowed_mentions": {"parse": []}}
    if reply_to_message_id:
        payload["message_reference"] = {"message_id": snowflake(reply_to_message_id)}
    return await request(
        "POST", f"/channels/{snowflake(channel_id)}/messages", payload=payload
    )


# Additional operations use Fluxer's documented HTTP API. Mutation tools require
# an explicit user request and are not exercised against live data by tests.


def mid(channel_id: str, message_id: str) -> str:
    return f"/channels/{snowflake(channel_id)}/messages/{snowflake(message_id)}"


def text_value(value: str, label: str = "text") -> str:
    if not value.strip():
        raise ValueError(f"{label} must not be empty")
    return value


def emoji_path(value: str) -> str:
    if not value or len(value) > 128 or "/" in value or value in (".", ".."):
        raise ValueError("Invalid emoji")
    return quote(value, safe="")


@mcp.tool()
async def list_channels(guild_id: str) -> list:
    """List community channels (Discord MCP name)."""
    return await list_guild_channels(guild_id)


@mcp.tool()
async def list_dm_channels() -> list:
    """List open private conversations (Discord MCP name)."""
    return await list_private_channels()


@mcp.tool()
async def read_messages(channel_id: str, limit: int = 50) -> list:
    """Read recent messages in a channel, up to 100."""
    return await list_messages(channel_id, limit)


@mcp.tool()
async def get_message(channel_id: str, message_id: str) -> dict:
    """Read a single message by ID."""
    return await request("GET", mid(channel_id, message_id))


@mcp.tool()
async def get_message_attachments(channel_id: str, message_id: str) -> list:
    """Get attachment metadata for one message; does not download the files."""
    return (await get_message(channel_id, message_id)).get("attachments", [])


@mcp.tool()
async def search_messages(channel_id: str, query: str, limit: int = 25) -> dict:
    """Search messages in one channel using Fluxer's search index (limit 1–25)."""
    if not 1 <= limit <= 25:
        raise ValueError("Limit must be 1–25")
    return await request(
        "POST",
        "/search/messages",
        payload={
            "channel_id": [snowflake(channel_id)],
            "context_channel_id": snowflake(channel_id),
            "content": text_value(query, "Query"),
            "hits_per_page": limit,
        },
    )


@mcp.tool()
async def edit_message(channel_id: str, message_id: str, content: str) -> dict:
    """Edit an existing message; requires an explicit user request."""
    return await request(
        "PATCH",
        mid(channel_id, message_id),
        payload={"content": text_value(content), "allowed_mentions": {"parse": []}},
    )


@mcp.tool()
async def delete_message(channel_id: str, message_id: str) -> dict:
    """Delete a message; requires an explicit user request and appropriate permissions."""
    return await request("DELETE", mid(channel_id, message_id)) or {"ok": True}


@mcp.tool()
async def add_reaction(channel_id: str, message_id: str, emoji: str) -> dict:
    """Add a Unicode or custom emoji reaction to a message."""
    return await request(
        "PUT", f"{mid(channel_id, message_id)}/reactions/{emoji_path(emoji)}/@me"
    ) or {"ok": True}


@mcp.tool()
async def remove_reaction(channel_id: str, message_id: str, emoji: str) -> dict:
    """Remove the current account's reaction from a message."""
    return await request(
        "DELETE", f"{mid(channel_id, message_id)}/reactions/{emoji_path(emoji)}/@me"
    ) or {"ok": True}


@mcp.tool()
async def list_reaction_users(channel_id: str, message_id: str, emoji: str) -> list:
    """List users who reacted with an emoji."""
    return await request(
        "GET", f"{mid(channel_id, message_id)}/reactions/{emoji_path(emoji)}"
    )


@mcp.tool()
async def list_pins(channel_id: str, limit: int = 50) -> dict:
    """List pinned messages in a channel, up to 50."""
    if not 1 <= limit <= 50:
        raise ValueError("Limit must be 1–50")
    return await request(
        "GET",
        f"/channels/{snowflake(channel_id)}/messages/pins",
        params={"limit": limit},
    )


@mcp.tool()
async def pin_message(channel_id: str, message_id: str) -> dict:
    """Pin a message in a channel."""
    return await request(
        "PUT", f"/channels/{snowflake(channel_id)}/pins/{snowflake(message_id)}"
    ) or {"ok": True}


@mcp.tool()
async def unpin_message(channel_id: str, message_id: str) -> dict:
    """Unpin a message in a channel."""
    return await request(
        "DELETE", f"/channels/{snowflake(channel_id)}/pins/{snowflake(message_id)}"
    ) or {"ok": True}


@mcp.tool()
async def mark_message_read(channel_id: str, message_id: str) -> dict:
    """Mark a channel read up to a message."""
    return await request("POST", f"{mid(channel_id, message_id)}/ack", payload={}) or {
        "ok": True
    }


@mcp.tool()
async def list_pings(limit: int = 25) -> list:
    """List recent mentions of the current account."""
    if not 1 <= limit <= 100:
        raise ValueError("Limit must be 1–100")
    return await request("GET", "/users/@me/mentions", params={"limit": str(limit)})


@mcp.tool()
async def get_guild(guild_id: str) -> dict:
    """Get information about a community."""
    return await request("GET", f"/guilds/{snowflake(guild_id)}")


@mcp.tool()
async def get_channel(channel_id: str) -> dict:
    """Get channel details, including permission overwrites when visible."""
    return await request("GET", f"/channels/{snowflake(channel_id)}")


@mcp.tool()
async def get_channel_permissions(channel_id: str) -> dict:
    """Get the channel's raw permission overwrites; this does not calculate effective permissions."""
    channel = await get_channel(channel_id)
    return {
        "channel_id": channel.get("id"),
        "permission_overwrites": channel.get("permission_overwrites", []),
    }


@mcp.tool()
async def create_channel(
    guild_id: str, name: str, type: str = "text", category_id: str = ""
) -> dict:
    """Create a text or voice channel; requires appropriate permissions."""
    if type not in ("text", "voice"):
        raise ValueError("Channel type must be text or voice")
    data = {"name": text_value(name, "Name"), "type": 0 if type == "text" else 2}
    if category_id:
        data["parent_id"] = snowflake(category_id)
    return await request(
        "POST", f"/guilds/{snowflake(guild_id)}/channels", payload=data
    )


@mcp.tool()
async def delete_channel(channel_id: str) -> dict:
    """Delete or leave a channel; requires explicit user request."""
    return await request("DELETE", f"/channels/{snowflake(channel_id)}") or {"ok": True}


@mcp.tool()
async def list_roles(guild_id: str) -> list:
    """List roles in a community."""
    return await request("GET", f"/guilds/{snowflake(guild_id)}/roles")


@mcp.tool()
async def get_role(guild_id: str, role_id: str) -> dict:
    """Get one role from a community's role list."""
    rid = snowflake(role_id)
    for role in await list_roles(guild_id):
        if str(role.get("id")) == rid:
            return role
    raise ValueError("Role not found")


@mcp.tool()
async def create_role(
    guild_id: str, name: str, permissions: str = "0", color: int = 0
) -> dict:
    """Create a role with a decimal permissions bitfield."""
    if not permissions.isdecimal():
        raise ValueError("Permissions must be a decimal integer")
    return await request(
        "POST",
        f"/guilds/{snowflake(guild_id)}/roles",
        payload={
            "name": text_value(name, "Name"),
            "permissions": permissions,
            "color": color,
        },
    )


@mcp.tool()
async def edit_role(guild_id: str, role_id: str, changes: dict) -> dict:
    """Edit role fields: name, color, permissions, hoist and mentionable."""
    allowed = {"name", "color", "permissions", "hoist", "mentionable"}
    if not changes or changes.keys() - allowed:
        raise ValueError("Unsupported role fields")
    return await request(
        "PATCH",
        f"/guilds/{snowflake(guild_id)}/roles/{snowflake(role_id)}",
        payload=changes,
    )


@mcp.tool()
async def delete_role(guild_id: str, role_id: str) -> dict:
    """Delete a role; requires explicit user request."""
    return await request(
        "DELETE", f"/guilds/{snowflake(guild_id)}/roles/{snowflake(role_id)}"
    ) or {"ok": True}


@mcp.tool()
async def add_role(guild_id: str, user_id: str, role_id: str) -> dict:
    """Add a role to a community member."""
    return await request(
        "PUT",
        f"/guilds/{snowflake(guild_id)}/members/{snowflake(user_id)}/roles/{snowflake(role_id)}",
    ) or {"ok": True}


@mcp.tool()
async def remove_role(guild_id: str, user_id: str, role_id: str) -> dict:
    """Remove a role from a community member."""
    return await request(
        "DELETE",
        f"/guilds/{snowflake(guild_id)}/members/{snowflake(user_id)}/roles/{snowflake(role_id)}",
    ) or {"ok": True}


@mcp.tool()
async def list_members(guild_id: str, limit: int = 100, after: str = "") -> list:
    """List community members (1–1000), optionally after a user ID."""
    if not 1 <= limit <= 1000:
        raise ValueError("Limit must be 1–1000")
    params = {"limit": limit}
    if after:
        params["after"] = snowflake(after)
    return await request("GET", f"/guilds/{snowflake(guild_id)}/members", params=params)


@mcp.tool()
async def kick_member(guild_id: str, user_id: str) -> dict:
    """Remove a member from a community; requires explicit user request."""
    return await request(
        "DELETE", f"/guilds/{snowflake(guild_id)}/members/{snowflake(user_id)}"
    ) or {"ok": True}


@mcp.tool()
async def ban_member(guild_id: str, user_id: str, reason: str = "") -> dict:
    """Ban a community member without deleting their messages."""
    return await request(
        "PUT",
        f"/guilds/{snowflake(guild_id)}/bans/{snowflake(user_id)}",
        payload={"reason": reason, "delete_message_seconds": 0},
    ) or {"ok": True}


@mcp.tool()
async def unban_member(guild_id: str, user_id: str) -> dict:
    """Remove a community ban."""
    return await request(
        "DELETE", f"/guilds/{snowflake(guild_id)}/bans/{snowflake(user_id)}"
    ) or {"ok": True}


@mcp.tool()
async def list_invites(guild_id: str) -> list:
    """List community invites when the account has permission."""
    return await request("GET", f"/guilds/{snowflake(guild_id)}/invites")


@mcp.tool()
async def create_invite(
    channel_id: str, max_age: int = 86400, max_uses: int = 0, temporary: bool = False
) -> dict:
    """Create an invitation to a channel."""
    if not 0 <= max_age <= 604800 or not 0 <= max_uses <= 100:
        raise ValueError("Invalid invite limit")
    return await request(
        "POST",
        f"/channels/{snowflake(channel_id)}/invites",
        payload={"max_age": max_age, "max_uses": max_uses, "temporary": temporary},
    )


@mcp.tool()
async def delete_invite(invite_code: str) -> dict:
    """Revoke an invite by code."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", invite_code):
        raise ValueError("Invalid invite code")
    return await request("DELETE", f"/invites/{invite_code}") or {"ok": True}


@mcp.tool()
async def list_friends() -> list:
    """List friends from the current user's relationships."""
    relations = await request("GET", "/users/@me/relationships")
    return [r for r in relations if r.get("type") == 1]


@mcp.tool()
async def send_friend_request(user_id: str) -> dict:
    """Send a friend request by user ID."""
    return await request(
        "POST", f"/users/@me/relationships/{snowflake(user_id)}", payload={}
    ) or {"ok": True}


@mcp.tool()
async def remove_friend(user_id: str) -> dict:
    """Remove a friend or relationship by user ID."""
    return await request(
        "DELETE", f"/users/@me/relationships/{snowflake(user_id)}"
    ) or {"ok": True}


@mcp.tool()
async def open_dm(user_id: str) -> dict:
    """Open a direct conversation with a user by ID."""
    return await request(
        "POST", "/users/@me/channels", payload={"recipient_id": snowflake(user_id)}
    )


@mcp.tool()
async def list_active_threads(guild_id: str) -> dict:
    """List active community threads (Fluxer bot tokens only; user tokens return 404)."""
    if not token().startswith("Bot "):
        raise ValueError(
            "Fluxer only allows bots to list active guild threads; use search_threads for a channel."
        )
    return await request("GET", f"/guilds/{snowflake(guild_id)}/threads/active")


@mcp.tool()
async def create_thread(channel_id: str, name: str, message_id: str = "") -> dict:
    """Start a thread in a channel, optionally from an existing message."""
    base = f"/channels/{snowflake(channel_id)}"
    payload = {"name": text_value(name, "Name")}
    if message_id:
        base += f"/messages/{snowflake(message_id)}"
    else:
        payload["type"] = 11
    return await request("POST", base + "/threads", payload=payload)


@mcp.tool()
async def read_thread_messages(thread_id: str, limit: int = 50) -> list:
    """Read messages from a thread."""
    return await list_messages(thread_id, limit)


@mcp.tool()
async def send_thread_message(thread_id: str, content: str) -> dict:
    """Send a message to a thread only when explicitly requested."""
    return await send_message(thread_id, content)


@mcp.tool()
async def set_status(status: str) -> dict:
    """Set status to online, idle, dnd, or invisible."""
    if status not in ("online", "idle", "dnd", "invisible"):
        raise ValueError("Invalid status")
    return await request("PATCH", "/users/@me/settings", payload={"status": status})


@mcp.tool()
async def edit_profile(
    bio: str | None = None, global_name: str | None = None, pronouns: str | None = None
) -> dict:
    """Edit the current account's bio, display name or pronouns."""
    changes = {
        k: v
        for k, v in {
            "bio": bio,
            "global_name": global_name,
            "pronouns": pronouns,
        }.items()
        if v is not None
    }
    if not changes:
        raise ValueError("Provide at least one field")
    user = await request("PATCH", "/users/@me", payload=changes)
    return {
        k: user.get(k)
        for k in ("id", "username", "global_name", "bio", "pronouns")
        if k in user
    }


@mcp.tool()
async def set_channel_permissions(
    channel_id: str, overwrite_id: str, type: int, allow: str = "0", deny: str = "0"
) -> dict:
    """Replace a role/member channel overwrite using decimal allow and deny bitfields."""
    if type not in (0, 1) or not allow.isdecimal() or not deny.isdecimal():
        raise ValueError("Invalid type or bitfield")
    return await request(
        "PUT",
        f"/channels/{snowflake(channel_id)}/permissions/{snowflake(overwrite_id)}",
        payload={"type": type, "allow": allow, "deny": deny},
    ) or {"ok": True}


@mcp.tool()
async def remove_channel_permissions(channel_id: str, overwrite_id: str) -> dict:
    """Remove a channel permission overwrite."""
    return await request(
        "DELETE",
        f"/channels/{snowflake(channel_id)}/permissions/{snowflake(overwrite_id)}",
    ) or {"ok": True}


@mcp.tool()
async def search_threads(
    channel_id: str, name: str = "", limit: int = 25, archived: bool | None = None
) -> dict:
    """Search accessible threads in one parent channel, optionally by name and archive state."""
    if not 1 <= limit <= 25:
        raise ValueError("Limit must be 1–25")
    params = {"limit": limit}
    if name:
        params["name"] = name
    if archived is not None:
        params["archived"] = str(archived).lower()
    return await request(
        "GET", f"/channels/{snowflake(channel_id)}/threads/search", params=params
    )


@mcp.tool()
async def list_archived_threads(
    channel_id: str, private: bool = False, limit: int = 50
) -> dict:
    """List public or private archived threads for a channel, subject to permissions."""
    if not 2 <= limit <= 100:
        raise ValueError("Limit must be 2–100")
    kind = "private" if private else "public"
    return await request(
        "GET",
        f"/channels/{snowflake(channel_id)}/threads/archived/{kind}",
        params={"limit": limit},
    )


@mcp.tool()
async def set_role_permissions(guild_id: str, role_id: str, permissions: str) -> dict:
    """Replace a role's complete permissions bitfield."""
    if not permissions.isdecimal():
        raise ValueError("Permissions must be a decimal integer")
    return await edit_role(guild_id, role_id, {"permissions": permissions})


gateway = Gateway(token)
gateway.video = VideoPublisher(gateway)


@mcp.tool()
async def start_gateway(desktop_notifications: bool = False) -> dict:
    """Start a Fluxer gateway session for live events; optional desktop notifications omit message content."""
    return await gateway.start(desktop_notifications)


@mcp.tool()
async def gateway_status() -> dict:
    """Return gateway and voice connection status."""
    return gateway.status()


@mcp.tool()
async def get_gateway_events(limit: int = 50, wait_seconds: int = 0) -> dict:
    """Consume buffered live events; optionally wait up to 30 seconds. Buffer is in memory and limited to 200 events."""
    return await gateway.get_events(limit, wait_seconds)


@mcp.tool()
async def stop_gateway() -> dict:
    """Disconnect voice and stop the gateway session."""
    return await gateway.stop()


@mcp.tool()
async def join_voice_channel(
    guild_id: str, channel_id: str, microphone: bool = False, speakers: bool = True
) -> dict:
    """Join a guild voice channel via LiveKit. Microphone is off by default; enabling it sends local microphone audio."""
    return await gateway.join_voice(
        snowflake(guild_id), snowflake(channel_id), microphone, speakers
    )


@mcp.tool()
async def leave_voice_channel() -> dict:
    """Disconnect the MCP voice connection without affecting other Fluxer sessions."""
    return await gateway.leave_voice()


@mcp.tool()
async def send_file(
    channel_id: str, file_path: str, content: str = "", reply_to_message_id: str = ""
) -> dict:
    """Send a local file (up to 25 MiB) to a Fluxer channel only when explicitly requested."""
    cid = snowflake(channel_id)
    path = Path(file_path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("Path is not a regular file")
    if path.stat().st_size > 25 * 1024 * 1024:
        raise ValueError("Local file size limit is 25 MiB")
    payload = {"content": content or None, "allowed_mentions": {"parse": []}}
    if reply_to_message_id:
        payload["message_reference"] = {"message_id": snowflake(reply_to_message_id)}
    async with httpx.AsyncClient(timeout=120, follow_redirects=False) as client:
        discovery = await client.get(ORIGIN + "/.well-known/fluxer")
        discovery.raise_for_status()
        api = discovery.json()["endpoints"]["api_public"].rstrip("/")
        parsed = urlsplit(api)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "fluxer.com"
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Unexpected Fluxer API address")
        with path.open("rb") as file:
            response = await client.post(
                f"{api}/v1/channels/{cid}/messages",
                headers={
                    "Authorization": token(),
                    "X-Fluxer-Features": "channel_threads",
                },
                data={"payload_json": json.dumps(payload)},
                files={
                    "files[0]": (
                        path.name,
                        file,
                        mimetypes.guess_type(path.name)[0]
                        or "application/octet-stream",
                    )
                },
            )
    if not response.is_success:
        raise ValueError(
            f"Fluxer API returned HTTP {response.status_code} while sending the file"
        )
    return response.json()


@mcp.tool()
async def join_private_call(
    channel_id: str, microphone: bool = False, speakers: bool = True
) -> dict:
    """Join a private DM/group call via LiveKit; a call may be visible to recipients. Microphone is off by default."""
    return await gateway.join_voice(None, snowflake(channel_id), microphone, speakers)


@mcp.tool()
async def start_camera(
    device: str = "/dev/video0", width: int = 640, height: int = 360, fps: int = 15
) -> dict:
    """Publish the selected Linux camera to the currently joined LiveKit voice room."""
    return await gateway.video.start("camera", device, width, height, fps)


@mcp.tool()
async def stop_camera() -> dict:
    """Stop publishing the camera and release it."""
    return await gateway.video.stop("camera")


@mcp.tool()
async def start_screen_share(
    width: int = 640, height: int = 360, fps: int = 15
) -> dict:
    """Open the desktop portal selector and publish the chosen screen or window to the joined LiveKit room."""
    return await gateway.video.start("screen", width=width, height=height, fps=fps)


@mcp.tool()
async def stop_screen_share() -> dict:
    """Stop sharing the screen and close the portal session."""
    return await gateway.video.stop("screen")


def main():
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
