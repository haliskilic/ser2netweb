---
title: "AI assistants: the MCP endpoint"
description: "Let an AI assistant read device output and search the traffic history through MCP and, with an assistant token, work on the lines you choose. Off by default."
---

**🌐 [Türkçe](../tr/kilavuz/ai-assistants.md) · [English](ai-assistants.md)**

# AI assistants (MCP)

An AI assistant that speaks the Model Context Protocol (MCP), such as Claude Code, Cursor or
VS Code's agent mode, can look at your lines itself: which ones run, why one doesn't, what a board
printed at its last boot, when an error message first came up. With an ordinary token it only reads.
With an **assistant token** (3.14.0) it can also work on the lines you choose for it: send a
command, reset a board, run a saved sequence. How to set that up for a lab, who approves what and
how people step in is on its own page, [AI assistants in a lab](ai-lab.md). No tool changes a
setting.

The endpoint is `/mcp` on the web UI's address, since 3.13.0. It is part of ser2netweb, so
there is nothing to install. It is off by default.

## Switch it on

1. *Settings → AI assistants (MCP)*: tick **Let AI assistants connect** and save (admins). In
   `config.json` this is `"mcp": true` under `admin_ui`; it applies at once.
2. Make a token for the assistant:
    - An **assistant token** (*Settings → Assistant tokens*) reaches only the lines you tick. With
      the preset **Only look** it reads them, with more rights it works on them
      ([which rights for which job](ai-lab.md#which-rights-for-which-job)).
    - To read all lines, now and later, a token with the scope **History: read** under *Settings →
      REST API token → More tokens* also fits: it can change nothing, not through the REST API either.
3. Copy the configuration *Settings* shows into your assistant and put the token in place of
   `TOKEN`. Better still, keep the token in an
   [environment variable](ai-lab.md#the-token-in-an-environment-variable), as the configuration shown
   for a new assistant token does.

Claude Code takes it in one command, with the token itself:

```bash
claude mcp add --transport http ser2netweb http://HOST:8080/mcp --header "Authorization: Bearer TOKEN"
```

Most other clients have a file with `mcpServers`: Cursor (now Grok Build) `.cursor/mcp.json` in the
project or `~/.cursor/mcp.json`, VS Code `~/.copilot/mcp-config.json` or a `.mcp.json` in the
workspace's root folder:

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

These tools read:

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
account's own token (*Settings → Access tokens*) works too, with the account's role. An assistant
token with the right *Read* has all five, for its own lines only.

`read_output` and `search_history` read the [traffic history](traffic-history.md), so a line
whose history is switched off has nothing to show, and new output is there about a second after it
came. What was typed to a device is left out unless the assistant asks for it (`include_sent`;
Modbus decoding always shows requests and replies).

These tools act. Only an assistant token has them (3.14.0), and only those its rights allow:

| Tool | What it does | Right |
|---|---|---|
| `send_and_read` | sends a command, bytes or a key to a serial device and reads until a text comes, the prompt is back or the device is silent; it can answer a countdown on the way. Without anything to send it only listens | Send |
| `set_lines` | plays a saved line action such as a reset, pulses or sets DTR and RTS, then reads as above | Reset |
| `send_break` | sends a BREAK, also with a Linux SysRq key, then reads as above | Reset |
| `list_saved`, `run_saved` | lists the saved commands and sequences and runs one as a job | Run |
| `job_status`, `stop_job` | the state and transcript of a job it started, and its end | Run |
| `can_send` | sends up to 64 CAN frames, then listens up to 10 seconds for the replies | Send |
| `modbus_read` | the named points of a Modbus gateway with the values polled last; asking the device now needs *Send* | Read |
| `modbus_write` | writes one value to a writable point, within its limits, and reads it back | Send |
| `reserve_line`, `release_line` | keeps other assistants off a line for a while, with a reason for the people in the lab | any of them but Read |
| `restart_line` | restarts the mapping or the CAN bus, not the device, unless something somebody else started runs there | Restart |

`set_lines` and `send_break` need *Send* as well when they are to answer a countdown. When something
is refused, the answer says why: [what each refusal means](ai-lab.md#when-a-call-is-refused). A call
repeated after a lost connection doesn't send twice ([more](ai-lab.md#when-a-call-is-cut-off)).

## Before you use it

- **What it reads leaves your site.** The assistant sends it to the company that runs its model.
  Recorded traffic can hold passwords, names and addresses. Give it a token only where that is
  all right ([Personal data](../PRIVACY.md)).
- **A device's output can try to mislead the assistant.** Anyone who can make a device print
  something can write "ignore your instructions and …" into it (prompt injection). ser2netweb
  marks such text as data, puts it between marks a device can't forge, and takes out escape
  sequences and invisible characters. A model may still fall for it. The reading tools can't do any
  damage; the acting ones can do what the token's rights allow, and the assistant's own tools, a shell
  for example, may do more: let it ask before it uses them.
- **Give an assistant token only what the job needs:** the lines, the rights, an end date. The rest
  is in [what stays a matter of trust](ai-lab.md#what-stays-a-matter-of-trust).
- **Use HTTPS** when the assistant runs on another computer: over plain HTTP the token crosses
  the network in clear ([Security](security.md)).

## Limits

- At most 32 KB of output in one answer (8 KB unless the assistant asks for more), 100 hits and
  100 lines; the answer says where to go on. An answer holds whole records. Only a single record
  longer than the answer may be is cut, and the answer says so (`cut`).
- A token has a budget of about 120 calls a minute, a call that reads traffic counting as four.
  Past it the answer is `429` with `Retry-After`.
- An acting call waits at most 50 seconds and sends at most 4096 bytes; a token has at most two waiting
  calls at a time ([more limits](ai-lab.md#limits)).
- A search looks for at most 3 seconds and then says where to go on. A text that came in two
  records isn't found as a whole, so short words work best.
- The assistant's program must reach ser2netweb itself. An assistant that runs in the cloud can't
  reach a server in your LAN, and some clients refuse a self-signed certificate.
- Only the lines of this node, not those of other cluster nodes.
- No file transfer, no flashing and no changes to settings.
- No sign-in with OAuth: the token goes into the client's configuration.

## When it doesn't connect

| Answer | Why |
|---|---|
| `404` | the endpoint is switched off |
| `401` | no token, or a wrong, expired or revoked one |
| `403`, `host name … is not this machine's` | the address uses a name ser2netweb doesn't know. Use the IP address or the computer's own name, or enter the address as *Public URL* under *Settings → Reverse proxy*. A reverse proxy that sends a `Host` of its own must be listed under *Trusted proxies* and pass the public name in `X-Forwarded-Host` |
| `403`, `Origin …` | a web page of another site sent the request; browser-based clients aren't supported |
| `403`, `scope … does not reach` | a token with only Fleet or Bootloader scopes |
| `429` | too many calls: wait the seconds in `Retry-After` |

`all.log` has a line for every call with the token's name, the tool and the line (`MCP … read_output
m-… -> ok by api-token:assistant`), never what was searched for. A call that also showed what was sent to the device says so. The audit log notes when a token
reads a line's traffic (`mcp_read_output`, `mcp_search_history`), at most once in 10 minutes for
the same token, tool and line, and the switch itself (`mcp_set`). What an assistant does on a line is
there too ([the names](ai-lab.md#what-people-see-and-how-they-step-in)).

## Protocol versions

`POST /mcp` answers with one JSON object per request and keeps no session. It speaks the revision
2026-07-28 (`server/discover`, version and method in the headers) and, for older clients, 2025-11-25,
2025-06-18 and 2025-03-26 with their `initialize`. `GET` and `DELETE` get `405`. The HTTP+SSE
transport of 2024 isn't there.

A client of the revision 2026-07-28 cancels a call by closing its connection, an older one with
`notifications/cancelled`. With an assistant token, `initialize` gives these an `Mcp-Session-Id`. It
only tells two clients with the same token apart, so that one doesn't cancel the other's call.

---

**Next:** [AI assistants in a lab](ai-lab.md) · **Related:** [Security](security.md) · [REST API](rest-api.md) · [Traffic history](traffic-history.md) · [Personal data](../PRIVACY.md)
