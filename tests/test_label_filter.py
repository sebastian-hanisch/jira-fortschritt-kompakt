"""Stichwort-Filter: nur Epics und Tickets eine Ebene darüber mit dem Stichwort (samt allem darunter) zählen, zusammen mit dem Teilprojekt als Und-Bedingung.

Beispiel (alle Zahlen von Hand gerechnet):

    A1 Aufgabe [X]  |  E1 Epic       |  S1 3 SP Done,  S2 5 SP To Do
                    |  E2 Epic       |  S3 2 SP Done
    A2 Aufgabe      |  E3 Epic [X]   |  S4 4 SP To Do
                    |  E4 Epic       |  S5 8 SP Done,  S7 1 SP Done [X, nurStory]
    E5 Epic [Y]     |  S6 1 SP Done
    B1 Task [X]  (ohne Eltern, kein Epic darunter)
"""

import random

import pytest

import jira_constants as C
import jira_core as A
import jira_plan as J
from conftest import plan_csv
from jira_core import Issue
from jira_evaluation import Settings, analyse, check_consistency
from test_app import _ok, _open

TIMEOUT = 300


def make_labelled() -> tuple[Issue, ...]:
    return (
        Issue(key="A1", type="Aufgabe", status="In Arbeit", labels=("X",)),
        Issue(key="E1", type="Epic", status="In Arbeit", parent="A1"),
        Issue(key="E2", type="Epic", status="In Arbeit", parent="A1"),
        Issue(key="A2", type="Aufgabe", status="In Arbeit", points=13.0),
        Issue(key="E3", type="Epic", status="In Arbeit", parent="A2", labels=("X",)),
        Issue(key="E4", type="Epic", status="In Arbeit", parent="A2"),
        Issue(key="E5", type="Epic", status="In Arbeit", labels=("Y",)),
        Issue(key="S1", status="Done", points=3.0, parent="E1"),
        Issue(key="S2", status="To Do", points=5.0, parent="E1"),
        Issue(key="S3", status="Done", points=2.0, parent="E2"),
        Issue(key="S4", status="To Do", points=4.0, parent="E3"),
        Issue(key="S5", status="Done", points=8.0, parent="E4"),
        Issue(key="S6", status="Done", points=1.0, parent="E5"),
        Issue(key="S7", status="Done", points=1.0, parent="E4", labels=("X", "nurStory")),
        Issue(key="B1", type="Task", status="Done", points=7.0, labels=("X", "nurTask")),
    )


def _run(label, root=C.ROOT_ALL):
    plan = make_labelled()
    issues = A.scope_issues(A.filter_by_label(plan, label), root)
    a = analyse(issues, Settings(root=root), plan)
    assert check_consistency(a) == []
    return issues, a


def test_only_epics_and_the_level_above_carry_the_filter():
    plan = make_labelled()
    assert [plan[i].key for i in A.label_carriers(plan)] == ["A1", "E1", "E2", "A2", "E3", "E4", "E5"]
    assert A.label_choices(plan) == ["X", "Y"]          # „nurStory“ und „nurTask“ stehen an keinem Epic und an keinem Ticket darüber


def test_the_filter_keeps_the_hits_with_everything_below_and_the_way_to_them():
    issues, a = _run("X")
    assert [t.key for t in issues] == ["A1", "E1", "E2", "A2", "E3", "S1", "S2", "S3", "S4"]
    assert [t.key for t in issues if t.context_only] == ["A2"]
    assert sorted(issues[i].key for i in a.atoms) == ["S1", "S2", "S3", "S4"]
    assert a.weight == 14.0 and a.progress == pytest.approx(5 / 14)          # S1 und S3 fertig: 5 von 14
    other, b = _run("Y")
    assert [t.key for t in other] == ["E5", "S6"] and b.progress == 1.0


def test_no_label_changes_nothing():
    plan = make_labelled()
    assert A.filter_by_label(plan) == plan


@pytest.mark.parametrize(("root", "atoms", "progress"), [
    ("A1", ["S1", "S2", "S3"], 5 / 10),
    ("E1", ["S1", "S2"], 3 / 8),          # das Teilprojekt liegt unter einem Treffer
    ("A2", ["S4"], 0.0),                  # nur das Epic mit Stichwort, E4 fällt weg
    ("E3", ["S4"], 0.0),
])
def test_subproject_and_label_apply_together(root, atoms, progress):
    issues, a = _run("X", root)
    assert sorted(issues[i].key for i in a.atoms) == atoms and a.progress == pytest.approx(progress)


def test_a_ticket_that_is_only_the_way_never_counts_itself():
    """Ist das einzige Epic mit Stichwort abgelehnt, bleibt unter A2 nichts: A2 (13 SP) darf nicht als Blatt einspringen."""
    plan = tuple(Issue(key=t.key, type=t.type, status="Rejected", points=t.points, parent=t.parent, labels=t.labels) if t.key == "E3" else t for t in make_labelled())
    issues = A.scope_issues(A.filter_by_label(plan, "X"), "A2")
    a = analyse(issues, Settings(root="A2"), plan)
    assert a.n_atoms == 0 and a.weight == 0.0 and [issues[i].key for i in a.rejected_atoms] == ["S4"]


def test_a_cycle_in_the_parents_ends():
    plan = (Issue(key="E1", type="Epic", parent="E2", labels=("X",)), Issue(key="E2", type="Epic", parent="E1"), Issue(key="S", parent="E1", points=1.0))
    assert {t.key for t in A.filter_by_label(plan, "X")} == {"E1", "E2", "S"}


def _by_definition(plan, label, root):
    """Orakel: ein Blatt zählt genau dann, wenn auf seinem Weg nach oben (es selbst eingeschlossen) ein Epic oder ein Ticket der Ebene darüber mit dem Stichwort liegt UND die Wurzel liegt."""
    by_key = {t.key: t for t in plan}
    with_children = {t.parent for t in plan}

    def way_up(t):
        way = [t]
        while way[-1].parent:
            way.append(by_key[way[-1].parent])
        return way

    above_types = {"Aufgabe"} | {by_key[t.parent].type for t in plan if t.type == "Epic" and t.parent}

    def on_level(w):
        if w.type == "Epic" or any(k.parent == w.key and k.type == "Epic" for k in plan):
            return True
        epic_above = any(a.type == "Epic" for a in way_up(w)[1:])
        epic_below = any(e.type == "Epic" and w in way_up(e)[1:] for e in plan)
        return w.type in above_types and not epic_above and not epic_below
    out = set()
    for t in plan:
        if t.key in with_children or t.type in ("Epic", "Thema"):
            continue
        way = way_up(t)
        tagged = any(label in w.labels and on_level(w) for w in way)
        if tagged and (root == C.ROOT_ALL or any(w.key == root for w in way)):
            out.add(t.key)
    return out


def _random_plan(seed):
    rng = random.Random(seed)
    plan, n = [], 0

    def add(kind, parent):
        nonlocal n
        n += 1
        plan.append(Issue(key=f"P-{n}", type=kind, parent=parent, status=rng.choice(("Done", "To Do")), points=float(rng.randint(1, 8)),
                          labels=tuple(name for name in ("X", "Y") if rng.random() < 0.25)))
        return f"P-{n}"
    for _ in range(3):
        theme = add("Thema", "") if rng.random() < 0.5 else ""
        for _ in range(rng.randint(1, 3)):
            task = add("Aufgabe", theme) if rng.random() < 0.7 else theme
            for _ in range(rng.randint(0, 3)):
                epic = add("Epic", task)
                for _ in range(rng.randint(0, 4)):
                    add(rng.choice(("Story", "Story", "Aufgabe")), epic)
            if task != theme and rng.random() < 0.3:
                add("Story", task)
    return tuple(plan)


def test_random_plans_match_the_definition():
    checked = 0
    for seed in range(150):
        plan = _random_plan(seed)
        for label in ("X", "Y"):
            filtered = A.filter_by_label(plan, label)
            keys = {t.key for t in filtered}
            for root in (C.ROOT_ALL, *(k for k, _ in A.root_choices(plan))):
                issues = A.scope_issues(filtered, root) if root == C.ROOT_ALL or root in keys else ()
                got = {issues[i].key for i in A.select_atoms(issues)}
                assert got == _by_definition(plan, label, root), (seed, label, root)
                checked += bool(got)
    assert checked > 200          # die Zufallspläne treffen oft genug etwas


# ---------------------------------------------------------------- Aufgaben ohne Epic

def make_without_epics() -> tuple[Issue, ...]:
    return (
        Issue(key="A1", type="Aufgabe", status="In Arbeit"),
        Issue(key="E1", type="Epic", status="In Arbeit", parent="A1"),
        Issue(key="S1", status="Done", points=3.0, parent="E1"),
        Issue(key="U1", type="Aufgabe", status="Done", points=2.0, parent="E1", labels=("unten",)),          # heißt „Aufgabe“, hängt aber unter einem Epic
        Issue(key="A3", type="Aufgabe", status="To Do", points=5.0, labels=("X",)),                          # ganz ohne Kinder: zählt selbst
        Issue(key="A4", type="Aufgabe", status="In Arbeit", points=40.0, labels=("X",)),                     # Story direkt darunter, kein Epic: die Story zählt
        Issue(key="S8", status="Done", points=2.0, parent="A4"),
        Issue(key="B1", type="Task", status="Done", points=7.0, labels=("X",)),                              # anderer Typ ohne Epic: zählt nicht
    )


def test_a_task_level_ticket_without_epics_counts_with_its_label():
    plan = make_without_epics()
    assert A.label_choices(plan) == ["X"]
    issues = A.filter_by_label(plan, "X")
    a = analyse(issues, Settings(), plan)
    assert [t.key for t in issues] == ["A3", "A4", "S8"] and sorted(issues[i].key for i in a.atoms) == ["A3", "S8"]
    assert a.weight == 7.0 and a.progress == pytest.approx(2 / 7)


def test_a_file_without_any_epic_still_knows_the_task_level():
    plan = (Issue(key="A1", type="Aufgabe", status="Done", points=1.0, labels=("X",)), Issue(key="A2", type="Aufgabe", status="To Do", points=1.0))
    assert [t.key for t in A.filter_by_label(plan, "X")] == ["A1"]


def test_a_ticket_two_levels_above_the_epics_does_not_carry_the_filter():
    plan = (Issue(key="T", type="Aufgabe", labels=("X",)), Issue(key="A", type="Aufgabe", parent="T"), Issue(key="E", type="Epic", parent="A"), Issue(key="S", parent="E", points=1.0))
    assert A.label_choices(plan) == [] and A.filter_by_label(plan, "X") == ()


def test_the_app_counts_a_labelled_task_without_epics():
    at = _open(plan_csv(make_without_epics()))
    _pick(at, "label", "X")
    assert at.metric[0].value == "28.6 %" and at.metric[2].label == "Offenes Gewicht (SP, gesamt 7.00)"


# ---------------------------------------------------------------- Einlesen

def test_labels_are_read_from_one_cell_and_from_repeated_columns():
    plans_export = J.read_plan("Vorgangsschlüssel;Vorgangsstatus;Stichwörter\nA-1;Done;ux, quick-win\nA-2;Done;\n".encode())[0]
    assert [i.labels for i in plans_export] == [("ux", "quick-win"), ()]
    jql_export = J.read_plan("Vorgangsschlüssel,Status,Stichwörter,Stichwörter,Stichwörter\nA-1,Done,ux,quick-win,ux\n".encode())[0]
    assert jql_export[0].labels == ("ux", "quick-win")
    english = J.read_plan(b"Issue key,Status,Labels,Labels\nA-1,Done,,backend\n")[0]
    assert english[0].labels == ("backend",)


def test_the_labels_survive_the_roundtrip_through_the_export():
    assert J.read_plan(plan_csv(make_labelled()))[0] == make_labelled()


# ---------------------------------------------------------------- App

def _pick(at, key, value):
    at.sidebar.selectbox(key=key).set_value(value).run(timeout=TIMEOUT)
    _ok(at, key, value)
    return at


def test_the_dropdown_filters_the_numbers_and_combines_with_the_subproject():
    at = _open(plan_csv(make_labelled()))
    _ok(at)
    box = at.sidebar.selectbox(key="label")
    assert box.options == ["(alle)", "X", "Y"] and box.value == ""
    whole = at.metric[0].value
    _pick(at, "label", "X")
    assert at.metric[0].value == "35.7 %" and at.metric[2].label == "Offenes Gewicht (SP, gesamt 14.00)"
    assert any("Stichwort **X**" in i.value and "9 von 15 Tickets" in i.value for i in at.info)
    _pick(at, "root", "A1")
    assert at.metric[0].value == "50.0 %" and at.sidebar.selectbox(key="label").value == "X"
    assert any("**A1**" in i.value and "Stichwort **X**" in i.value for i in at.info)
    _pick(at, "label", "")
    assert at.sidebar.selectbox(key="root").value == "A1" and at.metric[0].value == "50.0 %"
    _pick(at, "root", "")
    assert at.metric[0].value == whole


def test_the_subproject_list_only_offers_roots_that_the_label_reaches():
    at = _open(plan_csv(make_labelled()))
    _pick(at, "label", "Y")
    assert [o.lstrip("↳ ") for o in at.sidebar.selectbox(key="root").options] == ["(ganzer Plan)", "E5"]


def test_a_combination_without_tickets_says_so_and_keeps_both_selections():
    at = _open(plan_csv(make_labelled()))
    _pick(at, "root", "E4")
    _pick(at, "label", "Y")
    assert not at.metric and any("treffen zusammen kein Ticket" in w.value for w in at.warning)
    assert at.sidebar.selectbox(key="root").value == "E4" and at.sidebar.selectbox(key="label").value == "Y"
    _pick(at, "label", "")
    assert at.metric[0].value == "100.0 %"          # S5 und S7 sind fertig


def test_a_label_on_an_epic_without_tickets_shows_no_number_but_no_error():
    plan = (Issue(key="E1", type="Epic", labels=("leer",)), Issue(key="S1", points=1.0, status="Done"))
    at = _open(plan_csv(plan))
    _pick(at, "label", "leer")
    assert at.metric[0].value == "–" and any("keine zählenden Tickets" in w.value for w in at.warning)


def test_without_labels_the_dropdown_is_disabled():
    at = _open("Vorgangsschlüssel;Vorgangsstatus\nA-1;Done\n".encode())
    _ok(at)
    assert at.sidebar.selectbox(key="label").disabled and any("Stichwörter" in c.value for c in at.sidebar.caption)


def test_deleting_the_data_forgets_the_label():
    at = _open(plan_csv(make_labelled()))
    _pick(at, "label", "X")
    at.button(key="clear_loaded").click().run(timeout=TIMEOUT)
    _ok(at)
    assert "label" not in at.session_state or at.session_state["label"] == ""
