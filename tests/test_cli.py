"""End-to-end CLI tests against the virtual IR3000 FC + Fluke 289 (conftest selects the simulator)."""
import asyncio
import csv
import json
import threading
import time

import pytest

from open289 import cli, logger, sim
from open289.errors import Open289Error
from open289.lock import AdapterLock


def run(capsys, *argv):
    """Run the CLI in-process; return (exit code, list of JSON objects printed on stdout)."""
    code = cli.main(list(argv))
    out = capsys.readouterr().out
    return code, [json.loads(line) for line in out.splitlines() if line.strip()]


def one(capsys, *argv):
    code, objs = run(capsys, *argv)
    assert len(objs) == 1, objs
    return code, objs[0]


def sim_set(**kw):
    st = sim.load_state()
    st.update(kw)
    sim.save_state(st)


def test_info(capsys):
    code, o = one(capsys, 'info')
    assert code == 0 and o['ok'] and o['cmd'] == 'info'
    assert o['adapter']['msp_fw'] == '01.00.15'
    assert o['meter']['attached'] and o['meter']['model'] == 'FLUKE 289'
    assert o['saved'] == {'recordings': 1, 'minmax': 0, 'peak': 1, 'measurements': 2}


def test_info_and_memory_while_the_meter_records(capsys):
    sim_set(modes=['RECORD'])
    code, o = one(capsys, 'info')
    assert code == 0 and o['ok'] and o['meter']['model'] == 'FLUKE 289' and o['meter']['battery']
    assert o['saved'] is None and o['recording'] is True
    assert o['saved_error']['code'] == 'METER_BUSY' and 'Do NOT press F4' in o['saved_error']['hint']
    assert cli.main(['--text', 'info']) == 0 and 'recording' in capsys.readouterr().out
    code, o = one(capsys, 'memory')
    assert code == 5 and 'Do NOT press F4' in o['error']['hint']
    code, o = one(capsys, 'recording', '0')
    assert code == 5 and 'do NOT press F4' in o['error']['hint']
    code, o = one(capsys, 'read')
    assert code == 0 and o['modes'] == ['RECORD']


def test_info_on_a_blocking_page_is_still_busy(capsys):
    run(capsys, 'press', 'MINMAX', 'MINMAX', '--settle', '0')
    code, o = one(capsys, 'info')
    assert code == 5 and o['error']['code'] == 'METER_BUSY' and 'RECORD' in o['error']['hint']


def test_read(capsys):
    code, o = one(capsys, 'read')
    assert code == 0 and o['function'] == 'V_DC'
    assert {r['id'] for r in o['readings']} >= {'LIVE', 'PRIMARY'}
    assert o['primary']['unit'] == 'VDC' and 4.9 < o['primary']['value'] < 5.2


def test_read_every(capsys):
    code, objs = run(capsys, 'read', '--every', '0.1s', '-n', '3')
    assert code == 0
    assert [o.get('event') for o in objs] == [None, None, None, 'done']
    assert objs[-1]['snapshots'] == 3 and objs[-1]['stopped_by'] == 'count'


def test_live(capsys):
    code, objs = run(capsys, 'live', '-n', '10', '--raw')
    assert code == 0
    readings = [o for o in objs if o.get('type') == 'reading']
    assert len(readings) == 10
    assert all(r['unit'] == 'V DC' and r['function'] == 'VDC' and 4.9 < r['value'] < 5.2 for r in readings)
    assert all(len(bytes.fromhex(r['raw'])) == 16 for r in readings)
    assert objs[-1]['event'] == 'done' and objs[-1]['readings'] == 10


def test_log_csv(capsys, tmp_path):
    out = tmp_path / 'log.csv'
    code, objs = run(capsys, 'log', '--duration', '1.5s', '--out', str(out), '--status-every', '0.5s')
    assert code == 0
    assert objs[0]['event'] == 'started'
    assert any(o.get('event') == 'connected' and o['connect_s'] >= 0 for o in objs)
    done = objs[-1]
    assert done['event'] == 'done' and done['stopped_by'] == 'duration' and done['records'] > 5
    assert done['logging_s'] >= 1.5            # --duration counts from the first connection, not from the scan
    assert 4.9 < done['stats']['V DC']['mean'] < 5.2
    rows = list(csv.DictReader(open(out, encoding='utf-8')))
    assert len(rows) == done['records'] and rows[0]['unit'] == 'V DC'


def test_log_jsonl_snapshots_and_decimation(capsys, tmp_path):
    out = tmp_path / 'log.jsonl'
    code, objs = run(capsys, 'log', '--duration', '2s', '--out', str(out), '--every', '0.5s',
                     '--snapshot-every', '0.5s', '--status-every', '0')
    assert code == 0
    recs = [json.loads(line) for line in open(out, encoding='utf-8')]
    ble = [r for r in recs if r['type'] == 'ble']
    qddb = [r for r in recs if r['type'] == 'qddb']
    assert 2 <= len(ble) <= 6                  # one reading per 0.5 s, not every packet
    assert qddb and qddb[0]['ack'] == 'OK' and qddb[0]['display']['function'] == 'V_DC'


def test_log_every_is_a_fixed_grid(capsys, tmp_path):
    out = tmp_path / 'grid.jsonl'
    code, objs = run(capsys, 'log', '--duration', '6s', '--out', str(out), '--every', '0.2s', '--status-every', '0')
    t = [json.loads(x)['t'] for x in open(out, encoding='utf-8')]
    assert code == 0 and len(t) >= 26                         # re-timing from each row would lose ticks
    mean = (t[-2] - t[0]) / (len(t) - 2)
    assert 0.19 < mean < 0.215


class FlakyLink:
    """Link whose connection attempts fail while `down` says so."""
    real = logger.Link
    down = staticmethod(lambda n: False)
    n = 0

    def __new__(cls, *a, **k):
        link = cls.real(*a, **k)
        enter = link.__aenter__

        async def aenter():
            FlakyLink.n += 1
            if cls.down(FlakyLink.n):
                await asyncio.sleep(0.7)
                raise Open289Error('NOT_FOUND', 'no adapter')
            return await enter()
        link.__aenter__ = aenter
        return link


@pytest.fixture
def flaky(monkeypatch):
    monkeypatch.setattr(logger, 'Link', FlakyLink)
    monkeypatch.setattr(FlakyLink, 'n', 0)

    def set_down(f):
        monkeypatch.setattr(FlakyLink, 'down', staticmethod(f))
    return set_down


def test_log_not_found_leaves_files_alone(capsys, tmp_path, flaky):
    flaky(lambda n: True)
    new, old = tmp_path / 'new.csv', tmp_path / 'old.csv'
    old.write_text('keep me')
    for out in (new, old):
        code, objs = run(capsys, 'log', '--duration', '1s', '--out', str(out))
        assert code == 3 and objs[-1]['error']['code'] == 'NOT_FOUND'
    assert not new.exists() and old.read_text() == 'keep me'


def test_log_wait_for_first_connection(capsys, tmp_path, flaky):
    flaky(lambda n: n == 1)
    out = tmp_path / 'w.csv'
    code, objs = run(capsys, 'log', '--duration', '0.5s', '--out', str(out), '--wait-for', '1m', '--status-every', '0.2s')
    waiting = [o for o in objs if o.get('state') == 'connecting']
    assert code == 0 and objs[-1]['stopped_by'] == 'duration' and objs[-1]['records'] > 0
    assert waiting and waiting[-1]['attempts'] == 1 and 'NOT_FOUND' in waiting[-1]['last_error']
    assert objs[-1]['gaps'] == []


def test_log_stop_while_waiting(capsys, tmp_path, flaky):
    flaky(lambda n: True)
    t = threading.Timer(1.5, logger.request_stop)
    t.start()
    code, objs = run(capsys, 'log', '--out', str(tmp_path / 's.csv'), '--wait-for', 'forever')
    t.join()
    assert code == 0 and objs[-1]['stopped_by'] == 'stop' and objs[-1]['records'] == 0
    assert not (tmp_path / 's.csv').exists()


def test_log_reports_reconnect_attempts(capsys, tmp_path, flaky):
    flaky(lambda n: n == 2)
    drop = threading.Timer(1.0, lambda: sim_set(adapter_on=False))
    back = threading.Timer(2.5, lambda: sim_set(adapter_on=True))
    drop.start(), back.start()
    code, objs = run(capsys, 'log', '--duration', '12s', '--out', str(tmp_path / 'r.jsonl'), '--status-every', '0.3s')
    drop.join(), back.join()
    assert code == 0
    st = [o for o in objs if o.get('state') == 'reconnecting']
    assert st and st[-1]['attempts'] >= 1 and 'NOT_FOUND' in st[-1]['last_error']
    gap = objs[-1]['gaps'][0]
    assert gap['to'] and gap['attempts'] >= 1 and any(o.get('event') == 'reconnected' for o in objs)


def test_log_stop(capsys, tmp_path):
    out = tmp_path / 'stop.csv'
    result = {}

    def worker():
        result['code'] = cli.main(['log', '--out', str(out), '--status-every', '0'])

    t = threading.Thread(target=worker, daemon=True)     # daemon: a stuck log can never keep pytest alive
    t.start()
    # Send the stop only once the log is really running: a log clears a stale stop request when it starts, so a
    # stop sent before that (slow CI runner) would be erased and the log would run forever.
    deadline = time.time() + 30
    while time.time() < deadline:
        if out.exists() and len(out.read_text(encoding='utf-8').splitlines()) >= 3:
            break
        time.sleep(0.1)
    assert cli.main(['stop']) == 0
    t.join(timeout=20)
    if t.is_alive():
        cli.main(['stop'])
        t.join(timeout=10)
    assert not t.is_alive() and result['code'] == 0
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.strip()]
    done = [o for o in lines if o.get('event') == 'done']
    assert done and done[0]['stopped_by'] == 'stop'


def test_memory(capsys):
    code, o = one(capsys, 'memory')
    assert code == 0 and o['ok']
    names = {(i['kind'], i['name']) for i in o['items']}
    assert ('measurement', 'Save 1') in names and ('recording', 'Save 4') in names
    rec = next(i for i in o['items'] if i['kind'] == 'recording')
    assert rec['records'] == 72 and rec['interval_s'] == 1.0


def test_recording_download(capsys, tmp_path):
    out = tmp_path / 'rec.csv'
    code, objs = run(capsys, 'recording', '0', '--out', str(out))
    assert code == 0
    done = objs[-1]
    assert done['event'] == 'done' and done['records'] == 72
    rows = list(csv.DictReader(open(out, encoding='utf-8')))
    assert len(rows) == 72
    prim = [float(r['primary']) for r in rows if r['primary']]
    assert min(prim) < 1.1 and max(prim) > 1.9       # the 0.1 Hz square wave between ~0.99 V and ~1.99 V
    assert all(float(r['minimum']) <= float(r['average']) <= float(r['maximum']) for r in rows if r['average'])


def test_recording_out_of_range(capsys):
    code, o = one(capsys, 'recording', '9')
    assert code != 0 and not o['ok']


def test_press_hold(capsys):
    code, o = one(capsys, 'press', 'HOLD', '--settle', '0')
    assert code == 0 and 'HOLD' in o['presses'][0]['state']['modes']
    code, o = one(capsys, 'press', 'HOLD', '--settle', '0')
    assert 'HOLD' not in o['presses'][0]['state']['modes']


def test_press_minmax_save(capsys):
    code, o = one(capsys, 'press', 'MINMAX', '--settle', '0')
    assert 'MIN_MAX_AVG' in o['presses'][0]['state']['modes']
    code, o = one(capsys, 'press', 'MINMAX', 'F2', 'F2', 'F4', '--settle', '0')
    assert code == 0
    states = [p['state'] for p in o['presses']]
    assert isinstance(states[0], str) and 'result page' in states[0]
    assert isinstance(states[-1], dict)                  # F4 closed the result page
    code, o = one(capsys, 'info')
    assert o['saved']['minmax'] == 1


def test_press_reports_changes(capsys):
    code, o = one(capsys, 'press', 'HOLD', 'HOLD', 'RANGE', 'RANGE', '--settle', '0')
    assert code == 0
    ch = [p['changed'] for p in o['presses']]
    assert ch[0] == ['modes'] and ch[1] == ['modes'] and 'autorange' in ch[2] and ch[3] == ['range']
    assert not any('note' in p for p in o['presses']) and o['warnings'] == []
    code, o = one(capsys, 'press', 'MINMAX', 'MINMAX', 'F4', '--settle', '0')
    ch = [p['changed'] for p in o['presses']]
    assert 'modes' in ch[0] and ch[1:] == [['view'], ['view']]   # session started, result page and back


def test_press_soft_key_without_visible_change(capsys):
    """Menus are invisible over the protocol: a soft key that changes nothing gets a note and a warning."""
    code, o = one(capsys, 'press', 'F1', '--settle', '0')
    p = o['presses'][0]
    assert code == 0 and p['changed'] == [] and 'menu' in p['note']
    assert [w['code'] for w in o['warnings']] == ['MENU_STATE_UNKNOWN']
    code, o = one(capsys, 'press', 'UP', 'DOWN', 'LEFT', 'INFO', 'BACKLIGHT', '--settle', '0')
    notes = [p.get('note') for p in o['presses']]
    assert 'contrast' in notes[0] and 'contrast' in notes[1] and 'cursor' in notes[2] and 'help' in notes[3]
    assert notes[4] is None and o['warnings'] == []        # BACKLIGHT: nothing to report


def test_press_ignored_key(capsys):
    sim_set(function='DIODE_TEST', autorange=False, range_index=0)   # fixed range: RANGE does nothing
    code, o = one(capsys, 'press', 'RANGE', '--settle', '0')
    p = o['presses'][0]
    assert code == 0 and p['state']['function'] == 'DIODE_TEST' and p['changed'] == [] and 'no effect' in p['note']
    assert [w['code'] for w in o['warnings']] == ['KEY_IGNORED']
    code, o = one(capsys, 'press', 'RANGE', '--held', '--settle', '0')  # RANGE held in a fixed range: also ignored
    assert o['presses'][0]['changed'] == []


def test_press_range_held_in_autorange_is_not_flagged(capsys):
    code, o = one(capsys, 'press', 'RANGE', '--held', '--settle', '0')
    assert o['presses'][0]['changed'] == [] and 'note' not in o['presses'][0] and o['warnings'] == []


def test_press_text_output(capsys):
    code = cli.main(['--text', 'press', 'HOLD', 'F1', '--settle', '0'])
    out = capsys.readouterr().out
    assert code == 0 and 'changed: modes' in out and 'changed: nothing' in out and 'WARNING MENU_STATE_UNKNOWN' in out
    cli.main(['press', 'HOLD', '--settle', '0'])           # release HOLD
    capsys.readouterr()


ST = {'function': 'V_DC', 'secondary_function': 'NONE', 'autorange': True, 'range': 5.0, 'unit': 'VDC', 'modes': []}


def _p(key, before, after, held=False):
    ch = cli.press_changes(before, after)
    p = {'key': key, 'held': held, 'ack': 'OK', 'state': after, 'changed': ch}
    note = cli.press_note(key, held, before, ch, after)
    if note:
        p['note'] = note
    return p


def codes(presses):
    return [w['code'] for w in cli.press_warnings(presses)]


def test_press_autorange_drift_is_not_a_key_effect():
    drift = dict(ST, range=50.0)
    p = _p('F1', ST, drift)
    assert p['changed'] == [] and p['note'] == cli.PRESS_NOTES['soft'] and codes([p]) == ['MENU_STATE_UNKNOWN']
    man = dict(ST, autorange=False)
    assert cli.press_changes(man, dict(man, range=50.0)) == ['range']              # a manual RANGE step counts
    assert cli.press_changes(ST, dict(ST, autorange=False)) == ['autorange']       # RANGE: auto -> manual, same range


def test_press_minmax_restart_and_settings_are_changes():
    mm = dict(ST, modes=['MIN_MAX_AVG'], minmax_start='2026-11-22 19:25:57.000')
    assert cli.press_changes(mm, dict(mm, minmax_start='2026-11-22 19:26:30.000')) == ['minmax_start']
    dbm = dict(ST, function='V_AC', secondary_function='DBM',
               readings=[{'id': 'DB_REF', 'value': 600.0}, {'id': 'PRIMARY', 'value': -11.0}])
    up = dict(dbm, readings=[{'id': 'DB_REF', 'value': 1000.0}, {'id': 'PRIMARY', 'value': -13.2}])
    assert cli.press_changes(dbm, up) == ['db_ref']                                 # dBm Ref editor: UP applies at once


def test_press_autohold_and_explained_ignores():
    ah = dict(ST, function='MA_DC', modes=['AUTO_HOLD'])
    p = _p('HOLD', ah, dict(ah))
    assert p['note'] == cli.PRESS_NOTES['autohold'] and codes([p]) == []         # accepted: takes a new value
    rel = dict(ST, function='MA_DC', autorange=False, modes=['REL'])
    p = _p('RANGE', rel, dict(rel))
    assert codes([p]) == ['KEY_IGNORED']                                           # REL locks the range: no lead alert
    rec = dict(ST, function='A_DC', modes=['RECORD'])
    assert codes([_p('MINMAX', rec, dict(rec))]) == ['KEY_IGNORED']


def test_press_save_panel_and_cursor_keys_keep_menu_warning():
    held = dict(ST, modes=['HOLD'])
    p = _p('F2', ST, held)
    assert p['changed'] == ['modes'] and p['note'] == cli.PRESS_NOTES['save_panel']
    assert codes([p]) == ['MENU_STATE_UNKNOWN']
    seq = [_p('F1', ST, dict(ST)), _p('DOWN', ST, dict(ST)), _p('RIGHT', ST, dict(ST))]
    assert codes(seq) == ['MENU_STATE_UNKNOWN']                                    # cursor keys do not close a menu
    assert codes(seq + [_p('HOLD', ST, held)]) == []
    view = cli.BLOCKED_STATE                                                       # saved-item viewer
    assert _p('UP', view, view)['note'] == cli.PRESS_NOTES['updown']              # contrast changes, invisibly


def test_press_warnings_lead_alert():
    """The lead-alert page blocks keys in current functions and does not show in QDDB (verified on hardware)."""
    st = {'function': 'MA_DC', 'secondary_function': 'NONE', 'autorange': True, 'range': 50.0, 'unit': 'ADC',
          'modes': []}
    p = {'key': 'HOLD', 'held': False, 'ack': 'OK', 'state': st, 'changed': cli.press_changes(st, dict(st))}
    p['note'] = cli.press_note('HOLD', False, st, p['changed'])
    assert p['changed'] == [] and p['note']
    assert [w['code'] for w in cli.press_warnings([p])] == ['KEY_IGNORED', 'LEAD_ALERT_POSSIBLE']
    volt = dict(p, state=dict(st, function='DIODE_TEST'))
    assert [w['code'] for w in cli.press_warnings([volt])] == ['KEY_IGNORED']
    assert cli.press_changes('menu / result page open (measurement queries blocked)', st) == ['view']
    assert cli.press_changes(cli.BLOCKED_STATE, cli.BLOCKED_STATE) is None
    assert cli.press_changes({'code': 'UNAVAILABLE'}, st) is None


def test_meter_busy_on_result_page(capsys):
    run(capsys, 'press', 'MINMAX', 'MINMAX', '--settle', '0')
    code, o = one(capsys, 'read')
    assert code == 5 and o['error']['code'] == 'METER_BUSY'
    run(capsys, 'press', 'F4', '--settle', '0')
    code, o = one(capsys, 'read')
    assert code == 0


def test_press_onoff_guard(capsys):
    code, o = one(capsys, 'press', 'ONOFF')
    assert code == 7 and o['error']['code'] == 'UNSAFE_OPERATION'
    code, o = one(capsys, 'read')
    assert code == 0                                      # nothing was sent


def test_press_unknown_key(capsys):
    code, o = one(capsys, 'press', 'FOO')
    assert code == 2 and o['error']['code'] == 'INVALID_ARG'


def test_raw(capsys):
    code, o = one(capsys, 'raw', 'ID', 'QM', 'QDDB')
    assert code == 0
    r = {x['command']: x for x in o['results']}
    assert r['ID']['text'].startswith('FLUKE 289')
    assert 'binary_hex' in r['QDDB']


def test_raw_refuses_non_query(capsys):
    before = sim.load_state()
    code, o = one(capsys, 'raw', 'CSD ALL')
    assert code == 7 and o['results'][0]['error']['code'] == 'UNSAFE_OPERATION'
    assert sim.load_state() == before


def test_selftest(capsys):
    code, o = one(capsys, 'selftest')
    assert code == 0 and o['failed'] == 0 and o['passed'] >= 8


def test_scan(capsys):
    code, o = one(capsys, 'scan', '--seconds', '0.5')
    assert code == 0 and o['devices'] and o['devices'][0]['name'] == 'IR 3000 FC'


def test_busy(capsys):
    lock = AdapterLock().acquire()
    try:
        code, o = one(capsys, 'info')
    finally:
        lock.release()
    assert code == 4 and o['error']['code'] == 'BUSY'


def test_not_found(capsys):
    sim_set(adapter_on=False)
    code, o = one(capsys, 'info')
    assert code == 3 and o['error']['code'] == 'NOT_FOUND'


def test_detached(capsys):
    sim_set(meter_on=False)
    code, o = one(capsys, 'read')
    assert code == 5 and o['error']['code'] == 'DETACHED'


def test_real_ble_refused_in_tests(capsys, monkeypatch):
    monkeypatch.setenv('OPEN289_SIM', '0')
    code, o = one(capsys, 'info')
    assert code == 6 and o['error']['code'] == 'BLE_ERROR'


def test_text_mode(capsys):
    code = cli.main(['--text', 'info'])
    out = capsys.readouterr().out
    assert code == 0 and 'FLUKE 289' in out and not out.lstrip().startswith('{')


def test_no_forbidden_writes(capsys, tmp_path):
    """Every command path together must never write a firmware-update characteristic or a test opcode."""
    for argv in (['info'], ['read'], ['live', '-n', '3'], ['memory'], ['raw', 'ID', 'CSD ALL'],
                 ['press', 'HOLD', 'HOLD', '--settle', '0'], ['selftest'],
                 ['recording', '0', '--limit', '10', '--out', str(tmp_path / 'r.csv')],
                 ['log', '--duration', '0.5s', '--out', str(tmp_path / 'l.csv'), '--snapshot-every', '0.2s']):
        cli.main(argv)
    capsys.readouterr()
    audit = sim.read_audit()
    assert audit, 'the simulator recorded no writes'
    assert not [w for w in audit if w.get('forbidden')]
    allowed = {'b6982902-7562-11e2-b50d-00163e46f8fe', 'b6982918-7562-11e2-b50d-00163e46f8fe'}
    assert {w['uuid'].lower() for w in audit} <= allowed
