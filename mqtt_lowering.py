"""Lower Latent IR programs to MQTT session slots.

Three kinds of party own a program's input regions. The coordinator owns
private bytes, such as the current epoch. The worker owns private bytes,
such as a completion report or a Life board. Public inputs, such as the
order in which Life visits cells, are fixed and known to everyone. The
coordinator and the worker never see each other's bytes. The coordinator
lowers the program with its own bytes known and the worker's bytes unknown.
The worker only copies a fixed, public projection of its own bits into
client IDs. The broker compares client IDs and decides which effects
become visible.

Each worker byte has a declared domain. By default it is 0..255. A Life
board declares each cell to be 0 or 1, the same contract the reference
`life.step` enforces. A byte whose domain has one value is treated as that
constant.

Lowering has three steps.

1. Symbolic execution. A value that depends on worker data is a table over
   the joint values of the worker bytes it reads. A guard is a set of
   factors. Each factor names some worker bytes and the joint values still
   possible for them on the current path. Factors are merged only when an
   expression reads bytes from more than one of them.

   A branch on worker data splits the guard into the values that select
   `then`, the values that select `orelse`, and the values that are neither
   0 nor 1. A loop whose count depends on worker data is unrolled stage by
   stage. At stage i the guard splits into values whose count is i, which
   leave the loop, and values whose count is above i, which run the body
   again. Negative counts end with status 1. The bound on the number of
   stages comes from the program itself, for example from an earlier guard
   that fails above a maximum.

   A load from a constant region may use an index that depends on worker
   data. The result is a table lookup, as in a Life rule table. A store may
   write a value that depends on worker data. It becomes one effect per
   value the store can write, each guarded by the inputs that produce that
   value. The path does not fork, so later statements see the stored table.

   Every store and every final status becomes an effect with the guard that
   holds at that point.

2. Cubes. Each factor's set of joint values is split into disjoint cubes.
   A cube fixes an aligned bit prefix of each byte, of the form "the top k
   bits equal p". A byte that is free in a cube is read with the prefix its
   whole domain shares. For a Life cell that is 7 bits. A guard with
   several factors becomes the product of their cubes.

3. Slots. Each cube is a positive slot. The coordinator holds a clean
   session whose client ID is the slot number and the required bits. The
   worker connects once per slot with a clean session whose ID is the slot
   number and the same projection of its own bits. Mosquitto publishes the
   held session's Last Will, which is the effect, if and only if the IDs
   are equal. A guard that says one full-range byte is not equal to one
   value may instead use a negative slot. Both sessions are persistent, and
   Mosquitto 2.0.22 discards the will on an equal ID. The coordinator
   reclaims negative slots last, which publishes the will if it survived.

The worker visits slots in program order, so the effects that fire for an
input appear in the order that input's execution would produce them.
"""
from dataclasses import dataclass
from itertools import product
import sys
import threading

from latent_ir import BinOp, Branch, Const, Fail, Load, Store, Var
from latent_ir.ir import ERR_NEGATIVE_COUNT, ERR_NON_BOOLEAN, ERR_OUT_OF_BOUNDS, Loop, Set
from latent_ir.ir_interpreter import _binop, wrap

BACKEND = 'mqtt-session-takeover'
SCOPE = 'branch-loop-table-lowering-v3'
MAX_STAGES = 16
MAX_LITERAL_LOOP = 256
MAX_SLOTS = 4096
MAX_JOINT = 4096          # joint worker values one expression or factor may span
MAX_STORE_VALUES = 16     # values one store from worker data may write
FULL = frozenset(range(256))
OWNERS = ('coordinator', 'worker', 'public')


class UnsupportedProgram(ValueError):
    """The program uses a construct this lowering does not bind."""


@dataclass(frozen=True)
class Known:
    value: int
    coordinator: bool = False   # derived from coordinator data


class Sym:
    """A value that depends on worker bytes: a table over their joint values."""
    __slots__ = ('vars', 'table', 'coordinator')

    def __init__(self, vars_, table, coordinator=False):
        self.vars, self.table, self.coordinator = vars_, table, coordinator


@dataclass(frozen=True)
class Effect:
    kind: str                   # 'store' or 'status'
    target: tuple               # (region, index) for a store, () for status
    value: int
    guard: tuple                # factors: ((byte, ...), frozenset of joint values)
    stages: tuple               # loop stage numbers active at this effect


@dataclass(frozen=True)
class Slot:
    index: int
    mode: str                   # 'positive' or 'negative'
    reads: tuple                # ((region, index, bits), ...) public projection
    required: tuple             # bit strings, coordinator side only
    effect: Effect


class _Stop(Exception):
    def __init__(self, status):
        self.status = status


def blocks(values):
    """Split a set of byte values into disjoint aligned prefix blocks."""
    out = []

    def walk(prefix, bits):
        size = 1 << (8 - bits)
        start = prefix << (8 - bits)
        inside = sum(1 for v in range(start, start + size) if v in values)
        if inside == size:
            out.append(format(prefix, f'0{bits}b') if bits else '')
        elif inside:
            walk(prefix * 2, bits + 1)
            walk(prefix * 2 + 1, bits + 1)

    walk(0, 0)
    return out


def _cubes(rows, domains, memo):
    """Disjoint cubes for a set of joint values, one byte at a time.

    Two splits are tried at each byte and the smaller result is kept. The
    first groups values of the byte that leave the same possibilities for
    the remaining bytes. The second first takes out the possibilities that
    every value of the byte's domain shares, as cubes in which the byte is
    free, and then groups what is left. Groups are disjoint, so the cubes
    are disjoint.
    """
    width = len(domains)
    if width == 0:
        return [()] if rows else []
    key = (width, rows)
    if key in memo:
        return memo[key]
    rest = {}
    for row in rows:
        rest.setdefault(row[0], set()).add(row[1:])

    def grouped(residuals):
        groups = {}
        for value, remainder in residuals.items():
            if remainder:
                groups.setdefault(frozenset(remainder), set()).add(value)
        out = []
        for remainder, values in sorted(groups.items(), key=lambda g: min(g[1])):
            tails = _cubes(remainder, domains[1:], memo)
            for p in blocks(values):
                out += [(p,) + t for t in tails]
        return out

    best = grouped(rest)
    if len(domains[0]) > 1 and set(rest) == domains[0]:
        common = frozenset.intersection(*(frozenset(r) for r in rest.values()))
        if common and len(rest) > 1 and any(len(r) != len(common) for r in rest.values()):
            tails = _cubes(common, domains[1:], memo)
            shared = [(p,) + t for p in blocks(domains[0]) for t in tails]
            other = shared + grouped({v: r - common for v, r in rest.items()})
            if len(other) < len(best):
                best = other
    memo[key] = best
    return best


def cubes(variables, rows, domains=None):
    """Disjoint cubes for one factor, trying byte orders and keeping the smallest."""
    domains = domains or {}
    best = None
    n = len(variables)
    orders = [tuple(range(n))]
    if n > 1:
        orders.append(tuple(reversed(range(n))))
        for first in range(n):
            orders.append((first,) + tuple(k for k in range(n) if k != first))
    for order in dict.fromkeys(orders):
        found = _cubes(frozenset(tuple(r[k] for k in order) for r in rows),
                       tuple(domains.get(variables[k], FULL) for k in order), {})
        if best is None or len(found) < len(best[1]):
            best = (order, found)
    order, found = best
    out = []
    for cube in found:
        by_position = [None] * n
        for position, p in zip(order, cube):
            by_position[position] = p
        out.append(tuple(by_position))
    return out


def _domains(program, ownership, declared):
    """Declared domain of every worker byte. Default 0..255."""
    out = {}
    for r in program.regions:
        if ownership.get(r.name) != 'worker':
            continue
        given = (declared or {}).get(r.name, FULL)
        per_byte = given if isinstance(given, tuple) else (given,) * r.size
        if len(per_byte) != r.size:
            raise UnsupportedProgram(f'domain for {r.name!r} must give {r.size} byte sets')
        for index, values in enumerate(per_byte):
            values = frozenset(values)
            if not values or not values <= FULL:
                raise UnsupportedProgram(f'domain for {r.name!r}[{index}] must be bytes')
            out[(r.name, index)] = values
    return out


def _deep(fn):
    """Run fn on a thread with a large stack. Unrolled programs recurse deeply."""
    result = {}

    def target():
        try:
            result['value'] = fn()
        except BaseException as exc:           # re-raised on the calling thread
            result['error'] = exc

    old_limit, old_size = sys.getrecursionlimit(), threading.stack_size()
    sys.setrecursionlimit(max(old_limit, 200000))
    threading.stack_size(512 * 1024 * 1024)
    try:
        thread = threading.Thread(target=target)
        thread.start()
        thread.join()
    finally:
        threading.stack_size(old_size)
        sys.setrecursionlimit(old_limit)
    if 'error' in result:
        raise result['error']
    return result['value']


def effects(program, ownership, coordinator_inputs, *, public=None, domains=None):
    """Symbolically execute the program over the worker's unknown bytes."""
    return _deep(lambda: _effects(program, ownership, coordinator_inputs, public, domains))


def _effects(program, ownership, coordinator_inputs, public, domains):
    regions = {r.name: r for r in program.regions}
    for name, owner in ownership.items():
        if owner not in OWNERS or regions[name].role != 'input':
            raise UnsupportedProgram(f'{name!r} must be an input region owned by one party')
    for r in program.regions:
        if r.role == 'input' and r.name not in ownership:
            raise UnsupportedProgram(f'input region {r.name!r} has no owner')
    dom = _domains(program, ownership, domains)
    fixed = {}
    for name, owner in ownership.items():
        if owner in ('coordinator', 'public'):
            data = bytearray(regions[name].init or bytes(regions[name].size))
            given = (coordinator_inputs if owner == 'coordinator' else public or {}).get(name, b'')
            data[:len(given)] = given
            fixed[name] = bytes(data)
    memory0 = {r.name: tuple(Known(b) for b in (r.init or bytes(r.size)))
               for r in program.regions if r.name not in ownership}
    out = []

    # Tables over joint worker values -------------------------------------------------

    def joint(variables):
        size = 1
        for v in variables:
            size *= len(dom[v])
        if size > MAX_JOINT:
            raise UnsupportedProgram(
                f'an expression may span at most {MAX_JOINT} joint worker values')
        return product(*(sorted(dom[v]) for v in variables))

    def lookup(x, variables, row):
        if isinstance(x, Known):
            return x.value
        return x.table[tuple(row[variables.index(v)] for v in x.vars)]

    def make(variables, fn, coordinator):
        variables = tuple(sorted(variables))
        table = {row: fn(row) for row in joint(variables)}
        keep = []
        for k, v in enumerate(variables):     # drop bytes the value does not depend on
            others = {}
            if all(others.setdefault(row[:k] + row[k + 1:], val) == val
                   for row, val in table.items()):
                continue
            keep.append(k)
        if not keep:
            return Known(next(iter(table.values())), coordinator)
        if len(keep) < len(variables):
            table = {tuple(row[k] for k in keep): val for row, val in table.items()}
            variables = tuple(variables[k] for k in keep)
        return Sym(variables, table, coordinator)

    def apply(op, a, b):
        if isinstance(a, Known) and isinstance(b, Known):
            return Known(_binop(op, a.value, b.value), a.coordinator or b.coordinator)
        variables = tuple(sorted({v for x in (a, b) if isinstance(x, Sym) for v in x.vars}))
        return make(variables, lambda row: _binop(op, lookup(a, variables, row),
                                                  lookup(b, variables, row)),
                    a.coordinator or b.coordinator)

    def to_byte(x):
        if isinstance(x, Known):
            return Known(x.value & 0xFF, x.coordinator)
        return make(x.vars, lambda row: x.table[row] & 0xFF, x.coordinator)

    def tainted(x, flag):
        if isinstance(x, Known):
            return Known(x.value, x.coordinator or flag)
        return Sym(x.vars, x.table, x.coordinator or flag)

    # Guards ---------------------------------------------------------------------------

    def full_size(variables):
        size = 1
        for v in variables:
            size *= len(dom[v])
        return size

    def merged(guard, variables):
        """Join the factors that touch these bytes. Returns (bytes, rows, other factors)."""
        touching = [f for f in guard if set(f[0]) & set(variables)]
        others = tuple(f for f in guard if f not in touching)
        names = tuple(sorted({v for f in touching for v in f[0]} | set(variables)))
        rows = [()]
        order = []
        for fvars, frows in touching:
            rows = [r + fr for r in rows for fr in frows]
            order += fvars
            if len(rows) > MAX_JOINT:
                raise UnsupportedProgram(
                    f'a guard may span at most {MAX_JOINT} joint worker values')
        free = tuple(v for v in names if v not in order)
        if free:
            rows = [r + values for r in rows for values in joint(free)]
            order += free
            if len(rows) > MAX_JOINT:
                raise UnsupportedProgram(
                    f'a guard may span at most {MAX_JOINT} joint worker values')
        position = [order.index(v) for v in names]
        return names, [tuple(r[p] for p in position) for r in rows], others

    def restrict(guard, x, keep):
        """Narrow the guard to inputs where keep(value of x) holds. None if empty."""
        names, rows, others = merged(guard, x.vars)
        rows = frozenset(r for r in rows if keep(lookup(x, names, r)))
        if not rows:
            return None
        factors = others if len(rows) == full_size(names) else others + ((names, rows),)
        return tuple(sorted(factors))

    def values(guard, x):
        names, rows, _ = merged(guard, x.vars)
        return sorted({lookup(x, names, r) for r in rows})

    def emit(kind, target, value, guard, stages):
        out.append(Effect(kind, target, value, guard, stages))
        if len(out) > MAX_SLOTS:
            raise UnsupportedProgram('too many effects')

    # Evaluation -----------------------------------------------------------------------

    def evaluate(e, st):
        guard, memory, env = st
        if isinstance(e, Const):
            return Known(wrap(e.value))
        if isinstance(e, Var):
            return env[e.name]
        if isinstance(e, Load):
            i = evaluate(e.index, st)
            region = regions[e.region]
            if isinstance(i, Sym):
                if region.role != 'const':
                    raise UnsupportedProgram(
                        'a load index may depend on worker data only for a constant region')
                data = region.init or bytes(region.size)
                if any((v & 0xFFFFFFFF) >= region.size for v in i.table.values()):
                    raise UnsupportedProgram('a data-dependent load index may be out of bounds')
                return make(i.vars, lambda row: data[i.table[row] & 0xFFFFFFFF], i.coordinator)
            index = i.value & 0xFFFFFFFF
            if index >= region.size:
                raise _Stop(ERR_OUT_OF_BOUNDS)
            owner = ownership.get(e.region)
            if owner == 'worker':
                byte = (e.region, index)
                if len(dom[byte]) == 1:
                    return Known(next(iter(dom[byte])), i.coordinator)
                return Sym((byte,), {(x,): x for x in dom[byte]}, i.coordinator)
            if owner in ('coordinator', 'public'):
                return Known(fixed[e.region][index], owner == 'coordinator' or i.coordinator)
            return tainted(memory[e.region][index], i.coordinator)
        if isinstance(e, BinOp):
            return apply(e.op, evaluate(e.left, st), evaluate(e.right, st))
        raise UnsupportedProgram(f'unsupported expression {type(e).__name__}')

    def run(stmts, st, stages, k):
        """Continuation-passing execution of one statement list."""
        if not stmts:
            return k(st)
        stmt, rest = stmts[0], stmts[1:]
        guard, memory, env = st
        nxt = lambda s: run(rest, s, stages, k)
        try:
            if isinstance(stmt, Set):
                env = dict(env)
                env[stmt.var] = evaluate(stmt.value, st)
                return nxt((guard, memory, env))
            if isinstance(stmt, Store):
                if stmt.region in ownership:
                    raise UnsupportedProgram('stores must target output or scratch regions')
                i = evaluate(stmt.index, st)
                if not isinstance(i, Known):
                    raise UnsupportedProgram('a store index may not depend on worker data')
                index = i.value & 0xFFFFFFFF
                if index >= regions[stmt.region].size:
                    raise _Stop(ERR_OUT_OF_BOUNDS)
                current = memory[stmt.region][index]
                v = to_byte(evaluate(stmt.value, st))
                if isinstance(v, Known):
                    if not (isinstance(current, Known) and not current.coordinator
                            and not v.coordinator and current.value == v.value):
                        emit('store', (stmt.region, index), v.value, guard, stages)
                else:
                    written = values(guard, v)
                    if len(written) > MAX_STORE_VALUES:
                        raise UnsupportedProgram(
                            f'a stored value from worker data may take at most '
                            f'{MAX_STORE_VALUES} values')
                    for value in written:
                        if (isinstance(current, Known) and not current.coordinator
                                and current.value == value):
                            continue
                        emit('store', (stmt.region, index), value,
                             restrict(guard, v, lambda x, value=value: x == value), stages)
                cells = list(memory[stmt.region])
                cells[index] = tainted(v, i.coordinator)
                memory = dict(memory)
                memory[stmt.region] = tuple(cells)
                return nxt((guard, memory, env))
            if isinstance(stmt, Fail):
                raise _Stop(stmt.code)
            if isinstance(stmt, Branch):
                c = evaluate(stmt.cond, st)
                if isinstance(c, Known):
                    if c.coordinator:
                        raise UnsupportedProgram('branch decided by coordinator data alone')
                    if c.value not in (0, 1):
                        raise _Stop(ERR_NON_BOOLEAN)
                    return run((stmt.then if c.value else stmt.orelse) + rest, st, stages, k)
                for keep, arm in ((lambda x: x == 1, stmt.then), (lambda x: x == 0, stmt.orelse),
                                  (lambda x: x not in (0, 1), None)):
                    g = restrict(guard, c, keep)
                    if g is None:
                        continue
                    if arm is None:
                        emit('status', (), ERR_NON_BOOLEAN, g, stages)
                    else:
                        run(arm + rest, (g, memory, env), stages, k)
                return None
            if isinstance(stmt, Loop):
                n = evaluate(stmt.count, st)
                if isinstance(n, Known):
                    if n.coordinator:
                        raise UnsupportedProgram('loop count decided by coordinator data alone')
                    if n.value < 0:
                        raise _Stop(ERR_NEGATIVE_COUNT)
                    if n.value > MAX_LITERAL_LOOP:
                        raise UnsupportedProgram('literal loop count above the limit')
                    return stage_known(stmt, n.value, 0, st, stages, nxt)
                g = restrict(guard, n, lambda x: x < 0)
                if g is not None:
                    emit('status', (), ERR_NEGATIVE_COUNT, g, stages)
                g = restrict(guard, n, lambda x: x >= 0)
                if g is None:
                    return None
                if max(values(g, n)) > MAX_STAGES:
                    raise UnsupportedProgram(
                        f'loop count may exceed {MAX_STAGES}; guard it with an earlier branch')
                return stage_worker(stmt, n, 0, (g, memory, env), stages, nxt)
            raise UnsupportedProgram(f'unsupported statement {type(stmt).__name__}')
        except _Stop as stop:
            emit('status', (), stop.status, guard, stages)
            return None

    def stage_known(stmt, count, i, st, stages, after):
        if i == count:
            return after(st)
        guard, memory, env = st
        env = dict(env)
        env[stmt.var] = Known(i)
        return run(stmt.body, (guard, memory, env), stages + (i,),
                   lambda s: stage_known(stmt, count, i + 1, _drop(s, stmt.var), stages, after))

    def stage_worker(stmt, n, i, st, stages, after):
        """The guard in st already holds only counts of at least i."""
        guard, memory, env = st
        g = restrict(guard, n, lambda x: x == i)
        if g is not None:
            after((g, memory, env))
        g = restrict(guard, n, lambda x: x > i)
        if g is None:
            return None
        env = dict(env)
        env[stmt.var] = Known(i)
        return run(stmt.body, (g, memory, env), stages + (i,),
                   lambda s: stage_worker(stmt, n, i + 1, _drop(s, stmt.var), stages, after))

    def _drop(st, var):
        guard, memory, env = st
        env = dict(env)
        env.pop(var, None)
        return guard, memory, env

    def finish(st):
        emit('status', (), 0, st[0], ())

    run(program.body, ((), memory0, {name: Known(0) for name in program.locals}), (), finish)
    return tuple(out)


def _co_fire(a, b):
    """True if some input satisfies both guards."""
    rows_a = {f[0]: f[1] for f in a.guard}
    rows_b = {f[0]: f[1] for f in b.guard}
    for va, ra in rows_a.items():
        for vb, rb in rows_b.items():
            shared = [v for v in va if v in vb]
            if not shared:
                continue
            pa = {tuple(r[va.index(v)] for v in shared) for r in ra}
            pb = {tuple(r[vb.index(v)] for v in shared) for r in rb}
            if not pa & pb:
                return False
    return True


def _single_not_equal(effect):
    """The guard is one full-range byte that differs from exactly one value."""
    if len(effect.guard) != 1:
        return None
    variables, rows = effect.guard[0]
    if len(variables) != 1 or len(rows) != 255 or not all(r[0] in FULL for r in rows):
        return None
    missing, = FULL - {r[0] for r in rows}
    return variables[0], missing


def slots(program, ownership, coordinator_inputs, *, allow_negative=True, public=None,
          domains=None):
    """Turn effects into slots. The order of slots is program order."""
    found = effects(program, ownership, coordinator_inputs, public=public, domains=domains)
    byte_domains = _domains(program, ownership, domains)
    negative = [False] * len(found)
    if allow_negative:
        for k in range(len(found) - 1, -1, -1):
            if _single_not_equal(found[k]) is None:
                continue
            negative[k] = all(negative[j] for j in range(k + 1, len(found))
                              if _co_fire(found[k], found[j]))
    result = []
    for effect, neg in zip(found, negative):
        if neg:
            byte, missing = _single_not_equal(effect)
            result.append(Slot(len(result), 'negative', ((byte[0], byte[1], 8),),
                               (format(missing, '08b'),), effect))
            continue
        options = [[tuple(zip(variables, cube)) for cube in cubes(variables, rows, byte_domains)]
                   for variables, rows in effect.guard]
        for combination in product(*options):
            pairs = [pair for part in combination for pair in part]
            reads = tuple((b[0], b[1], len(p)) for b, p in pairs)
            result.append(Slot(len(result), 'positive', reads,
                               tuple(p for _, p in pairs), effect))
        if len(result) > MAX_SLOTS:
            raise UnsupportedProgram('too many slots')
    return tuple(result)


def layout(found):
    return tuple((s.mode, s.reads) for s in found)


def public_plan(program, ownership, *, public=None, domains=None):
    """The part of the plan the worker needs: slot modes and bit projections.

    It must not depend on coordinator data. That is checked by lowering with
    every byte value 0..255 in all coordinator bytes and comparing layouts.
    """
    shapes = set()
    for fill in range(256):
        placeholder = {r.name: bytes([fill]) * r.size for r in program.regions
                       if ownership.get(r.name) == 'coordinator'}
        shapes.add(layout(slots(program, ownership, placeholder, public=public,
                                domains=domains)))
        if not placeholder:
            break
    if len(shapes) != 1:
        raise UnsupportedProgram('slot layout depends on coordinator data')
    return shapes.pop()


def project(inputs, reads):
    return tuple(format(inputs[region][index], '08b')[:bits] for region, index, bits in reads)


def client_id(prefix, number, bitstrings):
    return f'{prefix}/s{number}/' + ('.'.join(bitstrings) if bitstrings else 'u')


def topic(prefix, effect):
    if effect.kind == 'status':
        return f'{prefix}/status'
    region, index = effect.target
    return f'{prefix}/mem/{region}/{index}'


def payload(effect):
    return str(effect.value).encode('ascii')
