"""Archive destinations of the traffic history (#197): each line's history sent to folders
and servers elsewhere, file after file, and the configuration backups too (encrypted).

  template.py    the file name template ({node}/{line}/{date}/..., safe names, -n on a
                 collision) and its preview
  crypto.py      the encrypted configuration backups (AES-256-GCM, a key derived from the
                 admin's passphrase with scrypt) and `ser2netweb backup decrypt`
  sigv4.py       AWS Signature Version 4 for S3-compatible storage (standard library)
  protocols.py   the destinations: a folder (also a mounted SMB / NFS share or a Windows
                 UNC path), SFTP (asyncssh), FTPS / FTP (ftplib), SMB (smbprotocol),
                 WebDAV and S3-compatible storage (http.client)
  manager.py     ArchiveManager (state.archive): the schedules, what each destination has of
                 each line (a watermark per destination and line, kept in
                 data/history/archive.json), the uploads, retries, status, notifications

The destinations are config.json's history.archive (config.ArchiveSettings), changed by an
admin (Settings -> Traffic history -> Archive destinations, the REST API's
/api/v1/history/archive). Importing this package imports nothing (config.py reads the
template module).
"""
