Write the brief. It says what must be true, not how to build it: the interface, the rules that must always hold, what's out of scope, the names of the tests, and how I plan to attack it. If I'm unsure how something behaves, I try it first. For A3.7 I deleted a paid order's key by hand, and what happened decided the design.
Get the tests from a separate agent. It sees the brief but not my code or my reasoning. If I wrote both, a misunderstanding would end up in the code and in the tests, and everything would still pass. From A3.6 on, I also asked it to look for holes in the brief before writing any tests.
Check the tests and fix the brief. The tests have to fail first, since there's no code yet. I read them against the brief, fix any holes the agent found, and take a fingerprint of the files to prove later that I didn't change them.
Write the code. I don't touch the tests. If one is wrong, the brief gets corrected and the agent changes the test.
Try to break it:
Run every check, including all the earlier exercises.
Break the code on purpose, 11 to 15 ways per exercise, to see whether the tests notice.
Attack it with real programs: kill the shop mid-payment, or run three reconcilers at once.
Repeat the timing-sensitive tests, because a race can pass by luck.
Write it down. Your notebook gets the results, what went wrong and the known limits, using only things I actually ran.