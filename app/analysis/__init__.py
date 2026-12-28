"""Models over the send log: describing what happened, and projecting it.

Each is pure arithmetic over lists or text with no database and no ORM, the
way ``app.sending.policy`` is - so the maths can be tested against worked
examples rather than against a fixture.

* :mod:`~app.analysis.survival` - when replies arrive, from data where most of
  the answer has not happened yet.
* :mod:`~app.analysis.spc` - whether a rate has moved, as opposed to whether it
  is over a line.
* :mod:`~app.analysis.bayes` - a rate reported as a belief with a width, and what
  it implies for the sends still to come.
* :mod:`~app.analysis.reply_model` - a reading of the replies the rules leave
  unnamed, learnt from made-up examples and shown as a guess.

What is **not** here matters as much. On this corpus a reply-propensity
regression is not admissible: the events-per-variable rule counts outcome events,
not sample size, so six replies buys roughly half a predictor. Neither is a
seasonal forecast, which needs about a dozen sending days against the six that
exist. Those are reported on the Stats screen as locked, with the sample that
unlocks them, rather than fitted anyway and drawn with a confident line.
"""
