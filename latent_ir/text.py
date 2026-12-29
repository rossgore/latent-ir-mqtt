"""Text syntax for Latent IR: a parser and a printer over the objects in ir.py.

A .lir file holds one program. The grammar is

  program   = 'program' STRING { region | locals } { statement }
  region    = role NAME '[' INT ']' [ '=' data ]
  role      = 'input' | 'output' | 'const' | 'scratch'
  data      = '{' INT { ',' INT } [ ',' ] '}'  |  'bits' STRING { STRING }
  locals    = 'local' NAME { ',' NAME }
  statement = NAME '=' expr
            | NAME '[' expr ']' '=' expr
            | 'loop' NAME 'count' expr block
            | 'branch' expr block [ 'else' block ]
            | 'fail' INT
  block     = '{' { statement } '}'
  expr      = operand [ OP operand { OP operand } ]
  operand   = [ '-' ] INT | NAME | NAME '[' expr ']' | '(' expr ')'

Operators have no precedence. An expression may repeat one of + * & | ^ and
then groups from the left. Every other combination needs parentheses.
Comparisons and the right shift state their signedness: <s <u >u >=u >>u.

There are no reserved words, because the language allows any identifier as a
name. A word at the start of a statement is a name when '=' or '[' follows it.

The parser only builds objects. The validator in ir.py still decides whether
the program is legal, and raises StaticError when it is not.

Command line, from the repository root:

  python3 -m latent_ir.text check FILE
  python3 -m latent_ir.text print FILE
  python3 -m latent_ir.text run FILE --input control=1,255
"""
import argparse
import json
from pathlib import Path
import re
import sys

from . import ir as _ir
from .ir_interpreter import execute

ROLES = ('input', 'output', 'const', 'scratch')
SYMBOLS = {'add': '+', 'sub': '-', 'mul': '*', 'and': '&', 'or': '|', 'xor': '^',
           'shl': '<<', 'shr_u': '>>u', 'eq': '==', 'ne': '!=',
           'lt_s': '<s', 'lt_u': '<u', 'gt_u': '>u', 'ge_u': '>=u'}
OPERATORS = {symbol: op for op, symbol in SYMBOLS.items()}
CHAINED = frozenset(('add', 'mul', 'and', 'or', 'xor'))
MAX_DEPTH = 100

_SPACE = re.compile(r'(?:[ \t\r\n]|#[^\n]*)+')
_NUMBER = re.compile(r'0x[0-9a-fA-F]+|0b[01]+|[0-9]+')
_STRING = re.compile(r'"(?:[^"\\\n]|\\.)*"')
# A signedness suffix must end the word, so `a <unit` is an error, not `a <u nit`.
_SYMBOL = re.compile(r'(?:>=u|>>u|<s|<u|>u)(?!\w)|<<|==|!=|[-+*&|^={}()\[\],]')


class ParseError(ValueError):
    """The text is not in the grammar. Lines and columns start at 1."""

    def __init__(self, message, line, column, filename):
        self.message, self.line, self.column = message, line, column
        self.filename = filename
        super().__init__('%s:%d:%d: %s' % (filename, line, column, message))


class _Token:
    __slots__ = ('kind', 'text', 'line', 'column')

    def __init__(self, kind, text, line, column):
        self.kind, self.text, self.line, self.column = kind, text, line, column

    def __str__(self):
        return 'end of file' if self.kind == 'end' else repr(self.text)


def _tokens(source, filename):
    out, at, line, start = [], 0, 1, 0
    while True:
        space = _SPACE.match(source, at)
        if space:
            newlines = space.group().count('\n')
            if newlines:
                line += newlines
                start = source.rindex('\n', at, space.end()) + 1
            at = space.end()
        column = at - start + 1
        if at == len(source):
            out.append(_Token('end', '', line, column))
            return out

        def bad(message):
            return ParseError(message, line, column, filename)

        char = source[at]
        if char.isidentifier():
            end = at + 1
            while end < len(source) and ('a' + source[end]).isidentifier():
                end += 1
            kind = 'name'
        elif char in '0123456789':
            end = _NUMBER.match(source, at).end()
            text = source[at:end]
            if end < len(source) and ('a' + source[end]).isidentifier():
                raise bad('malformed number')
            if len(text) > 40:
                raise bad('number is too long')
            if len(text) > 1 and text.isdigit() and text[0] == '0':
                raise bad('a decimal number cannot start with 0')
            kind = 'number'
        elif char == '"':
            match = _STRING.match(source, at)
            if not match:
                raise bad('string is not closed on its line')
            end, kind = match.end(), 'string'
        else:
            match = _SYMBOL.match(source, at)
            if not match:
                if char in '<>':
                    raise bad('write the signedness: <s <u >u >=u >>u')
                raise bad('unexpected character %r' % char)
            end, kind = match.end(), 'symbol'
        out.append(_Token(kind, source[at:end], line, column))
        at = end


class _Parser:
    def __init__(self, source, language, filename):
        self.ir, self.filename = language, filename
        self.tokens, self.at, self.depth = _tokens(source, filename), 0, 0

    @property
    def token(self):
        return self.tokens[self.at]

    def error(self, message, token=None):
        token = token or self.token
        return ParseError(message, token.line, token.column, self.filename)

    def take(self):
        token = self.token
        self.at += token.kind != 'end'
        return token

    def is_symbol(self, text, ahead=0):
        token = self.tokens[min(self.at + ahead, len(self.tokens) - 1)]
        return token.kind == 'symbol' and token.text == text

    def is_word(self, *words):
        return self.token.kind == 'name' and self.token.text in words

    def symbol(self, text):
        if not self.is_symbol(text):
            raise self.error('expected %r, found %s' % (text, self.token))
        return self.take()

    def word(self, text):
        if not self.is_word(text):
            raise self.error('expected %r, found %s' % (text, self.token))
        return self.take()

    def name(self, what):
        if self.token.kind != 'name':
            raise self.error('expected %s, found %s' % (what, self.token))
        return self.take().text

    def number(self, what):
        if self.token.kind != 'number':
            raise self.error('expected %s, found %s' % (what, self.token))
        text = self.take().text
        return int(text, {'0x': 16, '0b': 2}.get(text[:2], 10))

    def string(self, what):
        if self.token.kind != 'string':
            raise self.error('expected %s, found %s' % (what, self.token))
        token = self.take()
        try:
            return json.loads(token.text)
        except ValueError:
            raise self.error('malformed string', token) from None

    def end_of_line(self):
        """One declaration or statement per line. A closing brace also ends one."""
        if (self.token.kind != 'end' and not self.is_symbol('}')
                and self.token.line == self.tokens[self.at - 1].line):
            raise self.error('expected a new line, found %s' % self.token)

    def nest(self, token):
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise self.error('nested more than %d levels' % MAX_DEPTH, token)

    # Declarations.

    def program(self):
        self.word('program')
        name = self.string('the program name in quotes')
        self.end_of_line()
        regions, names = [], []
        while self.is_word('local', *ROLES) and not self.starts_assignment():
            if self.is_word('local'):
                self.take()
                names.append(self.name('a local name'))
                while self.is_symbol(','):
                    self.take()
                    names.append(self.name('a local name'))
            else:
                regions.append(self.region())
            self.end_of_line()
        body = []
        while self.token.kind != 'end':
            body.append(self.statement())
        return self.ir.Program(tuple(regions), tuple(names), tuple(body), name)

    def region(self):
        role = self.take().text
        name = self.name('a region name')
        self.symbol('[')
        size = self.number('the region size in bytes')
        self.symbol(']')
        init = None
        if self.is_symbol('='):
            self.take()
            init = self.data()
        return self.ir.Region(name, size, init, role)

    def data(self):
        out = bytearray()
        if self.is_word('bits'):
            self.take()
            while True:
                token = self.token
                for char in self.string('a string of 0 and 1 digits'):
                    if char not in '01 ':
                        raise self.error('bits data may hold only 0, 1 and spaces', token)
                    if char != ' ':
                        out.append(int(char))
                if self.token.kind != 'string':
                    return bytes(out)
        if not self.is_symbol('{'):
            raise self.error("expected '{' or 'bits', found %s" % self.token)
        self.take()
        while True:
            token = self.token
            value = self.number('a byte value')
            if value > 255:
                raise self.error('byte value %d is above 255' % value, token)
            out.append(value)
            if self.is_symbol(','):
                self.take()
                if not self.is_symbol('}'):
                    continue
            self.symbol('}')
            return bytes(out)

    # Statements.

    def starts_assignment(self):
        return self.is_symbol('=', 1) or self.is_symbol('[', 1)

    def block(self):
        self.nest(self.symbol('{'))
        body = []
        while not self.is_symbol('}'):
            if self.token.kind == 'end':
                raise self.error("expected '}', found end of file")
            body.append(self.statement())
        self.take()
        self.depth -= 1
        return tuple(body)

    def statement(self):
        if self.token.kind != 'name':
            raise self.error('expected a statement, found %s' % self.token)
        if self.starts_assignment():
            name = self.take().text
            if self.is_symbol('['):
                index = self.index()
                self.symbol('=')
                result = self.ir.Store(name, index, self.expression())
            else:
                self.take()
                result = self.ir.Set(name, self.expression())
        elif self.is_word('loop'):
            self.take()
            var = self.name('the loop variable')
            self.word('count')
            count = self.expression()
            result = self.ir.Loop(var, count, self.block())
        elif self.is_word('branch'):
            self.take()
            cond, then, orelse = self.expression(), self.block(), ()
            if self.is_word('else') and self.is_symbol('{', 1):
                self.take()
                orelse = self.block()
            result = self.ir.Branch(cond, then, orelse)
        elif self.is_word('fail'):
            self.take()
            result = self.ir.Fail(self.number('a failure code'))
        elif self.is_word('local', *ROLES):
            raise self.error('declarations must come before statements')
        else:
            raise self.error('expected a statement, found %s' % self.token)
        self.end_of_line()
        return result

    # Expressions.

    def index(self):
        self.nest(self.symbol('['))
        value = self.expression()
        self.symbol(']')
        self.depth -= 1
        return value

    def operator(self):
        token = self.token
        return OPERATORS.get(token.text) if token.kind == 'symbol' else None

    def expression(self):
        left, first = self.operand(), self.operator()
        if first is None:
            return left
        self.take()
        left = self.ir.BinOp(first, left, self.operand())
        while self.operator():
            if self.operator() != first or first not in CHAINED:
                raise self.error('add parentheses before %s' % self.token)
            self.take()
            left = self.ir.BinOp(first, left, self.operand())
        return left

    def operand(self):
        if self.is_symbol('('):
            self.nest(self.take())
            value = self.expression()
            self.symbol(')')
            self.depth -= 1
            return value
        if self.is_symbol('-'):
            self.take()
            return self.ir.Const(-self.number("a number after '-'"))
        if self.token.kind == 'number':
            return self.ir.Const(self.number('a number'))
        name = self.name('a value')
        return self.ir.Load(name, self.index()) if self.is_symbol('[') else self.ir.Var(name)


def parse(source, *, language=_ir, filename='<text>'):
    """Build and validate the Program written in `source`.

    `language` is the module whose classes the program is built from. It must
    define the same objects as latent_ir.ir, which is the default.
    """
    try:
        return _Parser(source, language, filename).program()
    except RecursionError:
        raise ParseError('expression is too long', 1, 1, filename) from None


def load(path, *, language=_ir):
    """Parse one .lir file."""
    return parse(Path(path).read_text(encoding='utf-8'), language=language, filename=str(path))


def to_text(program):
    """Write a Program as text. Parsing the result gives an equal Program."""
    language = sys.modules[type(program).__module__]
    if not isinstance(program, language.Program) or type(program.name) is not str:
        raise TypeError('expected a Program with a string name')
    lines = ['program ' + json.dumps(program.name), '']

    def expr(e, nested=False):
        if isinstance(e, language.Const):
            return str(e.value)
        if isinstance(e, language.Var):
            return e.name
        if isinstance(e, language.Load):
            return '%s[%s]' % (e.region, expr(e.index))
        chained = (isinstance(e.left, language.BinOp) and e.left.op == e.op
                   and e.op in CHAINED)
        text = '%s %s %s' % (expr(e.left, not chained), SYMBOLS[e.op], expr(e.right, True))
        return '(%s)' % text if nested else text

    def block(body, depth):
        pad = '  ' * depth
        for s in body:
            if isinstance(s, language.Set):
                lines.append('%s%s = %s' % (pad, s.var, expr(s.value)))
            elif isinstance(s, language.Store):
                lines.append('%s%s[%s] = %s' % (pad, s.region, expr(s.index), expr(s.value)))
            elif isinstance(s, language.Loop):
                lines.append('%sloop %s count %s {' % (pad, s.var, expr(s.count)))
                block(s.body, depth + 1)
                lines.append(pad + '}')
            elif isinstance(s, language.Branch):
                lines.append('%sbranch %s {' % (pad, expr(s.cond)))
                block(s.then, depth + 1)
                if s.orelse:
                    lines.append(pad + '} else {')
                    block(s.orelse, depth + 1)
                lines.append(pad + '}')
            else:
                lines.append('%sfail %d' % (pad, s.code))

    for r in program.regions:
        head = '%s %s[%d]' % (r.role, r.name, r.size)
        if r.init is None:
            lines.append(head)
        elif r.size > 16 and max(r.init) <= 1:
            digits = ''.join(map(str, r.init))
            lines.append(head + ' = bits')
            lines += ['  "%s"' % digits[i:i + 64] for i in range(0, r.size, 64)]
        elif r.size <= 16:
            lines.append('%s = { %s }' % (head, ', '.join(map(str, r.init))))
        else:
            lines.append(head + ' = {')
            lines += ['  %s,' % ', '.join(map(str, r.init[i:i + 16]))
                      for i in range(0, r.size, 16)]
            lines.append('}')
    if program.locals:
        lines.append('local ' + ', '.join(program.locals))
    if program.body:
        lines.append('')
        block(program.body, 0)
    return '\n'.join(lines).rstrip('\n') + '\n'


def parse_bytes(text):
    """Turn 'name=1,2,0xff' into (name, bytes) for command lines."""
    name, separator, values = text.partition('=')
    try:
        if not separator:
            raise ValueError
        return name, bytes(int(v, 0) for v in values.split(',')) if values else b''
    except ValueError:
        raise argparse.ArgumentTypeError(
            'expected NAME=BYTE,BYTE,... with bytes from 0 to 255, got %r' % text) from None


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python3 -m latent_ir.text',
                                     description='Check, print or run a .lir file.')
    parser.add_argument('action', choices=('check', 'print', 'run'))
    parser.add_argument('file')
    parser.add_argument('--input', action='append', default=[], type=parse_bytes,
                        metavar='NAME=BYTES', help='input region data, such as control=1,255')
    args = parser.parse_args(argv)
    try:
        program = load(args.file)
        if args.action == 'check':
            print('%s: %s is valid, uses %s' % (
                args.file, program.name, ', '.join(_ir.requirements(program)) or 'no operations'))
        elif args.action == 'print':
            print(to_text(program), end='')
        else:
            status, memory = execute(program, dict(args.input))
            print('status', status)
            for r in program.regions:
                if r.role == 'output':
                    print(r.name, list(memory[r.name]))
    except (OSError, ValueError, KeyError) as exc:
        print('error: %s' % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
