# Historical index fixtures

`sync-indexes.zip` contains SQLite indexes produced by the repository's
`v1.4.0`, `6f5f388` and `c3763f4` versions. Each indexed five generated
Markdown notes and the included one-page synthetic PDF. Each version
submitted and cached a transcript for that PDF. The two sync revisions
then synced after all five Markdown files disappeared and synced again
after adding an unrelated TXT file. The indexed roots were set to their
scope IDs for portability. Tests rebind them to temporary folders.
