# Latent IR text syntax

A `.lir` file holds one Latent IR program. The parser and printer are in
`latent_ir/text.py`. They have no dependencies outside the Python standard
library. The parser builds the same objects that Python code builds from
`latent_ir/ir.py`, so the text adds no new language features.

## Program structure

A file starts with the program name in quotes. Declarations come next and
statements come last. Each declaration or statement starts on its own line,
except that a block may be written on one line. A `#` starts a comment that
runs to the end of the line.

```
program "checksum"

input data[8]
output sum[1]
local acc

acc = 0
loop i count data[0] {
  branch i == 6 {
    fail 150
  }
  acc = acc + data[i + 1]
}
sum[0] = acc
```

## Declarations

A region is a named block of bytes. Its declaration gives the role, the name
and the size in bytes. The role is `input`, `output`, `const` or `scratch`.
A region starts at zero unless the declaration gives its data.

Data has two forms. A list in braces gives one byte per number. The word
`bits` is followed by one or more quoted strings of 0 and 1, and each digit
is one whole byte with that value. Spaces inside the quotes are ignored. The
amount of data must equal the size of the region.

```
scratch middle[10]
const primes[4] = { 2, 3, 5, 7 }
const mask[9] = bits "000 111 000"
```

Locals are 32-bit integers that start at zero. They are declared with
`local`, as in `local cell, key`. A loop variable is not declared.

## Statements

| Text | Object | Meaning |
|---|---|---|
| `x = expr` | `Set` | Assign a local |
| `r[expr] = expr` | `Store` | Write the low byte of a value to a region |
| `loop i count expr { ... }` | `Loop` | Take the count once, then run the body for i from 0 to count - 1 |
| `branch expr { ... } else { ... }` | `Branch` | Run one arm. The condition must be 0 or 1 |
| `fail 201` | `Fail` | Stop the program with a status of 100 or more |

The `else` arm can be left out when it is empty. Python then holds an empty
tuple for it.

## Expressions

A value is a number, a local, a loop variable or a region byte such as
`board[j]`. Numbers may be decimal, hexadecimal such as `0xff` or binary such
as `0b101`. A minus sign may stand directly before a number.

| Text | Operator | Text | Operator |
|---|---|---|---|
| `+` | `add` | `>>u` | `shr_u` |
| `-` | `sub` | `==` | `eq` |
| `*` | `mul` | `!=` | `ne` |
| `&` | `and` | `<s` | `lt_s` |
| `\|` | `or` | `<u` | `lt_u` |
| `^` | `xor` | `>u` | `gt_u` |
| `<<` | `shl` | `>=u` | `ge_u` |

The letter after a comparison or right shift gives its signedness. A plain
`<` or `>` is an error.

Operators have no precedence. A repeated `+`, `*`, `&`, `|` or `^` groups
from the left. Every other combination needs parentheses, so
`(cell * 9) + b` is accepted and `cell * 9 + b` is not.

## Names

A name is any Python identifier. There are no reserved words, so a region may
be called `input` or `loop`. Regions and locals have separate names. A name
followed by `[` is always a region.

## Errors

Text outside the grammar raises `ParseError` with the file, line and column.
Text that is in the grammar but breaks a rule of the language raises
`StaticError` from `ir.py`, for example an undeclared local or a store to a
`const` region. That error names the object but does not give a line.
Blocks, parentheses and indexes may be nested up to 100 levels in total.

## Use from Python

```python
from latent_ir.text import load, parse, to_text

program = load('programs/loop.lir')
assert parse(to_text(program)) == program
```

`to_text` does not keep comments, number bases or layout. `load` and `parse`
take a `language` argument, which is the module that supplies the program
classes. The default is `latent_ir.ir`.

## Use from the command line

```
python3 -m latent_ir.text check programs/loop.lir
python3 -m latent_ir.text print programs/loop.lir
python3 -m latent_ir.text run programs/loop.lir --input control=4,1
```

`check` validates the file. `print` writes it in standard layout. `run` uses
the reference interpreter and prints the status and the output regions.
