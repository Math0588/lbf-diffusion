"""Diffuseur cloud — publie la réserve sur Instagram, même PC éteint.

Tourne dans GitHub Actions (cron horaire), bibliothèque standard Python uniquement.
API Instagram (graph.facebook.com, Page Facebook reliée ou connexion unifiée). Le dépôt est PRIVÉ : aucune
adresse publique. La vidéo est stockée comme fichier de la release privée « reserve » du dépôt, téléchargée
dans le runner, puis envoyée directement à Instagram (envoi « resumable » vers rupload.facebook.com).

Garanties :
- LIVE_PUBLISH != "true"  → simulation explicite, jamais de statut « published ».
- Créneaux Europe/Paris (state/control.json « slots »), pas de rafale après panne (2 h 30 minimum).
- Identifiant du conteneur persisté AVANT publication ; un timeout donne « publication_uncertain »
  puis une réconciliation (lecture des derniers médias) au lieu d'un nouvel essai aveugle.
- Le jeton n'est jamais écrit dans les journaux.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
RESERVE = ROOT / "reserve"
STATE = ROOT / "state"
TZ = ZoneInfo("Europe/Paris")
# Connexion unifiée (recommandée par Meta depuis 2026) : graph.facebook.com ; jeton « utilisateur système »
GRAPH = os.environ.get("IG_API_HOST", "").strip() or "https://graph.facebook.com"
VER = os.environ.get("IG_GRAPH_VERSION", "").strip() or "v27.0"


def env(k, d=""):
    return os.environ.get(k, d).strip()


def now():
    return dt.datetime.now(TZ)


def _clean(name, data):
    # "_this_run" ne vit qu'en mémoire (un échec n'est pas retenté dans le même passage) : jamais sur disque
    if name == "publications.json" and isinstance(data, list):
        return [{k: v for k, v in p.items() if k != "_this_run"} for p in data]
    return data


def load(name, default):
    p = STATE / name
    return _clean(name, json.loads(p.read_text(encoding="utf-8"))) if p.exists() else default


def save(name, data):
    STATE.mkdir(exist_ok=True)
    (STATE / name).write_text(json.dumps(_clean(name, data), ensure_ascii=False, indent=2), encoding="utf-8")


def log(msg):
    tok = env("IG_ACCESS_TOKEN")
    if tok:
        msg = msg.replace(tok, "***")
    print(f"[{now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status, self.body = status, body


def call(method, path, params=None, timeout=60):
    params = dict(params or {})
    params["access_token"] = env("IG_ACCESS_TOKEN")
    url = path if path.startswith("http") else f"{GRAPH}/{VER}/{path}"
    data = None
    if method == "GET":
        url += "?" + urllib.parse.urlencode(params)
    else:
        data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(url, data=data, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise ApiError(e.code, e.read().decode(errors="replace"))


NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip() or "lbf-rt4302ma2hm2xx23yo"


def phone(title: str, body: str, click: str | None = None, urgent: bool = False):
    """Notification sur le téléphone du propriétaire (appli ntfy, abonnement au sujet NTFY_TOPIC). Jamais bloquant."""
    if not NTFY_TOPIC or env("LIVE_PUBLISH") != "true":
        return
    msg = {"topic": NTFY_TOPIC, "title": title, "message": body, "tags": ["warning" if urgent else "tada"],
           "priority": 4 if urgent else 3}
    if click:
        msg["click"] = click
    try:
        urllib.request.urlopen(urllib.request.Request("https://ntfy.sh/", data=json.dumps(msg).encode("utf-8"),
                                                      headers={"Content-Type": "application/json"}, method="POST"),
                               timeout=15)
    except Exception as e:
        log(f"notification téléphone impossible ({type(e).__name__})")


def notify(kind, text):
    """Exception concrète → fichier d'alertes (visible dans le dépôt et le tableau de bord). Pas de demande
    d'approbation pour les opérations courantes."""
    alerts = load("alerts.json", [])
    today = now().date().isoformat()
    if kind in ("token", "publish") and not any(a.get("kind") == kind and a.get("at", "")[:10] == today for a in alerts):
        phone("Le Bordel Français : publication bloquée", text[:300], urgent=True)
    alerts.append({"at": now().isoformat(), "kind": kind, "text": text})
    save("alerts.json", alerts[-200:])
    log(f"ALERTE {kind}: {text}")


# ----------------------------------------------------------------------------- jeton

def maybe_refresh_token():
    """Jeton long Instagram : 60 jours, rafraîchissable s'il a ≥ 24 h et n'a pas expiré.
    Le nouveau jeton est écrit dans le secret GitHub via `gh secret set` (PAT dédié, droit Secrets: write)."""
    if "graph.instagram.com" not in GRAPH:
        return  # connexion unifiée : jeton sans expiration (choisi dans la configuration Meta)
    meta = load("token.json", {})
    last = meta.get("refreshed_at")
    if last and (now() - dt.datetime.fromisoformat(last)).days < 7:
        return
    if env("LIVE_PUBLISH") != "true":
        return
    try:
        r = call("GET", f"{GRAPH}/refresh_access_token", {"grant_type": "ig_refresh_token"})
    except ApiError as e:
        notify("token", f"Rafraîchissement du jeton impossible ({e.status}). Reconnexion du propriétaire "
                        f"probablement nécessaire.")
        return
    new = r.get("access_token")
    if new and env("GH_SECRETS_TOKEN"):
        import subprocess
        p = subprocess.run(["gh", "secret", "set", "IG_ACCESS_TOKEN", "--body", new],
                           env={**os.environ, "GH_TOKEN": env("GH_SECRETS_TOKEN")}, capture_output=True, text=True)
        if p.returncode != 0:
            notify("token", "Nouveau jeton obtenu mais non enregistré dans les secrets GitHub.")
            return
    elif new:
        notify("token", "Jeton rafraîchi côté Meta mais GH_SECRETS_TOKEN absent : l'ancien reste valable "
                        "jusqu'à son expiration, ajouter GH_SECRETS_TOKEN.")
    meta["refreshed_at"] = now().isoformat()
    meta["expires_in_s"] = r.get("expires_in")
    save("token.json", meta)


# ----------------------------------------------------------------------------- publication

RELEASE = "reserve"
# Vidéos fabriquées dans GitHub Actions par le dépôt studio (release publique « reserve »)
STUDIO = os.environ.get("STUDIO_REPO", "").strip() or "Math0588/lbf-studio"
STUDIO_DL = f"https://github.com/{STUDIO}/releases/download/reserve"


def _get(url, timeout=30):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "lbf-diffusion"}),
                                timeout=timeout) as r:
        return r.read()


def studio_index() -> list:
    """File d'attente du studio (ordre de fabrication). Vide si le studio n'est pas encore public."""
    try:
        return json.loads(_get(f"{STUDIO_DL}/index.json")).get("items", [])
    except Exception as e:
        log(f"Studio indisponible ({type(e).__name__}) : réserve locale seulement")
        return []


def studio_meta(ep_id) -> dict:
    return json.loads(_get(f"{STUDIO_DL}/{ep_id}.json"))


def public_url(name: str) -> str:
    """URL directe (fichier public de la release studio), redirection résolue pour Meta."""
    req = urllib.request.Request(f"{STUDIO_DL}/{name}", method="HEAD", headers={"User-Agent": "lbf-diffusion"})
    try:
        urllib.request.build_opener(_NoRedirect).open(req, timeout=30)
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
            return e.headers["Location"]
        raise
    return f"{STUDIO_DL}/{name}"


def gh(*args):
    import subprocess
    return subprocess.run(["gh", *args], capture_output=True, text=True,
                          env={**os.environ, "GH_TOKEN": env("GH_TOKEN") or env("GITHUB_TOKEN")})


def studio_dates() -> dict:
    """Date de dépôt de chaque vidéo du studio (id → ISO). Sert à ne publier que les nouvelles versions."""
    url = "repos/Math0588/lbf-studio/releases/tags/reserve"
    try:
        p = gh("api", url)
        data = json.loads(p.stdout) if p.returncode == 0 else json.loads(_get("https://api.github.com/" + url))
    except Exception:
        return {}
    return {a["name"][:-4]: a.get("updated_at") or a.get("created_at") or ""
            for a in data.get("assets", []) if a["name"].endswith(".mp4")}


def release_assets() -> set:
    """Noms des vidéos disponibles dans la release privée (vide si gh indisponible : on se fie au disque)."""
    try:
        p = gh("release", "view", RELEASE, "--json", "assets")
    except FileNotFoundError:
        return set()
    if p.returncode != 0:
        return set()
    return {a["name"] for a in json.loads(p.stdout or "{}").get("assets", [])}


def has_video(ep_id, assets) -> bool:
    return (RESERVE / ep_id / "video.mp4").exists() or f"{ep_id}.mp4" in assets


def ensure_local(ep_id) -> Path:
    """Télécharge la vidéo de la release privée dans reserve/<id>/video.mp4 (jamais versionnée)."""
    dst = RESERVE / ep_id / "video.mp4"
    if dst.exists():
        return dst
    dst.parent.mkdir(parents=True, exist_ok=True)
    p = gh("release", "download", RELEASE, "-p", f"{ep_id}.mp4", "-D", str(dst.parent), "--clobber")
    if p.returncode != 0:
        raise RuntimeError(f"vidéo introuvable dans la release privée ({p.stderr.strip()[:150]})")
    (dst.parent / f"{ep_id}.mp4").rename(dst)
    return dst


def upload_video(uri: str, path: Path) -> dict:
    """Envoi direct du fichier à Instagram (protocole resumable, en une fois)."""
    data = path.read_bytes()
    req = urllib.request.Request(uri, data=data, method="POST", headers={
        "Authorization": f"OAuth {env('IG_ACCESS_TOKEN')}", "offset": "0", "file_size": str(len(data))})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raise ApiError(e.code, e.read().decode(errors="replace"))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def signed_asset_url(name: str) -> str:
    """Lien de téléchargement signé (quelques minutes) d'un fichier de la release privée. Le lien ne contient ni
    le nom du dépôt ni celui du propriétaire ; seul Meta le voit, le temps de récupérer la vidéo."""
    repo = env("GITHUB_REPOSITORY")
    p = gh("api", f"repos/{repo}/releases/tags/{RELEASE}", "--jq",
           f'.assets[] | select(.name=="{name}") | .url')
    api_url = (p.stdout or "").strip()
    if not api_url:
        raise RuntimeError(f"{name} absent de la release privée")
    req = urllib.request.Request(api_url, headers={
        "Authorization": f"Bearer {env('GH_TOKEN') or env('GITHUB_TOKEN')}", "Accept": "application/octet-stream"})
    try:
        urllib.request.build_opener(_NoRedirect).open(req, timeout=30)
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
            return e.headers["Location"]
        raise
    raise RuntimeError("pas de lien signé renvoyé par GitHub")


def wait_container(cid: str, minutes: int = 15) -> dict:
    deadline = time.time() + minutes * 60
    s = {}
    while time.time() < deadline:
        s = call("GET", cid, {"fields": "status_code,status"})
        if s.get("status_code") in ("FINISHED", "ERROR", "EXPIRED"):
            return s
        time.sleep(20)
    return s


def create_container(ep_id: str, params: dict, studio: bool = False) -> tuple[str, str]:
    """Crée le conteneur Reels et y met la vidéo. Méthode « url » (lien signé, défaut) ou « resumable »
    (envoi direct). Renvoie (id du conteneur, méthode utilisée)."""
    user_id = env("IG_USER_ID")
    method = env("IG_UPLOAD_METHOD") or "url"
    if studio:
        c = call("POST", f"{user_id}/media", {**params, "media_type": "REELS", "video_url": public_url(f"{ep_id}.mp4")})
        return c["id"], "url_studio"
    if method == "resumable":
        video = ensure_local(ep_id)
        c = call("POST", f"{user_id}/media", {**params, "media_type": "REELS", "upload_type": "resumable"})
        uri = c.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{VER}/{c['id']}"
        try:
            upload_video(uri, video)
            return c["id"], "resumable"
        except ApiError as e:
            log(f"Envoi direct refusé ({e.status}) : bascule sur le lien signé")
    c = call("POST", f"{user_id}/media", {**params, "media_type": "REELS", "video_url": signed_asset_url(f"{ep_id}.mp4")})
    return c["id"], "url"


# --------------------------------------------------------------------------- feuilletons en parties (28/12)
# state/control.json « feuilletons » : [{"titre": "La dernière part", "parties": ["glv-v108", "mlv-v107", "glv-v109"]}]
# Une partie 1 ne part que si TOUTES les parties sont prêtes (jamais de suite promise qui n'existe pas), et seulement au
# créneau de midi : la suite sort le même jour à 18 h et 21 h. Une partie n attend que la partie n-1 soit publiée.
SUITE_RE = re.compile(r"^La partie (\d) arrive : abonne-toi pour ne pas la rater 🔔$", re.M)
FIN_RE = re.compile(r"^La prochaine histoire arrive : abonne-toi 🔔$", re.M)


def feuilletons(ctl, prets, publies, heure):
    """(épisodes retenus, partie à publier maintenant). « prets » : épisodes fabriqués et non bloqués."""
    retenus, suite = set(), None
    for f in ctl.get("feuilletons") or []:
        ps = list(f.get("parties") or [])
        reste = [p for p in ps if p not in publies]
        if not reste:
            continue
        if len(reste) == len(ps):       # pas commencé
            retenus |= set(ps[1:])
            if heure >= 16 or not all(p in prets for p in ps):
                retenus.add(ps[0])
        else:
            retenus |= set(reste[1:])
            if suite is None and reste[0] in prets:
                suite = reste[0]
    return retenus, suite


def prochain_creneau(ctl, t):
    """Date et heure du créneau suivant (heure de Paris), en ignorant celui qui est en train de publier."""
    hs = sorted(tuple(map(int, s.split(":"))) for s in ctl.get("slots") or [])
    for j in range(2):
        for h, m in hs:
            c = (t + dt.timedelta(days=j)).replace(hour=h, minute=m, second=0, microsecond=0)
            if c > t + dt.timedelta(minutes=20):
                return c
    return None


def legende_suite(ep_id, caption, ctl, prets, publies, t):
    """La ligne « la partie 2 arrive » devient « la partie 2 sort le 29/12 à 18 h » quand c'est certain."""
    fs = ctl.get("feuilletons") or []
    for i, f in enumerate(fs):
        ps = list(f.get("parties") or [])
        if ep_id not in ps:
            continue
        k = ps.index(ep_id)
        if k + 1 < len(ps):
            c = prochain_creneau(ctl, t) if ps[k + 1] in prets else None
            if c:
                heure = f"{c.hour} h" + (f" {c.minute:02d}" if c.minute else "")
                return SUITE_RE.sub(lambda m: f"La partie {m[1]} sort le {c.day}/{c.month:02d} à {heure} : abonne-toi pour ne pas la rater 🔔", caption)
        else:
            for g in fs[i + 1:]:
                if g.get("titre") and all(p in prets and p not in publies for p in g["parties"]):
                    return FIN_RE.sub(f"Prochaine histoire : « {g['titre']} ». Abonne-toi 🔔", caption)
    return caption


def next_episode(queue, pubs, assets=frozenset(), studio=None):
    fails = {}
    for p in pubs:
        if p["status"] == "failed":
            fails[p["episode_id"]] = fails.get(p["episode_id"], 0) + 1
    done = {p["episode_id"] for p in pubs if p["status"] in ("published", "publication_uncertain")} \
        | {e for e, n in fails.items() if n >= 2} | {p["episode_id"] for p in pubs if p.get("_this_run")}
    # 0) épisode demandé à la main (entrée « episode » du workflow) : prioritaire, s'il existe dans le studio
    wanted = env("ONLY_EPISODE")
    if wanted:
        for it in studio or []:
            if it["id"] == wanted and wanted not in done:
                return {"episode_id": it["id"], "source": "studio", "title": it.get("title")}
        return None
    # 0 bis) ordre éditorial (state/control.json) : liste « priority », puis ultra > Riner/Durif > mèmes > reste
    ctl = load("control.json", {})
    done = done | set(ctl.get("exclude", []))
    # « pas_avant » : {"rnv-v105": "2026-12-31"} = vidéo de saison, retenue jusqu'à cette date (heure de Paris)
    jour = dt.datetime.now(TZ).date().isoformat()
    done = done | {i for i, d in (ctl.get("pas_avant") or {}).items() if jour < str(d)}
    ids = {it["id"]: it for it in studio or []}
    cutoff = ctl.get("min_video_date")      # seulement les nouvelles versions (son v2, format v3, remix)
    if cutoff and ids:
        dates = studio_dates()
        if not dates:
            log("Dates des vidéos illisibles : rien publié ce passage (seules les nouvelles versions sont autorisées)")
            return None
        done = done | {i for i in ids if dates.get(i, "") < cutoff}
    publies = {p["episode_id"] for p in pubs if p["status"] in ("published", "publication_uncertain")}
    retenus, suite = feuilletons(ctl, {i for i in ids if i not in done}, publies, now().hour)
    if suite:                                       # un feuilleton commencé passe avant tout : l'heure promise est tenue
        return {"episode_id": suite, "source": "studio", "title": ids[suite].get("title")}
    done = done | retenus
    if ctl.get("ordre") == "recentes" and ids:      # la vidéo la plus récemment fabriquée part en premier
        dates = studio_dates()
        cands = [i for i in ids if i not in done]
        for pid in ctl.get("priority", []):     # ordre éditorial choisi à la main : passe avant « la plus récente »
            if pid in cands:
                return {"episode_id": pid, "source": "studio", "title": ids[pid].get("title")}
        if cands:
            # format v6 « Dans cette ville » (recette des Reels à 2 M de vues) d'abord, puis le plus récent
            best = max(cands, key=lambda i: (bool(re.search(r"-v\d{3}$", i)), dates.get(i, "")))
            return {"episode_id": best, "source": "studio", "title": ids[best].get("title")}
    for pid in ctl.get("priority", []):
        if pid in ids and pid not in done:
            return {"episode_id": pid, "source": "studio", "title": ids[pid].get("title")}

    def rank(i):
        return 0 if "-u" in i else 1 if i.startswith(("rnv-", "dfv-")) else 3 if "-x" in i else 2
    studio = sorted(studio or [], key=lambda it: rank(it["id"]))   # tri stable : ordre de fabrication conservé
    # 1) vidéos du studio cloud, dans l'ordre de fabrication (elles remplacent les anciennes versions locales)
    for it in studio or []:
        if it["id"] not in done:
            return {"episode_id": it["id"], "source": "studio", "title": it.get("title")}
    studio_ids = {it["id"] for it in studio or []}
    queue = [q for q in queue if q["episode_id"] not in studio_ids and q["episode_id"] not in SUPERSEDED]
    fresh = []
    for item in queue:
        exp = item.get("expires")
        if exp and dt.datetime.fromisoformat(exp).replace(tzinfo=TZ) < now():
            continue  # actualité périmée : jamais publiée en retard
        fresh.append(item)
    queue = sorted(fresh, key=lambda i: 0 if i.get("urgent") else 1)
    for item in queue:
        if item["episode_id"] not in done and has_video(item["episode_id"], assets):
            return item
    return None


SUPERSEDED = {"mcv-s01e01", "glv-s01e01"}   # anciennes histoires : remplacées par les versions réécrites du studio


def reconcile(pub, user_id):
    """Après un timeout : chercher le média dans les derniers posts avant tout nouvel essai."""
    marker = pub["caption_head"]
    r = call("GET", f"{user_id}/media", {"fields": "id,caption,permalink,timestamp", "limit": 10})
    for m in r.get("data", []):
        if (m.get("caption") or "").startswith(marker):
            pub.update(status="published", media_id=m["id"], permalink=m.get("permalink"),
                       published_at=m.get("timestamp"), reconciled=True)
            return True
    return False


CHUTES = ["Le reste, pas encore.", "Le reste, attendez la campagne.", "Le reste, c'est une question de temps.",
          "Le reste, on y arrive.", "Le reste, laissez-lui six mois."]


def premier_commentaire(meta: dict, ep_id: str) -> str:
    """Commentaire du compte posté juste après la vidéo. Règles du skill top-comment (9 986 commentaires n°1 sur
    Reddit) : court (~15-25 mots), une seule idée, une affirmation et pas une question, le mot qui fait rire à la fin.
    Il désamorce le « c'est faux » : la seule phrase vraiment prononcée, avec sa source. Jamais deux fois le même
    texte mot pour mot (pas de signal de spam), aucun appât à commentaires."""
    over = STATE / "commentaires" / f"{ep_id}.txt"           # texte écrit à la main (prioritaire)
    if over.exists() and over.read_text(encoding="utf-8").strip():
        return over.read_text(encoding="utf-8").strip()
    fait = next((t for t in meta.get("narration", []) if t.startswith("Pourquoi")), "")
    fait = fait.split("?", 1)[-1].strip().rstrip(".")
    if not fait:
        c = meta.get("premier_commentaire") or ""
        return "" if c.startswith("Bataille") else c
    src = next(iter(meta.get("sources") or []), "")
    dom = src.split("/")[2].removeprefix("www.") if src.count("/") >= 2 else ""
    chute = CHUTES[sum(map(ord, ep_id)) % len(CHUTES)]
    cite = re.search(r"«\s*([^»]+?)\s*»", fait)
    if cite:
        vrai = f"« {cite.group(1)} » : ça, c'est vraiment sorti" + (f" ({dom})" if dom else "")
    else:
        vrai = f"Le seul truc vrai : {fait[0].lower() + fait[1:]}" + (f" ({dom})" if dom else "")
    return f"📌 {vrai}. {chute}"


def publish_one(item, pubs):
    user_id = env("IG_USER_ID")
    ep_id = item["episode_id"]
    folder = RESERVE / ep_id
    from_studio = item.get("source") == "studio"
    if from_studio:
        meta = studio_meta(ep_id)
        caption, manifest = meta["caption"], meta.get("manifest", {})
        over = STATE / "legendes" / f"{ep_id}.txt"      # légende réécrite après fabrication (prioritaire)
        if over.exists() and over.read_text(encoding="utf-8").strip():
            caption = over.read_text(encoding="utf-8").strip()
        try:                                            # feuilleton : l'heure exacte de la partie suivante
            ctl = load("control.json", {})
            pas_avant = {i for i, d in (ctl.get("pas_avant") or {}).items() if now().date().isoformat() < str(d)}
            prets = {i for i in studio_dates() if i not in set(ctl.get("exclude", [])) | pas_avant}
            deja = {p["episode_id"] for p in pubs if p["status"] in ("published", "publication_uncertain")}
            caption = legende_suite(ep_id, caption, ctl, prets, deja, now())
        except Exception as e:                          # jamais de publication perdue pour une ligne de légende
            log(f"Ligne « suite » laissée telle quelle : {type(e).__name__} {e}")
    else:
        caption = (folder / "caption.txt").read_text(encoding="utf-8")
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    thumb = int(manifest.get("thumb_offset_ms", 300))
    pub = {"episode_id": ep_id, "status": "publishing", "attempt_at": now().isoformat(),
           "video_sha256": manifest.get("video_sha256"), "caption_head": caption[:60],
           "duration_s": manifest.get("duration_s")}

    if env("LIVE_PUBLISH") != "true":
        pub.update(status="simulated", note="LIVE_PUBLISH=false : aucune requête envoyée à Instagram",
                   source="studio" if from_studio else "local",
                   would_post={"upload": "resumable", "video": f"release {RELEASE}/{ep_id}.mp4",
                               "thumb_offset_ms": thumb, "caption_chars": len(caption)})
        pubs.append(pub)
        log(f"SIMULATION {ep_id} → envoi direct (release privée {RELEASE}/{ep_id}.mp4)")
        return pub

    lim = call("GET", f"{user_id}/content_publishing_limit", {"fields": "quota_usage,config"})
    log(f"Quota : {lim}")
    pubs.append(pub)
    save("publications.json", pubs)
    params = {"caption": caption, "thumb_offset": thumb, "share_to_feed": "true"}
    if from_studio:  # couverture avec le titre de la vidéo (grille du profil et fil)
        try:
            params["cover_url"] = public_url(f"{ep_id}.jpg")
        except Exception as e:
            log(f"Couverture indisponible ({e}) : image extraite de la vidéo")
    # Reel d'essai (trial reel) : montré d'abord aux NON-abonnés ; Instagram le pousse aux abonnés s'il marche
    # (SS_PERFORMANCE). Le 1er Reel du jour en essai, les autres normaux : on compare les vues des deux.
    today = now().date().isoformat()
    deja = sum(1 for x in pubs if x.get("status") == "published" and str(x.get("published_at", "")).startswith(today))
    essai = load("control.json", {}).get("trial_reels", True) and deja == 0
    if essai:
        try:
            cid, how = create_container(ep_id, {**params, "trial_params": json.dumps(
                {"graduation_strategy": "SS_PERFORMANCE"})}, studio=from_studio)
            pub["trial"] = True
        except ApiError as e:
            log(f"Reel d'essai refusé ({e.status}) : {str(e.body)[:200]} ; publication normale")
            pub["trial"] = f"refusé ({e.status})"
            cid, how = create_container(ep_id, params, studio=from_studio)
    else:
        cid, how = create_container(ep_id, params, studio=from_studio)
    c = {"id": cid}
    pub.update(container_id=cid, upload=how)
    save("publications.json", pubs)
    deadline = time.time() + 15 * 60
    status = ""
    while time.time() < deadline:
        s = call("GET", c["id"], {"fields": "status_code,status"})
        status = s.get("status_code")
        if status == "FINISHED":
            break
        if status in ("ERROR", "EXPIRED"):
            pub.update(status="failed", error=s.get("status"))
            notify("publication", f"{ep_id} : conteneur {status} ({s.get('status')})")
            return pub
        time.sleep(20)
    if status != "FINISHED":
        pub.update(status="failed", error="traitement Meta trop long (15 min)")
        notify("publication", f"{ep_id} : traitement non terminé, réessai au prochain créneau")
        pub["retry"] = True
        return pub
    try:
        r = call("POST", f"{user_id}/media_publish", {"creation_id": c["id"]}, timeout=90)
        pub.update(status="published", media_id=r["id"], published_at=now().isoformat())
        # commentaire auto du compte sous chaque vidéo (demande du propriétaire, 06/12) ; COMMENT_AUTO=false le coupe
        texte = premier_commentaire(meta, ep_id) if from_studio else ""
        pub["commentaire_texte"] = texte            # gardé pour le reposter si Meta refuse (permission manquante)
        if texte and env("COMMENT_AUTO") != "false":
            time.sleep(45)   # pas collé à la seconde de publication
            try:
                call("POST", f"{r['id']}/comments", {"message": texte})
                pub["premier_commentaire"] = texte
            except ApiError as e:
                pub["premier_commentaire"] = f"refusé ({e.status}) {str(e.body)[:240]}"
                log(f"Commentaire auto refusé ({e.status}) : {str(e.body)[:400]}")
        try:
            m = call("GET", r["id"], {"fields": "permalink"})
            pub["permalink"] = m.get("permalink")
        except ApiError:
            pass
        if from_studio and essai:
            try:
                tester_ouvertures(meta, ep_id, params, r["id"])
            except Exception as e:     # le test ne doit jamais gêner la publication
                log(f"Test d'ouvertures ignoré : {e!r}")
    except (urllib.error.URLError, TimeoutError, ApiError) as e:
        pub.update(status="publication_uncertain", error=str(e)[:300])
        save("publications.json", pubs)
        time.sleep(30)
        if not reconcile(pub, user_id):
            notify("publication", f"{ep_id} : publication incertaine, aucune republication automatique.")
    return pub


def tester_ouvertures(meta: dict, ep_id: str, params: dict, media_id: str):
    """Story loop, étape 3 : les 2 autres ouvertures de l'épisode partent en trial reels (montrés seulement aux
    non-abonnés, jamais promus : MANUAL). Vues, partages, enregistrements comparés à 48 h (mesurer_ouvertures)."""
    man = meta.get("manifest") or {}
    vs = man.get("variantes") or []
    if not vs or not load("control.json", {}).get("test_ouvertures", True):
        return
    user_id = env("IG_USER_ID")
    rec = {"episode_id": ep_id, "at": now().isoformat(),
           "principale": {"ouverture": (man.get("ouvertures") or [""])[0], "media_id": media_id}, "variantes": []}
    base = {k: v for k, v in params.items() if k != "trial_params"}
    for v in vs[:2]:
        nom = f"{ep_id}_o{v['rang']}"
        try:
            c = call("POST", f"{user_id}/media", {**base, "media_type": "REELS", "video_url": public_url(f"{nom}.mp4"),
                                                  "trial_params": json.dumps({"graduation_strategy": "MANUAL"})})
            st = wait_container(c["id"])
            if st.get("status_code") != "FINISHED":
                raise RuntimeError(f"conteneur {st.get('status_code')} {st.get('status')}")
            r = call("POST", f"{user_id}/media_publish", {"creation_id": c["id"]}, timeout=90)
            rec["variantes"].append({"rang": v["rang"], "ouverture": v["ouverture"], "media_id": r["id"]})
            log(f"Ouverture {v['rang']} en trial reel : « {v['ouverture']} »")
        except (ApiError, RuntimeError, urllib.error.URLError) as e:
            rec["variantes"].append({"rang": v["rang"], "ouverture": v["ouverture"], "erreur": str(e)[:240]})
            log(f"Ouverture {v['rang']} non postée : {str(e)[:240]}")
            break
    tests = load("tests_ouvertures.json", [])
    tests.append(rec)
    save("tests_ouvertures.json", tests)


def mesurer_ouvertures():
    """À 48 h : vues, portée, partages, enregistrements, temps moyen de chaque ouverture ; gagnante = meilleur
    (partages + enregistrements) / portée, puis vues. Une mesure refusée (permission) reste notée, sans chiffre."""
    if env("LIVE_PUBLISH") != "true":
        return
    tests = load("tests_ouvertures.json", [])
    change = False
    for t in tests:
        if t.get("resultats") or (now() - dt.datetime.fromisoformat(t["at"])).total_seconds() < 48 * 3600:
            continue
        res = []
        for v in [dict(t["principale"], rang=1)] + [x for x in t["variantes"] if x.get("media_id")]:
            try:
                r = call("GET", f"{v['media_id']}/insights", {"metric": "reach,views,shares,saved,ig_reels_avg_watch_time"})
                val = {d["name"]: (d.get("values") or [{}])[0].get("value") for d in r.get("data", [])}
                reach = val.get("reach") or 0
                val["score"] = round(((val.get("shares") or 0) + (val.get("saved") or 0)) / reach, 4) if reach else 0
                res.append({"rang": v["rang"], "ouverture": v.get("ouverture"), **val})
            except ApiError as e:
                res.append({"rang": v["rang"], "ouverture": v.get("ouverture"), "erreur": str(e.body)[:160]})
        mesures = [x for x in res if "erreur" not in x]
        if mesures:
            t["resultats"] = res
            t["gagnante"] = max(mesures, key=lambda x: (x["score"], x.get("views") or 0))["ouverture"]
            change = True
        elif not t.get("erreur_mesure"):
            t["erreur_mesure"] = res[0].get("erreur") if res else "aucune vidéo"
            change = True
    if change:
        save("tests_ouvertures.json", tests)


def publish_youtube(item):
    """Module optionnel YouTube Shorts : jamais bloquant pour Instagram, jamais deux fois le même épisode."""
    sys.path.insert(0, str(Path(__file__).parent))
    import youtube
    if not youtube.enabled():
        return
    yts = load("youtube.json", [])
    if any(y["episode_id"] == item["episode_id"] and y.get("video_id") for y in yts):
        return
    ep_id = item["episode_id"]
    folder = RESERVE / ep_id
    if item.get("source") == "studio":       # vidéos « Dans cette ville » du studio : réserve publique du studio
        meta = studio_meta(ep_id)
        caption, seo = meta.get("caption", ""), meta.get("seo") or {}
        over = STATE / "legendes" / f"{ep_id}.txt"
        if over.exists() and over.read_text(encoding="utf-8").strip():
            caption = over.read_text(encoding="utf-8").strip()
        video = folder / "video.mp4"
        if not video.exists():
            folder.mkdir(parents=True, exist_ok=True)
            video.write_bytes(_get(f"{STUDIO_DL}/{ep_id}.mp4", timeout=300))
    else:
        caption = (folder / "caption.txt").read_text(encoding="utf-8")
        seo = json.loads((folder / "seo.json").read_text(encoding="utf-8")) if (folder / "seo.json").exists() else {}
        video = None
    title = seo.get("yt_title") or caption.splitlines()[0][:90]
    desc = seo.get("yt_description") or caption
    tags = seo.get("yt_tags") or ["humour politique", "politique française", "parodie"]
    try:
        r = youtube.upload(video or ensure_local(ep_id), title, desc, tags)
        yts.append({"episode_id": item["episode_id"], "at": now().isoformat(), **r})
        log(f"YouTube : {r.get('url')} ({r.get('privacy')})")
    except Exception as e:
        yts.append({"episode_id": item["episode_id"], "at": now().isoformat(), "error": str(e)[:300]})
        notify("youtube", f"{item['episode_id']} : envoi YouTube échoué ({str(e)[:120]})")
    save("youtube.json", yts)


def collect_metrics(pubs):
    """Mesures à 24 h, 72 h, 7 j — uniquement ce que l'API expose ; une donnée absente reste absente."""
    if env("LIVE_PUBLISH") != "true":
        return
    snaps = load("metrics.json", [])
    have = {(s["media_id"], s["window"]) for s in snaps}
    metrics = "reach,views,likes,comments,shares,saved,total_interactions,ig_reels_avg_watch_time"
    for p in pubs:
        if p.get("status") != "published" or not p.get("published_at"):
            continue
        age_h = (now() - dt.datetime.fromisoformat(p["published_at"].replace("Z", "+00:00"))).total_seconds() / 3600
        for win, h in (("24h", 24), ("72h", 72), ("7j", 168)):
            if age_h >= h and (p["media_id"], win) not in have:
                try:
                    r = call("GET", f"{p['media_id']}/insights", {"metric": metrics})
                    vals = {d["name"]: (d.get("values") or [{}])[0].get("value") for d in r.get("data", [])}
                    try:
                        sk = call("GET", f"{p['media_id']}/insights", {"metric": "reels_skip_rate"})
                        vals.update({d["name"]: (d.get("values") or [{}])[0].get("value") for d in sk.get("data", [])})
                    except ApiError:
                        pass
                    snaps.append({"media_id": p["media_id"], "episode_id": p["episode_id"], "window": win,
                                  "at": now().isoformat(), "values": vals})
                except ApiError as e:
                    snaps.append({"media_id": p["media_id"], "episode_id": p["episode_id"], "window": win,
                                  "at": now().isoformat(), "error": e.body[:200]})
    save("metrics.json", snaps)
    save("ratios.json", ratios(snaps, pubs))


def ratios(snaps, pubs):
    """Les 4 indicateurs qui comptent (Mosseri) : taux de skip, temps moyen regardé / durée, envois / reach,
    j'aime / reach. Dernière mesure disponible par Reel, triée du meilleur au pire envoi/reach."""
    dur = {p["episode_id"]: p.get("duration_s") for p in pubs}
    last = {}
    for s in snaps:
        if s.get("values"):
            last[s["episode_id"]] = s
    out = []
    for ep, s in last.items():
        v = s["values"]
        reach = v.get("reach") or 0
        r = {"episode_id": ep, "window": s["window"], "reach": reach, "views": v.get("views"),
             "skip_rate": v.get("reels_skip_rate"),
             "avg_watch_s": round((v.get("ig_reels_avg_watch_time") or 0) / 1000, 1)}
        if reach:
            r["sends_per_reach"] = round((v.get("shares") or 0) / reach, 4)
            r["likes_per_reach"] = round((v.get("likes") or 0) / reach, 4)
        if dur.get(ep) and r["avg_watch_s"]:
            r["watch_ratio"] = round(r["avg_watch_s"] / dur[ep], 3)
        out.append(r)
    return sorted(out, key=lambda r: r.get("sends_per_reach", 0), reverse=True)


def cleanup(pubs, assets=frozenset()):
    """Supprime de la réserve (dossier + vidéo de la release privée) les épisodes publiés depuis > 3 jours."""
    import shutil
    for p in pubs:
        if p.get("status") == "published" and p.get("published_at"):
            age = now() - dt.datetime.fromisoformat(p["published_at"].replace("Z", "+00:00"))
            if age.days < 3:
                continue
            d = RESERVE / p["episode_id"]
            if d.exists():
                shutil.rmtree(d)
                log(f"Réserve nettoyée : {p['episode_id']}")
            if f"{p['episode_id']}.mp4" in assets:
                gh("release", "delete-asset", RELEASE, f"{p['episode_id']}.mp4", "-y")


def check_upload():
    """Vérification sans publication : pour chaque méthode d'envoi, conteneur + vidéo + traitement Meta, puis arrêt
    AVANT media_publish. Les conteneurs non publiés expirent seuls sous 24 h ; rien n'apparaît sur le compte."""
    queue = json.loads((RESERVE / "queue.json").read_text(encoding="utf-8")) if (RESERVE / "queue.json").exists() else []
    item = next_episode(queue, load("publications.json", []), release_assets(), studio_index())
    if not item:
        log("CHECK : aucune vidéo dans la réserve")
        return 1
    ep_id, ok = item["episode_id"], []
    for method in ("url", "resumable"):
        os.environ["IG_UPLOAD_METHOD"] = method
        try:
            prm = {"caption": "vérification technique", "share_to_feed": "false"}
            if item.get("source") == "studio":
                prm["cover_url"] = public_url(f"{ep_id}.jpg")     # la couverture titrée doit aussi passer
            cid, how = create_container(ep_id, prm, studio=item.get("source") == "studio")
            st = wait_container(cid, 12)
            log(f"CHECK {method} : méthode effective {how}, statut {st.get('status_code')} ({st.get('status')})")
            if st.get("status_code") == "FINISHED" and how in (method, "url_studio"):
                ok.append(method)
        except Exception as e:
            log(f"CHECK {method} : échec {type(e).__name__} {str(e)[:200]}")
    log(f"CHECK : méthodes qui fonctionnent : {ok or 'aucune'} — rien n'a été publié")
    return 0 if ok else 1


def ping() -> int:
    """Test du jeton en simple lecture (aucun envoi, aucune publication) : le compte répond-il ?"""
    try:
        r = call("GET", env("IG_USER_ID"), {"fields": "username"})
        log(f"JETON OK : accès au compte @{r.get('username')}")
        return 0
    except ApiError as e:
        log(f"JETON REFUSÉ : {e.body[:300]}")
        return 1


def backfill_comments(pubs):
    """Toujours un commentaire du compte sous chaque vidéo : on reposte ceux que Meta a refusés (7 derniers jours),
    2 par passage au plus, et on s'arrête au premier refus (permission toujours absente)."""
    if env("LIVE_PUBLISH") != "true" or env("COMMENT_AUTO") == "false":
        return
    faits = 0
    for pub in reversed(pubs):
        if faits >= 2:
            break
        if pub.get("status") != "published" or not pub.get("media_id"):
            continue
        if not str(pub.get("premier_commentaire") or "").startswith("refusé"):
            continue
        try:
            if (now() - dt.datetime.fromisoformat(pub["published_at"])).days > 7:
                continue
        except (KeyError, ValueError):
            continue
        texte = pub.get("commentaire_texte")
        if not texte:
            try:
                texte = premier_commentaire(studio_meta(pub["episode_id"]), pub["episode_id"])
            except Exception:
                texte = ""
        if not texte:
            continue
        try:
            call("POST", f"{pub['media_id']}/comments", {"message": texte})
            pub.update(premier_commentaire=texte, commentaire_texte=texte)
            faits += 1
            log(f"Commentaire reposté sous {pub['episode_id']}")
            time.sleep(30)
        except ApiError as e:
            log(f"Commentaire toujours refusé ({e.status}) : {str(e.body)[:200]}")
            return
    if faits:
        save("publications.json", pubs)


def main():
    if "--ping" in sys.argv:
        return ping()
    if "--check" in sys.argv:
        return check_upload()
    control = load("control.json", {"paused": False, "slot": "18:30"})
    pubs = load("publications.json", [])
    queue = json.loads((RESERVE / "queue.json").read_text(encoding="utf-8")) if (RESERVE / "queue.json").exists() else []
    missing = [k for k in ("IG_ACCESS_TOKEN", "IG_USER_ID") if not env(k)]
    if env("LIVE_PUBLISH") == "true" and missing:
        notify("configuration", f"Configuration requise : secrets manquants {missing}")
        return 0
    if control.get("paused"):
        log("Pause générale active : aucune requête, aucune publication.")
        return 0
    maybe_refresh_token()
    collect_metrics(pubs)
    try:
        mesurer_ouvertures()
    except Exception as e:
        log(f"Mesure des ouvertures ignorée : {e!r}")
    backfill_comments(pubs)
    assets = release_assets()
    cleanup(pubs, assets)
    today = now().date().isoformat()
    slots = control.get("slots") or [x.strip() for x in env("PUBLISH_SLOTS", "08:30,12:30,19:00,22:00").split(",") if x.strip()]
    counted = ("published", "publishing", "publication_uncertain") + \
        (() if env("LIVE_PUBLISH") == "true" else ("simulated",))   # un essai à blanc n'occupe pas un vrai créneau
    done_today = [p for p in pubs if p.get("attempt_at", "")[:10] == today and p["status"] in counted]
    # Rafale demandée par le propriétaire : N Reels d'un coup à une heure donnée (ex. 4 à 8h00 le 22/11)
    burst = next((b for b in control.get("bursts", []) if b.get("date") == today), None)
    if burst:
        slots = [burst["at"]] * int(burst.get("count", 1))
        start = f"{today}T{burst['at']}"   # ce qui a été publié avant la rafale (ex. 2h26) ne compte pas
        done_today = [p for p in done_today if p.get("attempt_at", "")[:16] >= start]
    passed = [s for s in slots if (now().hour, now().minute) >= tuple(map(int, s.split(":")))]
    todo = max(0, len(passed) - len(done_today)) if burst else 1
    if "--force" not in sys.argv:
        if len(done_today) >= len(passed):
            log(f"Rien à publier maintenant (créneaux {', '.join(slots)} Europe/Paris ; {len(done_today)} fait(s)).")
            return 0
        if done_today and not burst:
            last = max(dt.datetime.fromisoformat(p["attempt_at"]) for p in done_today)
            if (now() - last).total_seconds() < 1.5 * 3600:
                log("Moins de 3 h depuis la dernière publication : pas de rafale après une panne.")
                return 0
    studio = studio_index()
    for k in range(max(1, todo)):
        if k:
            log(f"Rafale : Reel {k + 1}/{todo}")
            time.sleep(int(control.get("burst_gap_s", 20)))   # espacement entre Reels d'une rafale
        r = publish_next(queue, pubs, assets, studio)
        if r is None:      # plus rien de prêt
            break
    return 0


def publish_next(queue, pubs, assets, studio) -> bool:
    import subprocess
    subprocess.run(["git", "pull", "-q", "--rebase", "origin", "main"], cwd=ROOT, capture_output=True)
    fresh = load("publications.json", [])
    known = {(p.get("episode_id"), p.get("attempt_at")) for p in pubs}
    pubs.extend(p for p in fresh if (p.get("episode_id"), p.get("attempt_at")) not in known)
    item = next_episode(queue, pubs, assets, studio)
    if not item:
        notify("reserve", "Réserve vide : aucune vidéo prête (la fabrication cloud tourne 5 fois par jour).")
        save("publications.json", pubs)
        return None
    done_ids = {p["episode_id"] for p in pubs if p["status"] == "published"}
    remaining = len([i for i in studio if i["id"] not in done_ids]) - 1 if studio else \
        len([q for q in queue if has_video(q["episode_id"], assets)]) - 1
    if remaining < 3:
        notify("reserve", f"Réserve basse : {remaining} vidéo(s) après celle-ci.")
    pub = publish_one(item, pubs)
    pub["_this_run"] = True
    save("publications.json", [{k: v for k, v in p.items() if k != "_this_run"} for p in pubs])
    publish_youtube(item)
    log(f"Résultat {pub['episode_id']} : {pub['status']} {pub.get('permalink', '')}")
    if pub["status"] == "published":
        titre = (item.get("title") or pub["episode_id"]).strip()
        phone("Nouveau Reel publié", f"{titre}\n{pub.get('permalink', '')}", pub.get("permalink"))
    return pub["status"] in ("published", "simulated")


def auth_broken(e: Exception) -> bool:
    """Meta ne reconnaît plus l'accès (jeton révoqué, app retirée du compte, secret de l'app changé…)."""
    b = getattr(e, "body", "") or ""
    return isinstance(e, ApiError) and "OAuthException" in b and any(
        f'"code":{c}' in b.replace(" ", "") for c in (190, 200, 10, 102))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ApiError as e:
        if not auth_broken(e):
            raise
        # pas d'échec GitHub (et pas de mail) à chaque passage : une alerte claire suffit, rien n'est publié
        notify("token", "Meta refuse l'accès au compte Instagram : il faut générer un nouveau jeton et le "
                        "coller dans le secret IG_ACCESS_TOKEN. Détail : " + e.body[:200])
        sys.exit(0)
