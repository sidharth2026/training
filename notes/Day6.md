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