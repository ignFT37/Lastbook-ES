"""Offline address lookup must preserve house numbers and geographic qualifiers."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine.address_search import es_fold, es_region, es_street, find_addresses, is_address_query, is_postcode_query, normalize, \
    pt_street


class AddressSearchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.geo = Path(self.temp.name)
        (self.geo / 'addresses').mkdir()
        self.write_state('MI', [
            ('18001', 'W Nine Mile Road', 'Novi', 'MI', '48375', 42.45, -83.47),
            ('18002', 'W Nine Mile Road', 'Novi', 'MI', '48375', 42.46, -83.47),
            ('18001', 'Nine Mile Rd', 'Farmington', 'MI', '48335', 42.47, -83.40),
        ])
        self.write_state('CA', [
            ('18001', 'Nine Mile Road', 'Example', 'CA', '90001', 34.0, -118.0),
            ('23001', 'Maple Avenue', 'Kansas City', 'MO', '64105', 39.0997, -94.5786),
            ('21', 'W 9 ST', 'Example', 'CA', '90001', 34.01, -118.01),
        ])

    def tearDown(self):
        self.temp.cleanup()

    def write_state(self, state, rows):
        db = sqlite3.connect(self.geo / 'addresses' / f'{state}.sqlite')
        try:
            db.execute('CREATE TABLE addr(num TEXT,street TEXT,norm TEXT,city TEXT,state TEXT,zip TEXT,lat REAL,lon REAL)')
            db.execute('CREATE INDEX addr_num_norm ON addr(num,norm)')
            db.executemany('INSERT INTO addr VALUES(?,?,?,?,?,?,?,?)',
                           [(num, street, normalize(street), city, st, z, lat, lon)
                            for num, street, city, st, z, lat, lon in rows])
            db.commit()
        finally:
            db.close()      # the `with` form commits but does not close, and Windows will not remove an open file

    def test_numeric_words_directions_and_qualifiers(self):
        for query in ('18001 9 mile rd Novi MI', '18001 Nine Mile Road Novi Michigan',
                      '18001 nine mile Novi 48375', '18001 W Nine Mile Road, Novi, MI 48375'):
            with self.subTest(query=query):
                result = find_addresses(query, self.geo)
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0]['name'], '18001 W Nine Mile Road')
                self.assertEqual(result[0]['lat'], 42.45)
                self.assertEqual(result[0]['kind'], 'Street address')

    def test_unknown_number_does_not_return_nearby_house(self):
        self.assertEqual(find_addresses('18003 nine mile Novi MI', self.geo), [])

    def test_city_and_zip_do_not_silently_fall_back(self):
        self.assertEqual(find_addresses('18001 nine mile Wrongtown MI', self.geo), [])
        self.assertEqual(find_addresses('18001 nine mile MI 99999', self.geo), [])

    def test_zip_plus_four_uses_its_five_digit_zip(self):
        for query in ('18001 nine mile Novi MI 48375-1234', '18001 nine mile Novi MI 48375 1234'):
            with self.subTest(query=query):
                result = find_addresses(query, self.geo)
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0]['name'], '18001 W Nine Mile Road')
        self.assertEqual(find_addresses('18001 nine mile Novi MI 99999-1234', self.geo), [])

    def test_state_uses_only_that_index(self):
        result = find_addresses('18001 nine mile CA', self.geo)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['detail'], 'Example, CA, 90001')

    def test_ordinal_street(self):
        result = find_addresses('21 ninth st Example CA', self.geo)
        self.assertEqual(result[0]['name'], '21 W 9 ST')

    def test_plain_zip_remains_place_query(self):
        self.assertFalse(is_address_query('48375'))
        self.assertFalse(is_address_query('Novi MI'))
        self.assertTrue(is_address_query('18001 nine mile'))

    def test_missing_indexes_and_legacy_database(self):
        empty = self.geo / 'empty'
        self.assertEqual(find_addresses('23001 Maple Ave', empty), [])
        empty.mkdir()
        db = sqlite3.connect(empty / 'addresses.sqlite')
        try:
            db.execute('CREATE TABLE addr(num TEXT,street TEXT,norm TEXT,city TEXT,state TEXT,zip TEXT,lat REAL,lon REAL)')
            db.execute("INSERT INTO addr VALUES('23001','Maple Avenue','maple ave','Kansas City','MO','64105',39.0997,-94.5786)")
            db.commit()
        finally:
            db.close()      # as in write_state: the `with` form does not close, and Windows will not remove an open file
        self.assertEqual(find_addresses('23001 Maple Ave Kansas City MO', empty)[0]['lat'], 39.0997)

    def test_app_route_preserves_address_number(self):
        import server
        with patch.object(server, 'HERE', self.geo.parent), patch.object(server.address_search, 'find_addresses', return_value=[]) as lookup:
            self.assertEqual(server.places('18003 nine mile'), [])
            lookup.assert_called_once_with('18003 nine mile', self.geo.parent / 'derived' / 'geo', limit=8, near=None)


class IberiaTests(unittest.TestCase):
    """Lastbook ES: addresses written as in Spain and Portugal, from the indexes that come with the map (tools/build_addresses_es.py, _pt.py)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.geo = Path(self.temp.name)
        (self.geo / 'addresses').mkdir()

    def index(self, country, rows):
        """rows: (number, letter, street, town, postcode, lat, lon) and, in Portugal, (municipality, source)."""
        db = sqlite3.connect(self.geo / 'addresses' / f'{country}.sqlite')
        try:
            more = ', area TEXT, src TEXT' if country == 'PT' else ''
            db.execute('CREATE TABLE addr(num TEXT, unit TEXT, street TEXT, norm TEXT, kind TEXT, city TEXT, cnorm TEXT, state TEXT, zip TEXT, '
                       f'lat REAL, lon REAL{more})')
            for num, unit, street, town, zip_code, lat, lon, *rest in rows:
                kind, key = (pt_street if country == 'PT' else es_street)(street)
                values = [num, unit, street, key, kind, town, es_fold(town), es_region(zip_code)[1] or country, zip_code, lat, lon, *rest]
                db.execute(f'INSERT INTO addr VALUES({",".join("?" * len(values))})', values)
            db.execute('CREATE INDEX addr_norm ON addr(norm, num)')
            db.commit()
        finally:
            db.close()

    def spain(self):
        # more "Calle Mayor 5" than any limit the search might put, the one asked for last
        self.index('ES', [('5', '', 'CALLE MAYOR', f'Pueblo {i}', f'{1000 + i:05d}', 42.0, -3.0) for i in range(900)] + [
            ('5', '', 'CALLE MAYOR', 'Madrid', '28013', 40.416, -3.705), ('45', '', 'CALLE ALCALA', 'Madrid', '28014', 40.419, -3.695),
            ('5', '', 'CALLE 2 DE MAYO', 'Madrid', '28004', 40.427, -3.703), ('5', '', 'CALLE CUEVAS LAS', 'Ronda', '29400', 36.74, -5.16),
            ('10', '', 'RUA FRANCO', 'Santiago de Compostela', '15705', 42.879, -8.545), ('5', '', 'CALLE CARRERA', 'Jaén', '23001', 37.77, -3.79),
            ('3', '', 'PLAZA MUNICIPAL', 'Tui', '36700', 42.05, -8.64), ('12', '', 'CALLE ARAGO', 'Barcelona', '08015', 41.38, 2.15),
            ('6', '', 'CARRETERA CV-734', 'Xàbia/Jávea', '03730', 38.78, 0.16)])

    def portugal(self):
        ine, osm = 'Overture Maps (INE, Portugal)', 'OpenStreetMap'
        self.index('PT', [
            ('47', '', 'Rua Augusta', 'Lisboa', '1100-048', 38.7093, -9.1373, '', ine), ('47', '', 'Rua Augusta', 'Moita', '2860-001', 38.65, -9.0, '', ine),
            ('110', '', 'Rua de Santa Catarina', 'Porto', '4000-442', 41.1475, -8.6066, '', ine), ('120', '', 'Rua de Santa Catarina', 'Porto', '4000-442', 41.1477, -8.6066, '', ine),
            ('113', '', 'Rua de Santa Catarina', 'Porto', '4000-450', 41.1476, -8.6063, '', osm), ('112', '', 'Rua de Santa Catarina', 'Beja', '7800-001', 38.0, -7.86, '', ine),
            ('10', '', 'Rua 25 de Abril', 'Cascais', '2750-511', 38.7, -9.42, '', ine), ('180', '', 'Rua 22', 'Espinho', '4500-271', 41.0, -8.64, '', ine),
            ('40', '', 'Estrada Nacional 125', 'Estombar', '8400-011', 37.14, -8.48, 'Lagoa', ine), ('5', '', 'Rua da Igreja', 'Mem Martins', '2725-062', 38.79, -9.34, 'Sintra', ine),
            ('24', '', 'Rua 5 de Outubro de 1910', 'Abrantes', '2200-371', 39.46, -8.2, '', ine), ('LT 5', '', 'Rua Vasco da Gama', 'Montijo', '', 38.70, -8.97, '', osm), ('14', '', 'Rua das Flores', 'Porto', '4050-262', 41.1434, -8.6142, '', ine),
            ('14', '', 'Rua das Flores', 'Salir do Porto', '2500-899', 39.5, -9.16, 'Caldas da Rainha', ine)])

    def names(self, query, **more):
        return [(r['name'], r['detail']) for r in find_addresses(query, self.geo, **more)]

    def test_a_common_street_name_is_found_in_its_town(self):
        """There are 3,480 "Calle Mayor 5" in Spain: versions before 1.2.0 looked at 400 of them, whatever the town."""
        self.spain()
        madrid = ('Calle Mayor 5', '28013 Madrid, Comunidad de Madrid')
        for query in ('Calle Mayor 5, Madrid', 'C/ Mayor, 5, 28013 Madrid', 'Calle Mayor nº 5, 3º izq., 28013', '5 Calle Mayor, Madrid'):
            with self.subTest(query=query):
                self.assertEqual(self.names(query), [madrid])
        self.assertEqual(self.names('Calle Mayor 5', near=(40.42, -3.7))[0], madrid)

    def test_the_day_in_a_street_name_is_not_the_number(self):
        self.spain()
        self.portugal()
        self.assertEqual(self.names('Calle 2 de Mayo 5, Madrid'), [('Calle 2 de Mayo 5', '28004 Madrid, Comunidad de Madrid')])
        for query in ('Rua 25 de Abril 10, Cascais', 'R. 25 Abril, 10, Cascais', 'Rua Vinte e Cinco de Abril 10, Cascais'):
            self.assertEqual(self.names(query), [('Rua 25 de Abril 10', '2750-511 Cascais, Portugal')], query)
        self.assertEqual(self.names('Rua 22, 180, Espinho'), [('Rua 22 180', '4500-271 Espinho, Portugal')])
        self.assertEqual(self.names('EN 125, 40, Lagoa'), [('Estrada Nacional 125 40', '8400-011 Estombar, Lagoa, Portugal')])
        self.assertEqual(self.names('Rua 5 de Outubro de 1910 24, Abrantes'), [('Rua 5 de Outubro de 1910 24', '2200-371 Abrantes, Portugal')])
        self.assertEqual(self.names('Carretera CV-734 6, Jávea'), [('Carretera Cv-734 6', '03730 Xàbia/Jávea, Comunitat Valenciana')])
        self.assertEqual(self.names('Calle 2 de Mayo'), [])
        self.assertEqual(self.names('Estrada Nacional 125, Lagoa'), [])      # the road, not the house 125 of another one

    def test_what_looks_like_a_name_or_a_town_and_is_not(self):
        self.spain()
        for query, name in (('Calle Carrera 5, 2º B, Jaén', 'Calle Carrera 5'), ('Plaza Municipal 3, Tui', 'Plaza Municipal 3'),
                            ('Carrer Aragó 12, 2n esq., Barcelona', 'Calle Arago 12')):
            self.assertEqual([n for n, _ in self.names(query)], [name], query)

    def test_portuguese_addresses(self):
        self.spain()
        self.portugal()
        lisbon = ('Rua Augusta 47', '1100-048 Lisboa, Portugal')
        for query in ('Rua Augusta 47, 1100-048 Lisboa', 'R. Augusta, 47 3.º Dto, Lisboa', 'rua augusta 47 r/c 1100 048', 'Rua Augusta 47, 1100 Lisboa'):
            with self.subTest(query=query):
                self.assertEqual(self.names(query), [lisbon])
        self.assertEqual(self.names('Rua da Igreja 5, Sintra'), [('Rua da Igreja 5', '2725-062 Mem Martins, Sintra, Portugal')])
        self.assertEqual(self.names('Rua Vasco da Gama, Lote 5, Montijo'), [('Rua Vasco da Gama Lote 5', 'Montijo, Portugal')])
        self.assertEqual(self.names('Rua das Flores 14, Oporto')[0], ('Rua das Flores 14', '4050-262 Porto, Portugal'))
        self.assertEqual(self.names('Rúa do Franco 10, Santiago de Compostela'), [('Rua Franco 10', '15705 Santiago de Compostela, Galicia')])

    def test_a_number_portugal_lacks_brings_the_closest_and_says_so(self):
        self.portugal()
        note = ' · the closest number to 112 in this index'
        self.assertEqual(self.names('Rua de Santa Catarina 112, Porto'), [('Rua de Santa Catarina 113', '4000-450 Porto, Portugal' + note),
                                                                        ('Rua de Santa Catarina 110', '4000-442 Porto, Portugal' + note)])
        self.assertEqual(self.names('Rua de Santa Catarina 112'), [('Rua de Santa Catarina 112', '7800-001 Beja, Portugal')])      # no town: no guess
        self.assertEqual(self.names('Rua de Santa Catarina 900, Porto'), [])      # none close

    def test_spain_never_offers_another_number(self):
        self.spain()
        self.assertEqual(self.names('Calle de Alcalá 46, 28014 Madrid'), [])

    def test_one_key_for_every_way_to_write_a_portuguese_street(self):
        for one, *others in (('TV CARVALHO', 'Travessa do Carvalho', 'Trav. do Carvalho'), ('R DR JOSE FALCAO', 'Rua Doutor José Falcão', 'Rua José Falcão'),
                             ('R 1 MAIO', 'Rua 1.º de Maio', 'Rua Primeiro de Maio', 'R 01-MAI'), ('EN 125', 'Estrada Nacional 125', 'N125'),
                             ('LG STO ANTÓNIO', 'Largo de Santo António', 'Lgo. S. António'), ('R ECA QUEIROS', 'Rua Eça de Queiroz', 'Rua Eça de Queirós'),
                             ('R NSA SRA FATIMA', 'Rua Nossa Senhora de Fátima', 'Rua N. S. de Fátima'), ('R A', 'Rua A')):
            for other in others:
                self.assertEqual(pt_street(one), pt_street(other), (one, other))
        self.assertNotEqual(pt_street('Rua A'), pt_street('Rua B'))

    def test_postcodes(self):
        self.assertEqual((es_region('1200-097'), es_region('12001'), es_region('28014')), (('', 'PT'), ('Castellón/Castelló', 'VC'), ('Madrid', 'MD')))
        for query in ('28014', '28014 Madrid', '1100-048', '1100-048 Lisboa'):
            self.assertTrue(is_postcode_query(query), query)
        for query in ('Madrid', '45 Calle Alcalá', '1100 Broadway'):
            self.assertFalse(is_postcode_query(query), query)


if __name__ == '__main__':
    unittest.main()
