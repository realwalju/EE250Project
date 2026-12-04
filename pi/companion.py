"""The desk companion's brain: mood, quick reactions and LLM recaps.

Quick reactions (tilt, wins, late nights) are templates so they appear
instantly. Post-match recaps go to the LLM in a background thread, so a slow
or failed API call never blocks the hub. Without an API key, recaps fall back
to a template.

Set ANTHROPIC_API_KEY in pi/.env (gitignored) to enable LLM recaps.

AI-assisted: initial version generated with Claude (Anthropic), then reviewed
and tested by the team.
"""

import os
import random
import threading
import time
from datetime import datetime

DEFAULT_MODEL = "claude-haiku-5-5"
MODEL = os.environ.get("ANTHROPIC_MODEL", DEFAULT_MODEL)

PERSONALITY = (
    "You are a small, sarcastic but supportive desk companion who lives on an "
    "e-ink screen next to a Fortnite player. You speak in short, punchy lines "
    "like a friend roasting them on stream. Never use emoji."
)

REACTIONS = {
    "start": ["Drop in. Let's go.", "Bus is moving. Focus up.", "Locked in. Don't land dumb."],
    "elim": ["Got one!", "Clean. Do it again.", "That's an elim.", "Sent them back to the lobby.",
             "Okay, I saw that. Nice shot.", "One down. Keep that momentum."],
    "multi": ["Another one! You're cooking.", "DOUBLE. Who is this?", "Okay, chill. Leave some for everyone."],
    "knocked": ["Uh oh. Get up!", "Knocked?! Rez, rez, rez.", "That was not the plan.",
                "Plot twist. Find some cover.", "Still in this. Crawl to cover."],
    "tilt": ["Breathe. The desk didn't do anything.", "Easy. That desk is innocent.",
             "Tilt detected. Maybe hydrate?"],
    "win": ["VICTORY ROYALE. Who even are you?", "A win! I'm telling everyone.",
            "Crown secured. Insufferable now."],
    "loss": ["Back to the bus.", "We don't talk about that one.", "Shake it off. Requeue."],
    "clip": ["Clipped! That's going in the montage.", "Saved. The internet will see this.",
             "Clip it. Frame it. Post it."],
    "study": ["Study mode. I'll be quiet. Mostly.", "Books out. Fortnite can wait."],
    "lobby": ["Back in the lobby. Ready when you are.", "Break's over. Dropping in?"],
    "late": ["It's {time}. Your bed misses you.", "{time} already? One more game turns into five."],
    "interact": ["You rang? Your emotional support robot is here.",
                 "Boop received. Carry on, legend."],
}

# Which face each reaction uses. Some have a few options so it doesn't get stale.
MOODS = {
    "start": ["focused"], "elim": ["excited"], "multi": ["excited"],
    "knocked": ["surprised"], "tilt": ["worried", "annoyed"], "win": ["happy"],
    "loss": ["smug", "sad"], "clip": ["excited"], "study": ["calm"], "lobby": ["neutral"],
    "late": ["sleepy"], "interact": ["playful"],
}

# In-match reactions are "soft": the e-ink shows them on its next allowed
# refresh instead of forcing one, so a long fight doesn't make it flash nonstop.
SOFT = {"start", "elim", "multi", "knocked", "clip"}
MULTI_WINDOW = 15.0  # an elim within this many seconds of the last one = multi


def load_env(path=os.path.join(os.path.dirname(__file__), ".env")):
    """Tiny .env loader so we don't need python-dotenv."""
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"'))


class Companion:
    def __init__(self, on_update=None):
        load_env()
        self.on_update = on_update or (lambda urgent=True: None)  # called whenever the message changes
        self.mood = "neutral"
        self.message = "Hey. Let's play."
        self.last_recap = None
        self.session = {"games": 0, "wins": 0, "elims": 0, "tilts": 0}
        self._client = None
        self._lock = threading.Lock()
        self._last_elim = None
        self._last_late = None
        self._revision = 0
        self._recap_gen = 0  # bumped per match end, so only the newest recap is kept
        self._match_records = {}  # match_id -> (elims, won) so reboots/wins don't double-count

    # ---------- state ----------
    def snapshot(self):
        with self._lock:
            return {"mood": self.mood, "message": self.message,
                    "last_recap": self.last_recap, "session": dict(self.session)}

    def _say(self, mood, message, urgent=True):
        with self._lock:
            self.mood, self.message = mood, message
            self._revision += 1
            revision = self._revision
        self.on_update(urgent)
        return revision

    # ---------- quick reactions (instant, no LLM) ----------
    def react(self, kind, **fmt):
        kind = "start" if kind == "match_start" else kind
        mood = random.choice(MOODS[kind])
        if kind == "tilt":
            with self._lock:
                self.session["tilts"] += 1
        return self._say(mood, random.choice(REACTIONS[kind]).format(**fmt), urgent=kind not in SOFT)

    def reset_session(self):
        """Zero the session stats (dashboard reset). Pending recaps are dropped."""
        with self._lock:
            self.session = {"games": 0, "wins": 0, "elims": 0, "tilts": 0}
            self._match_records.clear()
            self.last_recap = None
            self._recap_gen += 1

    def reset_match(self):
        with self._lock:
            self._last_elim = None

    def on_game_event(self, etype, now=None):
        """Live reactions during a match (match end is handled by on_match_end)."""
        now = time.monotonic() if now is None else now
        if etype == "match_start":
            self.reset_match()
            self.react("start")
        elif etype == "elim":
            with self._lock:
                multi = self._last_elim is not None and now - self._last_elim < MULTI_WINDOW
                self._last_elim = now
            self.react("multi" if multi else "elim")
        elif etype == "knocked":
            self.react("knocked")

    def check_late_night(self, now=None):
        """After midnight -> sleepy nudge, at most once every 30 min. Returns True if it reacted."""
        now = now or datetime.now()
        ts = now.timestamp()
        with self._lock:
            if not 0 <= now.hour < 5 or self.mood == "sleepy":
                return False
            if self._last_late is not None and ts - self._last_late < 1800:
                return False
            self._last_late = ts
        self.react("late", time=now.strftime("%I:%M %p").lstrip("0"))
        return True

    # ---------- post-match ----------
    def on_match_end(self, summary):
        mid = summary["match_id"]
        elims = summary.get("elims", 0)
        won = summary["result"] == "win"
        with self._lock:
            self._recap_gen += 1
            gen = self._recap_gen
            prev = self._match_records.get(mid)
            if prev is None:
                self.session["games"] += 1
                self.session["elims"] += elims
                if won:
                    self.session["wins"] += 1
            else:
                prev_elims, prev_won = prev
                self.session["elims"] += elims - prev_elims
                if won and not prev_won:
                    self.session["wins"] += 1
                elif prev_won and not won:
                    self.session["wins"] -= 1
            self._match_records[mid] = (elims, won)
        revision = self.react("win" if won else "loss")
        threading.Thread(target=self._recap, args=(summary, revision, gen), daemon=True).start()

    def _recap(self, summary, revision, gen):
        text = self._llm_recap(summary) or self._template_recap(summary)
        with self._lock:
            # A slow response must not replace a newer recap (another match, or
            # this match's squad win after your loss), or the current
            # face/message after another game event or button press.
            if gen != self._recap_gen:
                return
            self.last_recap = {"match_id": summary["match_id"], "text": text, "ts": time.time()}
            if revision != self._revision:
                return
            self.message = text
            self._revision += 1
        self.on_update(True)

    def _template_recap(self, s):
        minutes = s["duration_s"] / 60
        verdict = "Won it." if s["result"] == "win" else "Didn't make it."
        return f"{verdict} {s['elims']} elims, knocked {s['knocks']}x in {minutes:.1f} min."

    @staticmethod
    def _extract_text(resp):
        for block in getattr(resp, "content", ()):
            if getattr(block, "type", None) == "text" and getattr(block, "text", None):
                return block.text.strip()
        return None

    def _get_client(self):
        with self._lock:
            if self._client is None:
                import anthropic
                self._client = anthropic.Anthropic(timeout=20.0)
            return self._client

    def _llm_recap(self, s):
        if not os.environ.get("ANTHROPIC_API_KEY"):
            return None
        try:
            client = self._get_client()
            model = os.environ.get("ANTHROPIC_MODEL") or MODEL
            with self._lock:
                session = dict(self.session)
            timeline = ", ".join(f"{e['t']:.0f}s {e['type']}" for e in s["timeline"])
            reboots = s.get("reboots", 0)
            prompt = (
                f"Match result: {s['result']}. Eliminations: {s['elims']}. "
                f"Times knocked: {s['knocks']}. Reboots: {reboots}. Duration: {s['duration_s']:.0f}s.\n"
                f"Timeline: {timeline}\n"
                f"Session so far: {session['games']} games, {session['wins']} wins, "
                f"{session['tilts']} tilts.\n\n"
                "Write a recap for the e-ink screen: at most 2 short sentences, under "
                "140 characters total, with one concrete tip based on the timeline."
            )
            kwargs = {
                "model": model,
                "max_tokens": 160,
                "system": PERSONALITY,
                "thinking": {"type": "disabled"},
                "messages": [{"role": "user", "content": prompt}],
            }
            try:
                resp = client.messages.create(**kwargs)
            except Exception as err:
                # Fallback if ANTHROPIC_MODEL overrides to a model that rejects thinking={"type":"disabled"}
                if "thinking" in str(err).lower():
                    kwargs.pop("thinking", None)
                    kwargs["max_tokens"] = 320
                    resp = client.messages.create(**kwargs)
                else:
                    raise
            return self._extract_text(resp)
        except Exception as e:  # network down, bad key, etc. -> template instead
            print(f"LLM recap failed: {e}")
            return None
