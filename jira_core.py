"""Kern (nur numpy/Standardbibliothek): gewichteter Fortschritt aus Status, Story Points und Aggregationsebenen.

Modell: Ein *Atom* ist ein Blatt des Ticket-Baums, also ein Ticket ohne Kinder (Story, Task, Bug oder Sub-Task; Epics, Initiativen und Themen zählen nie selbst, und eine Story mit
Sub-Tasks zählt durch ihre Sub-Tasks). Es hat ein Gewicht w (die Story Points; fehlen sie, nach der gewählten Regel: ein Median geschätzter Atome, 1 oder nicht gezählt) und eine Gutschrift c in [0, 1] (Anteil der Arbeit, der laut Statusname als getan gilt). Der Fortschritt einer Gruppe G ist
P(G) = sum_G w*c / sum_G w. Zurückgewiesene Tickets (und alles unter ihnen) sind keine Atome."""

import heapq
import re
import unicodedata
from dataclasses import dataclass, replace
from functools import lru_cache
from statistics import median

import numpy as np

import jira_constants as C

STRUCTURAL_TYPES = ("epic", "initiative", "initiativen", "thema", "theme")      # Ebenen über der Story: fassen Tickets zusammen, zählen selbst nie


@dataclass(frozen=True)
class Issue:
    """Ein Ticket in der Form, die der Kern braucht. `points` (Story Points) ist None, wenn das Ticket nicht geschätzt ist."""

    key: str
    summary: str = ""
    type: str = "Story"
    is_subtask: bool = False
    status: str = "To Do"
    points: float | None = None
    parent: str = ""                 # Schlüssel des übergeordneten Tickets, leer ohne Eltern
    sprints: tuple[str, ...] = ()    # in Jira-Reihenfolge; der letzte ist der aktuelle
    team: str = ""
    resolution: str = ""             # Lösung („Resolution“), z. B. „Duplikat“ oder „Abgelehnt“: eine zurückweisende Lösung nimmt das Ticket aus der Rechnung, auch bei Status „Done“
    manual_pct: float | None = None  # „Prozent erledigt (manuell)“ (0 bis 100); ist es gesetzt, gilt es bei einem zählenden Ticket statt der Gutschrift des Status
    labels: tuple[str, ...] = ()     # Stichwörter (Labels)
    context_only: bool = False       # setzt nur der Stichwort-Filter: Das Ticket steht als Weg zu einem getroffenen Ticket im Baum und zählt nie selbst

    @property
    def is_epic(self) -> bool:
        """Epic oder eine höhere Ebene (Initiative, Thema): Behälter für Tickets, kein Atom."""
        return self.type.strip().lower() in STRUCTURAL_TYPES


# ---------------------------------------------------------------- Status und Gutschriften

@lru_cache(maxsize=2048)       # je Auswertung kommen nur wenige Statusnamen vor, aber jedes Ticket fragt sie viele Male ab (nur Namen, keine Ticketdaten; begrenzt)
def name_key(name: str) -> str:
    """Statusname für den Vergleich: klein geschrieben, ohne Akzente und Umlaut-Punkte, nur Buchstaben und Ziffern („Won't do“ → „wontdo“, „Zurückgewiesen“ → „zuruckgewiesen“)."""
    plain = unicodedata.normalize("NFKD", (name or "").lower())
    return "".join(ch for ch in plain if ch.isalnum() and not unicodedata.combining(ch))


# Zurückgewiesen und Verwandte: das Ticket wird nicht umgesetzt und fällt aus der Fortschrittsrechnung ganz heraus (Gewicht und Anzahl)
_REJECTED_KEYS = (
    "rejected", "declined", "zuruckgewiesen", "zueruckgewiesen", "zurueckgewiesen", "abgelehnt", "wontdo", "willnotdo", "wontfix", "wontimplement", "nichtumgesetzt",
    "cancel", "abgebrochen", "verworfen", "storniert", "abandon", "duplicate", "duplikat", "obsolete", "obsolet", "invalid", "ungultig")
# Namen, die erst als ganzer Name zurückweisen: „Closed“ und „Geschlossen“ heißen hier „ohne Umsetzung geschlossen“; „Closed - Done“, „Not closed“ oder „Abgeschlossen“ sind etwas anderes (der Vergleich nutzt `name_key`)
_REJECTED_EXACT = ("closed", "geschlossen")
# Verneinungen vor den Positivwörtern: „Not done“ ist nicht fertig, „Untested“ nicht getestet
_NEGATED_KEYS = (
    "notdone", "undone", "nichtfertig", "unfertig", "nichterledigt", "unresolved", "notresolved", "unreleased", "notreleased", "notclosed", "nichtgeschlossen",
    "nichtabgeschlossen", "unabgeschlossen", "incomplete", "unvollstandig", "unfinished", "notfinished", "notmerged", "unmerged", "nichtgemerged", "nichtgemergt",
    "untested", "nottested", "ungetestet", "nichtgetestet", "unreviewed", "notreviewed", "nichtgepruft", "ungepruft", "nichtuberpruft", "nichtreviewed")
_DONE_KEYS = (
    "done", "closed", "resolved", "fertig", "erledigt", "abgeschlossen", "geschlossen", "released", "deployed", "delivered", "ausgeliefert", "complete", "finished",
    "production", "produktion", "produktiv")
_MERGED_KEYS = ("merged", "gemerged", "gemergt", "zusammengefuhrt")
_TEST_KEYS = ("test", "abnahme", "acceptance", "verif", "validat")
_TEST_TOKENS = ("qa", "uat")
_REVIEW_KEYS = ("review", "uberpruf", "gepruft", "prufung", "prufen", "begutachtung")       # „In Review“, „Wird überprüft“, „Geprüft“, „In Prüfung“: zählt wie Merged


# Beispielnamen je Klasse für die Beschreibung in der App; tests/test_status.py prüft, dass jeder Name wirklich in seine Klasse fällt
STATUS_EXAMPLES = {
    "done": ("Done", "Resolved", "Fertig", "Erledigt", "Abgeschlossen", "Released", "Deployed", "Live", "Ready4Prod", "In Production"),
    "test": ("In Test", "Testing", "Ready4Test", "QA", "UAT", "Abnahme", "Verification", "Getestet"),
    "merged": ("Merged", "Gemerged", "Zusammengeführt"),
    "review": ("In Review", "Code Review", "Wird überprüft", "Geprüft", "In Prüfung"),
    "other": ("Backlog", "To Do", "Specification", "Estimate", "In Arbeit", "In Progress", "On Hold", "Not done", "Nicht fertig", "Untested"),
    "rejected": ("Rejected", "Zurückgewiesen", "Won't do", "Abgelehnt", "Closed", "Geschlossen", "Cancelled", "Duplicate", "Obsolete"),
}


@lru_cache(maxsize=2048)       # siehe name_key
def status_class(name: str) -> str:
    """Klasse eines Status nach seinem Namen (deutsch und englisch; „Closed“ und „Geschlossen“ als ganzer Name gelten als rejected): rejected, done, merged, test, review oder other. Reihenfolge: zurückgewiesen; Verneinungen
    („Not done“) sind other; dann fertig-klingende Namen („Done“, „Erledigt“, „Released“, „…Prod“), merged, Test („In Test“, „Testing“, „QA“, „Abnahme“) und
    Review („In Review“, „Wird überprüft“); alles Übrige ist other."""
    key = name_key(name)
    if key in _REJECTED_EXACT or any(w in key for w in _REJECTED_KEYS):
        return "rejected"
    if any(w in key for w in _NEGATED_KEYS):
        return "other"
    tokens = {name_key(t) for t in re.split(r"[^\w]+", (name or "").lower()) if t}
    if any(w in key for w in _DONE_KEYS) or key.endswith("prod") or "live" in tokens:
        return "done"
    if any(w in key for w in _MERGED_KEYS):
        return "merged"
    if any(w in key for w in _TEST_KEYS) or tokens & set(_TEST_TOKENS):
        return "test"
    if any(w in key for w in _REVIEW_KEYS):
        return "review"
    return "other"


def is_done_status(name: str) -> bool:
    return status_class(name) == "done"


def is_rejected_status(name: str) -> bool:
    return status_class(name) == "rejected"


def rejected_reason(issue) -> str:
    """Warum ein Ticket selbst zurückgewiesen ist: sein Status oder seine Lösung (Duplikat, Abgelehnt, Won't do …), sonst leer. Der Status geht vor."""
    if is_rejected_status(issue.status):
        return issue.status
    return f"Lösung: {issue.resolution}" if issue.resolution and is_rejected_status(issue.resolution) else ""


def rejected_indices(issues) -> frozenset[int]:
    """Indizes der Tickets, die selbst (Status oder Lösung) oder über ein übergeordnetes Ticket zurückgewiesen sind (die Tickets unter einem zurückgewiesenen Epic zählen auch nicht)."""
    by_key = {t.key: t for t in issues}
    out = {i for i, t in enumerate(issues) if rejected_reason(t)}
    for i, t in enumerate(issues):
        current = by_key.get(t.parent)
        for _ in range(20):               # höchstens 20 Ebenen hoch; ein Zyklus in den Eltern-Verweisen endet damit
            if current is None:
                break
            if rejected_reason(current):
                out.add(i)
                break
            current = by_key.get(current.parent)
    return frozenset(out)


def status_credit(status: str) -> float:
    """Gutschrift eines Status nach seinem Namen: fertig 1, Test 0.9, Merged oder Review 0.8, alles andere 0."""
    return C.STATUS_CLASS_CREDIT.get(status_class(status), 0.0)


def status_credits(statuses, overrides=()) -> dict[str, float]:
    """Gutschrift je Status nach dem Namen; `overrides` (Paare Status, Gutschrift) ersetzen einzelne Werte."""
    own = dict(overrides)
    return {s: float(own[s]) if s in own else status_credit(s) for s in statuses}


def apply_credit_edits(shown, edited_rows: dict) -> tuple[tuple[str, float], ...]:
    """Überträgt Änderungen der Tabelle (`edited_rows` von st.data_editor: {Zeile: {Spalte: Wert}}) auf die gezeigten Gutschriften (Paare Status, Gutschrift in 0..1).
    Die Spalte der Tabelle heißt `Gewicht (%)`; Werte werden auf 0 bis 100 begrenzt."""
    out = [[s, float(c)] for s, c in shown]
    for row, changes in edited_rows.items():
        if "Gewicht (%)" in changes and changes["Gewicht (%)"] is not None:
            out[int(row)][1] = min(max(float(changes["Gewicht (%)"]), 0.0), 100.0) / 100.0
    return tuple((s, c) for s, c in out)


def credit_overrides(base, credits) -> tuple[tuple[str, float], ...]:
    """Welche Gutschriften weichen vom Namen ab? `base` und `credits`: Paare Status, Gutschrift in 0..1 (nach Namen bzw. wie eingestellt); Rückgabe: nur die abweichenden."""
    own = dict(base)
    return tuple((s, float(c)) for s, c in credits if s in own and abs(float(c) - own[s]) > 1e-9)


def edited_overrides(old, base, shown, edited_rows: dict) -> tuple[tuple[str, float], ...]:
    """Abweichungen vom Namen nach einer Änderung der Tabelle: Die bisherigen für Status, die gerade nicht in der Tabelle stehen (anderes Teilprojekt), bleiben; für die gezeigten
    werden sie neu bestimmt. `old`: bisherige Abweichungen, `base`: Gutschriften nach Namen, `shown`: die gezeigten Gutschriften, `edited_rows`: Änderungen von st.data_editor."""
    shown_names = {s for s, _ in shown}
    kept = {s: c for s, c in old if s not in shown_names}
    kept.update(dict(credit_overrides(base, apply_credit_edits(shown, edited_rows))))
    return tuple(kept.items())


_NEW_KEYS = ("todo", "open", "backlog", "offen", "neu", "new", "selected", "ready", "specification", "spezifikation", "estimate", "schatzung")


# Namen, die nach „läuft noch“ oder „wartet“ klingen: zählen 0 % und sind damit erkannt (nicht zu verwechseln mit einem Namen, den keine Regel kennt)
_ACTIVE_KEYS = ("progress", "arbeit", "bearbeitung", "doing", "wip", "develop", "entwicklung", "implement", "umsetzung", "hold", "block", "wartet", "waiting", "pause", "analys", "refine",
                "planung", "planning", "draft", "entwurf", "pending")


def status_recognized(name: str) -> bool:
    """Hat der Name eines Status eine erkannte Bedeutung? Ja, wenn er in eine Klasse fällt (fertig, Test, Merged, Review, zurückgewiesen), eine Verneinung ist („Not done“) oder wie ein bekannter Name für
    „noch nicht fertig“ klingt (Backlog, To Do, Specification, In Arbeit, In Progress, On Hold …). Alles andere zählt zwar 0 %, aber nur, weil keine Regel den Namen kennt."""
    key = name_key(name)
    return (status_class(name) != "other" or any(w in key for w in _NEGATED_KEYS) or any(w in key for w in _NEW_KEYS) or any(w in key for w in _ACTIVE_KEYS))


def new_rank(name: str) -> int:
    """0 für Namen, die nach „noch nicht begonnen“ klingen (Backlog, To Do, Specification …), sonst 1: ordnet Status gleicher Gutschrift in die Reihenfolge des Workflows.
    Namen, die nach fertig, Test, Merged oder Review klingen („Ready4Test“), sind nie „noch nicht begonnen“."""
    key = name_key(name)
    return 0 if status_class(name) == "other" and any(w in key for w in _NEW_KEYS) else 1


# ---------------------------------------------------------------- Hierarchie

def children_of(issues) -> dict[str, list[int]]:
    """Indizes der direkten Kinder je Eltern-Schlüssel."""
    out: dict[str, list[int]] = {}
    for idx, issue in enumerate(issues):
        if issue.parent:
            out.setdefault(issue.parent, []).append(idx)
    return out


def subtree_keys(issues, root: str) -> set[str]:
    """Schlüssel des Tickets `root` und aller Tickets darunter (Kinder, Enkel, ...); Zyklen in den Eltern-Verweisen enden, ohne etwas doppelt zu zählen."""
    if root not in {t.key for t in issues}:
        raise ValueError(f"unbekannte Wurzel {root!r}")
    kids = children_of(issues)
    seen, stack = {root}, [root]
    while stack:
        for j in kids.get(stack.pop(), []):
            if issues[j].key not in seen:
                seen.add(issues[j].key)
                stack.append(issues[j].key)
    return seen


def scope_issues(issues, root: str = C.ROOT_ALL) -> tuple[Issue, ...]:
    """Teilprojekt als eigenständiger Datensatz: das Ticket `root` und alles darunter in der Reihenfolge der Daten. Die Wurzel verliert ihr übergeordnetes Ticket, damit nichts nach außen zeigt:
    Epic-Zuordnung, geerbter Sprint und Hierarchiestufen beginnen dann an der Wurzel. Ohne Wurzel bleibt alles."""
    if root == C.ROOT_ALL:
        return tuple(issues)
    keep = subtree_keys(issues, root)
    return tuple(replace(t, parent="") if t.key == root else t for t in issues if t.key in keep)


# ---------------------------------------------------------------- Stichwort-Filter

def label_carriers(issues) -> list[int]:
    """Indizes der Tickets, deren Stichwörter beim Filter zählen: die Epics und die Tickets der Ebene darüber. Zu dieser Ebene gehört jedes Ticket mit einem Epic direkt darunter (gleich welchen Typs) und außerdem
    jedes Ticket ohne Epic darunter und darüber, dessen Typ „Aufgabe“ ist oder so heißt wie der eines Tickets direkt über einem Epic."""
    by_key = {t.key: t for t in issues}

    def ancestors(t) -> set[str]:
        seen: set[str] = set()
        while t.parent in by_key and t.parent not in seen:
            seen.add(t.parent)
            t = by_key[t.parent]
        return seen

    epics = {t.key for t in issues if _type_of(t) == "epic"}
    direct = {t.parent for t in issues if t.key in epics and t.parent}
    over_an_epic = set().union(*(ancestors(t) for t in issues if t.key in epics))
    level_types = {C.LABEL_LEVEL_TYPE} | {_type_of(t) for t in issues if t.key in direct}

    def carries(t) -> bool:
        if t.key in epics or t.key in direct:
            return True
        return _type_of(t) in level_types and t.key not in over_an_epic and not ancestors(t) & epics
    return [i for i, t in enumerate(issues) if carries(t)]


def label_choices(issues) -> list[str]:
    """Stichwörter, nach denen sich filtern lässt: alle, die an einem Epic oder eine Ebene darüber stehen (siehe `label_carriers`), alphabetisch."""
    return sorted({label for i in label_carriers(issues) for label in issues[i].labels}, key=lambda s: (s.lower(), s))


def filter_by_label(issues, label: str = C.LABEL_ALL) -> tuple[Issue, ...]:
    """Datensatz zum Stichwort `label`: jedes Epic und jedes Ticket eine Ebene darüber, das dieses Stichwort hat, mit allem darunter, in der Reihenfolge der Daten. Die Tickets über einem Treffer bleiben,
    damit der Baum und die Wahl eines Teilprojekts stimmen, sind aber als `context_only` markiert und zählen nie selbst. Alles andere fällt weg. Stichwörter an anderen Tickets (Stories, Sub-Tasks)
    spielen keine Rolle. Ohne Stichwort bleibt alles."""
    if label == C.LABEL_ALL:
        return tuple(issues)
    hits = [i for i in label_carriers(issues) if label in issues[i].labels]
    kids = children_of(issues)
    inside, stack = set(hits), list(hits)
    while stack:
        for j in kids.get(issues[stack.pop()].key, []):
            if j not in inside:
                inside.add(j)
                stack.append(j)
    index = {t.key: n for n, t in enumerate(issues)}
    above: set[int] = set()
    for i in hits:
        j = index.get(issues[i].parent)
        while j is not None and j not in inside and j not in above:
            above.add(j)
            j = index.get(issues[j].parent)
    return tuple(replace(t, context_only=True) if i in above else t for i, t in enumerate(issues) if i in inside or i in above)


def select_atoms(issues, skip: frozenset[int] = frozenset()) -> list[int]:
    """Zählende Tickets: die Blätter des Ticket-Baums, also Tickets ohne Kinder, außer Epics (und höheren Ebenen). Tickets in `skip` (zurückgewiesene) sind keine Atome und gelten auch nicht
    als Kinder: Eine Story, deren Sub-Tasks alle zurückgewiesen sind, ist dann selbst ein Blatt. Tickets, die beim Stichwort-Filter nur als Weg dastehen (`context_only`), zählen nie."""
    parents = {t.parent for i, t in enumerate(issues) if i not in skip and t.parent}
    return [i for i, t in enumerate(issues) if i not in skip and not t.is_epic and not t.context_only and t.key not in parents]


def cycle_members(issues) -> list[int]:
    """Indizes der Tickets, die in einem Zyklus der Eltern-Verweise liegen (A hat B als Eltern, B hat A; auch ein Ticket, das sich selbst als Eltern nennt). Sie haben je ein Kind, sind also nie Blätter
    und zählen deshalb nicht; Tickets darunter bleiben unberührt."""
    index = {t.key: n for n, t in enumerate(issues)}
    state = [0] * len(issues)          # 0 nicht besucht, 1 auf dem aktuellen Weg, 2 fertig
    members: list[int] = []
    for start in range(len(issues)):
        path, node = [], start
        while node is not None and state[node] == 0:
            state[node] = 1
            path.append(node)
            node = index.get(issues[node].parent)
        if node is not None and state[node] == 1:
            members.extend(path[path.index(node):])
        for visited in path:
            state[visited] = 2
    return sorted(members)


def tree_depths(issues, ctx: dict | None = None) -> list[int]:
    """Tiefe jedes Tickets im Ticket-Baum (0 = oberste Stufe der Daten, bei einem Teilprojekt die Wurzel); die Stufe des Tickets im Sinne von „gleiche Stufe“. `ctx`: siehe `cached`."""
    def build():
        depth = [0] * len(issues)
        for i, d, _ in tree_order(issues, C.ROOT_ALL, ctx):
            depth[i] = d
        return depth
    return cached(ctx, "depths", build)


def tree_order(issues, root: str = C.ROOT_ALL, ctx: dict | None = None) -> list[tuple[int, int, int]]:
    """Die Tickets als Wald in Tiefensuche-Reihenfolge: (Index, Tiefe, Index des Elternknotens im Baum oder -1). Wurzeln sind Tickets ohne Eltern in der Datei; ein Zyklus
    ohne Wurzel folgt am Ende und beginnt bei seinem ersten Ticket. Mit `root` nur dieser Teilbaum, die Wurzel in Tiefe 0. Mit `ctx` (siehe `cached`) wird die Reihenfolge je Wurzel nur einmal
    berechnet; die Liste gehört dann dem Zwischenspeicher und wird nicht verändert."""
    return cached(ctx, ("tree_order", root), lambda: _tree_order(issues, root))


def _tree_order(issues, root: str) -> list[tuple[int, int, int]]:
    index = {t.key: n for n, t in enumerate(issues)}
    kids = children_of(issues)
    out: list[tuple[int, int, int]] = []
    seen: set[int] = set()

    def walk(start: int) -> None:
        stack = [(start, 0, -1)]
        while stack:
            i, depth, parent = stack.pop()
            if i in seen:
                continue
            seen.add(i)
            out.append((i, depth, parent))
            for j in reversed(kids.get(issues[i].key, [])):
                stack.append((j, depth + 1, i))

    if root != C.ROOT_ALL:
        if root not in index:
            raise ValueError(f"unbekannte Wurzel {root!r}")
        walk(index[root])
        return out
    for n, t in enumerate(issues):
        if t.parent not in index or t.parent == t.key:
            walk(n)
    for n in range(len(issues)):
        walk(n)
    return out


def parent_root(issues, root: str, ctx: dict | None = None) -> str:
    """Die Wurzel eine Stufe höher: das übergeordnete Ticket von `root`, wenn es als Wurzel taugt (siehe `root_choices`), sonst das ganze Projekt. Für das ganze Projekt selbst gibt es nichts darüber."""
    if root == C.ROOT_ALL:
        return C.ROOT_ALL
    parent = next((t.parent for t in issues if t.key == root), "")
    return parent if parent in dict(root_choices(issues, ctx)) else C.ROOT_ALL


def root_for_click(issues, key: str) -> str | None:
    """Wohin führt ein Klick auf das Ticket `key` in einem Diagramm? Auf ein Ticket, das als Wurzel taugt (siehe `root_choices`, also eines mit Kindern), und auf das ganze Projekt; sonst (Blatt,
    unbekannter Schlüssel, die Sammelwurzel „Projekt“ des Teilprojektbaums) nirgendwohin (None)."""
    return key if key == C.ROOT_ALL or key in dict(root_choices(issues)) else None


def root_choices(issues, ctx: dict | None = None) -> list[tuple[str, int]]:
    """Tickets, die als Wurzel einer Teilauswertung taugen (alle mit Kindern, außer Sub-Tasks; Sub-Tasks zählen nicht als Kinder, eine Story nur mit Sub-Tasks hat darunter nichts zu zeigen), in der
    Reihenfolge des Baums mit ihrer Tiefe. `ctx`: siehe `cached`."""
    def build():
        kids = {t.parent for t in issues if t.parent and not t.is_subtask}
        return [(issues[i].key, depth) for i, depth, _ in tree_order(issues, C.ROOT_ALL, ctx) if issues[i].key in kids and not issues[i].is_subtask]
    return cached(ctx, "root_choices", build)


# ---------------------------------------------------------------- Gewichte

def cached(ctx: dict | None, key, make):
    """Ergebnis von `make()`, bei gleichem `key` nur einmal berechnet und in `ctx` abgelegt (ohne `ctx` einfach berechnet). `ctx` gehört dem Aufrufer, lebt nur für eine Reihe von Aufrufen mit denselben
    Tickets und ist keine globale Ablage; der Schlüssel muss nennen, was das Ergebnis sonst noch ändert."""
    if ctx is None:
        return make()
    if key not in ctx:
        ctx[key] = make()
    return ctx[key]


def _type_of(issue: Issue) -> str:
    return issue.type.strip().lower()


def _median_table(source, members, key_of) -> dict:
    """Median der Story Points je Gruppe: `members` sind Indizes in `source`, `key_of(i)` ordnet ein Ticket seiner Gruppe zu. Die Werte werden nach Gruppe und Wert sortiert; der Median einer Gruppe
    ist der mittlere Wert, bei gerader Anzahl der Mittelwert der beiden mittleren (wie `statistics.median`, mit demselben Ergebnis)."""
    members = list(members)
    if not members:
        return {}
    code_of: dict = {}
    codes = np.fromiter((code_of.setdefault(key_of(i), len(code_of)) for i in members), dtype=np.int64, count=len(members))
    points = np.fromiter((source[i].points for i in members), dtype=float, count=len(members))
    order = np.lexsort((points, codes))
    sorted_codes, sorted_points = codes[order], points[order]
    starts = np.flatnonzero(np.r_[True, sorted_codes[1:] != sorted_codes[:-1]])
    sizes = np.diff(np.r_[starts, len(sorted_codes)])
    low, high = starts + (sizes - 1) // 2, starts + sizes // 2
    medians = (sorted_points[low] + sorted_points[high]) / 2
    keys = list(code_of)
    return {keys[int(sorted_codes[s])]: float(m) for s, m in zip(starts, medians, strict=True)}


def _plan_pool(plan_issues, ctx=None, subtasks_out: bool = False) -> list[int]:
    """Die geschätzten zählenden Tickets des ganzen Plans (ohne zurückgewiesene; mit `subtasks_out` auch ohne Sub-Tasks, wie in der Auswertung): Grundlage der Mediane „im ganzen Plan“."""
    def build():
        skip = rejected_indices(plan_issues)
        if subtasks_out:
            skip = skip | frozenset(i for i, t in enumerate(plan_issues) if t.is_subtask)
        return [j for j in select_atoms(plan_issues, skip=skip) if plan_issues[j].points is not None]
    return cached(ctx, ("plan_pool", subtasks_out), build)


def _unestimated_weight(issues, pool, rule: str, plan_issues, ctx=None, subtasks_out: bool = False, plan_ctx=None):
    """Funktion Ticketindex -> Gewicht für ein Ticket ohne Story Points nach `rule`. Gebaut werden nur die Mediantabellen, die die Regel braucht."""
    if rule == C.UNEST_ONE:
        return lambda i: 1.0
    if rule == C.UNEST_IGNORE:
        return lambda i: 0.0
    if rule == C.UNEST_PLAN:
        pctx = plan_ctx if plan_ctx is not None else ctx
        plan_depth = cached(pctx, "plan_depth", lambda: dict(zip((t.key for t in plan_issues), tree_depths(plan_issues, plan_ctx), strict=True)))
        by_plan_level = _median_table(plan_issues, _plan_pool(plan_issues, pctx, subtasks_out), lambda j: plan_depth[plan_issues[j].key])
        return lambda i: by_plan_level.get(plan_depth.get(issues[i].key), 1.0)
    depth = tree_depths(issues, ctx)
    by_level = _median_table(issues, pool, lambda i: depth[i])
    if rule == C.UNEST_MEDIAN:
        return lambda i: by_level.get(depth[i], 1.0)
    by_type = _median_table(issues, pool, lambda i: _type_of(issues[i]))
    by_parent = _median_table(issues, pool, lambda i: issues[i].parent)
    if rule == C.UNEST_TYPE:
        return lambda i: by_type.get(_type_of(issues[i]), 1.0)
    if rule == C.UNEST_SIBLINGS:
        return lambda i: by_parent.get(issues[i].parent, 1.0)
    if rule == C.UNEST_TEAM:
        by_team = _median_table(issues, pool, lambda i: issues[i].team)
        return lambda i: by_team.get(issues[i].team, 1.0)
    plan_pool = _plan_pool(plan_issues, plan_ctx if plan_ctx is not None else ctx, subtasks_out)
    plan_median = float(median([plan_issues[j].points for j in plan_pool])) if plan_pool else None

    def chain(i: int) -> float:         # Rückfallkette: Geschwister, Typ, Stufe, Median des ganzen Plans, sonst 1
        for found in (by_parent.get(issues[i].parent), by_type.get(_type_of(issues[i])), by_level.get(depth[i]), plan_median):
            if found is not None:
                return found
        return 1.0
    return chain


def atom_weights(issues, atoms, rule: str = C.DEFAULT_UNEST, basis=None, plan=None, ctx: dict | None = None, subtasks_out: bool = False,
                 plan_ctx: dict | None = None) -> np.ndarray:
    """Gewicht je Atom: die Story Points des Tickets; fehlen sie, entscheidet die Regel (die Buchstaben stehen in `jira_constants`). Die Regeln mit Median nehmen den Median der geschätzten Atome
    aus `basis` (Voreinstellung: `atoms`, z. B. die gezählten Atome, wenn die Gewichte zurückgewiesener Atome bestimmt werden), und zwar aus derselben Gruppe wie das Ticket: A gleiche Stufe
    (Tiefe im Ticket-Baum), C gleicher Typ, D gleiches übergeordnetes Ticket, E gleiches Team; B gleiche Stufe im ganzen Plan (`plan`, Voreinstellung `issues`: die Stufe zählt dann in
    den Tiefen des ganzen Plans, nicht des Teilbaums); F die erste Gruppe der Kette Geschwister, Typ, Stufe, sonst der Median aller geschätzten Atome des ganzen Plans. Gibt es in der
    Gruppe kein geschätztes Atom, gilt 1. H setzt 1, I setzt 0 (das Ticket zählt dann nicht im Gewicht). `ctx` (siehe `cached`) lässt
    viele Aufrufe mit denselben `issues` und `plan`, aber verschiedenen Regeln die Stufen und den Pool des Plans nur einmal berechnen. Mit `subtasks_out` (so rechnet die Auswertung) zählen Sub-Tasks auch im Pool
    des ganzen Plans nicht. `plan_ctx`: ein eigener Zwischenspeicher für Dinge, die nur vom ganzen Plan abhängen (Baumreihenfolge, Tiefen, Pool); ohne ihn gelten sie in `ctx`."""
    if rule not in C.UNEST_RULES:
        raise KeyError(rule)
    pool = [i for i in (atoms if basis is None else basis) if issues[i].points is not None]
    fill = _unestimated_weight(issues, pool, rule, issues if plan is None else plan, ctx, subtasks_out, plan_ctx)
    return np.array([issues[i].points if issues[i].points is not None else fill(i) for i in atoms], dtype=float)


# ---------------------------------------------------------------- Aggregationsebenen

@dataclass(frozen=True)
class Assignment:
    """Zuordnung der Atome zu Gruppen in Koordinatenform: Eintrag k ordnet Atom `atom[k]` der Gruppe `group[k]` mit Anteil `share[k]` zu (hier immer 1: ein Atom liegt in genau einer Gruppe)."""

    labels: tuple[str, ...]
    atom: np.ndarray    # Position in der Atomliste
    group: np.ndarray
    share: np.ndarray


def natural_key(label: str):
    """Sortierschlüssel mit Zahlen als Zahlen (Sprint 2 vor Sprint 10); Gruppen „(ohne …)“ zuletzt."""
    return (label.startswith("("), [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", label)])


def hierarchy_chains(issues, ctx: dict | None = None) -> list[list[int]]:
    """Je Ticket die Kette der Tickets von der obersten Stufe bis zu ihm selbst (Indizes); Zyklen und fehlende Eltern enden an der Stelle, an der der Baum aufhört. `ctx`: siehe `cached`."""
    def build():
        chains: list[list[int]] = [[] for _ in issues]
        for i, _, parent in tree_order(issues, C.ROOT_ALL, ctx):
            chains[i] = (chains[parent] if parent >= 0 else []) + [i]
        return chains
    return cached(ctx, "chains", build)


def summary_level(root: str) -> int:
    """Hierarchiestufe der Zusammenfassung: immer die Tickets direkt unter der Wurzel, also Stufe 2 (Stufe 1 ist die Wurzel selbst); im ganzen Projekt, das keine Wurzel hat, die obersten Tickets (Stufe 1)."""
    return 1 if root == C.ROOT_ALL else 2


def level_labels(issues, atoms, level: int, ctx: dict | None = None) -> list[str]:
    """Gruppe je Atom auf der Hierarchiestufe `level` (1 = oberste Stufe): das Ticket der Kette auf dieser Stufe, bei einem Atom auf genau dieser Stufe es selbst. Ein Atom, das höher
    steht, bekommt „(keine Stufe n)“."""
    chains = hierarchy_chains(issues, ctx)
    out = []
    for i in atoms:
        chain = chains[i]
        if len(chain) >= level:
            t = issues[chain[level - 1]]
            out.append(f"{t.key}: {t.summary}" if t.summary else t.key)
        else:
            out.append(f"(keine Stufe {level})")
    return out


def assign_groups(issues, atoms, level: int = 1, ctx: dict | None = None) -> Assignment:
    """Ordnet jedes Atom der Gruppe seiner Hierarchiestufe `level` zu (siehe `level_labels`)."""
    return assign_labels([[label] for label in level_labels(issues, atoms, level, ctx)])


def ticket_sprints(issues, ctx: dict | None = None) -> list[tuple[str, ...]]:
    """Je Ticket seine Sprints in Jira-Reihenfolge (der letzte ist der aktuelle). Ein Ticket ohne Sprint, etwa eine Sub-Task, übernimmt die Sprints des nächsten übergeordneten Tickets mit Sprint;
    ein Zyklus in den Eltern-Verweisen endet ohne Sprint. `ctx`: siehe `cached`."""
    def build():
        by_key = {t.key: t for t in issues}
        out = []
        for t in issues:
            current, seen = t, set()
            while not current.sprints and current.parent in by_key and current.key not in seen:
                seen.add(current.key)
                current = by_key[current.parent]
            out.append(current.sprints)
        return out
    return cached(ctx, "sprints", build)


def sprint_labels(issues, atoms, ctx: dict | None = None) -> list[str]:
    """Sprint je Atom: der letzte seiner Sprints (siehe `ticket_sprints`), ohne Sprint `C.NO_SPRINT`."""
    sprints = ticket_sprints(issues, ctx)
    return [sprints[i][-1] if sprints[i] else C.NO_SPRINT for i in atoms]


def assign_labels(per_atom: list[list[str]]) -> Assignment:
    """Ordnet jedes Atom den Gruppen seiner Beschriftungen zu (bei mehreren zu gleichen Teilen); die Gruppen stehen in natürlicher Reihenfolge."""
    labels = tuple(sorted({g for gs in per_atom for g in gs}, key=natural_key))
    index = {g: n for n, g in enumerate(labels)}
    a_idx, g_idx, share = [], [], []
    for pos, gs in enumerate(per_atom):
        for g in gs:
            a_idx.append(pos)
            g_idx.append(index[g])
            share.append(1.0 / len(gs))
    return Assignment(labels, np.array(a_idx, dtype=int), np.array(g_idx, dtype=int), np.array(share, dtype=float))


def ratio(numerator: np.ndarray, denominator: np.ndarray) -> np.ndarray:
    """Quotient je Eintrag; NaN, wo der Nenner nicht positiv ist (eine Gruppe ohne Gewicht hat keinen Fortschritt)."""
    out = np.full(len(denominator), np.nan)
    np.divide(numerator, denominator, out=out, where=denominator > 0)
    return out


@dataclass(frozen=True)
class GroupStats:
    labels: tuple[str, ...]
    weight: np.ndarray      # sum w
    credited: np.ndarray    # sum w*c
    done_weight: np.ndarray  # sum w über erledigte Atome
    count: np.ndarray       # Atome (anteilig)
    unestimated: np.ndarray  # Atome ohne Story Points (anteilig)

    @property
    def progress(self) -> np.ndarray:
        """Gewichteter Fortschritt je Gruppe in [0, 1]; NaN, wenn die Gruppe kein Gewicht hat."""
        return ratio(self.credited, self.weight)

    @property
    def progress_done(self) -> np.ndarray:
        return ratio(self.done_weight, self.weight)


def aggregate(assign: Assignment, w: np.ndarray, c: np.ndarray, done: np.ndarray, unest: np.ndarray) -> GroupStats:
    """Summiert Gewicht, Gutschrift und Zähler je Gruppe mit einem Scatter-Add (np.bincount)."""
    n = len(assign.labels)
    a, s = assign.atom, assign.share

    def total(values):
        return np.bincount(assign.group, weights=values[a] * s, minlength=n)
    return GroupStats(assign.labels, total(w), total(w * c), total(w * done), total(np.ones(len(w))), total(unest.astype(float)))


def overall(w: np.ndarray, c: np.ndarray, done: np.ndarray) -> tuple[float, float]:
    """Gesamtfortschritt über alle Atome: (gewichtet nach Status, nur erledigt nach Gewicht); NaN ohne Gewicht."""
    total = np.array([w.sum()])
    p_w, p_d = (float(ratio(np.array([x]), total)[0]) for x in (np.dot(w, c), np.dot(w, done)))
    return p_w, p_d


# ---------------------------------------------------------------- Teilprojektbaum

@dataclass(frozen=True)
class TreeGraph:
    """Knoten des Teilprojektbaums, ein Eintrag je Knoten in Tiefensuche-Reihenfolge (Eltern vor Kindern). `x` ist die Tiefe, `y` die Zeile; Elternknoten stehen mittig
    vor ihren Kindern. `progress` ist NaN, wenn der Knoten nichts Messbares trägt. Ein Sammelknoten „Rest“ (`is_rest`) steht als letztes Kind eines Knotens für dessen leichtere Kinder, die nicht einzeln
    gezeichnet werden."""

    keys: tuple[str, ...]
    titles: tuple[str, ...]
    types: tuple[str, ...]
    statuses: tuple[str, ...]
    x: np.ndarray
    y: np.ndarray
    parent: np.ndarray        # Position des Elternknotens, -1 für die Wurzel
    weight: np.ndarray
    progress: np.ndarray
    is_atom: np.ndarray
    is_leaf: np.ndarray       # ohne gezeichnete Kinder
    hidden: np.ndarray        # Zahl der Tickets darunter, die nicht einzeln gezeichnet sind (im Sammelknoten „Rest“ dieses Knotens oder unter der letzten gezeichneten Ebene)
    n_total: int              # Knoten vor dem Zusammenfassen
    shown_depth: int          # tiefste gezeichnete Ebene
    ignored: np.ndarray | None = None      # zurückgewiesene Knoten: zählen nicht, nichts messbar
    is_rest: np.ndarray | None = None      # Sammelknoten „Rest“


def _layout_rows(keep: list[int], parent: np.ndarray) -> tuple[dict[int, float], dict[int, list[int]]]:
    """Zeile (y) je gezeichnetem Knoten und die gezeichneten Kinder je Knoten: Blätter stehen in Tiefensuche-Reihenfolge untereinander, ein Elternknoten mittig vor seinen Kindern.
    `keep` sind die gezeichneten Knoten in Tiefensuche-Reihenfolge (Eltern vor Kindern)."""
    kept_kids: dict[int, list[int]] = {}
    for p in keep:
        if parent[p] >= 0:
            kept_kids.setdefault(parent[p], []).append(p)
    y: dict[int, float] = {}
    row = 0
    for p in keep:
        if p not in kept_kids:
            y[p] = float(row)
            row += 1
    for p in reversed(keep):
        if p in kept_kids:
            y[p] = (y[kept_kids[p][0]] + y[kept_kids[p][-1]]) / 2
    return y, kept_kids


def heaviest_by_level(parent, weight, limits, floor: int = 0) -> tuple[list[int], dict[int, list[int]]]:
    """Welche Knoten eines Baums gezeichnet werden: die Wurzel (Eintrag 0) und darunter eine Ebene je Grenze in `limits`, jede mit höchstens so vielen Einträgen. Je Ebene kommen zuerst bis zu `floor`
    der schwersten Kinder jedes Knotens an die Reihe (die Knoten der Ebene davor nach ihrem Gewicht, der schwerste zuerst), damit ein riesiger Nachbar kleine Knoten nicht verdrängt; danach wird immer der
    schwerste noch nicht gewählte Knoten gewählt, solange er noch hineinpasst: Hat ein gewählter Knoten Kinder, die nicht alle gewählt sind, braucht er in der Ebene darunter einen Sammelknoten „Rest“, und der zählt ebenfalls
    zur Grenze; ein Knoten, der nicht mehr hineinpasst, bleibt draußen, leichtere können noch folgen. Gibt es weniger Knoten als Plätze, werden alle gezeichnet, auch kleine.
    Rückgabe: die gewählten Knoten in Tiefensuche-Reihenfolge und je gewähltem Knoten die ausgelassenen Kinder (nur nicht leere Einträge)."""
    n = len(parent)
    children: list[list[int]] = [[] for _ in range(n)]
    for p in range(n):
        if parent[p] >= 0:
            children[parent[p]].append(p)
    kept = {0}
    level = [0]
    omitted: dict[int, list[int]] = {}
    for limit in limits:
        open_kids = {p: len(children[p]) for p in level if children[p]}
        total = len(open_kids)                  # je Elternknoten ein Platz für seinen Sammelknoten, bis alle seine Kinder gewählt sind
        chosen: set[int] = set()
        candidates: list[int] = []
        if floor > 0:
            for p in sorted(open_kids, key=lambda q: (-float(weight[q]), q)):
                candidates.extend(sorted(children[p], key=lambda k: (-float(weight[k]), k))[:floor])
        heap = [(-float(weight[c]), c) for p in open_kids for c in children[p]]
        heapq.heapify(heap)
        while heap:
            candidates.append(heapq.heappop(heap)[1])
        for c in candidates:
            p = int(parent[c])
            new_total = total + 1 - (1 if open_kids[p] == 1 else 0)
            if c in chosen or new_total > max(limit, 1):
                continue
            chosen.add(c)
            open_kids[p] -= 1
            total = new_total
        for p in open_kids:
            left = [c for c in children[p] if c not in chosen]
            if left:
                omitted[p] = left
        kept |= chosen
        level = [c for p in level for c in children[p] if c in chosen]
    order, stack = [], [0]
    while stack:
        v = stack.pop()
        order.append(v)
        stack.extend(reversed([c for c in children[v] if c in kept]))
    return order, omitted


def tree_graph(issues, atoms, w: np.ndarray, c: np.ndarray, credit_of: dict[str, float], root: str = C.ROOT_ALL, limits: tuple[int, ...] = C.TREE_LEVEL_LIMITS,
               excluded: frozenset[int] = frozenset(), ctx: dict | None = None, floor: int = C.TREE_MIN_PER_PARENT) -> TreeGraph:
    """Gewicht und Fortschritt je Knoten des Hierarchiebaums. Ein Knoten trägt die Summe seiner Atome (er selbst, falls er eins ist, und alle darunter), der Fortschritt ist
    die gewichtete Gutschrift dieser Summe. Ein Blatt ohne Gewicht zeigt die Gutschrift seines Status oder seinen manuellen Prozentwert; alles andere ohne Gewicht bleibt leer. Ohne `root` steht
    ein Knoten „Projekt“ über allen Wurzeln. Gezeichnet werden nur so viele Ebenen unter der Wurzel, wie `limits` Grenzen hat, je Ebene die schwersten Knoten (siehe `heaviest_by_level`); die ausgelassenen Kinder eines Knotens stehen zusammen
    in einem Sammelknoten „Rest“ mit ihrer Summe aus Gewicht und Gutschrift. Ein Knoten in der letzten Ebene, unter dem noch Tickets liegen, trägt deren Zahl in `hidden`."""
    order = tree_order(issues, root, ctx)
    shift = 0 if root != C.ROOT_ALL else 1
    n = len(order) + shift
    keys = [""] * n
    titles = [""] * n
    types = [""] * n
    statuses = [""] * n
    depth = np.zeros(n, dtype=int)
    parent = np.full(n, -1, dtype=int)
    node_issue = [-1] * n
    if shift:
        keys[0] = "Projekt"
    for p, (i, d, _) in enumerate(order, start=shift):
        node_issue[p] = i
        keys[p], titles[p], types[p], statuses[p] = issues[i].key, issues[i].summary, issues[i].type, issues[i].status
        depth[p] = d + shift
    pos_of_issue = {i: p for p, i in enumerate(node_issue) if i >= 0}
    for p, (_, _, par) in enumerate(order, start=shift):
        parent[p] = pos_of_issue[par] if par >= 0 else (0 if shift else -1)
    wsum = np.zeros(n)
    csum = np.zeros(n)
    is_atom = np.zeros(n, dtype=bool)
    for k, i in enumerate(atoms):
        p = pos_of_issue.get(i)
        if p is not None:
            wsum[p] += w[k]
            csum[p] += w[k] * c[k]
            is_atom[p] = True
    size = np.ones(n, dtype=int)
    for p in range(n - 1, 0, -1):          # Kinder stehen nach ihren Eltern (jeder Knoten außer der ersten hat einen): von hinten summieren
        wsum[parent[p]] += wsum[p]
        csum[parent[p]] += csum[p]
        size[parent[p]] += size[p]
    kept, omitted = heaviest_by_level(parent, wsum, limits, floor)
    # Einträge in Tiefensuche-Reihenfolge: ein gewählter Knoten, danach seine gewählten Kinder, zuletzt sein Sammelknoten
    entries: list[tuple[str, int]] = []
    stack: list[tuple[str, int]] = [("n", kept[0])]
    kids_of: dict[int, list[int]] = {}
    for v in kept:
        if parent[v] >= 0:
            kids_of.setdefault(int(parent[v]), []).append(v)
    while stack:
        kind, v = stack.pop()
        entries.append((kind, v))
        if kind == "n":
            if v in omitted:
                stack.append(("r", v))
            stack.extend(("n", child) for child in reversed(kids_of.get(v, [])))
    slot = {entry: s for s, entry in enumerate(entries)}
    m = len(entries)
    parent_slot = np.full(m, -1, dtype=int)
    for s, (kind, v) in enumerate(entries):
        if kind == "r":
            parent_slot[s] = slot[("n", v)]
        elif parent[v] >= 0:
            parent_slot[s] = slot[("n", int(parent[v]))]
    y, _ = _layout_rows(list(range(m)), parent_slot)
    has_drawn_kids = set(int(x) for x in parent_slot if x >= 0)
    out_keys, out_titles, out_types, out_statuses, out_x, out_w, out_progress, out_atom, out_hidden, out_ignored, out_rest = [], [], [], [], [], [], [], [], [], [], []
    for kind, v in entries:
        if kind == "r":
            rest_size = sum(int(size[ch]) for ch in omitted[v])
            weight_sum, credit_sum = sum(float(wsum[ch]) for ch in omitted[v]), sum(float(csum[ch]) for ch in omitted[v])
            out_keys.append("Rest")
            out_titles.append(f"{rest_size} Tickets zusammengefasst")
            out_types.append("")
            out_statuses.append("")
            out_x.append(int(depth[v]) + 1)
            out_w.append(weight_sum)
            out_progress.append(credit_sum / weight_sum if weight_sum > 0 else float("nan"))
            out_atom.append(False)
            out_hidden.append(0)
            out_ignored.append(False)
            out_rest.append(True)
            continue
        out_keys.append(keys[v])
        out_titles.append(titles[v])
        out_types.append(types[v])
        out_statuses.append(statuses[v])
        out_x.append(int(depth[v]))
        out_w.append(float(wsum[v]))
        if node_issue[v] in excluded:
            out_progress.append(float("nan"))
        elif wsum[v] > 0:
            out_progress.append(float(csum[v] / wsum[v]))
        elif size[v] == 1 and node_issue[v] >= 0 and not issues[node_issue[v]].is_epic:
            manual = issues[node_issue[v]].manual_pct
            out_progress.append(float(credit_of.get(issues[node_issue[v]].status, np.nan)) if manual is None else manual / 100)
        else:
            out_progress.append(float("nan"))
        out_atom.append(bool(is_atom[v]))
        out_hidden.append(sum(int(size[ch]) for ch in omitted.get(v, [])) or (int(size[v]) - 1 if depth[v] - depth[0] >= len(limits) else 0))
        out_ignored.append(node_issue[v] in excluded)
        out_rest.append(False)
    return TreeGraph(
        tuple(out_keys), tuple(out_titles), tuple(out_types), tuple(out_statuses), np.array(out_x, dtype=int), np.array([y[s] for s in range(m)]), parent_slot, np.array(out_w), np.array(out_progress),
        np.array(out_atom, dtype=bool), np.array([s not in has_drawn_kids for s in range(m)]), np.array(out_hidden, dtype=int), n, max(out_x), np.array(out_ignored, dtype=bool), np.array(out_rest, dtype=bool))
