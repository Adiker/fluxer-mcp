# Installation

Fluxer MCP runs locally as a stdio server. An MCP client starts the process, and the process uses your Fluxer credentials to call the API. This guide targets Linux and the hosted `fluxer.com` instance; self-hosted instances are not yet supported.

## Prerequisites

- Python 3.10 or later.
- [uv](https://docs.astral.sh/uv/) (recommended), or Python's `venv` and `pip`.
- A Fluxer user-session token, or a Fluxer bot token where the requested API operations permit bots. These are different from Discord tokens. See [Fluxer authentication](https://docs.fluxer.com/authentication/).
- For optional desktop notifications: `notify-send` and a running desktop notification service.
- For optional LiveKit voice: working audio devices and network access to the voice server. The server starts with the microphone off.
- For a Linux camera: FFmpeg and access to a `/dev/videoN` device. For Wayland screen sharing: XDG Desktop Portal ScreenCast, PipeWire, GStreamer including `pipewiresrc`, and `gst-launch-1.0`.

## Install from a checkout

```bash
git clone https://github.com/Adiker/fluxer-mcp.git
cd fluxer-mcp
uv sync
```

The executable is `.venv/bin/fluxer-mcp` inside the checkout. To update the checkout, pull the changes and run `uv sync` again. The checked-in `uv.lock` records the resolved dependencies for `uv sync`.

Without uv:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install .
```

For an isolated user-level command instead of a checkout environment:

```bash
uv tool install git+https://github.com/Adiker/fluxer-mcp.git
```

Locate that executable with `command -v fluxer-mcp` and use its absolute path in your MCP client. For a checkout, use the absolute path to the checkout's `.venv/bin/fluxer-mcp`.

## Configure a token

The server first reads `FLUXER_TOKEN` from its environment; otherwise it reads `~/.config/fluxer-mcp/token`. A user session token is used as-is. A bot token must be prefixed with `Bot `, exactly as required by the HTTP API. Bot and user accounts do not have identical permissions.

To write the token file without echoing the secret or putting it in shell history:

```bash
install -d -m 700 ~/.config/fluxer-mcp
read -rsp 'Fluxer token: ' fluxer_token
printf '\n'
umask 077
printf '%s' "$fluxer_token" > ~/.config/fluxer-mcp/token
unset fluxer_token
```

The file contains a credential in plaintext. Keep it private, and do not put a real token in `.env.example`, a command line, a public issue, a commit, or an MCP config shared with others. The server does not automatically load `.env` files. If using `FLUXER_TOKEN`, arrange for the MCP client process to receive it in its environment; shell variables set after launching a desktop client may not be inherited.

## Configure the MCP client

### Codex

Replace the path with the actual absolute executable path:

```bash
codex mcp add fluxer -- /absolute/path/to/fluxer-mcp/.venv/bin/fluxer-mcp
codex mcp get fluxer
```

If a server named `fluxer` is already registered, inspect it with `codex mcp get fluxer`; remove or rename the old entry only if appropriate. Restart Codex to load the server.

### MCP clients using JSON

For clients that use a `mcpServers` configuration, the following starts the executable and reads the token file:

```json
{
  "mcpServers": {
    "fluxer": {
      "command": "/absolute/path/to/fluxer-mcp/.venv/bin/fluxer-mcp"
    }
  }
}
```

Client configuration locations and syntax differ. See [mcp.example.json](mcp.example.json) and the documentation for your client. This server uses stdio, not a network URL. The example deliberately contains no credentials.

## Verify

1. Restart your MCP client and check that `fluxer` connects.
2. Call `get_user_info` and `list_guilds`. The latter may be empty if the account is not in any communities.
3. For live events, call `start_gateway`, then `get_gateway_events`. The Gateway session ends when the server process stops.
4. Only test sending a message, joining voice, or publishing media in a channel where you have permission and intend the activity to be visible.

Run offline tests without an account:

```bash
uv run python -m unittest discover -s tests -v
```

## Troubleshooting

- **Token missing / HTTP 401:** verify the file exists, that the correct token was saved without a newline in the middle, and that it is not expired. A bot token needs the `Bot ` prefix; do not use that prefix for a user session token.
- **HTTP 403:** the account may lack the required channel, community, or account-level permission. Some endpoints allow only one token type.
- **Gateway unavailable:** ensure the Gateway is started and the process remains alive. The server validates the discovered `gateway.fluxer.com` host and uses a bounded in-memory event queue.
- **Screen selector does not appear:** check that the MCP process has the desktop session's `DBUS_SESSION_BUS_ADDRESS` and `XDG_RUNTIME_DIR`, and that XDG Desktop Portal, PipeWire, and the GStreamer PipeWire plugin are running. The user must choose a source in the portal.
- **Voice/camera issues:** confirm LiveKit network access, device permissions and installed Linux media tools. P2P, screen-share audio, and received-video display are not implemented. See the [README limitations](README.md#voice-and-video).

## For agents

Inspect this file and the target MCP client's existing configuration before editing. Install the project into an isolated environment, register its absolute stdio executable, and keep tokens outside the repository. Never request that a user paste a token into chat. Perform read-only checks first; send messages or publish media only when the user has authorized the destination and action. Report real test results separately from mock-only tests and account for platform and permissions limitations.
