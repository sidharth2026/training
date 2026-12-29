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
| Anchors (A5.3) | A rewrite, a cut-off end or a missing class, up to the newest anchor | Somebody who removes every anchor about it, everywhere |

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

## A5.3 · Anchors

`src/training/day05/anchors.py`. An anchor is a signed note: "class-7b had 20 entries and this head at
10:00". Tests in `tests/day05/test_anchors.py`: 55 tests, 207 cases, written from the brief by a separate
agent. By hand:

- `eval "$(uv run python -m training.day05.school new-key)"` puts a new pair of keys into this terminal only
- `uv run python -m training.day05.school anchor --new-witness ~/witness.jsonl`, later with `--witness`
- `uv run python -m training.day05.school verify --witness ~/witness.jsonl`

### The exposure window

**It is the interval of the job.** Entries after the newest anchor are protected only by the chain, which
means not against a rewrite. With a run every ten minutes, the marks of the last ten minutes can be
changed unnoticed. `verify` says how many: "verified, 23 entries, 20 of them anchored".

### Who must work together to change an anchored mark unnoticed?

| Where the anchors are | Who can do it |
| --- | --- |
| Only in the table | The administrator of the database, alone: they delete the anchors too |
| Also in a witness file | The administrator of the database **and** whoever can write that file |
| Either, if they have the private key | Whoever has the key and can write to every place with anchors |

On one laptop the first two are the same person. The file stands for a place with other administrators:
another server, an auditor, or paper.

### The reviewer's list

| What was done | Table only | With the witness |
| --- | --- | --- |
| One mark changed | found | found |
| Changed, and everything after it rebuilt | found | found |
| The newest entries deleted | found | found |
| ... and the newest anchor too | **not found** | found |
| Everything rebuilt, all anchors signed with their own key | found | found |
| ... and *our* public key replaced by theirs | **not found** | found |
| A whole class deleted | found | found |
| ... and its anchors too | **not found** | found |

### Where are the keys?

- The private key is in the environment of the job, and nowhere else. Whoever can read the environment of
  that process can read it: the user it runs as, and root. In production it belongs into a key service that
  signs but does not hand it out.
- The public key comes from the environment of the *checker*, never from the database. Otherwise whoever
  rewrites the register brings their own along.
- Searched for in errors, tracebacks with local variables, `repr`, logs, the witness, the tables, a dump of
  the schema and all files of the repository: not found.

### What came up on the way

- **A job that signs whatever the head says also signs a rewritten register.** So it checks a class against
  all earlier anchors first, and signs only the head that it computed itself.
- **A bad anchor is an alarm and is never skipped.** Otherwise damaging an anchor would be as good as
  deleting it.
- **A crash between the table and the witness** would have lost an anchor from the witness for good. Every
  run now fills in what the file does not have.
- **64 zeros as a public key accept forged signatures.** Keys that accept a signature nobody made are
  refused.
- **Without the public key the check says "could not check"**, and ends with 2 instead of 0.

### Known limits

- One key serves one register. If a test register uses the same key, a class can be replaced by the class of
  the same name from there.
- An alarm has no end. After an old backup was restored, a person has to look at it.
- The check trusts what the database answers. A view in place of a table can answer the checker differently
  from everybody else.

### Tried

- 14 broken versions of the code: the tests caught all of them.
- Six writers, three jobs and three checkers at once: no false alarm, and every anchor once in the witness.

## A5.4 · An export, and two verifiers

- The page: `docs/register_export_format.md`
- The exporter: `src/training/day05/export.py`
- Our verifier: `src/training/day05/verify_register.py`, one file that imports nothing of ours
- The second verifier: `src/training/day05/second_verifier.py`, unchanged since its author handed it over

Tests in `tests/day05/test_export.py`: 48 tests, 514 cases, written by a separate agent. By hand:

- `uv run python -m training.day05.school export register.txt`
- `uv run python src/training/day05/verify_register.py register.txt --key <64 hex digits>`, then `echo $?`:
  0 verified, 1 broken, 2 could not check
- An entry needs no program of ours at all:
  `{ printf 'entry\0'; sed -n 2p register.txt | cut -d' ' -f3- | tr -d '\n'; } | sha256sum`

### Who wrote the second one?

A fresh agent, not a session started by hand. It got the page, the command line, one honest export and its
public key, in a folder with its own Python where the package `training` is not installed. The log of its
commands shows no other project folder opened. So it is independent of our code, but both were written by
the same kind of model and check signatures with the same library, `cryptography`.

### The four tampered exports

| Export | Predicted | Both say | Ours names |
| --- | --- | --- | --- |
| One digit of a mark changed | broken, its hash is wrong | 1 | that entry |
| Changed, and every later hash rebuilt | broken, not what was anchored | 1 | the first anchored entry from there on |
| The newest entries cut off, the counts made to fit | broken, an anchored entry is missing | 1 | the first missing entry |
| The rewrite, signed again with another key | broken, an unknown key | 1 | the entry of the first anchor |

### Why the file holds the exact bytes

Tried with a file of JSON objects first: the checker then has to write the canonical form itself. An
ordinary Python checker raised a false alarm about "Zoë", and `jq` about a control character. A mark that
is written twice (99 and 41) got through. With the hashed bytes in the line, `sha256sum` is enough.

### Where the page was not enough

- **Before the second author got it**, the author of the tests found about thirty kinds of file with an
  undecided result. The page is now built around one ordered rule: the first line, then what is wrong, then
  what is missing.
- **The second author** built a working verifier from the page and never disagreed with ours, but named
  sentences that can be read in two ways. They are the seven clarifications at the end of the page.
- The page has about 1,300 words, so "one page" is stretched.

### What came up on the way

- **A crash in Python ends with 1, and 1 means broken.** Without the library, or with a name that the
  terminal cannot print, an honest register would have been called forged. A failure of the checker itself
  is now always 2.
- **`str.splitlines()` splits inside names.** Only the byte 0A ends a line.
- **A class without an anchor is "could not check".** Otherwise somebody removes the anchors, rewrites the
  class and gets a clean result.

### What the file alone does not show

- The newest entries removed together with their anchors, or a class with all of its anchors: both
  verifiers say 0. With `--earlier` and last week's export they say 1.
- How new the file is, and which register it is from.
- One entry or anchor that has no canonical form stops every export until an administrator has looked.

### Tried

- 55 files and calls with the exit code predicted from the page: both were right every time.
- 7,634 files with random damage and 9,163 with hashes and signatures rebuilt after the edit: not one
  disagreement. In the first group 42 were still verified, and in all of them only the order of the anchors
  had changed, which the page allows.
- 25 broken versions of the exporter and of our verifier: the tests caught all of them.
- A million entries: exported in 22 seconds and checked in 16.5, with less than 60 MB of memory.

## A5.5 · One root over many streams

`src/training/day05/merkle.py` has the functions of section 5.8 and `root_from_proof`.
`src/training/day05/roots.py` signs one root over the heads of all classes and gives each class a receipt.
Tests in `tests/day05/test_roots.py`: 23 tests, 215 cases, written together with the code and not by a
separate agent.

- `anchor_together` checks every class against its earlier receipts, then signs one root over the good ones.
  A class that fails is left out and reported.
- A receipt holds the head of one class, its place in the tree, at most five hashes for 30 classes, and the
  signed root.
- `verify_with_receipts` needs the entries of that one class and its receipt. All other classes can be gone.

### What has to be kept safe?

Only the signed root. For 30 classes that is 248 bytes per run instead of 9,047 for 30 separate anchors, and
it does not grow with the number of classes. The receipts can lie anywhere: a changed one no longer leads to
the root. But a root without its receipts says nothing about any class, so losing them is losing the
evidence.

### What a root alone would have got wrong

- **The size has to be signed too.** For 816 of the 820 places in trees of 1 to 40 leaves, the same proof
  also fits a place in a tree of another size: the third of three is also the second of two. Within one size
  it fits one place only.
- **A hash does not hide a mark.** The proof of one class contains the leaf hash of its neighbour. For a class
  with a single entry, trying all marks from 0 to 100 found the right one at once. Every leaf now has 16
  random bytes, and only the class itself gets them in its receipt.
- **Leaves and nodes need different first bytes.** Without them, two hashes next to each other pass as a leaf
  that nobody put in.

### Known limits

- The root says how many classes it covers, not which. Whoever sees only the root does not notice that a class
  was left out. The job reports it.
- Every class needs its earlier receipts at the next run. Without them, the job would sign a rewritten register.
  That is why `earlier` has no default value.
- It is a library and not part of `school`, which still makes the anchors of A5.3. The table, the witness and
  the export of A5.4 do not know about roots.
- `inclusion_proof` builds half the tree again for every class: 1 ms for 30 classes, 1.7 seconds for 1,000.

### Tried

- The roots of eight published test vectors for RFC 6962 come out the same.
- Five writers saved 3,346 marks while 19 common signatures were made: 570 receipts, no false alarm.
- 24 broken versions. Two got through at first: the exact bytes that are signed, and a signed receipt about
  entry 0. Both have a test now.

## A5.6 · Changing the key

`src/training/day05/trusted_keys.py`: a public key can have a period in which its signatures count. The check, the
job and the receipts of A5.5 all follow it. Tests in `tests/day05/test_rotation.py`: 16 tests, 39 cases, written
together with the code and not by a separate agent.

In the environment, a period stands behind its key, and either end can be left out:
`ANCHOR_PUBLIC_KEYS=<old key>@/2026-12-20T00:00:00Z,<new key>@2026-12-20T00:00:00Z/`. The begin belongs to the
period, the end does not.

### How to change the key

1. `eval "$(uv run python -m training.day05.school rotate-key)"` makes a new pair, keeps the old public key and
   gives it an end in one hour. The public keys also have to reach every checker.
2. Run `anchor` once. It signs every class with new entries.
3. Run it again after the old key has ended. It also signs the classes without new entries.
4. The old public key stays for ever, because the old anchors still have to be checked.

### What a period does, and what it does not

| Who signs with the old key after its end | Found? |
| --- | --- |
| A job that was forgotten | Yes. It is refused before it stores anything |
| Somebody who writes today's date | Yes |
| **A thief who writes an earlier date** | **No.** The time in an anchor is what its signer claims |

So a leaked key is not made harmless by an end. What helps is an anchor that the thief cannot change: one that
reached the witness before the leak, or one by the new key that is kept there. With the witness, the rewritten
register was found.

### What came up on the way

- **A class without new entries would rely on the old key for ever.** The job signs such a class once more when
  its key has ended. Until then `verify` says "but only by a key that has ended".
- **An anchor outside its period cannot be taken back.** The table does not allow it to be deleted, so the class
  would be reported as broken from then on. The job checks its own anchor before it stores it.
- **The old key ends an hour later, not at once.** Otherwise an anchor made in the same second, or by a run that
  is still going on, would be a false alarm.

### Known limits

- The two verifiers of A5.4 do not know periods, because the page says that a checker does not judge the time.
  They take every key that they are given with `--key`, one option for each, without the period. Periods would
  be version 2 of the format.
- Whoever sets the end before the last anchor of the old key gets an alarm for every class it signed after that.

### Tried

- 21 broken versions. Two got through at first: a forged signature under a key with a period, and a key that has
  not begun when the keys are changed. Both have a test now.
- By hand: old key, change, new key, end of the old one, and a job that still had the old private key.

## A5.7 · A lock nobody can lift

`compose.store.yaml` runs SeaweedFS 4.59, an object store that speaks the S3 protocol, on this machine only.
`src/training/day05/locked_store.py` writes each anchor to it as one object under a retention period. MinIO, the
best known one, was not used: its free version is archived and gets no security updates.
Tests in `tests/day05/test_locked_store.py`: 17 tests, 23 cases against the real store, written together with the
code and not by a separate agent. Without the store they are skipped, and pytest says so.

- `docker compose -f compose.store.yaml up -d --wait` starts it, `stop` stops it, `down -v` deletes it with
  everything in it
- `school anchor --new-store` once, as the administrator of the store, then `anchor --store` and `verify --store`

### The two lock modes

| | Governance | Compliance |
| --- | --- | --- |
| Deleting a locked version, as the job | refused | refused |
| ... as the administrator, with the flag to bypass | **deleted** | refused |
| Shortening the period, as the administrator | refused without the flag | refused with the flag too |
| Meant for | protection against accidents | protection against your own administrator |

**This uses compliance**, because the administrator is exactly the person an anchor protects against. The price:
a mistake cannot be taken back either, before the period is over.

### The lock is on a version, not on a name

- "Delete" without a version works. The object seems to be gone, but the locked version is still there.
- "Overwrite" works as well. Whoever asks for the object gets the new content.
- So the check reads **every version**. The name of an object is the hash of its content, and a version that does not
  fit its name is an alarm.

### Who can still lift it?

**Whoever runs the machine.** Inside the container, one request past the S3 door deleted an anchor that was locked for
a day, and `down -v` deletes them all. On this laptop that is the same person as the database administrator. The lock is
worth something only if somebody else runs the store: then both have to work together.

Not tried: moving the clock of that machine forward. The store decides by its own clock whether a period is over.

### Known limits

- The period is one day in `school`, so that a training store can be emptied. A real one has to be longer than the
  time in which a mark can be disputed. After it, an anchor can be deleted like any other object.
- Every check reads every anchor with its own request: 500 took 2.3 seconds. The common root of A5.5 would
  need one object for each run instead of one for each class.
- Whoever has the password of the job can add objects that are no anchors. They hide nothing, but the check then says
  "could not check" until somebody has looked.

### Tried

- The database administrator deleted the newest entry and all anchors in the table: `verify` alone was content,
  `verify --store` said that entry 4 is missing, and the job refused to sign.
- 14 broken versions. One got through at first: a new store without locking. It has a test now.
- 500 anchors with a period of five seconds: the store refused the later ones, because the end was worked out once
  for the whole run. It now is for each anchor.
