"""Meetup: lee las páginas públicas de los grupos de sources.py.

Meetup cerró en noviembre de 2026 el acceso sin login a su API (meetup.com/gql2, ahora
responde 403) y su robots.txt no permite a los bots las búsquedas, así que no se busca por
palabras clave: un grupo nuevo solo aparece si se añade a sources.py.

Cada página trae sus datos en el JSON __NEXT_DATA__. La de eventos del grupo
(/<grupo>/events/) dice qué hay programado; la de cada evento añade las coordenadas y la
lista de espera.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import httpx
from bs4 import BeautifulSoup

from eventos_tech_madrid.common import compute_status, distance_km, event, request
from eventos_tech_madrid.sources import CITY, MEETUP_GROUPS, MEETUP_OTHER_GROUPS

BASE = "https://www.meetup.com"
PAUSE_S = 0.5  # entre peticiones, para no cargar a Meetup
MAX_ERRORS_IN_A_ROW = 8  # a partir de aquí se da por bloqueado y se deja de insistir


def _page_state(c: httpx.Client, url: str) -> dict:
    time.sleep(PAUSE_S)
    r = request(c, "GET", url)
    script = BeautifulSoup(r.text, "html.parser").find("script", id="__NEXT_DATA__")
    state = script and json.loads(script.string)["props"]["pageProps"].get("__APOLLO_STATE__")
    if not state:
        raise RuntimeError("la página no trae los datos esperados (¿ha cambiado Meetup?)")
    return state


def _resolve(state: dict, node: dict) -> dict:
    """Los datos relacionados vienen como referencias ({"__ref": "Venue:1"})."""
    out = dict(node)
    for key in ("venue", "group", "featuredEventPhoto"):
        ref = (out.get(key) or {}).get("__ref")
        if ref:
            out[key] = state.get(ref)
    return out


def _worth_opening(n: dict, trusted: bool) -> bool:
    """Descarta sin abrir su página lo que seguro que no va a entrar: eventos pasados, online
    de grupos que no son de confianza y presenciales fuera de España (hay grupos globales)."""
    if n.get("status") != "ACTIVE":  # los cancelados ocuparían el sitio de otra fecha
        return False
    if datetime.fromisoformat(n["dateTime"]) <= datetime.now(timezone.utc):
        return False
    if n.get("eventType") == "ONLINE":
        return trusted
    venue = n.get("venue") or {}
    place = f"{venue.get('city')} {venue.get('address')}".lower()
    return venue.get("country") == "es" or CITY["name"].lower() in place


def _to_event(n: dict, trusted: bool) -> dict | None:
    if n.get("status") not in (None, "ACTIVE", "CANCELLED", "UPCOMING"):
        return None
    venue = n.get("venue") or {}
    is_online = n.get("eventType") == "ONLINE"
    lat, lng = venue.get("lat"), venue.get("lon")

    if not is_online:
        near = lat is not None and distance_km(lat, lng, CITY["lat"], CITY["lng"]) <= CITY["radius_km"]
        if not near:
            return None
        lat, lng = (lat, lng) if (lat or lng) else (None, None)
    else:
        if not trusted:
            return None
        lat = lng = None

    capacity = n.get("maxTickets") or None  # 0 = sin límite
    going = (n.get("going") or {}).get("totalCount")
    waiting = (n.get("waiting") or {}).get("totalCount") or 0
    fee = n.get("feeSettings") or {}
    closed = bool((n.get("rsvpSettings") or {}).get("rsvpsClosed"))

    status = compute_status(
        cancelled=n.get("status") == "CANCELLED",
        closed=closed,
        sold_out=bool(capacity and going is not None and going >= capacity),
        # En Meetup, cuando se llena, la lista de espera está activa por defecto salvo que
        # se cierren las inscripciones.
        waitlist_open=not closed,
        capacity=capacity,
        going=going,
    )
    if waiting > 0 and status in ("open", "few_left"):
        status = "waitlist"  # ya hay gente esperando: lo honesto es decir lista de espera

    group = n.get("group") or {}
    return event(
        source="meetup",
        source_id=n["id"],
        title=n["title"],
        start_at=n["dateTime"],
        end_at=n.get("endTime"),
        url=n.get("eventUrl"),
        trusted=trusted,
        description=(n.get("description") or "")[:5000] or None,
        image_url=(n.get("featuredEventPhoto") or {}).get("highResUrl"),
        organizer=group.get("name"),
        organizer_url=f"https://www.meetup.com/{group['urlname']}/" if group.get("urlname") else None,
        is_online=is_online,
        venue_name=venue.get("name") if not is_online else None,
        address=venue.get("address") or None,
        lat=lat,
        lng=lng,
        is_free=not fee.get("amount"),
        price_min=fee.get("amount") or None,
        currency=fee.get("currency"),
        status=status,
        capacity=capacity,
        going_count=going,
        waitlist_count=waiting or None,
    )


def _full_node(c: httpx.Client, listed: dict) -> dict:
    """Completa un evento de la lista del grupo con lo que solo está en su propia página."""
    state = _page_state(c, listed["eventUrl"])
    detail = state[f"Event:{listed['id']}"]
    waiting = next(
        (v for k, v in detail.items() if k.startswith("rsvps(") and "WAITLIST" in k), None
    )
    full = _resolve(state, detail)
    # El nombre corto del grupo se saca de la URL: .../<grupo>/events/<id>/
    urlname = listed["eventUrl"].rstrip("/").split("/")[-3]
    return {
        **full,
        "eventUrl": listed["eventUrl"],
        "going": listed.get("going"),
        "rsvpSettings": listed.get("rsvpSettings"),
        "waiting": waiting,
        "group": {**(full.get("group") or {}), "urlname": urlname},
    }


def scrape(c: httpx.Client) -> list[dict]:
    found: dict[str, dict] = {}
    groups = [(g, True) for g in MEETUP_GROUPS] + [(g, False) for g in MEETUP_OTHER_GROUPS]
    failed_groups = errors_in_a_row = 0

    def failed(what: str, e: Exception) -> None:
        nonlocal errors_in_a_row
        errors_in_a_row += 1
        print(f"  meetup {what}: ERROR {e}")
        if errors_in_a_row >= MAX_ERRORS_IN_A_ROW:
            raise RuntimeError(f"{errors_in_a_row} errores seguidos, el último: {e}")

    for urlname, trusted in groups:
        try:
            state = _page_state(c, f"{BASE}/{urlname}/events/")
            errors_in_a_row = 0
        except Exception as e:  # noqa: BLE001
            failed_groups += 1
            failed(f"grupo {urlname}", e)
            continue

        root = state.get("ROOT_QUERY", {})
        if any(k.startswith("groupByUrlname") and v is None for k, v in root.items()):
            print(f"  meetup grupo {urlname}: no existe")
            continue

        for key, node in state.items():
            if not key.startswith("Event:"):
                continue
            listed = _resolve(state, node)
            if listed["id"] in found or not _worth_opening(listed, trusted):
                continue
            try:
                ev = _to_event(_full_node(c, listed), trusted=trusted)
                errors_in_a_row = 0
            except Exception as e:  # noqa: BLE001
                failed(f"evento {listed.get('eventUrl')}", e)
                continue
            if ev:
                found[listed["id"]] = ev

    # Que un cambio o un bloqueo de Meetup no pase desapercibido
    if failed_groups > len(groups) / 2:
        raise RuntimeError(f"han fallado {failed_groups} de {len(groups)} grupos")
    if not found:
        raise RuntimeError("ningún evento en ningún grupo (¿ha cambiado Meetup?)")

    print(f"  meetup: {len(groups)} grupos revisados, {failed_groups} con error")
    return list(found.values())
