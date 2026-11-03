# SongRec comparison engine

`recognizer.py` can identify tracks with [SongRec](https://github.com/marin-m/SongRec)
instead of, or alongside, `shazamio`. The point is to compare accuracy: both
clients talk to Shazam's servers, but they fingerprint audio differently.

Three modes, set by `WXDU_RECOGNIZER`:

| value      | behaviour                                                              |
| ---------- | ---------------------------------------------------------------------- |
| `shazamio` | current behaviour; shazamio only (default)                              |
| `songrec`  | SongRec only                                                            |
| `both`     | shazamio then SongRec on the same capture, `WXDU_BOTH_DELAY`s apart      |

In `both` mode the two runs are sequential, not concurrent, so Shazam's servers
see the same gentle cadence as before (just twice per cycle). Each engine posts
its own row when it sees a song it hasn't posted yet. The row carries a
`source` field so the database can tell them apart.

## Install SongRec (macOS)

SongRec is a Rust application. There is no Homebrew formula and no macOS binary
in the upstream releases, so build it once:

```bash
# Rust toolchain (skip if you already have cargo)
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
source "$HOME/.cargo/env"

git clone https://github.com/marin-m/SongRec.git
cd SongRec
cargo build --release
sudo cp target/release/songrec /usr/local/bin/
songrec --version
```

The Rust build currently needs Rust 1.92 or newer. If that is a problem on the
iMac, use the Python version instead (it needs Python 3.14+):

```bash
python3.14 -m venv ~/songrec-venv
~/songrec-venv/bin/pip install ./SongRec/python-version
# script name is different:
~/songrec-venv/bin/songrec-audio-file-to-recognized-song --help
```

Then point `WXDU_SONGREC_CMD` at whichever command you installed. The default is
the Rust CLI:

```bash
WXDU_SONGREC_CMD="songrec audio-file-to-recognized-song"
# Python version:
# WXDU_SONGREC_CMD="/Users/<you>/songrec-venv/bin/songrec-audio-file-to-recognized-song"
# Flatpak on Linux:
# WXDU_SONGREC_CMD="flatpak run --file-forwarding re.fossplant.songrec audio-file-to-recognized-song @@ {path} @@"
```

Test it by hand on a short clip before switching the service:

```bash
songrec audio-file-to-recognized-song /path/to/clip.wav
```

It prints the raw Shazam JSON on stdout. A no-match run usually prints nothing
and exits non-zero; `recognizer.py` treats that as "no match", not an error.

## Configure the recognizer

Add these to `.env` (or the launchd plist):

```bash
WXDU_RECOGNIZER=both
WXDU_SONGREC_CMD="songrec audio-file-to-recognized-song"
WXDU_BOTH_DELAY=2
```

`WXDU_BOTH_DELAY` is the pause between the shazamio and SongRec calls. It exists
so the same audio doesn't hit Shazam's servers back-to-back. Two seconds is
plenty; raise it if you see rate-limit responses.

`both` doubles the Shazam requests per cycle. If that is too much for a
long-running comparison, raise `WXDU_INTERVAL` (for example, 23 -> 46) or run
`both` only during a comparison window. The API's ingest endpoint has its own
rate limit (30 posts/minute per IP); two posts per song change is well under it.

## Database changes

The table is `plmanager.shazamplaying`. Add one column and one index. Run this
once on the MySQL server as an admin user:

```sql
ALTER TABLE plmanager.shazamplaying
  ADD COLUMN source VARCHAR(20) NOT NULL DEFAULT 'shazamio' AFTER label,
  ADD INDEX idx_shazamplaying_source (source);
```

Why this shape:

- `VARCHAR(20)` rather than `ENUM` leaves room for more engines later without
  another `ALTER`.
- `DEFAULT 'shazamio'` backfills existing rows and keeps the old API path working
  when a client omits `source`.
- The index makes "how many hits did each engine get this week" cheap. The table
  is small (roughly 300 rows/day), so this is optional but harmless.

For a fresh install, update `wxdnew/api/shazam_table.sql` to include the column:

```sql
CREATE TABLE IF NOT EXISTS plmanager.shazamplaying (
  id      INT AUTO_INCREMENT PRIMARY KEY,
  created TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
  artist  VARCHAR(255) NOT NULL DEFAULT '',
  song    VARCHAR(255) NOT NULL DEFAULT '',
  album   VARCHAR(255) NOT NULL DEFAULT '',
  label   VARCHAR(255) NOT NULL DEFAULT '',
  source  VARCHAR(20)  NOT NULL DEFAULT 'shazamio'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX idx_shazamplaying_created ON plmanager.shazamplaying (created);
CREATE INDEX idx_shazamplaying_source  ON plmanager.shazamplaying (source);
```

The `wxdu_shazam` user's grants do not change: it already has `SELECT, INSERT`
on the table, and `source` is just another column in those statements.

## API changes (`wxdnew/api`)

The recognizer sends `source` in the POST body. The API needs to read it and
write it. Three edits in `api/routes/shazam.js`:

1. Include `source` in the read column list:

```javascript
const COLUMNS = 'id, created, artist, song, album, label, source';
```

2. Validate and insert `source` in the POST handler:

```javascript
const allowedSources = new Set(['shazamio', 'songrec']);
const source = allowedSources.has(req.body.source) ? req.body.source : 'shazamio';

const pool = getShazamPool();
await pool.query(
  'INSERT INTO shazamplaying (artist, song, album, label, source) VALUES (?, ?, ?, ?, ?)',
  [artist, song, album, label, source]
);
```

3. Update the API's `README.md` example response to show `source`. The GET
   endpoints already return "every column", so they pick up the new field as soon
   as `COLUMNS` changes. The response shape gains one key; no endpoint paths or
   query parameters change.

Backward compatibility: an old recognizer that omits `source` still works and
gets `'shazamio'`. An old API that ignores `source` still stores both engines'
rows, but without the source label; the comparison queries below would then be
unable to tell them apart. Apply the API change before switching to `both`.

## Comparing accuracy

Hits per engine per day:

```sql
SELECT DATE(created) AS day, source, COUNT(*) AS hits
FROM plmanager.shazamplaying
WHERE created >= NOW() - INTERVAL 14 DAY
GROUP BY day, source
ORDER BY day DESC, source;
```

Songs only one engine found (during the comparison window):

```sql
SELECT artist, song, source, MIN(created) AS first_seen
FROM plmanager.shazamplaying
WHERE created >= NOW() - INTERVAL 7 DAY
GROUP BY artist, song, source
HAVING COUNT(DISTINCT source) = 1
ORDER BY first_seen DESC;
```

Caveat: the recognizer posts only when a source sees a *new* song. A miss leaves
no row. To measure misses you need to know what was actually on air; use the
playlist log or the DJ's show log as ground truth and join on time. The queries
above measure "what each engine reported", not "what it missed".

## Rollback

Set `WXDU_RECOGNIZER=shazamio` (or remove the variable) and restart the service.
New rows keep `source='shazamio'`; the column and index can stay. The API change
is backward compatible.
