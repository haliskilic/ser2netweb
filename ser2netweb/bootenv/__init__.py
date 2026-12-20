"""A board's bootloader environment through its serial console (issue #201): profiles,
pull, diff, apply, single variables, bulk runs and a mapping's default environment, for
U-Boot and for other bootloaders and device CLIs (custom profiles). Built on the console's
sequences package (ser2netweb/sequences/: jobs.start_custom, the step engine's Session,
the YMODEM / XMODEM senders, the writer hold, the jobs kept on disk).

Modules (import the one you need; this package imports nothing itself, as config.py reads
its config.json section through section.py):
  envtext    environment text: printenv / fw_printenv / `env export -t` parsed, the text
             `env import -t` reads, CRC32 and POSIX cksum, variable names, differences;
  profile    a profile as JSON: variables with parameters ({ipaddr}), its options (RAM
             address, method, protected variables, pacing, prompt, reset, autoboot stop,
             Linux login) and its secret fields (credentials: never shown, REDACTED);
  section    config.json's "bootenv" section: the profiles and the mappings' default
             environments (admins edit it; not part of the live / default layer);
  escape     a value on a `setenv` line for U-Boot's hush and simple parsers;
  plan       what an apply does, from a profile, the board's environment and the probe:
             the variables to set and delete, the pre-checks, the method (A, B or C);
  device     the console driver: reaching the prompt (reset by command, DTR / RTS pulse,
             webhook; the autoboot stop), the probe, reading the environment, methods A
             (loady + crc32 + env import), B (setenv lines) and C (fw_setenv from Linux),
             saveenv, the read-back; the custom profile's templates;
  snapshots  a mapping's pulled environments on disk (data/bootenv/), with the board's
             identity;
  service    the jobs (AppState.bootenv): pull, apply, factory, single variables, bulk,
             the default environment; audit and logs come with the sequences' jobs;
  versions   a mapping's board and default environment in the change history: its
             fields there, what a restore from a version does to them (3.9.0).
The web layer (web/routes/bootenv.py) offers it under /api/v1/bootenv and
/api/v1/mappings/{id}/bootenv (REST) and /api/bootenv (the pages); docs/GUIDE.md
"Bootloader environment" has the user side.
"""
