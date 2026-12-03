#!/usr/bin/env python3
"""
BACnet poller for Telegraf (inputs.exec, data_format = "influx").

Prints ONE line of InfluxDB line protocol with the present value of the
selected objects:

    <measurement>,device_id=<id> <field>=<value>,<field>=<value>

Default mode: asks the Device UI (app.py, http://127.0.0.1:2999) to read the
values, so the UI's already-running BACnet stack is reused (no second stack,
no UDP port clash, no start-up delay).

--direct mode: starts its own BAC0 stack (needs --local-ip; --local-port is
then this poller's own UDP port, default = a free random port).

Only the final data line goes to stdout; everything else goes to stderr.
"""
import argparse
import asyncio
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request

# keep stdout clean for Telegraf: library chatter (BAC0 prints to stdout) goes to stderr
_REAL_STDOUT = sys.stdout
sys.stdout = sys.stderr

_T0 = time.time()
_LOG = []


def note(msg):
    _LOG.append(f'[{time.time() - _T0:5.1f}s] {msg}')


TYPES = {
    'AI': 'analogInput', 'AO': 'analogOutput', 'AV': 'analogValue',
    'BI': 'binaryInput', 'BO': 'binaryOutput', 'BV': 'binaryValue',
    'MSI': 'multiStateInput', 'MSO': 'multiStateOutput', 'MSV': 'multiStateValue',
}


def parse_points(text):
    points = []
    for item in text.split(','):
        item = item.strip()
        if not item:
            continue
        ref, _, name = item.partition('=')
        short, _, inst = ref.partition(':')
        if short not in TYPES or not inst.isdigit() or not name:
            raise ValueError(f'bad point definition: {item!r}')
        points.append((short, int(inst), name))
    return points


def to_number(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        f = float(v)
        return f if f == f and f not in (float('inf'), float('-inf')) else None
    s = str(v).strip().lower()
    if s in ('active', 'true', 'on'):
        return 1.0
    if s in ('inactive', 'false', 'off'):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return None


# ───────────────────────── default: ask the Device UI ─────────────────────────
def read_via_ui(a, points):
    body = json.dumps({
        'address': a.address,
        'local_ip': a.local_ip,
        'port': a.local_port or 47808,
        'points': [{'short': s, 'instance': i, 'name': n} for s, i, n in points],
    }).encode()
    url = a.api.rstrip('/') + '/api/bacnet/read_values'
    note(f'POST {url}')
    req = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=max(5, a.max_seconds - 2)) as r:
            data = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors='replace')[:300]
        raise RuntimeError(f'Device UI returned HTTP {e.code}: {detail}')
    except urllib.error.URLError as e:
        raise RuntimeError(f'cannot reach Device UI at {a.api} ({e.reason}). Is the app running?')
    note(f"read method: {data.get('method', 'unknown')}")
    for name, err in (data.get('errors') or {}).items():
        note(f'{name}: {err}')
    return data.get('values') or {}


# ───────────────────────── optional: own BAC0 stack ─────────────────────────
def free_udp_port(ip):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind((ip or '0.0.0.0', 0))
        return s.getsockname()[1]
    finally:
        s.close()


async def read_direct(a, points):
    note('importing BAC0')
    import BAC0
    BAC0.log_level('error')
    ip_only = (a.local_ip or '').split('/')[0]
    kwargs = {'port': a.local_port or free_udp_port(ip_only)}
    if a.local_ip:
        kwargs['ip'] = a.local_ip
    note(f'starting BACnet stack {kwargs}')
    bacnet = BAC0.lite(**kwargs)
    await asyncio.sleep(1.0)
    note('stack started, reading points')
    sem = asyncio.Semaphore(8)
    values = {}

    async def one(short, inst, name):
        async with sem:
            try:
                raw = await asyncio.wait_for(
                    bacnet.read(f'{a.address} {TYPES[short]} {inst} presentValue', timeout=5), timeout=8)
                num = to_number(raw)
                if num is None:
                    note(f'{name}: non-numeric value {raw!r}')
                else:
                    values[name] = num
            except asyncio.TimeoutError:
                note(f'{name}: no answer within 8s')
            except Exception as e:
                note(f'{name}: read failed: {type(e).__name__}: {e}')

    try:
        await asyncio.gather(*[one(*p) for p in points])
    finally:
        try:
            r = bacnet.disconnect()
            if asyncio.iscoroutine(r):
                await r
        except Exception:
            pass
    return values


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--name', required=True)
    p.add_argument('--address', required=True)
    p.add_argument('--device-id', required=True, type=int)
    p.add_argument('--local-ip', default='')
    p.add_argument('--local-port', type=int, default=0)
    p.add_argument('--points', required=True)
    p.add_argument('--max-seconds', type=int, default=20)
    p.add_argument('--api', default=os.environ.get('NEU_UI_URL', 'http://127.0.0.1:2999'))
    p.add_argument('--direct', action='store_true', help='use an own BAC0 stack instead of the Device UI')
    p.add_argument('--debug', action='store_true')
    a = p.parse_args()

    code = 0
    values = {}
    try:
        points = parse_points(a.points)
        if a.direct:
            values = asyncio.run(asyncio.wait_for(read_direct(a, points), timeout=a.max_seconds))
        else:
            values = read_via_ui(a, points)
        if not values:
            print('no BACnet values could be read', file=sys.stderr)
            code = 1
        elif len(values) < len(points):
            print(f'warning: only {len(values)} of {len(points)} points could be read', file=sys.stderr)
    except asyncio.TimeoutError:
        print(f'timed out after {a.max_seconds}s (device unreachable or wrong address/port?)', file=sys.stderr)
        code = 2
    except Exception as e:
        print(f'poller error: {e}', file=sys.stderr)
        code = 1

    if values:
        measurement = a.name.replace(',', '\\,').replace(' ', '\\ ')
        fields = ','.join(f'{k}={v}' for k, v in values.items())
        _REAL_STDOUT.write(f'{measurement},device_id={a.device_id} {fields}\n')
        _REAL_STDOUT.flush()
    if code != 0 or a.debug:
        print(' | '.join(_LOG), file=sys.stderr)
    sys.stderr.flush()
    os._exit(code)   # BAC0 may leave non-daemon threads; never keep Telegraf waiting


if __name__ == '__main__':
    main()
