"""Bibliothèque de parcours: ceux du compteur, ceux de Komoot et les fichiers GPX réunis en UNE liste (un parcours = une ligne).

Rapprochement d'un parcours du compteur et d'un parcours Komoot: d'abord par l'identifiant Komoot que FlowSync (et ce programme) inscrit
dans le fichier du compteur, sinon par le nom. Le statut « synchronisé » se décide sur la TRACE, pas sur le nom: on compare la trace du
compteur à celle du GPX Komoot (écart moyen et longueur), car on peut modifier une trace dans Komoot sans en changer le nom.
"""
import glob
import json
import math
import os
import re
import threading
import time
import unicodedata

from . import journal, route

LOG = journal.get("parcours")

SYNC_BASE_M, SYNC_PER_KM_M = 12.0, 0.06   # écart moyen toléré (m) = 12 + 0,06 × longueur (km)
SYNC_MAX_KM_PCT = 3.0                     # écart de longueur toléré
_MEM = {}                # résultats mémorisés: (chemin, date de modification) -> données
_LOCK = threading.RLock()


def norm(s):
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def _thumb_track(pts, n=120):
    step = max(1, len(pts) // n)
    out = [[round(p[0], 5), round(p[1], 5)] for p in pts[::step]]
    last = [round(pts[-1][0], 5), round(pts[-1][1], 5)]
    return out if out[-1] == last else out + [last]


def tracks_match(a, b):
    """(écart moyen en m, écart de longueur en %, vrai si les deux traces sont les mêmes à la tolérance près)."""
    if len(a) < 2 or len(b) < 2:
        return None, None, False
    key = _match_key(a, b)
    if key not in _MATCH:  # mémorisé: la liste est reconstruite à chaque clic
        _MATCH[key] = _tracks_match(a, b)
    return _MATCH[key]


def _match_key(a, b):
    return len(a), len(b), hash(tuple(map(tuple, a))), hash(tuple(map(tuple, b)))


def _known_match(a, b):
    """Résultat d'une comparaison déjà faite ; None s'il reste à la faire."""
    if len(a) < 2 or len(b) < 2:
        return None, None, False
    return _MATCH.get(_match_key(a, b))


_MATCH = {}


def _tracks_match(a, b):
    def length(p):
        return sum(math.hypot((q[0] - r[0]) * 111.2, (q[1] - r[1]) * 111.32 * math.cos(math.radians(r[0]))) for r, q in zip(p, p[1:]))

    def mean_to(src, ref):
        lat0 = sum(p[0] for p in ref) / len(ref)
        ky, kx = 111200.0, 111320.0 * math.cos(math.radians(lat0))
        dense = []
        for p, q in zip(ref, ref[1:]):
            n = max(1, int(math.hypot((q[0] - p[0]) * ky, (q[1] - p[1]) * kx) / 100))
            dense += [(p[0] + (q[0] - p[0]) * i / n, p[1] + (q[1] - p[1]) * i / n) for i in range(n)]
        dense.append(ref[-1])
        near = _Nearest([(d[0] * ky, d[1] * kx) for d in dense])
        sample = src[::max(1, len(src) // 150)]
        return sum(near.distance(p[0] * ky, p[1] * kx) for p in sample) / len(sample)

    mean = (mean_to(a, b) + mean_to(b, a)) / 2
    la, lb = length(a), length(b)
    pct = abs(la - lb) / (lb or 1) * 100
    # tolérance de l'écart moyen proportionnelle à la longueur: la simplification de FlowSync (~450 points) écarte d'autant plus
    # que le parcours est long (observé: 1,7 m pour 15 km, 10 m pour 49 km, 14,8 m pour 215 km); une trace décalée de 20 à 30 m est refusée
    tol = SYNC_BASE_M + SYNC_PER_KM_M * lb
    same = mean < tol and pct < SYNC_MAX_KM_PCT
    # un détour court sur un long parcours se noie dans la moyenne: on refuse aussi tout passage qui s'écarte franchement de l'autre trace
    if same and max(_stray_m(a, b), _stray_m(b, a)) >= SYNC_STRAY_RUN_M:
        same = False
    return round(mean, 1), round(pct, 2), same


class _Nearest:
    """Distance au plus proche d'un ensemble de points (y, x) en mètres. Les points sont rangés dans une grille: on ne regarde que les
    cases voisines, au lieu de tous les points (la première liste de plus de cent parcours prenait des dizaines de secondes)."""
    CELL, RINGS = 200.0, 12

    def __init__(self, points):
        self.points, self.grid = points, {}
        for y, x in points:
            self.grid.setdefault((int(y // self.CELL), int(x // self.CELL)), []).append((y, x))

    def distance(self, y, x):
        cy, cx, best = int(y // self.CELL), int(x // self.CELL), math.inf
        for r in range(self.RINGS + 1):  # anneaux de cases de plus en plus larges
            for i in range(-r, r + 1):
                for j in (range(-r, r + 1) if abs(i) == r else (-r, r)):
                    for v, u in self.grid.get((cy + i, cx + j), ()):
                        d = math.hypot(y - v, x - u)
                        if d < best:
                            best = d
            if best <= r * self.CELL:  # tout point non encore regardé est plus loin que cela
                return best
        return min(math.hypot(y - v, x - u) for v, u in self.points)  # traces très éloignées: on regarde tout


SYNC_STRAY_M = 150.0  # au-delà de cet éloignement, un point n'est plus « sur » l'autre trace (la simplification reste bien en dessous)
SYNC_STRAY_RUN_M = 200.0  # longueur continue hors trace à partir de laquelle les parcours sont différents
_STEP_M = 50.0


def _resample(p, ky, kx):
    """Points espacés d'au plus _STEP_M le long de la trace, en mètres (y, x)."""
    out = []
    for q, r in zip(p, p[1:]):
        y0, x0, y1, x1 = q[0] * ky, q[1] * kx, r[0] * ky, r[1] * kx
        n = max(1, int(math.ceil(math.hypot(y1 - y0, x1 - x0) / _STEP_M)))
        out += [(y0 + (y1 - y0) * i / n, x0 + (x1 - x0) * i / n) for i in range(n)]
    out.append((p[-1][0] * ky, p[-1][1] * kx))
    return out


def _stray_m(src, ref):
    """Plus longue portion continue de `src` (en m) située à plus de SYNC_STRAY_M de `ref`. Coût linéaire (grille)."""
    lat0 = sum(p[0] for p in ref) / len(ref)
    ky, kx = 111200.0, 111320.0 * math.cos(math.radians(lat0))
    size = SYNC_STRAY_M
    grid = {}
    for y, x in _resample(ref, ky, kx):
        grid.setdefault((int(y // size), int(x // size)), []).append((y, x))
    longest = run = 0.0
    prev = None
    for y, x in _resample(src, ky, kx):
        cy, cx = int(y // size), int(x // size)
        near = any((y - v) ** 2 + (x - u) ** 2 <= size * size
                   for i in (-1, 0, 1) for j in (-1, 0, 1) for v, u in grid.get((cy + i, cx + j), ()))
        if near:
            run = 0.0
        elif prev is not None:
            run += math.hypot(y - prev[0], x - prev[1])
            longest = max(longest, run)
        prev = (y, x)
    return longest


def _ascent(vals):
    asc, ref = 0.0, vals[0]
    for v in vals:
        d = v - ref
        if d >= 3:
            asc, ref = asc + d, v
        elif d <= -3:
            ref = v
    return round(asc)


# ---------------------------------------------------------------------------------------------------- sources

def _iso(x):
    """Date/heure -> « AAAA-MM-JJ HH:MM:SS » (triable comme du texte). Accepte datetime, époque, ou texte ISO (Komoot: 2026-11-09T18:20:11.123Z)."""
    import time as _t

    if x is None or x == "":
        return ""
    if isinstance(x, (int, float)):
        return _t.strftime("%Y-%m-%d %H:%M:%S", _t.localtime(x))
    if hasattr(x, "strftime"):
        return x.strftime("%Y-%m-%d %H:%M:%S")
    return str(x)[:19].replace("T", " ")


def komoot_epoch(text):
    """« 2026-11-09T18:20:11.123Z » (date de modification donnée par Komoot) -> secondes depuis 1970 ; None si illisible."""
    from datetime import datetime, timezone

    try:
        d = datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def is_stale(tour, path, mtime=None):
    """Vrai si le parcours a été modifié sur Komoot après le téléchargement de ce GPX."""
    changed = komoot_epoch((tour or {}).get("changed"))
    try:
        return changed is not None and changed > (os.path.getmtime(path) if mtime is None else mtime) + 60
    except OSError:
        return False


def device_routes(dirs, live=None):
    """Parcours du compteur. `live`: liste déjà lue sur le compteur (service.list_routes); sinon la copie locale de la sauvegarde."""
    if live is not None:
        return [{"slot": x["slot"], "name": x["name"], "km": x["km"], "points": x["points"], "dplus": (x.get("stats") or {}).get("ascent"),
                 "pts": [tuple(p) for p in x.get("track") or []], "source_id": x.get("source_id")} for x in live if x.get("points")]
    out = []
    for f in sorted(glob.glob(os.path.join(dirs.backup, "*", "U", "0", "ROUTES", "*", "PROUTE.BPB"))):
        key = (f, os.path.getmtime(f))
        if key not in _MEM:
            try:
                with open(f, "rb") as fh:
                    r = route.decode(fh.read())
                ll = route.route_to_latlon(r)
                _MEM[key] = {"slot": int(os.path.basename(os.path.dirname(f))), "name": r["name"], "km": round(r["length"] / 1000, 1),
                             "points": len(r["points"]), "dplus": _ascent([p[3] for p in r["points"]]), "pts": ll, "source_id": r["source_id"],
                             "modified": _iso(r.get("modified") or r.get("created")), "created": _iso(r.get("created"))}
            except Exception:  # noqa: BLE001 - un fichier illisible n'empêche pas les autres
                _MEM[key] = None
        if _MEM[key]:
            out.append(dict(_MEM[key]))
    return sorted(out, key=lambda x: x["slot"])


def gpx_files(dirs):
    """GPX du dossier des parcours: {nom de fichier: {name, km, dplus, pts, komoot_id}}."""
    with _LOCK:  # plusieurs demandes en même temps: un seul lit les fichiers, les autres profitent de sa mémoire
        return _gpx_files(dirs)


def _gpx_keys(dirs):
    """(chemin, date de modification) de chaque GPX du dossier des parcours. Le dossier est lu d'un seul coup: pendant la
    préparation en fond, une question au disque par fichier ralentissait la liste immédiate de plusieurs secondes."""
    out = []
    try:
        with os.scandir(dirs.routes_in) as entries:
            for e in entries:
                if e.name.lower().endswith(".gpx") and not e.name.startswith(".") and e.is_file():
                    out.append((os.path.join(dirs.routes_in, e.name), e.stat().st_mtime))
    except OSError:  # dossier absent
        pass
    return sorted(out)


def _file_kid(path):
    m = re.match(r"\d{4}-\d{2}-\d{2}_(\d+)_", os.path.basename(path))
    return m.group(1) if m else None


def _read_entry(key):
    """Lit un GPX et le garde en mémoire (None s'il est illisible)."""
    f, mtime = key
    try:
        pts, name = route.read_gpx(f)
        st = route.gpx_stats(pts)
        _MEM[key] = {"name": name or route.name_from_filename(f), "km": st["km"], "dplus": st["ascent"] if st["has_ele"] else None,
                     "pts": [(a, b) for a, b, _ in pts], "komoot_id": _file_kid(f), "points": len(pts), "modified": _iso(mtime), "mtime": mtime}
    except Exception:  # noqa: BLE001
        _MEM[key] = None
    return _MEM[key]


def _gpx_files(dirs, quick=False):
    """`quick`: rien n'est lu ; un fichier pas encore lu n'a que ce que dit son nom (« unread »)."""
    out = {}
    for key in _gpx_keys(dirs):
        f, mtime = key
        if key not in _MEM:
            if quick:
                out[os.path.basename(f)] = {"name": route.name_from_filename(f), "km": None, "dplus": None, "pts": None,
                                            "komoot_id": _file_kid(f), "points": None, "modified": _iso(mtime), "mtime": mtime, "unread": True}
                continue
            _read_entry(key)
        if _MEM[key]:
            out[os.path.basename(f)] = _MEM[key]
    return out


def _cache_path(dirs):
    return os.path.join(dirs.root, "parcours", "komoot.json")


def komoot_cache(dirs):
    try:
        with open(_cache_path(dirs), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"tours": [], "fetched": None}


def cached_kinds(cache):
    """Listes Komoot choisies: « planned » (itinéraires planifiés) et/ou « recorded » (sorties enregistrées)."""
    return cache.get("kinds") or [cache.get("kind") or "planned"]  # « kind » : ancien cache, une seule liste


# GPX téléchargés par ce programme (voir komoot.gpx_filename): les seuls qu'il se permet de ranger
APP_GPX = re.compile(r"^(?:\d{4}-\d{2}-\d{2}|komoot)_(\d+)_.* - komoot\.gpx$")
DELETED_DIR = "supprimés de Komoot"


def _known_tours(cache):
    """{numéro: liste} de tous les tours dont on se souvient: listes cochées, décochées, ou disparus sans preuve de suppression."""
    known = {**(cache.get("pending") or {}), **(cache.get("hidden") or {})}
    for t in cache["tours"]:
        known[str(t["id"])] = t.get("kind") or cache.get("kind") or "planned"
    return known


def deleted_tours(dirs, tours, sure):
    """{numéro: liste} des tours supprimés sur Komoot. `tours`: ce qui vient d'être lu ; `sure`: les listes lues en entier et non vides.
    Quand les deux listes sont sûres, un GPX téléchargé qui ne figure dans aucune vient aussi d'un tour supprimé (liste inconnue: «»)."""
    current = {str(t["id"]) for t in tours}
    gone = {i: k for i, k in _known_tours(komoot_cache(dirs)).items() if k in sure and i not in current}
    if {"planned", "recorded"} <= set(sure):
        try:
            names = os.listdir(dirs.routes_in)
        except OSError:
            names = []
        for name in names:
            m = APP_GPX.match(name)
            if m and m.group(1) not in current:
                gone.setdefault(m.group(1), "")
    return gone


def put_away(dirs, ids):
    """Déplace les GPX téléchargés de ces tours dans « supprimés de Komoot »: rien n'est effacé."""
    import time

    try:
        names = os.listdir(dirs.routes_in)
    except OSError:
        return 0
    moved = 0
    for name in names:
        m = APP_GPX.match(name)
        if m and m.group(1) in ids:
            dest = os.path.join(dirs.routes_in, DELETED_DIR)
            os.makedirs(dest, exist_ok=True)
            os.replace(os.path.join(dirs.routes_in, name), os.path.join(dest, f"{time.strftime('%Y%m%d-%H%M%S')}_{name}"))
            moved += 1
    return moved


def save_komoot_cache(dirs, tours, kinds="planned", gone=None):
    """Garde les tours des listes choisies. Les numéros des listes décochées sont retenus (« hidden ») pour que leurs GPX déjà
    téléchargés, qui restent sur le PC, ne réapparaissent pas comme de simples fichiers."""
    import time

    kinds = [kinds] if isinstance(kinds, str) else list(kinds)
    old = komoot_cache(dirs)
    known = _known_tours(old)
    tours = [{**t, "kind": t.get("kind") or kinds[0]} for t in tours]
    current = {str(t["id"]) for t in tours}
    deleted = {i: k for i, k in {**(old.get("deleted") or {}), **(gone or {})}.items() if i not in current}
    hidden = {i: k for i, k in known.items() if k not in kinds and i not in current and i not in deleted}
    pending = {i: k for i, k in known.items() if k in kinds and i not in current and i not in deleted}
    os.makedirs(os.path.dirname(_cache_path(dirs)), exist_ok=True)
    with open(_cache_path(dirs), "w", encoding="utf-8") as f:
        json.dump({"tours": tours, "fetched": time.strftime("%Y-%m-%d %H:%M:%S"), "kinds": kinds, "hidden": hidden, "pending": pending,
                   "deleted": deleted}, f, ensure_ascii=False)


# ---------------------------------------------------------------------------------------------------- fusion

def build(dirs, live_device=None):
    """Liste unique. Un parcours présent à la fois sur le compteur et dans Komoot n'apparaît qu'une fois."""
    with _LOCK:
        return _build(dirs, live_device)


def _build(dirs, live_device=None, quick=False, need=None):
    """`quick`: la liste tout de suite, sans lire de GPX ni comparer de traces ; ce qui manque est marqué « pending ».
    `need`: l'élément à compléter quand même (celui dont on demande le détail)."""
    dev = device_routes(dirs, live_device)
    files = _gpx_files(dirs, quick)
    cache = komoot_cache(dirs)
    tours = cache["tours"]
    hidden = cache.get("hidden") or {}                     # numéros des listes Komoot décochées
    deleted = cache.get("deleted") or {}                   # numéros des tours supprimés sur Komoot
    by_id = {str(t["id"]): t for t in tours}
    recorded = {i for i, t in by_id.items() if t.get("kind") == "recorded"} | {i for i, k in hidden.items() if k == "recorded"}
    used_files, used_tours, items = set(), set(), []

    def ready(fn, item_id):
        g = files[fn]
        if g.get("unread") and item_id == need:
            g = files[fn] = _read_entry((os.path.join(dirs.routes_in, fn), g["mtime"])) or g
        return g

    def file_for(kid, name):
        if kid:
            same = [fn for fn, g in files.items() if g["komoot_id"] == str(kid) and fn not in used_files]
            if same:  # parcours renommé puis retéléchargé: le fichier le plus récent fait foi, les autres ne sont pas listés à part
                used_files.update(same)
                return max(same, key=lambda fn: files[fn]["mtime"])
            if str(kid) in recorded:
                return None  # les sorties enregistrées ont souvent le même nom générique: jamais de rapprochement par le nom
        n = norm(name)
        for fn, g in files.items():
            other = g["komoot_id"] and (kid or g["komoot_id"] in recorded)  # trace d'un autre tour Komoot: pas la nôtre
            if fn not in used_files and not other and (norm(g["name"]) == n or norm(route.name_from_filename(fn)) == n):
                return fn
        return None

    for d in dev:
        kid = d.get("source_id") if d.get("source_id") in by_id else None
        n = norm(d["name"])
        if not kid:
            for t in (t for t in tours if str(t["id"]) not in recorded):
                tn = norm(t["name"])
                if str(t["id"]) not in used_tours and (tn == n or norm(route.safe_name(t["name"])) == n or (len(n) >= 20 and tn.startswith(n[:20]))):
                    kid = str(t["id"])
                    break
        if not kid and d.get("source_id"):
            kid = d["source_id"]  # identifiant Komoot connu même si Komoot n'est pas connecté
        fn = file_for(kid, d["name"])
        t = by_id.get(str(kid)) if kid else None
        iid = f"d{d['slot']}"
        status, mean, pct, pending = None, None, None, False
        if fn:
            g = ready(fn, iid)
            if g.get("unread"):
                pending = True
            elif d["pts"]:
                res = _known_match(d["pts"], g["pts"]) if quick and iid != need else tracks_match(d["pts"], g["pts"])
                if res is None:
                    pending = True
                else:
                    mean, pct, same = res
                    status = "sync" if same else ("diff" if mean is not None else None)
            used_files.add(fn)
        if kid:
            used_tours.add(str(kid))
        items.append({"id": iid, "pending": pending, "name": d["name"], "km": d["km"], "dplus": d["dplus"], "points": d["points"], "slot": d["slot"], "on_device": True,
                      "komoot_id": kid, "file": fn, "duration": (t or {}).get("duration_s") or None, "source": "komoot" if (t or kid) else "compteur", "status": status, "mean_m": mean, "km_diff_pct": pct,
                      "track": _thumb_track(d["pts"]) if d["pts"] else [], "date": (t or {}).get("date"),
                      "created": _iso((t or {}).get("date")) or d.get("created", ""), "changed": _iso((t or {}).get("changed")),
                      # tri « Date »: comme Komoot (dernière modification sur Komoot) ; sans Komoot, la date du parcours dans le compteur
                      "modified": _iso((t or {}).get("changed") or (t or {}).get("date")) if t else _iso(d.get("modified"))})
    for t in tours:
        if str(t["id"]) in used_tours:
            continue
        fn = file_for(t["id"], t["name"])
        g = ready(fn, f"k{t['id']}") if fn else None
        if fn:
            used_files.add(fn)
        pending = bool(g and g.get("unread"))
        if pending:
            g = None  # en attendant: les chiffres donnés par Komoot
        items.append({"id": f"k{t['id']}", "pending": pending, "name": t["name"], "km": g["km"] if g else t["km"], "dplus": g["dplus"] if g else t.get("up"), "points": g["points"] if g else None,
                      "slot": None, "on_device": False, "komoot_id": str(t["id"]), "duration": t.get("duration_s") or None, "file": fn, "source": "komoot", "status": None, "mean_m": None,
                      "km_diff_pct": None, "track": _thumb_track(g["pts"]) if g else [], "date": t.get("date"),
                      "created": _iso(t.get("date")), "changed": _iso(t.get("changed")),
                      "modified": _iso(t.get("changed") or t.get("date"))})
    for fn, g in files.items():
        if fn in used_files or g["komoot_id"] in hidden:
            continue
        g = ready(fn, f"f{fn}")
        if g.get("unread"):
            continue  # un GPX seul apparaît une fois lu
        items.append({"id": f"f{fn}", "pending": False, "name": g["name"], "km": g["km"], "dplus": g["dplus"], "points": g["points"], "slot": None, "on_device": False,
                      "komoot_id": g["komoot_id"], "duration": None, "file": fn, "source": "gpx", "status": None, "mean_m": None, "km_diff_pct": None,
                      "track": _thumb_track(g["pts"]), "date": None, "created": g.get("modified", ""), "changed": "",
                      "modified": g.get("modified", "")})
    for it in items:
        it["recorded"] = str(it["komoot_id"]) in recorded and str(it["komoot_id"]) in by_id
        it["deleted"] = str(it["komoot_id"]) in deleted and str(it["komoot_id"]) not in by_id
        it["stale"] = bool(it["file"] and it["komoot_id"] and is_stale(by_id.get(str(it["komoot_id"])), os.path.join(dirs.routes_in, it["file"]),
                                                                      files[it["file"]]["mtime"]))
    return items


# ------------------------------------------------------------------------------- affichage au fur et à mesure

PROGRESS = {"done": 0, "total": 0}  # GPX lus par la préparation en cours
_PREP = None
_PREP_LOCK = threading.Lock()
_FAILED = False


def _unread(dirs):
    return [k for k in _gpx_keys(dirs) if k not in _MEM]


def prepare(dirs):
    """Lit tous les GPX (ceux des parcours du compteur d'abord, puis les plus récents) et compare les traces. Renvoie le
    nombre de parcours. PROGRESS dit où l'on en est."""
    with _LOCK:
        linked = {}  # fichier -> parcours du compteur à comparer
        dev = {f"d{d['slot']}": d for d in device_routes(dirs)}
        for it in _build(dirs, quick=True):
            if it["on_device"] and it["file"]:
                linked[it["file"]] = dev[it["id"]]
        keys = sorted(_unread(dirs), key=lambda k: (os.path.basename(k[0]) in linked, os.path.basename(k[0])), reverse=True)
        PROGRESS.update(done=0, total=len(keys))
        for n, key in enumerate(keys, 1):
            g, d = _read_entry(key), linked.get(os.path.basename(key[0]))
            if g and d and d["pts"]:
                tracks_match(d["pts"], g["pts"])
            PROGRESS["done"] = n
        return len(_build(dirs))


def start_preparing(dirs):
    """Lance la préparation en tâche de fond, sauf si elle tourne déjà."""
    global _PREP

    def run():
        global _FAILED
        t0 = time.time()
        try:
            n = prepare(dirs)
        except Exception as e:  # noqa: BLE001 - la demande suivante refait tout au premier plan et dit l'erreur
            _FAILED = True
            LOG.error("Préparation de la liste des parcours: %s", e, exc_info=True)
            return
        LOG.info("Liste des parcours préparée: %d parcours en %.1f s", n, time.time() - t0)

    with _PREP_LOCK:
        if _PREP is not None and _PREP.is_alive():
            return
        PROGRESS.update(done=0, total=len(_unread(dirs)))
        _PREP = threading.Thread(target=run, daemon=True)
        _PREP.start()


def library(dirs):
    """Pour la page: (liste, None) quand tout est lu ; sinon (liste immédiate, avancement) pendant que la préparation tourne."""
    global _FAILED
    if _FAILED:
        _FAILED = False
        return build(dirs), None
    items = _build(dirs, quick=True)
    if not _unread(dirs) and not any(i["pending"] for i in items):
        return items, None
    start_preparing(dirs)
    return items, dict(PROGRESS)


def traces_to_fetch(dirs):
    """(à retélécharger, manquantes): numéros des tours des listes choisies dont le GPX est plus ancien que la dernière
    modification sur Komoot, ou absent du PC (les plus récents d'abord)."""
    known = {str(t["id"]) for t in komoot_cache(dirs)["tours"]}
    items = sorted((i for i in build(dirs) if str(i["komoot_id"]) in known), key=lambda i: i["modified"] or "", reverse=True)
    stale = list(dict.fromkeys(str(i["komoot_id"]) for i in items if i["stale"]))
    have = {str(i["komoot_id"]) for i in items if i["file"]}
    return stale, list(dict.fromkeys(str(i["komoot_id"]) for i in items if str(i["komoot_id"]) not in have))


def detail(dirs, item_id):
    """Détail d'un élément pour la page: chiffres, tracé, profil, et la trace Komoot à comparer si elle diffère de celle du compteur."""
    from . import service

    # sans attendre la préparation de toute la liste: seul le parcours demandé est complété
    item = next((i for i in _build(dirs, quick=True, need=item_id) if i["id"] == item_id), None)
    if not item:
        return {"error": "parcours introuvable"}
    out = {"item": item}
    gpx = os.path.join(dirs.routes_in, item["file"]) if item.get("file") else None
    if item["on_device"]:
        f = glob.glob(os.path.join(dirs.backup, "*", "U", "0", "ROUTES", str(item["slot"]), "PROUTE.BPB"))
        if not f:
            return {"error": "copie locale du parcours absente: lisez le compteur d'abord", "item": item}
        with open(f[0], "rb") as fh:
            r = route.decode(fh.read())
        ll = route.route_to_latlon(r)
        out["stats"] = route.gpx_stats([(la, lo, r["alt"] + p[3]) for (la, lo), p in zip(ll, r["points"])])
        step = max(1, len(ll) // 400)
        out["track"] = [[round(a, 5), round(b, 5)] for a, b in ll[::step]] + [[round(ll[-1][0], 5), round(ll[-1][1], 5)]]
        out["device_points"] = len(r["points"])
        if gpx and os.path.isfile(gpx) and item["status"] == "diff":
            pts = _gpx_files(dirs, quick=True)[item["file"]]["pts"]
            s2 = max(1, len(pts) // 400)
            out["other_track"] = [[round(a, 5), round(b, 5)] for a, b in pts[::s2]]
    elif gpx and os.path.isfile(gpx):
        out["preview"] = service.preview_route(gpx)
        out["preview"]["file"] = item["file"]
    else:
        out["need_download"] = True
    return out


def points_of_item(dirs, item_id, live_device=None):
    """Points (lat, lon) complets d'un élément de la bibliothèque, pour la couverture et la carte."""
    if item_id.startswith("d"):
        for d in device_routes(dirs, None):
            if f"d{d['slot']}" == item_id:
                return d["pts"]
    fn = item_id[1:] if item_id.startswith("f") else None
    files = gpx_files(dirs)
    if item_id.startswith("k"):
        kid = item_id[1:]
        fn = next((n for n, g in files.items() if g["komoot_id"] == kid), None)
    return files[fn]["pts"] if fn in files else []
