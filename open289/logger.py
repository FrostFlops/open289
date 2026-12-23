"""Long-running logging of live readings (BLE notifications) to CSV or JSONL, with reconnect after link loss.

One reading per notification (about 4 per second), or one per --every interval (the most recent reading at each
tick). Optional periodic display snapshots (QDDB through the adapter pass-through) add what the live packets do not
carry: modes (HOLD, MIN MAX, REL ...) and MIN/MAX/AVG values. A run ends at --duration, on "open289 stop", on
Ctrl+C, or when the link is lost and does not come back within --reconnect-for. The first connection is tried once,
or for --wait-for; the output file is created when it succeeds.
"""
from __future__ import annotations

import asyncio
import contextlib
import csv
import json
import math
import os
import time

from .errors import Open289Error
from .meter import parse_meas_header
from .paths import state_dir
from .records import header_dict, live_dict
from .transport import READING_CHR, Link

CSV_FIELDS = ['pc_time', 'local_time', 'value', 'unit', 'display', 'state', 'function', 'attribute',
              'secondary_value', 'secondary_unit', 'secondary_display']


def stop_request_path():
    return os.path.join(state_dir(), 'stop.request')


def request_stop():
    p = stop_request_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, 'w') as f:
        f.write(str(time.time()))


def clear_stop_request():
    try:
        os.remove(stop_request_path())
    except OSError:
        pass


def stop_requested():
    return os.path.exists(stop_request_path())


class _Stats:
    """Running min / max / mean of the primary value per unit."""

    def __init__(self):
        self.by_unit = {}

    def add(self, unit, value):
        if value is None or not math.isfinite(value):
            return
        s = self.by_unit.setdefault(unit, {'n': 0, 'min': value, 'max': value, 'sum': 0.0})
        s['n'] += 1
        s['min'] = min(s['min'], value)
        s['max'] = max(s['max'], value)
        s['sum'] += value

    def public(self):
        return {u: {'n': s['n'], 'min': s['min'], 'max': s['max'], 'mean': s['sum'] / s['n']}
                for u, s in self.by_unit.items() if s['n']}


class _Writer:
    def __init__(self, path, fmt):
        self.path = path
        self.fmt = fmt
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, exist_ok=True)
        self.fh = open(path, 'w', newline='' if fmt == 'csv' else None, encoding='utf-8')
        self.side = None
        if fmt == 'csv':
            self.csv = csv.DictWriter(self.fh, fieldnames=CSV_FIELDS)
            self.csv.writeheader()

    def reading(self, rec, raw_hex):
        if self.fmt == 'jsonl':
            self.fh.write(json.dumps({**rec, 'type': 'ble', 'hex': raw_hex}, ensure_ascii=False) + '\n')
        else:
            sec = rec.get('secondary') or {}
            self.csv.writerow({
                'pc_time': f"{rec['t']:.3f}",
                'local_time': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(rec['t'])) + f".{int(rec['t'] % 1 * 1000):03d}",
                'value': '' if rec['value'] is None else rec['value'], 'unit': rec['unit'],
                'display': rec['display'], 'state': rec['state'], 'function': rec['function'],
                'attribute': rec.get('attribute') or '',
                'secondary_value': '' if sec.get('value') is None else sec['value'],
                'secondary_unit': sec.get('unit', ''), 'secondary_display': sec.get('display', '')})
        self.fh.flush()

    def snapshot(self, obj):
        if self.fmt == 'jsonl':
            self.fh.write(json.dumps({**obj, 'type': 'qddb'}, ensure_ascii=False) + '\n')
            self.fh.flush()
            return
        if self.side is None:                      # CSV: snapshots go to a JSONL sidecar
            self.side = open(self.path + '.display.jsonl', 'w', encoding='utf-8')
        self.side.write(json.dumps(obj, ensure_ascii=False) + '\n')
        self.side.flush()

    def event(self, obj):
        if self.fmt == 'jsonl':
            self.fh.write(json.dumps(obj, ensure_ascii=False) + '\n')
            self.fh.flush()

    def close(self):
        for f in (self.fh, self.side):
            if f:
                f.close()

    @property
    def side_path(self):
        return self.side.name if self.side else None


class _StopWaiting(Exception):
    """The run ended (stop request, duration) while a connection attempt was in progress."""


def _check_writable(path):
    """Fail early on an unusable output path, without creating or truncating the file."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    existed = os.path.exists(path)
    open(path, 'a').close()
    if not existed:
        os.remove(path)


async def run_log(*, address, out_path, fmt='csv', duration=None, every=0.0, snapshot_every=0.0,
                  status_every=10.0, reconnect_for=300.0, wait_for=0.0, verbose=False, emit=print, live_timeout=10.0):
    """Log until duration / stop request / Ctrl+C / unrecoverable link loss. Returns the summary dict."""
    _check_writable(out_path)
    w = None                         # opened at the first connection
    stats = _Stats()
    t_start = time.time()
    deadline = None                  # set at the first connection: --duration is logging time, not scan time
    t_connected = None
    n_written = 0
    n_packets = 0
    n_snapshots = 0
    gaps = []
    stopped_by = None
    last_rec = None
    next_write = None                # --every: the next tick of the fixed grid
    attempts = 0                     # failed connection attempts since the last connection
    last_error = None
    pending = None                   # decimation: the most recent reading not yet written
    next_status = t_start + status_every if status_every else None
    meter_info = {}

    def finished():
        nonlocal stopped_by
        if deadline and time.time() >= deadline:
            stopped_by = 'duration'
        elif stop_requested():
            stopped_by = 'stop'
        return stopped_by is not None

    def write(rec, hexs):
        nonlocal n_written
        w.reading(rec, hexs)
        stats.add(rec['unit'], rec['value'])
        n_written += 1

    def status(state):
        nonlocal next_status
        if not next_status or time.time() < next_status:
            return
        next_status = time.time() + status_every
        o = {'ok': True, 'cmd': 'log', 'event': 'status', 'state': state, 'elapsed_s': round(time.time() - t_start, 1),
             'records': n_written, 'last': last_rec and last_rec['display']}
        if state != 'logging':
            o.update(attempts=attempts, last_error=last_error)
        emit(o)

    async def retry_pause(state):
        t_end = time.time() + 3.0
        while time.time() < t_end and not finished():
            status(state)
            await asyncio.sleep(0.25)

    @contextlib.asynccontextmanager
    async def connection():
        """A connected Link. While it connects (a scan alone takes up to 30 s) status lines and stop requests work."""
        link = Link(address, verbose=verbose)
        task = asyncio.create_task(link.__aenter__())
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=0.5)
                if not task.done():
                    status('reconnecting' if t_connected else 'connecting')
                    if finished():
                        raise _StopWaiting
        except BaseException:
            task.cancel()
            await asyncio.wait({task})
            if task.cancelled() or task.exception() is None:       # else __aenter__ cleaned up itself
                await link.__aexit__(None, None, None)
            raise
        task.result()
        try:
            yield link
        finally:
            await link.__aexit__(None, None, None)

    emit({'ok': True, 'cmd': 'log', 'event': 'started', 'file': os.path.abspath(out_path), 'format': fmt,
          'duration_s': duration, 'every_s': every, 'snapshot_every_s': snapshot_every})
    try:
        while not finished():
            try:
                async with connection() as link:
                    model = await link.require_meter()
                    meter_info = {'model': model, 'adapter': link.client.address}
                    attempts, last_error = 0, None
                    if t_connected is None:
                        w = _Writer(out_path, fmt)
                        t_connected = time.time()
                        if duration:
                            deadline = t_connected + duration
                        emit({'ok': True, 'cmd': 'log', 'event': 'connected',
                              'connect_s': round(t_connected - t_start, 2), **meter_info})
                    if gaps and gaps[-1].get('to') is None:
                        gaps[-1]['to'] = time.time()
                        w.event({'t': time.time(), 'type': 'event', 'event': 'reconnected'})
                        emit({'ok': True, 'cmd': 'log', 'event': 'reconnected', 'gap_s': gaps[-1]['to'] - gaps[-1]['from']})
                    q: asyncio.Queue = asyncio.Queue()
                    await link.client.start_notify(READING_CHR, lambda _h, d: q.put_nowait((time.time(), bytes(d))))
                    snap_task = None
                    # The snapshot task ends on this flag, not on cancellation alone: on Python < 3.12
                    # asyncio.wait_for (used by every adapter command) can swallow a cancel that arrives just as
                    # its result does, and a cancelled-but-still-looping task would hang the log at its end.
                    snap_stop = asyncio.Event()
                    if snapshot_every:
                        async def snapshots():
                            nonlocal n_snapshots
                            nxt = time.time() + snapshot_every      # fixed ticks: the query time does not add up
                            while not snap_stop.is_set():
                                try:
                                    await asyncio.wait_for(snap_stop.wait(), timeout=max(0.0, nxt - time.time()))
                                    break                           # stop requested
                                except asyncio.TimeoutError:
                                    pass
                                nxt = max(nxt + snapshot_every, time.time())
                                t = time.time()
                                try:
                                    ack, payload = await link.meter.raw('QDDB')
                                except Open289Error as e:
                                    if not snap_stop.is_set():
                                        w.snapshot({'t': t, 'ack': 'ERROR', 'error': e.to_dict()})
                                    continue
                                if snap_stop.is_set():
                                    break
                                obj = {'t': t, 'ack': ack, 'hex': payload.hex()}
                                if ack == 'OK' and payload.startswith(b'#0'):
                                    try:
                                        obj['display'] = header_dict(parse_meas_header(payload[2:], 0)[0])
                                    except (ValueError, Exception):  # noqa: BLE001
                                        pass
                                w.snapshot(obj)
                                n_snapshots += 1
                        snap_task = asyncio.create_task(snapshots())
                    try:
                        silent_since = time.time()
                        while not finished():
                            wait = 1.0
                            if every and pending and next_write:
                                wait = min(1.0, max(0.01, next_write - time.time()))     # wake up at the tick
                            try:
                                t, data = await asyncio.wait_for(q.get(), timeout=wait)
                            except asyncio.TimeoutError:
                                if link.lost.is_set() or not link.client.is_connected:
                                    raise Open289Error('LINK_LOST', 'BLE link lost')
                                if time.time() - silent_since > live_timeout:
                                    raise Open289Error('LINK_LOST', f'no live reading for {live_timeout:g} s')
                                t = None
                            if t is not None:
                                silent_since = t
                                if len(data) < 8:
                                    continue
                                n_packets += 1
                                rec = live_dict(t, data)
                                last_rec = rec
                                if not every:
                                    write(rec, data.hex())
                                else:
                                    pending = (rec, data.hex())
                            now = time.time()
                            if every and pending and (next_write is None or now >= next_write):
                                write(*pending)
                                pending = None
                                # fixed grid: lateness does not add up; ticks missed in a gap are skipped
                                next_write = now + every if next_write is None else \
                                    next_write + every * (math.floor((now - next_write) / every) + 1)
                            status('logging')
                    finally:
                        if snap_task:
                            snap_stop.set()                         # ends the loop after its current query
                            done, _ = await asyncio.wait({snap_task}, timeout=15.0)
                            if not done:
                                snap_task.cancel()
                                await asyncio.wait({snap_task}, timeout=5.0)
                            if snap_task.done() and not snap_task.cancelled():
                                snap_task.exception()               # retrieved: no 'never retrieved' warning
                        try:
                            await link.client.stop_notify(READING_CHR)
                        except Exception:  # noqa: BLE001
                            pass
            except _StopWaiting:
                break
            except Open289Error as e:
                if e.code not in ('LINK_LOST', 'NOT_FOUND', 'BLE_ERROR', 'TIMEOUT', 'DETACHED'):
                    raise
                attempts += 1
                last_error = f'{e.code}: {e.message}'
                if t_connected is None:     # never connected: report the error unless --wait-for still runs
                    if time.time() - t_start >= wait_for:
                        raise
                    await retry_pause('connecting')
                    continue
                if pending:                 # the last reading before the gap, not a stale row after it
                    write(*pending)
                    pending = None
                if not reconnect_for:
                    stopped_by = 'link_lost'
                    break
                if not gaps or gaps[-1].get('to') is not None:
                    attempts = 0            # this error is the loss itself, not a failed retry
                    gaps.append({'from': time.time(), 'to': None, 'reason': e.message})
                    w.event({'t': time.time(), 'type': 'event', 'event': 'link_lost', 'reason': e.message})
                    emit({'ok': True, 'cmd': 'log', 'event': 'link_lost', 'reason': e.message,
                          'retry_for_s': reconnect_for})
                else:
                    gaps[-1].update(attempts=attempts, last_error=last_error)
                if time.time() - gaps[-1]['from'] > reconnect_for:
                    stopped_by = 'link_lost'
                    break
                await retry_pause('reconnecting')
    except (KeyboardInterrupt, asyncio.CancelledError):
        stopped_by = 'interrupted'
    finally:
        if pending:
            write(*pending)
        if w:
            w.close()
        clear_stop_request()
    t_end = time.time()
    summary = {'ok': True, 'cmd': 'log', 'event': 'done', 'file': os.path.abspath(out_path), 'format': fmt,
               'records': n_written, 'packets': n_packets, 'snapshots': n_snapshots,
               'started': t_start, 'ended': t_end, 'duration_s': round(t_end - t_start, 3),
               'connect_s': None if t_connected is None else round(t_connected - t_start, 2),
               'logging_s': None if t_connected is None else round(t_end - t_connected, 3),
               'stopped_by': stopped_by, 'gaps': gaps, 'stats': stats.public(), **({'meter': meter_info} if meter_info else {})}
    if w and w.side_path:
        summary['display_file'] = os.path.abspath(w.side_path)
    if not n_written and stopped_by == 'link_lost':
        raise Open289Error('LINK_LOST', 'no readings were logged: the link was lost and did not come back',
                           'check that the meter is on and the adapter is awake, then retry')
    return summary
