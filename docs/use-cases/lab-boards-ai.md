---
title: "Lab boards for people, AI assistants and test rigs"
description: "Share a lab's development boards with ser2netweb: consoles in the browser, an AI assistant limited to one board, a nightly test rig, and people who come first."
---

**🌐 [Türkçe](../tr/use-cases/lab-boards-ai.md) · [English](lab-boards-ai.md)**

# Lab boards for people, AI assistants and test rigs

Goal: the development boards of a lab hang on one computer. Developers use their consoles in the
browser, an AI assistant such as Claude Code helps with one board and can't reach the others, and a
test rig repeats a saved sequence every night. A person can take any board over at any time.

## Prerequisites

- ser2netweb 3.14.0 or newer on the computer with the adapters, its web UI open (see
  [Share a USB serial device](share-serial-port.md), steps 1–2).
- A USB-serial adapter per board. For a board that is to be reset from afar, DTR or RTS wired to its
  reset input, as development boards with a USB connector mostly have it.
- An account that is an operator, and once an admin.
- An assistant that speaks MCP and runs on a computer that reaches this one.

## Steps

1. **One mapping per board,** named after it: `lab-1`, `lab-2`, … (as in the [console
   server](console-server.md)). If nothing but the browser and assistants needs the board, listen on
   `127.0.0.1`; otherwise set **Allowed client IPs**, so that the token's limits can't be passed by
   through the TCP port.
2. **Save the reset:** in the mapping's form, *Data handling → DTR / RTS actions*, for example the
   name `Reset` and the steps `dtr on, 100 ms, dtr off`. Play it once from the console's **DTR / RTS**
   menu and watch the board boot.
3. **Save the test as a sequence** in the console's **Commands** panel, for this mapping: play
   `Reset`, wait for `login:`, send the commands, verify the answers. If it has parameters, give them
   choices, a kind or a pattern: a value of any text could carry a command of its own.
4. **Let assistants connect** (an admin): *Settings → AI assistants (MCP)*. Leave *Require login* on
   under *Settings → Web UI access*, or anybody who reaches the page can approve requests.
5. **Make the tokens** under *Settings → Assistant tokens → New assistant token…*:

    | Token | Lines | Rights | Ends |
    |---|---|---|---|
    | `claude-lab-1`, by the developer who works on that board | `lab-1` | preset **Work on it (reset asks)** | after 30 days |
    | `claude-reference`, for the board everybody measures against | `lab-2` | preset **Only saved sequences** | after 30 days |
    | `night-test`, by an admin, *Belongs to: no account* | `lab-2`, `lab-3` | *Read*, *Run* | after 365 days |

6. **Connect the assistant** with its token in an environment variable: [Claude Code, Cursor, VS
   Code](../user-guide/ai-lab.md#the-token-in-an-environment-variable). Tell it which board is which
   ([an example](../user-guide/ai-lab.md#what-to-tell-the-assistant)).
7. **Let the test rig run the sequence** over the REST API. The answer is the finished job, or after
   60 seconds the running one, which it then polls:

    ```bash
    curl -X POST -H "Authorization: Bearer $RIG_TOKEN" -H "Content-Type: application/json" \
      -d '{"item":"<sequence id>","mapping":"<id of lab-3>"}' \
      "http://HOST:8080/api/v1/console/run?wait=60"
    ```

## Check that it works

- Ask the assistant which lines it can use: it names `lab-1` alone.
- Let it reset the board. The number beside **Assistants** in the top bar says that an action waits for
  your answer; after **Allow once** the board boots, and the console of `lab-1` shows it live.
- Type something in that console while the assistant works. Its next call is refused, and it says that
  you are at the board.
- **Assistants** lists who works where and the last actions. The *Traffic history* marks what an
  assistant sent with *AI: name*, a test run is a job with its transcript.

## Limits

- **One line has one user at a time.** While an assistant or a test holds the board, others wait; the
  rig gets `409` with who has it and in how many seconds to try again.
- **No power switch:** a board that hangs so hard that its reset input doesn't help needs a person.
- **No flashing by an assistant:** it can't transfer files over MCP. A person does it in the console,
  or a script with an operator token over the REST API.
- **Boards on another computer** of the LAN cluster need a token of that ser2netweb.
- **What the assistant reads goes to its model's provider.** For boards under a confidentiality
  agreement, ask first ([what stays a matter of trust](../user-guide/ai-lab.md#what-stays-a-matter-of-trust)).

## Reference

- [AI assistants in a lab](../user-guide/ai-lab.md) · [AI assistants (MCP)](../user-guide/ai-assistants.md)
- [Console commands and sequences](../user-guide/console.md) ·
  [DTR, RTS and reset patterns](../user-guide/console.md#dtr-rts-and-reset-patterns)
- [REST API: assistant tokens](../user-guide/rest-api.md#assistant-tokens) ·
  [Security](../user-guide/security.md)
