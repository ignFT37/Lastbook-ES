"""Aerial photos of mainland Portugal, added to the ones of Spain in derived/geo/aerial.sqlite (Lastbook ES).

  buildenv/python tools/fetch_aerial_pt.py --data <data folder with Spain's aerial.sqlite> --cache <folder for the blocks> [--workers 4]

Source: "Ortofotos 25 cm, Portugal Continental, 2025" (Direção-Geral do Território, CC BY 4.0), served as WMS with no conditions, 4000
pixels a side at most. So it is asked for in blocks of 8 x 8 zoom 14 tiles (2048 pixels, about 15 km), kept in --cache: run again, it
asks only for the ones missing (--only-fetch stops there). Each block is cut into tiles, and the zooms below are made from them, halving each
time, down to 9: PNOA's own picture has Portugal at 6 to 8. The colours are brought closer to PNOA's.

Where there is no photo the service paints white. There, along the border, Spain's photo (PNOA) shows; out at sea, the colour PNOA gives
the sea. Run it once on a fresh copy of Spain's file: the credit and the area in
its meta table are changed for both countries.
"""
import argparse, http.client, math, queue, sqlite3, threading, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import imagecodecs
import numpy as np

HOST = 'geo.dgterritorio.gov.pt'
PATH = ('/wms/ortos2025?service=WMS&version=1.3.0&request=GetMap&layers=Ortos2025-RGB&styles=&crs=EPSG:3857'
        '&bbox={0},{1},{2},{3}&width={4}&height={4}&format=image/jpeg')
UA = 'LastbookES-offline-map/1.0 (offline cache for a personal emergency map)'
W, S, E, N = -9.62, 36.90, -6.08, 42.20        # mainland Portugal
Z, SIDE, PX = 14, 8, 256                        # the finest zoom, and tiles on a side of a block
HALF = 20037508.342789244
SEA = (32, 26, 38)                               # PNOA's open sea
WHITE = 252                                      # a pixel with every channel at least this may be "no photo" (covered)
KEEP_Z = 8                                       # PNOA has a satellite picture of Portugal up to this zoom: it matches Spain's, so it stays
# DGT's photos are bluer and darker than PNOA's: over the strip along the border that both cover, red, green and blue average 89, 96 and
# 96 against 117, 107 and 74. A gamma for each brings them half way, which looks natural in towns, fields and water; black and white stay
TONE = [(255 * (np.arange(256) / 255) ** g).round().astype(np.uint8) for g in (0.86, 0.95, 1.12)]


def tile_xy(lon, lat, z):
    k = 2 ** z
    r = math.radians(lat)
    return int((lon + 180) / 360 * k), int((1 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2 * k)


def blocks():
    x0, y0 = tile_xy(W, N, Z)
    x1, y1 = tile_xy(E, S, Z)
    return [(bx, by) for by in range(y0 // SIDE, y1 // SIDE + 1) for bx in range(x0 // SIDE, x1 // SIDE + 1)]


def fetch(todo, done, cache):
    conn = None
    size = 2 * HALF / 2 ** Z * SIDE
    while True:
        try:
            bx, by = todo.get_nowait()
        except queue.Empty:
            return
        body, status = None, 0
        left, top = -HALF + bx * size, HALF - by * size
        for attempt in range(6):
            try:
                if conn is None:
                    conn = http.client.HTTPSConnection(HOST, timeout=120)
                conn.request('GET', PATH.format(left, top - size, left + size, top, SIDE * PX), headers={'User-Agent': UA})
                r = conn.getresponse()
                data = r.read()
                status = r.status
                if status == 200 and r.getheader('Content-Type', '').startswith('image/jpeg') and data[-2:] == b'\xff\xd9':
                    body = data
                    break
            except (OSError, http.client.HTTPException):
                conn = None
            time.sleep(3 * (attempt + 1))
        if body:
            tmp = cache / f'{bx}_{by}.tmp'
            tmp.write_bytes(body)
            tmp.replace(cache / f'{bx}_{by}.jpg')
        done.put((bx, by, body is not None, status))


def spread(squares):
    """The squares and the ones beside them, corners too."""
    p = np.pad(squares, 1)
    p = p[:, :-2] | p[:, 1:-1] | p[:, 2:]
    return p[:-2] | p[1:-1] | p[2:]


def covered(rgb):
    """True where there is a photo. The rest is white: the all-white 8 x 8 squares that join a wide white area or the edge of the block (a
    white roof does neither), and the squares beside them, where JPEG blurs the border."""
    white = (rgb >= WHITE).all(axis=2)
    n = rgb.shape[0] // 8
    empty = white.reshape(n, 8, n, 8).all(axis=(1, 3))
    if not empty.any():
        return np.ones(white.shape, bool)
    none = empty.reshape(n // 8, 8, n // 8, 8).all(axis=(1, 3)).repeat(8, 0).repeat(8, 1)
    none[[0, -1]], none[:, [0, -1]] = empty[[0, -1]], empty[:, [0, -1]]
    while True:
        more = spread(none) & empty
        if (more == none).all():
            return ~spread(none).repeat(8, 0).repeat(8, 1)
        none = more


def half(rgb, mask):
    """The four pixels of each square averaged, counting only the ones with a photo."""
    w = mask.astype(np.float32)[..., None]
    a = (rgb.astype(np.float32) * w).reshape(rgb.shape[0] // 2, 2, rgb.shape[1] // 2, 2, 3).sum(axis=(1, 3))
    n = w.reshape(rgb.shape[0] // 2, 2, rgb.shape[1] // 2, 2, 1).sum(axis=(1, 3))
    return np.where(n > 0, a / np.maximum(n, 1), 0).round().astype(np.uint8), n[..., 0] >= 2


def encode(rgb, quality):
    return imagecodecs.jpeg_encode(np.ascontiguousarray(rgb), level=quality)


def cut_up(cache, bx, by, quality):
    """A block's tiles at its four zooms, 14 to 11: [(z, x, y, jpeg, None, None)], or (z, x, y, None, pixels, mask) when part of the tile
    has no photo; and the last one, the whole block in one tile, as (pixels, mask) for the zooms below. None when it has no photo at all."""
    rgb = imagecodecs.jpeg_decode((cache / f'{bx}_{by}.jpg').read_bytes())[..., :3]
    mask = covered(rgb)
    if not mask.any():
        return [], None
    rgb = np.stack([TONE[c][rgb[..., c]] for c in range(3)], axis=2)
    out, z, side = [], Z, SIDE
    while True:
        for j in range(side):
            for i in range(side):
                cut = (slice(j * PX, (j + 1) * PX), slice(i * PX, (i + 1) * PX))
                x, y = bx * side + i, by * side + j
                if mask[cut].all():
                    out.append((z, x, y, encode(rgb[cut], quality), None, None))
                elif mask[cut].any():
                    out.append((z, x, y, None, rgb[cut].copy(), mask[cut].copy()))
        if side == 1:
            return out, (rgb, mask)
        rgb, mask = half(rgb, mask)
        z, side = z - 1, side // 2


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--data')
    ap.add_argument('--cache', required=True)
    ap.add_argument('--workers', type=int, default=4)
    ap.add_argument('--quality', type=int, default=80)
    ap.add_argument('--only-fetch', action='store_true')
    a = ap.parse_args()
    cache = Path(a.cache)
    cache.mkdir(parents=True, exist_ok=True)
    every = blocks()
    todo, done = queue.Queue(), queue.Queue()
    missing = [b for b in every if not (cache / f'{b[0]}_{b[1]}.jpg').is_file()]
    for b in missing:
        todo.put(b)
    print(f'{len(every)} blocks, {len(missing)} to fetch', flush=True)
    t0, bad = time.time(), []
    for _ in range(a.workers):
        threading.Thread(target=fetch, args=(todo, done, cache), daemon=True).start()
    for i in range(1, len(missing) + 1):
        bx, by, ok, status = done.get()
        if not ok:
            bad.append((bx, by, status))
        if i % 50 == 0 or i == len(missing):
            print(f'{i}/{len(missing)} blocks, {len(bad)} failed, {time.time() - t0:.0f} s', flush=True)
    if bad:
        raise SystemExit(f'{len(bad)} blocks failed, run it again: {bad[:5]}')
    if a.only_fetch:
        return

    db = sqlite3.connect(Path(a.data) / 'derived' / 'geo' / 'aerial.sqlite')
    db.execute('PRAGMA journal_mode=OFF')
    db.execute('PRAGMA synchronous=OFF')
    t0, written, mixed = time.time(), 0, 0

    def put(z, x, y, jpg, rgb, mask):
        nonlocal written, mixed
        if jpg is None:                         # part of it has no photo: Spain's, or the sea, shows there
            row = db.execute('SELECT jpg FROM tile WHERE z=? AND x=? AND y=?', (z, x, y)).fetchone()
            under = imagecodecs.jpeg_decode(row[0])[..., :3] if row else np.full((PX, PX, 3), SEA, np.uint8)
            jpg = encode(np.where(mask[..., None], rgb, under), a.quality)
            mixed += bool(row)
        db.execute('INSERT OR REPLACE INTO tile VALUES (?,?,?,?)', (z, x, y, jpg))
        db.execute('DELETE FROM miss WHERE z=? AND x=? AND y=?', (z, x, y))
        written += 1

    level = {}                                  # the blocks as one tile each, at zoom 11
    with ThreadPoolExecutor(a.workers) as pool:
        for i in range(0, len(every), 40):      # 40 at a time, not to hold them all
            for (bx, by), (tiles, top) in zip(every[i:i + 40], pool.map(lambda b: cut_up(cache, *b, a.quality), every[i:i + 40])):
                for tile in tiles:
                    put(*tile)
                if top:
                    level[(bx, by)] = top
    print(f'zooms {Z} to {Z - 3}: {written:,} tiles, {time.time() - t0:.0f} s', flush=True)
    for z in range(Z - 4, 5, -1):               # from here on, four tiles make one of the next zoom
        joined = {}
        for (x, y), (rgb, mask) in level.items():
            big = joined.setdefault((x // 2, y // 2), (np.zeros((2 * PX, 2 * PX, 3), np.uint8), np.zeros((2 * PX, 2 * PX), bool)))
            at = (slice(y % 2 * PX, (y % 2 + 1) * PX), slice(x % 2 * PX, (x % 2 + 1) * PX))
            big[0][at], big[1][at] = rgb, mask
        level = {k: half(*v) for k, v in joined.items()}
        n = 0
        for (x, y), (rgb, mask) in level.items():
            if z > KEEP_Z or not db.execute('SELECT 1 FROM tile WHERE z=? AND x=? AND y=?', (z, x, y)).fetchone():
                put(z, x, y, encode(rgb, a.quality) if mask.all() else None, rgb, mask)
                n += 1
        print(f'zoom {z}: {n:,} tiles', flush=True)
    db.executemany('INSERT OR REPLACE INTO meta VALUES (?,?)', [
        ('attribution', 'PNOA cedido por © Instituto Geográfico Nacional (CC BY 4.0); Ortofotos 2025 © Direção-Geral do Território (CC BY 4.0)'),
        ('area', 'Spain and mainland Portugal, zoom 6-14'), ('source_pt', 'DGT WMS ortos2025, layer Ortos2025-RGB'),
        ('built_pt', time.strftime('%Y-%m-%dT%H:%M:%S'))])
    db.commit()
    db.close()
    print(f'done: {written:,} tiles, {mixed:,} of them over a Spanish photo, {time.time() - t0:.0f} s', flush=True)


if __name__ == '__main__':
    main()
