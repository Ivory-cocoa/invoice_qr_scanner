# -*- coding: utf-8 -*-
"""Lecture de ce qu'une douchette (lecteur de codes USB ou Bluetooth) « tape ».

Une douchette n'envoie pas un texte : elle appuie sur des TOUCHES, comme un
clavier. Le poste relit ces touches selon SA disposition de clavier et SON
verrouillage des majuscules. Dès que la douchette et le poste ne sont pas
réglés pareil, tout est déformé : l'adresse

    https://www.services.fne.dgi.gouv.ci/fr/verification/019bd62c-…

arrive par exemple sous la forme

    httpsM!!zzz:services:fne:dgi:gouv:ci!fr!verificqtion!à&çbd-éc)…   (1)
    HTTPSm§§ZZZ/SERVICES/FNE/DGI/GOUV/CI§FR§VERIFICQTION§019BD62C°…   (2)
    https://www.services.fne.dgi.gouv.ci/fr/verification/019bd62c§…   (3)

(1) douchette anglaise sur poste français ; (2) la même, « Verr. Maj » actif
sur un poste Windows ; (3) douchette française sur un Mac. Deux parades :

* les TOUCHES PHYSIQUES (``decode_keys``) : l'écran transmet la position de
  chaque touche enfoncée, qui ne dépend ni du clavier du poste ni de son
  verrouillage des majuscules. Reste à savoir sur quel clavier la douchette
  est réglée : les réglages connus sont essayés, le QR-code reconnu tranche ;
* le TEXTE (``parse_dgi_qr``) quand les touches ne sont pas connues (saisie
  collée, ancien écran en cache) : la déformation est défaite pour chaque
  couple douchette / poste connu, verrouillage des majuscules compris.

Garde-fou : rien n'est JAMAIS appliqué « à l'aveugle ». Un texte corrigé
n'est retenu que s'il porte le domaine de la DGI suivi d'un UUID valide, et
que toutes les corrections possibles s'accordent sur cet UUID ; sinon il est
rejeté. Une table fausse ne peut donc pas fabriquer une facture : elle ne
reconnaît simplement rien.

Aucune dépendance Odoo : testable seul.
"""

import re

DGI_DOMAIN = 'fne.dgi.gouv.ci'
DGI_VERIFICATION_URL = 'https://www.services.fne.dgi.gouv.ci/fr/verification/%s'

# Une lecture ne dépasse jamais quelques centaines de caractères ; au-delà,
# ce n'est pas un QR-code (collage accidentel d'un document, par exemple).
MAX_SCAN_LENGTH = 2000

_UUID = re.compile(
    r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}',
    re.IGNORECASE)
# Caractères de contrôle qu'une douchette ajoute en préfixe ou suffixe
# (retour chariot, tabulation, séparateurs GS/RS des codes GS1…).
_CONTROL = re.compile(r'[\x00-\x1f\x7f]')

# ----------------------------------------------------------------------
# Claviers : ce que donne chaque touche physique
# ----------------------------------------------------------------------

# Touches physiques, rangée par rangée, sous leur nom normalisé
# (« KeyboardEvent.code » des navigateurs) : la POSITION de la touche, quel
# que soit le clavier réglé sur le poste.
_KEY_ROWS = (
    ('Backquote', 'Digit1', 'Digit2', 'Digit3', 'Digit4', 'Digit5', 'Digit6',
     'Digit7', 'Digit8', 'Digit9', 'Digit0', 'Minus', 'Equal'),
    ('KeyQ', 'KeyW', 'KeyE', 'KeyR', 'KeyT', 'KeyY', 'KeyU', 'KeyI', 'KeyO',
     'KeyP', 'BracketLeft', 'BracketRight', 'Backslash'),
    ('KeyA', 'KeyS', 'KeyD', 'KeyF', 'KeyG', 'KeyH', 'KeyJ', 'KeyK', 'KeyL',
     'Semicolon', 'Quote'),
    ('KeyZ', 'KeyX', 'KeyC', 'KeyV', 'KeyB', 'KeyN', 'KeyM', 'Comma',
     'Period', 'Slash'),
)
# Pavé numérique : identique sur tous les claviers.
_NUMPAD = dict(
    {'Numpad%d' % digit: str(digit) for digit in range(10)},
    NumpadDecimal='.', NumpadAdd='+', NumpadSubtract='-',
    NumpadMultiply='*', NumpadDivide='/')

_NONE = '\x00'  # touche sans caractère (ou touche morte) dans les rangées


class _Layout:
    """Un clavier : caractère de chaque touche, sans et avec Maj.

    ``caps`` dit ce que fait « Verr. Maj » sur un poste réglé ainsi :
    ``'shift'`` — il vaut la touche Maj pour TOUTES les touches (clavier
    français de Windows : les chiffres sortent sans Maj) ; ``'letters'`` —
    il inverse la casse des lettres seulement (clavier anglais) ;
    ``'upper'`` — il met les lettres en majuscules, accentuées comprises,
    sans toucher au reste (Mac).
    """

    def __init__(self, name, plain, shifted, caps, altgr=None):
        self.name = name
        self.caps = caps
        self.keys = {'Space': (' ', ' ')}
        for codes, low, high in zip(_KEY_ROWS, plain, shifted):
            for code, char, shifted_char in zip(codes, low, high):
                self.keys[code] = (
                    '' if char == _NONE else char,
                    '' if shifted_char == _NONE else shifted_char)
        self.altgr = dict(altgr or {})

    def char(self, code, shift=False, caps=False):
        """Caractère produit par une touche sur un poste réglé ainsi."""
        plain, shifted = self.keys[code]
        if not caps:
            return shifted if shift else plain
        if self.caps == 'shift':
            return plain if shift else shifted
        if self.caps == 'letters':
            if plain.isalpha():
                return plain if shift else shifted
            return shifted if shift else plain
        char = shifted if shift else plain
        upper = char.upper()
        return upper if char.isalpha() and len(upper) == 1 else char


_US = _Layout(
    'qwerty',
    ("`1234567890-=", "qwertyuiop[]\\", "asdfghjkl;'", "zxcvbnm,./"),
    ("~!@#$%^&*()_+", "QWERTYUIOP{}|", 'ASDFGHJKL:"', "ZXCVBNM<>?"),
    caps='letters')
# Clavier français des PC (Windows, Linux) : c'est aussi celui que les
# douchettes appellent « français ».
_FR_PC = _Layout(
    'azerty',
    ("²&é\"'(-è_çà)=", "azertyuiop\x00$*", "qsdfghjklmù", "wxcvbn,;:!"),
    ("\x001234567890°+", "AZERTYUIOP\x00£µ", "QSDFGHJKLM%", "WXCVBN?./§"),
    caps='shift',
    altgr={'Digit2': '~', 'Digit3': '#', 'Digit4': '{', 'Digit5': '[',
           'Digit6': '|', 'Digit7': '`', 'Digit8': '\\', 'Digit9': '^',
           'Digit0': '@', 'Minus': ']', 'Equal': '}', 'KeyE': '€'})
# Clavier français d'Apple : trois touches utiles diffèrent du PC
# (6 → « § », 8 → « ! », la touche de « / » donne « = »).
_FR_MAC = _Layout(
    'azerty-mac',
    ("@&é\"'(§è!çà)-", "azertyuiop\x00$`", "qsdfghjklmù", "wxcvbn,;:="),
    ("#1234567890°_", "AZERTYUIOP\x00*£", "QSDFGHJKLM%", "WXCVBN?./+"),
    caps='upper')

# Réglages de clavier d'une douchette, et claviers des postes.
_SCANNER_LAYOUTS = (_US, _FR_PC)
_HOST_LAYOUTS = (_FR_PC, _FR_MAC, _US)


def _typed_map(scanner, host, caps):
    """Caractère REÇU par le poste → caractère VOULU par la douchette."""
    mapping = {}
    for code in scanner.keys:
        for shift in (False, True):
            wanted = scanner.char(code, shift)
            received = host.char(code, shift, caps)
            if wanted and received:
                mapping.setdefault(received, wanted)
    return {received: wanted for received, wanted in mapping.items()
            if received != wanted}


class _Fix:
    """Correction d'un couple douchette / poste (Verr. Maj actif ou non)."""

    def __init__(self, scanner, host, caps):
        self.scanner = scanner
        self.host = host
        self.caps = caps
        self.mapping = _typed_map(scanner, host, caps)
        self.table = str.maketrans(self.mapping)


def _build_fixes():
    """Toutes les corrections utiles, les plus courantes d'abord."""
    fixes, seen = [], []
    for caps in (False, True):
        for scanner in _SCANNER_LAYOUTS:
            for host in _HOST_LAYOUTS:
                fix = _Fix(scanner, host, caps)
                if fix.mapping and fix.mapping not in seen:
                    seen.append(fix.mapping)
                    fixes.append(fix)
    return fixes


_FIXES = _build_fixes()
# « Verr. Maj » relâché en cours de lecture : sur un poste Windows en
# français, la première touche Maj de la douchette le désactive. Le début
# du texte est alors déformé d'une façon, la suite d'une autre.
_CAPS_RELEASED = [
    (_Fix(scanner, host, True), _Fix(scanner, host, False))
    for scanner in _SCANNER_LAYOUTS for host in _HOST_LAYOUTS]
_CAPS_RELEASED_MAX_LENGTH = 300

# Tables historiques (douchette anglaise sur poste français), conservées
# pour les tests et les modules qui les importent.
QWERTY_ON_AZERTY_WINDOWS = {
    '&': '1', 'é': '2', '"': '3', "'": '4', '(': '5',
    '-': '6', 'è': '7', '_': '8', 'ç': '9', 'à': '0',
    ')': '-', '°': '_', '!': '/', ';': ',', ':': '.',
    'q': 'a', 'a': 'q', 'z': 'w', 'w': 'z',
    'Q': 'A', 'A': 'Q', 'Z': 'W', 'W': 'Z',
    ',': 'm', '?': 'M', 'm': ';', 'M': ':',
}
QWERTY_ON_AZERTY_MAC = dict(
    QWERTY_ON_AZERTY_WINDOWS, **{'§': '6', '!': '8', '=': '/'})
QWERTY_ON_AZERTY_MAC.pop('-')
QWERTY_ON_AZERTY_MAC.pop('_')

KEYBOARD_LAYOUT_WARNING = (
    "Le clavier de la douchette ne correspond pas à celui du poste (ou "
    "« Verr. Maj » est actif) : le contenu a été corrigé automatiquement.")


def clean_scan(raw):
    """Texte lu, débarrassé des caractères de contrôle et des espaces de bord.

    Renvoie '' pour une lecture vide ou démesurée.
    """
    text = _CONTROL.sub('', raw or '').strip()
    return text if len(text) <= MAX_SCAN_LENGTH else ''


def _dgi_uuid(text):
    """UUID d'une adresse de vérification DGI, ou None."""
    if DGI_DOMAIN not in text.lower():
        return None
    match = _UUID.search(text)
    return match.group(0).lower() if match else None


# Texte CORRIGÉ : exigence plus forte que pour un texte lu tel quel. Le
# domaine doit être suivi, dans le chemin de l'adresse, d'un UUID entier.
_DGI_FIXED = re.compile(
    re.escape(DGI_DOMAIN) + r'/(?:[\w.~%-]+/)*(' + _UUID.pattern
    + r')(?![0-9a-z])', re.IGNORECASE)


_PLAIN_URL = re.compile(r'https?://[^\s/]+/\S*$')


def _dgi_fixed_uuid(text):
    match = _DGI_FIXED.search(text)
    return match.group(1).lower() if match else None


def _dgi_fixed_uuids(text):
    """UUID trouvés en défaisant chaque déformation de clavier connue."""
    found = set()
    for fix in _FIXES:
        uuid = _dgi_fixed_uuid(text.translate(fix.table))
        if uuid:
            found.add(uuid)
    if found or len(text) > _CAPS_RELEASED_MAX_LENGTH:
        return found
    for locked, released in _CAPS_RELEASED:
        start = text.translate(locked.table)
        end = text.translate(released.table)
        if DGI_DOMAIN not in (start + end).lower():
            continue
        for cut in range(1, len(text)):
            uuid = _dgi_fixed_uuid(start[:cut] + end[cut:])
            if uuid:
                found.add(uuid)
    return found


def parse_dgi_qr(raw):
    """Reconnaît le QR-code d'une facture certifiée par la DGI.

    Renvoie ``None`` si le texte n'en est pas un, sinon un dict :
    ``qr_uuid`` (minuscules), ``qr_url`` (adresse lue, ou adresse de
    vérification reconstituée si le texte a dû être corrigé) et
    ``layout_fixed`` (vrai si le clavier de la douchette ne correspondait pas
    à celui du poste).
    """
    text = clean_scan(raw)
    if not text:
        return None
    uuid = _dgi_uuid(text)
    if uuid:
        # Adresse lisible mais abîmée (majuscules du verrouillage…) :
        # c'est l'adresse de vérification propre qui est conservée.
        url = text if _PLAIN_URL.match(text) else DGI_VERIFICATION_URL % uuid
        return {'qr_uuid': uuid, 'qr_url': url, 'layout_fixed': False}
    found = _dgi_fixed_uuids(text)
    if len(found) != 1:
        return None  # rien, ou des corrections qui ne s'accordent pas
    uuid = found.pop()
    return {'qr_uuid': uuid, 'qr_url': DGI_VERIFICATION_URL % uuid,
            'layout_fixed': True}


# ----------------------------------------------------------------------
# Relecture par les touches physiques
# ----------------------------------------------------------------------

KEY_SHIFT = 1   # touche Maj enfoncée
KEY_ALTGR = 2   # touche AltGr (ou Alt) enfoncée


def _decode_with(layout, keys):
    chars = []
    for code, modifiers in keys:
        if code in _NUMPAD:
            chars.append(_NUMPAD[code])
            continue
        if code not in layout.keys:
            return ''
        if modifiers & KEY_ALTGR:
            char = layout.altgr.get(code, '')
        else:
            char = layout.char(code, bool(modifiers & KEY_SHIFT))
        if not char:
            return ''
        chars.append(char)
    return clean_scan(''.join(chars))


def decode_keys(keys):
    """Textes qu'une suite de touches physiques a pu vouloir dire.

    ``keys`` : liste de ``[code, modificateurs]`` transmise par l'écran
    (``code`` : nom de la touche physique ; modificateurs : ``KEY_SHIFT``,
    ``KEY_ALTGR``). Renvoie un texte par réglage de douchette connu (anglais,
    français), sans doublon ; une liste vide si la suite est absente,
    malformée ou contient une touche inconnue. C'est à l'appelant de
    reconnaître le bon : aucun de ces textes n'est une vérité à lui seul.
    """
    if not isinstance(keys, (list, tuple)) or not keys \
            or len(keys) > MAX_SCAN_LENGTH:
        return []
    strokes = []
    for key in keys:
        if not isinstance(key, (list, tuple)) or len(key) != 2:
            return []
        code, modifiers = key
        if not isinstance(code, str) or isinstance(modifiers, bool) \
                or not isinstance(modifiers, int):
            return []
        strokes.append((code, modifiers))
    texts = []
    for layout in _SCANNER_LAYOUTS:
        text = _decode_with(layout, strokes)
        if text and text not in texts:
            texts.append(text)
    return texts


# ----------------------------------------------------------------------
# QR-code de contrôle : « Tester la douchette »
# ----------------------------------------------------------------------

# Affiché à l'écran par le poste de scan. Il contient les caractères que les
# dispositions de clavier déplacent (chiffres, a/q, z/w, m, ponctuation) et
# les deux casses : sa relecture dit si la douchette est bien réglée.
SCANNER_TEST_TEXT = 'ICP-TEST-DOUCHETTE/0123456789/azqwm/AZQWM/:.,;-_'


def check_scanner_test(raw):
    """Diagnostic de la relecture du QR-code de contrôle.

    Renvoie ``None`` si le texte n'est pas ce QR-code, sinon ``'ok'``,
    ``'caps'`` (verrouillage des majuscules actif sur le poste),
    ``'qwerty'`` (douchette en clavier anglais sur poste français) ou
    ``'layout'`` (autre désaccord entre la douchette et le poste).
    """
    text = clean_scan(raw)
    if not text:
        return None
    if text == SCANNER_TEST_TEXT:
        return 'ok'
    if text.swapcase() == SCANNER_TEST_TEXT:
        return 'caps'
    for fix in _FIXES:
        fixed = text.translate(fix.table)
        if fix.caps:
            # Verr. Maj peut écraser la casse (Mac) : comparée sans elle.
            if fixed.lower() == SCANNER_TEST_TEXT.lower():
                return 'caps'
        elif fixed == SCANNER_TEST_TEXT:
            return 'qwerty' if fix.scanner is _US else 'layout'
    return None
