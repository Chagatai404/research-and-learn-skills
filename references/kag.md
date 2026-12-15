# Local document search

Register a folder under a course, project, or knowledge scope, then ingest it
before searching. Commands return JSON.

Run these from the plugin directory. Use a folder that exists on your machine in place of
`notes/PHYS101` (relative or absolute, with either path separator style); the commands below
work the same on Linux, macOS and Windows.

```sh
python scripts/workspace.py kag sources add notes/PHYS101 --scope course --id PHYS101
python scripts/workspace.py kag sources list
python scripts/workspace.py kag ingest --source PHYS101 --dry-run
python scripts/workspace.py kag ingest --source PHYS101
python scripts/workspace.py kag ask "conditional variance" --scope-id PHYS101 --limit 8
python scripts/workspace.py kag status
python scripts/workspace.py kag sources remove notes/PHYS101
```

Use letters, digits, underscores, or hyphens in a new scope ID. IDs already
registered by an earlier release keep working. A scope ID belongs
to one kind: `sources add` refuses an ID already used by a
source of another kind (for example `PHYS101` as a project after a course).
`ask --scope-id`, `retrieve --scope-id` and `kag-link --scope-id` fail with an
error for a scope no source uses, instead of searching everything. With a
scope, `retrieve` returns a concept, goal, prerequisite edge or mention only if
it belongs to that scope: the concept's profile scope matches, or an in-scope
document mentions it; a goal owned by another scope contributes nothing.
`retrieve` labels each passage with the same provenance and confidence as `ask`.

`retrieve "QUESTION" --also "TEXT"` (repeatable) searches each `--also` text like
the question and fuses its ranked list with the question's, each with the same
weight. Pass the key terms in English, the same terms in the material's other
language, and one sentence a good answer would contain, all written from the
question before seeing results. Notes in one language and questions in another
then still meet. On 40 labelled questions, with texts written by an agent that
did not see the answers, hit@5 rose from 18/40 to 28/40. On an index of
about 118,000 passages a search took about 0.5 s with three texts and 0.1 s
without (median). At most 5 texts of up to 300 characters are searched. A text
with no search terms, or the same terms as the question or an earlier text, is
skipped. The output lists the searched texts under `also` and every skipped or
shortened text under `also_notes`. A passage found through a text says
`lexical match on --also` in `why`, and a concept named only in a text has
`"from_also": true`. Without `--also` the output is unchanged, except that a
question with a dotless ı also searches the same word with i (so "kapısı" finds
"KAPISI" and "kapisi").

`ask` and `retrieve` return a passage once when several files have the same
SHA-256, and list the other locations in `duplicate_locators`. One distinct
document returns at most 3 passages while other documents still match. Any
remaining places are then filled by rank, so a long textbook cannot crowd out
short notes. Scores and order are unchanged, and no file name or kind is
preferred.

`--source` and `sources remove` accept the numeric source ID, the registered
path, or a scope ID that identifies exactly one source. Several source folders
can share a scope. `ask --scope-id` searches all sources in that scope. A
multiword query requires each word to occur in the same chunk.

The database defaults to `~/.research-and-learn/kag.sqlite3`. Set a different
local path with `kag --kag-db PATH …`. It must be outside all registered roots
and Obsidian vaults. The database contains extracted source text. Keep it out
of synced or shared storage if the documents are private.

Use repeated `--include` or `--exclude` options to select files. Patterns such
as `*.md` match names at any depth. Use root-relative patterns such as
`handouts/**/*.pdf` to restrict a subtree. Excludes take precedence. Hidden
directories require an explicitly named include segment, such as
`**/.reading/**`. Credential-like files, databases, build and dependency
directories, and Obsidian metadata are always excluded. This protection is
based on names only and never inspects file contents. It covers common SSH
key names (`id_rsa*`, `id_ed25519*`, and names such as `server_rsa` or
`server_rsa.txt`), `.env*`, `*.pem*`, `*.key`, `*.key.txt`, keystores, `.netrc`, `.npmrc`,
`.pypirc`, `*credential*`, `*secret*`, and the folders `.ssh`, `.aws`,
`.gnupg`, `.azure`, `.kube` and `.docker`. A sensitive note under any other
name is not detected. `kag ingest` lists every document it skipped for its
name under `protected_names`; rename a study file to index it. Keep other
sensitive notes outside registered sources or add an `--exclude`
pattern for it. Symbolic links and
Windows reparse points within source trees are skipped.

Plain text, Markdown, LaTeX, HTML, and notebook Markdown cells are read
directly. Install `pdftotext` for PDFs and `pandoc` for DOCX, PPTX, and ODT.
Legacy DOC and PPT files are recorded as unsupported until you convert them
with LibreOffice. Each PDF passage has a one-based locator such as
`lecture.pdf#page=2`. Other passages use the root-relative path. Sparse pages
are counted in `status`. A PDF with a majority of sparse pages is marked
`needs_transcription`. Ingest indexes the text layer and queues sparse pages
for transcription.

`workspace.py sync` runs this refresh for every source, and adds what a person
would want to know: moved folders, notes without a place, broken links and
conflict copies. Use it for daily work; [session start](session-start.md)
explains the result. `kag ingest` is the lower-level command.

When a file disappears from a readable source, search, linking, counts and
transcription skip its document. The index retains its text, pages and links
for 60 days. The same content can return anywhere in that source without
extraction. When the source can be read, ingestion purges expired missing
documents. Cached transcripts survive purges and source removal. A missing or
unreadable source folder keeps the index as it was. If all active files in a
source disappear, or at least ten and more than a quarter, `sync` adds
`many_files_gone` under `changes`.

Use this version for writes to an upgraded index. Earlier versions may delete
rows that this version retains.

`sync` follows a folder move on the same drive when its identity matches and
it still contains a known file with the same name and size. It follows swapped
folders together and skips trash and system folders. At the registered path,
`sync` and `kag ingest` accept the original identity or a folder with at least
half of the known relative paths and sizes, including recently missing files.
An empty source can accept any folder. A folder known to belong to another
source requires explicit relocation, even if its files have matching names
and sizes. When a different folder is at the path,
`sync` reports `folder_replaced` and preserves search for the previous content.
Use `python scripts/workspace.py kag sources relocate SOURCE_ID "NEW_PATH"`
to follow the original. Add `--force` to explicitly attach a replacement,
including at the same path. Sources with errors are reported and other sources
continue indexing. Lock files, partial downloads and Syncthing conflict copies
are skipped.

Ingest checks file size, modification time and, where the platform records a
change time, the inode change time (`ctime`) before hashing, which catches a
same-size edit whose modification time was restored. Windows records only a
creation time, so run `kag ingest --rehash` there, or after restoring files
from a backup, to hash every file and compare. Equal content
across sources shares extraction work when its format uses the same extractor.
Ingest reports new, changed, unchanged, and removed documents, along with
unsupported files, documents needing transcription, errors, extraction
attempts, and elapsed seconds. A dry run calculates changes without performing
extraction, so fresh extraction-dependent statuses are available after a real
ingest. Missing extractors and read failures are stored with a reason. To
refresh unchanged files after an extractor or permission change, remove and
re-add the source with its original options before ingesting. Removing a source
deletes its index rows.

Resource limits keep one file from exhausting memory or disk. A file over a
limit is recorded with a clear error in `status`, and ingest continues with the
other files. Inputs are read in bounded steps, and `pdftotext` and `pandoc`
output is read as a stream and stopped at its cap. Limits (see
`runtime/kag/extract.py`): input size 64 MiB for text, Markdown, LaTeX and
HTML; 256 MiB for notebooks and DOCX, PPTX and ODT; 1 GiB for PDF. Also 256 MiB
of tool output, 128 million decoded characters, 20,000 pages, 250,000 passages
and 100,000 notebook cells per document. A 700-page, 100 MB textbook is well
within every limit. These are size and time limits only: `pandoc` and
`pdftotext` are not sandboxed, so keep untrusted documents out of sources.

Search uses SQLite FTS5 with Unicode diacritic handling and BM25 ranking. If
SQLite lacks FTS5 when the index is created, it uses a case- and
accent-insensitive LIKE scan with a stable result order.

## Transcribing scanned and handwritten pages

KAG exports page images for the host's vision model and indexes the returned
text. The runtime makes no model calls. See [session start](session-start.md#reading-scanned-pages)
for when the host reads a batch and when it checks a page.

The user can set `auto`, `ask`, or `never` for a scope or a kind (`course`,
`project`, or `knowledge`). An exact scope rule takes precedence over its kind's
default. With neither rule set, the mode is `ask`. Omit the mode to see the
effective rule and where it came from.

```sh
python scripts/workspace.py kag transcribe status
python scripts/workspace.py kag transcribe permission SCOPE_ID [auto|ask|never]
python scripts/workspace.py kag transcribe permission --kind KIND [auto|ask|never]
python scripts/workspace.py kag transcribe plan [--scope-id ID] [--topic TEXT] [--limit N]
python scripts/workspace.py kag transcribe next [--scope-id ID] [--topic TEXT] [--limit N] [--out DIR] [--holder NAME]
python scripts/workspace.py kag transcribe page LOCATOR_OR_PAGE_KEY [--scope-id ID] [--out DIR]
python scripts/workspace.py kag transcribe submit FILE --engine NAME [--replace] [--checked] [--replace-verified] [--holder NAME]
python scripts/workspace.py kag transcribe check PAGE_KEY --engine NAME --revision ID
python scripts/workspace.py kag transcribe verify PAGE_KEY
python scripts/workspace.py kag transcribe require "lectures/handwritten-*.pdf"
python scripts/workspace.py kag transcribe ignore "lectures/printed-scan.pdf"
```

`plan` lists pending pages in reading order without exporting or claiming
them. `next` uses the same order and reserves exported pages for 30 minutes.
Copy the `lease` field from each batch entry into its submission to release the reservation.
Each call receives a fresh lease, including calls that reuse the same `--holder NAME`.
After a lease expires and another call reserves the page, a submission with the old lease
cannot replace different text. The current holder's submission replaces unverified text written
under an expired lease without `--replace`, but not text that was checked or verified since.
A submission without the lease counts as a separate correction, so the current holder then
needs `--replace` for that page; always copy the lease.
The response includes the holder and expiry.

By default, batches go to new folders under `~/.research-and-learn/transcribe`.
Use `next --out DIR` to choose a directory outside registered sources and
Obsidian vaults. KAG refuses to overwrite existing batch files. The returned
instructions tell the host to transcribe faithfully, preserve math in LaTeX,
mark illegible passages, and describe each diagram in one line. Each
`batch.json` entry contains a page key, an image filename relative to the
batch directory, a source locator, and a scope ID.

`page` exports one image, including pages outside the queue and pages with
transcripts. Use a `relpath#page=N` locator from `retrieve` or the page key.
`page.json` includes the page key, locator, current transcript text, and its
label, which is null if there is no transcript.

The submission is a JSON array. Each entry has `page_key` (copied from
`batch.json`), `text`, `confidence` (`high`, `medium`, or `low`), and a boolean `blank`.
Provide empty text for a blank page. A batch can contain up to 100 pages, and
each transcript can contain up to 64 KiB of UTF-8 text. An identical submission
is a no-op. Use `--replace` for unverified text and `--replace-verified` for
user-verified text. Each flag is sufficient on its own for that label. The
prior revision is kept.
Use `--checked` only after comparing each submitted entry with the page image.
Use `check` if the current text is right. It changes the label without editing
the text and leaves a verified transcript as it is.

Search uses these labels, in order of precedence:

- `verified` means the user checked the current transcript.
- `machine, checked` means an agent compared it with the page image.
- `machine, unverified` means the agent's transcript is awaiting comparison.
- `text-layer` means the text came from the PDF text layer.

Search also returns the reported confidence.

PDF export requires `pdftoppm` and caps the longest edge at 1,600 pixels.
Copies of a PDF share page keys, while changed PDF bytes give the document
new keys. FineNotes notebooks are indexed by page, using the visible ink,
geometry, and PDF backdrop identity. FineNotes export uses Pillow to
composite ink over its PDF backdrop, which must be inside the notebook's
registered source. Ink-free pages stay out of the queue. `Pages/` sidecars
supply FineNotes ink and metadata.

Transcripts are saved in `transcripts/` next to the index file, normally
`~/.research-and-learn/transcripts/`. If you rebuild the index, ingestion
automatically restores matching transcripts from that folder. PDF `require` and `ignore` rules and reading permissions are saved alongside
them in `rules.json` and restored automatically before anything else on rebuild
or import. Exported page images can be deleted after submission.

```sh
python scripts/workspace.py kag transcripts export [--out DIR]
python scripts/workspace.py kag transcripts import [--from DIR]
```

Both commands use the `transcripts/` folder next to the index by default.

One rule decides between two copies of a page, everywhere: verified beats
checked, checked beats unverified, and then the newer one wins. Identical text
keeps every flag either copy has. A copy this index already replaced, for
example after `--replace-verified`, never comes back. Export never overwrites a
stronger file: in the default folder it is imported instead; in an `--out`
folder it is kept and counted as `kept`. A file that cannot be read is renamed
`*.unreadable-*` before the page is written again. Import also writes what it
brought in to the default folder.

Nothing has to be run by hand. The first write after an upgrade from 1.4.2 saves
every existing transcript and `rules.json` once. A failed save is retried by the
next submit or check of that page; automatic retries by later writes wait 10
minutes after a failure. New files in the default folder, and files changed in
place there (for example a file copied in from a backup), are merged on the next
write: each write compares the size and time of the files it knows, without
reading them. A changed `rules.json` is merged the same way: missing rules and
permissions are added, none is removed, a rule the index already has keeps its
mode here, and the merged rules are written back. A `rules.json` that cannot be
read is renamed `rules.json.unreadable-*` before the index's rules are written. A verified file
that the index replaced with `--replace-verified` is renamed `*.replaced-*`, not
overwritten. Files from a newer version, `rules.json` included, are kept as they
are; their pages stay unsaved and `sync` lists them. Files that could not be restored are listed by `sync` as `transcripts_incomplete`
until they are fixed or moved out of the folder (never delete them); `kag transcripts import`
tries every file again. Files from a newer version are kept as they are.

### OCR layers and manual overrides

Ingest queues pages with fewer than 40 non-whitespace characters. When
`pdfimages` and `pdfinfo` are available, it also checks the OCR layer on
pages with a raster covering roughly the whole page. A qualifying image
has a drawn width and height between 80% and 130% of the corresponding
page dimension. This comparison accounts for rotated pages.

The OCR check measures the fraction of word-like tokens among tokens
containing letters. It checks length, vowels including Turkish vowels,
case consistency, and digits or punctuation mixed into words. For pages
with at least eight such tokens, the OCR is suppressed and queued for
transcription when the score is below 80% with a scanner-app hint in
Creator, Producer, or page text. The threshold is 60% without that hint.
The earlier sparse-text rule works independently of the raster check.
Run ingest after upgrading KAG. PDF extractor versions refresh an older
index once, then unchanged files skip extraction again.

`transcribe require` suppresses the text layer and queues all matching PDF
pages without cached transcriptions. `transcribe ignore` keeps the text layer
and skips queueing matching PDFs. Use an exact path or a glob. When several
rules match a PDF, the most recent rule wins. Rules apply to current matches
immediately and persist for future ingest runs.
