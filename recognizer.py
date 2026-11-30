#!/usr/bin/env python3
"""WXDU stream Shazam recognizer.

Runs continuously on the WXDU iMac. Every INTERVAL seconds it samples a few
seconds of the live stream, identifies the track with Shazam, and -- when the
song changes -- POSTs it to the wxdu API, which stores it in
plmanager.shazamplaying. Adrenalin's playlist entry page surfaces the 5 most
recent as clickable buttons for live DJs.

Config is via environment variables (see .env.example / the launchd plist):

  WXDU_STREAM_URL    stream to sample      (default: 192 kbps stream)
  WXDU_SHAZAM_API    ingest endpoint URL   (default: https://api.wxdu.art/api/shazam)
  WXDU_SHAZAM_SECRET shared secret         (REQUIRED; matches the API's SHAZAM_INGEST_SECRET)
  WXDU_INTERVAL      pause between tries    (default: 23; while getting hits)
  WXDU_INTERVAL_GAP  pause between tries    (default: 4;  during a miss/gap, to
                                             catch the next track sooner)
  WXDU_CAPTURE_FAST  speedy capture seconds (default: 6;  used while getting hits)
  WXDU_CAPTURE_SLOW  longer capture seconds (default: 12; used after a miss)
  WXDU_VERBOSE       log every cycle        (default: off; set 1 to see each tick,
                                             incl. same-song hits and repeat misses)
  WXDU_RECOGNIZER    shazamio | songrec | both (default: shazamio)
  WXDU_SONGREC_CMD   songrec command to run (default:
                     "songrec-audio-file-to-recognized-song")
  WXDU_BOTH_DELAY    seconds between engines in "both" mode (default: 2)

Capture length adapts: it starts speedy (WXDU_CAPTURE_FAST). Any hit -- a new
song or the same one still playing -- keeps it speedy. A miss (can't identify
what's on air) escalates to WXDU_CAPTURE_SLOW to improve the odds, staying there
until a hit lands, then dropping back to speedy.

In "both" mode the two recognizers run sequentially against the same capture,
with WXDU_BOTH_DELAY seconds between them so Shazam's servers aren't hit
back-to-back. Each engine posts its own row (tagged with a source field) when it
sees a song it hasn't posted before. See docs/songrec.md for the table and API
changes that go with it.
"""

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

from shazamio import Shazam

STREAM_URL   = os.environ.get("WXDU_STREAM_URL", "https://stream.wxdu.art/wxdu192.mp3")
API_URL      = os.environ.get("WXDU_SHAZAM_API", "https://api.wxdu.art/api/shazam")
API_SECRET   = os.environ.get("WXDU_SHAZAM_SECRET", "")
INTERVAL     = int(os.environ.get("WXDU_INTERVAL", "23"))
INTERVAL_GAP = int(os.environ.get("WXDU_INTERVAL_GAP", "4"))
CAPTURE_FAST = int(os.environ.get("WXDU_CAPTURE_FAST", "6"))
CAPTURE_SLOW = int(os.environ.get("WXDU_CAPTURE_SLOW", "12"))
# When set (1/true/yes), log every cycle -- including same-song hits and repeat
# misses -- so you can watch it tick. Off by default to keep the log quiet.
VERBOSE      = os.environ.get("WXDU_VERBOSE", "").lower() in ("1", "true", "yes")
RECOGNIZER   = os.environ.get("WXDU_RECOGNIZER", "shazamio").strip().lower()
SONGREC_CMD  = os.environ.get(
    "WXDU_SONGREC_CMD", "songrec-audio-file-to-recognized-song"
)
BOTH_DELAY   = float(os.environ.get("WXDU_BOTH_DELAY", "2"))


def capture(path, seconds):
    """Grab `seconds` of the stream into a small mono 16kHz wav via ffmpeg."""
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-i", STREAM_URL,
            "-t", str(seconds),
            "-ac", "1", "-ar", "16000",
            "-f", "wav", path,
        ],
        check=True,
        timeout=seconds + 25,
        stdin=subprocess.DEVNULL,
    )


def parse(out):
    """Pull artist/song/album/label out of Shazam's response, or None on no match."""
    track = out.get("track") if isinstance(out, dict) else None
    if not track:
        return None
    result = {
        "artist": track.get("subtitle", "") or "",
        "song":   track.get("title", "") or "",
        "album":  "",
        "label":  "",
    }
    for section in track.get("sections", []) or []:
        for md in section.get("metadata", []) or []:
            key = (md.get("title") or "").strip().lower()
            val = md.get("text", "") or ""
            if key == "album" and not result["album"]:
                result["album"] = val
            elif key == "label" and not result["label"]:
                result["label"] = val
    return result


def resolve_songrec_binary(name):
    """Return a runnable path for `name`, or None if it can't be found.

    Checks PATH first, then the directory of the interpreter running this
    script. That second lookup matters when songrec is installed into the same
    venv as the recognizer: the launchd job runs `venv/bin/python recognizer.py`
    and does not put `venv/bin` on PATH, so a bare `songrec-...` name would
    otherwise be invisible even though the script sits right next to python.
    """
    if not name:
        return None
    if os.sep in name:
        return name if os.access(name, os.X_OK) else None
    found = shutil.which(name)
    if found:
        return found
    neighbour = os.path.join(os.path.dirname(sys.executable), name)
    if os.path.isfile(neighbour) and os.access(neighbour, os.X_OK):
        return neighbour
    return None


def run_songrec(path):
    """Run the songrec CLI on `path` and return its raw Shazam JSON response.

    SongRec's file-recognition entry point prints the same JSON shape as
    shazamio, so parse() handles both. A no-match run often exits non-zero with
    empty stdout; treat that as no match, not an error.

    If WXDU_SONGREC_CMD contains the literal {path}, the audio path is
    substituted there instead of being appended -- handy for wrapper commands
    that need the file in a specific position.
    """
    parts = shlex.split(SONGREC_CMD)
    if not parts:
        raise RuntimeError("WXDU_SONGREC_CMD is empty")
    binary = resolve_songrec_binary(parts[0])
    if binary is None:
        raise RuntimeError(f"songrec command not found: {parts[0]}")
    parts[0] = binary
    if "{path}" in SONGREC_CMD:
        cmd = [part.replace("{path}", path) for part in parts]
    else:
        cmd = parts + [path]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=45,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError as e:
        # The file was resolved above, so it exists. A FileNotFoundError here
        # means the kernel could not find the interpreter named in its shebang
        # -- the classic symptom of a venv that was moved after creation.
        raise RuntimeError(
            f"{cmd[0]} exists but cannot be executed: its shebang interpreter "
            f"is missing. Recreate the venv or reinstall SongRec "
            f"(see docs/songrec.md)."
        ) from e
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("songrec timed out after 45s") from e

    out = proc.stdout.strip()
    if not out:
        # No JSON means no match; diagnostics go to stderr.
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError as e:
        if "no match" in out.lower():
            return None
        raise RuntimeError(f"songrec output was not JSON: {out[:200]!r}") from e


def check_songrec():
    """Fail early with a clear message when songrec can't actually run.

    Existence is not enough: a venv that was moved after creation leaves its
    console scripts with a shebang pointing at a path that no longer exists, so
    the file stats fine but cannot be executed. Run it once so that failure
    surfaces at startup instead of once per cycle.
    """
    parts = shlex.split(SONGREC_CMD)
    if not parts:
        print("WXDU_SONGREC_CMD is empty; set it or unset WXDU_RECOGNIZER.",
              file=sys.stderr)
        sys.exit(1)
    binary = resolve_songrec_binary(parts[0])
    if binary is None:
        print(
            f"songrec command not found: {parts[0]!r}. Install SongRec or set "
            f"WXDU_SONGREC_CMD to the full command (see docs/songrec.md).",
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        subprocess.run(
            [binary, "--help"],
            capture_output=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        print(
            f"{binary} exists but cannot be executed: its shebang interpreter "
            f"is missing. Recreate the venv or reinstall SongRec "
            f"(see docs/songrec.md).",
            file=sys.stderr,
        )
        sys.exit(1)
    except subprocess.TimeoutExpired:
        print(
            f"{binary} did not respond to --help within 15s; check that it "
            f"starts correctly.",
            file=sys.stderr,
        )
        sys.exit(1)
    except OSError as e:
        print(f"{binary} could not be executed: {e}", file=sys.stderr)
        sys.exit(1)


def post(track, source="shazamio"):
    """POST a recognized track to the wxdu API ingest endpoint.

    `source` records which recognizer produced the row. The API ignores unknown
    fields until its schema is updated; see docs/songrec.md for the migration.
    """
    payload = {**track, "source": source}
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        API_URL,
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-Ingest-Secret": API_SECRET,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.status


async def _recognize(path):
    # Close the client each cycle: it owns an aiohttp session and pooled
    # connections, which otherwise leak and log "Unclosed client session"
    # warnings on every run.
    shazam = Shazam()
    try:
        return await shazam.recognize(path)
    finally:
        await shazam.close()


def identify_once(seconds, engine=RECOGNIZER):
    """Capture once and identify with the selected engine(s).

    Returns {source: parsed_track_or_None}; songrec failures are reported in a
    "songrec_error" key so a "both" run still posts the shazamio result.
    """
    tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    tmp.close()
    try:
        capture(tmp.name, seconds)
        results = {}
        if engine in ("shazamio", "both"):
            results["shazamio"] = parse(asyncio.run(_recognize(tmp.name)))
        if engine in ("songrec", "both"):
            if engine == "both":
                time.sleep(BOTH_DELAY)
            try:
                results["songrec"] = parse(run_songrec(tmp.name))
            except Exception as e:  # noqa: BLE001 - keep the shazamio result usable
                results["songrec_error"] = str(e)
        return results
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


def main():
    if not API_SECRET:
        print("WXDU_SHAZAM_SECRET is not set; refusing to run.", file=sys.stderr)
        sys.exit(1)
    if RECOGNIZER not in ("shazamio", "songrec", "both"):
        print(
            f"WXDU_RECOGNIZER must be shazamio, songrec, or both (got {RECOGNIZER!r})",
            file=sys.stderr,
        )
        sys.exit(1)
    if RECOGNIZER in ("songrec", "both"):
        check_songrec()

    print(f"stream-sleuth: sampling {STREAM_URL} "
          f"(recognizer: {RECOGNIZER}, "
          f"hit: {CAPTURE_FAST}s cap / {INTERVAL}s pause, "
          f"gap: {CAPTURE_SLOW}s cap / {INTERVAL_GAP}s pause) -> {API_URL}", flush=True)
    last_keys = {}   # per-source "last posted" key
    window = CAPTURE_FAST   # start speedy

    while True:
        try:
            results = identify_once(window)
            hit = False
            for source, track in results.items():
                if source.endswith("_error"):
                    print(f"[{time.strftime('%H:%M:%S')}] {source}: {track}",
                          file=sys.stderr, flush=True)
                    continue
                if track and track["song"]:
                    hit = True
                    key = (track["artist"].lower(), track["song"].lower())
                    if key != last_keys.get(source):
                        # Only post when the song changes, so the DB is a clean
                        # log of distinct tracks rather than a duplicate every
                        # cycle. Each engine keeps its own last key.
                        status = post(track, source)
                        last_keys[source] = key
                        print(f"[{time.strftime('%H:%M:%S')}] posted ({status}) "
                              f"[{source}]: {track['artist']} - {track['song']}",
                              flush=True)
                    elif VERBOSE:
                        print(f"[{time.strftime('%H:%M:%S')}] still playing "
                              f"[{source}]: {track['artist']} - {track['song']}",
                              flush=True)
                elif VERBOSE:
                    print(f"[{time.strftime('%H:%M:%S')}] no match [{source}]",
                          flush=True)
            if hit:
                # Any hit (new or the same track still playing) means we're
                # confident about what's on air -- keep captures speedy.
                window = CAPTURE_FAST
            else:
                # Miss: can't identify the current audio (usually a song change
                # we haven't caught yet). Lengthen the capture to improve the
                # odds, and stay there until something hits.
                if window != CAPTURE_SLOW:
                    print(f"[{time.strftime('%H:%M:%S')}] no match, "
                          f"extending capture to {CAPTURE_SLOW}s", flush=True)
                elif VERBOSE:
                    print(f"[{time.strftime('%H:%M:%S')}] no match ({CAPTURE_SLOW}s)", flush=True)
                window = CAPTURE_SLOW
        except Exception as e:  # noqa: BLE001 - keep the loop alive through any error
            print(f"[{time.strftime('%H:%M:%S')}] error: {e}", file=sys.stderr, flush=True)

        # Shorter pause while we're in the miss/gap state, so we catch the next
        # track sooner; relaxed pause once a track is identified.
        time.sleep(INTERVAL_GAP if window == CAPTURE_SLOW else INTERVAL)


if __name__ == "__main__":
    main()
