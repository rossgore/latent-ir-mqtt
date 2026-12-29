"""Checks of the text syntax, and of every file in programs/ against its builder."""
from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import random
import unittest

from examples.control_flow_conformance import BRANCH, CASES, LOOP
from latent_ir import (BinOp, Branch, Const, Fail, Load, Loop, Program, Region, Set,
                       StaticError, Store, Var, execute)
from latent_ir.ir import BINOPS
from latent_ir.text import ParseError, load, main, parse, to_text
import witnesses

PROGRAMS = Path(__file__).resolve().parent.parent / 'programs'
BUILT = {
    'branch': BRANCH,
    'loop': LOOP,
    'count-capture': witnesses.COUNT_CAPTURE,
    'publication-gate': witnesses.PUBLICATION_GATE,
    'life-3x3-padded': witnesses.LIFE_ONE_PADDED,
    'life-3x3-branch': witnesses.LIFE_ONE_BRANCH,
    'life-3x3-two-generations': witnesses.LIFE_TWO,
    'life-6x6': witnesses.LIFE_6X6,
    'life-cell': witnesses.LIFE_CELL,
}


class ProgramFiles(unittest.TestCase):
    def test_each_file_equals_the_program_the_suite_runs(self):
        self.assertEqual({p.stem for p in PROGRAMS.glob('*.lir')}, set(BUILT))
        for name, program in BUILT.items():
            with self.subTest(name):
                self.assertEqual(load(PROGRAMS / (name + '.lir')), program)
                self.assertEqual(parse(to_text(program)), program)

    def test_fixture_results_from_text(self):
        programs = {p.name: p for p in (load(PROGRAMS / 'branch.lir'),
                                        load(PROGRAMS / 'loop.lir'))}
        for label, program, inputs, expected in CASES:
            self.assertEqual(execute(programs[program.name], inputs), expected, label)


class Syntax(unittest.TestCase):
    def rejects(self, body, message, line=None, column=None):
        with self.assertRaises(ParseError) as caught:
            parse(body)
        self.assertIn(message, caught.exception.message)
        if line is not None:
            self.assertEqual((caught.exception.line, caught.exception.column), (line, column))

    def test_every_construct(self):
        program = parse('''
            # A comment before the header.
            program "a \\"quoted\\" name"
            input a[2]
            output b[0x4] = { 1, 0x02, 0b11, 255, }
            const c[3] = bits "1 0"
              "1"
            scratch d[1]
            local x, y
            local z
            x = -1                       # a comment after a statement
            b[x + 1] = a[c[0]]
            loop i count 3 { y = i }
            branch x == y { fail 100 } else { z = 0xffffffff }
            branch 1 { }
        ''')
        self.assertEqual(program, Program(
            (Region('a', 2, role='input'), Region('b', 4, b'\x01\x02\x03\xff', 'output'),
             Region('c', 3, b'\x01\x00\x01', 'const'), Region('d', 1)),
            ('x', 'y', 'z'),
            (Set('x', Const(-1)),
             Store('b', BinOp('add', Var('x'), Const(1)), Load('a', Load('c', Const(0)))),
             Loop('i', Const(3), (Set('y', Var('i')),)),
             Branch(BinOp('eq', Var('x'), Var('y')), (Fail(100),),
                    (Set('z', Const(0xffffffff)),)),
             Branch(Const(1), ())),
            'a "quoted" name'))

    def test_every_operator_round_trips(self):
        for op in BINOPS:
            for value in (BinOp(op, Const(7), Const(-2)),
                          BinOp(op, BinOp(op, Const(1), Const(2)), Const(3)),
                          BinOp(op, Const(1), BinOp(op, Const(2), Const(3)))):
                program = Program((), ('x',), (Set('x', value),))
                self.assertEqual(parse(to_text(program)), program)

    def test_grouping(self):
        def value(text):
            return parse('program "p"\nlocal x\nx = ' + text).body[0].value
        one, two, three = Const(1), Const(2), Const(3)
        self.assertEqual(value('1 + 2 + 3'), BinOp('add', BinOp('add', one, two), three))
        self.assertEqual(value('1 + (2 + 3)'), BinOp('add', one, BinOp('add', two, three)))
        self.assertEqual(value('1 - -2'), BinOp('sub', one, Const(-2)))
        self.assertEqual(value('1-2'), BinOp('sub', one, two))
        for text in ('1 + 2 * 3', '1 - 2 - 3', '1 == 2 == 3', '1 << 2 << 3'):
            self.rejects('program "p"\nlocal x\nx = ' + text, 'add parentheses', 3, 11
                         if '<<' not in text and '==' not in text else 12)

    def test_no_reserved_words(self):
        words = ('program', 'input', 'output', 'const', 'scratch', 'local', 'loop', 'count',
                 'branch', 'else', 'fail', 'bits', 'u', 's', '\u03b1')
        for word in words:
            other = 'other'
            for program in (
                    Program((Region(word, 2),), (word,), (
                        Branch(Var(word), (Set(word, Load(word, Const(0))),)),
                        Set(word, BinOp('lt_u', Var(word), Var(word))),
                        Store(word, Const(0), Const(1)))),
                    Program((), (other,), (Loop(word, Const(1), (Set(other, Var(word)),)),
                                           Loop('last', Var(other), ())))):
                self.assertEqual(parse(to_text(program)), program, word)

    def test_random_programs_round_trip(self):
        for seed in range(400):
            program = random_program(random.Random(seed))
            text = to_text(program)
            self.assertEqual(parse(text), program, text)
            self.assertEqual(to_text(parse(text)), text)

    def test_malformed_text(self):
        head = 'program "p"\nlocal x\noutput r[1]\n'
        for body, message, line, column in (
                ('', "expected 'program'", 1, 1),
                ('program p', 'program name in quotes', 1, 9),
                ('program "p', 'not closed', 1, 9),
                ('program "\\q"', 'malformed string', 1, 9),
                (head + 'x = 1 < 2', 'signedness', 4, 7),
                (head + 'x = 1 <unit', 'signedness', 4, 7),
                (head + 'x = 1 x = 2', 'new line', 4, 7),
                (head + 'x = (1', "expected ')'", 4, 7),
                (head + 'x =\n', 'end of file', 5, 1),
                (head + 'x = 12ab', 'malformed number', 4, 5),
                (head + 'x = 007', 'cannot start with 0', 4, 5),
                (head + 'x = - x', "after '-'", 4, 7),
                (head + 'x = 1 @ 2', 'unexpected character', 4, 7),
                (head + 'x = ' + '9' * 50, 'too long', 4, 5),
                (head + 'loop i 3 { }', "expected 'count'", 4, 8),
                (head + 'branch 1 {\n  x = 1\n', "expected '}'", 6, 1),
                (head + '}', 'expected a statement', 4, 1),
                (head + 'else { }', 'expected a statement', 4, 1),
                (head + 'x = 1\nlocal y', 'before statements', 5, 1),
                (head + 'scratch q[2] = { 1, 256 }', 'above 255', 4, 21),
                (head + 'scratch q[2] = { }', 'a byte value', 4, 18),
                (head + 'scratch q[2] = bits "12"', 'only 0, 1', 4, 21),
                (head + 'x = ' + '(' * 101 + '1' + ')' * 101, 'nested more than', 4, 105),
                (head + 'x = 1' + ' + 1' * 5000, 'too long', 1, 1)):
            with self.subTest(body=body[-40:]):
                self.rejects(body, message, line, column)

    def test_language_rules_still_apply(self):
        for body in ('x = 1',                                   # undeclared local
                     'local x\nx = y',                          # undeclared variable
                     'local x, x',                              # duplicate local
                     'const c[1]\nc[0] = 1',                    # store to constant data
                     'scratch s[2] = { 1 }',                    # size and data disagree
                     'scratch s[0]',                            # empty region
                     'fail 99',                                 # reserved code
                     'local x\nx = 4294967296',                 # above 32 bits
                     'loop i count i { }',                      # index read outside its loop
                     'loop i count 1 { i = 2 }'):               # assignment to an index
            with self.subTest(body=body), self.assertRaises(StaticError):
                parse('program "p"\n' + body)

    def test_command_line(self):
        def call(*args):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(list(args))
            return code, out.getvalue(), err.getvalue()
        path = str(PROGRAMS / 'loop.lir')
        self.assertEqual(call('run', path, '--input', 'control=4,1'),
                         (0, 'status 202\nout [10, 11, 0, 0, 0]\n', ''))
        self.assertEqual(parse(call('print', path)[1]), LOOP)
        self.assertIn('is valid', call('check', path)[1])
        self.assertEqual(call('run', path, '--input', 'out=1')[0], 1)
        self.assertEqual(call('check', str(PROGRAMS / 'missing.lir'))[0], 1)


def random_program(rng):
    """A valid program with random structure. It is built, not run."""
    regions = tuple(Region('r%d' % i, size, rng.choice((
        None, bytes(rng.randrange(256) for _ in range(size)),
        bytes(rng.randrange(2) for _ in range(size)))), rng.choice(
            ('input', 'output', 'scratch', 'const')))
        for i, size in enumerate(rng.choice((1, 3, 16, 17, 40)) for _ in range(4)))
    regions += (Region('w', 2),)
    writable = [r.name for r in regions if r.role != 'const']
    fresh = iter(range(10 ** 6))

    def expr(depth, scope):
        pick = rng.randrange(5 if depth else 2)
        if pick == 0:
            return Const(rng.choice((0, 1, -1, 255, -2 ** 31, 2 ** 32 - 1)))
        if pick == 1:
            return Var(rng.choice(scope))
        if pick == 2:
            return Load(rng.choice(regions).name, expr(depth - 1, scope))
        return BinOp(rng.choice(BINOPS), expr(depth - 1, scope), expr(depth - 1, scope))

    def block(depth, scope):
        return tuple(stmt(depth, scope) for _ in range(rng.randrange(4)))

    def stmt(depth, scope):
        pick = rng.randrange(5 if depth else 3)
        if pick == 0:
            return Set(rng.choice(('x', 'y')), expr(3, scope))
        if pick == 1:
            return Store(rng.choice(writable), expr(2, scope), expr(3, scope))
        if pick == 2:
            return Fail(rng.randrange(100, 2 ** 31))
        if pick == 3:
            var = 'i%d' % next(fresh)
            return Loop(var, expr(2, scope), block(depth - 1, scope + (var,)))
        return Branch(expr(2, scope), block(depth - 1, scope), block(depth - 1, scope))

    return Program(regions, ('x', 'y'), block(3, ('x', 'y')), 'random')


if __name__ == '__main__':
    unittest.main()
