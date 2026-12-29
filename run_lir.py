"""Lower one .lir program to MQTT session slots and run it on Mosquitto.

Every input region is assigned to its owner on the command line.

  python3 run_lir.py programs/loop.lir --worker control=4,1
  python3 run_lir.py programs/publication-gate.lir \\
      --coordinator epoch=5 --worker completion=5,1
  python3 run_lir.py programs/life-3x3-padded.lir --bits board \\
      --worker board=0,0,0,1,1,1,0,0,0 --public order=0,1,2,3,4,5,6,7,8

--bits declares that a worker region holds only 0 and 1. Bytes that are not
given for it are declared to be 0. --plan prints the slot counts and stops
before any broker is started. The broker comes from MQTT_BROKERS, MOSQUITTO
or `mosquitto` on PATH, as in run_acceptance.py.

The script exits with 1 if the broker's result differs from the reference
interpreter. The program's own status is part of that result.
"""
import argparse
import os
import sys

from broker import isolated_broker
from latent_ir import execute
from latent_ir.text import load, parse_bytes
from mqtt_lowering import UnsupportedProgram, slots
from parties import run


def split(program, args):
    """Build ownership, inputs and domains, and reject incomplete assignments."""
    ownership, inputs, domains = {}, {}, {}
    known = {r.name: r for r in program.regions if r.role == 'input'}
    for owner in ('coordinator', 'worker', 'public'):
        for name, data in getattr(args, owner):
            if name not in known:
                raise ValueError('%s is not an input region' % name)
            if name in ownership:
                raise ValueError('%s is assigned twice' % name)
            if len(data) > known[name].size:
                raise ValueError('%s holds at most %d bytes' % (name, known[name].size))
            ownership[name] = owner
            inputs[name] = data + bytes(known[name].size - len(data))
    missing = sorted(set(known) - set(ownership))
    if missing:
        raise ValueError('assign an owner to: ' + ', '.join(missing))
    given = dict(args.worker)
    for name in args.bits:
        if name not in given:
            raise ValueError('--bits needs a worker region, got %s' % name)
        if any(value > 1 for value in given[name]):
            raise ValueError('%s holds a value other than 0 and 1' % name)
        domains[name] = ((frozenset((0, 1)),) * len(given[name])
                         + (frozenset((0,)),) * (known[name].size - len(given[name])))
    return ownership, inputs, domains or None


def show(label, status, memory, program):
    outputs = ', '.join('%s=%s' % (r.name, list(memory[r.name]))
                        for r in program.regions if r.role == 'output')
    print('%-10s status=%d, %s' % (label, status, outputs))


def main():
    parser = argparse.ArgumentParser(description='Run one .lir program on Mosquitto.')
    parser.add_argument('file')
    for owner in ('coordinator', 'worker', 'public'):
        parser.add_argument('--' + owner, action='append', default=[], type=parse_bytes,
                            metavar='NAME=BYTES')
    parser.add_argument('--bits', action='append', default=[], metavar='NAME')
    parser.add_argument('--plan', action='store_true', help='lower only, start no broker')
    args = parser.parse_args()
    try:
        program = load(args.file)
        ownership, inputs, domains = split(program, args)
        by_owner = {owner: {n: inputs[n] for n in inputs if ownership[n] == owner}
                    for owner in ('coordinator', 'public')}
        found = slots(program, ownership, by_owner['coordinator'],
                      public=by_owner['public'], domains=domains)
    except (OSError, ValueError, UnsupportedProgram) as exc:
        print('error: %s' % exc, file=sys.stderr)
        return 1
    print('%s: %d slots' % (program.name, len(found)))
    if args.plan:
        return 0
    want = execute(program, inputs)
    with isolated_broker() as (address, version):
        status, memory, trace = run(address, 'lir%d' % os.getpid(), program, ownership, inputs,
                                    domains=domains)
    show('reference', *want, program)
    show('broker', status, memory, program)
    print('%s, %d trace entries' % (version, len(trace)))
    same = status == want[0] and all(memory[r.name] == want[1][r.name]
                                     for r in program.regions if r.role == 'output')
    print('match' if same else 'MISMATCH')
    return 0 if same else 1


if __name__ == '__main__':
    sys.exit(main())
