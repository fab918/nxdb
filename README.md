<p align="center">
  <img src="docs/nxdb.png" alt="NXDB" width="900">
</p>

<p align="center">
  <a href="https://github.com/fab918/nxdb/actions/workflows/build.yml"><img alt="CI" src="https://github.com/fab918/nxdb/actions/workflows/build.yml/badge.svg?branch=main" height="20" align="top"></a>
  <a href="https://fab918.github.io/nxdb/"><img alt="Browse NXDB" src="https://img.shields.io/badge/browse-fab918.github.io%2Fnxdb-0aa5e8" height="20" align="top"></a>
</p>

Mods, patches, cheats and shader packs for NXEmu, with a compact emulator database and separate language files.

## Layout

```
games/<TITLEID> <Game name>/
    game.json                         optional: display name, game metadata and editorial links
    text/<language>.json             optional: title, synopsis, notes and add-on descriptions for one language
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

Each add-on has a kind, which says how NXEmu handles it:

| Kind | What | NXEmu |
| --- | --- | --- |
| Fix | `"category": "fix"`: a bug of the game | installed by itself, **on** |
| Patch | `exefs/` patches (`.nxpatch`, `.ips`, `.pchtxt`) | installed by itself, off until turned on |
| Cheats | `cheats/<build id>.txt` | installed by itself, off until turned on |
| Translation | RomFS files with `"kind": "translation"` and `"languages"` | installed by itself in the interface language, off |
| Mod | RomFS files or replaced modules | installed when the user asks |

`"tags"` says what a patch, a mod or cheats do, shown after the kind ("Patch · Frame rate"): `fps` (frame rate),
`resolution`, `aa` (anti-aliasing off or changed), `graphics` (fog, shadows, LOD), `camera` (field of view),
`ui`, `gameplay`, `performance`. Only fixes are on by default; `"enabled_by_default": true` makes an exception.
External entries take `tags` too.

`mod.json` `"category"` classes a mod:

- `"fix"`: corrects a bug of the game, often one an emulator brings out (timing, a race the console never loses).
  NXEmu installs the fixes of the games in its library by itself, keeps them on, and keeps them out of the add-ons
  list unless the user shows them. A fix is on by default and has no parameters.
- `"enhancement"` (the default): anything the user chooses, such as a frame rate or a resolution.

In an `.nxpatch` header (NXEmu `patch_sets.h`), `@requires frame_step` or `@requires gpu_list_counts` names what a
file reads from the patch page (the build refuses a file that reads it without saying what).

Shader recording: NXEmu records the shaders a game compiles to build its shader packs, and stops while a mod that
changes them is on, so that a pack only holds the game's own shaders. By default:

- cheats and code patches (`.nxpatch`, `.ips`, `.pchtxt`) keep the recording on: a frame rate, a timing fix or
  infinite health leaves the shaders alone;
- an `.nxpatch` whose header says `@changes_shaders` (a resolution, a render change), a replaced module (`exefs/main`,
  `subsdk*`...) and RomFS files stop it.

`mod.json` `"shader_capture"` overrides this for the whole mod: `"keep"` for a mod whose files change no shader (a
translation, a font: the RomFS files then keep the recording on), `"off"` for cheats or patches that change the
graphics. `@keeps_shaders` is still accepted and changes nothing.

Shader packs: put `<version>.nxshader` (and `<version>.nxr`) next to `shaders/<version>.json`. On main, CI uploads
them to the release `packs` under a name made of their hash and writes that link, size and SHA-256 into the
database: adding or changing a pack is a commit, nothing else. An entry may instead give `url`, `sha256` and `size`
for a pack hosted elsewhere. `context` is the
game version's identity as NXEmu computes it. A pack can cover several versions (`"versions": ["4.0.0", "4.0.1"]`):
NXEmu takes the pack covering the installed version, or else the pack of the nearest version, which still helps.

## Game information

`game.json` may set `name` and provide `metadata` for the catalogue website. Put long editorial copy in one
`text/<language>.json` per language with `title`, `description`, `notes` or `addon_descriptions`. Add-on descriptions are
keyed by add-on name (by JSON filename stem for shader packs). Existing plain text or language maps in `game.json`
still work. Define each text once per language and provide English for fallback. A missing localized title uses the
game's canonical name if there is no English override. Each entry in `facts` has a `label`, `value`
and `source`. Labels and values support the same localization. Put each URL used by several fields in `metadata.sources`
and use its ID as the `source` value. A direct HTTPS URL also works. Use facts for general details such as release
date and developer.

`genres` has `ids` and `source`. Pick distinct IDs from the catalogue vocabulary, currently `action_adventure`,
`racing` and `role_playing`. The website translates the labels. `player_modes` describes Switch play with one
`source` and the optional fields `solo`, `local_same_system`, `local_wireless` and `online`. Use `true` to mark a
supported mode, `false` for an unavailable mode, and omit unknown modes. Multiplayer modes can also use an inclusive
range such as `"online": [2, 12]` for the total number of human players in a match.

`age_ratings` carry a `system`, `rating` and `source`. `ratings` carry a `provider`, `score`, `scale` and `source`.
Each `playtimes` dataset holds one `provider` and `source` with an `estimates` object keyed by `main_story`,
`main_and_extras` or `completionist`. The values are minutes. `provider_url` links to the provider when the figures
come from a dated secondary source. `metadata.languages` can declare `text` and `voice` separately, each with BCP 47
`codes` and a `source`. `addon_descriptions` gives localized website descriptions keyed by add-on name.

`render_profile` describes the game’s original rendering for the platform listed on the page. Put a `source`
alongside each `value`. `pixel_art` uses a boolean and `target_fps` a positive integer. The other fields accept
plain or localized text: `engine`, `graphics_api`, `art_style`, `antialiasing`, `upscaler`,
`docked_resolution` and `handheld_resolution`. Omit unknown fields. These entries are references for comparing
NxEmu’s output with console behavior.

`resources` lists links for visitors to consult on the website. Each needs a `name`, `kind` and HTTPS `url`.
Supply a `description` there or in the language files under `addon_descriptions`. Add `author`, `versions` and the
16-digit `build_ids` when established by the source. Use `external/`
for packages NXEmu can download and install. The website keeps its metadata and reference links outside the
binary database used by NXEmu.

Give new add-ons stable IDs in `game.json`, for example `"addon_ids": {"mod": {"Dynamic FPS": "dynamic-fps"}}`.
The groups are `mod` (internal packages), `external`, `shader` and `resource`. Shader keys use the JSON
filename stem. IDs are unique within each game. When renaming an add-on, change the name in the mapping and
keep its ID. Existing entries without an explicit ID get a deterministic `legacy-…` ID based on their group and
name. Preserve that assigned ID explicitly before renaming a published legacy entry.

The website opens in English and remembers the visitor’s language choice. Its interface strings live in
`tools/site_locales.json`. Use matching locale keys in catalogue entries, including `zh-Hans` and `zh-Hant`.
The site build keeps only the game list in `index.html` (names, add-on kinds, search words) and writes each game's
details, with their text in every language, to `site/games/`; the page loads them when the game is opened. Interface
strings go to one `site/i18n/` file per language: the browser loads English for fallback and fetches another
language when selected. Logos go to `site/assets/`. Every file name carries its hash, so they can be cached for good.
Keep these folders next to `index.html` when opening the generated site locally. The list initially shows 40 results and progressively displays more.
Game icons and overview banners load from [Nlib by Title ID](https://api.nlib.cc/nx#media). Missing icons use a
generic icon, and unavailable banners are hidden. NXDB stores no game artwork files or individual artwork URLs.
In `game.json`, `metadata.videos` can link one official trailer and one gameplay video using their YouTube IDs
under `trailer` and `gameplay`. The site translates both link labels.
The [HowLongToBeat icon](https://github.com/Lacro59/playnite-howlongtobeat-plugin/blob/master/source/Resources/hltb.png)
identifies links to the playtime provider.
Age-rating marks come from the [PEGI labels guide](https://pegi.info/what-do-the-labels-mean) and the
[ESRB ratings guide](https://www.esrb.org/ratings-guide/).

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
- `format` is `zip` (the default) or `7z`; the build checks the archive's signature against it. Checking a 7z entry
  needs 7-Zip on the PATH (`7zz` or `7z`). The link pins one file: when the author publishes a new one, update `url`, `sha256`
  and `size`. If the hash no longer matches, the emulator offers the homepage instead.

```
python tools/nxdb_build.py external [--write] [FILE...]
```

downloads each archive, checks size and hash, checks the paths, and reads the build ids of its patches
(`builds`). `--write` stores them; without it they must match.

## Output

```
python tools/nxdb_build.py build --revision N
python tools/nxdb_build.py dump dist/nxdb.bin.zst [TITLEID]
```

`manifest.json` holds the size and SHA-256 of the core file, the text index and each locale file. It is
signed with Ed25519 (`tools/nxdb_sign.py`, no package needed):
CI signs it with the `NXDB_SIGNING_KEY` secret and publishes the database with the site, at
`https://fab918.github.io/nxdb/db/`. NXEmu refuses a manifest without a valid signature or of an older revision.

`dist/nxdb-text-<language>.json` contains UTF-8 editorial text keyed by 16-digit uppercase hexadecimal Title ID.
Each game can have a `title`, `description`, `notes` and an `addons` object mapping add-on IDs to descriptions.
Read a requested locale over English field by field, including each add-on description. Missing entries use
the English value when available. `dist/nxdb-text-index.json` maps each game's add-on IDs to the source kind
and name, or to the context and versions for shaders. The index and locale files carry their own text
`format` and the manifest's `revision`. Verify their size, SHA-256 and revision using the signed manifest.
Pages and tagged releases use the same filenames. The current NxEmu client consumes the binary and payloads.

```
python tools/nxdb_sign.py keygen KEYFILE     a new key: the private key goes in the secret, the public key in NXEmu
```

`dist/site/index.html` is the static entry point for browsing NXDB and preparing GitHub issues. The generated
`dist/site/games/`, `dist/site/i18n/` and `dist/site/assets/` files supply each game's details, the interface
strings and the logos.

`nxdb.bin.zst` (format in `tools/nxdb_build.py`, ABI 2): a header, an index sorted by title id (16 bytes per game,
binary search), a string table, then one record per game. A mod is a deflated zip named by its SHA-256.
