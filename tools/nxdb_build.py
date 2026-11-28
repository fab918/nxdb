#!/usr/bin/env python3
"""Compiles the NXDB source tree into what NXEmu downloads.

    nxdb_build.py build [--revision N] [--out dist]   games/ -> dist/nxdb.bin.zst, manifest.json, payloads/
    nxdb_build.py dump dist/nxdb.bin.zst [TITLEID]    reads the file back, as the emulator would

Contributors write only mod.json and the mod's files, or a shader entry (shaders/<version>.json). Everything else
(build ids, versions, parameters, kind, sizes, hashes) is derived here. Python 3.14+ (compression.zstd).
"""
import argparse
import hashlib
import io
import json
import os
import re
import struct
import sys
import zipfile
from compression import zstd
from pathlib import Path

MAGIC = b'NXDB'
ABI = 1
HEADER = struct.Struct('<4sHHIIIIII')  # magic, abi, reserved, revision, games, strings off/size, records off/size
INDEX = struct.Struct('<QII')          # title id, record offset, record size (sorted by title id)
KINDS = {'patch': 0, 'cheat': 1, 'mod': 2}
NXPATCH_FORMAT = 1                     # the newest .nxpatch format this tool reads
TITLE_DIR = re.compile(r'^([0-9A-F]{16}) (.+)$')
HEX = re.compile(r'^[0-9a-fA-F]+$')
BAD_NAME = re.compile(r'[<>:"/\\|?*]|[ .]$')


class Error(Exception):
    pass


def check(ok, message):
    if not ok:
        raise Error(message)


def sha256(data):
    return hashlib.sha256(data).digest()


def build_id(text):
    check(HEX.match(text) and len(text) <= 64, f'bad build id {text!r}')
    return bytes.fromhex(text.ljust(64, '0')[:64])


# --- Sources ---------------------------------------------------------------------------------------------------------

def read_nxpatch(path):
    """Build id, version and parameters of an .nxpatch, as patch_sets.h reads them."""
    build, version, params, bound, named = None, '', [], set(), set()
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.split('#', 1)[0].strip()
        parts = line.split()
        if not parts:
            continue
        if parts[0] == '@nxpatch':
            check(len(parts) == 2 and parts[1].isdigit() and int(parts[1]) <= NXPATCH_FORMAT, f'{path}: unsupported {line}')
        elif parts[0].startswith('@nsobid-'):
            build = parts[0][len('@nsobid-'):]
        elif parts[0] == '@version' and len(parts) >= 2:
            version = parts[1]
        elif parts[0] == 'param':
            check(len(parts) >= 4 and parts[2] in parts[3:], f'{path}: bad {line}')
            params.append({'name': parts[1], 'default': parts[2], 'values': parts[3:]})
        elif parts[0] == 'bind':
            bound.add(parts[1])
        elif parts[0] == 'set':
            named.update(c.split('=', 1)[0] for c in parts[4:] if '=' in c)
    check(build is not None, f'{path}: no @nsobid- line')
    for param in params:
        # As the emulator decides it: a parameter no set names changes the running game
        param['live'] = param['name'] not in named
        check(param['name'] in bound or param['name'] in named, f'{path}: parameter {param["name"]} is used by nothing')
    return build, version, params


def stored_zip(root):
    """The mod folder as a zip with fixed dates and order: the same files give the same bytes, so the same hash."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_STORED) as z:
        for path in sorted(p for p in root.rglob('*') if p.is_file()):
            info = zipfile.ZipInfo(path.relative_to(root.parent).as_posix(), date_time=(1980, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            z.writestr(info, path.read_bytes())
    return out.getvalue()


def read_mod(folder):
    check(not BAD_NAME.search(folder.name), f'{folder}: name not valid on Windows')
    meta = json.loads((folder / 'mod.json').read_text(encoding='utf-8'))
    check(meta.get('name') == folder.name, f'{folder}: mod.json name differs from the folder')
    check(meta.get('license') or meta.get('permission'), f'{folder}: needs a license or a permission')
    builds, params, kinds = [], None, set()
    for path in sorted(folder.rglob('*')):
        if not path.is_file():
            continue
        rel = path.relative_to(folder).parts
        if rel[0] == 'exefs' and path.suffix == '.nxpatch':
            build, version, file_params = read_nxpatch(path)
            builds.append((build, version))
            kinds.add('patch')
            # Every version's file must offer the same choices: the add-ons list shows one control
            check(params is None or file_params == params, f'{path}: parameters differ from the other versions')
            params = file_params
        elif rel[0] == 'exefs' and path.suffix in ('.pchtxt', '.ips'):
            kinds.add('patch')
            if path.suffix == '.ips':
                builds.append((path.stem, ''))
        elif rel[0] == 'cheats' and path.suffix == '.txt':
            builds.append((path.stem, ''))
            kinds.add('cheat')
        elif rel[0] == 'romfs':
            kinds.add('mod')
    check(kinds, f'{folder}: no patch, cheat or file')
    # mod.json "parameters": the add-ons list's names for them (a label, a string or strings by language code, and a
    # unit). They travel in the payload: NXEmu reads them from mod.json.
    labels = meta.get('parameters', {})
    names = {p['name'] for p in params or []}
    check(isinstance(labels, dict), f'{folder}: mod.json parameters must be an object')
    for name, entry in labels.items():
        check(name in names, f'{folder}: mod.json parameters names {name}, which no .nxpatch declares')
        check(isinstance(entry, dict), f'{folder}: parameter {name} must be an object')
        label = entry.get('label', '')
        check(isinstance(label, str) or (isinstance(label, dict) and all(isinstance(v, str) for v in label.values())),
              f'{folder}: parameter {name}: label must be a string or strings by language code')
        check(isinstance(entry.get('unit', ''), str), f'{folder}: parameter {name}: unit must be a string')
    payload = stored_zip(folder)
    return {
        'name': meta['name'], 'description': meta.get('description', ''), 'license': meta.get('license') or '',
        'kind': 'mod' if 'mod' in kinds else 'patch' if 'patch' in kinds else 'cheat',
        'enabled_by_default': bool(meta.get('enabled_by_default', True)),
        'builds': builds, 'params': params or [], 'payload': payload,
    }


def read_shader(path):
    entry = json.loads(path.read_text(encoding='utf-8'))
    check(len(entry.get('context', '')) == 64 and HEX.match(entry['context']), f'{path}: context must be 64 hex digits')
    for key in ('nxshader', 'recipes'):
        if key in entry or key == 'nxshader':
            f = entry[key]
            check(f['url'].startswith('https://'), f'{path}: {key} url must be https')
            check(len(f['sha256']) == 64 and HEX.match(f['sha256']) and int(f['size']) > 0, f'{path}: {key} hash or size')
    return entry


def read_games(root):
    games = []
    for folder in sorted((root / 'games').iterdir()):
        m = TITLE_DIR.match(folder.name)
        check(m, f'{folder.name}: expected "<TITLEID> <Name>"')
        meta = json.loads((folder / 'game.json').read_text(encoding='utf-8')) if (folder / 'game.json').exists() else {}
        mods = [read_mod(p) for p in sorted((folder / 'mods').iterdir())] if (folder / 'mods').is_dir() else []
        shaders = [read_shader(p) for p in sorted((folder / 'shaders').glob('*.json'))] if (folder / 'shaders').is_dir() else []
        games.append({'title': int(m.group(1), 16), 'name': meta.get('name', m.group(2)), 'mods': mods, 'shaders': shaders})
    return games


# --- Binary ----------------------------------------------------------------------------------------------------------

class Strings:
    def __init__(self):
        self.blob, self.at = bytearray(), {}

    def ref(self, text):
        if text not in self.at:
            data = text.encode('utf-8')
            check(len(data) < 65536, 'string too long')
            self.at[text] = len(self.blob)
            self.blob += struct.pack('<H', len(data)) + data
        return struct.pack('<I', self.at[text])


def encode(games, revision):
    strings, records, index = Strings(), bytearray(), []
    s = strings.ref
    for game in sorted(games, key=lambda g: g['title']):
        r = bytearray(s(game['name']) + struct.pack('<BB', len(game['mods']), len(game['shaders'])))
        for mod in game['mods']:
            r += s(mod['name']) + struct.pack('<BB', KINDS[mod['kind']], int(mod['enabled_by_default']))
            r += sha256(mod['payload']) + struct.pack('<I', len(mod['payload'])) + s(mod['description']) + s(mod['license'])
            r += struct.pack('<B', len(mod['builds']))
            for build, version in mod['builds']:
                r += build_id(build) + s(version)
            r += struct.pack('<B', len(mod['params']))
            for p in mod['params']:
                r += s(p['name']) + s(p['default']) + struct.pack('<BB', int(p['live']), len(p['values']))
                for v in p['values']:
                    r += s(v)
        for sh in game['shaders']:
            r += s(sh['version']) + bytes.fromhex(sh['context'])
            for key in ('nxshader', 'recipes'):
                f = sh.get(key, {'url': '', 'sha256': '0' * 64, 'size': 0})
                r += s(f['url']) + bytes.fromhex(f['sha256']) + struct.pack('<I', int(f['size']))
        index.append((game['title'], len(records), len(r)))
        records += r
    index_bytes = b''.join(INDEX.pack(*e) for e in index)
    strings_off = HEADER.size + len(index_bytes)
    records_off = strings_off + len(strings.blob)
    header = HEADER.pack(MAGIC, ABI, 0, revision, len(index), strings_off, len(strings.blob), records_off, len(records))
    return header + index_bytes + bytes(strings.blob) + bytes(records)


class Reader:
    """What the emulator does: one read, a binary search on the title id, then that game's record only."""

    def __init__(self, data):
        self.d = data
        magic, abi, _, self.revision, self.count, self.so, self.ss, self.ro, self.rs = HEADER.unpack_from(data)
        check(magic == MAGIC and abi == ABI, 'not an NXDB file of this ABI')
        check(self.ro + self.rs == len(data), 'truncated')

    def string(self, ref):
        (n,) = struct.unpack_from('<H', self.d, self.so + ref)
        return self.d[self.so + ref + 2:self.so + ref + 2 + n].decode('utf-8')

    def find(self, title):
        lo, hi = 0, self.count
        while lo < hi:
            mid = (lo + hi) // 2
            t, off, size = INDEX.unpack_from(self.d, HEADER.size + mid * INDEX.size)
            if t == title:
                return self.record(self.ro + off)
            lo, hi = (mid + 1, hi) if t < title else (lo, mid)
        return None

    def titles(self):
        return [INDEX.unpack_from(self.d, HEADER.size + i * INDEX.size)[0] for i in range(self.count)]

    def record(self, at):
        d = self.d
        pos = [at]

        def take(fmt):
            v = struct.unpack_from(fmt, d, pos[0])
            pos[0] += struct.calcsize(fmt)
            return v if len(v) > 1 else v[0]

        def text():
            return self.string(take('<I'))

        def raw(n):
            v = d[pos[0]:pos[0] + n]
            pos[0] += n
            return v

        game = {'name': text(), 'mods': [], 'shaders': []}
        mods, shaders = take('<BB')
        for _ in range(mods):
            mod = {'name': text()}
            kind, flags = take('<BB')
            mod.update(kind=[k for k, v in KINDS.items() if v == kind][0], enabled_by_default=bool(flags & 1))
            mod['payload'] = raw(32).hex()
            mod['payload_size'] = take('<I')
            mod['description'], mod['license'] = text(), text()
            mod['builds'] = [(raw(32).hex().upper(), text()) for _ in range(take('<B'))]  # zero-padded to 32 bytes
            mod['params'] = []
            for _ in range(take('<B')):
                name, default = text(), text()
                live, count = take('<BB')
                mod['params'].append({'name': name, 'default': default, 'live': bool(live), 'values': [text() for _ in range(count)]})
            game['mods'].append(mod)
        for _ in range(shaders):
            sh = {'version': text(), 'context': raw(32).hex()}
            for key in ('nxshader', 'recipes'):
                sh[key] = {'url': text(), 'sha256': raw(32).hex(), 'size': take('<I')}
            game['shaders'].append(sh)
        return game


# --- Commands --------------------------------------------------------------------------------------------------------

def build(args):
    root = Path(__file__).resolve().parent.parent
    games = read_games(root)
    out = Path(args.out)
    (out / 'payloads').mkdir(parents=True, exist_ok=True)
    core = encode(games, args.revision)
    Reader(core)  # the file reads back
    packed = zstd.compress(core, level=19)
    (out / 'nxdb.bin.zst').write_bytes(packed)
    payloads = 0
    for game in games:
        for mod in game['mods']:
            name = out / 'payloads' / f'{sha256(mod["payload"]).hex()}.zip'
            if not name.exists():
                name.write_bytes(mod['payload'])
                payloads += 1
    manifest = {
        'nxdb': ABI, 'revision': args.revision,
        'core': {'file': 'nxdb.bin.zst', 'sha256': sha256(packed).hex(), 'size': len(packed), 'raw_size': len(core)},
        'payloads': 'payloads/{sha256}.zip',
    }
    (out / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    print(f'{len(games)} games, {sum(len(g["mods"]) for g in games)} mods, {sum(len(g["shaders"]) for g in games)} shader packs; '
          f'core {len(core)} bytes, {len(packed)} compressed; {payloads} payloads')


def dump(args):
    reader = Reader(zstd.decompress(Path(args.file).read_bytes()))
    titles = [int(args.title, 16)] if args.title else reader.titles()
    print(f'revision {reader.revision}, {reader.count} games')
    for title in titles:
        print(f'{title:016X}', json.dumps(reader.find(title), indent=2, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest='command', required=True)
    b = sub.add_parser('build')
    b.add_argument('--revision', type=int, default=int(os.environ.get('NXDB_REVISION', '0')))
    b.add_argument('--out', default='dist')
    b.set_defaults(run=build)
    d = sub.add_parser('dump')
    d.add_argument('file')
    d.add_argument('title', nargs='?')
    d.set_defaults(run=dump)
    args = parser.parse_args()
    try:
        args.run(args)
    except Error as e:
        sys.exit(f'error: {e}')


if __name__ == '__main__':
    main()
