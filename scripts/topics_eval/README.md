# Are Faves' topics right?

`favorites/themes.py` can say how many saves have a topic. It can't say how many
have the *right* one. This folder can: 200 saves judged by hand, locked, and
used to score the rules against other ways of doing it.

Nothing here is part of the app, changes it, or writes to a library.

**This project is public and your saves aren't.** The library copy, the answers,
`eval_themes.json` and the scorecard live outside the project folder, and the
scripts refuse to write them inside one.

## The steps

```bash
# On the Mac: a small copy, with no pictures, history or sign-ins
python3 scripts/topics_eval/export_slim.py

pip install -r scripts/topics_eval/requirements.txt    # Python 3.11 or newer

# What can be measured before anyone answers anything
python -m scripts.topics_eval.score  look  faves-slim.json

# Draw the 200 and make the page to judge them on (label.html)
python -m scripts.topics_eval.sample draw  faves-slim.json OUT

# An early read: how the methods do on saves you'd already filed by hand
# (never the drawn ones). A hint, not a verdict.
python -m scripts.topics_eval.score  early faves-slim.json OUT MODEL

# Two judges: a page of only their disagreements (settle.html), then the lock
python -m scripts.topics_eval.sample again faves-slim.json OUT you.json other.json
python -m scripts.topics_eval.sample lock  faves-slim.json OUT you.json other.json settled.json

# Settle each method's settings on the tuning saves, then score the rest, once
python -m scripts.topics_eval.score  tune  faves-slim.json OUT/eval_themes.json MODEL OUT
python -m scripts.topics_eval.score  final faves-slim.json OUT/eval_themes.json MODEL OUT
```

`MODEL` is the unpacked folder of all-MiniLM-L6-v2 (address and checksum in
`methods.MiniLM`).

## What makes it fair

- **Equal groups, weighed back.** 50 saves each from TikTok, Instagram and
  YouTube that the rules give a topic, and 50 they leave Undefined. A group
  with fewer gives all it has, and the biggest group fills the empty places.
  Each save counts for as many as it stands for, so the scores describe the
  library, not the sample.
- **Your own filing doesn't flatter the rules.** Undefined means blank with your
  one-off choices hidden: a save you filed by hand is one the rules missed.
- **Judged blind.** The page never shows, or hints at, where the app has a save.
- **60 to tune on, 140 held out**, a creator's saves always on the same side.
- **No answers leak.** Your own topic choices for the test saves are hidden from
  every method, and none of those saves is learned from.
- **Scored once.** `final` won't run twice into the same folder.
- **It shows if it's been changed.** The locked file carries a fingerprint.

## What the scores mean

| Score | In plain terms |
|---|---|
| precision | of the topics it gives, how many are right (the main one, or one you called fair) |
| recall | of the saves with a topic, how many got their main one |
| undefined | how many it leaves with no topic |
| missed | how many it leaves with none that do have one: the part that is a fault |

A method wins only by beating the rules on all four, with its F1 ahead in at
least 90% of 10,000 re-draws, under 50 ms for 95% of saves, and a reason in
words for every topic. With 140 saves each score is good to about ±8 points:
enough to see a big improvement, not a small one.

## The methods

- **A** `themes.py` as shipped. The app asks about a save's creator in two ways:
  re-filing the library counts the save itself among its creator's
  (`db._leans`), keeping one save doesn't (`db._creator_lean`). They can
  disagree, so both are scored, and a challenger has to beat the better.
- **B** the same rules, with the creator read as a share ("4 of 5 other saves")
  rather than a yes or no.
- **C** the topic whose confident saves this one's words are closest to, by a
  small language model on this machine, and by plain word counts to see whether
  the model earns its keep.
- **D** A first; B, then C, where A has nothing or only a hunch.
