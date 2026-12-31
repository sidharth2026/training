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

## A6.4 · Dying in the middle

`src/training/day06/settler.py` finishes payments that were cut off. Tests in `tests/day06/test_settler.py`: 38 tests, 141
cases, written from the brief by a separate agent.

### Spend first, or act first?

| Order | The process dies | Result |
| --- | --- | --- |
| Pay, then spend | between the two | The money has moved and the approval is still valid. A retry pays a second time |
| Spend, then pay | between the two | The approval is spent and no money has moved. The claim is stuck in `paying` until the job pays it, with the same key |
| Spend, then pay | after paying, before recording | The money has moved and nobody has written it down. The claim is stuck in `paying` until the job asks PayStub about the approval id and finds the charge |

In the last two rows the database looks the same. Only PayStub can tell them apart.

### What the job does

For each payment that has been open for more than 60 seconds, it asks PayStub about the approval id.

- There is a charge: it is recorded, and the claim is `paid`.
- PayStub's own "no charge with that key": it **pays with the same key**. It never concludes that the payment has failed.
- Anything else: the payment stays open for the next run.

### By hand

- `uv run python -m training.day06.settler` does one run. It says 0 for payments younger than 60 seconds;
  `--after 0` takes them all, `--open-longer-than 0` only lists them. `watch -n 5` repeats it
- Kill it after paying: switch PayStub to slow with `curl localhost:8100/faults -H 'Content-Type: application/json'
  -d '{"mode": "slow"}'`, send a payment, and `kill -9` the service within two seconds

### Why "no charge" does not mean "not paid"

Tried with a payer that was frozen just before it paid. A repair that recorded "not paid" let the claim be approved and paid
again. Then the frozen one woke up and paid too: two charges for one claim. With the same key there is one charge, whoever is
first.

### When a person has to look

If PayStub has a charge for an approval that is on record as `not_paid`, nothing more is paid for this claim, nothing is
changed, and the log has an error with both approval ids and the charge id. The first design repaired this by itself, and in
one order of events asked for the refund of a charge that later became the payment. By hand, in this order, because a claim
can have only one approval that is open or paid:

`BEGIN; UPDATE approvals SET outcome = 'not_paid', settled_at = now() WHERE approval_id = '<the new one>';
UPDATE approvals SET outcome = 'paid', charge_id = '<the charge>', settled_at = now() WHERE approval_id = '<the old one>';
UPDATE claims SET state = 'paid' WHERE claim_id = '<the claim>'; COMMIT;`

### Known limits

- A payer that is frozen for more than a minute, while PayStub refuses the job, and wakes up after the claim was paid with a
  new approval: a second charge. It is logged and not prevented.
- PayStub forgets its charges when it restarts. A payment that was charged but not recorded is then charged again. A real
  provider keeps them, but may forget the key after a day or so.
- Only one job runs at a time. If it is frozen, nothing is settled until somebody ends it.

### Tried

- The payer and the job, killed at each of their lines in turn: 984 kills, and each claim was paid with one charge after the
  next run.
- 1,006 claims with payers and jobs that were killed at random lines, and 321 with some that were frozen and woke up later:
  no second charge.
- 20 broken versions of the code: the tests caught all of them.

## A6.5 · The approver proves who they are

`src/training/day06/identity.py`. With `--proof`, the service asks for a password and a six-digit code at each approval,
besides the login. Tests in `tests/day06/test_identity.py`: 23 tests, 41 cases, written together with the code and not by a
separate agent.

- `uv run python -m training.day06.enrol farid` asks for a password and shows the secret for an authenticator app, once
- `uv run python -m training.day06.enrol --code` shows the current code for a secret
- `... -m training.day06.company --proof` starts the service, and an approval then also needs `"password"` and `"code"`

### How each part is kept

| What | How | Why |
| --- | --- | --- |
| Password | Argon2id with a salt of its own, 64 MB and about 87 ms for each try | SHA-256 can be tried about 100,000 times as often |
| Code | RFC 6238, from a secret and the time. The six examples of the RFC come out the same | works without a network |
| Code used once | the interval of the last code is stored, in the transaction that stores the approval | of two requests with the same code, one wins |
| Attempts | five in 15 minutes, counted before anything is checked | with the password known, a code would be guessed in about 75 minutes |

### An unknown user and a wrong password look the same

A naive check took 87 ms for a wrong password and nothing at all for an unknown name. Here both do the same work, with a
stand-in hash for unknown names, and get the same answer: `APPROVER_NOT_PROVEN`. The reason is in the log.

### What came up on the way

- **An error of the database quotes the whole row**, and with it the secret for the codes. Only the kind of error and its
  first line are passed on.
- **A password with half a character ended in an exception that contained the password.** It now counts as wrong.
- **"é" can be typed in two ways** (A5.1). Both are the same password.
- **`\d` also accepts Arabic digits.** The code is `[0-9]{6}`.
- **Sixteen logins at once took 822 MB.** Only four passwords are checked at a time.
- **A refused approval does not use up the code**, because both are in one transaction.

### Known limits

- The secret for the codes is stored as it is, because the server has to compute them. Whoever reads the database can make
  codes, but still needs the password. In production it would be encrypted with a key from outside the database.
- A code does not say what it is for. Whoever tricks an approver into telling a code can use it for another claim within 90
  seconds. The approver has to look at the claim, and not only at the phone.
- Whoever has the login of an approver can block them for 15 minutes with five wrong tries.
- One person with two accounts can still approve their own claim.

### Tried

- 20 broken versions of the code. Three got through at first: a code that two requests checked before either of them used
  it, used codes that did not count as attempts, and a letter behind the code. All have a test now.
- The real service, with wrong proofs and a database that refuses: no password, secret or code in its log.

## A6.6 · Changing the key

A public key can have a period, in the format of A5.6: `APPROVAL_PUBLIC_KEYS=<old key>@/<its end>,<new key>@<its begin>/`.
Without that variable, only the key that signs is trusted. Tests in `tests/day06/test_key_change.py`: 19 tests, 29 cases,
written together with the code and not by a separate agent.

### How to change it

1. `eval "$(uv run python -m training.day06.keys)"` makes a new key, keeps the old public key and gives it an end in five
   minutes, the time to restart the service.
2. Restart the service with these variables. It signs with the new key, and approvals from before are still paid.
3. After 15 minutes, the old public key can go: its last token has expired.

### When do you remove a key at once?

**When it has leaked**, or when nobody can say who had it. `... -m training.day06.keys --leaked` does not list the present
key any more. All approvals that are not paid yet are refused from the restart on, and have to be given again after they
expire. That is extra work for the approvers, but a stolen key would otherwise count until its end and ten minutes more.

For an ordinary change you do not: approvers would have to do their work twice for no reason.

A leaked key alone does not move money: a token also needs its row in `approvals`.

### A retired key, and why this is stronger than A5.6

| Rule | A job that was forgotten signs later | A thief signs a month later and writes an earlier date |
| --- | --- | --- |
| "Signed before the end", by a time in the token | refused | **accepted** |
| "Expires at most ten minutes after the end" (used here) | refused | refused |

The time of signing is what the signer claims. The expiry cannot be used to lie: whoever writes an earlier one only gets a
token that ends sooner. This works because tokens live for ten minutes. The anchors of A5.3 have to count for years, so there
only a copy in another place helps.

### What came up on the way

- **A service whose key has ended would go on approving**, with tokens that it refuses itself. It now answers 503, before
  anything is stored, and does not start with such a key.
- **The expiry is rounded up to a whole second.** Without room for that, a token from the last moment of the old key would
  have been refused.
- **The new key begins one minute earlier than it is made**, because the clock of the database may be behind.

### Known limits

- Until ten minutes after its end, a thief with the retired key can make tokens that expire within that time. Removing the
  key ends that at once.
- Every process that checks tokens has to get the new list. Here that is one service.

### Tried

- 17 broken versions. Two got through at first: a clock of the database that is behind, and an old key that ends sooner
  anyway. Both have a test now.
- By hand: a claim that was approved before the change was paid after it, and one with a leaked key was refused.
