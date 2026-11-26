"""读取本地工程资料并检查交付文件之间的关联。"""
from pathlib import Path
import json

ROOT = Path(__file__).resolve().parent
FILES = ['procedure/segment-1.duct', 'procedure/segment-2.duct', 'devices.json', 'effects.json', 'turns.json']


def read(name):
    return json.loads((ROOT / name).read_text(encoding='utf-8'))


def lines(name):
    return [json.loads(line) for line in (ROOT / name).read_text(encoding='utf-8').splitlines() if line.strip()]


def inspect():
    devices = read('devices.json')
    events = read('turns.json')
    sent = next(r for r in events if r['event'] == 'write')
    replies = [r for r in events if r['event'] == 'confirm' and r['call'] == sent['call']]
    assert len({r['artifact'] for r in replies}) == 2
    assert devices['HX']['buffer'] > devices['LT']['buffer'] > devices['LK']['buffer']
    extra = (ROOT / 'procedure/segment-2.duct').read_text(encoding='utf-8')
    assert 'digital_pressure' in devices['LX']['operators'] and extra.count(' register ') > devices['LX']['buffer']
    assert next(r for r in events if r['event'] == 'move')['seq'] < replies[0]['seq']
    return f'{len(devices)} 种终端，{len(events)} 条观察和终端往来记录'


if __name__ == '__main__':
    print(inspect())
