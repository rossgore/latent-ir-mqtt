# latent-ir-mqtt

This repository is a companion to the Latent IR repository, the standalone
language for structured programs with bounded `LOOP`, Boolean `BRANCH`, and
`FAIL`. It asks one question. Can an unmodified coordination protocol,
using behavior it already has, execute data-dependent Latent IR programs
that no single participant evaluates?

The target is an MQTT broker, Eclipse Mosquitto 2.0.22. MQTT is a
publish-subscribe protocol for telemetry and device coordination. It has no
scripting interface, no arithmetic commands, and no conditional commands.
The broker runs with a stock configuration. No plugin, bridge, ACL file, or
custom message handler is used.

The witnesses are the standalone `BRANCH` and `LOOP` fixtures, a count
capture, a publication gate, and Conway's Game of Life. Life runs at three
scales. On 3x3 boards it checks every board for one generation in both
formulations and for two generations in one program. On 6x6 boards it runs
one generation in one shot on named patterns and random boards. For
arbitrary W x H boards, a single-cell neighborhood kernel lowers to a fixed
85 slots independent of board size and steps a 10x10 glider and beacon
board across 8 generations and a non-square 12x8 board.

## Why a coordination protocol

A target that already exposes a programming interface, such as a database
with scripting, shows little about latent computation. Any result can be
explained as use of the intended interface. A coordination protocol is a
harder case. Its job is to route messages and track who is connected. If a
verified computation can be composed from that behavior, the computation
resides in the protocol's state machine, not in a feature built for it.

## The mechanism

Two MQTT behaviors do the work.

Every MQTT client may register a Last Will. The broker publishes it if the
client goes away without a clean `DISCONNECT`. A client ID can be connected
only once. When a second client connects with an ID that is already in use,
the broker closes the first connection. This is session takeover. The
broker then publishes the first client's Last Will before it answers the
new connection.

There is one exception, and it departs from the MQTT 3.1.1 standard. If
both the old and the new session are persistent, Mosquitto 2.0.22 discards
the will without publishing it. Read directly, the standard requires the
broker to publish it, because only a `DISCONNECT` packet may delete a will.
Mosquitto's own test expects the discard, so the choice is deliberate. It is
specific to this broker. The backend uses it for not-equal tests, and the
acceptance suite shows that the results break when it is removed. The Life
witnesses do not use it.

So a held session is a comparator with a stored effect. Its will fires if
and only if another client presents the same ID. A retained will is a
memory cell that a later reader sees.

## Who knows what

The program's input regions are split among three owners. The coordinator
owns private bytes, such as the current epoch. The worker owns private
bytes, such as a loop count, the epoch tag on its completion report, or a
Life board. Public inputs, such as the order in which Life visits cells,
are fixed and known to everyone. Neither private party receives the other's
bytes.

The coordinator lowers the program with its own bytes and the public bytes
known. It holds one session per effect slot. The session's client ID is the
slot number and the bit pattern that selects the effect. Its will is the
effect, a retained publish to a memory topic or to the status topic.

The worker receives only the slot layout. For each slot the layout says
which leading bits of which worker bytes to copy, for example the top three
bits of the count byte. The worker copies those bits into a client ID and
connects. It applies no test and no arithmetic to its data. The layout is
checked to be the same for every coordinator value, so it reveals nothing
about the coordinator's data.

The broker is the only place where both parties' data meet. Its client ID
lookup decides which wills become visible. An observer then subscribes once
and reads the retained results.

## Programs as text

Every witness is also written as Latent IR text in `programs/`. A `.lir`
file holds one program. This is the standalone `LOOP` fixture, from
`programs/loop.lir`.

```
program "loop-conformance"

input control[2]
output out[5]

branch control[0] >u 4 {
  fail 203
}
loop i count control[0] {
  out[i] = i + 10
  branch i == control[1] {
    fail 202
  }
}
out[4] = 77
```

The parser in `latent_ir/text.py` turns this text into the program object
that the interpreter and the lowering already accept. `run_lir.py` then
lowers it to session slots, runs it on a broker, and compares the result
with the reference interpreter. Each input region is assigned to its owner
on the command line.

```
python3 -m latent_ir.text run programs/loop.lir --input control=4,1
python3 run_lir.py programs/loop.lir --worker control=4,1
python3 run_lir.py programs/publication-gate.lir \
    --coordinator epoch=5 --worker completion=5,1
```

The second command lowers the program to 113 slots. The first two commands
report status 202 and output `[10, 11, 0, 0, 0]`. `run_lir.py` accepts any
`.lir` program within the limits listed at the end of this file. The
acceptance suite still builds its programs in Python. The unit tests check
that each file parses to the same program. The full syntax is in
[docs/text-syntax.md](docs/text-syntax.md).

## How LOOP works

The coordinator unrolls a loop into stages, up to a bound the program
itself states. The `LOOP` fixture fails with status 203 when the count is
above 4, so the lowering builds four stages. Stage i runs for count values
above i. Its effects are guarded by those values and by the failure point
not having been reached.

Each guard is a set of values, such as "count is 2, 3 or 4" or "failure
index is not 0 or 1". The coordinator splits each set into aligned
bit-prefix blocks. For example, the values 5 through 255 become the blocks
`00000100`, `0000011`, `00001`, `0001`, `001`, `01` and `1`. The blocks do
not overlap, so for any input at most one slot per effect fires.

The worker visits slots in program order. For any input, the effects that
fire are exactly those on that input's execution path, in that path's
order. The same packet schedule runs for every count and failure point.
The host never decides how many iterations run or when to stop.

## How Life works

The whole-board Life programs are the language's own. The one-generation
programs for 3x3 and 6x6 come unchanged from `latent_ir.life`. A cell loop
visits cells in the public order. A neighbor loop builds a 9-bit key from
the cell and its eight neighbors through the constant stencil table. The
rule table maps the key to the next state. The two-generation 3x3 program
in `witnesses.py` runs the same body twice, from the board to a middle
board and from the middle board to the output.

The worker owns the board. Each cell is declared to be 0 or 1, the same
contract the reference `life.step` enforces. The coordinator holds no
private Life data. Both loops have literal counts, so the coordinator
unrolls them without forking. The rule lookup is a table over the joint
values of the cells it reads. Because output and scratch regions start at
0, writes that store 0 to an untouched byte are omitted. For each output
cell, the coordinator groups the neighborhoods that give a live cell into
disjoint cubes. Each cube is one positive slot whose will writes 1 to that
cell. A free cell is read with 7 bits, the prefix that 0 and 1 share.

The broker resolves every cell. One 3x3 generation needs 181 slots. The
center cell needs 84, each edge cell 20, and each corner cell 4, plus one
status slot. Two 3x3 generations need 683 slots (180 for the middle board,
502 for the output board, and one status slot). One 6x6 generation needs
1,681 slots in one shot.

For arbitrary W x H boards, `witnesses.py` defines a single-cell
neighborhood kernel (`life-cell-kernel`). It takes 9 binary input cells and
writes 1 output cell. It lowers to a constant 85 slots (84 cell slots plus
one status slot), independent of board dimensions. Any W x H board steps
one generation by applying that fixed 85-slot schedule to each cell's 3x3
neighborhood. For multi-generation stepping on large boards, generation
t+1's worker feeds the raw retained bytes published by the broker at
generation t into the next round's fixed schedule without evaluating any
Life rule. No Life slot uses the broker-specific discard.

## What is verified

The acceptance suite runs against fresh, unmodified brokers. Inputs are
split across the brokers, one process per broker. It runs the following
checks.

It re-verifies the bound inventory entries in isolation on every broker,
200 times each, before any witness runs. It reads each broker's version
from its own `$SYS/broker/version` topic and requires Mosquitto 2.0.22.

It runs the standalone Latent IR `BRANCH` fixture unchanged. Control byte 0
gives status 0 and output `[22, 0, 77]`. The unselected arm's write and
`FAIL` have no effect. Control byte 1 gives status 201 and `[11, 0, 0]`.
The write before `FAIL` survives and later writes do not happen. All 256
control values match the reference interpreter with one schedule.

It runs the standalone `LOOP` fixture unchanged.

| Case | Count, failure index | Status | Output |
|---|---|---:|---|
| Zero | 0, 0 | 0 | `[0, 0, 0, 0, 77]` |
| One | 1, none | 0 | `[10, 0, 0, 0, 77]` |
| Maximum | 4, none | 0 | `[10, 11, 12, 13, 77]` |
| Failure partway | 4, 1 | 202 | `[10, 11, 0, 0, 0]` |
| Above maximum | 5, none | 203 | `[0, 0, 0, 0, 0]` |

A grid of 72 count and failure-point combinations also matches the
reference interpreter, with one schedule shape for all of them.

It runs a count-capture witness. The loop count is computed from a worker
byte and then changed inside the body. The change does not add iterations.
Counts below zero give status 1. All 256 byte values match the reference.

It runs a protocol witness, the publication gate. A result is published
only when the worker's tag equals the coordinator's epoch and the done flag
is 1. A stale completion is refused with audit value 1 and status 201. A
current but unfinished completion is refused with audit value 2 and status
202. All 48 combinations in a small domain match the reference, three
times over, with one schedule shape. The stale case uses the
broker-specific discard behavior.

It runs mutation controls. If either party uses a clean session where the
broker-specific discard is needed, 12 gate inputs give wrong results. If
the final loop stage is dropped, 5 loop inputs give wrong results. It also
checks one equivalence. Replacing the not-equal slots with positive prefix
blocks gives the same results, so the broker-specific behavior is a
cheaper realization, not the only one.

It runs one 3x3 Life generation on all 512 boards in both formulations, and
two 3x3 generations on all 512 boards in one shot. Each matches the
reference interpreter with one schedule shape. The report records the
blinker, the block, the all-dead board and the all-live board.

| Pattern | Board | One generation | Two generations |
|---|---|---|---|
| Blinker | `000111000` | `010010010` | `000111000` |
| Block | `110110000` | `110110000` | `110110000` |
| All dead | `000000000` | `000000000` | `000000000` |
| All live | `111111111` | `101000101` | `000000000` |

It runs two Life mutations on all 512 boards in both 3x3 formulations. The
first gives the coordinator a rule table with one entry flipped, the entry
that keeps a blinker's center alive. The second makes the worker read the
next cell in place of the current one. Each mutation must change some
results, and every result must equal what the fault predicts when the
reference interpreter runs it.

It runs one 6x6 Life generation in one shot (1,681 slots) on five named
patterns (glider, toad, beacon, loaf, boat) plus 20 seeded random boards.
All 25 boards match the reference interpreter with one schedule shape.

It runs the 85-slot single-cell neighborhood kernel on all 512 possible
3x3 neighborhoods, then uses it to step a 10x10 board (glider plus
period-2 beacon) across 8 generations (800 broker cell runs) and a
non-square 12x8 board (96 cells) for one generation. The glider translates
by (+2, +2) and the beacon completes four full oscillation cycles. The
acceptance output prints ASCII board frames from the broker's retained
state, and the report records every frame.

It checks that nine unsupported programs are rejected before any packet
is sent.

The unit tests in `tests/` replay the slot semantics without a broker. They
check that every file in `programs/` parses to the program the suite runs,
that printed programs parse back unchanged, and that malformed text is
rejected with its line and column. For the lowering, they
cover every count byte for `LOOP`, every tag byte for the gate, every 3x3
board for one and two generations, the 6x6 named and random boards, all
512 neighborhoods for the single-cell kernel, and arbitrary W x H stepping
on 10x10 and 12x8 boards. They check that cubes are disjoint and cover
exactly the values they stand for, that each live cell is written by one
slot and each dead cell by none, and that the slot counts of the earlier
witnesses are unchanged.

## Running it

The Docker setup uses Compose. Four brokers run the official
`eclipse-mosquitto:2.0.22` image, pinned by digest and not modified. Each
mounts `docker/mosquitto.conf` read-only. The harness is a separate
`python:3.12-slim` image, also pinned by digest. Its build runs the unit
tests, so it does not build if they fail. All containers share an internal
network with no route to the host or the internet.

```
mkdir -p out
docker compose build
docker compose up --abort-on-container-exit --exit-code-from harness
docker compose down
```

The brokers log every connection, so their output is hidden and the
terminal shows only the harness. To read a broker's log before `down`, run
`docker compose logs broker1`. The Compose file raises the open-file limit,
because the coordinator holds one connection per slot.

The report is written to `out/acceptance_report.json`. On Linux the `out`
folder must be writable by the harness user, uid 10001. The GitHub workflow
in `.github/workflows/acceptance.yml` runs these steps on every push and
keeps the report.

To run without Docker, put a Mosquitto 2.0.22 binary on `PATH` or set
`MOSQUITTO` to its path, then run the following from the repository root.

```
python3 -m unittest discover -s tests -t .
python3 run_acceptance.py --suite all --workers 2
```

The one-shot 6x6 program holds 1,681 connections at once. If `ulimit -n`
prints a smaller number, run `ulimit -n 8192` in the same shell first.

The suite starts its own brokers on loopback ports. `--suite core` runs
the fixtures and the gate. `--suite life` runs Life. `--workers` sets the
number of brokers and processes. To use running brokers, set
`MQTT_BROKERS` to a list such as `broker1:1883,broker2:1883`.

The suite writes `acceptance_report.json` with probe counts, slot counts,
trace sizes, measured lowering and verification time, per-case results,
ASCII board frames, and rejection reasons. On a two-core machine with two
brokers, the full suite took 299 seconds. That includes all 512 3x3 boards
for one and two generations (21 s and 62 s), 25 6x6 boards (8 s), all 512
kernel neighborhoods (16 s), 8 generations of the 10x10 board (25 s), and
the 12x8 board (3 s). The Docker setup with four brokers took 705 seconds on
a two-core machine.

## Files

| File | Contents |
|---|---|
| `mqtt_lowering.py` | Symbolic execution, loop unrolling, table lookups, cubes and slot assignment |
| `parties.py` | Coordinator, worker and observer, each with only its own inputs |
| `mqtt_wire.py` | A minimal MQTT 3.1.1 client with no dependencies |
| `broker.py` | Starts isolated brokers on loopback ports, or connects to listed ones |
| `witnesses.py` | The publication gate, count capture, 3x3 and 6x6 Life, and the single-cell kernel |
| `programs/` | The witnesses as Latent IR text |
| `latent_ir/text.py` | The text parser and printer. The same file is in latent-ir-redis |
| `run_lir.py` | Lowers one `.lir` program and runs it on a broker |
| `inventory.json` | The frozen inventory with rejected and deferred candidates |
| `run_acceptance.py` | The acceptance suite |
| `Dockerfile`, `compose.yaml`, `docker/mosquitto.conf` | The harness image and the broker services |
| `latent_ir/` except `text.py`, `examples/control_flow_conformance.py` | Unchanged copies from Latent IR, with hashes in `VENDORED_LATENT_IR.sha256` |
| `docs/text-syntax.md` | The text syntax |
| `docs/design.md` | Where the computation resides, its cost and its limits |

## Limits

A condition, loop count, table index or stored value may depend on several
worker bytes, up to 4,096 joint values. A Life neighborhood is 512. Two
full-range bytes are 65,536, so a test such as "byte a equals byte b" is
still rejected. A stored value from worker data may take at most 16
values. Store indices may not depend on worker data. A load index may
depend on worker data only for a constant region. Worker-dependent loop
counts must be bounded by the program at 16 or fewer stages, and literal
loop counts at 256 or fewer iterations. A condition or count decided by
coordinator data alone is rejected, as is any program whose slot layout
would differ between coordinator values.

The number of slots grows with the number of distinct paths and with the
number of cubes per guard. The schedule runs every slot for every input,
so work scales with the bound, not with the actual count. A single program
may use at most 4,096 slots. One-shot whole-board Life fits up to 8x8
(3,521 slots). Larger or non-square boards run through the 85-slot
single-cell kernel, which has constant slot count independent of board
size.

The not-equal discard is specific to Mosquitto 2.0.22. Other brokers may
differ, and the suite will show it.

All participants are driven by one test process per broker in a fixed
order. The separation of data is enforced by the code structure and
checked by the schedule-shape test. It is not a security boundary.

The inventory was chosen by the authors from the MQTT specification and
the broker source. It is not the output of an automated search, and
discovery time is not measured. Nothing here establishes how hard such
compositions are to find in general.
