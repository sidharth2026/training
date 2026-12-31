# Day 6 Signed tokens and human approval

Labs:
Step 1&2 - Make token and read it. Anyone can read without key. Don't put private data inside. || who else read the token? Anyone who gets hold of it: from a log, a browser or the network. So it should only hold things you wouldn't mind seeing.
Step 3&4 - Verify and change. Changing the contents breaks the signature. 
Step 5 - Ask for no checking. The token doesn't choose how it's checked. Careless verifier would accept "no signature"
Step 6 - Wrong place, wrong time. Genuine token can still be wrong. So have to check who it's for and when it ends.
Step 7 - Find the slack. 16 different texts can be the same valid token. | If used tokens are blocked by remembering text, changing any letter gets past. Which is why it would be better to remember the token's id (jti) instead.
Step 8 - Use the library. A good library is safe by default, but one option switches everything off. | The option that checks nothing still returns a normal-looking result, with no warning. 
Step 9 - Both terminals hold the same valid approval. A spends it, and B has to wait. If A commits, B gets nothing. A used it. If A rolls back, B gets it. A's use never happened. | B typed the same command both times and got opposite answers. It's the same behaviour as the "one key, two terminals"
Step 10 - This is day 2s lesson. With a SELECT followed by an UPDATE, both terminals could see unspent before either marked it, and the claim could be paid twice.

## A6.1 · Tokens, by hand and by library

`src/training/day06/tokens.py`: `TokenSigner` makes a token, `verify` returns its claims or refuses. `jws.py` is the
handbook's version and belongs to the lab. Tests in `tests/day06/test_tokens.py`: 33 tests, 220 cases, written from the
brief by a separate agent.

### The order of the checks

Length, three segments, header, no critical extension, key id, algorithm, **signature**, and only then the payload:
issuer, audience, token id, expiry, not before. The first check that fails is written to the log. The caller only ever
gets `TOKEN_INVALID`.

### Where this differs from the handbook

| Token | Handbook | Here |
| --- | --- | --- |
| One character of the payload changed to "é" | `UnicodeEncodeError` | refused |
| Header with 200,000 nested lists | `RecursionError` | refused |
| Exactly 30 seconds after the expiry | accepted | refused, as by PyJWT |
| From another issuer, or valid only in an hour | accepted | refused |
| With an extension marked as critical | accepted | refused |

The first two need no key. In a service each of them would have been a 500 instead of a refusal.

### Who decides what?

- **The trusted key decides the algorithm**, never the token. A new kind of key would bring its own algorithm.
- **The caller decides the time, the issuer and the audience.** A mistake there is a `ValueError` and not a refusal.
- **PyJWT needs to be told what is required.** Without `options={"require": ["exp"]}` it accepts a token that never
  expires, and without `issuer` one from anybody whose key is in the set.

### A refused token can still be worth something

One for another audience still works there. So no part of a token is in the log, in the error, or in the local variables
of the traceback, which error trackers save.

### Known limits

- A token that expired up to 30 seconds ago is accepted, because two clocks never agree exactly. The row in the database
  decides in A6.3.
- `verify` cannot know whether a token was used before. That is A6.3 too.
- Only whole numbers and text in NFC, as in A5.1. A token with a fraction in it is refused.

### Tried

- 298,489 changed tokens: all refused.
- 55,613 tokens with odd headers and claims, signed with the right key: none was accepted that PyJWT refuses.
- 336,159 log lines without any part of a token in them. A token of 50 million characters is refused in half a
  millisecond.
- 23 broken versions of the code: the tests caught all of them.
