# SongRec comparison engine

`recognizer.py` can identify tracks with [SongRec](https://github.com/marin-m/SongRec)
instead of, or alongside, `shazamio`. The point is to compare accuracy: both
clients talk to Shazam's servers, but they fingerprint audio differently.

Three modes, set by `WXDU_RECOGNIZER`:

| value      | behaviour                                                           |
| ---------- | ------------------------------------------------------------------- |
| `shazamio` | current behaviour; shazamio only (default)                          |
| `songrec`  | SongRec only                                                        |
| `both`     | shazamio then SongRec on the same capture, `WXDU_BOTH_DELAY`s apart |

In `both` mode the two runs are sequential, not concurrent, so Shazam's servers
see the same gentle cadence as before (just twice per cycle). Each engine posts
its own row when it sees a song it hasn't posted yet. The row carries a
`source` field so the database can tell them apart.

## Install SongRec (macOS)

Use the **Python version** of SongRec. It is the only one that is straightforward
on macOS: pure Python, command-line only, no GUI libraries. It needs Python 3.14+
and a few pip packages; its file-recognition path imports only pydub, numpy and
requests, so it needs no PortAudio and no GUI toolkit.

### Upgrade the recognizer's venv to 3.14

Install SongRec into the recognizer's **own** venv rather than a second one. The
whole stack supports 3.14 (verified: `requirements.txt` installs cleanly,
shazamio's compiled core ships an `abi3` wheel so nothing builds from source,
and the test suite passes on 3.14). One interpreter means one venv to keep
patched and no absolute path in the config.

```bash
# Homebrew Python 3.14 (skip if you already have python3.14)
brew install python@3.14

# get the SongRec source once (the install below reads this directory)
git clone --depth 1 https://github.com/marin-m/SongRec.git ~/SongRec

cd ~/codetools/stream-sleuth
./venv/bin/pip freeze > /tmp/venv-before.txt   # in case something was installed by hand

# stop the service so nothing is using the old venv
launchctl unload ~/Library/LaunchAgents/com.wxdu.stream-sleuth.plist
mv venv venv-old

# create the venv at its FINAL path -- do not build it elsewhere and move it
python3.14 -m venv venv
./venv/bin/pip install -r requirements.txt

# install SongRec into the same venv
./venv/bin/pip install ~/SongRec/python-version

# sanity check
./venv/bin/songrec-audio-file-to-recognized-song --help
```

If the `pip install ~/SongRec/python-version` step fails with `Invalid
requirement ... Expected package name at the start of dependency specifier`,
the clone did not happen (or went somewhere else) and pip is reading a path that
does not exist. Check with `ls ~/SongRec/python-version`.

Then restart the service:

```bash
launchctl load ~/Library/LaunchAgents/com.wxdu.stream-sleuth.plist
```

Keep `venv-old` until you've watched a few cycles, then delete it. If the
service is not running under launchd, just stop it and start it again.

**Do not build the venv at one path and move it.** A venv's console scripts
(such as `songrec-audio-file-to-recognized-song`) have the interpreter's
absolute path baked into their shebang at creation time. Moving the directory
leaves those shebangs pointing at the old location, so `python` still works
(its symlink is absolute and `pyvenv.cfg` records the base interpreter) but the
scripts fail with `bad interpreter: ... No such file or directory`. The
recognizer's startup check catches this and refuses to run; if you hit it,
recreate the venv at its final path or reinstall SongRec.

> **Why not the Rust build?** It is upstream's primary implementation, but macOS
> is not officially supported and even a CLI-only build needs glib, libsoup3 and
> gettext from Homebrew, plus GTK/libadwaita and possibly XQuartz for the GUI.
> Not worth it for a comparison tool. The Python version speaks the same Shazam
> protocol and fingerprinting, just slower per call — irrelevant here because we
> send one 6-12 second clip every 23 seconds.

> The Rust build is the upstream primary implementation, but macOS is not
> officially supported and even a CLI-only build needs glib, libsoup3 and gettext
> from Homebrew (plus GTK4/libadwaita/blueprint-compiler and possibly XQuartz for
> the GUI). Not worth it for a comparison tool. The Python version is the same
> Shazam protocol and fingerprinting, just slower per call — irrelevant here
> because we send one 6-12 second clip every 23 seconds.

## Point the recognizer at it

The command name differs from the Rust binary's: the Python package installs
`songrec-audio-file-to-recognized-song`, not `songrec audio-file-to-recognized-song`.
That is upstream's packaging choice, not a second code path — the recognizer just
runs whatever `WXDU_SONGREC_CMD` says.

With SongRec in the recognizer's venv, **no configuration is needed**. The
default command name is resolved next to the running interpreter as well as on
`PATH`, so `venv/bin/songrec-audio-file-to-recognized-song` is found even though
launchd does not put `venv/bin` on `PATH`. Set `WXDU_SONGREC_CMD` only if you
installed SongRec somewhere else:

```bash
WXDU_SONGREC_CMD="/Users/<you>/somewhere/songrec-audio-file-to-recognized-song"
```

Test it by hand on a short clip before switching the service:

```bash
./venv/bin/songrec-audio-file-to-recognized-song /path/to/clip.wav
```

It prints the raw Shazam JSON on stdout. A no-match run prints an object with an
empty `matches` list (`{"matches": [], ...}`), or the string `"(Not enough
data)"` when the clip is too short to fingerprint; `recognizer.py` treats either
as "no match", not an error. Note that it retries with more audio inside a single
invocation, so a long clip can make several Shazam requests — our captures are
6-12 seconds and its internal cap is 12, so in practice it is one request per
call.

## Configure the recognizer

Add these to `.env` (or the launchd plist):

```bash
WXDU_RECOGNIZER=both
WXDU_BOTH_DELAY=2
```

`WXDU_SONGREC_CMD` is only needed if the command is not in the recognizer's venv
(see above).

If you run the service under launchd, `.env` is only read by `run.sh`; the plist
runs `recognizer.py` directly. Put these keys in the plist's
`EnvironmentVariables` dict instead.

`WXDU_BOTH_DELAY` is the pause between the shazamio and SongRec calls. It exists
so the same audio doesn't hit Shazam's servers back-to-back. Two seconds is
plenty; raise it if you see rate-limit responses.

`both` doubles the Shazam requests per cycle. If that is too much for a
long-running comparison, raise `WXDU_INTERVAL` (for example, 23 -> 46) or run
`both` only during a comparison window. The API's ingest endpoint has its own
rate limit (30 posts/minute per IP); two posts per song change is well under it.

## Database changes

The table is `plmanager.shazamplaying`. Add one column and one index. Run this
once on the MySQL server as an admin user. **Do this before deploying the API
change or switching the recognizer to `both`** — the API's INSERT names the
`source` column, so it fails against an unmigrated table.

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

For a fresh install, `wxdnew/api/shazam_table.sql` already includes the column
(the ALTER above is in that file as a commented migration section):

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

Done. `api/routes/shazam.js` now:

- includes `source` in `COLUMNS`, so both read endpoints return it;
- validates `source` against the closed set `shazamio` / `songrec` and writes it
  in the INSERT. A missing `source` defaults to `shazamio` (so an older
  recognizer keeps working); a present-but-unknown value is rejected with `400`
  rather than silently stored.

`api/README.md` and `api/shazam_table.sql` were updated to match. The response
shape gains one key; no endpoint paths or query parameters change.

Backward compatibility: an old recognizer that omits `source` still works and
gets `'shazamio'`. An old API that ignores `source` still stores both engines'
rows, but without the source label; the comparison queries below would then be
unable to tell them apart. Apply the API change before switching to `both`.

## Adrenalin (`adrenalin/plmanager/playlist`)

Done. The DJ's playlist entry page still shows the 5 most recent captures, but
now merges the per-engine rows so one song appears once:

- `service/identify/index.php` scans the newest 60 rows (not 5) and passes them
  to `service/identify/merge.php`, which collapses **adjacent** rows for the same
  artist/song within 300 seconds into one capture and unions their sources.
  Only adjacent rows merge, so a genuine repeat play ("song A, song B, song A")
  still shows twice. Old rows with no `source` are treated as `shazamio`.
- The JSON gains a `source` field: `shazamio`, `songrec`, or `both` when the two
  engines agreed. `both` is derived here and never written to the database.
- `user/identify.js` renders a small badge on each button with that label.
- `css/rlnowplaying.css` styles the badge.

If the table has not been migrated yet, the identify query fails and the DJ sees
an empty list — migrate first.

## Comparing accuracy

Hits per engine per day:

```sql
SELECT DATE(created) AS day, source, COUNT(*) AS hits
FROM plmanager.shazamplaying
WHERE created >= NOW() - INTERVAL 14 DAY
GROUP BY day, source
ORDER BY day DESC, source;
```

Songs only one engine found (during the comparison window). Group by song, not
by source — grouping by source would make every group trivially single-source:

```sql
SELECT artist, song, MIN(source) AS source, MIN(created) AS first_seen
FROM plmanager.shazamplaying
WHERE created >= NOW() - INTERVAL 7 DAY
GROUP BY artist, song
HAVING COUNT(DISTINCT source) = 1
ORDER BY first_seen DESC;
```

How often the two engines agreed, as a percentage of distinct songs:

```sql
SELECT
  COUNT(*) AS songs,
  SUM(engines > 1) AS found_by_both,
  ROUND(100 * SUM(engines > 1) / COUNT(*), 1) AS pct_both
FROM (
  SELECT artist, song, COUNT(DISTINCT source) AS engines
  FROM plmanager.shazamplaying
  WHERE created >= NOW() - INTERVAL 7 DAY
  GROUP BY artist, song
) AS per_song;
```

Caveat: the recognizer posts only when a source sees a _new_ song. A miss leaves
no row. To measure misses you need to know what was actually on air; use the
playlist log or the DJ's show log as ground truth and join on time. The queries
above measure "what each engine reported", not "what it missed".

## Deploy order

The order matters, because each step starts naming the `source` column:

1. **MySQL** — run the `ALTER` (or the `CREATE TABLE` on a fresh install).
2. **API** (`wxdnew/api`) — deploy the `shazam.js` change and restart it.
3. **Adrenalin** — deploy the identify endpoint, `merge.php`, `identify.js` and
   the CSS. The old recognizer keeps working throughout; its rows just get
   `source='shazamio'`.
4. **stream-sleuth** — deploy the recognizer, upgrade its venv to 3.14 and
   install SongRec into it (see [Install SongRec](#install-songrec-macos)), then
   set `WXDU_RECOGNIZER=both` (or `songrec`) and restart the service.

Steps 1-3 are invisible to DJs until step 4: with only shazamio posting, the
merge sees one row per song and every badge reads `shazamio`. Step 4's venv
upgrade is safe to do before the engine switch — with `WXDU_RECOGNIZER` left at
`shazamio`, the 3.14 venv behaves exactly like the old one.

## Rollback

Set `WXDU_RECOGNIZER=shazamio` (or remove the variable) and restart the service.
New rows keep `source='shazamio'`; the column and index can stay. The API change
is backward compatible. If the 3.14 venv itself misbehaves, swap `venv-old` back
in (see the install section) and restart — the recognizer's code is unchanged.
