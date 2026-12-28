"""Latent IR programs used as witnesses on the MQTT backend.

The standalone BRANCH fixture is imported unchanged from Latent IR. The
publication gate is a protocol-native witness. A coordinator holds the
current epoch. A worker reports a completion tagged with the epoch it
worked on and a done flag. A result may be published only when the tag is
current and the work is done. A stale completion is refused with an audit
record and status 201. A current but unfinished completion is refused with
a different audit record and status 202.

The Game of Life witnesses cover three scales. For 3x3 boards, the
one-generation programs come unchanged from `latent_ir.life` in both
formulations, and a two-generation program runs two steps in one shot. For
6x6 boards, the vendored padded formulation runs one generation in one shot
on named patterns and random boards. For arbitrary W x H boards, a
single-cell neighborhood kernel takes 9 binary input cells and produces 1
output cell in a fixed 85-slot schedule independent of board size.

In every Life witness, the worker owns the board or neighborhood, and each
cell is declared to be 0 or 1. The visiting order is public. The rule and
stencil are constant regions of the program. The coordinator holds no
private Life data. The broker resolves every cell.
"""
import random

from latent_ir import (Add, BinOp, Branch, Const, Eq, Fail, Load, Loop, Mul, Or, Program,
                       Region, Set, Shl, Store, Var)
from latent_ir.life import CELLS, SIDE, generation_program, rule_table, stencil

PUBLICATION_GATE = Program(
    (Region('epoch', 1, role='input'),
     Region('completion', 2, role='input'),
     Region('published', 1, role='output'),
     Region('audit', 1, role='output')),
    (),
    (
        Branch(Eq(Load('completion', Const(0)), Load('epoch', Const(0))),
               (Branch(Load('completion', Const(1)),
                       (Store('published', Const(0), Const(1)),),
                       (Store('audit', Const(0), Const(2)), Fail(202))),),
               (Store('audit', Const(0), Const(1)), Fail(201))),
    ),
    name='publication-gate',
)

GATE_OWNERSHIP = {'epoch': 'coordinator', 'completion': 'worker'}
FIXTURE_OWNERSHIP = {'control': 'worker'}

# A loop whose count is computed from a worker byte and then changed in the
# body. The count is captured once, so the change must not add iterations.
# Inputs 0 and 1 give a negative count and status 1. Counts above 3 fail
# with 203 before the loop.
COUNT_CAPTURE = Program(
    (Region('control', 1, role='input'), Region('out', 4, role='output')),
    ('n',),
    (
        Set('n', BinOp('sub', Load('control', Const(0)), Const(2))),
        Branch(BinOp('lt_s', Const(3), Var('n')), (Fail(203),)),
        Loop('i', Var('n'), (
            Store('out', Var('i'), Add(Var('i'), Const(1))),
            Set('n', Add(Var('n'), Const(1))),
        )),
        Store('out', Const(3), Const(99)),
    ),
    name='count-capture',
)

# Game of Life.
LIFE_OWNERSHIP = {'board': 'worker', 'order': 'public'}
LIFE_PUBLIC = {'order': bytes(range(CELLS))}
_BIT = frozenset({0, 1})
LIFE_DOMAINS_PADDED = {'board': (_BIT,) * CELLS + (frozenset({0}),)}
LIFE_DOMAINS_BRANCH = {'board': (_BIT,) * CELLS}

LIFE_6X6_SIDE = 6
LIFE_6X6_CELLS = LIFE_6X6_SIDE * LIFE_6X6_SIDE
LIFE_6X6_PUBLIC = {'order': bytes(range(LIFE_6X6_CELLS))}
LIFE_6X6_DOMAINS = {'board': (_BIT,) * LIFE_6X6_CELLS + (frozenset({0}),)}

LIFE_CELL_OWNERSHIP = {'neighborhood': 'worker'}
LIFE_CELL_DOMAINS = {'neighborhood': (_BIT,) * 9}


def two_generation_program(rule, side=SIDE):
    """Two Life generations in one program, board to middle to next.

    Both generations use the padded formulation. The middle board is a
    scratch region with a zero padding cell, so the second generation reads
    it exactly as the first reads the input board.
    """
    cells = side * side
    table = bytes(n for c in range(cells) for n in stencil(c, cells, side))

    def generation(source, target, i, b):
        cell, key = Var('cell'), Var('key')
        neighbour = Load('stencil', Add(Mul(cell, Const(9)), Var(b)))
        return Loop(i, Const(cells), (
            Set('cell', Load('order', Var(i))),
            Set('key', Const(0)),
            Loop(b, Const(9), (Set('key', Or(key, Shl(Load(source, neighbour), Var(b)))),)),
            Store(target, cell, Load('rule', key)),
        ))

    regions = (Region('board', cells + 1, role='input'),
               Region('order', cells, role='input'),
               Region('stencil', cells * 9, init=table, role='const'),
               Region('rule', 512, init=rule, role='const'),
               Region('middle', cells + 1, role='scratch'),
               Region('next', cells, role='output'))
    body = (generation('board', 'middle', 'i', 'b'), generation('middle', 'next', 'k', 'c'))
    return Program(regions, ('cell', 'key'), body, name='life-two-generations')


def cell_kernel_program(rule):
    """One Life cell transition from its 3x3 neighborhood.

    Nine binary input bytes produce one output byte. The slot count is
    constant and independent of board dimensions, so any W x H board can
    be stepped by applying this kernel to each cell's neighborhood.
    """
    key, b = Var('key'), Var('b')
    regions = (Region('neighborhood', 9, role='input'),
               Region('rule', 512, init=rule, role='const'),
               Region('next', 1, role='output'))
    body = (Set('key', Const(0)),
            Loop('b', Const(9), (
                Set('key', Or(key, Shl(Load('neighborhood', b), b))),
            )),
            Store('next', Const(0), Load('rule', key)))
    return Program(regions, ('key',), body, name='life-cell-kernel')


LIFE_ONE_PADDED = generation_program(rule_table(), 'padded')
LIFE_ONE_BRANCH = generation_program(rule_table(), 'branch')
LIFE_TWO = two_generation_program(rule_table())
LIFE_6X6 = generation_program(rule_table(), 'padded', side=LIFE_6X6_SIDE)
LIFE_CELL = cell_kernel_program(rule_table())

# (label, program, domains) for every 3x3 Life witness.
LIFE_WITNESSES = (
    ('life-one-generation-padded', LIFE_ONE_PADDED, LIFE_DOMAINS_PADDED),
    ('life-one-generation-branch', LIFE_ONE_BRANCH, LIFE_DOMAINS_BRANCH),
    ('life-two-generations', LIFE_TWO, LIFE_DOMAINS_PADDED),
)


def life_boards():
    """Every 3x3 board, as 9 bytes of 0 or 1. Bit k of the number is cell k."""
    return [bytes((n >> k) & 1 for k in range(CELLS)) for n in range(1 << CELLS)]


def random_boards(cells, count, seed=2026):
    """Deterministic sample of binary boards for sizes too large to enumerate."""
    rng = random.Random(seed)
    return [bytes(rng.randint(0, 1) for _ in range(cells)) for _ in range(count)]


def board(rows):
    return bytes(1 if c in ('1', '#') else 0 for row in rows for c in row)


def neighborhoods(grid, width, height):
    """The 9-byte Moore neighborhood for every cell of a W x H board.

    Cells outside the board are 0, matching the dead-exterior convention
    of `latent_ir.life`.
    """
    out = []
    for y in range(height):
        for x in range(width):
            out.append(bytes(
                grid[ny * width + nx] if 0 <= ny < height and 0 <= nx < width else 0
                for ny in range(y - 1, y + 2)
                for nx in range(x - 1, x + 2)
            ))
    return out


def format_grid(grid, width, height):
    """Render a binary W x H board as ASCII rows using '#' and '.'."""
    return [''.join('#' if grid[y * width + x] else '.' for x in range(width))
            for y in range(height)]


LIFE_PATTERNS = {
    'blinker-horizontal': board(('000', '111', '000')),
    'blinker-vertical': board(('010', '010', '010')),
    'block': board(('110', '110', '000')),
    'all-dead': board(('000', '000', '000')),
    'all-live': board(('111', '111', '111')),
}

LIFE_6X6_PATTERNS = {
    'glider': board((
        '010000',
        '001000',
        '111000',
        '000000',
        '000000',
        '000000',
    )),
    'toad': board((
        '000000',
        '000000',
        '001110',
        '011100',
        '000000',
        '000000',
    )),
    'beacon': board((
        '000000',
        '011000',
        '011000',
        '000110',
        '000110',
        '000000',
    )),
    'loaf': board((
        '000000',
        '001100',
        '010010',
        '001010',
        '000100',
        '000000',
    )),
    'boat': board((
        '000000',
        '011000',
        '010100',
        '001000',
        '000000',
        '000000',
    )),
}

# A 10x10 board with a glider in the upper left and a period-2 beacon in the
# lower right. Over 8 generations the glider translates by (+2, +2) and the
# beacon oscillates four full cycles without colliding.
LIFE_10X10_GLIDER_BEACON = board((
    '.#........',
    '..#.......',
    '###.......',
    '..........',
    '..........',
    '..........',
    '......##..',
    '......##..',
    '........##',
    '........##',
))

# A non-square 12x8 board with a toad and a glider to verify W != H.
LIFE_12X8_TOAD_GLIDER = board((
    '.#..........',
    '..#.........',
    '###.........',
    '............',
    '.......###..',
    '......###...',
    '............',
    '............',
))
