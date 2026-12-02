#!/usr/bin/env python3
"""
BACnet poller for Telegraf (inputs.exec, data_format = "influx").

Reads the presentValue of the selected objects from one BACnet device and
prints ONE line of InfluxDB line protocol:

    <measurement>,device_id=<id> <field>=<value>,<field>=<value>

Usage (generated automatically by app.py):
    bacnet_poll.py --name AHU1 --address 192.168.1.5:47808 --device-id 5 \
        --local-ip 192.168.1.9/24 --points AI:1=Room_Temp,BV:4=Fan_Status
"""
import argparse
import asyncio
import os
import socket
import sys

import time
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
        points.append((TYPES[short], int(inst), name))
    return points


def to_number(v):
    """Influx field values must keep one type per field -> always float."""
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


def free_udp_port(ip):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind((ip or '0.0.0.0', 0))
        return s.getsockname()[1]
    finally:
        s.close()


async def run(a):
    note('importing BAC0')
    import BAC0
    BAC0.log_level('error')
    note('BAC0 imported')
    points = parse_points(a.points)

    ip_only = (a.local_ip or '').split('/')[0]
    # own UDP port so we never clash with the web UI's BAC0 (47808) or other pollers
    port = a.local_port or free_udp_port(ip_only)
    kwargs = {'port': port}
    if a.local_ip:
        kwargs['ip'] = a.local_ip
    note(f'starting BACnet stack {kwargs}')
    bacnet = BAC0.lite(**kwargs)
    await asyncio.sleep(1.0)
    note('stack started, reading points')

    sem = asyncio.Semaphore(8)
    values = {}

    async def read_one(obj_type, inst, name):
        async with sem:
            try:
                raw = await asyncio.wait_for(
                    bacnet.read(f'{a.address} {obj_type} {inst} presentValue', timeout=5), timeout=8)
                num = to_number(raw)
                if num is None:
                    note(f'{name}: non-numeric value {raw!r}')
                else:
                    values[name] = num
                    note(f'{name}: ok {num}')
            except asyncio.TimeoutError:
                note(f'{name}: no answer from {a.address} within 8s')
            except Exception as e:
                note(f'{name}: read failed: {type(e).__name__}: {e}')

    try:
        await asyncio.gather(*[read_one(t, i, n) for t, i, n in points])
    finally:
        try:
            r = bacnet.disconnect()
            if asyncio.iscoroutine(r):
                await r
        except Exception:
            pass

    if not values:
        print('no BACnet values could be read', file=sys.stderr)
        return 1
    if len(values) < len(points):
        print(f'warning: only {len(values)} of {len(points)} points could be read', file=sys.stderr)
    measurement = a.name.replace(',', '\\,').replace(' ', '\\ ')
    fields = ','.join(f'{k}={v}' for k, v in values.items())
    print(f'{measurement},device_id={a.device_id} {fields}')
    return 0


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--name', required=True)
    p.add_argument('--address', required=True)
    p.add_argument('--device-id', required=True, type=int)
    p.add_argument('--local-ip', default='')
    p.add_argument('--local-port', type=int, default=0)
    p.add_argument('--points', required=True)
    p.add_argument('--max-seconds', type=int, default=20)
    p.add_argument('--debug', action='store_true')
    a = p.parse_args()
    try:
        # hard overall limit, well under Telegraf's exec timeout
        code = asyncio.run(asyncio.wait_for(run(a), timeout=a.max_seconds))
    except asyncio.TimeoutError:
        print(f'timed out after {a.max_seconds}s (device unreachable or wrong address/port?)', file=sys.stderr)
        code = 2
    except Exception as e:
        print(f'poller error: {e}', file=sys.stderr)
        code = 1
    if code != 0 or a.debug:
        print(' | '.join(_LOG), file=sys.stderr)
    # BAC0 can leave non-daemon threads running; exit now so Telegraf is never left waiting
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


if __name__ == '__main__':
    main()
