"""Latent IR programs used as witnesses on the MQTT backend.

The standalone BRANCH fixture is imported unchanged from Latent IR. The
publication gate is a protocol-native witness. A coordinator holds the
current epoch. A worker reports a completion tagged with the epoch it
worked on and a done flag. A result may be published only when the tag is
current and the work is done. A stale completion is refused with an audit
record and status 201. A current but unfinished completion is refused with
a different audit record and status 202.

The Game of Life witnesses are the vendored one-generation programs in both
formulations, unchanged, and a two-generation program built here from the
same stencil and rule tables. The worker owns the board. Each cell is
declared to be 0 or 1, the contract the reference `life.step` enforces. The
visiting order is public. The rule and the stencil are constant regions of
the program. The coordinator holds no private Life data. The broker
resolves every cell.
"""
from latent_ir import Branch, Const, Eq, Fail, Load, Program, Region, Store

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
from latent_ir import Add, BinOp, Loop, Set, Var  # noqa: E402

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
from latent_ir import Mul, Or, Shl  # noqa: E402
from latent_ir.life import CELLS, SIDE, generation_program, rule_table, stencil  # noqa: E402

LIFE_OWNERSHIP = {'board': 'worker', 'order': 'public'}
LIFE_PUBLIC = {'order': bytes(range(CELLS))}
_BIT = frozenset({0, 1})
LIFE_DOMAINS_PADDED = {'board': (_BIT,) * CELLS + (frozenset({0}),)}
LIFE_DOMAINS_BRANCH = {'board': (_BIT,) * CELLS}


def two_generation_program(rule, side=SIDE):
    """Two Life generations in one program: board to middle to next.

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


LIFE_ONE_PADDED = generation_program(rule_table(), 'padded')
LIFE_ONE_BRANCH = generation_program(rule_table(), 'branch')
LIFE_TWO = two_generation_program(rule_table())

# (label, program, domains) for every Life witness.
LIFE_WITNESSES = (
    ('life-one-generation-padded', LIFE_ONE_PADDED, LIFE_DOMAINS_PADDED),
    ('life-one-generation-branch', LIFE_ONE_BRANCH, LIFE_DOMAINS_BRANCH),
    ('life-two-generations', LIFE_TWO, LIFE_DOMAINS_PADDED),
)


def life_boards():
    """Every 3x3 board, as 9 bytes of 0 or 1. Bit k of the number is cell k."""
    return [bytes((n >> k) & 1 for k in range(CELLS)) for n in range(1 << CELLS)]


def board(rows):
    return bytes(int(c) for row in rows for c in row)


LIFE_PATTERNS = {
    'blinker-horizontal': board(('000', '111', '000')),
    'blinker-vertical': board(('010', '010', '010')),
    'block': board(('110', '110', '000')),
    'all-dead': board(('000', '000', '000')),
    'all-live': board(('111', '111', '111')),
}
