"""Three protocol participants. Each sees only its own data.

The coordinator receives the program, the public inputs and its own input
regions. The worker receives the public slot layout and its own input
regions. The observer receives neither and reads retained messages once,
after the schedule ends.

Every participant appends to a shared trace. A trace entry records the
party, packet kind, slot number, session mode and projection widths. It
does not record client IDs or payloads, so traces from different inputs can
be compared for shape.

A broker address is a (host, port) pair or a loopback port number.
"""
from mqtt_lowering import client_id, layout, payload, project, public_plan, slots, topic
from mqtt_wire import Client, parse_publish

# Faults that must change some result, and one alternative that must not.
# The Life faults are run_acceptance.LIFE_MUTATIONS. `rule-entry-flip` is a
# different program given to the coordinator. `worker-cell-shift` is here.
MUTATIONS = ('worker-negative-clean', 'coordinator-negative-clean', 'drop-final-loop-stage',
             'worker-cell-shift')
EQUIVALENT = ('positive-only-gate',)

_CACHE = {}


def _key(mapping):
    return tuple(sorted((k, bytes(v)) for k, v in (mapping or {}).items()))


def _domain_key(domains):
    if not domains:
        return ()
    return tuple(sorted((k, tuple(tuple(sorted(s)) for s in v) if isinstance(v, tuple)
                         else tuple(sorted(v))) for k, v in domains.items()))


def lowered_slots(program, ownership, coordinator_inputs, *, allow_negative=True,
                  public=None, domains=None):
    """Slots for one coordinator view. Cached because Life lowering takes seconds."""
    key = ('slots', id(program), _key(coordinator_inputs), allow_negative, _key(public),
           _domain_key(domains), tuple(sorted(ownership.items())))
    if key not in _CACHE:
        found = slots(program, ownership, coordinator_inputs, allow_negative=allow_negative,
                      public=public, domains=domains)
        _CACHE[key] = (program, found)       # the program is kept so its id stays unique
    return _CACHE[key][1]


def lowered_plan(program, ownership, *, public=None, domains=None):
    key = ('plan', id(program), _key(public), _domain_key(domains),
           tuple(sorted(ownership.items())))
    if key not in _CACHE:
        _CACHE[key] = (program, public_plan(program, ownership, public=public,
                                            domains=domains))
    return _CACHE[key][1]


class Coordinator:
    def __init__(self, address, prefix, program, ownership, own_inputs, trace, mutation=None,
                 *, public=None, domains=None):
        self.address, self.prefix, self.trace = address, prefix, trace
        self.slots = lowered_slots(program, ownership, own_inputs,
                                   allow_negative=mutation != 'positive-only-gate',
                                   public=public, domains=domains)
        self.mutation = mutation
        self.held = []

    def setup(self):
        """Hold one session per slot. Its Last Will is the slot's effect."""
        deepest = max((max(s.effect.stages) for s in self.slots if s.effect.stages), default=None)
        for slot in self.slots:
            clean = slot.mode == 'positive' or self.mutation == 'coordinator-negative-clean'
            skip = (self.mutation == 'drop-final-loop-stage' and deepest is not None
                    and deepest in slot.effect.stages)
            if skip:
                self.held.append(None)
            else:
                ident = client_id(self.prefix, slot.index, slot.required)
                will = (topic(self.prefix, slot.effect), payload(slot.effect), True)
                self.held.append(Client(self.address, ident, will=will, clean=clean))
            self.trace.append(('coordinator', 'CONNECT+WILL', slot.index, slot.mode,
                               tuple(bits for *_, bits in slot.reads)))

    def finalize(self):
        """Release every slot in a fixed order that ignores outcomes.

        Positive slots end with DISCONNECT, which discards an unused will.
        Negative slots are reclaimed by a clean takeover, which publishes
        the will unless the worker's equal persistent takeover discarded it.
        The coordinator never reads whether a slot was taken over.
        """
        for slot, held in zip(self.slots, self.held):
            if slot.mode == 'positive' and held is not None:
                try:
                    held.disconnect()
                except OSError:
                    pass          # already closed by a takeover. Not inspected.
            if slot.mode == 'positive':
                self.trace.append(('coordinator', 'DISCONNECT', slot.index, slot.mode, ()))
        for slot, held in zip(self.slots, self.held):
            if slot.mode == 'negative':
                ident = client_id(self.prefix, slot.index, slot.required)
                Client(self.address, ident, clean=True).disconnect()
                if held is not None:
                    held.drop()
                self.trace.append(('coordinator', 'RECLAIM', slot.index, slot.mode, ()))


class Worker:
    def __init__(self, address, prefix, plan, own_inputs, trace, mutation=None):
        self.address, self.prefix, self.trace = address, prefix, trace
        self.plan, self.inputs, self.mutation = plan, own_inputs, mutation

    def _reads(self, reads):
        """The fault `worker-cell-shift` reads the next byte of the same region."""
        if self.mutation != 'worker-cell-shift':
            return reads
        return tuple((region, (index + 1) % len(self.inputs[region]), bits)
                     for region, index, bits in reads)

    def report(self):
        """Connect once per slot, in order, naming it with a copy of own bits."""
        for number, (mode, reads) in enumerate(self.plan):
            clean = mode == 'positive' or self.mutation == 'worker-negative-clean'
            ident = client_id(self.prefix, number, project(self.inputs, self._reads(reads)))
            Client(self.address, ident, clean=clean).disconnect()
            self.trace.append(('worker', 'CONNECT', number, mode,
                               tuple(bits for *_, bits in reads)))


def observe(address, prefix, program, ownership, trace):
    """Read retained results once. Unwritten bytes keep their initial value.

    Constant regions are not reported. No store may target them.
    """
    reader = Client(address, prefix + '/observer')
    reader.subscribe(prefix + '/#')
    retained = dict(parse_publish(m) for m in reader.ping())
    reader.disconnect()
    trace.append(('observer', 'SUBSCRIBE', None, None, ()))
    status = int(retained.get(prefix + '/status', b'-1'))
    memory = {}
    for region in program.regions:
        if region.name in ownership or region.role == 'const':
            continue
        data = bytearray(region.init or bytes(region.size))
        for index in range(region.size):
            value = retained.get(f'{prefix}/mem/{region.name}/{index}')
            if value is not None:
                data[index] = int(value)
        memory[region.name] = bytes(data)
    return status, memory


def run(address, prefix, program, ownership, inputs, *, mutation=None, lowered=None,
        domains=None):
    """One execution. Inputs are split by owner before any party exists.

    `lowered` is the program the coordinator lowers. It is the same program
    unless a mutation hands the coordinator a different one. Public inputs
    are given to the coordinator and fixed in the worker's plan. They are
    the same for every execution of a witness.
    """
    lowered = program if lowered is None else lowered
    coordinator_inputs, public, worker_inputs = {}, {}, {}
    for name, owner in ownership.items():
        size = program.region(name).size
        value = (inputs.get(name, b'') + bytes(size))[:size]
        if owner == 'coordinator' and name in inputs:
            coordinator_inputs[name] = inputs[name]
        elif owner == 'public':
            public[name] = value
        elif owner == 'worker':
            worker_inputs[name] = value
    trace = []
    coordinator = Coordinator(address, prefix, lowered, ownership, coordinator_inputs, trace,
                              mutation, public=public, domains=domains)
    plan = lowered_plan(program, ownership, public=public, domains=domains)
    if mutation == 'positive-only-gate' or lowered is not program:
        plan = layout(coordinator.slots)
    worker = Worker(address, prefix, plan, worker_inputs, trace, mutation)
    coordinator.setup()
    worker.report()
    coordinator.finalize()
    status, memory = observe(address, prefix, program, ownership, trace)
    return status, memory, tuple(trace)
