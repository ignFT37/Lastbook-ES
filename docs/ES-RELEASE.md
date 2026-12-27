# Lastbook ES-PT: building the Windows app and its release

`LastbookES.exe` is Lastbook's Windows app built from this tree. It sits beside the official Lastbook without sharing its settings
(`%APPDATA%\LastbookES`) or its library (`%LOCALAPPDATA%\LastbookES\LastbookData`). On first run it downloads what it needs:

| What | From | Pinned by |
|---|---|---|
| Small library (7.2 GB) | the official download site | size and SHA-256 in the manifest the app carries |
| The map of Spain and mainland Portugal (7.0 GB, in 4 parts), of all of Spain (5.9 GB, in 3) or of one community (50 MB to 1.9 GB) | assets of this fork's GitHub releases | size and SHA-256 in the same manifest |
| Local AI, Gemma 4 E4B (4.8 GB), optional | Hugging Face, at a fixed revision | size and SHA-256 |

People get it with `Lastbook-ES-PT-<version>-Setup.exe` (step 7 below).

Spain's and Portugal's own documents (`derived/spain-library`) travel inside the app: setup puts them into every library it installs,
and a library installed by an earlier version gets them the next time the app starts
(`engine/setup/spain.py`). Setup reaches only the hosts in `engine/setup/download.py`: the official site, Hugging Face, `github.com`
and the two hosts GitHub redirects release downloads to. `engine/setup/roots.pem` holds the only certificates it trusts.

## Build, in order

1. **Map data** (reads a data folder, writes the zips, every file under GitHub's 2 GiB limit, and `regions.json`):
   `python tools/build_es_regions.py --data <data folder> --out <release folder> [--regions ES]`
   Each zip is a map set (`docs/SETUP-API.md`, State maps). `ES-PT` is Spain and mainland Portugal, the one setup has chosen already, and `ES`
   all of Spain: their zips are over the limit, so they are cut into `Lastbook-Map-ES-PT.zip.001`, `.002`... The other 19 hold all of Spain
   at low zoom plus everything inside the community's box (`docs/regions-es-proposed.json`). All have aerial photos, terrain, buildings,
   water and addresses (`derived/geo/addresses/ES.sqlite`, and `PT.sqlite`). A map set that has not changed is not built again: its release
   keeps serving it. `ES-PT` needs a data folder of its own, with both countries ("Portugal's data", below); the rest, one with Spain only.
2. **Spanish documents**: `python tools/es_library.py --export derived/spain-library --files <folder with the official PDFs>`
3. **Small pack entry**: `derived/release/manifest-v1.json`, `{"version": 1, "packs": [<the "small" entry of the official app's manifest>]}`.
4. **The runner of the local AI**: a folder with `lastbook-llm.exe`, its DLLs and a `SHA256SUMS.txt` that matches them. The official app's
   files are signed after its sums are made, so check their signatures and make the sums again from the files you will ship.
5. **The app** (Git Bash, CPython 3.14.10 or later from the PSF's NuGet package, `packaging/requirements_app.txt` installed):

   ```bash
   PY=/c/path/to/python.exe OUT='C:\path\to\build-app' LLM='C:\path\to\runner' \
   MAPS_FROM='C:\path\to\release folder' MAPS_BASE='https://github.com/<owner>/<repo>/releases/download/<tag>' \
   SPAIN_MAP_FROM='C:\path\to\another folder' SPAIN_MAP_BASE='https://github.com/<owner>/<repo>/releases/download/<other tag>' \
   IBERIA_MAP_FROM='C:\path\to\a third folder' IBERIA_MAP_BASE='https://github.com/<owner>/<repo>/releases/download/<this tag>' \
   SPAIN_LIBRARY='C:\path\to\derived\spain-library' APP_NAME=LastbookES APP_TITLE='Lastbook ES-PT' \
   bash packaging/build_app_windows.sh
   ```

   It stops if a package scan fails, if the TLS roots do not verify every host, or if a manifest address is not on the allowed hosts.
   `SPAIN_MAP_*` and `IBERIA_MAP_*` are for maps that are in other releases than the communities' (the communities in v1.0.1, all of Spain in
   v1.1.0, Spain and Portugal in v1.2.0).
   `OUT\manifest-v1.json` is the manifest to publish: the app's own without the maps in parts.
6. **Checks**: `python app/tests/test_setup.py` and `python packaging/check_tls_roots.py`.
7. **The installer** (the same Python, and llvm-mingw's clang for its front, as in `packaging/llm/build_llm_windows.sh`):

   ```bash
   PY=/c/path/to/python.exe DIST='C:\path\to\build-app\dist\LastbookES' OUT='C:\path\to\build-setup' \
   CLANG='C:\path\to\llvm-mingw-20261020-ucrt-x86_64\bin\clang.exe' bash packaging/build_setup_windows.sh
   ```

   It makes `OUT\Lastbook-ES-PT-<version>-Setup.exe`. It installs for this user only, with no administrator prompt, into
   `%LOCALAPPDATA%\Programs\LastbookES`, with its own Start menu shortcut, Apps & features entry (`HKCU\...\Uninstall\LastbookES`) and
   uninstaller (`Uninstall Lastbook ES-PT.exe`), so the official Lastbook is never touched. The names and the version come from
   `packaging/lastbook_setup.py`. The version is Lastbook ES-PT's own (the release tag without its "v"; 1.1.11 in v1.0.0, which still
   checked the official site): About's "Check for updates" (`engine/update.py`) reads `app-v1.json` from this fork's latest release.

## Portugal's data

The folder for `ES-PT` holds only `derived/geo/`. Its sources go apart from Spain's: a folder with the 19 Spanish extracts and Portugal's
(`portugal-latest-free.gpkg.zip`, from Geofabrik; its Madeira and Azores are left out by every tool). In this order:

1. `tools/build_map_es.py` with that folder, `--names` and `--as-of "2026-11-17 in Spain and 2026-12-25 in Portugal"`; then
   `tools/build_osm_extra_es.py` and `tools/build_osm_heights.py` with the `.osm.pbf` of both countries.
2. `tools/build_addresses_pt.py` for `addresses/PT.sqlite` (Overture's rows from the Portuguese statistics office, and OpenStreetMap's);
   `ES.sqlite` is the same file as Spain's folder has.
3. `tools/build_places_es.py`, and again with `--country PT`; then `tools/build_water_es.py`, which asks the places what is near.
4. `tools/build_terrain.py --layout copernicus`, with the DEM cells of the whole peninsula.
5. `tools/fetch_aerial_pt.py`, on a copy of Spain's `aerial.sqlite`.

## Publish

Upload `Lastbook-ES-PT-<version>-Setup.exe` and the new map files (`Lastbook-Map-ES*.zip*`) as assets of the release their base names. Each
file's name, size and SHA-256 is in the manifest inside the app, so a map that changes needs a new build (of the app and the installer).
`OUT\manifest-v1.json` goes to the release too: setup reads the latest release's copy once when it opens online, and it can add maps but
never change a pinned one. Never publish the one inside the app instead: 1.0.1 and 1.0.2 would offer the map in parts, which they cannot
unpack. A `SHA256SUMS.txt` of every asset lets people check their download.
Every release also carries `app-v1.json`, which the update check reads (display information only, nothing is downloaded):
`{"version": 1, "published": "<date>", "windows": {"version": "<version>", "min_os": "10.0"}}`. Map zips that have not changed need no
new upload: the manifest may keep pointing at an earlier release's assets, which are never deleted.

## Try it with no internet

Put the Small zip and the map's zip (or all its parts), named as in the manifest, in `%LOCALAPPDATA%\LastbookES` of a profile with no library
(`APPDATA` and `LOCALAPPDATA` may be set to empty folders for the test). Setup lists them as files already on the computer, checks their
SHA-256 and installs them without downloading.
