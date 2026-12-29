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
