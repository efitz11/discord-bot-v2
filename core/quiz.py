"""Sporcle-style list quiz: parsing, answer matching, and board rendering (no Discord I/O)."""
from __future__ import annotations

import difflib
import os
import random
import re
import unicodedata
from dataclasses import dataclass, field

EMBED_LIMIT = 4096
FUZZY_MIN_LEN = 5
FUZZY_RATIO = 0.85
WIDE_LABEL = 30        # labels longer than this go on their own line
_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}
WORDS_FILE = os.getenv("QUIZ_WORDS_FILE", "/usr/share/dict/words")
_common_words: set[str] | None = None


def _is_common_word(word: str) -> bool:
    """True if `word` is an ordinary lowercase English word (e.g. 'wood', 'call', 'young').
    Without a dictionary, every word is treated as common (the cautious choice)."""
    global _common_words
    if _common_words is None:
        try:
            with open(WORDS_FILE, encoding="utf-8", errors="ignore") as f:
                _common_words = {normalize(w) for w in f if w.strip().islower()}
        except OSError:
            _common_words = set()
    return word in _common_words if _common_words else True


def _capitalized_tokens(text: str) -> set[str]:
    """Normalized tokens that were capitalized in the original text, excluding the first word."""
    caps = set()
    for i, word in enumerate(text.split()):
        word = word.lstrip("\"'(*_~`")
        if i > 0 and word[:1].isupper():
            caps.update(normalize(word).split())
    return caps


def normalize(text: str) -> str:
    """Lowercase, strip accents/punctuation, collapse whitespace."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.lower().replace("'", "").replace("’", "").replace(".", "")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def _strip_suffix(norm: str) -> str:
    parts = norm.split()
    while len(parts) > 1 and parts[-1] in _SUFFIXES:
        parts.pop()
    return " ".join(parts)


@dataclass
class Slot:
    label: str          # shown on the board, e.g. "2005"
    answer: str         # display name, e.g. "Ryan Zimmerman"
    aliases: list[str] = field(default_factory=list)
    hint: str = ""      # optional custom hint, e.g. "MIL"
    extra_hints: list[str] = field(default_factory=list)   # further hints, revealed after `hint`

    @property
    def exact(self) -> bool:
        """Answers in quotes (song/movie titles) only match as a whole, never by last word."""
        a = self.answer.strip()
        return len(a) > 2 and a[0] in "\"“" and a[-1] in "\"”"

    @property
    def name(self) -> str:
        """The answer without display-only notes in parentheses: "Max Scherzer (2018)" -> "Max Scherzer"."""
        return " ".join(re.sub(r"\([^)]*\)", " ", self.answer).split()) or self.answer

    @property
    def note(self) -> list[str]:
        """Words in the answer's parentheses ("Bryce Harper (2015)" -> ["2015"]). In targeted
        mode a guess must include them too: "RF 2015 Harper"."""
        return [w for m in re.findall(r"\(([^)]*)\)", self.answer) for w in normalize(m).split()]

    def parts(self) -> list[str]:
        """Either-or answers: "Whit Merrifield / Steve Delabar" -> both names (either one counts)."""
        return [p.strip() for p in self.name.split(" / ") if normalize(p)] or [self.name]

    def hint_levels(self) -> list[str]:
        """Hints revealed in order: the custom hints (if any), then initials."""
        def initials(name: str) -> str:
            words = [w for w in name.split() if normalize(w) not in _SUFFIXES and normalize(w)]
            return " ".join(normalize(w)[0].upper() + "." for w in words)
        custom = [h for h in [self.hint, *self.extra_hints] if h]
        return custom + [" / ".join(initials(p) for p in self.parts())]

    @property
    def tag(self) -> str:
        """How a targeted guess names this slot: the label's first word ("2015", "3b", "c")."""
        parts = normalize(self.label).split()
        return parts[0] if parts else ""

    @property
    def key(self) -> str:
        """Identity of the player: slots with the same key are filled together."""
        return _strip_suffix(normalize(self.name))

    def full_keys(self) -> set[str]:
        keys = {self.key, normalize(self.name)}
        keys.update(_strip_suffix(normalize(p)) for p in self.parts())
        keys.update(_strip_suffix(normalize(a)) for a in self.aliases)
        keys.update(normalize(a) for a in self.aliases)
        return {k for k in keys if k}

    def last_name_keys(self) -> set[str]:
        """Last name, plus everything after the first name (e.g. 'de la cruz')."""
        keys = set()
        if self.exact:
            return keys
        for name in self.parts():
            words = _strip_suffix(normalize(name)).split()
            if len(words) >= 2:
                keys |= {words[-1], " ".join(words[1:])}
        return keys


    def to_line(self) -> str:
        """Back to the paste format: `label: Answer | alias ? hint ? hint`."""
        line = f"{self.label}: " + " | ".join([self.answer] + self.aliases)
        return line + "".join(f" ? {h}" for h in [self.hint, *self.extra_hints] if h)


class ParseError(ValueError):
    pass


def parse_list(text: str) -> list[Slot]:
    """Parse one answer per line: `label: Answer | alias ? hint ? hint`. Label, aliases and hints
    are optional; several hints are revealed in order."""
    slots: list[Slot] = []
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for i, line in enumerate(lines, 1):
        if ":" in line:
            label, rest = line.split(":", 1)
        elif "\t" in line:  # pasted from a spreadsheet
            label, rest = line.split("\t", 1)
        else:
            label, rest = str(i), line
        rest, *hints = rest.split("?")
        hints = [h.strip() for h in hints if h.strip()]
        names = [n.strip() for n in rest.split("|") if n.strip()]
        if not names or not normalize(names[0]):
            raise ParseError(f"Line {i} has no answer: `{line}`")
        slots.append(Slot(label=label.strip() or str(i), answer=names[0], aliases=names[1:],
                          hint=hints[0] if hints else "", extra_hints=hints[1:]))
    if not slots:
        raise ParseError("The list is empty.")
    return slots


@dataclass
class Quiz:
    title: str
    slots: list[Slot]
    starter_id: int
    filled: dict[int, int] = field(default_factory=dict)  # slot index -> user id
    board_message_id: int | None = None
    hints: dict[int, int] = field(default_factory=dict)   # slot index -> hint levels revealed
    targeted: bool = False  # guesses must name the slot too ("2015 Harper")
    intro: str = ""         # shown above the board, e.g. a stat line to identify

    # ── matching ─────────────────────────────────────────

    def _unfilled_keys(self) -> set[str]:
        return {s.key for i, s in enumerate(self.slots) if i not in self.filled}

    def match(self, guess: str) -> set[str]:
        """Return the player keys a guess refers to (empty if none / ambiguous)."""
        g = _strip_suffix(normalize(guess))
        if not g:
            return set()

        full = {s.key for s in self.slots if g in s.full_keys()}
        if full:
            return full

        # Full names (or aliases) also count inside a sentence: "is it ty wigginton lol".
        padded = f" {g} "
        in_sentence = {s.key for s in self.slots
                       if any(f" {k} " in padded for k in s.full_keys())}
        if in_sentence:
            return in_sentence

        # Last name only: must point at a single player among those still open,
        # otherwise fall back to all players with that last name (all already filled → no-op).
        by_last = {s.key for s in self.slots if g in s.last_name_keys()}
        if by_last:
            open_ = by_last & self._unfilled_keys()
            if len(open_) == 1:
                return open_
            return set() if open_ else by_last

        # Last names inside a sentence: "did Flores debut in 09?". Surnames that are also
        # ordinary words ("Call", "Wood", "Young") only count when capitalized mid-sentence,
        # so "knock on wood" doesn't fill James Wood.
        caps = _capitalized_tokens(guess)
        mentioned: dict[str, set[str]] = {}
        for s in self.slots:
            for k in s.last_name_keys():
                if f" {k} " in padded and all(w in caps or not _is_common_word(w) for w in k.split()):
                    mentioned.setdefault(k, set()).add(s.key)
        found: set[str] = set()
        for players in mentioned.values():
            open_ = players & self._unfilled_keys()
            if len(open_) == 1:          # skip surnames shared by 2+ open players
                found |= open_
        if found:
            return found

        if len(g) < FUZZY_MIN_LEN:
            return set()
        best_ratio, best = 0.0, set()
        for s in self.slots:
            for k in s.full_keys() | s.last_name_keys():
                if len(k) < FUZZY_MIN_LEN:
                    continue
                r = difflib.SequenceMatcher(None, g, k).ratio()
                if r > best_ratio:
                    best_ratio, best = r, {s.key}
                elif r == best_ratio and r > 0:
                    best.add(s.key)
        if best_ratio >= FUZZY_RATIO and len(best) == 1:
            return best
        return set()

    def _targets(self, text: str):
        """Targeted mode: for each word naming an open slot, yield (candidate slot indices,
        a sub-quiz of just those slots, the guess with the slot word and note words removed).
        Slots whose answer has a note ("(2015)") are only candidates if the guess includes it."""
        words = text.split()
        for pos, w in enumerate(words):
            tag = normalize(w)
            rest = words[:pos] + words[pos + 1:]
            open_ = [i for i, s in enumerate(self.slots) if tag and s.tag == tag and i not in self.filled]
            for note in dict.fromkeys(tuple(self.slots[i].note) for i in open_):
                remaining = list(rest)
                ok = True
                for n in note:
                    hit = next((j for j, r in enumerate(remaining) if normalize(r) == n), None)
                    if hit is None:
                        ok = False
                        break
                    remaining.pop(hit)
                if not ok:
                    continue
                cands = [i for i in open_ if tuple(self.slots[i].note) == note]
                sub = Quiz(title="", slots=[self.slots[i] for i in cands], starter_id=0)
                yield cands, sub, " ".join(remaining)

    def _guess_targeted(self, text: str) -> list[int]:
        for cands, sub, rest in self._targets(text):
            keys = sub.match(rest)
            hits = [i for i in cands if self.slots[i].key in keys]
            if hits:
                return hits
        return []

    def is_ambiguous(self, guess: str) -> bool:
        """True if the guess is a last name shared by 2+ players still open."""
        if self.targeted:
            return any(sub.is_ambiguous(rest) for _, sub, rest in self._targets(guess))
        g = _strip_suffix(normalize(guess))
        if not g or any(g in s.full_keys() for s in self.slots):
            return False
        open_ = {s.key for s in self.slots if g in s.last_name_keys()} & self._unfilled_keys()
        return len(open_) > 1

    def guess(self, text: str, user_id: int) -> list[int]:
        """Apply a guess; return the slot indices newly filled (all slots for that player,
        or just the named slot in targeted mode)."""
        if self.targeted:
            newly = self._guess_targeted(text)
        else:
            keys = self.match(text)
            newly = [i for i, s in enumerate(self.slots) if s.key in keys and i not in self.filled]
        for i in newly:
            self.filled[i] = user_id
        return newly

    # ── hints ───────────────────────────────────────────

    def hintable(self) -> list[int]:
        """Unsolved slots that still have a hint left to reveal."""
        return [i for i, s in enumerate(self.slots)
                if i not in self.filled and self.hints.get(i, 0) < len(s.hint_levels())]

    def give_hint(self, slot: int | None = None, rng: random.Random | None = None) -> int | None:
        """Reveal the next hint for `slot` (or a random least-hinted slot). Returns the slot, or None."""
        options = self.hintable()
        if slot is None:
            if not options:
                return None
            fewest = min(self.hints.get(i, 0) for i in options)
            slot = (rng or random).choice([i for i in options if self.hints.get(i, 0) == fewest])
        elif slot not in options:
            return None
        self.hints[slot] = self.hints.get(slot, 0) + 1
        return slot

    def shown_hints(self, i: int) -> str:
        return " · ".join(self.slots[i].hint_levels()[:self.hints.get(i, 0)])

    def to_text(self) -> str:
        return "\n".join(s.to_line() for s in self.slots)

    def replace_slots(self, new_slots: list[Slot]):
        """Swap in an edited list, carrying over found answers and revealed hints.
        A new slot inherits from the old slot with the same player (same label preferred)."""
        unused = list(range(len(self.slots)))
        filled: dict[int, int] = {}
        hints: dict[int, int] = {}
        for i, new in enumerate(new_slots):
            same = [j for j in unused if self.slots[j].key == new.key]
            j = next((j for j in same if self.slots[j].label == new.label), same[0] if same else None)
            if j is None:
                continue
            unused.remove(j)
            if j in self.filled:
                filled[i] = self.filled[j]
            shown = set(self.slots[j].hint_levels()[:self.hints.get(j, 0)])
            # Reveal up to the last hint that was already visible (e.g. initials stay shown
            # even if a new custom hint now comes before them).
            levels = new.hint_levels()
            count = max((k + 1 for k, h in enumerate(levels) if h in shown), default=0)
            if count:
                hints[i] = count
        self.slots, self.filled, self.hints = new_slots, filled, hints

    @property
    def done(self) -> bool:
        return len(self.filled) == len(self.slots)

    # ── rendering ───────────────────────────────────────

    def progress(self) -> str:
        return f"{len(self.filled)}/{len(self.slots)}"

    def render(self, reveal: bool = False) -> str:
        width = max(len(s.label) for s in self.slots)
        # Long labels (e.g. career chains) would wrap if padded: put each on its own line instead.
        wide = width > WIDE_LABEL
        lines = []
        for i, s in enumerate(self.slots):
            label = f"`{s.label}`\n↳" if wide else f"`{s.label.rjust(width)}`"
            if i in self.filled:
                lines.append(f"{label} **{s.answer}** — <@{self.filled[i]}>")
            elif reveal:
                lines.append(f"{label} ❌ *{s.answer}*")
            else:
                hint = self.shown_hints(i)
                lines.append(f"{label} ` {'_' * 12} `" + (f" 💡 {hint}" if hint else ""))
        return "\n".join(lines)

    def max_render_len(self) -> int:
        """Length of the board when every slot is filled (worst case for the embed limit)."""
        width = max(len(s.label) for s in self.slots)
        wide = width > WIDE_LABEL
        fake_mention = len("<@123456789012345678901>")
        total = len(self.intro) + 1 if self.intro else 0
        for s in self.slots:
            label = f"`{s.label}`\n↳" if wide else f"`{s.label.rjust(width)}`"
            total += max(len(f"{label} **{s.answer}** — ") + fake_mention,
                         len(f"{label} ` {'_' * 12} ` 💡 ") + len(" · ".join(s.hint_levels()))) + 1
        return total

    def leaderboard(self) -> list[tuple[int, int]]:
        """[(user_id, count)] sorted by count desc. Duplicate slots count once per player,
        except in targeted mode where each slot was guessed separately."""
        counts: dict[int, set] = {}
        for i, uid in self.filled.items():
            counts.setdefault(uid, set()).add(i if self.targeted else self.slots[i].key)
        return sorted(((u, len(k)) for u, k in counts.items()), key=lambda t: -t[1])

    # ── persistence ─────────────────────────────────────

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "starter_id": self.starter_id,
            "board_message_id": self.board_message_id,
            "slots": [{"label": s.label, "answer": s.answer, "aliases": s.aliases, "hint": s.hint,
                       "extra_hints": s.extra_hints} for s in self.slots],
            "hints": {str(k): v for k, v in self.hints.items()},
            "filled": {str(k): v for k, v in self.filled.items()},
            "targeted": self.targeted,
            "intro": self.intro,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Quiz":
        return cls(
            title=d["title"],
            starter_id=d["starter_id"],
            board_message_id=d.get("board_message_id"),
            slots=[Slot(**s) for s in d["slots"]],
            filled={int(k): v for k, v in d.get("filled", {}).items()},
            hints={int(k): v for k, v in d.get("hints", {}).items()},
            targeted=d.get("targeted", False),
            intro=d.get("intro", ""),
        )
