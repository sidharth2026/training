# Register export, version 1

A school keeps a register of exam marks, one *stream* for each class. This page describes a file that holds
a copy of it, and how to check that nobody changed, moved or removed a mark.

## The file

Every line ends with the byte `0x0A`, also the last one. No other byte ends a line: names can contain other
line separators. The parts of a line are separated by exactly one space (`0x20`), and the last part goes on to
the end of the line.

```
register-export 1
entry <hash> <entry>
anchor <key id> <signature> <statement>
end <number of entry lines> <number of anchor lines>
```

First comes the line `register-export 1`, then all `entry` lines, then all `anchor` lines, then one `end` line,
and nothing after it. All entries of a stream stand together. Hashes, key ids and signatures are written in
lowercase hex digits. Numbers are the digits 0 to 9, without a leading zero (`0` itself is allowed).

**The JSON** in `<entry>` and `<statement>` is that of RFC 8259, in UTF-8, and narrower. It begins with `{` and
ends with `}`. Every number is an integer from −(2^53 − 1) to 2^53 − 1, without fraction or exponent. No text has
half a surrogate pair, also not as an escape. No object, at any depth, has a member twice, compared after
escapes are read. There are at most 64 levels of lists and objects, and the outermost is level 1. It does not
count that a library accepts more.

## Entries

`<entry>` is a JSON object with exactly these members:

| Member | Value |
| --- | --- |
| `stream` | The name of the class, text |
| `seq` | The number of the entry in its stream: 1, 2, 3, ... |
| `prev` | The hash of the entry before it in the same stream, 64 hex digits. For entry 1: 64 zeros |
| `payload` | What was recorded, any JSON value |

`<hash>` is the SHA-256, 64 hex digits, of these bytes: the five letters `entry`, one zero byte, and then the
bytes of `<entry>` **exactly as they are in the file**. Do not parse the JSON and write it again: another
program may write it differently.

## Anchors

An anchor is a signed note of where a stream stood. `<statement>` is a JSON object with exactly these members:

| Member | Value |
| --- | --- |
| `stream` | The name of the class, text |
| `seq` | The number of an entry, 1 or more |
| `head` | The hash of that entry, 64 hex digits |
| `at` | When the note was signed, text such as `2026-12-29T10:00:00Z`. A checker does not judge it |

`<signature>` is an Ed25519 signature, 128 hex digits, of these bytes: the six letters `anchor`, one zero byte,
and then the bytes of `<statement>` exactly as they are in the file. `<key id>` is the first 16 hex digits of the
SHA-256 of the 32 bytes of the public key. Several anchors for one entry are allowed, also identical ones.

**The public keys are not in the file.** Whoever checks it must have them from somewhere else.

## Checking

1. Every line has the form above and stands in the place above.
2. In every stream, `seq` goes 1, 2, 3, ... without a gap, every `prev` is the hash of the entry before, and every
   `<hash>` is right.
3. The key id of every anchor is that of a key the checker has, and the signature is right under that key.
4. For every anchor, the entry it names is in the file and has the hash it names.

**The first of these that applies is the result:**

| | Result | Exit code | When |
| --- | --- | --- | --- |
| a | Could not check | 2 | The file cannot be read, or its first line is not exactly `register-export 1`. Nothing else is looked at |
| b | Broken | 1 | Something that is in the file is wrong: point 1, 2, 3 or 4 |
| c | Could not check | 2 | Something is missing: the `end` line, or its numbers are not the numbers of lines; the last `0x0A`; any entry; any public key; an anchor for one of the streams |
| d | Verified | 0 | None of the above |

Bytes after the last `0x0A` are a line that was cut off, and are not looked at. Without any public key, point 3
is not checked, but everything else is. A checker gives one of these results whatever is in the file. If it fails
for a reason of its own, that is *could not check* and never *broken*.

**An earlier export** of the same register can be checked along with the new file. It must have the right first
line, only lines of the right form in the right place, a right `end` line and the last `0x0A`. If not, the result is
*could not check*, unless it is already broken by b, also through another earlier export. Only its anchors are
used: points 3 and 4 hold for them as for those in the file, but they do not count as an anchor under c.

## What a good result does not say

- Entries after the newest anchor of a stream are protected only by the chain of hashes.
- If entries were changed or removed together with every anchor about them or about later entries, the file alone
  does not show it. An earlier export does.
- It does not say how new the file is, nor which register it is from. One key serves one register.

## Clarifications

Added after somebody wrote a second checker from this page alone and named what could be read in two ways.

1. **Keys.** A public key is handed over as 64 hex digits and used as in RFC 8032. An anchor with a key that the
   checker was not given is *broken*, also if somebody only gave it the wrong key. Under c, "any public key" means
   that there is none at all. A checker may refuse a key that accepts signatures nobody made: *could not check*.
2. **Entries.** Under c, "any entry" also means that there is none at all. An anchored entry that is missing is
   *broken*. So a file that was cut off is *could not check* alone, but can be *broken* next to an earlier export.
3. **The form of a line** is what can be seen in the line and its place: its parts, the JSON, the members, their
   types and the digits of their hashes, `seq` from 1, and streams that stand together. Wrong hashes, gaps and a
   wrong `prev` are point 2, and point 2 is not checked in an earlier export.
4. **An earlier export that is not complete** is *could not check*, and its anchors count for nothing, also if they
   contradict the file. A complete one with a damaged anchor makes the result *broken*, although the new file may be
   good. So can a newer file that is given as an earlier one. Without a key the anchors are believed: point 4 is
   still checked.
5. **Values.** `at` must be text, but any text will do. The rule about digits is for the `end` line: in the JSON,
   `-0` is an integer. Names of streams are compared character by character, without any normalisation.
6. **Order.** Anchors can stand in any order.
7. **Reading.** A file that cannot be read to its end is *could not check*, but a checker that has already found
   something wrong may stop there and say *broken*.
