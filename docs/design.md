# Design notes

## Acceptance criterion

The target must supply the inventory and execute the witness program. The
test process may start the broker, give each participant its own inputs,
and read the result at the end. It may not evaluate a condition that
combines both participants' data. It may not choose the next packet based
on an intermediate result. It may not decide how many loop iterations run.
No scripting interface, plugin or handler written for the witness counts.

## Where the computation resides

The work is split three ways.

The coordinator does partial evaluation with its own data and the public
data. It walks the program, forks at every branch that depends on worker
data, and unrolls loops whose count depends on worker data. Each point in
the program gets a guard, a set of joint values still possible for the
worker bytes it depends on. The coordinator never sees a worker byte.

The worker copies a fixed projection of its bits into client IDs, one per
slot, in the order the public layout gives. It never sees a coordinator
byte and never tests a value.

The broker compares client IDs and decides which wills become visible. It
is the only component that holds both participants' data at once. Selection
between arms, suppression of an unselected `FAIL`, survival of writes
before a selected `FAIL`, the number of loop stages that take effect, the
stop after a failure partway through, and the next state of every Life
cell all happen in its session takeover logic.

The broker's designers built session takeover to handle reconnecting
clients. They did not build a comparator. The comparator is a composition
of takeover, Last Will and retained messages.

## From program to slots

Each worker byte has a declared domain. By default it is 0 through 255. A
Life board declares each cell to be 0 or 1. A byte whose domain has one
value, such as the padding cell of the padded Life board, is treated as
that constant.

Symbolic execution evaluates expressions with the reference interpreter's
own operators. A value that depends on worker data is a table over the
joint values of the worker bytes it reads. A guard is a set of factors.
Each factor names some worker bytes and the joint values still possible
for them on the current path. Factors are merged only when an expression
reads bytes from more than one of them.

A branch on worker data splits the guard three ways. Values whose result
is 1 go to `then`. Values whose result is 0 go to `orelse`. Any other value
ends the path with status 2, as the language requires.

A loop whose count depends on worker data is unrolled. Values with a
negative count end with status 1. At stage i, values whose count is i
leave the loop and continue after it. Values whose count is above i run
the body with index i. The body may fork further. If any value could need
more than 16 stages, the program is rejected. In practice the bound comes
from an earlier guard in the program, such as the `LOOP` fixture's failure
above 4.

A load from a constant region may use an index that depends on worker
data. The result is a table lookup, as in the Life rule table. A store may
write a value that depends on worker data. It becomes one effect per value
the store can write, each guarded by the inputs that produce that value.
The path does not fork, so later statements see the stored table. This is
how the second Life generation reads the middle board.

Every store and every final status becomes an effect, with the guard that
holds at that point. Effects are listed in depth-first program order.

Each factor's set of joint values is split into disjoint cubes. A cube
fixes an aligned bit prefix of each byte, of the form "the top k bits
equal p". A byte that is free in a cube is read with the prefix its whole
domain shares. For a Life cell that is 7 bits. The split works one byte at
a time. It groups values of the byte that leave the same possibilities for
the remaining bytes, and it tries first taking out the possibilities that
every value of the byte shares. It keeps the smaller result and tries
several byte orders. A guard with several factors becomes the product of
their cubes. Each cube combination is a positive slot.

## Not-equal slots

A guard that says one byte differs from one value can use a single slot in
place of eight prefix blocks. Both the coordinator's and the worker's
sessions are persistent. An equal ID makes Mosquitto 2.0.22 discard the
will. After the worker finishes, the coordinator reclaims every not-equal
slot with a clean session, which publishes the will if it survived. The
coordinator does not read the outcome.

These slots fire after all positive slots. The lowering only uses one when
every later effect that could fire for the same input is also a not-equal
slot. That keeps the order of visible effects equal to program order.

The MQTT 3.1.1 standard does not settle whether a persistent takeover
publishes the old will. Mosquitto's choice is in `src/handle_connect.c`,
lines 193 to 203. The acceptance suite shows that the results depend on it,
and that a positive-only realization gives the same results. For the
publication gate that realization needs 27 slots in place of 13.

## Game of Life

The Life witnesses keep the language's contract. The worker owns the
board, and each cell is declared to be 0 or 1. The visiting order is
public. The rule and the stencil are constant regions of the program. The
coordinator holds no private Life data. The one-generation programs are the
vendored `latent_ir.life` programs in both formulations, unchanged. The
padded formulation points outside neighbors at a zero padding cell. The
branch formulation marks them and uses a `BRANCH` to supply 0. That
`BRANCH` depends only on the constant stencil, so it is decided during
lowering and adds no slots. Both formulations lower to the same 391
slots.

The cell loop and the neighbor loop have literal counts. The coordinator
unrolls them without forking. The key for one cell is a table over the
nine cells it reads. The rule lookup is a table over the same cells. The
store becomes one effect that writes 1 and one that writes 0. Each is
guarded by the neighborhoods that give that value, and the lowering splits
each guard into cubes. Every neighborhood falls in exactly one cube, so
exactly one slot fires per cell for every board. A center cell has 512
neighborhoods and needs 84 cubes for live and 106 for dead, 190 in all. An
edge cell reads six real cells and needs 40. A corner cell reads four and
needs 10.

The two-generation program writes the first generation to a scratch board
and reads it for the second. Each middle cell is a table over the input
board. Each output cell is a lookup over nine middle cells, so it becomes
a table over all nine input cells. The lowering composes these tables. It
does not ask the broker for intermediate results. The middle board needs
the same 390 slots as one generation. The output board needs 1,153. The
center output cell needs 176 and each corner 75 to 80. Most output slots
read all nine input cells.

The test process never sees a cell value. The broker decides, cell by
cell, which slot's client ID matches the worker's, and the observer reads
the retained board at the end.

No Life slot is a not-equal slot. Life uses three bound entries: the
retained will, the will on clean takeover, and the clean disconnect. It
does not depend on the broker-specific discard.

## Ordering without timing

Every effect is published before the broker sends CONNACK to the
connection that caused it. Mosquitto handles the takeover, sends the will,
and answers the new client in one pass through `connect__on_authorised`.
The test process waits for each CONNACK before the next step. No sleep or
timeout is involved. A will triggered by a dropped socket would race with
the observer. That candidate was rejected for this reason.

## Cost

| Witness | Slots | Trace entries per run |
|---|---:|---:|
| `BRANCH` fixture | 12 | 37 |
| Publication gate | 13 (2 not-equal) | 40 |
| Count capture | 19 | 58 |
| `LOOP` fixture | 113 | 340 |
| Life, one generation, either formulation | 391 | 1,174 |
| Life, two generations | 1,544 | 4,633 |

Slot count grows with the number of distinct paths and with the number of
cubes per guard. Path count can grow exponentially with branch nesting and
with the loop bound. Every input runs every slot, so the cost is set by the
bound, not by the actual count. Lowering one Life generation takes under a
second. Lowering two takes several seconds, once per process. The
acceptance report records measured lowering and verification time.

## Limits lifted in this version

The previous version allowed a condition to depend on one worker byte. A
condition, loop count, table index or stored value may now depend on
several worker bytes, up to 4,096 joint values. A load from a constant
region may now use an index that depends on worker data. A store may now
write a value that depends on worker data, up to 16 values. Worker bytes
may now declare a domain smaller than 0 through 255. These changes are what
Life needs. The slot layouts of the earlier witnesses are unchanged, and a
unit test checks that.

## Limits that remain

A test between two full-range worker bytes, such as "byte a equals byte
b", spans 65,536 joint values and is rejected. A stored value that may
take more than 16 values is rejected. A will's topic is fixed by the
coordinator, so a store index may not depend on worker data. A load from a
mutable region may not use an index that depends on worker data. A program
may use at most 4,096 slots. Each of these would mean one slot per possible
value. Life on a larger board, or for more generations, would exceed the
slot limit.

## Relation to defense

Client ID takeover is a known weakness in MQTT deployments, usually
discussed as session hijacking. This example shows that the same behavior
is also a channel for computation that no participant performs, including
bounded iteration and a full Life generation. That is relevant to designs
that try to make such channels expensive to find and use. Nothing here
establishes a hardness result.
