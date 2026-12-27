"""Teacher dashboard: what a class finds hard in a course, and what helps.

Only anonymous, aggregated figures, and only from students who chose to share
(profile["share_with_teachers"]). A figure that rests on fewer than K_MIN
students is not shown, so no single student can be picked out.

  course_report()     one course: concept status across the class, where the class
                      struggles (with common confusions and the formats that worked
                      better), readiness on prerequisites, how and when students
                      study, and the weekly trend.
  curriculum_gaps()   no student data needed: concepts a course expects that no
                      earlier course on the track teaches (from the catalogue graph).
  generate_demo_class() a fictional class of 80 students for demos, written with the
                      same code real students use, kept apart in data/demo_class/.
"""
from __future__ import annotations

import math
import random
import shutil
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path

from . import catalog, courses, mastery, profile as prof, storage

K_MIN = 5
MIN_FORMAT_N = 8  # answers needed in a format before suggesting it
DEMO_CLASS_DIR = storage.ROOT / "data" / "demo_class"
STATUSES = ["mastered", "solid", "weak", "untested"]
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


# ----------------------------------------------------------------- loading ---

def load_class(source: str = "demo") -> list[dict]:
    """Students who share their progress. source: 'demo' (the fictional class) or 'local'."""
    folder = DEMO_CLASS_DIR if source == "demo" else storage.DATA_DIR
    if source == "demo" and not folder.exists():
        generate_demo_class()
    out = []
    if not folder.exists():
        return out
    for d in sorted(folder.iterdir()):
        profile = storage.read_json(d / "profile.json", None)
        if not profile or not profile.get("share_with_teachers"):
            continue
        out.append({"profile": profile,
                    "progress": storage.read_json(d / "progress.json", {"courses": [], "topics": {}}),
                    "events": storage.read_jsonl(d / "sessions.jsonl")})
    return out


def courses_with_students(students: list[dict]) -> list[str]:
    counts = Counter(c for s in students for c in s["progress"]["courses"])
    return [c for c, _ in counts.most_common()]


# ------------------------------------------------------------------ report ---

def _accuracy(oks: list[bool]) -> float | None:
    return round(sum(oks) / len(oks), 2) if oks else None


def course_report(students: list[dict], course: str, k: int = K_MIN) -> dict:
    """Aggregated picture of one course. Returns {'suppressed': True, ...} below k students."""
    group = [s for s in students if course in s["progress"]["courses"]]
    if len(group) < k:
        return {"course": course, "n": len(group), "suppressed": True, "k": k}
    pack = courses.load_course(course)
    tags = courses.concept_tags()
    topics = [(t["id"], t.get("role", "TEACHES"), t["title"]) for t in pack["topics"]]
    keys = {courses.qualified(course, tid) for tid, _, _ in topics}

    concept_rows = []
    for tid, role, title in topics:
        key = courses.qualified(course, tid)
        cid = catalog.concept_of(key)
        counts, ps = Counter(), []
        for s in group:
            if cid:
                st = mastery.concept_state(s["progress"], s["profile"], cid, tags)
                status, p = st["status"], st["p_known"]
            else:
                state = s["progress"]["topics"].get(key, {})
                p = state.get("p_known", 0.1)
                status = "untested" if not state.get("attempts") else \
                    "mastered" if state.get("mastered_on") else "solid" if p >= mastery.PREREQ_OK else "weak"
            counts[status] += 1
            ps.append(p)
        checks = [e for s in group for e in s["events"] if e.get("type") == "check" and e.get("topic") == key]
        by_mod = defaultdict(list)
        for e in checks:
            by_mod[e.get("modality") or "unknown"].append(bool(e.get("correct")))
        students_confused = defaultdict(set)
        for i, s in enumerate(group):
            for e in s["events"]:
                if e.get("type") == "signal" and e.get("kind") == "confusion" and e.get("topic") == key \
                        and e.get("weight", 1) > 0:
                    students_confused[e.get("evidence") or e.get("value") or "unclear"].add(i)
        tested = len(group) - counts["untested"]
        concept_rows.append({
            "topic": key, "concept": cid, "label": title, "role": role,
            **{st: counts[st] for st in STATUSES},
            "share_weak": round(counts["weak"] / tested, 2) if tested else None,
            "tested": tested, "avg_mastery": round(sum(ps) / len(ps), 2),
            "checks": len(checks), "accuracy": _accuracy([bool(e.get("correct")) for e in checks]),
            "accuracy_by_format": {m: {"accuracy": _accuracy(v), "n": len(v)} for m, v in by_mod.items()},
            "confusions": sorted(((lbl, len(ids)) for lbl, ids in students_confused.items() if len(ids) >= 2),
                                 key=lambda x: -x[1])[:3],
        })

    # where the class struggles: enough students tested, high share weak
    struggles = sorted([r for r in concept_rows if r["tested"] >= k and r["share_weak"]],
                       key=lambda r: (-r["share_weak"], -r["weak"]))[:5]
    for r in struggles:
        r["suggestion"] = _suggestion(r, k)

    # prerequisite readiness: concepts the course expects you to know
    readiness = [{"label": r["label"], "not_ready": r["weak"] + r["untested"],
                  "share_not_ready": round((r["weak"] + r["untested"]) / len(group), 2)}
                 for r in concept_rows if r["role"] == "REQUIRES"]

    # how and when the class studies this course
    course_checks = [(s_i, e) for s_i, s in enumerate(group) for e in s["events"]
                     if e.get("type") == "check" and e.get("topic") in keys]
    fmt = defaultdict(list)
    heat = Counter()
    weekly = defaultdict(list)
    for _, e in course_checks:
        fmt[e.get("modality") or "unknown"].append(bool(e.get("correct")))
        try:
            ts = datetime.fromisoformat(e["ts"])
        except (KeyError, ValueError):
            continue
        heat[(WEEKDAYS[ts.weekday()], ts.hour)] += 1
        monday = (ts.date() - timedelta(days=ts.weekday())).isoformat()
        weekly[monday].append(bool(e.get("correct")))
    learned = defaultdict(list)
    for s in group:
        w = (s["profile"].get("learned", {}).get("formats", {}).get("learned")
             or s["profile"]["stated"]["modalities"])
        for m, v in w.items():
            learned[m].append(v)
    return {
        "course": course, "title": pack["title"], "n": len(group), "suppressed": False, "k": k,
        "checks": len(course_checks),
        "accuracy": _accuracy([bool(e.get("correct")) for _, e in course_checks]),
        "concepts": concept_rows, "struggles": struggles, "readiness": readiness,
        "format_accuracy": {m: {"accuracy": _accuracy(v), "n": len(v)} for m, v in fmt.items() if len(v) >= k},
        "format_preference": {m: round(sum(v) / len(v), 2) for m, v in learned.items()},
        "activity": [{"weekday": d, "hour": h, "checks": n} for (d, h), n in heat.items()],
        "weekly": [{"week": wk, "checks": len(v), "accuracy": _accuracy(v)} for wk, v in sorted(weekly.items())],
    }


def _z(p1: float, n1: int, p2: float, n2: int) -> float:
    """Two-proportion z statistic: is the difference more than chance? (2.58 ~ p < 0.01)"""
    pooled = (p1 * n1 + p2 * n2) / (n1 + n2)
    se = math.sqrt(pooled * (1 - pooled) * (1 / n1 + 1 / n2))
    return (p1 - p2) / se if se else 0.0


def _suggestion(row: dict, k: int) -> str:
    parts = [f"{row['weak']} of {row['tested']} students who were checked are weak on it"]
    if row["confusions"]:
        lbl, n = row["confusions"][0]
        parts.append(f"most common confusion: '{lbl}' ({n} students)")
    # compare the best format with all the others pooled; needs enough answers on both sides
    fmts = {m: v for m, v in row["accuracy_by_format"].items() if v["n"] >= MIN_FORMAT_N and v["accuracy"] is not None}
    if len(fmts) >= 2:
        best = max(fmts, key=lambda m: fmts[m]["accuracy"])
        others = [(v["accuracy"], v["n"]) for m, v in row["accuracy_by_format"].items()
                  if m != best and v["accuracy"] is not None]
        n_other = sum(n for _, n in others)
        rest = sum(a * n for a, n in others) / n_other if n_other else None
        if rest is not None and n_other >= MIN_FORMAT_N and fmts[best]["accuracy"] - rest >= 0.2 \
                and _z(fmts[best]["accuracy"], fmts[best]["n"], rest, n_other) >= 2.58:  # p < .01: best of several formats
            parts.append(f"after a {best} explanation {fmts[best]['accuracy']:.0%} answered right, vs "
                         f"{rest:.0%} after other formats: try a {best} approach in class")
    return "; ".join(parts) + "."


# -------------------------------------------------------- curriculum gaps ---

def curriculum_gaps(track: str = "") -> list[dict]:
    """Concepts a course expects as prior knowledge that no earlier course on the track teaches.

    'Earlier' = bachelor/other-programme prerequisite courses and core courses of an
    earlier semester. A broader concept also counts as taught if one of its narrower
    concepts is taught (e.g. 'statistics' via 'hypothesis testing').
    """
    order = {s: i for i, s in enumerate(catalog.STAGE_ORDER)}
    on_track = [c for c in catalog.catalog_courses().values() if catalog.in_track(c, track)]
    narrower = defaultdict(set)
    for cid, c in catalog.concepts().items():
        for b in c.get("broader", []):
            narrower[b].add(cid)
    gaps = []
    for c in on_track:
        if c["stage"] in (0, 9):
            continue
        earlier = [e for e in on_track if order.get(e["stage"], 99) < order.get(c["stage"], 99)
                   and (e["stage"] in (0, 9) or e.get("track"))]
        taught = {l["concept"] for e in earlier for l in catalog.course_links(e["code"])
                  if l["role"] in ("TEACHES", "APPLIES")}
        for l in catalog.course_links(c["code"]):
            if l["role"] != "REQUIRES":
                continue
            cid = l["concept"]
            if cid in taught or narrower[cid] & taught:
                continue
            gaps.append({"course": c["code"], "title": c["title"], "stage": catalog.stage_label(c["stage"]),
                         "concept": cid, "label": catalog.concepts()[cid]["label"],
                         "evidence": min(l["evidence"], key=len) if l["evidence"] else ""})
    return sorted(gaps, key=lambda g: (order.get(catalog.catalog_courses()[g["course"]]["stage"], 99), g["course"]))


# ---------------------------------------------------------- demo class ---

# How hard each concept is for the fictional class, and which format helps it.
EASE = {"hypothesis_testing": -0.9, "time_series": -1.0, "volatility_models": -0.7, "derivatives": -0.8,
        "heteroskedasticity": -0.1, "asset_pricing": -0.3, "game_theory": 0.0, "linear_regression": 1.2,
        "portfolio_theory": 0.9, "corporate_finance": 0.8, "estimation": 0.6}
HELPS = {"hypothesis_testing": ("visual", 1.6), "time_series": ("visual", 1.4),
         "derivatives": ("practice", 1.4), "volatility_models": ("practice", 1.2)}
MISCONCEPTIONS = {
    "hypothesis_testing": ["p-value read as P(H0 is true)", "p-value vs significance level",
                           "fail to reject read as accept H0"],
    "time_series": ["why stationarity matters", "ACF vs PACF", "spurious regression"],
    "derivatives": ["put-call parity", "payoff vs profit", "why delta changes"],
    "volatility_models": ["what GARCH parameters mean"],
    "heteroskedasticity": ["robust SEs change the coefficients (they don't)"],
}


def _sigmoid(x: float) -> float:
    return 1 / (1 + math.exp(-x))


def generate_demo_class(n: int = 80, force: bool = False, seed: int = 11) -> Path:
    """Write a fictional class to data/demo_class/ (never mixed with real students)."""
    if DEMO_CLASS_DIR.exists():
        if not force:
            return DEMO_CLASS_DIR
        shutil.rmtree(DEMO_CLASS_DIR)
    from . import signals
    rnd = random.Random(seed)
    today = date.today()
    start = prof.start_terms(today)[0]
    signup_day = date(int(start[:4]), 10, 1) if today.month >= 9 or today.month <= 1 else today
    with storage.use_data_dir(DEMO_CLASS_DIR):
        for i in range(1, n + 1):
            track = "applied" if rnd.random() < 0.6 else "advanced"
            sid = prof.sign_up(f"Demo Student {i:02d}", "MSc in Economics and Finance", start, track,
                               today=signup_day)
            p = prof.load_profile(sid)
            answers = {q["id"]: rnd.choice(list(q["options"])) for q in prof.QUESTIONS}
            p["stated"]["answers"], p["stated"]["modalities"] = answers, prof.score_answers(answers)
            p["stated"]["foundations"] = {f: rnd.randint(1, 5) for f in prof.FOUNDATIONS}
            p["share_with_teachers"], p["demo"] = True, True
            prof.save_profile(p)
            ability = rnd.gauss(0.4, 0.8)
            favourite = max(p["stated"]["modalities"], key=p["stated"]["modalities"].get)
            events = []
            for code in mastery.load(sid)["courses"]:
                for cid in dict.fromkeys(l["concept"] for l in catalog.course_links(code)):
                    if rnd.random() < 0.3:
                        continue  # not checked yet
                    for j in range(rnd.randint(2, 7)):
                        mod = favourite if rnd.random() < 0.5 else rnd.choice(list(prof.MODALITIES))
                        bonus = HELPS[cid][1] if cid in HELPS and HELPS[cid][0] == mod else 0.0
                        ok = rnd.random() < _sigmoid(ability + EASE.get(cid, 0.4) + bonus + 0.25 * j)
                        day = today - timedelta(days=rnd.randint(1, 56))
                        hour = rnd.choices([10, 11, 14, 15, 16, 19, 20, 21, 22],
                                           weights=[3, 3, 4, 5, 4, 5, 6, 6, 3])[0]
                        ts = datetime.combine(day, time(hour, rnd.randrange(60))).astimezone()
                        events.append((ts, code, cid, ok, mod))
            events.sort()
            for ts, code, cid, ok, mod in events:
                key = catalog.concept_key(cid)
                mastery.record_check(sid, p, key, ok, today=ts.date())
                prof.log_event(sid, ts=ts.isoformat(timespec="seconds"), type="check", course=code, topic=key,
                               correct=ok, modality=mod, question="demo check")
                if not ok and cid in MISCONCEPTIONS and rnd.random() < 0.5:
                    label = rnd.choice(MISCONCEPTIONS[cid])
                    signals.record(sid, "confusion", label, "buddy", topic=key, course=code, evidence=label,
                                   ts=ts.isoformat(timespec="seconds"))
            prof.refresh_observed(sid)
    return DEMO_CLASS_DIR


def report_rows(report: dict) -> list[dict]:
    """Flat table of the concept figures, for CSV export."""
    return [{"concept": r["label"], "role": r["role"], **{s: r[s] for s in STATUSES},
             "share_weak_of_tested": r["share_weak"], "avg_mastery": r["avg_mastery"],
             "checks": r["checks"], "accuracy": r["accuracy"]} for r in report.get("concepts", [])]
