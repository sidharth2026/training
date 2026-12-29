# Day 5 · Tamper-evident records

## A5.1 · Canonical bytes

`canonical_json` and `normalise_text` in `src/training/day05/canonical.py`. Tests in
`tests/day05/test_canonical.py`: 27 tests, 809 cases, written from the brief by a separate agent.

A hash covers bytes, not meaning. So there is exactly one way to write a value: keys sorted, no spaces,
UTF-8, plain integers, text in one Unicode form (NFC). Whatever has no agreed form is refused, with the
path to the place, such as `$.marks[2]`.

### Two functions, two moments

| Function | When | With text in the wrong form |
| --- | --- | --- |
| `normalise_text` | Once, when text enters the system | Brings it into NFC |
| `canonical_json` | Whenever something is hashed | Refuses it |

`canonical_json` does not normalise by itself. A place that forgot to do it shows up at once, and what
is stored is exactly what was hashed.

### What came up on the way

- **A mark could disappear without an error.** "Zoë" has two spellings that look the same. A record with
  both as keys, 41 and 99, keeps only one of them if every key is simply normalised. It is refused now.
- **An honest old entry could have raised an alarm after an upgrade.** Python 3.12 accepts some
  characters that Unicode assigned later. Python 3.14 says that they are not in NFC. Characters that are
  not assigned yet are refused.
- **Special versions of the plain types are refused**, such as enums. One of them made a record with the
  same key twice, and a mark was lost when it was read back.
- `True == 1` in Python. A test that compares only values does not notice when one is written as the
  other. The tests compare the types too.

### What RFC 8785 handles and this does not

| | RFC 8785 | `canonical_json` |
| --- | --- | --- |
| Floats | Defines exactly how to write them | Refuses them |
| Integers above 2^53 - 1 | Writes them as doubles | Refuses them |
| Order of the keys | By UTF-16 code units | By code point. Different only when a key has a character above U+FFFF |
| Text that is not in NFC | Written as it is | Refused |
| Characters that are not assigned | Written as they are | Refused |
| Depth | No limit of its own | 64 levels |

So this is a profile of the same idea, not the standard. If two systems in different languages have to
agree, use the standard itself and its published test vectors.

### Tried

- All 285,599 characters that are accepted, and 40,000 random records, compared with what `jq` writes: the
  same bytes, except that `jq` escapes U+007F.
- The same bytes read and written again by Python 3.14, with a newer Unicode: no difference, and
  everything still in NFC.
- 14 broken versions of the code: the tests caught all of them.

### Known limit

A key that appears twice in a JSON *text* cannot be seen here. Python's parser drops one before this code
gets the value. Whoever reads JSON from outside has to refuse it: the checker in A5.4.

## A5.2 · The register in PostgreSQL

`append`, `verify` and `verify_all` in `src/training/day05/register.py`, tables and rights in `schema.py`.
Tests in `tests/day05/test_register.py`: 45 tests, 183 cases, written from the brief by a separate agent.
By hand:

- `uv run python -m training.day05.school append class-7b s3 41`
- `uv run python -m training.day05.school verify`

### What each layer does

| Layer | Stops or shows | Does not stop |
| --- | --- | --- |
| The rights of the writing role | A stolen password or a careless script changing an entry | An administrator |
| The chain | An entry that was changed, moved or removed | A rewrite of everything after it |
| The table of heads | A clumsy deletion of the newest entries | Somebody who changes that table too |
| Anchors | comes in A5.3 | |

### Playing the administrator who wants one mark changed

| What was done | What `verify` says |
| --- | --- |
| Changed the mark in entry 2 | `class-7b, entry 2: content does not match its recorded hash` |
| Changed it and recomputed its hash | Entry 3 does not follow from the entry before |
| Deleted the newest entry | `class-7b, entry 4: the head knows 4 entries, there are 3` |
| Deleted it and set the head back | **Verified, 3 entries** |
| Rewrote everything from entry 3 on, and the head | **Verified** |
| Removed the whole class and its head | **Unknown class, and `verify_all` does not miss it** |

The last three are the limit of a chain: each leaves a register that is consistent with itself. Three
tests marked `demonstration` show them.

### Where this differs from the handbook

- **The name of the class is part of the hash.** With the handbook's hash, the registers of two classes
  could be swapped and both still verified.
- **`append` refuses to build on a head that does not fit.** Otherwise the next honest mark would be the
  one that looks wrong.
- **`verify` never says "verified" about nothing**, and never stops with another error because of what is
  stored. A mark changed to 41.5 crashed the handbook's version, and so would a number of 5,000 digits.
- **The code always uses the real tables.** PostgreSQL lets everybody create temporary tables, and looks at
  those first.

### What a stolen password of the writing role can still do

Add false entries, raise a false alarm about a class, or stop appends to it. It cannot change an old entry:
25 attempts, all refused by PostgreSQL.

### How long does it take?

A million entries: 39 seconds, and no more memory than for a few. Ten million: about 7 minutes. To make
it faster: check the classes at the same time, because they do not depend on each other, and start from an
anchor that was verified before instead of from entry 1.

### Tried

- 14 broken versions of the code: the tests caught all of them.
- Nine writers and three checkers at once: 1,150 appends, 110 checks of everything, no false alarm.
