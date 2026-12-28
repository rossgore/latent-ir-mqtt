"""Broker-free checks of the lowering. The broker checks are in run_acceptance.py."""
from itertools import product
import unittest

from examples.control_flow_conformance import BRANCH, CASES, LOOP
from latent_ir import Const, Loop, Program, Region, Store, execute
from mqtt_lowering import (FULL, MAX_LITERAL_LOOP, UnsupportedProgram, blocks, cubes, effects,
                           layout, project, public_plan, slots)
from witnesses import (COUNT_CAPTURE, FIXTURE_OWNERSHIP, GATE_OWNERSHIP,
                       LIFE_10X10_GLIDER_BEACON, LIFE_12X8_TOAD_GLIDER, LIFE_6X6,
                       LIFE_6X6_CELLS, LIFE_6X6_DOMAINS, LIFE_6X6_PATTERNS, LIFE_6X6_PUBLIC,
                       LIFE_CELL, LIFE_CELL_DOMAINS, LIFE_CELL_OWNERSHIP, LIFE_DOMAINS_PADDED,
                       LIFE_OWNERSHIP, LIFE_PATTERNS, LIFE_PUBLIC, LIFE_TWO, LIFE_WITNESSES,
                       PUBLICATION_GATE, life_boards, neighborhoods, random_boards)

# Layout sizes from the v2 lowering. The v3 lowering must reproduce them.
EXISTING_SLOTS = {'branch': 12, 'loop': 113, 'count': 19, 'gate': 13, 'gate-positive': 27}
LIFE_SLOTS = {
    'life-one-generation-padded': 181,
    'life-one-generation-branch': 181,
    'life-two-generations': 683,
    'life-6x6-padded': 1681,
    'life-cell-kernel': 85,
}
_LIFE = {}


def life_slots(program, ownership, public, domains):
    key = id(program)
    if key not in _LIFE:
        _LIFE[key] = slots(program, ownership, {}, public=public, domains=domains)
    return _LIFE[key]


def fire(found, worker):
    """Which wills would be published, in the order the broker publishes them."""
    fired = [s for s in found if s.mode == 'positive'
             and project(worker, s.reads) == s.required]
    fired += [s for s in found if s.mode == 'negative'
              and project(worker, s.reads) != s.required]
    return fired


def apply(program, ownership, fired):
    status, memory = None, {r.name: bytearray(r.init or bytes(r.size))
                            for r in program.regions
                            if r.name not in ownership and r.role != 'const'}
    for s in fired:
        if s.effect.kind == 'status':
            status = s.effect.value
        else:
            region, index = s.effect.target
            memory[region][index] = s.effect.value
    return status, {k: bytes(v) for k, v in memory.items()}


def simulate(program, ownership, inputs):
    """Replay the slot semantics in Python."""
    coordinator = {k: v for k, v in inputs.items() if ownership[k] == 'coordinator'}
    worker = {k: v for k, v in inputs.items() if ownership[k] == 'worker'}
    return apply(program, ownership, fire(slots(program, ownership, coordinator), worker))


def reference(program, ownership, inputs):
    status, memory = execute(program, inputs)
    return status, {k: v for k, v in memory.items()
                    if k not in ownership and program.region(k).role != 'const'}


def reference_grid_step(grid, width, height):
    """Reference Conway's Game of Life step on an arbitrary W x H dead-exterior board."""
    out = bytearray(width * height)
    for idx, nb in enumerate(neighborhoods(grid, width, height)):
        _, mem = execute(LIFE_CELL, {'neighborhood': nb})
        out[idx] = mem['next'][0]
    return bytes(out)


class LoweringTests(unittest.TestCase):
    def test_blocks_partition_the_set(self):
        for values in (FULL, frozenset({0}), frozenset(range(5, 256)),
                       FULL - {7}, frozenset(range(1, 5)), frozenset()):
            covered = []
            for p in blocks(values):
                start = int(p, 2) << (8 - len(p)) if p else 0
                covered += range(start, start + (1 << (8 - len(p))))
            self.assertEqual(sorted(covered), sorted(values))

    def test_existing_layouts_are_unchanged(self):
        got = {'branch': len(slots(BRANCH, FIXTURE_OWNERSHIP, {})),
               'loop': len(slots(LOOP, FIXTURE_OWNERSHIP, {})),
               'count': len(slots(COUNT_CAPTURE, FIXTURE_OWNERSHIP, {})),
               'gate': len(slots(PUBLICATION_GATE, GATE_OWNERSHIP, {'epoch': b'\x01'})),
               'gate-positive': len(slots(PUBLICATION_GATE, GATE_OWNERSHIP, {'epoch': b'\x01'},
                                          allow_negative=False))}
        self.assertEqual(got, EXISTING_SLOTS)

    def test_fixture_cases_by_slot_semantics(self):
        for label, program, inputs, (status, memory) in CASES:
            with self.subTest(case=label):
                want = (status, {k: v for k, v in memory.items() if k != 'control'})
                self.assertEqual(simulate(program, FIXTURE_OWNERSHIP, inputs), want)

    def test_loop_and_capture_by_slot_semantics(self):
        for c, f in product(range(256), (0, 1, 3, 4, 200)):
            inputs = {'control': bytes((c, f))}
            self.assertEqual(simulate(LOOP, FIXTURE_OWNERSHIP, inputs),
                             reference(LOOP, FIXTURE_OWNERSHIP, inputs))
        for c in range(256):
            inputs = {'control': bytes([c])}
            self.assertEqual(simulate(COUNT_CAPTURE, FIXTURE_OWNERSHIP, inputs),
                             reference(COUNT_CAPTURE, FIXTURE_OWNERSHIP, inputs))

    def test_gate_by_slot_semantics(self):
        for e, t, d in product((0, 1, 9, 255), range(256), (0, 1, 2)):
            inputs = {'epoch': bytes([e]), 'completion': bytes([t, d])}
            self.assertEqual(simulate(PUBLICATION_GATE, GATE_OWNERSHIP, inputs),
                             reference(PUBLICATION_GATE, GATE_OWNERSHIP, inputs))

    def test_gate_layout_is_independent_of_the_epoch(self):
        plan = public_plan(PUBLICATION_GATE, GATE_OWNERSHIP)
        for epoch in range(256):
            got = layout(slots(PUBLICATION_GATE, GATE_OWNERSHIP, {'epoch': bytes([epoch])}))
            self.assertEqual(got, plan)
        self.assertEqual([m for m, _ in plan].count('negative'), 2)

    def test_loop_stages_come_from_the_program_bound(self):
        stages = {max(e.effect.stages) for e in slots(LOOP, FIXTURE_OWNERSHIP, {})
                  if e.effect.stages}
        self.assertEqual(stages, {0, 1, 2, 3})
        self.assertTrue(effects(BRANCH, FIXTURE_OWNERSHIP, {}))

    def test_literal_loop_limit_is_enforced(self):
        over = Program((Region('o', 1, role='output'),), (),
                       (Loop('i', Const(MAX_LITERAL_LOOP + 1),
                             (Store('o', Const(0), Const(1)),)),))
        with self.assertRaises(UnsupportedProgram):
            slots(over, {}, {})

    def test_cubes_partition_their_rows(self):
        bit = frozenset({0, 1})
        domains = {('a', k): bit for k in range(4)}
        variables = tuple(('a', k) for k in range(4))
        every = set(product((0, 1), repeat=4))
        for rows in ({r for r in every if sum(r) == 2}, {r for r in every if r[0] or r[3]},
                     every, {(1, 0, 1, 1)}):
            covered = []
            for cube in cubes(variables, frozenset(rows), domains):
                options = [[v for v in (0, 1) if format(v, '08b').startswith(p)] for p in cube]
                covered += list(product(*options))
            self.assertEqual(sorted(covered), sorted(rows))      # disjoint and complete

    def test_life_by_slot_semantics_on_every_board(self):
        for label, program, domains in LIFE_WITNESSES:
            found = life_slots(program, LIFE_OWNERSHIP, LIFE_PUBLIC, domains)
            self.assertEqual(len(found), LIFE_SLOTS[label])
            self.assertTrue(all(s.mode == 'positive' for s in found))
            for board in life_boards():
                inputs = dict(board=board, **LIFE_PUBLIC)
                size = program.region('board').size
                worker = {'board': (board + bytes(size))[:size]}
                with self.subTest(witness=label, board=board.hex()):
                    self.assertEqual(apply(program, LIFE_OWNERSHIP, fire(found, worker)),
                                     reference(program, LIFE_OWNERSHIP, inputs))

    def test_life_slots_are_disjoint_per_cell(self):
        """Each live cell is written by one slot and each dead cell by none."""
        for label, program, domains in LIFE_WITNESSES:
            found = life_slots(program, LIFE_OWNERSHIP, LIFE_PUBLIC, domains)
            size = program.region('board').size
            regions = ('middle', 'next') if program is LIFE_TWO else ('next',)
            for board in life_boards():
                worker = {'board': (board + bytes(size))[:size]}
                fired = fire(found, worker)
                targets = [s.effect.target for s in fired if s.effect.target]
                _, mem = apply(program, LIFE_OWNERSHIP, fired)
                expected_live = [(r, k) for r in regions for k in range(9) if mem[r][k] == 1]
                with self.subTest(witness=label, board=board.hex()):
                    self.assertEqual(sorted(targets), expected_live)

    def test_life_patterns(self):
        found = life_slots(LIFE_TWO, LIFE_OWNERSHIP, LIFE_PUBLIC, LIFE_DOMAINS_PADDED)
        blinker = LIFE_PATTERNS['blinker-horizontal']
        status, memory = apply(LIFE_TWO, LIFE_OWNERSHIP,
                               fire(found, {'board': blinker + b'\x00'}))
        self.assertEqual(status, 0)
        self.assertEqual(memory['middle'][:9], LIFE_PATTERNS['blinker-vertical'])
        self.assertEqual(memory['next'], blinker)

    def test_life_6x6_by_slot_semantics(self):
        found = life_slots(LIFE_6X6, LIFE_OWNERSHIP, LIFE_6X6_PUBLIC, LIFE_6X6_DOMAINS)
        self.assertEqual(len(found), LIFE_SLOTS['life-6x6-padded'])
        self.assertTrue(all(s.mode == 'positive' for s in found))
        sample = list(LIFE_6X6_PATTERNS.values()) + random_boards(LIFE_6X6_CELLS, 20)
        size = LIFE_6X6.region('board').size
        for b in sample:
            inputs = dict(board=b, **LIFE_6X6_PUBLIC)
            worker = {'board': (b + bytes(size))[:size]}
            self.assertEqual(apply(LIFE_6X6, LIFE_OWNERSHIP, fire(found, worker)),
                             reference(LIFE_6X6, LIFE_OWNERSHIP, inputs))

    def test_life_cell_kernel_on_every_neighborhood(self):
        found = life_slots(LIFE_CELL, LIFE_CELL_OWNERSHIP, None, LIFE_CELL_DOMAINS)
        self.assertEqual(len(found), LIFE_SLOTS['life-cell-kernel'])
        self.assertTrue(all(s.mode == 'positive' for s in found))
        for nb in life_boards():
            inputs = {'neighborhood': nb}
            self.assertEqual(apply(LIFE_CELL, LIFE_CELL_OWNERSHIP, fire(found, inputs)),
                             reference(LIFE_CELL, LIFE_CELL_OWNERSHIP, inputs))

    def test_arbitrary_grid_stepping_by_slot_semantics(self):
        found = life_slots(LIFE_CELL, LIFE_CELL_OWNERSHIP, None, LIFE_CELL_DOMAINS)
        grid = LIFE_10X10_GLIDER_BEACON
        for _ in range(8):
            next_cells = bytearray()
            for nb in neighborhoods(grid, 10, 10):
                status, mem = apply(LIFE_CELL, LIFE_CELL_OWNERSHIP,
                                    fire(found, {'neighborhood': nb}))
                self.assertEqual(status, 0)
                next_cells.append(mem['next'][0])
            want = reference_grid_step(grid, 10, 10)
            self.assertEqual(bytes(next_cells), want)
            grid = bytes(next_cells)
        # Non-square 12x8 board with the same 85-slot kernel.
        non_square = bytearray(
            apply(LIFE_CELL, LIFE_CELL_OWNERSHIP, fire(found, {'neighborhood': nb}))[1]['next'][0]
            for nb in neighborhoods(LIFE_12X8_TOAD_GLIDER, 12, 8)
        )
        self.assertEqual(bytes(non_square), reference_grid_step(LIFE_12X8_TOAD_GLIDER, 12, 8))

    def test_life_rejects_a_board_outside_its_domain(self):
        program, domains = LIFE_WITNESSES[0][1], {'board': (frozenset({0, 1}),) * 3}
        with self.assertRaises(UnsupportedProgram):
            slots(program, LIFE_OWNERSHIP, {}, public=LIFE_PUBLIC, domains=domains)

    def test_life_public_order_is_part_of_the_plan(self):
        """The order is public. A different order gives a different public plan."""
        _, program, domains = LIFE_WITNESSES[0]
        reverse = {'order': bytes(reversed(range(9)))}
        self.assertNotEqual(
            public_plan(program, LIFE_OWNERSHIP, public=LIFE_PUBLIC, domains=domains),
            public_plan(program, LIFE_OWNERSHIP, public=reverse, domains=domains))


if __name__ == '__main__':
    unittest.main()
