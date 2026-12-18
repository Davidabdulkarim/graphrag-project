"""Synthetic, offline WP6.7 measurements. Run from a development checkout."""

import argparse
import gc
import json
import math
import platform
import subprocess
import sys
import tracemalloc
from dataclasses import replace
from functools import partial
from importlib.metadata import version
from pathlib import Path
from random import Random
from statistics import median
from time import perf_counter_ns

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

import test_audit as audit
import test_authorization as auth
import test_enterprise_conversation as chat
import test_governed_ingestion as ingest
from graphrag import graph_retriever as graph

SIZES = (50, 500, 5000)
READS = {
    "resolve_entity": ("Employee", "Alice"), "suggest_entities": ("Employee", "Ad"),
    "get_employee_projects": ("Alice",), "get_employee_skills": ("Alice",),
    "get_employee_technologies": ("Alice",), "get_management_chain": ("Alice",),
    "get_direct_reports": ("Alice",), "get_employee_organization": ("Alice",),
    "get_department_organization": ("Engineering",), "get_project_staffing": ("Atlas",),
    "get_project_dependencies": ("Atlas",), "get_project_context": ("Atlas",),
    "get_recorded_skill_coverage": ("Atlas",),
}


def _require_idle_tracer():
    if tracemalloc.is_tracing():
        raise RuntimeError("Run resource benchmarks in a separate process with tracemalloc disabled.")


def measure(prepare, samples):
    """Prepare a fresh operation outside each timed interval and trace separately."""
    _require_idle_tracer()
    times = []
    for i in range(5 + samples):
        work = prepare()
        # Isolate cyclic collection of previous Mock graphs from this sample.
        enabled = gc.isenabled()
        gc.disable()
        try:
            start = perf_counter_ns()
            result = work()
            elapsed = perf_counter_ns() - start
        finally:
            if enabled:
                gc.enable()
        if i >= 5:
            times.append(elapsed)
        del result, work
    gc.collect()
    work = prepare()
    # A fixture may have started its own process-wide trace during preparation.
    _require_idle_tracer()
    tracemalloc.start()
    try:
        result = work()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    stats = dict(samples=samples, median_ns=median(times), max_ns=max(times), peak_bytes=peak)
    if samples >= 30:
        stats["p95_ns"] = sorted(times)[math.ceil(.95 * samples) - 1]
    return stats


def authority(size):
    context, facts = auth.setup_authority()
    facts = replace(facts, current_projects=frozenset(str(i) for i in range(size)) | {"Atlas"})
    return lambda: auth.decide((context, facts), auth.Op.SKILLS, "Alice")


def prepare_read(name, size, counts=None, *, stream_members=False):
    rows = auth.data()
    ids = [f"X{i:05}" for i in range(size)]
    reports = name == "get_direct_reports"
    coverage = name == "get_recorded_skill_coverage"
    if reports:
        context, facts = auth.setup_authority("Clara", (auth.E, auth.D), auth.PERSONNEL)
        rows[graph._DIRECT_REPORTS] = [auth._related(auth._employee(k)) for k in ids]
        facts = replace(facts, supervised=facts.supervised | {("Engineering", k) for k in ids})
    elif coverage:
        context, facts = auth.setup_authority(roles=(auth.E, auth.P), purpose=auth.DELIVERY)
        rows[graph._SKILL_CANDIDATES] = [auth._candidate(k, ("sql", "expert", 1)) for k in ids]
        facts = replace(facts, candidates=frozenset(("Atlas", k) for k in ids))
    else:
        context, facts = auth.setup_authority()
        if stream_members:
            # Build each endpoint during consumption so retained rows count toward peak memory.
            rows[graph._DEPARTMENT_LEADER] = [auth._related(auth._employee(ids[-1]))]
            Random(ingest.CONFIG.seed).shuffle(ids)
            rows[graph._DEPARTMENT_MEMBERS] = (auth._related(auth._employee(k)) for k in ids)
        elif name == "get_project_staffing":
            rows[graph._ASSIGNMENTS] = [auth._assignment(k) for k in ids]
        elif name == "get_project_dependencies":
            rows[graph._PREREQUISITES] = [
                auth._related(auth.node("Project", k, status="active")) for k in ids]
            facts = replace(facts, current_projects=facts.current_projects | set(ids),
                            dependencies=frozenset(("Atlas", k) for k in ids),
                            memberships=facts.memberships | {auth.Assignment(k, auth.DAY, auth.DAY) for k in ids})
        elif name == "get_employee_skills":
            rows[graph._EMPLOYEE_SKILLS] = [
                dict(auth._related(auth.node("Skill", k, category="Data")),
                     proficiency="expert", years_experience=4) for k in ids]
            facts = replace(facts, skills=frozenset(ids))
        elif name == "suggest_entities":
            rows[graph._name_scan_query("Employee", scoped=True)] = [
                {"node": dict(auth._employee(k), name_overflow=False, title_overflow=False, labels_ok=True)}
                for k in ids]
    facts = replace(facts, directory=facts.directory | set(ids))
    api, tx, source = auth.reader((context, facts), rows)
    method = getattr(api, name)
    kwargs = {"match_by": "id"} if name == "resolve_entity" else {}
    if counts is not None:
        original = tx.run.side_effect
        publisher = api._bound._binding.graph.source
        generation = publisher.reader_generation
        counts["generation_checks"] = 0

        def checked(publication):
            counts["generation_checks"] += 1
            return generation(publication)

        publisher.reader_generation = checked

        def counted(query, **params):
            counts["statements"] += 1
            for row in original(query, **params):
                counts["rows"] += 1
                yield row
        tx.run.side_effect = counted

    def work():
        result = method(*READS[name], **kwargs)
        if counts is not None:
            counts["snapshots"] = source.snapshot.call_count
            counts["callbacks"] = api._session.execute_read.call_count - 1  # schema was setup
        return result
    return work


def binding():
    api, _, _ = auth.reader(auth.setup_authority())
    return lambda: api._bound.check()


def question(mode):
    conversation, _, source, _, _ = chat.environment()
    script = chat.script(chat.Op.CONTEXT, chat.PROJECT)
    text = f"Context of {chat.PROJECT}?"
    if mode != "initial":
        conversation.ask(text, chat.unexpected, script=script)
        text = "For the same project, show context."
    if mode == "revoked":
        source.snapshot.return_value = replace(source.snapshot.return_value, memberships=frozenset())

    def work():
        try:
            answer = conversation.ask(text, chat.unexpected, script=script)
        except chat.ConversationError:
            if mode != "revoked":
                raise
            return
        if mode == "revoked" or not answer:
            raise AssertionError("Unexpected conversation outcome")
        return answer
    return work


def journal(size):
    store, recorder = audit.recorder(size)

    def work():
        for _ in range(size):
            with recorder.record(audit.Kind.OPEN) as event:
                event.finish(audit.Outcome.SUCCESS)
        try:
            with recorder.record(audit.Kind.OPEN):
                raise AssertionError("Unexpected admission")
        except audit.AuditUnavailable:
            return store.lost
    return work


def lifecycle(dataset, counts, batch, mode):
    targets = {key: ingest.Graph() for key in "ab"}
    service = ingest.controller(targets)
    def build():
        return service.build_candidate(dataset, ingest.SPEC, expected_counts=counts, batch_size=batch)
    if mode == "build":
        return build
    if mode == "replay":
        targets["a"].fail_at = 1
        try:
            build()
        except ingest.BuildError as error:
            key = error.publication_id
            return lambda: service.replay_candidate(key, dataset, ingest.SPEC, expected_counts=counts,
                                                     batch_size=batch)
        raise AssertionError("Missing replay failure")
    key = build().publication.publication_id
    def transition():
        service.activate(key, expected_revision=0)
        service.withdraw(expected_revision=1)
        candidate = service.rebuild_retired(key, "b", dataset, expected_counts=counts, batch_size=batch)
        return service.activate(candidate.publication.publication_id, expected_revision=2)
    return transition


def scenarios():
    yield "B01.identity", lambda: auth.setup_authority, 30, {}
    for size in SIZES:
        yield f"B02.authority.{size}", partial(authority, size), 30, {}
    for name in READS:
        group, sizes = "B03", (50,)
        if name == "suggest_entities":
            group, sizes = "B04", (50, 999, 1000, 1001)
        elif name in ("get_project_staffing", "get_direct_reports", "get_project_dependencies",
                      "get_employee_skills"):
            group, sizes = "B05", SIZES
        elif name == "get_recorded_skill_coverage":
            group, sizes = "B06", SIZES
        for size in sizes:
            counters = {"rows": 0, "statements": 0}
            prepare_read(name, size, counters)()
            yield f"{group}.{name}.{size}", partial(prepare_read, name, size), 30, counters
    yield "B07.binding", binding, 30, {}
    for mode in ("initial", "followup", "revoked"):
        group = "B08" if mode == "initial" else "B09"
        yield f"{group}.{mode}", partial(question, mode), 30, {}
    for size in (10, 100, 1000):
        yield f"B10.audit.{size}", partial(journal, size), 30, {}
    config = ingest.CONFIG.model_copy(update={"counts": ingest.CONFIG.counts.model_copy(update={"employees": 50})})
    dataset = ingest.generate_initial_dataset(config)
    counts = ingest.initial_counts(config)
    for mode, batch in (("build", 100), ("build", 500), ("build", 1000), ("replay", 500), ("rollback", 500)):
        group = "B12" if mode == "rollback" else "B11"
        yield f"{group}.{mode}.{batch}", partial(lifecycle, dataset, counts, batch, mode), 5, {
            "entities": len(dataset.entities), "relationships": len(dataset.relationships)}
    for size in SIZES:
        prepare = partial(prepare_read, "get_department_organization", size, stream_members=True)
        counters = {"rows": 0, "statements": 0}
        prepare(counters)()
        yield f"B13.department_members.{size}", prepare, 30, counters


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        _require_idle_tracer()
    except RuntimeError as error:
        parser.error(str(error))
    report = dict(revision=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                  python=platform.python_version(), platform=platform.platform(), seed=ingest.CONFIG.seed,
                  versions={dep: version(dep) for dep in ("neo4j", "pydantic", "pytest", "PyYAML", "Faker")},
                  results={})
    for name, prepare, samples, counters in scenarios():
        report["results"][name] = {**counters, **measure(prepare, samples)}
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
