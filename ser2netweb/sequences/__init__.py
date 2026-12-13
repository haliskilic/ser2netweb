"""Console commands, sequences, file transfers and programs on a mapping's serial device,
run on the server (issue #199), and the building blocks for features that drive a device
step by step (a bootloader's environment).

Modules (import the one you need; this package imports nothing itself, as config.py reads
the library through library.py):
  model    commands and sequences as JSON: parse_command / parse_sequence / parse_item,
           parameters ({name}: resolve_params, check_value, substitute), compile_sequence
           -> engine actions, the limits;
  engine   Inbox (the device's output, decoded and raw), Link (how bytes go out), Session
           (send / send_line / send_break / wait / verify / delay / output, pacing, the
           echo check, error patterns, stop), SequenceRun -> RunResult, Transcript;
  regexwork  the worker process every user's regular expression runs in, with a time
           limit (never in this process: re holds the GIL), and the checks built on it
           (check_params, probe_sequence);
  store    finished jobs on disk (data/jobs/), listed after a restart;
  xmodem   XMODEM (checksum, CRC-16, 1K) and YMODEM (batch) senders on a Session;
  hold     the exclusive-writer hold on a mapping's port as a public API (held, write,
           send_break, other_writers, Busy): what other writers are refused meanwhile;
  port     a mapping's runner as Link + Inbox under its exclusive-writer hold (attach),
           unsupported(): the mappings jobs can't run on;
  jobs     Jobs (AppState.sequences): start_sequence, start_bulk, start_command (repeat),
           start_transfer, start_custom (a program: body(session, job)), stop, wait,
           status, audit, logs, retention; parse_targets_csv;
  library  the saved commands and sequences in config.json (shared, per mapping,
           personal) and who may edit them; not part of the live / default layer of
           mappings (ser2netweb/live.py): a change is written at once;
  hooks    listeners told about every job (start, bytes sent, end): the traffic history.
The web layer (web/routes/console_seq.py) offers all of it under /api/v1/console (REST)
and /api/console (the page); docs/GUIDE.md "Console commands and sequences" has the user
side.
"""
