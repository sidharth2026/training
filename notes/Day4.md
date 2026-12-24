# Day 4 Holds, leases and unknown outcomes
You sell the last few concert tickets without selling one twice. Paying takes seconds, and day 2 says you can't keep a transaction open that long. So you set the ticket aside first (a hold), take the payment, then confirm or release it.

Main ideas
Four states: held, confirmed, released and in_doubt. Everything except released counts as taken.
A hold has a time limit (a lease), measured on the database's clock.
The release rule: only free a ticket when you have evidence that nobody paid. An empty seat can be fixed tomorrow, but a seat sold twice can't.
Write down "payment started" before calling PayStub. When time runs out, that record tells you whether the ticket is safe to free.
"No such charge" isn't proof straight away, as in A3.4.