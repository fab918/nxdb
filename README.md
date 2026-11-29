<p align="center">
  <img src="docs/nxdb.png" alt="NXDB" width="900">
</p>

<p align="center">
  <a href="https://github.com/fab918/nxdb/actions/workflows/build.yml"><img alt="CI" src="https://github.com/fab918/nxdb/actions/workflows/build.yml/badge.svg?branch=main" height="20" align="top"></a>
  <a href="https://fab918.github.io/nxdb/"><img alt="Browse NXDB" src="https://img.shields.io/badge/browse-fab918.github.io%2Fnxdb-0aa5e8" height="20" align="top"></a>
</p>

Mods, patches, cheats and shader packs for NXEmu, compiled into one small file the emulator downloads.

## Layout

```
games/<TITLEID> <Game name>/
    game.json                         optional: {"name": "..."}
    mods/<Mod name>/                  same layout as nxemu-switch-mods
        mod.json, LICENSE
        exefs/<name>.nxpatch | .pchtxt | .ips
        cheats/<build id>.txt
    shaders/<game version>.json       a shader pack: the game version's context, the versions it covers
    shaders/<game version>.nxshader   the pack itself (and .nxr, its recipes), uploaded by CI
    external/<Mod name>.json          a mod hosted by its author (not copied here)
```

Contributors write `mod.json` (with `author` and `license`, shown by the site and the emulator) and the files. `mod.json` may name the parameters for the add-ons list:
`"parameters": {"fps": {"label": {"en": "Frame rate", "fr": "Images par seconde"}, "unit": "fps"}}`. `tools/nxdb_build.py` derives the rest: build ids and versions
(`@nsobid-`, `@version`), parameters (`param`, live or not), the kind (patch, cheat, mod), sizes and SHA-256.

`mod.json` `"category"` classes a mod:

- `"fix"`: corrects a bug of the game, often one an emulator brings out (timing, a race the console never loses).
  NXEmu installs the fixes of the games in its library by itself, keeps them on, and keeps them out of the add-ons
  list unless the user shows them. A fix is on by default and has no parameters.
- `"enhancement"` (the default): anything the user chooses, such as a frame rate or a resolution.

In an `.nxpatch` header (NXEmu `patch_sets.h`), `@requires frame_step` or `@requires gpu_list_counts` names what a
file reads from the patch page (the build refuses a file that reads it without saying what), and `@keeps_shaders`
says its sets change no shader, render state or draw (a frame rate, a timing fix): NXEmu then keeps recording the
game's shaders while it is on.

Shader packs: put `<version>.nxshader` (and `<version>.nxr`) next to `shaders/<version>.json`. On main, CI uploads
them to the release `packs` under a name made of their hash and writes that link, size and SHA-256 into the
database: adding or changing a pack is a commit, nothing else. An entry may instead give `url`, `sha256` and `size`
for a pack hosted elsewhere. `context` is the
game version's identity as NXEmu computes it. A pack can cover several versions (`"versions": ["4.0.0", "4.0.1"]`):
NXEmu takes the pack covering the installed version, or else the pack of the nearest version, which still helps.

## External mods

A mod its author hosts (a translation, a graphics pack) is a link, never a copy. The emulator downloads the
author's archive, checks its size and SHA-256, and installs the files under `root` as a mod, in one click.

```json
{
    "name": "Mod name",
    "kind": "translation",
    "languages": ["fr"],
    "url": "https://github.com/author/mod/releases/download/v1.0/mod.zip",
    "format": "zip",
    "sha256": "...",
    "size": 12345,
    "root": "Mod name",
    "homepage": "https://github.com/author/mod",
    "versions": ["1.0.0", "1.2.1"],
    "author": "...",
    "description": "...",
    "permission": "how the author agreed to the link"
}
```

- `name` is the file name. `kind` is `mod` (default), `patch`, `cheat` or `translation`; a translation names its
  languages (two-letter codes), and the emulator puts the one for the interface language first.
- `versions` are the game versions the author supports, shown next to the installed version (empty: not stated).
- `root` is the folder in the archive that holds `exefs/`, `romfs/` or `cheats/` (empty: the archive root). Only
  those three folders are installed. A title ID in `root` must be the game's.
- `author` and `license` (or `permission`) are required, and the site and the emulator show both. `license` is the
  author's license for the mod itself; `"none"` means the author states none: NXDB only links to their public file
  and says so.
- Only zip archives for now. The link pins one file: when the author publishes a new one, update `url`, `sha256`
  and `size`. If the hash no longer matches, the emulator offers the homepage instead.

```
python tools/nxdb_build.py external [--write] [FILE...]
```

downloads each archive, checks size and hash, checks the paths, and reads the build ids of its patches
(`builds`). `--write` stores them; without it they must match.

## Output

```
python tools/nxdb_build.py build --revision N     dist/manifest.json, dist/nxdb.bin.zst, dist/payloads/<sha256>.zip, dist/site/
python tools/nxdb_build.py dump dist/nxdb.bin.zst [TITLEID]
```

`manifest.json` holds the SHA-256 of the core file and is signed (Ed25519, `tools/nxdb_sign.py`, no package needed):
CI signs it with the `NXDB_SIGNING_KEY` secret and publishes the database with the site, at
`https://fab918.github.io/nxdb/db/`. NXEmu refuses a manifest without a valid signature or of an older revision.

```
python tools/nxdb_sign.py keygen KEYFILE     a new key: the private key goes in the secret, the public key in NXEmu
```

`dist/site/index.html` is the site: one static page (`tools/site.html` with the database inlined) to browse NXDB and
write a contribution as a GitHub issue.

`nxdb.bin.zst` (format in `tools/nxdb_build.py`, ABI 1): a header, an index sorted by title id (16 bytes per game,
binary search), a string table, then one record per game. A mod is a stored zip named by its SHA-256.
