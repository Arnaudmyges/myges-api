"""Détection des nouveautés entre deux passages de ``myges watch``.

Un *instantané* résume ce qui intéresse l'étudiant (notes, absences, supports de cours,
agenda proche, documents de l'école) sous une forme JSON stable. :func:`diff` compare deux
instantanés et renvoie les changements à notifier. Aucune requête réseau ici : tout est testable sur
des données en mémoire.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .models import Absence, AgendaEvent, CampusEvent, CourseFile, Grade

Snapshot = dict[str, Any]

AGENDA_HORIZON = timedelta(days=14)


@dataclass(frozen=True)
class Change:
    # grade | absence | file | document | agenda_added | agenda_removed | agenda_moved
    # | event_new | reminder
    kind: str
    text: str
    event_id: int | None = None  # événement concerné : boutons « S'inscrire » / « Voir »


def _num(value: float | None) -> str:
    return "—" if value is None else f"{value:g}"


def _when(ms: int, tz: Any) -> str:
    moment = datetime.fromtimestamp(ms / 1000, timezone.utc).astimezone(tz)
    days = ("lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim.")
    return f"{days[moment.weekday()]} {moment:%d/%m %H:%M}"


def _ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def grades_section(grades: Sequence[Grade]) -> dict[str, Any]:
    return {
        str(g.rc_id): {
            "course": g.course,
            "grades": list(g.grades),
            "exam": g.exam,
            "average": g.average,
        }
        for g in grades
    }


def absences_section(absences: Sequence[Absence]) -> list[str]:
    return sorted(f"{_ms(a.date)}|{a.course_name}|{int(a.justified)}" for a in absences)


def files_section(files: Mapping[int, tuple[str, Sequence[CourseFile]]]) -> dict[str, Any]:
    return {
        str(rc_id): {"course": name, "items": {str(f.oc_id): f.filename for f in items}}
        for rc_id, (name, items) in files.items()
    }


def agenda_section(agenda: Sequence[AgendaEvent], now: datetime) -> dict[str, Any]:
    horizon = now + AGENDA_HORIZON
    return {
        str(e.reservation_id): {
            "name": e.name,
            "start": _ms(e.start_date),
            "end": _ms(e.end_date),
            "room": e.location or e.modality or "",
        }
        for e in agenda
        if now <= e.start_date <= horizon
    }


def events_section(events: Sequence[CampusEvent], now: datetime) -> dict[str, Any]:
    """Événements à venir, avec leurs dates d'inscription."""
    return {
        str(e.event_id): {
            "title": e.event_title,
            "date": _ms(e.event_date) if e.event_date else None,
            "opens": _ms(e.start_subscription_date) if e.start_subscription_date else None,
        }
        for e in events
        if e.event_date is None or e.event_date >= now
    }


def documents_section(period: str | None, documents: Sequence[Any]) -> dict[str, Any]:
    """Documents de l'école (page « Documents » de myges.fr) pour la période affichée.

    ``documents`` : des :class:`myges.web.SchoolDocument`, rangés par jeton de lien (stable
    d'une session à l'autre ; un fichier remplacé en reçoit un nouveau)."""
    return {
        "period": period,
        "items": {
            d.doc_id: {
                "category": d.category,
                "title": d.title,
                "updated": _ms(d.updated) if d.updated else None,
            }
            for d in documents
        },
    }


def snapshot(
    grades: Sequence[Grade],
    absences: Sequence[Absence],
    files: Mapping[int, tuple[str, Sequence[CourseFile]]],
    agenda: Sequence[AgendaEvent],
    now: datetime,
) -> Snapshot:
    """Instantané complet. ``files`` : ``{rc_id: (nom de la matière, supports)}``."""
    return {
        "taken_at": _ms(now),
        "grades": grades_section(grades),
        "absences": absences_section(absences),
        "files": files_section(files),
        "agenda": agenda_section(agenda, now),
    }


EMPTY_CONFIRM = 3  # passages consécutifs avant de croire qu'une section s'est vidée


def stabilize(
    previous: Snapshot, current: Snapshot, streaks: dict[str, int]
) -> tuple[Snapshot, dict[str, int]]:
    """Ignore une section qui se vide brusquement tant que ce n'est pas confirmé.

    myGES renvoie parfois une liste vide (ou un 204) le temps d'un incident : sans cette
    précaution, tout ce qu'elle contenait serait signalé « nouveau » au passage suivant.
    Une section réellement vidée (vacances, nouvelle année) est acceptée après
    ``EMPTY_CONFIRM`` passages consécutifs.
    """
    result = {**current}
    streaks = dict(streaks)
    pairs: list[tuple[str, Any, Any, Any]] = [
        (key, previous.get(key), current.get(key), None) for key in ("grades", "absences", "agenda")
    ]
    old_files, new_files = previous.get("files", {}), dict(current.get("files", {}))
    for rc_id, old in old_files.items():
        pairs.append(
            (f"files:{rc_id}", old.get("items"), (new_files.get(rc_id) or {}).get("items"), rc_id)
        )
    if "documents" in current:
        pairs.append(
            (
                "documents",
                (previous.get("documents") or {}).get("items"),
                (current.get("documents") or {}).get("items"),
                None,
            )
        )
    for key, before, after, rc_id in pairs:
        if before and not after:
            streaks[key] = streaks.get(key, 0) + 1
            if streaks[key] < EMPTY_CONFIRM:
                if key == "documents":
                    result[key] = previous["documents"]
                elif rc_id is None:
                    result[key] = before
                else:
                    new_files[rc_id] = old_files[rc_id]
                continue
        streaks.pop(key, None)
    result["files"] = new_files
    return result, streaks


def diff(old: Snapshot, new: Snapshot, tz: Any = timezone.utc) -> list[Change]:
    """Changements de ``old`` vers ``new``, dans un ordre stable."""
    changes: list[Change] = []
    changes += _grade_changes(old.get("grades", {}), new.get("grades", {}))
    changes += _absence_changes(old.get("absences", []), new.get("absences", []), tz)
    changes += _file_changes(old.get("files", {}), new.get("files", {}))
    changes += _document_changes(old, new)
    changes += _agenda_changes(old, new, tz)
    changes += _event_changes(old, new, tz)
    return changes


def _event_changes(old: Snapshot, new: Snapshot, tz: Any) -> Iterable[Change]:
    if "events" not in old:  # section absente avant (première fois) : rien n'est « nouveau »
        return
    known = old["events"]
    for event_id, event in new.get("events", {}).items():
        if event_id in known:
            continue
        details = []
        if event["date"]:
            details.append(f"le {_when(event['date'], tz)}")
        if event["opens"] and event["opens"] > new.get("taken_at", 0):
            details.append(f"inscriptions le {_when(event['opens'], tz)}")
        suffix = f" ({', '.join(details)})" if details else ""
        yield Change("event_new", f"Nouvel événement : {event['title']}{suffix}", int(event_id))


def due_reminders(
    agenda: Mapping[str, Any], now: datetime, before: timedelta, already: Iterable[str], tz: Any
) -> list[tuple[str, Change]]:
    """Rappels à envoyer : cours qui commencent dans moins de ``before``, pas encore rappelés.

    Renvoie des couples (reservation_id, rappel).
    """
    done = set(already)
    due = []
    for rid, event in sorted(agenda.items(), key=lambda kv: kv[1]["start"]):
        start = datetime.fromtimestamp(event["start"] / 1000, timezone.utc)
        if rid in done or not now < start <= now + before:
            continue
        minutes = max(1, round((start - now).total_seconds() / 60))
        delay = f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60:02d}"
        end = datetime.fromtimestamp(event["end"] / 1000, timezone.utc).astimezone(tz)
        where = f" · {event['room']}" if event["room"] else ""
        text = f"Dans {delay} : {event['name']}{where} · {start.astimezone(tz):%H:%M}–{end:%H:%M}"
        due.append((rid, Change("reminder", text)))
    return due


def _grade_changes(old: dict[str, Any], new: dict[str, Any]) -> Iterable[Change]:
    for rc_id, now in new.items():
        before = old.get(rc_id, {"grades": [], "exam": None, "average": None})
        added = Counter(now["grades"]) - Counter(before["grades"])
        for value in sorted(added.elements()):
            yield Change(
                "grade",
                f"Nouvelle note en {now['course']} : {_num(value)}"
                + (f" (moyenne {_num(now['average'])})" if now["average"] is not None else ""),
            )
        if now["exam"] is not None and now["exam"] != before["exam"]:
            yield Change("grade", f"Note d'examen en {now['course']} : {_num(now['exam'])}")
        elif now["average"] is not None and now["average"] != before["average"] and not added:
            yield Change(
                "grade",
                f"Moyenne modifiée en {now['course']} : "
                f"{_num(before['average'])} → {_num(now['average'])}",
            )


def _absence_changes(old: list[str], new: list[str], tz: Any) -> Iterable[Change]:
    for key in sorted(set(new) - set(old)):
        ms, course, justified = key.split("|", 2)
        state = "justifiée" if justified == "1" else "non justifiée"
        yield Change("absence", f"Absence {state} en {course} ({_when(int(ms), tz)})")


def _file_changes(old: dict[str, Any], new: dict[str, Any]) -> Iterable[Change]:
    for rc_id, now in new.items():
        known = old.get(rc_id, {}).get("items", {})
        for oc_id, filename in now["items"].items():
            if oc_id not in known:
                yield Change("file", f"Nouveau support en {now['course']} : {filename}")


def _document_changes(old: Snapshot, new: Snapshot) -> Iterable[Change]:
    if not old.get("documents") or "documents" not in new:
        return  # première lecture (ou section non relue à ce passage) : rien n'est « nouveau »
    before, after = old["documents"], new["documents"]
    if before.get("period") != after.get("period"):
        # Nouveau semestre : tout le tableau change, une seule annonce plutôt que 40.
        count = len(after.get("items", {}))
        yield Change(
            "document",
            f"Documents de l'école : nouvelle période « {after.get('period')} » "
            f"({count} document{'s' if count > 1 else ''})",
        )
        return
    known = before.get("items", {})
    current = after.get("items", {})
    # Un fichier remplacé change de jeton : même catégorie et même intitulé qu'un document
    # disparu, c'est une mise à jour et non un nouveau document.
    gone = {(d["category"], d["title"]) for k, d in known.items() if k not in current}
    for doc_id, doc in current.items():
        label = f"({doc['category'].capitalize()}) : {doc['title']}"
        if doc_id not in known:
            if (doc["category"], doc["title"]) in gone:
                yield Change("document", f"Document mis à jour {label}")
            else:
                yield Change("document", f"Nouveau document {label}")
        elif doc["updated"] and doc["updated"] != known[doc_id].get("updated"):
            yield Change("document", f"Document mis à jour {label}")


def _agenda_changes(old: Snapshot, new: Snapshot, tz: Any) -> Iterable[Change]:
    before, after = old.get("agenda", {}), new.get("agenda", {})
    if not before:
        return
    # Un créneau qui sort de la fenêtre parce qu'il est passé n'est pas une annulation :
    # on ne compare que ce qui était encore à venir au moment du nouvel instantané.
    window_start = new.get("taken_at", 0)
    window_end = window_start + int(AGENDA_HORIZON.total_seconds() * 1000)
    for rid, event in after.items():
        if rid not in before:
            yield Change(
                "agenda_added",
                f"Cours ajouté : {event['name']}, {_when(event['start'], tz)} ({event['room']})",
            )
        else:
            was = before[rid]
            if (was["start"], was["end"], was["room"]) != (
                event["start"],
                event["end"],
                event["room"],
            ):
                yield Change(
                    "agenda_moved",
                    f"Cours modifié : {event['name']}, {_when(was['start'], tz)} ({was['room']})"
                    f" → {_when(event['start'], tz)} ({event['room']})",
                )
    for rid, was in before.items():
        if rid not in after and window_start <= was["start"] <= window_end:
            yield Change(
                "agenda_removed",
                f"Cours annulé : {was['name']}, {_when(was['start'], tz)}",
            )
