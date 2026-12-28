"""A second opinion on the replies the rules cannot read.

The rules in ``app.inbox.replies`` are written to be precise: they name a reply only when a
known phrase is in it, and leave the rest ``unknown``. This is a multinomial naive Bayes
classifier, trained on the made-up examples in :mod:`~app.analysis.reply_examples`, that
offers a reading of those. It is a hint beside "needs reading" and nothing acts on it: no
status changes, no follow-up is cancelled and nobody is blocked.

Pure arithmetic, like the rest of ``app.analysis``, so it tests without a database.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable
from functools import lru_cache
from itertools import pairwise
from math import exp, log

from app.analysis.reply_examples import EXAMPLES
from app.quoting import strip_quoted

#: A reading less probable than this is not shown. It is the lowest of the values tried at
#: which leaving each training example out in turn never read an invitation as a refusal
#: (tests/test_reply_model.py repeats it). The replies held out for measuring played no part.
MIN_PROBABILITY = 0.9

_SMOOTHING = 0.5
_WORD = re.compile(r"[a-z]+")
#: Too common to tell one reply from another. "not", "no", "ne" and "pas" are deliberately
#: not here.
_COMMON_WORDS = """
a an the to of in on at for and or is are be we you your our us i it this that with from have
has can could would will please thanks thank bonjour merci nous vous votre vos notre nos je
il elle on le la les un une de des du d l et ou au aux en dans pour sur est sont ce cette ces
que qui me se s n c j
"""
_FILLER = frozenset(_COMMON_WORDS.split())


def features(text: str) -> list[str]:
    """Word beginnings and pairs of them, without case or accents.

    Five letters are enough to count "recrutons" and "recrutement" as the same thing in
    either language. Pairs keep the filler words, so "not hiring" and "we are hiring" differ.
    """
    folded = unicodedata.normalize("NFKD", text.lower())
    words = _WORD.findall("".join(c for c in folded if not unicodedata.combining(c)))
    stems = [word[:5] for word in words]
    telling = [stem for word, stem in zip(words, stems, strict=True) if word not in _FILLER]
    return telling + [f"{first} {second}" for first, second in pairwise(stems)]


class ReplyModel:
    """Trained on ``(kind, text)`` pairs. ``other`` is a kind that is never offered."""

    def __init__(self, examples: Iterable[tuple[str, str]]) -> None:
        self._counts: dict[str, Counter[str]] = {}
        for kind, text in examples:
            self._counts.setdefault(kind, Counter()).update(features(text))
        self._vocabulary = set().union(*self._counts.values())
        self._totals = {kind: sum(counts.values()) for kind, counts in self._counts.items()}

    def probabilities(self, text: str) -> dict[str, float]:
        """How likely each kind is, every kind being as likely as another beforehand."""
        known = [f for f in features(text) if f in self._vocabulary]
        spread = _SMOOTHING * len(self._vocabulary)
        scores = {
            kind: sum(log((counts[f] + _SMOOTHING) / (self._totals[kind] + spread)) for f in known)
            for kind, counts in self._counts.items()
        }
        top = max(scores.values())
        weights = {kind: exp(score - top) for kind, score in scores.items()}
        total = sum(weights.values())
        return {kind: weight / total for kind, weight in weights.items()}

    def guess(self, body: str) -> str:
        """``interest``, ``refusal``, ``on_file``, or ``""`` when it will not say."""
        probabilities = self.probabilities(strip_quoted(body))
        kind, probability = max(probabilities.items(), key=lambda item: item[1])
        return kind if kind != "other" and probability >= MIN_PROBABILITY else ""


@lru_cache(maxsize=1)
def _trained() -> ReplyModel:
    return ReplyModel(EXAMPLES)


def guess(body: str) -> str:
    return _trained().guess(body)
