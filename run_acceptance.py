"""Acceptance suite for the MQTT session-takeover backend.

Run from the repository root. With MQTT_BROKERS set, the suite uses those
brokers, as in Docker Compose. Otherwise it starts its own unmodified
Mosquitto 2.0.22 brokers from MOSQUITTO, or `mosquitto` on PATH. Exit
status is nonzero on any failure.

  --suite core   standalone fixtures, count capture, publication gate
  --suite life   Game of Life: 3x3 (1 and 2 gen), 6x6, and arbitrary W x H
  --suite all    both

Inputs are split across brokers. Each broker gets one process. Each
execution uses its own topic and client ID prefix, so executions on one
broker do not share sessions.
"""
import argparse
import hashlib
from itertools import count, product
import json
import multiprocessing
import os
from pathlib import Path
import time

from broker import brokers, external_addresses
from examples.control_flow_conformance import BRANCH, CASES, LOOP
from latent_ir import (BinOp, Branch, Const, Eq, Load, Loop, Or, Program, Region, Store,
                       execute)
from latent_ir.life import generation_program, rule_table
from mqtt_lowering import (MAX_JOINT, MAX_LITERAL_LOOP, MAX_SLOTS, SCOPE,
                           UnsupportedProgram, public_plan, slots)
from mqtt_wire import Client
from parties import EQUIVALENT, lowered_slots, run
from witnesses import (COUNT_CAPTURE, FIXTURE_OWNERSHIP, GATE_OWNERSHIP,
                       LIFE_10X10_GLIDER_BEACON, LIFE_12X8_TOAD_GLIDER, LIFE_6X6,
                       LIFE_6X6_CELLS, LIFE_6X6_DOMAINS, LIFE_6X6_PATTERNS, LIFE_6X6_PUBLIC,
                       LIFE_CELL, LIFE_CELL_DOMAINS, LIFE_CELL_OWNERSHIP, LIFE_DOMAINS_BRANCH,
                       LIFE_DOMAINS_PADDED, LIFE_ONE_BRANCH, LIFE_ONE_PADDED, LIFE_OWNERSHIP,
                       LIFE_PATTERNS, LIFE_PUBLIC, LIFE_TWO, PUBLICATION_GATE, format_grid,
                       life_boards, neighborhoods, random_boards)

ROOT = Path(__file__).resolve().parent
NAMES = count()

# The rule entry for a live center with two live neighbors in the middle row.
# It keeps the center of a horizontal blinker alive. The mutation sets it to 0.
FLIPPED_KEY = 0b000111000


def flipped_rule():
    rule = bytearray(rule_table())
    rule[FLIPPED_KEY] ^= 1
    return bytes(rule)


LIFE_FLIP_PADDED = generation_program(flipped_rule(), 'padded')
LIFE_FLIP_BRANCH = generation_program(flipped_rule(), 'branch')

# (program, ownership, domains, lowered, public)
# Programs are named so worker processes rebuild them instead of receiving copies.
WITNESSES = {
    'branch-fixture': (BRANCH, FIXTURE_OWNERSHIP, None, None, None),
    'loop-fixture': (LOOP, FIXTURE_OWNERSHIP, None, None, None),
    'count-capture': (COUNT_CAPTURE, FIXTURE_OWNERSHIP, None, None, None),
    'publication-gate': (PUBLICATION_GATE, GATE_OWNERSHIP, None, None, None),
    'life-one-generation-padded': (LIFE_ONE_PADDED, LIFE_OWNERSHIP, LIFE_DOMAINS_PADDED,
                                   None, LIFE_PUBLIC),
    'life-one-generation-branch': (LIFE_ONE_BRANCH, LIFE_OWNERSHIP, LIFE_DOMAINS_BRANCH,
                                   None, LIFE_PUBLIC),
    'life-two-generations': (LIFE_TWO, LIFE_OWNERSHIP, LIFE_DOMAINS_PADDED,
                             None, LIFE_PUBLIC),
    'life-rule-flip-padded': (LIFE_ONE_PADDED, LIFE_OWNERSHIP, LIFE_DOMAINS_PADDED,
                              LIFE_FLIP_PADDED, LIFE_PUBLIC),
    'life-rule-flip-branch': (LIFE_ONE_BRANCH, LIFE_OWNERSHIP, LIFE_DOMAINS_BRANCH,
                              LIFE_FLIP_BRANCH, LIFE_PUBLIC),
    'life-6x6-padded': (LIFE_6X6, LIFE_OWNERSHIP, LIFE_6X6_DOMAINS,
                        None, LIFE_6X6_PUBLIC),
    'life-cell-kernel': (LIFE_CELL, LIFE_CELL_OWNERSHIP, LIFE_CELL_DOMAINS,
                         None, None),
}


def check(condition, message):
    if not condition:
        raise SystemExit('FAIL: ' + message)


def prefix():
    return f'p{os.getpid()}r{next(NAMES)}'


def visible(program, ownership):
    """Regions the observer reports: everything but inputs and constants."""
    return {r.name for r in program.regions if r.name not in ownership and r.role != 'const'}


def reference(program, inputs, ownership):
    status, memory = execute(program, inputs)
    shown = visible(program, ownership)
    return status, {k: v for k, v in memory.items() if k in shown}


def life_inputs(board, public=None):
    return dict(board=board, **(LIFE_PUBLIC if public is None else public))


def shifted(program, board):
    """The board the `worker-cell-shift` fault effectively reports.

    The worker reads byte (i + 1) mod size of its own region in place of
    byte i. The plan never reads the padded board's tenth byte, which is
    fixed at 0, so the padding stays 0 and cell 8 takes it. The branch
    board has no padding and wraps to cell 0.
    """
    size, cells = program.region('board').size, len(board)
    data = (board + bytes(size))[:size]
    return bytes(data[(i + 1) % size] for i in range(cells)) + data[cells:]


# ---------------------------------------------------------------- probes

def probe(address, repetitions):
    """Re-verify each bound inventory entry in isolation before any witness runs."""
    def seen(p):
        reader = Client(address, p + '/r')
        reader.subscribe(p + '/w')
        n = len(reader.ping())
        reader.disconnect()
        return n

    def takeover(old_clean, new_clean, same):
        p = prefix()
        held = Client(address, p + '/held', will=(p + '/w', b'1', True), clean=old_clean)
        Client(address, p + ('/held' if same else '/other'), clean=new_clean).disconnect()
        result = seen(p)
        try:
            held.disconnect()   # discards a will that was not used
        except OSError:
            pass
        return result

    def release():
        p = prefix()
        Client(address, p + '/held', will=(p + '/w', b'1', True), clean=True).disconnect()
        return seen(p)

    cases = {
        'MQTT-WILL-ON-CLEAN-TAKEOVER': (
            (lambda: takeover(True, True, True), 1),
            (lambda: takeover(True, True, False), 0)),
        'MQTT-WILL-DISCARD-ON-PERSISTENT-TAKEOVER': (
            (lambda: takeover(False, False, True), 0),
            (lambda: takeover(False, True, True), 1)),
        'MQTT-CLEAN-DISCONNECT-DISCARDS-WILL': ((release, 0),),
    }
    started = time.perf_counter()
    result, bad = {}, {}
    for name, rows in cases.items():
        bad[name] = sum(action() != want for _ in range(repetitions) for action, want in rows)
        result[name] = repetitions * len(rows)
    return result, bad, time.perf_counter() - started


# ---------------------------------------------------------- differential

def _chunk(task):
    """Run one share of the inputs on one broker. Runs in a worker process."""
    address, witness, mutation, inputs_list, expected, collect_next = task
    program, ownership, domains, lowered, public = WITNESSES[witness]
    started = time.perf_counter()
    if domains is not None:             # lowered once per process, then cached
        lowered_slots(lowered or program, ownership, {}, public=public, domains=domains)
    lowering = time.perf_counter() - started
    shapes, wrong, differs, entries, outputs = set(), [], 0, 0, []
    for inputs, want in zip(inputs_list, expected):
        status, memory, trace = run(address, prefix(), program, ownership, inputs,
                                    mutation=mutation, lowered=lowered, domains=domains)
        got = (status, memory)
        if got != want:
            wrong.append(_plain(inputs, got, want))
        if mutation or lowered is not None:
            differs += got != reference(program, inputs, ownership)
        if collect_next:
            outputs.append(memory['next'])
        shapes.add(hashlib.sha256(repr(trace).encode()).hexdigest())
        entries = len(trace)
    return dict(wrong=wrong[:3], wrong_count=len(wrong), differs=differs, shapes=shapes,
                entries=entries, runs=len(inputs_list), lowering=lowering,
                outputs=outputs, seconds=time.perf_counter() - started)


def _plain(inputs, got, want):
    show = lambda r: (r[0], {k: list(v) for k, v in r[1].items() if k in ('next', 'out',
                                                                           'published',
                                                                           'audit')})
    return dict(inputs={k: list(v) for k, v in inputs.items()}, got=show(got), want=show(want))


class Runner:
    def __init__(self, addresses):
        self.addresses = addresses
        self.pool = multiprocessing.get_context('spawn').Pool(len(addresses))

    def close(self):
        self.pool.close()
        self.pool.join()

    def differential(self, witness, inputs_list, mutation=None, expected=None,
                     collect_next=False):
        """Run every input across the brokers. Compare with `expected`.

        `expected` defaults to the reference interpreter on the unmutated
        program. A mutation passes its own prediction of the faulty result.
        """
        program, ownership, _, _, _ = WITNESSES[witness]
        if expected is None:
            expected = [reference(program, inputs, ownership) for inputs in inputs_list]
        n = len(self.addresses)
        active = [j for j in range(n) if inputs_list[j::n]]
        tasks = [(self.addresses[j], witness, mutation, inputs_list[j::n], expected[j::n],
                  collect_next) for j in active]
        started = time.perf_counter()
        parts = self.pool.map(_chunk, tasks)
        ordered = None
        if collect_next:
            ordered = [None] * len(inputs_list)
            for j, part in zip(active, parts):
                for offset, value in enumerate(part['outputs']):
                    ordered[j + offset * n] = value
        return dict(wrong=[w for p in parts for w in p['wrong']],
                    wrong_count=sum(p['wrong_count'] for p in parts),
                    differs=sum(p['differs'] for p in parts),
                    shapes=set().union(*(p['shapes'] for p in parts)),
                    entries=max(p['entries'] for p in parts),
                    runs=sum(p['runs'] for p in parts),
                    lowering_seconds=round(max(p['lowering'] for p in parts), 3),
                    outputs=ordered,
                    seconds=round(time.perf_counter() - started, 3))

    def accept(self, witness, inputs_list, label, mutation=None, expected=None,
               collect_next=False):
        result = self.differential(witness, inputs_list, mutation, expected,
                                   collect_next=collect_next)
        if result['wrong']:
            first = result['wrong'][0]
            check(False, f"{label}: {first['inputs']} gave {first['got']}, "
                         f"expected {first['want']} ({result['wrong_count']} mismatches)")
        check(len(result['shapes']) == 1, f'{label}: the schedule shape changed with the input')
        return result

    def step_grid(self, width, height, grid, label):
        """Advance an arbitrary W x H board one generation through the broker.

        Every cell's 3x3 neighborhood is evaluated by the fixed 85-slot
        `life-cell-kernel` witness. The returned bytes come directly from the
        broker's retained outputs, verified against the reference interpreter.
        """
        inputs_list = [{'neighborhood': nb} for nb in neighborhoods(grid, width, height)]
        r = self.accept('life-cell-kernel', inputs_list, label, collect_next=True)
        next_grid = bytes(cell[0] for cell in r['outputs'])
        return next_grid, r

    def probes(self, repetitions):
        tasks = [(a, repetitions) for a in self.addresses]
        return self.pool.starmap(probe, tasks)


def fixture(address, program, ownership):
    """Run the standalone cases for one program against their literal results."""
    rows, shapes = [], set()
    for label, p, inputs, (want_status, want_memory) in CASES:
        if p is not program:
            continue
        status, memory, trace = run(address, prefix(), p, ownership, inputs)
        shown = visible(p, ownership)
        want = (want_status, {k: v for k, v in want_memory.items() if k in shown})
        check((status, memory) == want, f'{label}: got {(status, memory)}, fixture {want}')
        shapes.add(trace)
        rows.append(dict(case=label, inputs={k: list(v) for k, v in inputs.items()},
                         status=status, out=list(memory['out'])))
    check(len(shapes) == 1, f'{program.name}: fixture schedules differ between inputs')
    return rows


def rejected_programs():
    w = lambda r, n=1: Region(r, n, role='input')
    out = lambda n=1: Region('o', n, role='output')
    store = (Store('o', Const(0), Const(1)),)
    return (
        ('condition-spanning-too-many-worker-values',
         Program((w('a'), w('b'), out()), (),
                 (Branch(Eq(Load('a', Const(0)), Load('b', Const(0))), store),)),
         {'a': 'worker', 'b': 'worker'}),
        ('branch-decided-by-coordinator-alone',
         Program((w('epoch'), out()), (), (Branch(Load('epoch', Const(0)), store),)),
         {'epoch': 'coordinator'}),
        ('loop-count-decided-by-coordinator-alone',
         Program((w('epoch'), out()), (), (Loop('i', Load('epoch', Const(0)), store),)),
         {'epoch': 'coordinator'}),
        ('loop-count-without-a-bound',
         Program((w('c'), out()), (), (Loop('i', Load('c', Const(0)), store),)),
         {'c': 'worker'}),
        ('literal-loop-count-above-limit',
         Program((out(),), (), (Loop('i', Const(MAX_LITERAL_LOOP + 1), store),)),
         {}),
        ('stored-value-with-too-many-worker-values',
         Program((w('c'), out()), (), (Store('o', Const(0), Load('c', Const(0))),)),
         {'c': 'worker'}),
        ('load-from-a-mutable-region-at-a-worker-index',
         Program((w('c'), Region('s', 4, role='scratch'), out()), (),
                 (Store('o', Const(0), Load('s', Load('c', Const(0)))),)),
         {'c': 'worker'}),
        ('store-index-from-worker-data',
         Program((w('c'), out(4)), (), (Store('o', Load('c', Const(0)), Const(1)),)),
         {'c': 'worker'}),
        ('layout-would-reveal-coordinator-data',
         Program((w('epoch'), w('c'), out()), (),
                 (Branch(BinOp('lt_u', Load('c', Const(0)),
                               Or(Load('epoch', Const(0)), Const(1))), store),)),
         {'epoch': 'coordinator', 'c': 'worker'}),
    )


# ------------------------------------------------------------------ suites

def core_suite(runner, report):
    address = runner.addresses[0]

    # 1. Standalone BRANCH fixture, unchanged, plus every control byte.
    rows = fixture(address, BRANCH, FIXTURE_OWNERSHIP)
    r = runner.accept('branch-fixture', [{'control': bytes([v])} for v in range(256)],
                      'BRANCH fixture')
    report['branch_fixture'] = dict(cases=rows, trace_entries=r['entries'], slots=len(
        slots(BRANCH, FIXTURE_OWNERSHIP, {})), control_bytes_checked=256, seconds=r['seconds'])
    print('PASS: standalone BRANCH fixture, one schedule for every control byte')
    for row in rows:
        print(f"  {row['case']}: status={row['status']}, out={row['out']}")

    # 2. Standalone LOOP fixture, unchanged, plus a grid of counts and failure points.
    rows = fixture(address, LOOP, FIXTURE_OWNERSHIP)
    grid = [{'control': bytes((c, f))} for c, f in
            product((0, 1, 2, 3, 4, 5, 6, 128, 255), (0, 1, 2, 3, 4, 5, 128, 255))]
    r = runner.accept('loop-fixture', grid, 'LOOP fixture')
    report['loop_fixture'] = dict(cases=rows, trace_entries=r['entries'], slots=len(
        slots(LOOP, FIXTURE_OWNERSHIP, {})), grid_inputs_checked=len(grid),
        seconds=r['seconds'])
    print(f'PASS: standalone LOOP fixture, one schedule for {len(grid)} count and '
          'failure-point combinations')
    for row in rows:
        print(f"  {row['case']}: control={row['inputs']['control']}, "
              f"status={row['status']}, out={row['out']}")

    # 3. Count captured once, negative counts, every byte value.
    r = runner.accept('count-capture', [{'control': bytes([v])} for v in range(256)],
                      'count capture')
    report['count_capture'] = dict(trace_entries=r['entries'], control_bytes_checked=256,
                                   slots=len(slots(COUNT_CAPTURE, FIXTURE_OWNERSHIP, {})),
                                   seconds=r['seconds'])
    print('PASS: count captured once and negative counts give status 1, all 256 bytes')

    # 4. Publication gate across two parties, repeated for ordering stability.
    domain = (0, 1, 2, 255)
    gate_inputs = [{'epoch': bytes([e]), 'completion': bytes([t, d])}
                   for e, t, d in product(domain, domain, (0, 1, 7))]
    repeats = 3
    for _ in range(repeats):
        r = runner.accept('publication-gate', gate_inputs, 'publication gate')
    named = {}
    for label, e, t, d in (('current-done', 1, 1, 1), ('current-unfinished', 1, 1, 0),
                           ('stale-done', 1, 0, 1), ('current-non-boolean-done', 1, 1, 7)):
        status, memory, _ = run(address, prefix(), PUBLICATION_GATE, GATE_OWNERSHIP,
                                {'epoch': bytes([e]), 'completion': bytes([t, d])})
        named[label] = dict(epoch=e, tag=t, done=d, status=status,
                            published=memory['published'][0], audit=memory['audit'][0])
    gate_slots = slots(PUBLICATION_GATE, GATE_OWNERSHIP, {'epoch': b'\x01'})
    report['publication_gate'] = dict(
        input_combinations=len(gate_inputs), executions=repeats * len(gate_inputs),
        trace_entries=r['entries'], slots=len(gate_slots),
        negative_slots=sum(s.mode == 'negative' for s in gate_slots), named_cases=named)
    print(f'PASS: publication gate, {len(gate_inputs)} combinations x {repeats}, '
          'one schedule shape')
    for label, row in named.items():
        print(f"  {label}: status={row['status']}, published={row['published']}, "
              f"audit={row['audit']}")

    # 5. Mutation controls and one equivalence control.
    mutations = {}
    for mutation, witness, inputs_list in (
            ('worker-negative-clean', 'publication-gate', gate_inputs),
            ('coordinator-negative-clean', 'publication-gate', gate_inputs),
            ('drop-final-loop-stage', 'loop-fixture', grid)):
        r = runner.differential(witness, inputs_list, mutation)
        check(r['wrong_count'], f'mutation {mutation} was not detected')
        mutations[mutation] = r['wrong_count']
    for mutation in EQUIVALENT:
        r = runner.differential('publication-gate', gate_inputs, mutation)
        check(not r['wrong_count'], f'{mutation} should give the same results')
    report['mutations'] = mutations
    report['equivalent_without_negative_slots'] = True
    print('PASS: mutations detected (' +
          ', '.join(f'{k}: {v} mismatches' for k, v in mutations.items()) + ')')
    print('PASS: replacing negative slots with positive prefix slots gives the same results')


def life_suite(runner, report):
    address = runner.addresses[0]
    boards = life_boards()
    every = [life_inputs(b) for b in boards]
    life = report.setdefault('life', {})

    # 6 and 7. One generation on 3x3, both formulations, every board.
    for witness, program in (('life-one-generation-padded', LIFE_ONE_PADDED),
                             ('life-one-generation-branch', LIFE_ONE_BRANCH)):
        r = runner.accept(witness, every, witness)
        found = lowered_slots(program, LIFE_OWNERSHIP, {}, public=LIFE_PUBLIC,
                              domains=WITNESSES[witness][2])
        patterns = {}
        for name, b in LIFE_PATTERNS.items():
            status, memory, _ = run(address, prefix(), program, LIFE_OWNERSHIP,
                                    life_inputs(b), domains=WITNESSES[witness][2])
            check((status, memory['next']) == (0, reference(program, life_inputs(b),
                                                              LIFE_OWNERSHIP)[1]['next']),
                  f'{witness}: pattern {name}')
            patterns[name] = dict(board=list(b), next=list(memory['next']), status=status)
        life[witness] = dict(boards_checked=len(every), slots=len(found),
                             negative_slots=sum(s.mode == 'negative' for s in found),
                             trace_entries=r['entries'], schedule_shapes=len(r['shapes']),
                             lowering_seconds=r['lowering_seconds'], seconds=r['seconds'],
                             patterns=patterns)
        print(f'PASS: {witness}, all {len(every)} boards, {len(found)} slots, '
              f'one schedule shape, {r["seconds"]} s')
        for name, row in patterns.items():
            print(f"  {name}: {''.join(map(str, row['board']))} -> "
                  f"{''.join(map(str, row['next']))}")

    # 8. Two generations on 3x3, every board, one shot with no readback.
    r = runner.accept('life-two-generations', every, 'life-two-generations')
    found = lowered_slots(LIFE_TWO, LIFE_OWNERSHIP, {}, public=LIFE_PUBLIC,
                          domains=LIFE_DOMAINS_PADDED)
    patterns = {}
    for name, b in LIFE_PATTERNS.items():
        status, memory, _ = run(address, prefix(), LIFE_TWO, LIFE_OWNERSHIP, life_inputs(b),
                                domains=LIFE_DOMAINS_PADDED)
        want = reference(LIFE_TWO, life_inputs(b), LIFE_OWNERSHIP)
        check((status, memory) == want, f'life-two-generations: pattern {name}')
        patterns[name] = dict(board=list(b), middle=list(memory['middle'][:9]),
                              next=list(memory['next']), status=status)
    life['life-two-generations'] = dict(
        boards_checked=len(every), slots=len(found), trace_entries=r['entries'],
        schedule_shapes=len(r['shapes']), lowering_seconds=r['lowering_seconds'],
        seconds=r['seconds'], patterns=patterns)
    print(f'PASS: life-two-generations, all {len(every)} boards, {len(found)} slots, '
          f'one schedule shape, {r["seconds"]} s')
    for name, row in patterns.items():
        print(f"  {name}: {''.join(map(str, row['board']))} -> "
              f"{''.join(map(str, row['middle']))} -> {''.join(map(str, row['next']))}")

    # 9. Life mutations on 3x3. Each must change results to match the fault.
    mutations = {}
    for label, witness, mutation, predict in (
            ('rule-entry-flip-padded', 'life-rule-flip-padded', None,
             lambda b: reference(LIFE_FLIP_PADDED, life_inputs(b), LIFE_OWNERSHIP)),
            ('rule-entry-flip-branch', 'life-rule-flip-branch', None,
             lambda b: reference(LIFE_FLIP_BRANCH, life_inputs(b), LIFE_OWNERSHIP)),
            ('worker-cell-shift-padded', 'life-one-generation-padded', 'worker-cell-shift',
             lambda b: reference(LIFE_ONE_PADDED, life_inputs(shifted(LIFE_ONE_PADDED, b)),
                                 LIFE_OWNERSHIP)),
            ('worker-cell-shift-branch', 'life-one-generation-branch', 'worker-cell-shift',
             lambda b: reference(LIFE_ONE_BRANCH, life_inputs(shifted(LIFE_ONE_BRANCH, b)),
                                 LIFE_OWNERSHIP))):
        r = runner.accept(witness, every, label, mutation, [predict(b) for b in boards])
        check(r['differs'], f'mutation {label} was not detected')
        mutations[label] = dict(boards=len(every), boards_changed=r['differs'],
                                matches_prediction=True, seconds=r['seconds'])
    life['mutations'] = mutations
    print('PASS: Life mutations detected and match their predicted results (' +
          ', '.join(f"{k}: {v['boards_changed']} boards changed"
                    for k, v in mutations.items()) + ')')

    # 10. One generation on 6x6 in one shot (named patterns plus 20 random boards).
    named_6x6 = list(LIFE_6X6_PATTERNS.items())
    rand_6x6 = random_boards(LIFE_6X6_CELLS, 20)
    inputs_6x6 = [life_inputs(b, LIFE_6X6_PUBLIC) for _, b in named_6x6]
    inputs_6x6 += [life_inputs(b, LIFE_6X6_PUBLIC) for b in rand_6x6]
    r = runner.accept('life-6x6-padded', inputs_6x6, 'life-6x6-padded', collect_next=True)
    found_6x6 = lowered_slots(LIFE_6X6, LIFE_OWNERSHIP, {}, public=LIFE_6X6_PUBLIC,
                              domains=LIFE_6X6_DOMAINS)
    patterns_6x6 = {}
    for (name, b), nxt in zip(named_6x6, r['outputs']):
        patterns_6x6[name] = dict(
            live_before=sum(b), live_after=sum(nxt),
            before=format_grid(b, 6, 6), after=format_grid(nxt, 6, 6))
    life['life-6x6-padded'] = dict(
        named_patterns=len(named_6x6), random_boards=len(rand_6x6),
        boards_checked=len(inputs_6x6), slots=len(found_6x6),
        trace_entries=r['entries'], schedule_shapes=len(r['shapes']),
        lowering_seconds=r['lowering_seconds'], seconds=r['seconds'],
        patterns=patterns_6x6)
    print(f'PASS: life-6x6-padded, {len(named_6x6)} named patterns and {len(rand_6x6)} random '
          f'boards, {len(found_6x6)} slots, one schedule shape, {r["seconds"]} s')
    for name, row in patterns_6x6.items():
        print(f"  {name}: live {row['live_before']} -> {row['live_after']}")

    # 11. Single-cell neighborhood kernel (85 slots, independent of board size).
    kernel_inputs = [{'neighborhood': nb} for nb in boards]
    r = runner.accept('life-cell-kernel', kernel_inputs, 'life-cell-kernel')
    found_cell = lowered_slots(LIFE_CELL, LIFE_CELL_OWNERSHIP, {}, domains=LIFE_CELL_DOMAINS)
    life['life-cell-kernel'] = dict(
        neighborhoods_checked=len(kernel_inputs), slots=len(found_cell),
        trace_entries=r['entries'], schedule_shapes=len(r['shapes']),
        lowering_seconds=r['lowering_seconds'], seconds=r['seconds'])
    print(f'PASS: life-cell-kernel, all {len(kernel_inputs)} neighborhoods, {len(found_cell)} '
          f'slots, one schedule shape, {r["seconds"]} s')

    # 12. Arbitrary W x H stepping via the 85-slot kernel: 10x10 glider + beacon
    #     for 8 generations, feeding broker retained state into the next step.
    generations = 8
    grid = LIFE_10X10_GLIDER_BEACON
    frames = [format_grid(grid, 10, 10)]
    step_seconds = []
    started_10x10 = time.perf_counter()
    for gen in range(1, generations + 1):
        grid, step_r = runner.step_grid(10, 10, grid, f'life-10x10-gen-{gen}')
        frames.append(format_grid(grid, 10, 10))
        step_seconds.append(step_r['seconds'])
    elapsed_10x10 = round(time.perf_counter() - started_10x10, 3)
    # After 8 generations, the glider has shifted (+2, +2) and the beacon is back
    # in its initial phase, so total live cells stay at 13.
    check(sum(grid) == 13, f'life-10x10 expected 13 live cells at gen 8, got {sum(grid)}')
    life['life-arbitrary-10x10'] = dict(
        width=10, height=10, generations=generations,
        cells_per_generation=100, total_cell_executions=100 * generations,
        slots_per_cell=len(found_cell), seconds=elapsed_10x10,
        per_generation_seconds=step_seconds, frames=frames)
    print(f'PASS: life-arbitrary-10x10, {generations} generations of glider + beacon '
          f'({100 * generations} broker cell runs, {len(found_cell)} slots/cell), '
          f'{elapsed_10x10} s')
    for gen in (0, 1, 4, 8):
        print(f'  gen {gen}:')
        for row in frames[gen]:
            print(f'    {row}')

    # 13. Non-square 12x8 board using the same 85-slot kernel.
    nxt_12x8, r_12x8 = runner.step_grid(12, 8, LIFE_12X8_TOAD_GLIDER, 'life-12x8-gen-1')
    life['life-arbitrary-12x8'] = dict(
        width=12, height=8, cells=96, slots_per_cell=len(found_cell),
        seconds=r_12x8['seconds'],
        before=format_grid(LIFE_12X8_TOAD_GLIDER, 12, 8),
        after=format_grid(nxt_12x8, 12, 8))
    print(f'PASS: life-arbitrary-12x8, non-square 12x8 board (96 cells, {len(found_cell)} '
          f'slots/cell), {r_12x8["seconds"]} s')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output-dir', default=str(ROOT))
    parser.add_argument('--probe-repetitions', type=int, default=200)
    parser.add_argument('--suite', choices=('core', 'life', 'all'), default='all')
    external = external_addresses()
    parser.add_argument('--workers', type=int,
                        default=len(external) if external else min(4, os.cpu_count() or 1))
    args = parser.parse_args()
    report = {'backend': 'mqtt-session-takeover', 'scope': SCOPE, 'suite': args.suite,
              'limits': dict(max_slots=MAX_SLOTS, max_joint=MAX_JOINT,
                             max_literal_loop=MAX_LITERAL_LOOP)}
    inventory = json.loads((ROOT / 'inventory.json').read_text())
    bound = {e['id'] for e in inventory['entries'] if e['status'] == 'bound'}
    begun = time.perf_counter()

    with brokers(args.workers) as (addresses, versions):
        check(all(v == 'mosquitto version 2.0.22' for v in versions),
              f'expected Mosquitto 2.0.22 on every broker, found {versions}')
        report['broker'] = versions[0]
        report['brokers'] = len(addresses)
        report['broker_source'] = 'MQTT_BROKERS' if external else 'local'
        runner = Runner(addresses)
        try:
            results = runner.probes(args.probe_repetitions)
            for runs, bad, _ in results:
                check(set(runs) <= bound, 'a probe exercised an entry that is not bound')
                for name, n in bad.items():
                    check(n == 0, f'{name}: {n} probe runs disagreed')
            report['probes'] = dict(runs_per_broker=results[0][0],
                                    elapsed_seconds=round(max(s for *_, s in results), 3))
            print(f'PASS: bound inventory entries re-verified on {len(addresses)} brokers')
            started = time.perf_counter()
            if args.suite in ('core', 'all'):
                core_suite(runner, report)
            if args.suite in ('life', 'all'):
                life_suite(runner, report)
            report['witness_seconds'] = round(time.perf_counter() - started, 3)
        finally:
            runner.close()

    # 14. Fail-closed lowering, before any packet is sent.
    rejected = {}
    for label, program, ownership in rejected_programs():
        try:
            public_plan(program, ownership)
            slots(program, ownership, {})
        except UnsupportedProgram as exc:
            rejected[label] = str(exc)
        else:
            check(False, f'{label} was not rejected')
    report['rejected'] = rejected
    print(f'PASS: {len(rejected)} unsupported programs rejected before execution')
    report['total_seconds'] = round(time.perf_counter() - begun, 3)

    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / 'acceptance_report.json').write_text(json.dumps(report, indent=2) + '\n')
    print(f"Broker: {report['broker']} x {report['brokers']} ({report['broker_source']})")
    print(f"Total: {report['total_seconds']} s")
    print(f"Report: {out / 'acceptance_report.json'}")


if __name__ == '__main__':
    main()
