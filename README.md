# NXDB

Mods, patches, cheats and shader packs for NXEmu, compiled into one small file the emulator downloads.

## Layout

```
games/<TITLEID> <Game name>/
    game.json                         optional: {"name": "..."}
    mods/<Mod name>/                  same layout as nxemu-switch-mods
        mod.json, LICENSE
        exefs/<name>.nxpatch | .pchtxt | .ips
        cheats/<build id>.txt
    shaders/<game version>.json       a shader pack: links, hashes, the game version's context
```

Contributors write `mod.json` and the files. `mod.json` may name the parameters for the add-ons list:
`"parameters": {"fps": {"label": {"en": "Frame rate", "fr": "Images par seconde"}, "unit": "fps"}}`. `tools/nxdb_build.py` derives the rest: build ids and versions
(`@nsobid-`, `@version`), parameters (`param`, live or not), the kind (patch, cheat, mod), sizes and SHA-256.

Shader packs (`.nxshader`, `.nxr`) are not in git: the entry gives their URL, size and SHA-256. `context` is the
game version's identity as NXEmu computes it; the emulator takes only the pack of the version it runs.

## Output

```
python tools/nxdb_build.py build --revision N     dist/manifest.json, dist/nxdb.bin.zst, dist/payloads/<sha256>.zip
python tools/nxdb_build.py dump dist/nxdb.bin.zst [TITLEID]
```

`nxdb.bin.zst` (format in `tools/nxdb_build.py`, ABI 1): a header, an index sorted by title id (16 bytes per game,
binary search), a string table, then one record per game. A mod is a stored zip named by its SHA-256.
