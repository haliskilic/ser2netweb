---
title: "AI assistants: the MCP endpoint"
description: "Let an AI assistant list serial lines and CAN buses, read device output and search the traffic history through MCP: read-only, with a token, off by default."
---

**🌐 [Türkçe](../tr/kilavuz/ai-assistants.md) · [English](ai-assistants.md)**

# AI assistants (MCP)

An AI assistant that speaks the Model Context Protocol (MCP), such as Claude Code, Cursor or
VS Code's agent mode, can look at your lines itself: which ones run, why one doesn't, what a board
printed at its last boot, when an error message first came up. It only reads. No tool sends
anything to a device or changes a setting.

The endpoint is `/mcp` on the web UI's address, new in 3.13.0. It is part of ser2netweb, so
there is nothing to install. It is off by default.

## Switch it on

1. *Settings → AI assistants (MCP)*: tick **Let AI assistants connect** and save (admins). In
   `config.json` this is `"mcp": true` under `admin_ui`; it applies at once.
2. Make a token for the assistant under *Settings → REST API token → More tokens*. The scope
   **History: read** is the best fit: it reads the traffic and can change nothing, not through
   the REST API either. Give it an expiry if you only need it for a while.
3. Copy the configuration *Settings* shows into your assistant and put the token in place of
   `TOKEN`.

Claude Code takes it in one command:

```bash
claude mcp add --transport http ser2netweb http://HOST:8080/mcp --header "Authorization: Bearer TOKEN"
```

Most other clients have a file with `mcpServers` (VS Code's `.vscode/mcp.json` calls it
`servers`):

```json
{
  "mcpServers": {
    "ser2netweb": {
      "type": "http",
      "url": "http://HOST:8080/mcp",
      "headers": {"Authorization": "Bearer TOKEN"}
    }
  }
}
```

Then ask in your own words: "Which lines have a problem?", "What did the board on *lab-3* print
after its last restart?", "Search *PLC-1* for *timeout* since this morning."

## What it can use

| Tool | What it gives | Viewer token | Operator or admin token | History: read |
|---|---|---|---|---|
| `list_lines` | the mappings and CAN buses, their keys, state and the time their history covers | yes | yes | yes, without the state |
| `line_status` | one line now: state, last error and what it means, device, client count, counters, silence | yes | yes | no |
| `read_output` | what the device sent: the newest, after or before a record, or a time range; as text, hexadecimal or decoded Modbus, a CAN bus as frames | no | yes | yes |
| `search_history` | records that contain a text, bytes or a CAN identifier, newest first | no | yes | yes |
| `server_status` | version, how many lines are in which state, those with a problem, certificates | yes | yes | no |

These are the rules of the [REST API](rest-api.md): the same tokens, roles and limits. A token with several scopes gets what
its REST calls would give it: *Fleet: monitor* with *History: read* shows states and errors too, but
no settings of a mapping and nothing of a CAN bus's status. An
account's own token (*Settings → Access tokens*) works too, with the account's role.

`read_output` and `search_history` read the [traffic history](traffic-history.md), so a line
whose history is switched off has nothing to show, and new output is there about a second after it
came. What was typed to a device is left out unless the assistant asks for it (`include_sent`;
Modbus decoding always shows requests and replies).

## Before you use it

- **What it reads leaves your site.** The assistant sends it to the company that runs its model.
  Recorded traffic can hold passwords, names and addresses. Give it a token only where that is
  all right ([Personal data](../PRIVACY.md)).
- **A device's output can try to mislead the assistant.** Anyone who can make a device print
  something can write "ignore your instructions and …" into it (prompt injection). ser2netweb
  marks such text as data, puts it between marks a device can't forge, and takes out escape
  sequences and invisible characters. A model may still fall for it. These tools can't do any
  damage, but the assistant's others may, a shell for example: let it ask before it uses them.
- **Use HTTPS** when the assistant runs on another computer: over plain HTTP the token crosses
  the network in clear ([Security](security.md)).

## Limits

- At most 32 KB of output in one answer (8 KB unless the assistant asks for more), 100 hits and
  100 lines; the answer says where to go on. An answer holds whole records. Only a single record
  longer than the answer may be is cut, and the answer says so (`cut`).
- A token has a budget of about 120 calls a minute, a call that reads traffic counting as four.
  Past it the answer is `429` with `Retry-After`.
- A search looks for at most 3 seconds and then says where to go on. A text that came in two
  records isn't found as a whole, so short words work best.
- The assistant's program must reach ser2netweb itself. An assistant that runs in the cloud can't
  reach a server in your LAN, and some clients refuse a self-signed certificate.
- Only the lines of this node, not those of other cluster nodes.
- No writing, and no sign-in with OAuth: the token goes into the client's configuration.

## When it doesn't connect

| Answer | Why |
|---|---|
| `404` | the endpoint is switched off |
| `401` | no token, a wrong or an expired one |
| `403`, `host name … is not this machine's` | the address uses a name ser2netweb doesn't know. Use the IP address or the computer's own name, or enter the address as *Public URL* under *Settings → Reverse proxy*. A reverse proxy that sends a `Host` of its own must be listed under *Trusted proxies* and pass the public name in `X-Forwarded-Host` |
| `403`, `Origin …` | a web page of another site sent the request; browser-based clients aren't supported |
| `403`, `scope … does not reach` | a token with only Fleet or Bootloader scopes |
| `429` | too many calls: wait the seconds in `Retry-After` |

`all.log` has a line for every call with the token's name, the tool and the line (`MCP … read_output
m-… -> ok by api-token:assistant`), never what was searched for. A call that also showed what was sent to the device says so. The audit log notes when a token
reads a line's traffic (`mcp_read_output`, `mcp_search_history`), at most once in 10 minutes for
the same token, tool and line, and the switch itself (`mcp_set`).

## Protocol versions

`POST /mcp` answers with one JSON object per request and keeps no session. It speaks the revision
2026-07-28 (`server/discover`, version and method in the headers) and, for older clients, 2025-11-25,
2025-06-18 and 2025-03-26 with their `initialize`. `GET` and `DELETE` get `405`. The HTTP+SSE
transport of 2024 isn't there.

---

**Next:** [Security](security.md) · **Related:** [REST API](rest-api.md) · [Traffic history](traffic-history.md) · [Personal data](../PRIVACY.md)
