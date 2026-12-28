"""Backend-neutral programs and literal expected execution results."""

from latent_ir import Add, BinOp, Branch, Const, Eq, Fail, Load, Loop, Program, Region, Store, Var

BRANCH = Program(
    (Region('control', 1, role='input'), Region('out', 3, role='output')),
    (),
    (
        Branch(Load('control', Const(0)),
               (Store('out', Const(0), Const(11)), Fail(201),
                Store('out', Const(1), Const(99))),
               (Store('out', Const(0), Const(22)),)),
        Store('out', Const(2), Const(77)),
    ),
    name='branch-conformance',
)

LOOP = Program(
    (Region('control', 2, role='input'), Region('out', 5, role='output')),
    (),
    (
        Branch(BinOp('gt_u', Load('control', Const(0)), Const(4)), (Fail(203),)),
        Loop('i', Load('control', Const(0)), (
            Store('out', Var('i'), Add(Var('i'), Const(10))),
            Branch(Eq(Var('i'), Load('control', Const(1))), (Fail(202),)),
        )),
        Store('out', Const(4), Const(77)),
    ),
    name='loop-conformance',
)

# Each row is (label, program, input regions, expected (status, full memory)).
# Control byte 255 is outside the loop index range and disables its failure.
CASES = (
    ('branch-unselected-failure', BRANCH, {'control': b'\x00'},
     (0, {'control': b'\x00', 'out': bytes((22, 0, 77))})),
    ('branch-selected-failure', BRANCH, {'control': b'\x01'},
     (201, {'control': b'\x01', 'out': bytes((11, 0, 0))})),
    ('loop-zero', LOOP, {'control': b'\x00\x00'},
     (0, {'control': b'\x00\x00', 'out': bytes((0, 0, 0, 0, 77))})),
    ('loop-one', LOOP, {'control': b'\x01\xff'},
     (0, {'control': b'\x01\xff', 'out': bytes((10, 0, 0, 0, 77))})),
    ('loop-maximum', LOOP, {'control': b'\x04\xff'},
     (0, {'control': b'\x04\xff', 'out': bytes((10, 11, 12, 13, 77))})),
    ('loop-partway-failure', LOOP, {'control': b'\x04\x01'},
     (202, {'control': b'\x04\x01', 'out': bytes((10, 11, 0, 0, 0))})),
    ('loop-above-maximum', LOOP, {'control': b'\x05\xff'},
     (203, {'control': b'\x05\xff', 'out': bytes(5)})),
)
