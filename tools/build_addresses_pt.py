"""Portuguese street addresses for address search: derived/geo/addresses/PT.sqlite, from Overture Maps and OpenStreetMap (Lastbook ES).

  buildenv/python tools/build_addresses_pt.py --out <data>/derived/geo/addresses/PT.sqlite --overture <sources>/pt/direcciones.parquet
        --gpkg <sources>/pt/osm/gpkg/portugal/portugal.gpkg --pbf <sources>/pt/osm/portugal-latest.osm.pbf

--overture is Overture's address theme for Portugal: with DuckDB, COPY (SELECT number, unit, street, postcode, address_levels, sources,
ST_Y(geometry) lat, ST_X(geometry) lon FROM the release's parquet files WHERE country = 'PT') TO the file. Its 5.4 million rows are the
dwellings of mainland Portugal in the address file of its statistics office (INE, CC BY 4.0, via OpenAddresses): one row a flat, no shops
or offices, street names in capitals, shortened as the post office does and with few articles or accents ("TV CARVALHO"). So:
- one row is kept for each number, street and postcode, at the middle of its flats' points (a few are misplaced);
- addresses tagged in OpenStreetMap (ODbL) that INE does not have are added: that is where most shops and public buildings are;
- the street is shown as the OpenStreetMap road of that name beside it is written ("Travessa do Carvalho"), or else with its words
  completed; the key is engine.address_search.pt_street(), the same function the search runs on what people type;
- the municipality comes from OpenStreetMap's boundaries, for the towns whose postal name is not the municipality's (Mem Martins, Sintra).
Same table as ES.sqlite, with the columns area (the municipality, when it is not the town) and src (what the search credits). Rows without a
number are left out. Also writes postcode(zip, city, state, lat, lon, n): the centre of each whole postcode and of each four-digit one.
"""
import argparse, math, re, sqlite3, sys, time
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

import duckdb
import osmium

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from engine.address_search import (ES_STOP, PT_ABBR, PT_NAMES, PT_ROADS, PT_STOP, PT_TITLES, PT_TYPES, ROMAN, es_fold,  # noqa: E402
                                   pt_street, pt_words)
from tools.build_map_es import atlantic, gpkg_parts  # noqa: E402

INE, OSM = 'Overture Maps (INE, Portugal)', 'OpenStreetMap'
SMALL = {'de', 'da', 'do', 'das', 'dos', 'e', 'a', 'o', 'as', 'os', 'em', 'no', 'na', 'nos', 'nas', 'ao', 'aos', 'à', 'às'}
SHOWN = {'s': 'S.', 'd': 'D.', 'n': 'N.', 'sto': 'Santo', 'sta': 'Santa', 'nsa': 'Nossa', 'sra': 'Senhora', 'sr': 'Senhor', 'srs': 'Senhores',
         'inf': 'Infante', 'visc': 'Visconde', 'mq': 'Marquês', 'dq': 'Duque', 'qta': 'Quinta', 'pq': 'Parque', 'br': 'Bairro',
         'urb': 'Urbanização', 'csl': 'Casal', 'mte': 'Monte'}
CELL_Y, CELL_X = 500, 400      # cells of 0.002 by 0.0025 degrees, about 220 m


def cell(lat, lon):
    return int(lat * CELL_Y), int(lon * CELL_X)


def around(grid, lat, lon):
    y, x = cell(lat, lon)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            yield from grid.get((y + dy, x + dx), ())


def number(text):
    """(number, letter) of a house number, or None: '12', '12 A', '12-A' and '12 DTO' are 12, A, A and none; '10-14' is 10 with '-14'."""
    text = re.sub(r'[.:º°ª]+', ' ', es_fold(text)).upper().strip()
    text = re.sub(r'^(?:N|NR|NO|NUM|NUMERO|PORTA)\s*(?=\d)', '', text)
    m = re.match(r'(?:LT|LOTE)\s*(\d{1,4})(?:\s?-?\s?([A-Z])\b)?', text)
    if m:
        return 'LT ' + str(int(m[1])), m[2] or ''
    m = re.fullmatch(r'0*(\d{1,4})\s*[-/]\s*(\d{1,4})', text)
    if m:
        return m[1], '-' + m[2]
    m = re.match(r'0*(\d{1,4})(?!\d)(?:\s?-?\s?([A-Z])\b)?', text)
    return (m[1], m[2] or '') if m else None


def title(text):
    """'VILA NOVA DE GAIA' -> 'Vila Nova de Gaia'; 'AGUALVA-CACÉM' -> 'Agualva-Cacém'."""
    out = []
    for i, word in enumerate(text.split()):
        low = word.lower()
        if i and low in SMALL:
            out.append(low)
        elif len(word) <= 5 and ROMAN.fullmatch(word):
            out.append(word)
        else:
            out.append(re.sub(r"(^|[-'(/])(\w)", lambda m: m[1] + m[2].upper(), low))
    return ' '.join(out)


def town_name(town):
    """The postal town as people write it. The post office tells namesakes apart with the municipality's three letters, 'MOIMENTA CNF' for the
    one in Cinfães: they go, for the municipality is shown anyway. A real last word follows a preposition ('PONTE DE SOR') or is one of these."""
    words = town.split()
    if len(words) > 1 and re.fullmatch('[A-Z]{3}', words[-1]) and words[-2] not in ('DE', 'DO', 'DA', 'DOS', 'DAS') \
            and words[-1] not in ('VIA', 'BOA', 'REI') and town != 'VILA MOU':
        words.pop()
    return title(' '.join(words))


def spelled(street):
    """INE's 'R DR JOSÉ FALCÃO' as 'Rua Doutor José Falcão', for streets with no OpenStreetMap road beside them."""
    street = re.sub(r'\b(\d{1,2})-(JAN|FEV|MAR|ABR|MAI|JUN|JUL|AGO|SET|OUT|NOV|DEZ)\b', lambda m: ' '.join(pt_words(m[0])).upper(), street)
    words = street.split()
    first = es_fold(words[0])
    if first in PT_ROADS and len(words) > 1:
        words = PT_ROADS[first].upper().split() + words[1:]
    elif first in PT_TYPES and len(words) > 1:
        kind = PT_TYPES[first]
        words[0] = PT_NAMES.get(kind, kind).upper()
    out = [words[0]]
    for word in words[1:]:
        low = es_fold(word)
        out.append((PT_TITLES.get(low) or (SHOWN.get(low) if len(words) > 2 else '') or word).upper())
    return title(' '.join(out)).replace('S. Senhora', 'Senhora')


def damaged(street):
    """INE's file turned every 'sta' and 'sto' into 'santa' and 'santo': 9 DE AGOSANTO, EVANGELISANTA. Put them back inside words."""
    return re.sub(r'(?<=[A-ZÀ-Ý])(?<!\bMON)SANT([AO])(?![A-ZÀ-Ý])', r'ST\1', street)


def roads(gpkg):
    """OpenStreetMap's street names: (names, their (type, key), {cell: set of names' indexes}), every road noted in each cell it crosses."""
    db = sqlite3.connect(f'file:{gpkg}?mode=ro', uri=True)
    ids, grid = {}, defaultdict(set)
    step = 0.0008
    for geom, name in db.execute("SELECT geom, name FROM gis_osm_roads_free WHERE name IS NOT NULL AND name <> ''"):
        parts = gpkg_parts(geom)
        if atlantic(parts[0][0], parts[0][1]):
            continue
        k = ids.setdefault(name.strip(), len(ids))
        for flat in parts:
            x0, y0 = flat[0], flat[1]
            grid[cell(y0, x0)].add(k)
            for i in range(2, len(flat), 2):
                x, y = flat[i], flat[i + 1]
                n = int(max(abs(x - x0), abs(y - y0)) / step) + 1
                for j in range(1, n + 1):
                    grid[cell(y0 + (y - y0) * j / n, x0 + (x - x0) * j / n)].add(k)
                x0, y0 = x, y
    db.close()
    names = list(ids)
    return names, [pt_street(n) for n in names], grid


def osm_addresses(pbf):
    """(street, house number, postcode, town, lat, lon) of every node and closed way tagged with a street and a number."""
    fp = (osmium.FileProcessor(pbf, osmium.osm.NODE | osmium.osm.WAY).with_locations('flex_mem')
          .with_filter(osmium.filter.KeyFilter('addr:housenumber')))
    for o in fp:
        tags = o.tags
        street = (tags.get('addr:street') or '').strip()
        if not street:
            continue
        if o.is_node():
            lat, lon = o.location.lat, o.location.lon
        else:
            try:
                points = [(n.lat, n.lon) for n in o.nodes]
            except osmium.InvalidLocationError:
                continue
            if not points:
                continue
            lat, lon = sum(p[0] for p in points) / len(points), sum(p[1] for p in points) / len(points)
        if not atlantic(lon, lat):
            yield street, tags['addr:housenumber'], (tags.get('addr:postcode') or '').strip(), (tags.get('addr:city') or '').strip(), lat, lon


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--out', required=True, help='derived/geo/addresses/PT.sqlite in the data folder')
    ap.add_argument('--overture', required=True)
    ap.add_argument('--gpkg', required=True)
    ap.add_argument('--pbf', required=True)
    ap.add_argument('--release', default='2026-12-16.0', help='of Overture, for the credit')
    a = ap.parse_args()
    t0 = time.time()

    def log(*what):
        print(f'{time.time() - t0:4.0f} s', *what, flush=True)

    duck = duckdb.connect()
    duck.execute('INSTALL spatial; LOAD spatial; SET threads=4')
    ine = duck.execute('''SELECT upper(trim(street)), upper(trim(number)), trim(postcode), upper(coalesce(trim(address_levels[1].value), '')),
                                 median(lat), median(lon)
                          FROM read_parquet(?) WHERE street IS NOT NULL AND number IS NOT NULL GROUP BY 1, 2, 3, 4 ORDER BY 3, 1, 2''',
                       [a.overture]).fetchall()
    log(f'{len(ine):,} different addresses from INE')
    names, keys, grid = roads(a.gpkg)
    log(f'{len(names):,} street names from OpenStreetMap')
    key_of = lru_cache(maxsize=None)(pt_street)
    town_key = lru_cache(maxsize=None)(lambda town: ' '.join(re.findall(r'[a-z0-9]+', es_fold(town))))
    name_of = lru_cache(maxsize=None)(town_name)
    show = lru_cache(maxsize=None)(spelled)
    hits = Counter()

    def shown(street, kind, key, lat, lon):
        """The street as the OpenStreetMap road beside it with the same type and key writes it, the closest to these words."""
        typed = set(pt_words(street))
        near = [names[k] for k in set(around(grid, lat, lon)) if keys[k] == (kind, key)]
        hits['road' if near else 'none'] += 1
        return min(near, key=lambda n: (-len(typed & set(pt_words(n))), len(n), n)) if near else show(street)

    rows, seen, shown_at = [], set(), {}
    town_of, cells = {}, defaultdict(Counter)
    centres, centres4 = {}, {}
    for street, text, zip_code, town, lat, lon in ine:
        num = number(text)
        street = damaged(street)
        kind, key = key_of(street)
        if not num or not key or (num, kind, key, zip_code) in seen:
            continue
        seen.add((num, kind, key, zip_code))
        if (street, zip_code) not in shown_at:
            shown_at[(street, zip_code)] = shown(street, kind, key, lat, lon)
        town = name_of(town)
        rows.append([*num, shown_at[(street, zip_code)], key, kind, town, zip_code, lat, lon, INE])
        town_of.setdefault(zip_code, town)
        cells[cell(lat, lon)][town] += 1
        for table, code in ((centres, zip_code), (centres4, zip_code[:4])):
            c = table.setdefault(code, [0, 0.0, 0.0, Counter()])
            c[0] += 1
            c[1] += lat
            c[2] += lon
            c[3][town] += 1
    log(f'{len(rows):,} with a number; {hits["road"]:,} of {sum(hits.values()):,} streets named as in OpenStreetMap')
    n_ine = len(rows)

    index = defaultdict(list)      # the ones INE has: an OSM address with the same number and street within 500 m is the same
    for r in rows:
        index[(r[0], r[3])].append((r[7], r[8], r[1]))
    looked = 0
    for street, text, zip_code, city, lat, lon in osm_addresses(a.pbf):
        looked += 1
        kind, key = key_of(street)
        if not key or not kind and len(key) < 4:
            continue
        if not re.fullmatch(r'\d{4}-\d{3}', zip_code):
            if re.fullmatch(r'\d{5}', zip_code):
                continue      # Spain's, across the border
            zip_code = ''
        for one in re.split(r'\s*[;,]\s*', text)[:6]:
            num = number(one)
            if not num:
                continue
            same = index[(num[0], key)]
            if any(unit[:1] == num[1][:1] and abs(la - lat) < 0.0045 and abs(lo - lon) < 0.0058 for la, lo, unit in same):
                continue
            same.append((lat, lon, num[1]))
            town = town_of.get(zip_code, '')
            if not town:
                near = Counter(centres4[zip_code[:4]][3]) if zip_code[:4] in centres4 and not city else Counter()
                y, x = cell(lat, lon)
                for reach in range(0, 5):
                    if near:
                        break
                    for dy in range(-reach, reach + 1):
                        for dx in range(-reach, reach + 1):
                            near.update(cells.get((y + dy, x + dx), {}))
                town = near.most_common(1)[0][0] if near else city
            name = street if not street.isupper() and pt_words(street)[0] in PT_TYPES.values() else shown(street.upper(), kind, key, lat, lon)
            rows.append([*num, name, key, kind, town, zip_code, lat, lon, OSM])
    log(f'{len(rows) - n_ine:,} more from the {looked:,} of OpenStreetMap')

    # the municipality each address is in; an OSM address in none of Portugal's is across the border
    duck.execute('CREATE TABLE pt(i INTEGER, lat DOUBLE, lon DOUBLE)')
    points, at = [], {}
    for i, r in enumerate(rows):
        spot = (round(r[7], 3), round(r[8], 3))      # about 100 m
        if spot not in at:
            at[spot] = len(points)
            points.append((len(points), *spot))
    import numpy as np
    arr = np.array(points)
    duck.register('spots', {'i': arr[:, 0].astype(np.int32), 'lat': arr[:, 1], 'lon': arr[:, 2]})
    inside = dict(duck.execute(f'''SELECT s.i, any_value(m.name) FROM spots s JOIN
        (SELECT name, geom FROM ST_Read('{Path(a.gpkg).as_posix()}', layer='gis_osm_adminareas_a_free') WHERE fclass = 'admin_level7') m
        ON ST_Contains(m.geom, ST_Point(s.lon, s.lat)) GROUP BY 1''').fetchall())
    log(f'{len(points):,} spots, {len(inside):,} of them in {len(set(inside.values()))} municipalities')

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix('.tmp')
    tmp.unlink(missing_ok=True)
    db = sqlite3.connect(tmp)
    db.executescript('PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-300000;'
                     'CREATE TABLE addr(num TEXT, unit TEXT, street TEXT, norm TEXT, kind TEXT, city TEXT, cnorm TEXT, state TEXT, zip TEXT,'
                     ' lat REAL, lon REAL, area TEXT, src TEXT);'
                     'CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);'
                     'CREATE TABLE postcode(zip TEXT PRIMARY KEY, city TEXT, state TEXT, lat REAL, lon REAL, n INTEGER);')
    done, count = [], Counter()
    for num, unit, street, key, kind, town, zip_code, lat, lon, src in rows:
        area = inside.get(at[(round(lat, 3), round(lon, 3))], '')
        if src == OSM and not area:
            continue
        town = town or area
        if town_key(area) == town_key(town):
            area = ''
        done.append((num, unit, street, key, kind, town, town_key(town), 'PT', zip_code, round(lat, 6), round(lon, 6), area, src))
        count[src] += 1
    done.sort(key=lambda r: (r[3], r[0]))      # rows of one street and number together: the search reads them from few pages
    db.executemany('INSERT INTO addr VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', done)
    db.execute('CREATE INDEX addr_norm ON addr(norm, num)')
    db.executemany('INSERT INTO postcode VALUES (?,?,?,?,?,?)',
                   [(z, c[3].most_common(1)[0][0], 'PT', round(c[1] / c[0], 6), round(c[2] / c[0], 6), c[0])
                    for table in (centres4, centres) for z, c in sorted(table.items())])
    lats, lons = [r[9] for r in done], [r[10] for r in done]
    db.executemany('INSERT INTO meta VALUES (?,?)', [
        ('country', 'PT'), ('bbox', f'{min(lons):.2f},{min(lats):.2f},{max(lons):.2f},{max(lats):.2f}'), ('count', str(len(done))),
        ('from_osm', str(count[OSM])), ('built', time.strftime('%Y-%m-%dT%H:%M:%S')),
        ('source', f'Overture Maps addresses {a.release}: Instituto Nacional de Estatística, distributed by OpenAddresses (CC BY 4.0); '
                   'OpenStreetMap contributors (ODbL)')])
    db.commit()
    db.close()
    tmp.replace(out)
    log(f'done: {len(done):,} addresses ({count[OSM]:,} only in OpenStreetMap), {len(centres):,} postcodes, {out.stat().st_size / 1e6:,.0f} MB')


if __name__ == '__main__':
    main()
