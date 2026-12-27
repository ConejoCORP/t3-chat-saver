"""Petites fonctions de texte et de dates partagées par la capture et le journal."""
import json
from datetime import datetime


def local(iso):
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
    except (AttributeError, ValueError):
        return None


def heure(iso, fmt="%H:%M:%S"):
    d = local(iso)
    return d.strftime(fmt) if d else "--:--:--"


def secondes(debut, fin):
    a, b = local(debut), local(fin)
    return round((b - a).total_seconds(), 1) if a and b else None


def nombre(n):
    return f"{n:,}".replace(",", "\u202f") if isinstance(n, int) else "?"


def duree(s):
    if s is None:
        return "?"
    s = round(s)
    if s < 60:
        return f"{s} s"
    return f"{s // 60} min {s % 60:02d} s" if s < 3600 else f"{s // 3600} h {s % 3600 // 60:02d} min"


def resume(texte, maxi=160):
    texte = " ".join((texte or "").split()).replace("|", "\\|")
    return texte if len(texte) <= maxi else texte[:maxi] + "…"


def en_texte(v):
    if v is None:
        return ""
    return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, indent=2)


def sortie_outil(o):
    """Extrait le texte utile d'une sortie d'outil, sinon rend le JSON complet."""
    if isinstance(o, dict):
        fichier = o.get("file")
        if isinstance(fichier, dict) and isinstance(fichier.get("content"), str):
            return fichier["content"]
        if isinstance(o.get("content"), str):
            return o["content"]
        if isinstance(o.get("content"), list):
            o = o["content"]
    if isinstance(o, list) and o and all(isinstance(x, dict) and isinstance(x.get("text"), str) for x in o):
        return "\n".join(x["text"] for x in o)
    return en_texte(o)
