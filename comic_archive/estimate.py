"""How much is left to save, and roughly how long it will take and how much room it needs.

A guess for the person watching, from counts and times the inventory already
keeps. Nothing here contacts a site or changes a file.
"""

import json
import math
from contextlib import nullcontext

# The pace is that of the most recent five minutes of downloading: the newest batches that add up to that much
# work, so it follows a change of speed within minutes and one quick or slow batch does not swing it.
PACE_SECONDS = 300
# A wait this short between two batches is the hand-over and part of the work. A longer one is not downloading:
# a pause, a wait for the connection, or the app being closed.
JOINED_SECONDS = 30
ENOUGH_SECONDS, ENOUGH_EPISODES = PACE_SECONDS, 3
# What a library holds, measured on one large library saved in full (about 900 series, 12,000 episodes, 240 GB): the
# episodes a series has to save and the room one saved episode takes. They are fixed figures on purpose. The few
# series or episodes a download has got to say little about the rest: the first four series of that library held
# nine times the average.
# The per-series figure is the average of the series with more than three episodes to save. About half of that
# library's series held only their free first episodes, so the estimate comes out up to twice too high for a
# library like it. Too much room set aside is the better mistake, and a library with fewer such series is not
# put too low.
EPISODES_PER_SERIES = 24
EPISODE_BYTES = 20_000_000


def pace(runs):
    """Episodes saved and seconds worked over the most recent runs, newest first, up to PACE_SECONDS of work.

    Each run is (started, finished, episodes saved) with times in seconds.
    """
    episodes = seconds = 0
    later = None
    for started, finished, saved in runs:
        if finished < started or (later is not None and later < finished):
            continue
        seconds += finished - started
        if later is not None and later - finished <= JOINED_SECONDS:
            seconds += later - finished
        episodes += saved
        later = started
        if seconds >= PACE_SECONDS:
            break
    return {'episodes': episodes, 'seconds': int(seconds)}


def remaining(counts, series_count, unchecked_series, recent, saved_bytes=0):
    """What is left: the bytes it should add, and the seconds it should take at the recent pace (None while that cannot be told)."""
    number = lambda value: value if type(value) is int and value >= 0 else 0
    waiting = number(counts.get('queued')) + number(counts.get('failed'))
    unchecked = min(number(unchecked_series), number(series_count))
    # A series not looked at yet is taken to hold what a series usually holds.
    expected = waiting + unchecked * EPISODES_PER_SERIES
    result = {'waiting_episodes': waiting, 'unchecked_series': unchecked, 'seconds': None,
              'saved_bytes': number(saved_bytes), 'left_bytes': expected * EPISODE_BYTES}
    if (isinstance(recent, dict) and number(recent.get('seconds')) >= ENOUGH_SECONDS
            and number(recent.get('episodes')) >= ENOUGH_EPISODES):
        result['seconds'] = round(expected * recent['seconds'] / recent['episodes'])
    return result

def measured_pace(db, phase):
    """Active seconds per completed item in this library. Older libraries have no sample."""
    row = db.execute('SELECT value FROM settings WHERE key=?', ('pace_' + phase,)).fetchone()
    try:
        seconds = float(row[0]) if row else 0
    except (TypeError, ValueError, OverflowError):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def library_paces(db):
    """Recover active rates from older completed batches until each phase has an item sample."""
    check, save = measured_pace(db, 'check'), measured_pace(db, 'save')
    if check is not None and save is not None:
        return check, save
    scans = downloads = 0
    scan_time = download_time = 0.0
    # Bound the amount of historical work on a status refresh. A completed batch records
    # scanning and total active time separately. History/list traversal is not a series check.
    for row, in db.execute('SELECT summary FROM runs WHERE finished_at IS NOT NULL ORDER BY started_at DESC LIMIT 40'):
        try:
            batch = json.loads(row)
        except (TypeError, ValueError):
            continue
        if not isinstance(batch, dict):
            continue
        elapsed, scanning = batch.get('elapsed_seconds'), batch.get('scan_elapsed_seconds', 0)
        if not all(type(v) in (int, float) and math.isfinite(v) for v in (scanning, elapsed)) or not 0 <= scanning <= elapsed:
            continue
        refresh = batch.get('refresh') or {}
        if isinstance(refresh, dict):
            count = refresh.get('successful_series_checks')
            history = refresh.get('purchase_history') or {}
            if (type(count) is int and count > 0 and scanning > 0 and not refresh.get('lists_refreshed') and
                    isinstance(history, dict) and not history.get('pages_read') and not history.get('links_processed')):
                scans += count
                scan_time += scanning
        archives = batch.get('archived_episode_ids')
        if isinstance(archives, list) and archives and elapsed > scanning:
            downloads += len(archives)
            download_time += elapsed - scanning
        if (check or scan_time >= PACE_SECONDS) and (save or download_time >= PACE_SECONDS):
            break
    return check or (scan_time / scans if scans else None), save or (download_time / downloads if downloads else None)


def record_duration(db, phase, seconds, *, commit=True):
    """Keep a moving average of completed work. Idle time between items is excluded."""
    if seconds <= 0 or not math.isfinite(seconds):
        return
    prior = measured_pace(db, phase)
    average = seconds if prior is None else prior + (seconds - prior) / 5
    with db if commit else nullcontext():
        db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)', ('pace_' + phase, str(average)))
