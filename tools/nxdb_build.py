#!/usr/bin/env python3
"""Compiles the NXDB source tree into what NXEmu downloads.

    nxdb_build.py build [--revision N] [--out dist]   games/ -> dist/nxdb.bin.zst, manifest.json, payloads/, packs/
    nxdb_build.py dump dist/nxdb.bin.zst [TITLEID]    reads the file back, as the emulator would
    nxdb_build.py external [--write] [FILE...]       downloads external mods, checks them, derives their build ids

Contributors write only mod.json and the mod's files, a shader entry (shaders/<version>.json) or an external mod
entry (external/<name>.json). Everything else (build ids, versions, parameters, kind, sizes, hashes) is derived here.
Python 3.14+ (compression.zstd).
"""
import argparse
import hashlib
import io
import json
import os
import re
import struct
import sys
import tempfile
import urllib.request
import zipfile
from compression import zstd
from pathlib import Path

MAGIC = b'NXDB'
ABI = 1
HEADER = struct.Struct('<4sHHIIIIII')  # magic, abi, reserved, revision, games, strings off/size, records off/size
INDEX = struct.Struct('<QII')          # title id, record offset, record size (sorted by title id)
KINDS = {'patch': 0, 'cheat': 1, 'mod': 2, 'translation': 3}
# Mod flags: bit 0 on by default, bit 1 a fix (mod.json "category")
CATEGORIES = ('enhancement', 'fix')
FLAG_ON, FLAG_FIX = 1, 2
NXPATCH_FORMAT = 1                     # the newest .nxpatch format this tool reads
TITLE_DIR = re.compile(r'^([0-9A-F]{16}) (.+)$')
HEX = re.compile(r'^[0-9a-fA-F]+$')
BAD_NAME = re.compile(r'[<>:"/\\|?*]|[ .]$')
LANGUAGE = re.compile(r'^[a-z]{2}$')        # NXEmu's interface language codes (en, fr, ja...)
MAX_EXTERNAL = 2 << 30                     # bytes an external archive may have
MAX_EXTERNAL_FILES = 32                    # loose files an external mod may list
BAD_PATH = re.compile(r'[\\:*?"<>|]')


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

# What patch_sets.h reads: its features (@requires), and the lines of totk-pc-recomp's files it ignores or that leave a
# set out. Any other line makes the emulator ignore the whole file, so the build refuses it.
NXPATCH_FEATURES = {'frame_step', 'gpu_list_counts'}
NXPATCH_LINES = {'param', 'bind', 'set', 'site', 'spin', 'hook', 'stub', 'seed', 'entry', 'plugin', 'expect', 'orig', 'code'}


def read_nxpatch(path):
    """Build id, version and parameters of an .nxpatch, as patch_sets.h reads them."""
    build, version, params, bound, named = None, '', [], set(), set()
    body, requires, reads_page = False, set(), False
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
            version = ' '.join(parts[1:])
        elif parts[0] in ('@requires', '@keeps_shaders'):
            check(not body, f'{path}: {parts[0]} must come before the param, set and site lines')
            if parts[0] == '@requires':
                check(len(parts) >= 2 and set(parts[1:]) <= NXPATCH_FEATURES, f'{path}: {line}: features are {", ".join(sorted(NXPATCH_FEATURES))}')
                requires.update(parts[1:])
            else:
                check(len(parts) == 1, f'{path}: @keeps_shaders takes nothing')
        else:
            check(not parts[0].startswith('@') and parts[0] in NXPATCH_LINES, f'{path}: unknown line {parts[0]} (NXEmu would ignore the file)')
            body = True
            if parts[0] == 'param':
                check(len(parts) >= 4 and parts[2] in parts[3:], f'{path}: bad {line}')
                params.append({'name': parts[1], 'default': parts[2], 'values': parts[3:]})
            elif parts[0] == 'bind':
                bound.add(parts[1])
            elif parts[0] == 'set':
                named.update(c.split('=', 1)[0] for c in parts[4:] if '=' in c)
            elif parts[0] == 'site':
                reads_page |= any(w.startswith('@page:') for w in parts[5:])
    check(build is not None, f'{path}: no @nsobid- line')
    check(not reads_page or requires, f'{path}: reads the patch page: name what it reads with @requires')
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


EXEFS_MODULE = re.compile(r'^(main\.npdm|subsdk\d+|sdk|rtld|main)$')


def read_mod(folder):
    check(not BAD_NAME.search(folder.name), f'{folder}: name not valid on Windows')
    meta = json.loads((folder / 'mod.json').read_text(encoding='utf-8'))
    check(meta.get('name') == folder.name, f'{folder}: mod.json name differs from the folder')
    check(meta.get('license') or meta.get('permission'), f'{folder}: needs a license or a permission')
    check(meta.get('author'), f'{folder}: mod.json needs the author (the people who made the patch)')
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
        elif rel[0] == 'exefs' and len(rel) == 2 and EXEFS_MODULE.match(rel[1]):
            # A module the mod adds or replaces (an exlaunch plugin in subsdk*, its main.npdm)
            kinds.add('mod')
    check(kinds, f'{folder}: no patch, cheat or file')
    # mod.json "game_versions": the versions a mod is made for when its files do not name them (a plugin), so the
    # emulator can say it does nothing on another one. No build id: zeros.
    versions = meta.get('game_versions', [])
    check(isinstance(versions, list) and all(isinstance(v, str) and v for v in versions), f'{folder}: game_versions must be strings')
    for version in versions:
        if all(v != version for _, v in builds):
            builds.append(('0', version))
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
    # mod.json "category": "fix" for a patch that corrects a bug of the game (often one an emulator brings out: timing,
    # a race the console never loses). NXEmu installs and turns on the fixes of the library's games by itself and keeps
    # them out of the add-ons list unless asked, so a fix must be on by default. "enhancement" (the default) for the rest.
    category = meta.get('category', 'enhancement')
    check(category in CATEGORIES, f'{folder}: category is one of {", ".join(CATEGORIES)}')
    check(category != 'fix' or meta.get('enabled_by_default', True) is True, f'{folder}: a fix must be on by default')
    check(category != 'fix' or not params, f'{folder}: a fix has no parameters (it is not shown)')
    payload = stored_zip(folder)
    return {
        'name': meta['name'], 'description': meta.get('description', ''), 'license': meta.get('license') or 'permission',
        'kind': 'mod' if 'mod' in kinds else 'patch' if 'patch' in kinds else 'cheat',
        'enabled_by_default': bool(meta.get('enabled_by_default', True)), 'category': category,
        'builds': builds, 'params': params or [], 'payload': payload, 'labels': labels, 'author': meta.get('author', ''),
        'folder': folder.name,
    }


def mod_builds(names):
    """Build ids and versions a mod's files patch, from (path in the mod, reader) pairs: exefs/*.nxpatch, *.pchtxt,
    *.ips and cheats/*.txt; and what it holds (patch, cheat, mod)."""
    builds, kinds = set(), set()
    for rel, read in names:
        top = rel.split('/')[0].lower()
        low = rel.lower()
        if top == 'exefs' and low.endswith(('.nxpatch', '.pchtxt')):
            build = version = None
            for raw in read().decode('utf-8', 'replace').splitlines():
                line = raw.split('#', 1)[0].strip()
                if line.startswith('@nsobid-'):
                    build = line[len('@nsobid-'):]
                elif line.startswith('@version '):
                    version = line.split()[1]
            if build:
                builds.add((build.upper(), version or ''))
            kinds.add('patch')
        elif top == 'exefs' and low.endswith('.ips'):
            builds.add((Path(rel).stem.upper(), ''))
            kinds.add('patch')
        elif top == 'cheats' and low.endswith('.txt'):
            builds.add((Path(rel).stem.upper(), ''))
            kinds.add('cheat')
        elif top == 'romfs' or (top == 'exefs' and '/' in rel):
            # romfs files, or exefs code that replaces or adds a module (subsdk*, main.npdm)
            kinds.add('mod')
    return sorted(builds), kinds


def read_external(path):
    """An external mod: the author's files, referenced and checked here, never copied into NXDB. They are an archive
    (url, sha256, size, root), loose files (files: path in the mod folder, url, sha256, size), or both."""
    entry = json.loads(path.read_text(encoding='utf-8'))
    where = str(path)
    check(entry.get('name') == path.stem and not BAD_NAME.search(path.stem), f'{where}: name must be the file name')
    check(entry.get('license') or entry.get('permission'), f"{where}: needs the license or the author's permission")
    check(entry.get('author'), f'{where}: needs the author')
    check(str(entry.get('homepage', '')).startswith('https://'), f'{where}: homepage must be an https URL')
    has_archive = 'url' in entry
    if has_archive:
        check(str(entry['url']).startswith('https://'), f'{where}: url must be an https URL')
        check(len(entry.get('sha256', '')) == 64 and HEX.match(entry['sha256']), f'{where}: sha256 of the archive')
        check(0 < int(entry.get('size', 0)) <= MAX_EXTERNAL, f'{where}: size of the archive')
        check(entry.get('format', 'zip') == 'zip', f'{where}: only zip archives can be installed for now')
    else:
        check(not any(k in entry for k in ('sha256', 'size', 'root', 'format')), f'{where}: sha256, size, root and format belong to url')
    files = entry.get('files', [])
    check(isinstance(files, list) and len(files) <= MAX_EXTERNAL_FILES, f'{where}: files is a list of at most {MAX_EXTERNAL_FILES}')
    check(has_archive or files, f'{where}: needs url (an archive) or files')
    seen = set()
    for f in files:
        check(isinstance(f, dict) and set(f) == {'path', 'url', 'sha256', 'size'}, f'{where}: a file has path, url, sha256 and size')
        parts = str(f['path']).split('/')
        check(len(parts) > 1 and parts[0].lower() in ('exefs', 'romfs', 'cheats') and all(x and x not in ('.', '..') for x in parts)
              and not BAD_PATH.search(f['path']), f'{where}: {f["path"]}: a path under exefs/, romfs/ or cheats/')
        check(f['path'].lower() not in seen, f'{where}: {f["path"]} twice')
        seen.add(f['path'].lower())
        check(str(f['url']).startswith('https://'), f'{where}: {f["path"]}: url must be an https URL')
        check(len(f['sha256']) == 64 and HEX.match(f['sha256']), f'{where}: {f["path"]}: sha256')
        check(0 < int(f['size']) <= MAX_EXTERNAL, f'{where}: {f["path"]}: size')
    kind = entry.get('kind', 'mod')
    check(kind in KINDS, f'{where}: kind is one of {", ".join(KINDS)}')
    languages = entry.get('languages', [])
    check(isinstance(languages, list) and all(isinstance(l, str) and LANGUAGE.match(l) for l in languages),
          f'{where}: languages are interface language codes like "fr"')
    check(kind != 'translation' or languages, f'{where}: a translation names its languages')
    versions = entry.get('versions', [])
    check(isinstance(versions, list) and all(isinstance(v, str) and v for v in versions),
          f'{where}: versions lists the game versions the author supports (empty: not stated)')
    builds = entry.get('builds', [])
    check(isinstance(builds, list) and all(isinstance(b, list) and len(b) == 2 for b in builds),
          f'{where}: builds is written by "nxdb_build.py external --write"')
    root = entry.get('root', '').strip('/')
    check('..' not in root.split('/'), f'{where}: root must stay inside the archive')
    return {
        'name': entry['name'], 'kind': kind, 'url': entry.get('url', ''), 'homepage': entry['homepage'],
        'sha256': entry.get('sha256', '0' * 64).lower(), 'size': int(entry.get('size', 0)), 'root': root,
        'files': [{'path': f['path'], 'url': f['url'], 'sha256': f['sha256'].lower(), 'size': int(f['size'])} for f in files],
        'description': entry.get('description', ''), 'author': entry.get('author', ''),
        'license': entry.get('license') or 'permission', 'languages': languages, 'versions': versions,
        'builds': [(b, v) for b, v in builds],
    }


PACK_FILES = {'nxshader': '.nxshader', 'recipes': '.nxr'}
PACK_RELEASE = 'packs'                 # the release CI keeps the shader pack files in


def read_shader(path, title):
    """A shader entry. Its files sit next to it (<version>.nxshader, <version>.nxr): CI uploads them to the release
    "packs" under a name made of their hash, and the entry gets that link, its size and SHA-256. An entry may instead
    give a url, sha256 and size for a pack hosted elsewhere."""
    entry = json.loads(path.read_text(encoding='utf-8'))
    check(len(entry.get('context', '')) == 64 and HEX.match(entry['context']), f'{path}: context must be 64 hex digits')
    repo = os.environ.get('GITHUB_REPOSITORY', 'fab918/nxdb')
    entry['files'] = {}
    for key, ext in PACK_FILES.items():
        local = path.with_suffix(ext)
        if local.exists():
            check(key not in entry, f'{path}: {key} is next to the entry, the build writes its link')
            data = local.read_bytes()
            check(data, f'{local}: empty')
            digest = sha256(data).hex()
            name = f'{title:016X}-{digest[:16]}{ext}'
            entry[key] = {'url': f'https://github.com/{repo}/releases/download/{PACK_RELEASE}/{name}',
                          'sha256': digest, 'size': len(data)}
            entry['files'][name] = local
        if key in entry or key == 'nxshader':
            check(key in entry, f'{path}: no {local.name} next to the entry and no nxshader link')
            f = entry[key]
            check(f['url'].startswith('https://'), f'{path}: {key} url must be https')
            check(len(f['sha256']) == 64 and HEX.match(f['sha256']) and int(f['size']) > 0, f'{path}: {key} hash or size')
    # A pack can cover several game versions (one context each); "version" alone is the one it was made from.
    versions = entry.get('versions') or [entry.get('version', '')]
    check(isinstance(versions, list) and all(isinstance(v, str) and v for v in versions) and len(versions) < 256,
          f'{path}: versions lists the game versions the pack covers')
    entry['versions'] = versions
    return entry


def read_games(root):
    games = []
    for folder in sorted((root / 'games').iterdir()):
        m = TITLE_DIR.match(folder.name)
        check(m, f'{folder.name}: expected "<TITLEID> <Name>"')
        meta = json.loads((folder / 'game.json').read_text(encoding='utf-8')) if (folder / 'game.json').exists() else {}
        mods = [read_mod(p) for p in sorted((folder / 'mods').iterdir())] if (folder / 'mods').is_dir() else []
        shaders = [read_shader(p, int(m.group(1), 16)) for p in sorted((folder / 'shaders').glob('*.json'))] if (folder / 'shaders').is_dir() else []
        external = [read_external(p) for p in sorted((folder / 'external').glob('*.json'))] if (folder / 'external').is_dir() else []
        games.append({'title': int(m.group(1), 16), 'name': meta.get('name', m.group(2)), 'mods': mods, 'shaders': shaders,
                      'external': external, 'folder': folder.name})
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
        r = bytearray(s(game['name']) + struct.pack('<BBB', len(game['mods']), len(game['shaders']), len(game['external'])))
        for mod in game['mods']:
            r += s(mod['name']) + struct.pack('<BB', KINDS[mod['kind']], (FLAG_ON if mod['enabled_by_default'] else 0) | (FLAG_FIX if mod['category'] == 'fix' else 0))
            r += sha256(mod['payload']) + struct.pack('<I', len(mod['payload'])) + s(mod['description']) + s(mod['license'])
            r += s(mod['author'])
            r += struct.pack('<B', len(mod['builds']))
            for build, version in mod['builds']:
                r += build_id(build) + s(version)
            r += struct.pack('<B', len(mod['params']))
            for p in mod['params']:
                r += s(p['name']) + s(p['default']) + struct.pack('<BB', int(p['live']), len(p['values']))
                for v in p['values']:
                    r += s(v)
        for sh in game['shaders']:
            r += struct.pack('<B', len(sh['versions'])) + b''.join(s(v) for v in sh['versions']) + bytes.fromhex(sh['context'])
            for key in ('nxshader', 'recipes'):
                f = sh.get(key, {'url': '', 'sha256': '0' * 64, 'size': 0})
                r += s(f['url']) + bytes.fromhex(f['sha256']) + struct.pack('<I', int(f['size']))
        for ex in game['external']:
            r += s(ex['name']) + struct.pack('<B', KINDS[ex['kind']]) + s(ex['url']) + bytes.fromhex(ex['sha256'])
            r += struct.pack('<Q', ex['size']) + s(ex['root']) + s(ex['homepage']) + s(ex['description'])
            r += s(ex['author']) + s(ex['license'])
            for key in ('languages', 'versions'):
                r += struct.pack('<B', len(ex[key])) + b''.join(s(v) for v in ex[key])
            r += struct.pack('<B', len(ex['builds'])) + b''.join(build_id(b) + s(v) for b, v in ex['builds'])
            r += struct.pack('<B', len(ex['files']))
            for f in ex['files']:
                r += s(f['path']) + s(f['url']) + bytes.fromhex(f['sha256']) + struct.pack('<Q', f['size'])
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

        game = {'name': text(), 'mods': [], 'shaders': [], 'external': []}
        mods, shaders, external = take('<BBB')
        for _ in range(mods):
            mod = {'name': text()}
            kind, flags = take('<BB')
            mod.update(kind=[k for k, v in KINDS.items() if v == kind][0], enabled_by_default=bool(flags & FLAG_ON),
                       category='fix' if flags & FLAG_FIX else 'enhancement')
            mod['payload'] = raw(32).hex()
            mod['payload_size'] = take('<I')
            mod['description'], mod['license'], mod['author'] = text(), text(), text()
            mod['builds'] = [(raw(32).hex().upper(), text()) for _ in range(take('<B'))]  # zero-padded to 32 bytes
            mod['params'] = []
            for _ in range(take('<B')):
                name, default = text(), text()
                live, count = take('<BB')
                mod['params'].append({'name': name, 'default': default, 'live': bool(live), 'values': [text() for _ in range(count)]})
            game['mods'].append(mod)
        for _ in range(shaders):
            sh = {'versions': [text() for _ in range(take('<B'))], 'context': raw(32).hex()}
            for key in ('nxshader', 'recipes'):
                sh[key] = {'url': text(), 'sha256': raw(32).hex(), 'size': take('<I')}
            game['shaders'].append(sh)
        for _ in range(external):
            ex = {'name': text()}
            kind = take('<B')
            ex['kind'] = [k for k, v in KINDS.items() if v == kind][0]
            ex['url'], ex['sha256'], ex['size'] = text(), raw(32).hex(), take('<Q')
            ex['root'], ex['homepage'], ex['description'], ex['author'], ex['license'] = (text() for _ in range(5))
            ex['languages'] = [text() for _ in range(take('<B'))]
            ex['versions'] = [text() for _ in range(take('<B'))]
            ex['builds'] = [(raw(32).hex().upper(), text()) for _ in range(take('<B'))]
            ex['files'] = []
            for _ in range(take('<B')):
                f = {'path': text(), 'url': text(), 'sha256': raw(32).hex()}
                f['size'] = take('<Q')
                ex['files'].append(f)
            game['external'].append(ex)
        return game


# --- Commands --------------------------------------------------------------------------------------------------------

def build(args):
    root = Path(__file__).resolve().parent.parent
    games = read_games(root)
    out = Path(args.out)
    (out / 'payloads').mkdir(parents=True, exist_ok=True)
    (out / 'packs').mkdir(parents=True, exist_ok=True)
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
    packs = 0
    for game in games:
        for sh in game['shaders']:
            for name, local in sh['files'].items():
                (out / 'packs' / name).write_bytes(local.read_bytes())
                packs += 1
    manifest = {
        'nxdb': ABI, 'revision': args.revision,
        'core': {'file': 'nxdb.bin.zst', 'sha256': sha256(packed).hex(), 'size': len(packed), 'raw_size': len(core)},
        'payloads': 'payloads/{sha256}.zip',
    }
    (out / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    write_site(games, args.revision, out / 'site')
    print(f'{len(games)} games, {sum(len(g["mods"]) for g in games)} mods, {sum(len(g["external"]) for g in games)} external, '
          f'{sum(len(g["shaders"]) for g in games)} shader packs; '
          f'core {len(core)} bytes, {len(packed)} compressed; {payloads} payloads, {packs} pack files')


def write_site(games, revision, out):
    """The browsing and contribution page: tools/site.html with the database inlined, one file, no server."""
    data = {'repo': os.environ.get('GITHUB_REPOSITORY', 'fab918/nxdb'), 'revision': revision, 'games': [{
        'title': f'{g["title"]:016X}', 'name': g['name'], 'folder': g['folder'],
        'mods': [{k: m[k] for k in ('name', 'description', 'license', 'kind', 'enabled_by_default', 'category', 'labels', 'author',
                                    'folder', 'params')} | {'builds': [list(b) for b in m['builds']]} for m in g['mods']],
        'external': [{k: e[k] for k in ('name', 'kind', 'homepage', 'size', 'description', 'author', 'license',
                                        'languages', 'versions')} | {'builds': [list(b) for b in e['builds']]}
                     for e in g['external']],
        'shaders': [{'versions': sh['versions'], 'size': sh['nxshader']['size'], 'url': sh['nxshader']['url'],
                     'recipes': sh.get('recipes', {}).get('url', '')} for sh in g['shaders']],
    } for g in sorted(games, key=lambda g: g['name'].lower())]}
    text = json.dumps(data, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/')
    page = (Path(__file__).parent / 'site.html').read_text(encoding='utf-8').replace('/*NXDB*/null', text)
    out.mkdir(parents=True, exist_ok=True)
    (out / 'index.html').write_text(page, encoding='utf-8', newline='\n')


def dump(args):
    reader = Reader(zstd.decompress(Path(args.file).read_bytes()))
    titles = [int(args.title, 16)] if args.title else reader.titles()
    print(f'revision {reader.revision}, {reader.count} games')
    for title in titles:
        print(f'{title:016X}', json.dumps(reader.find(title), indent=2, ensure_ascii=False))


def download(url, sha, expected, what):
    """The file at url, checked against its size and sha256, in a temporary file at its start."""
    data, digest, size = tempfile.TemporaryFile(), hashlib.sha256(), 0
    request = urllib.request.Request(url, headers={'User-Agent': 'nxdb-build'})
    with urllib.request.urlopen(request, timeout=120) as response:
        while chunk := response.read(1 << 20):
            size += len(chunk)
            check(size <= MAX_EXTERNAL, f'{what}: too large')
            digest.update(chunk)
            data.write(chunk)
    check(size == expected, f'{what}: size {size}, entry says {expected}')
    check(digest.hexdigest() == sha, f'{what}: sha256 {digest.hexdigest()}, entry says {sha}')
    data.seek(0)
    return data


def external(args):
    """Downloads each external archive, checks its size and hash, finds the mod in it and derives what it patches.
    --write stores the derived build ids in the entry; without it they must already match (what CI checks)."""
    root = Path(__file__).resolve().parent.parent
    files = [Path(f) for f in args.files] or sorted(root.glob('games/*/external/*.json'))
    failed = 0
    for path in files:
        try:
            entry = read_external(path)
            title = TITLE_DIR.match(path.parent.parent.name)
            check(title, f'{path}: expected games/<TITLEID> <Name>/external/')
            for part in entry['root'].split('/'):
                check(not (len(part) == 16 and HEX.match(part)) or part.upper() == title.group(1),
                      f'root names title {part}, the game is {title.group(1)}')
            names, ignored = [], []
            if entry['url']:
                data = download(entry['url'], entry['sha256'], entry['size'], 'archive')
                with data, zipfile.ZipFile(data) as z:
                    prefix = entry['root'] + '/' if entry['root'] else ''
                    in_archive = [(n[len(prefix):], z.read(n)) for n in z.namelist() if n.startswith(prefix) and not n.endswith('/')]
                check(in_archive, f'nothing under {prefix or "the archive root"}')
                for n, _ in in_archive:
                    check(not n.startswith('/') and '..' not in n.split('/'), f'unsafe path {n}')
                names += [(n, (lambda b=b: b)) for n, b in in_archive]
                ignored = sorted(n for n, _ in in_archive if n.split('/')[0].lower() not in ('exefs', 'romfs', 'cheats'))
            for f in entry['files']:
                with download(f['url'], f['sha256'], f['size'], f['path']) as data:
                    contents = data.read()
                names = [(n, r) for n, r in names if n.lower() != f['path'].lower()]  # a loose file replaces the archive's
                names.append((f['path'], (lambda b=contents: b)))
            builds, kinds = mod_builds(names)
            check(kinds, 'no exefs, romfs or cheats folder (set "root" to the mod folder in the archive)')
            derived = [[b, v] for b, v in builds]
            raw_entry = json.loads(path.read_text(encoding='utf-8'))
            if args.write:
                raw_entry['builds'] = derived
                path.write_text(json.dumps(raw_entry, indent=4, ensure_ascii=False) + '\n', encoding='utf-8')
            else:
                check(raw_entry.get('builds', []) == derived, 'builds differ from the archive: run with --write')
            print(f'ok {path.name}: {", ".join(sorted(kinds))}; builds: '
                  f'{", ".join(v or b[:16] for b, v in builds) or "none (files only)"}'
                  + (f'; not installed: {", ".join(ignored)}' if ignored else ''))
        except (Error, OSError, zipfile.BadZipFile, ValueError) as e:
            failed += 1
            print(f'FAILED {path}: {e}')
    if failed:
        sys.exit(f'{failed} external mods failed')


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
    e = sub.add_parser('external')
    e.add_argument('--write', action='store_true')
    e.add_argument('files', nargs='*')
    e.set_defaults(run=external)
    args = parser.parse_args()
    try:
        args.run(args)
    except Error as e:
        sys.exit(f'error: {e}')


if __name__ == '__main__':
    main()
