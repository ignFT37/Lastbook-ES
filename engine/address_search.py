"""Read-only address lookup using the state indexes installed with offline maps."""
import math
import re
import sqlite3
import unicodedata
from contextlib import closing
from pathlib import Path

from engine.paths import ro_uri

# Keep normalization compatible with tools/build_addresses.py.
WORDS = {
    'boulevard': 'blvd', 'avenue': 'ave', 'av': 'ave', 'street': 'st',
    'drive': 'dr', 'road': 'rd', 'place': 'pl', 'court': 'ct', 'lane': 'ln',
    'terrace': 'ter', 'circle': 'cir', 'highway': 'hwy', 'parkway': 'pkwy',
    'square': 'sq', 'north': 'n', 'south': 's', 'east': 'e', 'west': 'w',
    'mount': 'mt', 'saint': 'st',
}
STATE_NAMES = (
    'Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|'
    'District of Columbia|Florida|Georgia|Hawaii|Idaho|Illinois|Indiana|Iowa|'
    'Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts|Michigan|Minnesota|'
    'Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|'
    'New Mexico|New York|North Carolina|North Dakota|Ohio|Oklahoma|Oregon|'
    'Pennsylvania|Puerto Rico|Rhode Island|South Carolina|South Dakota|'
    'Tennessee|Texas|Utah|Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming'
).split('|')
STATE_CODES = 'AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA PR RI SC SD TN TX UT VT VA WA WV WI WY'.split()
STATES = dict(zip((name.lower() for name in STATE_NAMES), STATE_CODES))
ONES = 'zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty'.split()
ORDINALS = 'zeroth first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth thirteenth fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth twentieth'.split()
TO_DIGITS = {word: str(number) for number, word in enumerate(ONES)}
for number, word in enumerate(ORDINALS):
    suffix = 'th' if 10 <= number % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(number % 10, 'th')
    TO_DIGITS[word] = f'{number}{suffix}'
TO_WORDS = {value: key for key, value in TO_DIGITS.items()}


def normalize(text):
    return ' '.join(WORDS.get(word, word) for word in re.sub(r'[^a-z0-9 ]+', ' ', text.lower()).split())


def is_address_query(query):
    """A standalone ZIP remains a place query. A number followed by words is an address."""
    return bool(re.match(r'^\s*\d[\w-]*\s+\S', query))


def street_forms(street):
    words = street.split()
    forms = [street, ' '.join(TO_DIGITS.get(word, word) for word in words),
             ' '.join(TO_WORDS.get(word, word) for word in words)]
    forms += [re.sub(r'\b(\d+)(st|nd|rd|th)\b', r'\1', form) for form in forms[:]]
    if words[0] not in ('n', 's', 'e', 'w', 'ne', 'nw', 'se', 'sw'):
        forms += [f'{direction} {form}' for form in forms[:] for direction in ('n', 's', 'e', 'w')]
    return list(dict.fromkeys(forms))


def _parts(query):
    number, remainder = query.strip().split(None, 1)
    number = number.upper()
    remainder = re.sub(r'[^a-z0-9 ]+', ' ', remainder.lower()).split()
    # A ZIP+4 ("62704-1234", or "62704 1234" once the hyphen is gone) is the same place as its five-digit ZIP, which the
    # index keeps: drop the four extra digits so the ZIP and the state before it are still read.
    if len(remainder) > 1 and re.fullmatch(r'\d{4}', remainder[-1]) and re.fullmatch(r'\d{5}', remainder[-2]):
        remainder.pop()
    postcode = ''
    if remainder and re.fullmatch(r'\d{5}', remainder[-1]):
        postcode = remainder.pop()
    state = ''
    for count in (3, 2, 1):
        if len(remainder) <= count:
            continue
        name = ' '.join(remainder[-count:])
        code = STATES.get(name) or (name.upper() if count == 1 and name.upper() in STATE_CODES else '')
        if code:
            state = code
            remainder = remainder[:-count]
            break
    return number, normalize(' '.join(remainder)).split(), state, postcode


# ------------------------------------------------------------------ Spain ----
# A Spanish address reads "Calle de Alcalá 45, 28014 Madrid": street type, name, number, postcode, town. Overture's
# Spanish rows (scne.es) are capitals without accents, type first and articles moved to the end, cadastre style
# ("CALLE CUEVAS LAS"). Both sides go through es_street(), which tools/build_addresses_es.py also uses, so
# "Calle de las Cuevas", "C/ Cuevas" and "CALLE CUEVAS LAS" all meet on 'cuevas'.
ES_TYPES = {word: kind for kind, words in {
    'calle': 'calle c cl cll clle call carrer carrero rua r rue ruela rueiro kalea kale cai',
    'avenida': 'avenida av avd avda avgda avinguda etorbidea',
    'plaza': 'plaza pl pla plz plza pza pz placa praza plazuela placeta plazoleta enparantza',
    'paseo': 'paseo ps pso po pg passeig pasealekua ibilbidea',
    'carretera': 'carretera ctra crta cra cr ctr estrada errepidea autovia autopista',
    'camino': 'camino cm cno cmno cami camin bidea corredoira senda sendero vereda canada',
    'ronda': 'ronda rda rd',
    'travesia': 'travesia trv trva trav tr travessera travessia travesa zeharkalea',
    'glorieta': 'glorieta gta glta rotonda',
    'callejon': 'callejon cjon cj kalezuloa',
    'pasaje': 'pasaje pje psje pj passatge ptge pasadizo',
    'cuesta': 'cuesta cta costanilla bajada baixada subida pujada aldapa',
    'rambla': 'rambla rbla rb',
    'urbanizacion': 'urbanizacion urb ur',
    'barrio': 'barrio bo barri barriada bda auzoa',
    'poligono': 'poligono pol polig poligon',
    'lugar': 'lugar lg',
    'diseminado': 'diseminado diseminados ds dis',
    'via': 'via',
    'bulevar': 'bulevar boulevard',
    'alameda': 'alameda alda',
    'parque': 'parque pq parc',
    'partida': 'partida pda',
    'carrera': 'carrera',
}.items() for word in words.split()}
ES_TYPES_AFTER = {word: ES_TYPES.get(word, 'calle') for word in
                  'kalea kale etorbidea enparantza pasealekua ibilbidea bidea errepidea zeharkalea kalezuloa aldapa auzoa'.split()}
ES_STOP = set('de del la las el los l d al dels els les lo sa ses es des na en o a os as da do das dos y i'.split())
ES_ABBR = {'sta': 'santa', 'sto': 'santo', 'sr': 'senor', 'sra': 'senora', 'ntra': 'nuestra', 'ntro': 'nuestro',
           'nra': 'nuestra', 'gral': 'general', 'dr': 'doctor', 'dra': 'doctora', 'hnos': 'hermanos', 'pdte': 'presidente',
           'prof': 'profesor', 'ing': 'ingeniero', 'mtro': 'maestro', 'cap': 'capitan', 'cte': 'comandante',
           'tte': 'teniente', 'sgto': 'sargento', 'fco': 'francisco', 'cdad': 'ciudad'}
ES_FLOOR = set('piso planta pta puerta izq izqda izda izquierda dcha dch der drcha derecha bajo bj bajos atico entlo '
               'entresuelo entreplanta esc escalera portal bloque blq bl local loc apto apartamento ext exterior int '
               'interior'.split())
ES_COUNTRY = {'espana', 'spain'}
# INE province code (the first two digits of every Spanish postcode) -> (province, community code)
_ES_PROVINCE_ROWS = (
    ('01', 'Araba/Álava', 'PV'), ('02', 'Albacete', 'CM'), ('03', 'Alicante/Alacant', 'VC'), ('04', 'Almería', 'AN'),
    ('05', 'Ávila', 'CL'), ('06', 'Badajoz', 'EX'), ('07', 'Illes Balears', 'IB'), ('08', 'Barcelona', 'CT'),
    ('09', 'Burgos', 'CL'), ('10', 'Cáceres', 'EX'), ('11', 'Cádiz', 'AN'), ('12', 'Castellón/Castelló', 'VC'),
    ('13', 'Ciudad Real', 'CM'), ('14', 'Córdoba', 'AN'), ('15', 'A Coruña', 'GA'), ('16', 'Cuenca', 'CM'),
    ('17', 'Girona', 'CT'), ('18', 'Granada', 'AN'), ('19', 'Guadalajara', 'CM'), ('20', 'Gipuzkoa', 'PV'),
    ('21', 'Huelva', 'AN'), ('22', 'Huesca', 'AR'), ('23', 'Jaén', 'AN'), ('24', 'León', 'CL'), ('25', 'Lleida', 'CT'),
    ('26', 'La Rioja', 'RI'), ('27', 'Lugo', 'GA'), ('28', 'Madrid', 'MD'), ('29', 'Málaga', 'AN'), ('30', 'Murcia', 'MC'),
    ('31', 'Navarra', 'NC'), ('32', 'Ourense', 'GA'), ('33', 'Asturias', 'AS'), ('34', 'Palencia', 'CL'),
    ('35', 'Las Palmas', 'CN'), ('36', 'Pontevedra', 'GA'), ('37', 'Salamanca', 'CL'), ('38', 'Santa Cruz de Tenerife', 'CN'),
    ('39', 'Cantabria', 'CB'), ('40', 'Segovia', 'CL'), ('41', 'Sevilla', 'AN'), ('42', 'Soria', 'CL'),
    ('43', 'Tarragona', 'CT'), ('44', 'Teruel', 'AR'), ('45', 'Toledo', 'CM'), ('46', 'Valencia/València', 'VC'),
    ('47', 'Valladolid', 'CL'), ('48', 'Bizkaia', 'PV'), ('49', 'Zamora', 'CL'), ('50', 'Zaragoza', 'AR'),
    ('51', 'Ceuta', 'CE'), ('52', 'Melilla', 'ML'))
ES_PROVINCES = {code: (name, region) for code, name, region in _ES_PROVINCE_ROWS}
ES_REGIONS = {
    'AN': 'Andalucía', 'AR': 'Aragón', 'AS': 'Asturias', 'IB': 'Illes Balears', 'CN': 'Canarias', 'CB': 'Cantabria',
    'CL': 'Castilla y León', 'CM': 'Castilla-La Mancha', 'CT': 'Cataluña', 'VC': 'Comunitat Valenciana',
    'EX': 'Extremadura', 'GA': 'Galicia', 'MD': 'Comunidad de Madrid', 'MC': 'Región de Murcia', 'NC': 'Navarra',
    'PV': 'País Vasco', 'RI': 'La Rioja', 'CE': 'Ceuta', 'ML': 'Melilla',
    'PT': 'Portugal'}       # the map of Spain and Portugal: one more "community" for whatever says where a place is
PT_POSTCODE = re.compile(r'[1-9]\d{3}\s*-\s*\d{3}')
ROMAN = re.compile(r'M{0,3}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})')


def es_fold(text):
    """Lower case without accents: "Plaça de l'Àngel" -> "placa de l'angel"; ñ -> n, ç -> c, l·l -> ll."""
    text = unicodedata.normalize('NFKD', str(text).replace('·', '').replace('ŀ', 'l').replace('Ŀ', 'L'))
    return ''.join(ch for ch in text if not unicodedata.combining(ch)).lower()


def es_words(text):
    return [ES_ABBR.get(word, word) for word in re.sub(r'[^a-z0-9]+', ' ', es_fold(text)).split()]


def es_street(text):
    """(type, key) for a street name: ('calle', 'cuevas') for "Calle de las Cuevas", "C/ Cuevas" and "CALLE CUEVAS LAS"."""
    words = es_words(text)
    words = [word for word in words if word not in ES_STOP] or words
    kind = ''
    for _ in range(2):  # "CALLE KALE ZAHARRA": Overture puts a Spanish type before a Basque one
        if len(words) > 1 and words[0] in ES_TYPES:
            kind = kind or ES_TYPES[words[0]]
            words = words[1:]
    if len(words) > 1 and words[-1] in ES_TYPES_AFTER:  # Basque order: "Nagusia kalea"
        kind = kind or ES_TYPES_AFTER[words[-1]]
        words = words[:-1]
    return kind, ' '.join(words)


def es_region(postcode):
    """(province, community code) from a five-digit postcode; ('', 'PT') from a Portuguese one ("1100-048"); or ('', '')."""
    if PT_POSTCODE.fullmatch(str(postcode or '')):
        return '', 'PT'
    return ES_PROVINCES.get(str(postcode or '')[:2], ('', ''))


def es_display_street(street):
    """'CALLE CUEVAS LAS' -> 'Calle las Cuevas'; 'AVENIDA ALFONSO XII' -> 'Avenida Alfonso XII'."""
    words = street.split()
    if len(words) > 2 and words[-1].lower() in ('el', 'la', 'los', 'las'):
        words = [words[0], words[-1]] + words[1:-1]
    out = []
    for i, word in enumerate(words):
        low = word.lower()
        if i and low in ES_STOP:
            out.append(low)
        elif len(word) <= 5 and word.isupper() and ROMAN.fullmatch(word):
            out.append(word)
        else:
            out.append('-'.join(part[:1].upper() + part[1:].lower() for part in word.split('-')))
    return ' '.join(out)


# --------------------------------------------------------------- Portugal ----
# "Rua de Santa Catarina 112, 4000-442 Porto": type, name, number, postcode (four digits and three) and town. Overture's Portuguese rows
# (INE, the statistics office) are capitals with the post office's abbreviations and few articles: "TV CARVALHO", "R DR JOSÉ FALCÃO".
# Both sides go through pt_street(), which tools/build_addresses_pt.py also uses, so "Travessa do Carvalho" and "TV CARVALHO" meet on
# 'carvalho'. es_street() and its tables stay as they are: the keys of the Spanish index were made with them.
PT_TYPES = {word: kind for kind, words in {
    'rua': 'rua r', 'avenida': 'avenida av avd avda aven', 'travessa': 'travessa tv trav trv tr', 'praceta': 'praceta pct pcta',
    'estrada': 'estrada estr est', 'largo': 'largo lg lgo', 'praca': 'praca pc pca', 'urbanizacao': 'urbanizacao urb', 'bairro': 'bairro br',
    'beco': 'beco bc', 'calcada': 'calcada cc calc', 'caminho': 'caminho cam', 'alameda': 'alameda al', 'quinta': 'quinta qta',
    'sitio': 'sitio sit', 'monte': 'monte mte', 'casal': 'casal csl', 'lugar': 'lugar lug', 'loteamento': 'loteamento loteam',
    'aldeamento': 'aldeamento aldt', 'azinhaga': 'azinhaga az', 'viela': 'viela vla', 'patio': 'patio pto pateo', 'impasse': 'impasse imp',
    'ladeira': 'ladeira lad', 'campo': 'campo cpo', 'vila': 'vila vl', 'zona': 'zona zn', 'herdade': 'herdade hrd', 'escadas': 'escadas esc',
    'escadinhas': 'escadinhas escnh', 'rampa': 'rampa ramp', 'vereda': 'vereda vr', 'quelha': 'quelha qlha', 'rotunda': 'rotunda rot',
    'parque': 'parque pq', 'jardim': 'jardim jrd', 'fonte': 'fonte fte', 'ponte': 'ponte pte', 'terreiro': 'terreiro terr',
    'calcadinha': 'calcadinha ccnh', 'circular': 'circular crc', 'variante': 'variante var', 'arruamento': 'arruamento arrm',
    'cruzamento': 'cruzamento crzt', 'prolongamento': 'prolongamento prolng', 'gaveto': 'gaveto gav', 'ramal': 'ramal ram',
    'passeio': 'passeio', 'ruela': 'ruela', 'via': 'via', 'rossio': 'rossio', 'cais': 'cais', 'canada': 'canada',
}.items() for word in words.split()}
PT_NAMES = {      # the whole word for what the data shortens, as it is shown
    'rua': 'Rua', 'praca': 'Praça', 'urbanizacao': 'Urbanização', 'calcada': 'Calçada', 'sitio': 'Sítio', 'patio': 'Pátio',
    'calcadinha': 'Calçadinha'}
PT_ROADS = {'en': 'estrada nacional', 'em': 'estrada municipal', 'er': 'estrada regional', 'cm': 'caminho municipal'}      # "EN 125"
PT_STOP = set('de da do das dos d dom dona e a o as os em no na nos nas ao aos nossa nsa'.split())
PT_ABBR = {'sto': 's', 'sta': 's', 'st': 's', 'santo': 's', 'santa': 's', 'sao': 's', 'sra': 'senhora', 'sr': 'senhor', 'srs': 'senhores',
           'inf': 'infante', 'visc': 'visconde', 'mq': 'marques', 'dq': 'duque', 'qta': 'quinta', 'pq': 'parque', 'br': 'bairro',
           'urb': 'urbanizacao', 'csl': 'casal', 'mte': 'monte'}
# Titles come and go ("Rua Dr. José Falcão", "Rua José Falcão"), so they are no part of the key; the word shown for each abbreviation
PT_TITLES = {'dr': 'Doutor', 'doutor': '', 'dra': 'Doutora', 'doutora': '', 'prof': 'Professor', 'professor': '', 'professora': '',
             'eng': 'Engenheiro', 'engenheiro': '', 'arq': 'Arquiteto', 'arquiteto': '', 'arquitecto': '', 'gen': 'General', 'general': '',
             'alm': 'Almirante', 'almirante': '', 'cor': 'Coronel', 'coronel': '', 'cmdt': 'Comandante', 'cmte': 'Comandante',
             'comandante': '', 'cap': 'Capitão', 'capitao': '', 'ten': 'Tenente', 'tenente': '', 'maj': 'Major', 'major': '',
             'mal': 'Marechal', 'marechal': '', 'brig': 'Brigadeiro', 'brigadeiro': '', 'sarg': 'Sargento', 'sargento': '',
             'alf': 'Alferes', 'alferes': '', 'cons': 'Conselheiro', 'conselheiro': '', 'comend': 'Comendador', 'comendador': '',
             'emb': 'Embaixador', 'embaixador': '', 'presid': 'Presidente', 'pres': 'Presidente', 'presidente': '', 'pe': 'Padre',
             'padre': '', 'fr': 'Frei', 'frei': '', 'conego': '', 'monsenhor': '', 'mons': 'Monsenhor'}
PT_NUMBERS = {word: str(number) for number, words in enumerate((
    '', 'primeiro primeira um', 'dois duas segundo segunda', 'tres terceiro terceira', 'quatro', 'cinco', 'seis', 'sete', 'oito', 'nove',
    'dez', 'onze', 'doze', 'treze', 'catorze quatorze', 'quinze', 'dezasseis', 'dezassete', 'dezoito', 'dezanove', 'vinte'), 0)
    for word in words.split()}
PT_NUMBERS['trinta'] = '30'
PT_MONTHS = 'janeiro fevereiro marco abril maio junho julho agosto setembro outubro novembro dezembro'.split()
MONTHS = {*PT_MONTHS, *'enero febrero marzo mayo junio julio septiembre setiembre octubre noviembre diciembre'.split()}
PT_FLOOR = ES_FLOOR | set('andar esq esquerdo esquerda dto drt direito direita fte frt ft frente rc rch res chao cave cv subcave loja lj sala '
                          'fraccao fracao letra tras traseiras edificio ed entrada ent porta hab habitacao lote lt'.split())
PT_TOWNS = {'oporto': 'porto', 'lisbon': 'lisboa', 'braganza': 'braganca'}      # as they are called in Spanish and English


def pt_sound(word):
    """One spelling for the names that have several: Baptista and Batista, Queiroz and Queirós, Garrett and Garret, Actor and Ator."""
    word = word.replace('ph', 'f').replace('th', 't').replace('chr', 'cr').replace('ct', 't').replace('pt', 't').replace('y', 'i')
    return re.sub(r'(.)\1+', r'\1', word.replace('z', 's')) if not word.isdigit() and not ROMAN.fullmatch(word.upper()) else word


def pt_words(text):
    """The words of a Portuguese name, folded: "Rua 1.º de Maio" -> rua 1 de maio; "R 05-OUT", as a spreadsheet left it -> r 5 outubro."""
    text = es_fold(re.sub(r'(\d)\s*\.?\s*[ºª°]', r'\1 ', str(text)))
    text = re.sub(r'\b0?(\d{1,2})-(%s)\b' % '|'.join(month[:3] for month in PT_MONTHS),
                  lambda m: m[1] + ' ' + next(month for month in PT_MONTHS if month.startswith(m[2])), text)
    return re.sub(r'\b(en|em|er|cm|n)(\d)', r'\1 \2', re.sub(r'[^a-z0-9]+', ' ', text)).split()


def pt_street(text):
    """(type, key) for a street name: ('travessa', 'carvalho') for "Travessa do Carvalho", "Tv. Carvalho" and "TV CARVALHO"."""
    words = pt_words(text)
    if len(words) > 1 and (words[0] in PT_ROADS or (words[0] == 'n' and words[1].isdigit())):      # "EN 125", "N125"
        words = PT_ROADS.get(words[0], PT_ROADS['en']).split() + words[1:]
    for i, word in enumerate(words[:-1]):      # "N S da Conceição": Nossa Senhora
        if word == 'n' and words[i + 1] in ('s', 'sra', 'senhora'):
            words[i:i + 2] = ['nossa', 'senhora']
    for stop in (PT_STOP, {'de', 'da', 'do', 'das', 'dos'}, ()):      # "Rua A" and "Rua do Ó" are called by that letter
        kept = [word for word in words if word not in stop]
        if len(kept) > 1 or (kept and kept[0] not in PT_TYPES):
            words = kept
            break
    kind = ''
    if len(words) > 1 and words[0] in PT_TYPES:
        kind, words = PT_TYPES[words[0]], words[1:]
    words = [word for word in words if word not in PT_TITLES] or words
    out = []
    for word in words:
        word = PT_NUMBERS.get(word, PT_ABBR.get(word, word))
        if out and word.isdigit() and int(word) < 10 and out[-1] in ('20', '30'):      # "Vinte e Cinco de Abril"
            word = str(int(out.pop()) + int(word))
        out.append(pt_sound(word))
    return kind, ' '.join(out)


# ------------------------------------------------------- Spain and Portugal ----
HOUSE = re.compile(r'\d{1,4}[a-z]?')
WORD = re.compile(r'[a-z]+')
ROAD = re.compile(r'(en|em|er|cm|ic|ip|n|(estrada|estr|carretera|ctra|caminho|camino) (nacional|municipal|regional))')      # the number after it is its own
TOWN_SKIP = {'ES': ES_FLOOR | ES_COUNTRY | ES_STOP | {'esq', 'esquerra', 'dreta', 'esquerda', 'dereita', 'andar', 'dto', 'fte', 'rc'},
             'PT': PT_FLOOR | PT_STOP | {'portugal'}}


def _es_parts(query):
    """(number, letter, street, postcode, town words) for an address written as in Spain or Portugal, or None.

    "Calle de Alcalá 45, 28014 Madrid", "C/ Alcalá, 45, 3º izq.", "Avda. Diagonal 640 Barcelona", "Rúa Nova s/n", "45 Calle Alcalá,
    Madrid" and "Rua de Santa Catarina, 112 2.º Dto, 4000-442 Porto" all parse. The date of "Rua 5 de Outubro de 1910 24" and the number of
    "Rua 22, 180", "EN 125, 40" and "Carretera CV-734 6" are in the name. A lot ("Rua X, Lote 5") is the number "LT 5". The floor and
    door are among the town words, for each country to leave out its own (TOWN_SKIP)."""
    text = re.sub(r'(\d)\s*\.?\s*[ºª°]', r'\1 ', query)  # "1.º de Maio", "3º izq."
    text = re.sub(r'(?i)\bc\s*/', ' calle ', text)
    text = re.sub(r'(?i)\bs\s*/\s*n\b', ' sn ', text)
    text = re.sub(r'(?i)\br\s*/\s*c\b', ' rc ', text)
    text = re.sub(r'(?i)\bn(?:[.\s]*[º°o])?[.\s]*(?=\d)', ' ', text)  # "nº 45", "n.º 45"
    tokens = re.findall(PT_POSTCODE.pattern + r'(?!\d)|\b[a-z]{1,3}-\d+|\d+[a-z]?|[a-z]+|,', es_fold(text))

    def in_name(i):
        after = [t for t in tokens[i + 1:i + 3] if t not in ('de', 'do', 'del')]
        if (after and after[0] in MONTHS) or (i and (ROAD.fullmatch(tokens[i - 1]) or ROAD.fullmatch(' '.join(tokens[max(0, i - 2):i])))):
            return True
        if not i or not any(HOUSE.fullmatch(t) for t in tokens[i + 1:]):
            return False
        year = i > 1 and tokens[i - 1] in ('de', 'del') and tokens[i - 2] in MONTHS
        types = all(t in ES_TYPES or t in PT_TYPES for t in tokens[:i])
        return year or (types and (i == 1 or ES_TYPES.get(tokens[i - 1]) in ('poligono', 'diseminado')))

    index, lot = None, False
    for i, token in enumerate(tokens):
        lot = token in ('lote', 'lt') and i > 0 and i + 1 < len(tokens) and bool(HOUSE.fullmatch(tokens[i + 1]))
        if not lot and (not (HOUSE.fullmatch(token) or token == 'sn') or in_name(i)):
            continue
        if i == 0 and len(tokens) > 1 and WORD.fullmatch(tokens[1]):
            index = i
            break
        if any(WORD.fullmatch(t) and t != 'sn' for t in tokens[:i]):
            index = i
            break
    if index is None:
        return None
    if index == 0:  # "45 Calle Alcalá, Madrid": the street runs to the first comma or postcode
        rest = tokens[1:]
        end = next((k for k, t in enumerate(rest) if t == ',' or re.fullmatch(r'\d{5}', t) or PT_POSTCODE.fullmatch(t)), len(rest))
        street, after = rest[:end], rest[end:]
    else:
        street, after = tokens[:index], tokens[index + 1 + lot:]
    street = [t for t in street if re.fullmatch(r'[a-z]+(-\d+)?|\d+[a-z]?', t)]
    match = re.fullmatch(r'(\d{1,4})([a-z]?)', tokens[index + lot])
    number, letter = (match[1].lstrip('0') or '0', match[2]) if match else ('S-N', '')
    if not letter and after and re.fullmatch(r'[a-h]', after[0]):
        letter, after = after[0], after[1:]
    postcode = next((t for t in after if re.fullmatch(r'(0[1-9]|[1-4]\d|5[0-2])\d{3}', t) or PT_POSTCODE.fullmatch(t)), '')
    if not postcode:  # "1100 048", or the four digits alone, for the whole postal town
        k = next((k for k, t in enumerate(after) if re.fullmatch(r'[1-9]\d{3}', t)), None)
        if k is not None:
            postcode = after[k] + ('-' + after[k + 1] if k + 1 < len(after) and re.fullmatch(r'\d{3}', after[k + 1]) else '')
    town = [t for t in after if WORD.fullmatch(t) and len(t) > 1]
    if not any(WORD.match(t) for t in street):
        return None
    return ('LT ' if lot else '') + number, letter.upper(), ' '.join(street), re.sub(r'\s', '', postcode), town


def is_es_address_query(query):
    return _es_parts(query) is not None


def is_postcode_query(query):
    """A postcode of Spain or Portugal, alone or with its town ("28014 Madrid", "1100-048 Lisboa"): a place, not a house number."""
    return bool(re.match(r'\s*((0[1-9]|[1-4]\d|5[0-2])\d{3}|[1-9]\d{3}\s*-\s*\d{3})(\s*,?\s*[^\W\d]|\s*$)', query))


def _closest(rows, rank, number):
    """[(rank, row)] of up to two rows, the numbers closest to this one among the rows of a street in the place asked for."""
    near = {}
    for row in rows:
        if row[0].isdigit() and abs(int(row[0]) - number) <= 40:
            order = rank(row)
            if order[0] < 2:
                key = (abs(int(row[0]) - number), (int(row[0]) - number) % 2)      # the same side of the street first
                if key not in near or order < near[key][0]:
                    near[key] = (order, row)
    return [near[key] for key in sorted(near)[:2]]


def _pt_titles(words):
    return {es_fold(PT_TITLES[word] or word) for word in words if word in PT_TITLES}


def find_es_addresses(query, geo_directory, limit=8, near=None):
    """Exact house numbers from the Spanish and the Portuguese index (addresses/ES.sqlite, from tools/build_addresses_es.py, and
    PT.sqlite, from tools/build_addresses_pt.py), never a guess. The Portuguese one lacks many numbers: for one it does not have, the two
    closest in that street of that town, and the result says so."""
    parts = _es_parts(query)
    if not parts:
        return []
    number, letter, street, postcode, town = parts
    in_portugal = '-' in postcode
    found, closest = [], []      # (rank, country, row); the rows that are not the number asked for
    for path in sorted((Path(geo_directory) / 'addresses').glob('*.sqlite')):
        country = path.stem[:2].upper()
        if country not in TOWN_SKIP or (len(postcode) > 4 and in_portugal != (country == 'PT')):
            continue
        portugal = country == 'PT'
        kind, key = (pt_street if portugal else es_street)(street)
        if not key:
            continue
        places = [PT_TOWNS.get(t, t) if portugal else t for t in town if t not in TOWN_SKIP[country]]
        titles = _pt_titles(pt_words(street)) if portugal else ()

        def rank(row):
            num, unit, name, row_kind, city, cnorm, state, zip_code, lat, lon, norm, area, src = row
            around = set(WORD.findall(es_fold(es_region(zip_code)[0] + ' ' + area))) | set(es_words(ES_REGIONS.get(state, '')))
            here = set(cnorm.split())
            miss = (norm != key) * 4 + (bool(kind) and row_kind != kind) * 1 + (not zip_code.startswith(postcode)) * 3
            miss += (unit != letter) * (1 if letter else 0.5) + sum(0 if t in here else 0.5 if t in around else 2 for t in places)
            miss += 0.1 * bool(places and here - set(places) - TOWN_SKIP[country])      # Porto before Salir do Porto
            if portugal and norm == key:
                own = _pt_titles(pt_words(name))
                miss += 0.25 * len(titles - own) + 0.1 * len(own - titles)
            distance = 0
            if near:
                distance = (lat - near[0]) ** 2 + ((lon - near[1]) * math.cos(math.radians(near[0]))) ** 2
            return miss, distance, len(norm)

        sql = ('SELECT num,unit,street,kind,city,cnorm,state,zip,lat,lon,norm,' + ('area,src' if portugal else "'',''") + ' FROM addr WHERE ')
        longer = sql + 'norm > ? AND norm < ? AND num = ?'
        reach = (key, key + '\uffff', number)
        try:
            with closing(sqlite3.connect(ro_uri(path), uri=True)) as connection:      # closed, or Windows would not let the map change
                # every row with this very street name: there are thousands of "Calle Mayor 5", and the town picks among them
                rows = [(rank(row), country, row) for row in connection.execute(sql + 'norm = ? AND num = ? LIMIT 20000', (key, number))]
                if min((r[0][0] for r in rows), default=9) >= 2:      # else no longer name ("Calle Mayor Alta") would be shown
                    more = []
                    if postcode:
                        more = connection.execute(longer + ' AND zip LIKE ? LIMIT 400', (*reach, postcode + '%')).fetchall()
                    if not more and places:
                        more = connection.execute(longer + ' AND cnorm LIKE ?' * len(places) + ' LIMIT 400', (*reach, *(f'%{t}%' for t in places))).fetchall()
                    if not more:
                        more = connection.execute(longer + ' ORDER BY length(norm) LIMIT 400', reach).fetchall()
                    rows += [(rank(row), country, row) for row in more]
                if portugal and number.isdigit() and (places or postcode) and min((r[0][0] for r in rows), default=9) >= 2:
                    for order, row in _closest(connection.execute(sql + 'norm = ?', (key,)), rank, int(number)):
                        closest.append(row)
                        rows.append((order, country, row))
                found += rows
        except sqlite3.Error:
            continue
    if not found:
        return []
    found.sort(key=lambda f: f[0])
    best = found[0][0][0]
    results, seen = [], set()
    for (miss, _, _), country, row in found:
        num, unit, name, row_kind, city, cnorm, state, zip_code, lat, lon, norm, area, src = row
        if results and miss >= best + 2:  # the same street name in another town, when the postcode or town given matched
            break
        same = (num, unit, norm, zip_code) if country == 'ES' else (num, unit, name, zip_code or (round(lat, 3), round(lon, 3)))
        if same in seen:
            continue
        seen.add(same)
        place = ' '.join(part for part in (zip_code, city) if part)
        if country == 'ES':
            name, house = es_display_street(name), num if num != 'S-N' else 's/n'
        else:
            house = num.replace('LT ', 'Lote ')
        results.append({
            'name': f'{name} {house}{unit}', 'kind': 'Street address',
            'detail': ', '.join(part for part in (place, area, ES_REGIONS.get(state, '')) if part)
                      + (f' · the closest number to {number} in this index' if row in closest else ''),
            'lat': lat, 'lon': lon, 'source': 'Overture Maps (scne.es)' if country == 'ES' else src, 'onMap': True,
        })
        if len(results) == limit:
            break
    return results


def find_addresses(query, geo_directory, limit=8, near=None):
    """Return exact house-number matches from installed indexes, never a guessed house."""
    spanish = find_es_addresses(query, geo_directory, limit=limit, near=near)
    if spanish:
        return spanish
    if not is_address_query(query):
        return []
    number, words, state, postcode = _parts(query)
    if not words:
        return []
    geo_directory = Path(geo_directory)
    paths = [path for path in sorted((geo_directory / 'addresses').glob('*.sqlite')) if path.stem[:2].upper() not in TOWN_SKIP]
    if state:
        paths = [path for path in paths if path.stem.upper() == state]
    legacy = geo_directory / 'addresses.sqlite'
    if not paths and legacy.is_file():
        paths = [legacy]
    connections = []
    try:
        for path in paths:
            try:
                connections.append(sqlite3.connect(ro_uri(path), uri=True))
            except sqlite3.Error:
                continue
        for count in range(len(words), 0, -1):
            street = ' '.join(words[:count])
            if all(word in set(WORDS.values()) for word in words[:count]):
                continue
            city = ' '.join(words[count:])
            rows = []
            for form in street_forms(street):
                conditions = ['num IN (?, ?)', 'norm >= ?', 'norm < ?']
                parameters = [number, number.lower(), form, form + '\uffff']
                if state:
                    conditions.append('state = ?')
                    parameters.append(state)
                if postcode:
                    conditions.append('zip = ?')
                    parameters.append(postcode)
                if city:
                    conditions.append('lower(city) LIKE ?')
                    parameters.append(city + '%')
                sql = ('SELECT num,street,city,state,zip,lat,lon,norm FROM addr WHERE '
                       + ' AND '.join(conditions) + ' ORDER BY length(norm),norm LIMIT ?')
                for connection in connections:
                    try:
                        rows.extend(connection.execute(sql, [*parameters, limit * 3]).fetchall())
                    except sqlite3.Error:
                        continue
            if rows:
                def rank(row):
                    distance = 0
                    if near:
                        distance = (row[5] - near[0]) ** 2 + ((row[6] - near[1]) * math.cos(math.radians(near[0]))) ** 2
                    return len(row[7]), distance, row[3], row[2], row[1]
                results, seen = [], set()
                for num, name, city_name, state_code, zip_code, lat, lon, normalized in sorted(rows, key=rank):
                    key = (num, normalized, lat, lon)
                    if key in seen:
                        continue
                    seen.add(key)
                    results.append({
                        'name': f'{num} {name}', 'kind': 'Street address',
                        'detail': ', '.join(part for part in (city_name, state_code, zip_code) if part),
                        'lat': lat, 'lon': lon, 'source': 'Overture Maps', 'onMap': True,
                    })
                    if len(results) == limit:
                        break
                return results
        return []
    finally:
        for connection in connections:
            connection.close()
