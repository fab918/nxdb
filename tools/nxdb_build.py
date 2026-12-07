#!/usr/bin/env python3
"""Compiles the NXDB source tree into what NXEmu downloads.

    nxdb_build.py build [--revision N] [--out dist]   games/ -> binary, manifest, language files, payloads and site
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
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from compression import zstd
from pathlib import Path
from urllib.parse import urlsplit

MAGIC = b'NXDB'
ABI = 2
TEXT_FORMAT = 1
HEADER = struct.Struct('<4sHHIIIIII')  # magic, abi, reserved, revision, games, strings off/size, records off/size
INDEX = struct.Struct('<QII')          # title id, record offset, record size (sorted by title id)
KINDS = {'patch': 0, 'cheat': 1, 'mod': 2, 'translation': 3}
# Mod flags: bit 0 on by default, bit 1 a fix (mod.json "category")
CATEGORIES = ('enhancement', 'fix')
# What an add-on does, shown next to its category (a patch, a mod, cheats): "fps" raises or unlocks the frame rate,
# "resolution" changes the rendering resolution, "aa" turns anti-aliasing off or changes it, "graphics" other visual
# changes (fog, shadows, LOD), "camera" field of view or camera, "ui" the interface, "gameplay" game rules (cheats),
# "performance" speeds the game up without changing what it shows.
TAGS = ('fps', 'resolution', 'aa', 'graphics', 'camera', 'ui', 'gameplay', 'performance')
FLAG_ON, FLAG_FIX = 1, 2
NXPATCH_FORMAT = 1                     # the newest .nxpatch format this tool reads
TITLE_DIR = re.compile(r'^([0-9A-F]{16}) (.+)$')
HEX = re.compile(r'^[0-9a-fA-F]+$')
BAD_NAME = re.compile(r'[<>:"/\\|?*]|[ .]$')
LANGUAGE = re.compile(r'^[a-z]{2}$')        # NXEmu's interface language codes (en, fr, ja...)
LANGUAGE_TAG = re.compile(r'[a-z]{2,3}(?:-[A-Z][a-z]{3})?(?:-[A-Z]{2}|-[0-9]{3})?')
ADDON_ID = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')
YOUTUBE_ID = re.compile(r'[A-Za-z0-9_-]{11}')
RENDER_FIELDS = {'engine', 'graphics_api', 'art_style', 'pixel_art', 'antialiasing', 'upscaler',
                 'docked_resolution', 'handheld_resolution', 'target_fps'}
GENRES = {'action_adventure', 'racing', 'role_playing'}
PLAYER_MODES = {'solo', 'local_same_system', 'local_wireless', 'online'}
PLAYTIME_CATEGORIES = {'main_story', 'main_and_extras', 'completionist'}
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
        elif parts[0] in ('@requires', '@keeps_shaders', '@changes_shaders'):
            check(not body, f'{path}: {parts[0]} must come before the param, set and site lines')
            if parts[0] == '@requires':
                check(len(parts) >= 2 and set(parts[1:]) <= NXPATCH_FEATURES, f'{path}: {line}: features are {", ".join(sorted(NXPATCH_FEATURES))}')
                requires.update(parts[1:])
            else:
                check(len(parts) == 1, f'{path}: {parts[0]} takes nothing')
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


def mod_zip(root, meta=None):
    """The mod folder as a deflated zip with fixed dates, order and level: the same files give the same bytes, so the
    same hash, for a given zlib (CI pins Python). NXEmu reads stored and deflated entries. meta: the mod.json to
    write in place of the folder's (the build states what NXEmu reads, such as enabled_by_default)."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for path in sorted(p for p in root.rglob('*') if p.is_file()):
            info = zipfile.ZipInfo(path.relative_to(root.parent).as_posix(), date_time=(1980, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            info.compress_level = 9
            data = path.read_bytes()
            if meta is not None and path == root / 'mod.json':
                data = (json.dumps(meta, ensure_ascii=False, indent=4) + '\n').encode('utf-8')
            z.writestr(info, data)
    return out.getvalue()


def read_tags(value, where):
    check(isinstance(value, list) and all(t in TAGS for t in value) and len(set(value)) == len(value),
          f'{where}: tags are some of {", ".join(TAGS)}')
    return value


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
    # Only fixes are on by default: patches, cheats and translations are installed for the library's games but stay
    # off until the user turns them on (mod.json "enabled_by_default": true for an exception)
    enabled = meta.get('enabled_by_default', category == 'fix')
    check(isinstance(enabled, bool), f'{folder}: enabled_by_default is true or false')
    check(category != 'fix' or enabled, f'{folder}: a fix must be on by default')
    tags = read_tags(meta.get('tags', []), folder)
    # mod.json "kind": "translation" for a mod whose files translate the game; "languages" names them
    kind = 'mod' if 'mod' in kinds else 'patch' if 'patch' in kinds else 'cheat'
    if meta.get('kind') is not None:
        check(meta['kind'] == 'translation' and kind == 'mod', f'{folder}: kind can only say "translation", for RomFS files')
        kind = 'translation'
    languages = meta.get('languages', [])
    check(isinstance(languages, list) and all(isinstance(l, str) and LANGUAGE.match(l) for l in languages),
          f'{folder}: languages are interface language codes like "fr"')
    check(kind != 'translation' or languages, f'{folder}: a translation names its languages')
    check(category != 'fix' or not params, f'{folder}: a fix has no parameters (it is not shown)')
    # mod.json "shader_capture": "keep" for a mod whose RomFS files change no shader (a translation), "off" for code
    # patches or cheats that change the graphics (a resolution, a shader swap). Without it NXEmu keeps recording the
    # game's shaders with code patches and cheats, and stops with RomFS files, replaced modules and patch set files
    # that say @changes_shaders.
    capture = meta.get('shader_capture')
    check(capture in (None, 'keep', 'off'), f'{folder}: shader_capture is "keep" or "off"')
    payload = mod_zip(folder, meta | {'enabled_by_default': enabled})
    return {
        'name': meta['name'], 'description': meta.get('description', ''), 'license': meta.get('license') or 'permission',
        'kind': kind, 'tags': tags, 'languages': languages,
        'enabled_by_default': enabled, 'category': category,
        'builds': builds, 'params': params or [], 'payload': payload, 'labels': labels, 'author': meta.get('author', ''),
        'folder': folder.name, 'has_license_file': (folder / 'LICENSE').is_file(),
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
        check(entry.get('format', 'zip') in ('zip', '7z'), f'{where}: format is zip or 7z')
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
        'format': entry.get('format', 'zip'),
        'files': [{'path': f['path'], 'url': f['url'], 'sha256': f['sha256'].lower(), 'size': int(f['size'])} for f in files],
        'description': entry.get('description', ''), 'author': entry.get('author', ''),
        'license': entry.get('license') or 'permission', 'languages': languages, 'versions': versions,
        'builds': [(b, v) for b, v in builds], 'tags': read_tags(entry.get('tags', []), where),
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
    entry['key'] = path.stem
    return entry


def read_game_editorial(meta, where):
    """Optional game information and source links for the website."""
    def text(value):
        return isinstance(value, str) and bool(value.strip())

    def localized(value):
        return text(value) or (isinstance(value, dict) and 'en' in value and
                               all(LANGUAGE_TAG.fullmatch(k) and text(v) for k, v in value.items()))

    def https(value):
        if not text(value) or any(c.isspace() or c in '\\<>"' for c in value):
            return False
        try:
            url = urlsplit(value)
            return url.scheme == 'https' and bool(url.hostname) and url.username is None
        except ValueError:
            return False

    def entries(key, container):
        items = container.get(key, [])
        check(isinstance(items, list) and all(isinstance(item, dict) for item in items),
              f'{where}: {key} must be a list of objects')
        return items

    check(isinstance(meta, dict), f'{where}: expected a game object')
    check('name' not in meta or text(meta['name']), f'{where}: name must be text')
    metadata = meta.get('metadata', {})
    check(isinstance(metadata, dict), f'{where}: metadata must be an object')
    sources = metadata.get('sources', {})
    check(isinstance(sources, dict) and all(re.fullmatch(r'[a-z][a-z0-9_]*', key) and https(url)
                                           for key, url in sources.items()),
          f'{where}: metadata.sources must map source IDs to HTTPS URLs')
    check(len(set(sources.values())) == len(sources), f'{where}: duplicate metadata source URL')

    def has_source(reference):
        return text(reference) and (reference in sources or https(reference))

    if 'genres' in metadata:
        genres = metadata['genres']
        ids = genres.get('ids') if isinstance(genres, dict) else None
        check(isinstance(ids, list) and ids and all(text(genre) and genre in GENRES for genre in ids) and
              len(ids) == len(set(ids)) and has_source(genres.get('source')),
              f'{where}: genres needs distinct, known IDs and a source')
    if 'player_modes' in metadata:
        modes = metadata['player_modes']
        check(isinstance(modes, dict) and has_source(modes.get('source')) and len(modes) > 1 and
              set(modes) <= PLAYER_MODES | {'source'}, f'{where}: player_modes needs known modes and a source')
        for mode, value in modes.items():
            if mode != 'source':
                check(isinstance(value, bool) or (mode != 'solo' and isinstance(value, list) and len(value) == 2 and
                      all(type(count) is int for count in value) and 2 <= value[0] <= value[1]),
                      f'{where}: player_modes.{mode} needs a boolean or a multiplayer range [min, max]')
    for key in ('description', 'notes'):
        check(key not in metadata or localized(metadata[key]), f'{where}: metadata.{key} needs text')
    titles = metadata.get('titles', {})
    check(isinstance(titles, dict) and all(LANGUAGE_TAG.fullmatch(k) and text(v) for k, v in titles.items()),
          f'{where}: metadata.titles must map language codes to text')
    videos = metadata.get('videos', {})
    check(isinstance(videos, dict) and videos.keys() <= {'trailer', 'gameplay'} and
          all(isinstance(value, str) and YOUTUBE_ID.fullmatch(value) for value in videos.values()),
          f'{where}: metadata.videos accepts trailer and gameplay YouTube IDs')
    descriptions = metadata.get('addon_descriptions', {})
    check(isinstance(descriptions, dict) and all(text(k) and localized(v) for k, v in descriptions.items()),
          f'{where}: addon_descriptions must map add-on names to text')
    for fact in entries('facts', metadata):
        check(localized(fact.get('label')) and localized(fact.get('value')) and has_source(fact.get('source')),
              f'{where}: a fact needs a label, a value and a source')
    profile = metadata.get('render_profile', {})
    check(isinstance(profile, dict) and set(profile) <= RENDER_FIELDS, f'{where}: unknown render profile field')
    for key, entry in profile.items():
        check(isinstance(entry, dict) and has_source(entry.get('source')), f'{where}: render_profile.{key} needs a source')
        value = entry.get('value')
        if key == 'pixel_art':
            valid = isinstance(value, bool)
        elif key == 'target_fps':
            valid = type(value) is int and value > 0
        else:
            valid = localized(value)
        check(valid, f'{where}: invalid render_profile.{key} value')
    for rating in entries('age_ratings', metadata):
        check(text(rating.get('system')) and text(rating.get('rating')) and has_source(rating.get('source')),
              f'{where}: an age rating needs a system, rating and source')
    languages = metadata.get('languages', {})
    check(isinstance(languages, dict) and set(languages) <= {'text', 'voice'},
          f'{where}: metadata.languages accepts text and voice entries')
    for kind, entry in languages.items():
        codes = entry.get('codes') if isinstance(entry, dict) else None
        check(isinstance(codes, list) and codes and
              all(text(code) and LANGUAGE_TAG.fullmatch(code) for code in codes) and len(codes) == len(set(codes)) and
              has_source(entry.get('source')), f'{where}: languages.{kind} needs distinct language tags and a source')
    for rating in entries('ratings', metadata):
        score, scale = rating.get('score'), rating.get('scale')
        check(text(rating.get('provider')) and type(score) is int and type(scale) is int and
              scale > 0 and 0 <= score <= scale and has_source(rating.get('source')),
              f'{where}: a rating needs a provider, a score within its scale and a source')
    playtimes = {}
    for time in entries('playtimes', metadata):
        estimates = time.get('estimates')
        if 'estimates' not in time and text(time.get('category')):
            estimates = {time['category']: time.get('minutes')}
        check(isinstance(estimates, dict) and estimates and set(estimates) <= PLAYTIME_CATEGORIES and
              all(type(minutes) is int and minutes > 0 for minutes in estimates.values()) and
              text(time.get('provider')) and has_source(time.get('source')),
              f'{where}: a playtime needs known categories, positive minutes, provider and source')
        check('provider_url' not in time or has_source(time['provider_url']), f'{where}: invalid playtime provider_url')
        attribution = {k: time[k] for k in ('provider', 'source', 'provider_url') if k in time}
        dataset = playtimes.setdefault(tuple(attribution.items()), attribution | {'estimates': {}})
        prior = dataset['estimates']
        check(all(prior.get(category, minutes) == minutes for category, minutes in estimates.items()),
              f'{where}: conflicting playtimes for {time["provider"]} and the same source')
        prior.update(estimates)
    if playtimes:
        metadata = metadata | {'playtimes': list(playtimes.values())}

    resources = entries('resources', meta)
    for resource in resources:
        name = resource.get('name')
        versions = resource.get('versions', [])
        builds = resource.get('build_ids', [])
        check(text(name) and resource.get('kind') in tuple(KINDS) and
              localized(resource.get('description', descriptions.get(name))) and https(resource.get('url')),
              f'{where}: a resource needs a name, kind, description and HTTPS URL')
        check('author' not in resource or text(resource['author']), f'{where}: resource author must be text')
        check(isinstance(versions, list) and all(text(v) for v in versions), f'{where}: invalid resource versions')
        check(isinstance(builds, list) and all(text(b) and re.fullmatch(r'[0-9A-F]{16}', b) for b in builds),
              f'{where}: resource build IDs must have 16 uppercase hex digits')
    return metadata, resources


def read_game_text(meta, folder):
    """Merge optional per-language prose with the existing game.json representation."""
    files = sorted((folder / 'text').glob('*.json'))
    if not files:
        return meta
    check(isinstance(meta, dict) and isinstance(meta.get('metadata', {}), dict), f'{folder}: invalid game metadata')
    metadata = dict(meta.get('metadata', {}))

    def add_text(container, key, value, lang, path):
        check(isinstance(value, str) and value.strip(), f'{path}: {key} must be text')
        previous = container.get(key, {})
        if isinstance(previous, str):
            previous = {'en': previous}
        check(isinstance(previous, dict) and lang not in previous, f'{path}: duplicate {lang} text for {key}')
        container[key] = previous | {lang: value}

    for path in files:
        lang = path.stem
        data = json.loads(path.read_text(encoding='utf-8'))
        check(LANGUAGE_TAG.fullmatch(lang) and isinstance(data, dict) and data and
              set(data) <= {'title', 'description', 'notes', 'addon_descriptions'}, f'{path}: invalid language file')
        if 'title' in data:
            add_text(metadata, 'titles', data['title'], lang, path)
        for key in ('description', 'notes'):
            if key in data:
                add_text(metadata, key, data[key], lang, path)
        if 'addon_descriptions' in data:
            descriptions = data['addon_descriptions']
            previous = metadata.get('addon_descriptions', {})
            check(isinstance(descriptions, dict) and isinstance(previous, dict), f'{path}: invalid addon_descriptions')
            merged = dict(previous)
            for name, value in descriptions.items():
                add_text(merged, name, value, lang, path)
            metadata['addon_descriptions'] = merged
    return meta | {'metadata': metadata}


def read_games(root):
    games = []
    titles = set()
    for folder in sorted((root / 'games').iterdir()):
        m = TITLE_DIR.match(folder.name)
        check(m, f'{folder.name}: expected "<TITLEID> <Name>"')
        title = int(m.group(1), 16)
        check(title not in titles, f'{folder.name}: duplicate Title ID {m.group(1)}')
        titles.add(title)
        meta_path = folder / 'game.json'
        meta = json.loads(meta_path.read_text(encoding='utf-8')) if meta_path.exists() else {}
        metadata, resources = read_game_editorial(read_game_text(meta, folder), meta_path)
        mods = [read_mod(p) for p in sorted((folder / 'mods').iterdir())] if (folder / 'mods').is_dir() else []
        shaders = [read_shader(p, int(m.group(1), 16)) for p in sorted((folder / 'shaders').glob('*.json'))] if (folder / 'shaders').is_dir() else []
        external = [read_external(p) for p in sorted((folder / 'external').glob('*.json'))] if (folder / 'external').is_dir() else []
        game = {'title': title, 'name': meta.get('name', m.group(2)), 'mods': mods, 'shaders': shaders,
                'external': external, 'folder': folder.name, 'metadata': metadata, 'resources': resources}
        game['text_addons'] = read_addon_ids(game, meta.get('addon_ids', {}), meta_path)
        games.append(game)
    return games


def read_addon_ids(game, ids, where):
    """Keep the text identifiers independent of the current binary ABI and add-on payloads."""
    groups = {'mod': game['mods'], 'external': game['external'], 'shader': game['shaders'], 'resource': game['resources']}
    check(isinstance(ids, dict) and set(ids) <= groups.keys(), f'{where}: unknown addon_ids group')
    addons = {}
    for group, items in groups.items():
        key_field = 'key' if group == 'shader' else 'name'
        keys = [item[key_field] for item in items]
        check(len(set(keys)) == len(keys), f'{where}: duplicate {group} name')
        declared = ids.get(group, {})
        check(isinstance(declared, dict) and declared.keys() <= set(keys) and
              all(isinstance(value, str) and ADDON_ID.fullmatch(value) for value in declared.values()),
              f'{where}: addon_ids.{group} must map known add-ons to lowercase IDs')
        for key, item in zip(keys, items):
            addon_id = declared.get(key)
            if addon_id is None:
                # Existing entries can keep building until an author pins their IDs.
                addon_id = 'legacy-' + sha256(f'{group}\0{key}'.encode('utf-8')).hex()[:16]
            check(addon_id not in addons, f'{where}: duplicate add-on ID {addon_id}')
            match = {'context': item['context'].lower(), 'versions': item['versions']} if group == 'shader' else {'name': key}
            match['type'] = group
            description = game['metadata'].get('addon_descriptions', {}).get(key, item.get('description', ''))
            addons[addon_id] = (match, description)
    return addons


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
            for key in ('tags', 'languages'):
                r += struct.pack('<B', len(mod[key])) + b''.join(s(v) for v in mod[key])
        for sh in game['shaders']:
            r += struct.pack('<B', len(sh['versions'])) + b''.join(s(v) for v in sh['versions']) + bytes.fromhex(sh['context'])
            for key in ('nxshader', 'recipes'):
                f = sh.get(key, {'url': '', 'sha256': '0' * 64, 'size': 0})
                r += s(f['url']) + bytes.fromhex(f['sha256']) + struct.pack('<I', int(f['size']))
        for ex in game['external']:
            r += s(ex['name']) + struct.pack('<B', KINDS[ex['kind']]) + s(ex['url']) + bytes.fromhex(ex['sha256'])
            r += struct.pack('<Q', ex['size']) + s(ex['root']) + s(ex['homepage']) + s(ex['description'])
            r += s(ex['author']) + s(ex['license'])
            for key in ('languages', 'versions', 'tags'):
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
            mod['tags'] = [text() for _ in range(take('<B'))]
            mod['languages'] = [text() for _ in range(take('<B'))]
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
            ex['tags'] = [text() for _ in range(take('<B'))]
            ex['builds'] = [(raw(32).hex().upper(), text()) for _ in range(take('<B'))]
            ex['files'] = []
            for _ in range(take('<B')):
                f = {'path': text(), 'url': text(), 'sha256': raw(32).hex()}
                f['size'] = take('<Q')
                ex['files'].append(f)
            game['external'].append(ex)
        return game


# --- Commands --------------------------------------------------------------------------------------------------------

def write_text_packs(games, languages, revision, out):
    """Write the signed manifest's locale assets and their shared Title ID / add-on ID index."""
    def write(file, data):
        body = {'format': TEXT_FORMAT, 'revision': revision} | data
        raw = (json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8')
        (out / file).write_bytes(raw)
        return {'file': file, 'sha256': sha256(raw).hex(), 'size': len(raw)}

    def translated(value, lang, fallback=''):
        values = value if isinstance(value, dict) else {'en': value}
        text = values.get(lang)
        return text if text and text != (fallback if lang == 'en' else values.get('en', fallback)) else None

    index = {}
    packs = {lang: {} for lang in languages}
    for game in games:
        title = f'{game["title"]:016X}'
        metadata = game['metadata']
        addons = game['text_addons']
        if addons:
            index[title] = {addon_id: match for addon_id, (match, _) in addons.items()}
        for lang, pack in packs.items():
            fields = {
                'title': translated(metadata.get('titles', {}), lang, game['name']),
                'description': translated(metadata.get('description', ''), lang),
                'notes': translated(metadata.get('notes', ''), lang),
            }
            entry = {key: value for key, value in fields.items() if value}
            descriptions = {addon_id: text for addon_id, (_, value) in addons.items()
                            if (text := translated(value, lang))}
            if descriptions:
                entry['addons'] = descriptions
            if entry:
                pack[title] = entry

    return {
        'index': write('nxdb-text-index.json', {'games': index}),
        'languages': {lang: write(f'nxdb-text-{lang}.json', {'locale': lang, 'games': pack})
                      for lang, pack in packs.items()},
    }


def build(args):
    root = Path(__file__).resolve().parent.parent
    games = read_games(root)
    locales = json.loads((root / 'tools' / 'site_locales.json').read_text(encoding='utf-8'))
    languages = set(locales['languages'])
    check('en' in languages and all(LANGUAGE_TAG.fullmatch(code) for code in languages), 'invalid site languages')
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
        'text': write_text_packs(games, sorted(languages), args.revision, out),
    }
    (out / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    write_site(games, locales, args.revision, out / 'site')
    print(f'{len(games)} games, {sum(len(g["mods"]) for g in games)} mods, {sum(len(g["external"]) for g in games)} external, '
          f'{sum(len(g["shaders"]) for g in games)} shader packs; '
          f'core {len(core)} bytes, {len(packed)} compressed; {payloads} payloads, {packs} pack files')


def site_keywords(metadata):
    """Every localized value of a game's facts and render profile, for the site's search box."""
    fields = [*metadata.get('facts', []), *(value for key, value in metadata.get('render_profile', {}).items()
                                             if key not in ('target_fps', 'pixel_art'))]
    words = []
    for field in fields:
        value = field.get('value')
        for text in (value.values() if isinstance(value, dict) else [value]):
            if isinstance(text, str) and text not in words:
                words.append(text)
    return ' · '.join(words)


def write_site(games, locales, revision, out):
    """Build the static catalogue and its independently loadable language files."""
    assets = Path(__file__).parent
    languages = set(locales['languages'])
    for key, translations in locales['messages'].items():
        check(set(translations) == languages and all(isinstance(s, str) and s.strip() for s in translations.values()),
              f'site translation {key} must cover every language')
        placeholders = set(re.findall(r'\{(\w+)\}', translations['en']))
        check(all(set(re.findall(r'\{(\w+)\}', s)) == placeholders for s in translations.values()),
              f'site translation {key} must keep every placeholder')
    for genre in GENRES:
        check(f'genre_{genre}' in locales['messages'], f'missing site translation for genre {genre}')
    data = {'repo': os.environ.get('GITHUB_REPOSITORY', 'fab918/nxdb'), 'revision': revision, 'games': [{
        'title': f'{g["title"]:016X}', 'name': g['name'], 'folder': g['folder'],
        'metadata': g['metadata'], 'resources': g['resources'],
        'mods': [{k: m[k] for k in ('name', 'description', 'license', 'kind', 'labels', 'author', 'has_license_file',
                                    'folder', 'params', 'category', 'tags', 'languages', 'enabled_by_default')} | {'builds': [list(b) for b in m['builds']]} for m in g['mods']],
        'external': [{k: e[k] for k in ('name', 'kind', 'homepage', 'size', 'description', 'author', 'license',
                                        'languages', 'versions', 'tags')} | {'builds': [list(b) for b in e['builds']],
                                                                     'size': e['size'] + sum(f['size'] for f in e['files'])}
                     for e in g['external']],
        'shaders': [{'versions': sh['versions'], 'size': sh['nxshader']['size'], 'url': sh['nxshader']['url'],
                     'description': g['metadata'].get('addon_descriptions', {}).get(sh['key'], sh.get('description', '')),
                     'author': sh.get('author', ''), 'license': sh.get('license', ''),
                     'recipes': sh.get('recipes', {}).get('url', '')} for sh in g['shaders']],
    } for g in sorted(games, key=lambda g: g['name'].lower())]}

    def compact(value):
        return json.dumps(value, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/')

    def hashed(folder, stem, suffix, content):
        """Write content under a name holding its hash, so the files can be cached forever."""
        directory = out / folder
        directory.mkdir(parents=True, exist_ok=True)
        filename = f'{stem}.{sha256(content).hex()[:16]}{suffix}'
        (directory / filename).write_bytes(content)
        return f'{folder}/{filename}'

    # Each game's details (descriptions in every language, add-ons, overview) live in their own file that the page
    # loads when the game is opened; the page itself keeps only what the list, the filters and the search need.
    def versions_of(item):
        return list(dict.fromkeys([*item.get('versions', []), *(b[1] for b in item['builds'] if b[1])]))

    index = []
    for game in data['games']:
        metadata = game['metadata']
        addons = ([['fix' if m['category'] == 'fix' else m['kind'], m['name'], versions_of(m)] for m in game['mods']] +
                  [[e['kind'], e['name'], versions_of(e)] for e in game['external']] +
                  [['shader', '', sh['versions']] for sh in game['shaders']] +
                  [[r['kind'], r['name'], r.get('versions', [])] for r in game['resources']])
        detail = {key: game[key] for key in ('metadata', 'mods', 'external', 'shaders', 'resources')}
        entry = {'title': game['title'], 'name': game['name'], 'folder': game['folder'], 'addons': addons,
                 'detail': hashed('games', game['title'], '.json', compact(detail).encode('utf-8'))}
        if metadata.get('titles'):
            entry['titles'] = metadata['titles']
        if metadata.get('genres'):
            entry['genres'] = metadata['genres']['ids']
        if keywords := site_keywords(metadata):
            entry['keywords'] = keywords
        index.append(entry)

    language_files = {}
    for code in locales['languages']:
        messages = {key: translations[code] for key, translations in locales['messages'].items()}
        script = f'window.NXDB_TEXT ??= {{}}; window.NXDB_TEXT[{compact(code)}] = {compact(messages)};\n'
        language_files[code] = hashed('i18n', code, '.js', script.encode('utf-8'))
    images = {name: hashed('assets', Path(name).stem, Path(name).suffix, (assets / name).read_bytes())
              for name in ('howlongtobeat.png', 'pegi-12.png', 'esrb-e10.svg')}
    site = {'repo': data['repo'], 'revision': revision, 'games': index, 'languages': locales['languages'],
            'languageFiles': language_files, 'hltbLogo': images['howlongtobeat.png'],
            'ageLogos': {'PEGI:12': images['pegi-12.png'], 'ESRB:E10+': images['esrb-e10.svg']}}
    page = (assets / 'site.html').read_text(encoding='utf-8').replace('/*NXDB_EN*/', language_files['en'])
    page = page.replace('/*NXDB*/null', compact(site))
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


SEVEN_ZIP = b'7z\xbc\xaf\x27\x1c'


def archive_files(data):
    """(name, bytes) of each file in a zip or 7z archive (what NxEmu installs from). 7z goes through the 7-Zip command
    line (7zz or 7z: brew install sevenzip, apt install 7zip), which refuses unsafe paths; links are refused here."""
    head = data.read(6)
    data.seek(0)
    if head != SEVEN_ZIP:
        with zipfile.ZipFile(data) as z:
            return [(n, z.read(n)) for n in z.namelist() if not n.endswith('/')]
    tool = shutil.which('7zz') or shutil.which('7z')
    check(tool, '7z archive: install 7-Zip (7zz or 7z) to check it')
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / 'archive.7z'
        archive.write_bytes(data.read())
        out = Path(tmp) / 'out'
        result = subprocess.run([tool, 'x', '-y', '-bso0', '-bsp0', '-snl', f'-o{out}', str(archive)], capture_output=True, text=True)
        check(result.returncode == 0, f'7z archive: {result.stderr.strip() or "cannot extract"}')
        files = []
        for path in sorted(out.rglob('*')):
            check(not path.is_symlink(), f'7z archive: link {path.relative_to(out).as_posix()}')
            if path.is_file():
                files.append((path.relative_to(out).as_posix(), path.read_bytes()))
        return files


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
                with data:
                    check((data.read(6) == SEVEN_ZIP) == (entry['format'] == '7z'), f'the archive is not {entry["format"]}')
                    data.seek(0)
                    prefix = entry['root'] + '/' if entry['root'] else ''
                    in_archive = [(n[len(prefix):], b) for n, b in archive_files(data) if n.startswith(prefix)]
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
