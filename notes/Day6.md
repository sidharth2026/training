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

## A6.2 · The attack suite

`tests/day06/test_attacks.py` has 15 attacks. `tests/day06/weakened.py` is a copy of `verify` with 14 holes that can be
opened one at a time. Written directly, without a separate agent: the exercise is itself a set of tests.

- `uv run pytest tests/day06/test_attacks.py -q` runs them against the real `verify`: all are refused
- `WEAKENED=1 uv run pytest tests/day06/test_attacks.py -k test_the_attack_is_refused -q --tb=no` runs the same tests
  against the weakened copy: all 15 fail

| Row in 6.6 | Attacks | The hole that lets it in |
| --- | --- | --- |
| `alg: none` | no signature at all | "none" needs no signature |
| Algorithm confusion | HS256 with the public key as the secret, raw and as a PEM file | the header picks the algorithm |
| Key injection | a `jwk` in the header; `kid` as `../uploads/holiday.jpg`; `kid` as `' UNION SELECT ...` | the token picks the key |
| Claims read before verification | a forged token for another audience | the claims are looked at first |
| Wrong audience, no expiry | a genuine token for the newsletter; one without `exp` | the claim is not compared, or may be missing |
| Added by the exercise | no `aud`; `exp` as text; signed by a stranger under a known `kid` | |
| Added here | another issuer; expired; another spelling of a used token | |

**Not here:** substitution and replay. A signature cannot find either of them. They need the request hash and the row in
the database, in A6.3.

### How do we know that the tests can fail?

- Each attack gets through the hole that it is made for, and the copy then returns the claims of that token. Only "claims
  read first" shows in the log instead.
- Each attack finds one kind of mistake. The one exception is a copy that overlooks wrong signatures: two attacks see it.
- The copy without a hole gives the same answer and the same log line as the real `verify`, also for changed tokens.
- 11 holes opened in the real `verify` instead of the copy: the suite found all of them.

### What came up on the way

- **"Claims read first" cannot be seen from outside.** The token is refused either way. Only the reason in the log shows
  it: "another audience" instead of "signature does not verify".
- **PyJWT accepts an expiry written as text**, also with every option set. It turns it into a number and compares it, so
  nothing gets in. Here it is refused.

## A6.3 · The approval service

`src/training/day06/approvals.py` has the rules, `api.py` the endpoints, `schema.py` the tables. Tests in
`tests/day06/test_approvals.py`: 49 tests, 158 cases, written from the brief by a separate agent.

### By hand

- `uv run uvicorn training.day03.paystub:app --port 8100`
- `APPROVAL_SIGNING_KEY=$(openssl rand -hex 32) uv run python -m training.day06.company` prints who can log in
- Submit: `curl -s localhost:8000/claims -H 'Authorization: Bearer asha-token' -H 'Idempotency-Key: taxi-1'
  -H 'Content-Type: application/json' -d '{"amount_minor": 420000, "currency": "INR"}'`
- Look: `curl -s localhost:8000/claims/<claim id> -H 'Authorization: Bearer farid-token'`
- Approve, as farid: `POST /claims/<claim id>/approval` with `{"request_hash": "<what farid was shown>"}`
- Pay, as anybody: `POST /claims/<claim id>/payment` with
  `{"payee": "asha", "amount_minor": 420000, "currency": "INR", "approval": "<token>"}`

### What did the approver agree to, byte by byte?

`GET /claims/<claim id>` shows it in `request`. The hash is SHA-256 over `payout`, a zero byte and exactly that text, and
`sha256sum` gives the same. The approver sends the hash back, the token carries it, and the payment is compared with it.

### Four ways to fail, and what stops them

| Failure | What stops it |
| --- | --- |
| Something else is paid than was approved | the request hash, from the screen to the payment |
| An approval is used twice | the spend, and a unique index: one payment for each claim |
| The facts have changed | the claim is compared again in the transaction that spends the approval |
| Maker and checker are the same | the name comes from the login, and is compared with the claimant |

### Where this differs from the handbook

| Case | Handbook | Here |
| --- | --- | --- |
| The payee is changed after the approval | the new payee is paid | refused: the payee is in the hash |
| The claim is edited between the screen and the click | the new amount is approved | refused: the approver sends back what they saw |
| An approval expires unused | the claim is stuck for ever | it can be approved again |
| A payment waits for a lock until the approval has expired | paid | refused |
| The payment definitely failed | not said | the claim is `submitted` again and needs a new approval |

### What came up on the way

- **A condition in an `UPDATE` is not checked again after every wait.** If the other transaction changed the row,
  PostgreSQL looks again. If it only locked the row, it does not. So the claim and the approval are locked first, always in
  that order, and the clock is read afterwards.
- **An ordinary 422 of FastAPI repeats the whole body**, and with it the token. Here it names only the field.
- **An attack has to find planted bugs before its silence means anything.** The second version found one of five. The last
  one notices seven of seven.

### Known limits

- **One person with two accounts can approve their own claim.** No code prevents that. It is decided where accounts are
  given out.
- PayStub answers 503, does not know the key when asked, and charges all the same a moment later: a new approval then
  pays the claim a second time.
- If the answer with the token is lost, the claim can be approved again only after ten minutes.
- Whoever has the signing key can make tokens, but not approvals: the row in the database would be missing.

### Tried

- Four runs with two real services, 323 claims edited, approved, rejected, paid and expiring at once, and PayStub failing:
  71 charges, each for exactly what a second person had approved. No token in a log or in the database.
- 19 broken versions of the code: the tests caught all of them.
