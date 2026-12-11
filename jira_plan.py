"""Einlesen des CSV-Exports aus Jira, aus einer JQL-Suche oder aus Jira Plans (deutsche oder englische Oberfläche; Trennzeichen Semikolon, Komma oder Tab; Kodierung UTF-8, Windows-1252 oder UTF-16). Das Ergebnis ist eine Liste von `Issue`.

Fehlendes wird nicht erraten, sondern im `ImportReport` gemeldet. Gelesen werden Vorgangsschlüssel, Status, Titel, Hierarchie bzw. Vorgangstyp (als Ticket-Typ), Übergeordnetes Element bzw. Übergeordneter Schlüssel,
Story Points, Sprint, Team, Stichwörter (Labels), Lösung und „Prozent erledigt (manuell)“. Alle anderen Spalten (besonders Personen, Releases, Bereiche, Prioritäten und Komponenten) werden nicht gelesen. Jiras eigene Fortschrittsspalten („Fortschritt (%)“ und die zugehörigen
Schätzungsspalten) werden bewusst nicht gelesen: Atlassian nennt keine Formel, und die Werte beziehen auch im Plan ausgeblendete Vorgänge und alle Hierarchieebenen ein. Spalten mit „(hochrechnen)“ sind Summen über die
Kinder und werden übergangen, ebenso alle weiteren Spalten des Exports."""

import csv
import io
import math
import re
from collections import Counter
from dataclasses import dataclass, field, replace

import jira_constants as C
from jira_core import Issue, cycle_members, is_rejected_status


class PlanImportError(Exception):
    """Eingabe unbrauchbar (kein Schlüssel, kein Status, leere Datei); der Text ist für die Anzeige gedacht."""


@dataclass
class ImportReport:
    """Was beim Einlesen auffiel; die App zeigt es an, bevor eine Zahl gezeigt wird."""

    issues: int = 0
    notes: list[str] = field(default_factory=list)
    columns: list[dict] = field(default_factory=list)      # Erkennungsbericht: je Feld, wo es gefunden wurde und bei wie vielen Tickets ein Wert steht


FIELD_LABELS = (
    ("key", "Ticket-Schlüssel"), ("summary", "Titel"), ("type", "Ticket-Typ"), ("status", "Status"), ("points", "Story Points"), ("parent", "Übergeordnetes Ticket"),
    ("sprint", "Sprint"), ("team", "Team"), ("manual", "Prozent erledigt (manuell)"), ("resolution", "Lösung"), ("labels", "Stichwörter"))
NOT_FOUND = "nicht gefunden"

_ALIASES = {
    "key": ("vorgangsschlüssel", "issue key", "key", "schlüssel"),
    "summary": ("titel", "summary", "zusammenfassung"),
    "type": ("hierarchie", "issue type", "vorgangstyp", "type", "typ"),
    "status": ("vorgangsstatus", "status"),
    "points": ("story points", "story point", "storypoints", "story point estimate", "storypunkte", "story-punkte", "story-points", "custom field (story points)"),
    "parent": ("übergeordnetes element", "parent", "parent key", "übergeordneter vorgang", "übergeordneter schlüssel"),
    "sprint": ("sprint",),
    "team": ("team",),
    "labels": ("stichwörter", "stichworte", "stichwort", "labels", "label"),
    "manual": ("prozent erledigt (manuell)",),
    "resolution": ("lösung", "loesung", "resolution"),
}
DAY_ESTIMATE_HEADERS = ("schätzung (t)", "schätzung (tage)", "schaetzung (t)")      # die Schätzung in Tagen des Plan-Exports: wird nicht gelesen, nur gemeldet
_SUBTASK_NAMES = {"sub-task", "subtask", "sub task", "teilaufgabe", "unteraufgabe", "untervorgang"}


def parse_number(text) -> float | None:
    """Story Points aus Text oder Zahl; Komma oder Punkt als Dezimaltrenner. Leer, unlesbar, nicht endlich („nan“, „inf“, „1e999“) oder negativ = None: Ein solcher Wert würde jede Summe verfälschen."""
    if text is None or isinstance(text, bool):
        return None
    if isinstance(text, (int, float)):
        value = float(text)
    else:
        t = str(text).strip().replace(",", ".")
        if not t:
            return None
        try:
            value = float(t)
        except ValueError:
            return None
    return value if math.isfinite(value) and value >= 0 else None


def parse_manual_percent(text) -> float | None:
    """„Prozent erledigt (manuell)“ aus Text oder Zahl: eine Zahl von 0 bis 100 (Prozent, nicht Anteil: „0,5“ sind 0,5 %), mit oder ohne Prozentzeichen, Komma oder Punkt als Dezimaltrenner.
    Leer, unlesbar, nicht endlich oder außerhalb von 0 bis 100 = None: Ein solcher Wert würde den Fortschritt verfälschen."""
    if isinstance(text, str):
        text = text.strip().rstrip("%").strip()
    value = parse_number(text)
    return value if value is not None and value <= 100 else None


def _split_list(text: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in re.split(r"[,;]", text) if p.strip()) if text else ()


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", name.strip().lower())


def _decode(data: bytes) -> str:
    """Text der Datei: UTF-16 (Excel „Unicode-Text“, mit oder ohne Kennung), sonst UTF-8 mit oder ohne Kennung, sonst Windows-1252."""
    utf16 = ("utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-16-le" if data[1:2] == b"\x00" and data[3:4] == b"\x00"
             else "utf-16-be" if data[0:1] == b"\x00" and data[2:3] == b"\x00" else None)
    if utf16:
        try:
            return data.decode(utf16)
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


_CUSTOM_FIELD = re.compile(r"^(?:benutzerdefinierte felder|custom fields?)\s*\((.*)\)$")


def _field_name(header: str) -> str:
    """Name einer Spalte für den Vergleich: klein geschrieben; bei „Benutzerdefinierte Felder (Story Points)“ (Vorgangsexport) bzw. „Custom field (Story Points)“ der Name in der Klammer."""
    name = _norm(header)
    found = _CUSTOM_FIELD.match(name)
    return found.group(1).strip() if found else name


def _columns(header: list[str]) -> dict[str, list[int]]:
    """Spaltenindizes je Feld; mehrfach vorkommende Spalten (Sprint) liefern alle Indizes."""
    normed = [_field_name(h) for h in header]
    found: dict[str, list[int]] = {}
    for fieldname, names in _ALIASES.items():
        idx = [n for n, h in enumerate(normed) if h in names]
        if idx:
            found[fieldname] = idx
    return found


def field_counts(issues) -> dict[str, int]:
    """Bei wie vielen Tickets steht je Feld ein Wert (Story Points: eine Zahl, Eltern: ein Ticket, das im Bestand steht)."""
    return {
        "key": sum(bool(i.key) for i in issues), "summary": sum(bool(i.summary) for i in issues), "type": sum(bool(i.type) for i in issues),
        "status": sum(bool(i.status) for i in issues), "points": sum(i.points is not None for i in issues), "parent": sum(bool(i.parent) for i in issues),
        "sprint": sum(bool(i.sprints) for i in issues), "team": sum(bool(i.team) for i in issues), "manual": sum(i.manual_pct is not None for i in issues), "resolution": sum(bool(i.resolution) for i in issues),
        "labels": sum(bool(i.labels) for i in issues)}


def resolution_rows(issues) -> list[dict]:
    """Welche Lösungen („Resolution“) in den Daten vorkommen: Wert, Zahl der Tickets und ob er das Ticket aus der Rechnung nimmt (siehe `rejected_reason`). Häufigste zuerst; ohne Lösungen leer."""
    counts = Counter(i.resolution for i in issues if i.resolution)
    return [{"Lösung": value, "Tickets": n, "Wirkung": "zurückgewiesen: zählt nicht" if is_rejected_status(value) else "keine"} for value, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))]


def coverage_rows(issues, found_in: dict[str, str]) -> list[dict]:
    """Erkennungsbericht als Zeilen: Feld, Fundstelle (Spaltenkopf) und Zahl der Tickets mit Wert. Ein Feld ohne Fundstelle steht als „nicht gefunden“."""
    counts = field_counts(issues)
    return [{"Feld": label, "Gefunden in": found_in.get(name, NOT_FOUND), "Tickets mit Wert": counts[name] if name in found_in else 0, "von": len(issues)}
            for name, label in FIELD_LABELS]


_KEY_AT_START = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_]*-\d+)\b")


def _resolve_parents(issues: list[Issue]) -> list[Issue]:
    """Elternverweis als Schlüssel auflösen: ein Wert, der ein Ticketschlüssel der Datei ist, bleibt; sonst zählen in dieser Reihenfolge ein Schlüssel am Anfang des Werts
    („ABC-12 Titel“) und ein eindeutiger Titel. Alles andere (Eltern außerhalb der Datei, mehrdeutiger Titel) wird gelöscht, damit nichts ins Leere zeigt."""
    keys = {i.key for i in issues}
    by_title: dict[str, list[str]] = {}
    for i in issues:
        if i.summary.strip():
            by_title.setdefault(i.summary.strip().lower(), []).append(i.key)
    out = []
    for issue in issues:
        p = "" if issue.parent == issue.key else issue.parent          # ein Ticket, das sich selbst als Eltern nennt, hat keine
        if p and p not in keys:
            m = _KEY_AT_START.match(p)
            found = m.group(1) if m and m.group(1) in keys else ""
            if not found:
                titled = by_title.get(p.strip().lower(), [])
                found = titled[0] if len(titled) == 1 else ""
            p = found
        out.append(issue if p == issue.parent else replace(issue, parent=p))
    return out


def _cell(row: list[str], cols: dict[str, list[int]], name: str) -> str:
    """Erster nicht leere Wert der Spalte(n) `name` in der Zeile, sonst leer."""
    return next((row[i].strip() for i in cols.get(name, []) if i < len(row) and row[i].strip()), "")


def _cells(row: list[str], cols: dict[str, list[int]], name: str) -> list[str]:
    """Alle nicht leeren Werte der Spalten `name` (Sprint und Stichwörter kommen mehrfach vor)."""
    return [row[i].strip() for i in cols.get(name, []) if i < len(row) and row[i].strip()]


def _listed(row: list[str], cols: dict[str, list[int]], name: str) -> tuple[str, ...]:
    return tuple(part for value in _cells(row, cols, name) for part in _split_list(value))


def _issue_from_row(row: list[str], cols: dict[str, list[int]]) -> tuple[Issue, bool, bool]:
    """Ein Ticket aus einer Zeile des Exports; die beiden letzten Werte sagen, ob die Story Points bzw. der manuelle Prozentwert einen Text enthielten, der keine brauchbare Zahl ist."""
    type_name = _cell(row, cols, "type") or "Story"
    raw_points = _cell(row, cols, "points")
    points = parse_number(raw_points)
    raw_manual = _cell(row, cols, "manual")
    manual = parse_manual_percent(raw_manual)
    issue = Issue(
        key=_cell(row, cols, "key"), summary=_cell(row, cols, "summary"), type=type_name, is_subtask=_norm(type_name) in _SUBTASK_NAMES, status=_cell(row, cols, "status"), points=points,
        parent=_cell(row, cols, "parent"), sprints=_listed(row, cols, "sprint"), team=_cell(row, cols, "team"), resolution=_cell(row, cols, "resolution"), manual_pct=manual,
        labels=tuple(dict.fromkeys(_listed(row, cols, "labels"))))
    return issue, bool(raw_points) and points is None, bool(raw_manual) and manual is None


def _first_keys(keys, limit: int = 3) -> str:
    return ", ".join(keys[:limit]) + (" …" if len(keys) > limit else "")


def _report_notes(cols: dict[str, list[int]], header: list[str], lost_parents: int, bad_points: int, duplicate_keys=(), self_parents: int = 0, cycle_keys=(), bad_manual: int = 0) -> list[str]:
    """Was dem Nutzer vor der ersten Zahl gesagt werden muss: fehlende Spalten, verlorene Eltern, unlesbare Story Points."""
    notes = []
    if "points" not in cols:
        days = [h.strip() for h in header if _norm(h) in DAY_ESTIMATE_HEADERS]
        unread = f" Die Schätzung in Tagen („{', '.join(days)}“) wird nicht gelesen." if days else ""
        notes.append(f"Keine Story-Points-Spalte gefunden.{unread} Alle Tickets gelten als ungeschätzt und wiegen gleich viel.")
    if "parent" not in cols:
        notes.append("Keine Spalte „Übergeordnetes Element“: Epics und Hierarchie lassen sich nicht zuordnen.")
    if "sprint" not in cols:
        notes.append("Keine Sprint-Spalte gefunden.")
    if lost_parents:
        notes.append(f"{lost_parents} Verweise auf übergeordnete Tickets konnten keinem Ticket der Datei zugeordnet werden (Eltern außerhalb der Datei, oder ein Titel statt eines Schlüssels, der nicht eindeutig ist).")
    if bad_points:
        notes.append(f"Nicht lesbare Story Points (keine Zahl, nicht endlich oder negativ): {bad_points}. Diese Tickets gelten als ungeschätzt.")
    if bad_manual:
        notes.append(f"Nicht lesbare Werte in „Prozent erledigt (manuell)“ (keine Zahl von 0 bis 100): {bad_manual}. Diese Tickets nutzen ihren Status.")
    if duplicate_keys:
        notes.append(f"Schlüssel, die mehrfach vorkommen: {len(duplicate_keys)} ({_first_keys(duplicate_keys)}). Die Zuordnung zu übergeordneten Tickets und die Wahl eines Teilprojekts können dann falsch sein. Bitte den Export prüfen.")
    if self_parents:
        notes.append(f"Tickets, die sich selbst als übergeordnetes Ticket nennen: {self_parents}. Dieser Verweis wird ignoriert.")
    if cycle_keys:
        notes.append(f"Tickets in einem Zyklus der Eltern-Verweise: {len(cycle_keys)} ({_first_keys(cycle_keys)}). Sie zählen nicht, ihre Story Points fehlen im Fortschritt. Bitte den Export prüfen.")
    return notes


def read_plan(data: bytes, max_issues: int = C.MAX_IMPORT_ISSUES) -> tuple[tuple[Issue, ...], ImportReport]:
    """Liest den CSV-Export aus Jira (Trennzeichen Semikolon, Komma oder Tab). Pflicht sind Schlüssel und Status; alles andere ist optional."""
    text = _decode(data)
    first, _, rest = text.partition("\n")
    if first.strip().lower().startswith("sep="):          # Excel schreibt manchmal „sep=;“ als erste Zeile: sie nennt das Trennzeichen und ist keine Kopfzeile
        declared = first.strip()[4:5]
        text, first = rest, rest.partition("\n")[0]
        delimiter = declared if declared in (";", ",") else None
    else:
        delimiter = None
    if delimiter is None:
        counts = {";": first.count(";"), ",": first.count(","), "\t": first.count("\t")}          # die Kopfzeile besteht fast nur aus Trennzeichen; Titel mit Kommas verfälschen sie nicht
        delimiter = max(counts, key=lambda d: (counts[d], d == ","))                                # bei Gleichstand das Komma
    try:
        return _read_rows(text, delimiter, max_issues)
    except csv.Error as exc:
        if "field larger than field limit" in str(exc):
            raise PlanImportError("Eine Zelle der Datei ist größer als 128 KB: Das ist wahrscheinlich eine Beschreibung oder ein Kommentar. Bitte solche Spalten vor dem Hochladen löschen "
                                  "(nur Vorgangsschlüssel, Vorgangsstatus, Hierarchie, Übergeordnetes Element und Story Points werden gebraucht).") from exc
        raise PlanImportError(f"Die Datei lässt sich nicht als CSV lesen ({exc}). Erwartet wird der CSV-Export aus Jira.") from exc


def _read_rows(text: str, delimiter: str, max_issues: int) -> tuple[tuple[Issue, ...], ImportReport]:
    """Der Teil von `read_plan` nach der Wahl von Kodierung und Trennzeichen."""
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    header = next(reader, None)
    if header is None:
        raise PlanImportError("Die Datei ist leer.")
    cols = _columns(header)
    for needed, label in (("key", "Vorgangsschlüssel"), ("status", "Vorgangsstatus")):
        if needed not in cols:
            raise PlanImportError(f"Die Spalte „{label}“ fehlt. Gefunden: {', '.join(h for h in header if h) or '(keine Kopfzeile)'}. Erwartet wird der CSV-Export aus Jira.")
    body = []
    for r in reader:          # zeilenweise und mit Abbruch an der Obergrenze: Eine riesige Datei soll nicht erst ganz im Speicher stehen, bevor sie abgelehnt wird
        if any(c.strip() for c in r):
            body.append(r)
            if len(body) > max_issues:
                raise PlanImportError(f"Die Datei hat mehr Tickets als die Obergrenze von {max_issues}. Bitte die Suche (JQL) oder den Plan einschränken und neu exportieren.")

    issues, bad_points, bad_manual = [], 0, 0
    for row in body:
        if not _cell(row, cols, "key"):
            continue
        issue, unreadable, unreadable_manual = _issue_from_row(row, cols)
        issues.append(issue)
        bad_points += unreadable
        bad_manual += unreadable_manual
    with_parent = sum(bool(i.parent) for i in issues)
    self_parents = sum(i.parent == i.key for i in issues)
    issues = _resolve_parents(issues)
    lost_parents = with_parent - self_parents - sum(bool(i.parent) for i in issues)
    duplicate_keys = [key for key, n in Counter(i.key for i in issues).items() if n > 1]
    cycle_keys = [issues[n].key for n in cycle_members(issues)]
    report = ImportReport(issues=len(issues))
    report.columns = coverage_rows(issues, {name: ", ".join(dict.fromkeys(header[i].strip() for i in idx)) for name, idx in cols.items()})
    report.notes = _report_notes(cols, header, lost_parents, bad_points, duplicate_keys, self_parents, cycle_keys, bad_manual)
    return tuple(issues), report
