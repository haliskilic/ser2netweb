"""Traffic history (3.6.0): who did what and when, what came and went, on every serial,
network and CAN line, kept back in time in a store of a bounded size per line.

  records.py   the record types and how a block of records is encoded
  segment.py   the files: segments of independently compressed blocks, the footer index,
               the hash chain, manifest.json
  store.py     HistoryStore: the writer of one line (a queue and a thread, bounded memory,
               the limit, the disk floor, recovery after a crash)
  reader.py    HistoryReader: sessions, filtered events with cursors, usage, verify, and
               write_archive() (the raw .zip)
  manager.py   HistoryManager (state.history): a store per line, the `history` settings,
               Line handles for the capture points
  cli.py       `ser2netweb history verify <folder|zip>`

Only the standard library: the command line uses it before any dependency is loaded.
"""
