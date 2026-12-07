"""Screen-capture event detector for the gaming PC.

Grabs the screen ~10 times a second (it only reads pixels like OBS does and
never touches the game process), looks for on-screen messages using template
matching, confirms each event across several frames, and publishes it to the
Pi over MQTT. It also reports which app is in focus, so the companion knows
gaming from studying.

How detection works:
  1. pc/templates/<event>/*.png hold small cropped images of the on-screen
     message for each event (e.g. the "VICTORY ROYALE" text). Make them from
     your own screenshots, see pc/templates/README.md.
  2. Each frame is converted to grayscale and resized so its HUD is a fixed
     size (WORK_HEIGHT), so any screen resolution looks the same to the
     matcher. Then cv2.matchTemplate slides each template over the event's search
     region at a few scales and returns a 0-1 similarity score.
  3. A score above the event's threshold counts as "seen". ConfirmFilter only
     reports an event once it's seen in 2 of the last 3 frames, and a banner
     that stays up for several seconds counts once.
  4. Kills are counted, not just seen: the kill banner's level ("DOUBLE ELIM!"
     = 2) and the number of stacked "ENEMY ELIMINATED" popups give how many
     kills are on screen, and KillCounter sends one "elim" per new kill, so
     back-to-back kills are both counted.

Speed matters: a short kill popup is only on screen for ~1-2 s, so the loop
has to run several times a second. Templates are matched in parallel threads,
are pre-scaled once at startup, and the slow full-screen checks (death screen,
victory) only run every few frames because those screens stay up for seconds.

Usage:
  python detector.py --broker <PI_IP>                  # run live
  python detector.py --broker <PI_IP> --debug          # also print scores
  python detector.py --save-every 2                    # save a screenshot every 2 s
  python detector.py --test recordings                 # score saved screenshots offline
  python detector.py --crop shot.png 100 200 400 250 --event elim --name banner
                                                       # save a template (any resolution)

AI-assisted: initial version generated with Claude (Anthropic), then reviewed
and tested by the team.
"""

import argparse
import fnmatch
import glob
import json
import os
import sys
import time

import cv2
import numpy as np

T_GAME = "desk/game/event"
T_ACTIVITY = "desk/pc/activity"
T_STATUS = "desk/status/desk-detector"

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_DIR = os.path.join(HERE, "templates")

EVENTS = ["match_start", "elim", "knocked", "eliminated", "victory", "spectating"]
# "spectating" is never sent to the Pi. While you spectate a teammate their
# kill banners and knocks show on your screen, and the Pi would read your next
# "kill" as a reboot - so elim/knocked aren't sent while it's on screen (or was
# in the last SPECTATING_HOLD seconds). Optional: no templates = no effect.
SPECTATING_HOLD = 3.0

# Where on screen to look for each event, as fractions of the screen
# (left, top, width, height). The default is a wide center area; tighten a
# region once you know where the message appears - it's faster and avoids
# false matches.
CENTER = (0.15, 0.05, 0.70, 0.85)
SEARCH_REGIONS = {event: CENTER for event in EVENTS}
SEARCH_REGIONS["elim"] = (0.15, 0.05, 0.85, 0.85)  # "+300 ENEMY ELIMINATED" pops up at the right edge
SEARCH_REGIONS["eliminated"] = (0.15, 0.0, 0.70, 0.90)  # "ELIMINATED BY" sits at the very top edge
SEARCH_REGIONS["knocked"] = (0.0, 0.85, 0.30, 0.15)   # red health bar + X icon, bottom-left
SEARCH_REGIONS["spectating"] = (0.0, 0.0, 1.0, 1.0)  # whole screen until we know where the label sits

# Some messages always appear in the same spot, so their templates only search
# a small box there (much faster than the whole event region, and fewer false
# matches). Patterns match "<event>/<file name>"; others use SEARCH_REGIONS.
KILL_POPUP = (0.70, 0.30, 0.30, 0.40)   # "+300 ENEMY ELIMINATED" stack, right side
KILL_BANNER = (0.30, 0.62, 0.40, 0.25)  # "ELIMINATION!" / "DOUBLE ELIM!", bottom centre
TEMPLATE_REGIONS = [
    ("elim/*enemy_eliminated*", KILL_POPUP),
    ("elim/*elimination_banner*", KILL_BANNER),
    ("elim/*eliminated_center*", (0.25, 0.55, 0.50, 0.35)),
    ("elim/*double_elim*", KILL_BANNER),
    ("elim/*triple_elim*", KILL_BANNER),
    ("elim/*quad_elim*", KILL_BANNER),
    ("eliminated/*eliminated_by_top*", (0.25, 0.0, 0.50, 0.25)),
    ("eliminated/*you_placed*", (0.25, 0.30, 0.50, 0.45)),
    ("victory/*victory_badge*", (0.30, 0.0, 0.40, 0.30)),  # "#1 VICTORY ROYALE" / "#1 INFINITE ROYALE" badge, top centre
    ("match_start/*", (0.42, 0.42, 0.36, 0.26)),  # "Space TO JUMP" on the bus, right of the crosshair
]

# Templates of white HUD text drawn straight over the game world (no dark
# plate behind it) are matched on a "white pixels only" mask instead of plain
# grayscale. Otherwise the map scrolling under the bus changes the score from
# frame to frame (0.58-0.85 for the same prompt) and the event gets missed.
WHITE_TEXT = ["match_start/*"]
WHITE_LEVEL = 225  # gray level that counts as white text

# How many kills a banner means: "DOUBLE ELIM!" = 2, etc. Matched by file name;
# any other elim template means 1. Popups ("ENEMY ELIMINATED") are counted
# instead: each stacked popup is one kill.
KILL_LEVELS = [("*quad*", 4), ("*triple*", 3), ("*double*", 2)]
POPUP_PATTERN = "elim/*enemy_eliminated*"

# A score this high is trusted from a single frame (frames without the
# message stay under ~0.75), see ConfirmFilter.
STRONG_SCORE = 0.88

# Similarity needed to count as "seen" (0-1). Tune with --test / --debug.
THRESHOLDS = {event: 0.80 for event in EVENTS}
# Kill templates search small boxes (TEMPLATE_REGIONS). Live kills score ~0.8+,
# frames without a kill stay under ~0.70 in those boxes.
THRESHOLDS["elim"] = 0.76
# White-text jump prompt: bus frames score 0.83-0.92, the look-alike
# "Space TO HURDLE" prompt in the same spot scores up to ~0.76.
THRESHOLDS["match_start"] = 0.82
# Once a kill message is on screen it only counts as gone when its score falls
# this far below the threshold, so one blurry frame doesn't make a held banner
# look like two kills.
KILL_HOLD_MARGIN = 0.12

# Frames (out of the last frames+1) an event must be seen in before it's sent.
# The bus prompt stays up for a long time and a false match_start would reset
# the match on the Pi, so it needs more evidence.
CONFIRM_FRAMES = {event: 2 for event in EVENTS}
CONFIRM_FRAMES["match_start"] = 3

# Seconds before the same event can be sent again. The bus prompt is up for
# 10-40 s and can drop out for a moment (the bus turns, a teammate's marker
# covers it), so match_start is locked out for a while - a new match can't
# start that soon anyway.
COOLDOWNS = {event: 3.0 for event in EVENTS}
COOLDOWNS["match_start"] = 90.0
# You stay knocked for up to a minute and the red bar drops out of detection
# now and then; a revive takes ~10 s, so a real second knock can't come sooner.
COOLDOWNS["knocked"] = 15.0
# After a win the badge, the summary screen and the menus behind it come and
# go for a minute; a new match can't be won within 5 minutes anyway.
COOLDOWNS["victory"] = 300.0

# The kill that wins the match is never on screen: the HUD disappears the
# instant the last enemy dies and the crown/victory animation plays, with no
# banner, popup or counter update. So a victory while you're alive (HUD seen
# just before, not dead or spectating) counts one final kill, sent before the
# victory event so the Pi still counts it in the match. Turn this off if
# your teammates often get the last kill.
VICTORY_KILL = True

# Seconds an event must be completely gone before it can count again. The
# knocked bar is on screen the whole time you're down - a couple of missed
# frames mustn't make one knock count as several.
END_AFTER = {"knocked": 8.0}

# Victory stays up for seconds, so it's only checked every SLOW_EVERY frames.
# Eliminated and spectating run every frame so the HUD kill counter pauses
# immediately when you die instead of reading your killer's/teammate's HUD.
SLOW_EVENTS = {"victory"}
SLOW_EVERY = 3

# Resolution independence: Fortnite sizes its HUD to the largest 16:9 area
# that fits the screen, so the HUD scales with min(height, width * 9/16)
# (on a 16:10 laptop that's the width, not the height). Templates are stored
# as if that size were TEMPLATE_HEIGHT, and every frame is resized so it is
# WORK_HEIGHT before matching. So a 1920x1080 PC and a 2880x1800 laptop share
# screenshots and templates. Use --crop to save templates; it rescales.
TEMPLATE_HEIGHT = 1080
WORK_HEIGHT = 900           # matching resolution; lower = faster, less precise
# Small text matches only within ~3% of its size. Templates cut on the laptop
# match PC frames best at 0.95 and the other way around at 1.05; 0.9/1.1 never
# won on the recordings and cost 40% more time.
SCALES = (0.95, 1.0, 1.05)


# ---------- image helpers ----------
def _gray(img_bgr):
    return cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY) if img_bgr.ndim == 3 else img_bgr


def _resize(gray, scale):
    if scale == 1.0:
        return gray
    interp = cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR
    return cv2.resize(gray, None, fx=scale, fy=scale, interpolation=interp)


def hud_height(shape):
    """Height of the 16:9 area the HUD is laid out in (see above)."""
    h, w = shape[:2]
    return min(h, w * 9 / 16)


def prep_frame(frame_bgr):
    """Full screenshot -> grayscale, scaled so its HUD is WORK_HEIGHT."""
    return _resize(_gray(frame_bgr), WORK_HEIGHT / hud_height(frame_bgr.shape))


def prep_template(img_bgr):
    """Template stored at TEMPLATE_HEIGHT scale -> same scale as prep_frame output."""
    return _resize(_gray(img_bgr), WORK_HEIGHT / TEMPLATE_HEIGHT)


def save_template(frame_path, box, event, name, folder=None):
    """Crops box=(x0, y0, x1, y1) in the screenshot's own pixels and saves it,
    rescaled to TEMPLATE_HEIGHT, as templates/<event>/<name>.png."""
    frame = cv2.imread(frame_path)
    if frame is None:
        raise SystemExit(f"can't read {frame_path}")
    h, w = frame.shape[:2]
    x0, y0, x1, y1 = box
    x0, x1 = max(0, x0), min(w, x1)
    y0, y1 = max(0, y0), min(h, y1)
    if x1 <= x0 or y1 <= y0:
        raise SystemExit(f"invalid crop box {box} for {w}x{h} image")
    crop = frame[y0:y1, x0:x1]
    scale = TEMPLATE_HEIGHT / hud_height(frame.shape)
    if scale != 1.0:
        crop = cv2.resize(crop, None, fx=scale, fy=scale,
                          interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC)
    out_dir = os.path.join(folder or TEMPLATE_DIR, event)
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, name if name.endswith(".png") else name + ".png")
    cv2.imwrite(out, crop)
    return out


def crop_frac(img, region):
    h, w = img.shape[:2]
    left, top, width, height = region
    x0, y0 = int(left * w), int(top * h)
    return img[y0:y0 + int(height * h), x0:x0 + int(width * w)]


def _matches(event, filename, patterns):
    key = f"{event}/{filename}"
    return any(fnmatch.fnmatch(key, p) for p in patterns)


def template_region(event, filename):
    key = f"{event}/{filename}"
    for pattern, region in TEMPLATE_REGIONS:
        if fnmatch.fnmatch(key, pattern):
            return region
    return SEARCH_REGIONS[event]


def white_mask(gray):
    """Keeps only bright text pixels (blurred a little so 1-px shifts still match)."""
    return cv2.GaussianBlur((gray >= WHITE_LEVEL).astype(np.float32), (3, 3), 0)


class Template:
    """One template image, pre-scaled to every size in SCALES."""

    def __init__(self, event, name, gray):
        self.event, self.name = event, name
        self.region = template_region(event, name)
        self.white = _matches(event, name, WHITE_TEXT)
        self.popup = event == "elim" and _matches(event, name, [POPUP_PATTERN])
        self.level = 1
        for pattern, level in KILL_LEVELS:
            if fnmatch.fnmatch(name, pattern):
                self.level = level
                break
        base = white_mask(gray) if self.white else gray
        self.scaled = []
        for s in SCALES:
            t = base if s == 1.0 else cv2.resize(base, None, fx=s, fy=s)
            if t.std() > (0.01 if self.white else 1):  # blank template would divide by zero
                self.scaled.append(t)


def load_templates(folder=TEMPLATE_DIR):
    """Returns {event: [Template, ...]} for events that have templates."""
    templates = {}
    for event in EVENTS:
        tmpls = []
        for path in sorted(glob.glob(os.path.join(folder, event, "*.png"))):
            img = cv2.imread(path)
            if img is not None:
                tmpls.append(Template(event, os.path.basename(path), prep_template(img)))
        if tmpls:
            templates[event] = tmpls
    return templates


def _match(region_img, tmpl, peak_min=None):
    """Best score of one template over its region (all scales). If peak_min is
    given, also returns every separate spot scoring >= peak_min as
    [(y, score)] - used to count stacked kill popups."""
    best, best_map, best_h = 0.0, None, 0
    for t in tmpl.scaled:
        if t.shape[0] > region_img.shape[0] or t.shape[1] > region_img.shape[1]:
            continue
        result = cv2.matchTemplate(region_img, t, cv2.TM_CCOEFF_NORMED)
        score = float(result.max())
        if score > best:
            best, best_map, best_h = score, result, t.shape[0]
    peaks = []
    if peak_min is not None and best_map is not None:
        r = best_map.copy()
        for _ in range(6):
            _, score, _, (x, y) = cv2.minMaxLoc(r)
            if score < peak_min:
                break
            peaks.append((y, score))
            r[max(0, y - best_h // 2):y + best_h // 2 + 1, :] = -1  # one popup per row band
    return best, peaks, best_h


def red_fraction(frame_bgr, region):
    """Share of strongly red pixels in a region. The knocked health bar is red,
    a healthy one is green, and in grayscale the two look almost the same."""
    b, g, r = cv2.split(crop_frac(frame_bgr, region).astype(np.int16))
    return float(((r > 150) & (g < 90) & (r - b > 60)).mean())


KNOCKED_MIN_RED = 0.02  # the red bar fills ~5% of the knocked search region


def _count_popups(peaks):
    """peaks: [(y, score, height)] from all popup templates (region pixels).
    Different templates find the same popup, so merge spots on the same row."""
    rows = []
    for y, score, h in sorted(peaks, key=lambda p: -p[1]):
        if all(abs(y - ry) > 0.6 * max(h, rh) for ry, rh in rows):
            rows.append((y, h))
    return len(rows)


class Detection(dict):
    """{event: best score} plus kill counting info:
    kills      - kills on screen right now (banner level / popup count)
    kills_hold - same, at the lower "still there" threshold
    kill_score - best elim template score
    banner, banner_hold, banner_score - the same for the banner/centre text only
    popup, popup_hold, popup_score    - the same for the "ENEMY ELIMINATED" popups only
    (Fortnite shows the popup ~5 s after the banner for the same kill, so
    the two are counted separately and matched up by KillMerger.)"""
    kills = kills_hold = banner = banner_hold = popup = popup_hold = 0
    kill_score = banner_score = popup_score = 0.0


def detect(frame_bgr, templates, pool=None, skip=()):
    """Returns a Detection ({event: best score}) for every event with templates,
    except events in `skip`. `pool` (a ThreadPoolExecutor) matches templates
    in parallel - OpenCV releases the GIL, so this scales with CPU cores."""
    gray = prep_frame(frame_bgr)
    thr, hold = THRESHOLDS["elim"], THRESHOLDS["elim"] - KILL_HOLD_MARGIN
    crops = {}
    jobs = []
    for event, tmpls in templates.items():
        if event in skip:
            continue
        for tmpl in tmpls:
            key = (tmpl.region, tmpl.white)
            if key not in crops:
                c = crop_frac(gray, tmpl.region)
                crops[key] = white_mask(c) if tmpl.white else c
            jobs.append((tmpl, crops[key], hold if tmpl.popup else None))

    run = lambda job: _match(job[1], job[0], job[2])  # noqa: E731
    results = list(pool.map(run, jobs)) if pool else [run(j) for j in jobs]

    scores = Detection()
    popup_peaks = []
    level = level_hold = 0
    for (tmpl, _, _), (score, peaks, h) in zip(jobs, results):
        scores[tmpl.event] = max(scores.get(tmpl.event, 0.0), score)
        if tmpl.event != "elim":
            continue
        if tmpl.popup:
            popup_peaks += [(y, s, h) for y, s in peaks]
            scores.popup_score = max(scores.popup_score, score)
        else:
            scores.banner_score = max(scores.banner_score, score)
            level = max(level, tmpl.level if score >= thr else 0)
            level_hold = max(level_hold, tmpl.level if score >= hold else 0)
    if "elim" in scores:
        scores.kill_score = scores["elim"]
        scores.banner, scores.banner_hold = level, max(level, level_hold)
        scores.popup = _count_popups([p for p in popup_peaks if p[1] >= thr])
        scores.popup_hold = max(scores.popup, _count_popups(popup_peaks))
        scores.kills = max(scores.banner, scores.popup)
        scores.kills_hold = max(scores.banner_hold, scores.popup_hold)

    # Knocked needs the bar to actually be red, not just bar-shaped
    if "knocked" in scores and red_fraction(frame_bgr, SEARCH_REGIONS["knocked"]) < KNOCKED_MIN_RED:
        scores["knocked"] = min(scores["knocked"], 0.5)
    return scores


class ConfirmFilter:
    """Only report an event once it's seen in `frames` of the last frames+1
    checks (so one bad frame doesn't reset it), or right away if it's seen with
    a very high score (`strong` events) - a short banner may only land in one
    frame. Each appearance is reported once: it only counts as gone after
    `end_misses` checks in a row without it (one blurry frame in a 10 s victory
    screen must not make it fire twice), and the same event is ignored for
    `cooldown` seconds afterward. `frames` and `cooldown` can be a number or
    {event: number}. `end_after` ({event: seconds}) makes an event also stay
    "the same appearance" until it's been gone that long (knocked bar)."""

    def __init__(self, frames=2, cooldown=3.0, end_misses=2, end_after=None):
        self.frames = frames
        self.cooldown = cooldown
        self.end_misses = end_misses
        self.end_after = end_after or {}
        self.last_seen = {}
        self.history = {}    # event -> recent seen/not-seen checks
        self.misses = {}
        self.fired = set()   # events already reported for the current appearance
        self.last_sent = {}

    def _need(self, name):
        return self.frames.get(name, 2) if isinstance(self.frames, dict) else self.frames

    def _cooldown(self, name):
        return self.cooldown.get(name, 3.0) if isinstance(self.cooldown, dict) else self.cooldown

    def update(self, seen, now, strong=(), checked=None):
        """seen: event names detected in this frame; strong: the subset seen
        with a score high enough to trust a single frame; checked: events that
        were actually looked for this frame (default: all), so skipped slow
        checks don't count as misses. Returns confirmed events."""
        confirmed = []
        names = set(self.history) | set(seen)
        for name in names:
            if checked is not None and name not in checked:
                continue
            need = self._need(name)
            hist = self.history.setdefault(name, [])
            hist.append(name in seen)
            del hist[:-(need + 1)]
            if name not in seen:
                self.misses[name] = self.misses.get(name, 0) + 1
                gone_for = now - self.last_seen.get(name, now)
                if self.misses[name] >= self.end_misses and gone_for >= self.end_after.get(name, 0):
                    self.fired.discard(name)
                continue
            self.misses[name] = 0
            self.last_seen[name] = now
            if name in self.fired:
                continue
            last = self.last_sent.get(name)
            recently = last is not None and now - last < self._cooldown(name)
            if (sum(hist) >= need or name in strong) and not recently:
                confirmed.append(name)
                self.fired.add(name)
                self.last_sent[name] = now
        return confirmed


class KillCounter:
    """Turns "how many kills are on screen" into one event per new kill.

    The count goes up when a banner turns into "DOUBLE ELIM!" or another
    "ENEMY ELIMINATED" popup stacks up, so two kills a split second apart are
    both counted (the old filter saw one long banner and a 3 s cooldown).
    A new count must be seen in 2 frames in a row unless its score is strong.
    The count only drops back once the kill messages have been gone (at the
    lower hold threshold) for `settle` seconds, so a flickering banner isn't
    counted twice, but a fresh kill after the old popups faded is. One kill's
    messages can come and go in steps (banner, then "ELIMINATED" text), so
    `settle` is longer than those gaps; two kills that close together show
    "DOUBLE ELIM!" anyway, which still counts as 2."""

    def __init__(self, settle=1.5):
        self.settle = settle
        self.level = 0        # kills already reported for what's on screen
        self.prev = 0         # count seen in the previous frame
        self.low_since = None

    def update(self, count, now, strong=False, hold=None):
        hold = count if hold is None else max(hold, count)
        candidate = count if strong else min(count, self.prev)
        self.prev = count
        new = 0
        if candidate > self.level:
            new = candidate - self.level
            self.level = candidate
            self.low_since = None
        elif hold < self.level:
            if self.low_since is None:
                self.low_since = now
            if now - self.low_since >= self.settle:
                self.level = hold
                self.low_since = None
        else:
            self.low_since = None
        return new


class KillMerger:
    """Fortnite announces every kill twice: the "ELIMINATION!" banner right
    away, then a "+600 ENEMY ELIMINATED" XP popup ~5 s later (after the
    screen has cleared). Each is counted by its own KillCounter. Banners
    always count; a popup within `window` seconds after a banner kill that no
    popup has matched yet is the same kill. A popup with no banner before it
    (the banner was missed) still counts."""

    def __init__(self, window=10.0):
        self.window = window
        self.unmatched = []  # times of banner kills still waiting for their popup

    def add(self, source, n, now):
        """n new kills from `source` ("banner" or "popup"). Returns how many are new."""
        self.unmatched = [t for t in self.unmatched if now - t < self.window]
        if source == "banner":
            self.unmatched += [now] * n
            return n
        matched = min(n, len(self.unmatched))
        del self.unmatched[:matched]
        return n - matched


# ---------- HUD kill counter ----------
# The number next to the skull in the top-right HUD is your kill count. It
# only counts your kills, whatever the mode, so squad wipes (4 kills at once),
# double/quad elims and assists can't fool it like the banners can.
HUD_DIR = os.path.join(TEMPLATE_DIR, "hud")   # kill_icon.png + digits.png (0-9 side by side)
HUD_REF_H = 1080          # HUD coordinates below are for a 1080-tall 16:9 HUD
HUD_BOX = (420, 140)      # top-right area searched for the kill counter (w, h)
DIGIT_MIN_SIM = 0.75
# The best digit must beat the runner-up by this much. On a pale background a
# "5" can merge with a bright pixel and look like a "6" (0.92 vs 0.88), while
# clean reads win by ~0.2.
DIGIT_MARGIN = 0.06


def load_hud(folder=HUD_DIR):
    icon = cv2.imread(os.path.join(folder, "kill_icon.png"), cv2.IMREAD_GRAYSCALE)
    strip = cv2.imread(os.path.join(folder, "digits.png"), cv2.IMREAD_GRAYSCALE)
    if icon is None or strip is None:
        return None
    w = strip.shape[1] // 10
    digits = []
    for i in range(10):
        d = strip[:, i * w:(i + 1) * w].astype(np.float32)
        d = (d - d.mean()) / (d.std() + 1e-6)
        digits.append((d / np.linalg.norm(d)).ravel())
    return {"icon": (icon >= 170).astype(np.float32), "digits": np.stack(digits), "dsize": (w, strip.shape[0])}

def read_kills(frame_bgr, hud):
    """Number next to the skull in the top-right HUD, or None if it can't be read."""
    if frame_bgr is None or frame_bgr.size == 0:
        return None
    H, W = frame_bgr.shape[:2]
    hud_h = min(H, W * 9 / 16)
    if hud_h <= 0:
        return None
    s = HUD_REF_H / hud_h
    bw, bh = int(HUD_BOX[0] / s), int(HUD_BOX[1] / s)
    if bw <= 0 or bh <= 0:
        return None
    box = frame_bgr[0:bh, max(0, W - bw):W]
    if box.size == 0:
        return None
    if s != 1:
        interp = cv2.INTER_LINEAR if s > 1 else cv2.INTER_AREA
        box = cv2.resize(box, HUD_BOX, interpolation=interp)
    gray = cv2.cvtColor(box, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(box, cv2.COLOR_BGR2HSV)
    white = (hsv[..., 2] >= 170) & (hsv[..., 1] <= 80)   # HUD text is white; bright grass isn't
    # Partway through some matches the skull turns red (with a "+" or crown
    # badge and sparkles) and stays red, so look for it in white and in red
    # separately and keep the better match. The digits stay white.
    hue = hsv[..., 0]
    red = ((hue >= 165) | (hue <= 3)) & (hsv[..., 1] >= 170) & (hsv[..., 2] >= 200)
    # On a pale background (sky, snow) the whole area is "white": keep only
    # thin strokes that are brighter than what's right around them
    tophat = cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7)))
    strokes = white & (tophat >= 18)
    r = np.maximum(cv2.matchTemplate(white.astype(np.float32), hud["icon"], cv2.TM_CCOEFF_NORMED),
                   cv2.matchTemplate(red.astype(np.float32), hud["icon"], cv2.TM_CCOEFF_NORMED))
    _, score, _, (ix, iy) = cv2.minMaxLoc(r)
    if score < 0.6:
        return None
    ih = hud["icon"].shape[0]
    y0, y1, x0 = max(0, iy - 2), iy + ih + 2, max(0, ix - 70)
    if x0 > ix:
        return None
    band = gray[y0:y1, x0:ix + 1]
    if band.size == 0:
        return None
    n, lab, st, _ = cv2.connectedComponentsWithStats(strokes[y0:y1, x0:ix + 1].astype(np.uint8), 8)
    comps = sorted((st[i] for i in range(1, n) if 7 <= st[i][3] <= 13 and 2 <= st[i][2] <= 11 and st[i][4] >= 8),
                   key=lambda c: -c[0])
    chain, edge = [], band.shape[1]
    for x, y, w, h, a in comps:            # right to left, starting next to the icon plate
        if x + w > band.shape[1] - 6:
            continue                       # bright background showing at the plate's edge, not a digit
        if edge - (x + w) > (18 if not chain else 7):
            break
        chain.append((x, y, w, h)); edge = x
    if not chain:
        return None
    value = ""
    for x, y, w, h in reversed(chain):
        g = band[max(0, y - 1):y + h + 1, max(0, x - 1):x + w + 1].astype(np.float32)
        g = cv2.resize(g, hud["dsize"], interpolation=cv2.INTER_AREA)
        g = (g - g.mean()) / (g.std() + 1e-6); g = g.ravel() / (np.linalg.norm(g) + 1e-6)
        sims = hud["digits"] @ g
        best = int(sims.argmax())
        if sims[best] < DIGIT_MIN_SIM or np.sort(sims)[-2] > sims[best] - DIGIT_MARGIN:
            return None
        value += str(best)
    return int(value)


class KillCounterTracker:
    """Turns kill counter reads into new kills.

    A value only counts once it's read the same `stable` times in a row (a
    map marker or effect can garble a frame). Up = that many new kills; back
    to 0 = new match. While you're dead the HUD shows the teammate you
    spectate, so changes are ignored until it shows your own count again
    (rebooted). Jumps of more than `max_jump` are ignored as misreads."""

    def __init__(self, stable=3, max_jump=8):
        self.stable, self.max_jump = stable, max_jump
        self.own = None          # your confirmed kill count (None = not seen yet)
        self.dead = False
        self.last, self.repeats = None, 0
        self.last_read_time = -1e9

    def reset(self, own=0):
        """Reset kill counter state when a match starts or ends with victory."""
        self.own = own
        self.dead = False
        self.last = None
        self.repeats = 0

    def died(self):
        self.dead = True

    def add_external(self, n):
        """Kills sent another way (banner fallback) - keep the count in step."""
        if self.own is not None:
            self.own += n

    def update(self, value, now):
        if value is None:
            return 0
        self.last_read_time = now
        self.repeats = self.repeats + 1 if value == self.last else 1
        self.last = value
        if self.repeats != self.stable:
            return 0             # not stable yet (or already handled)
        if self.dead:
            # Check dead before value == 0 so spectating a 0-kill teammate
            # doesn't clear dead and count their kills as yours.
            if value == self.own:
                self.dead = False  # your own HUD is back: rebooted
            return 0
        if self.own is None or value == 0:
            self.own, self.dead = value, False   # first look, or a new match
            return 0
        if self.own < value <= self.own + self.max_jump:
            new, self.own = value - self.own, value
            return new
        return 0


class HeldKills:
    """Pairs banner/popup kills with the HUD kill counter while it's readable.

    The counter is trusted, so a banner kill is held instead of sent. It's
    dropped once the counter counts it (the counter often sees a kill a moment
    before its banner, so a banner right after a counter kill is that kill).
    If the counter goes unreadable right after the banner and never confirms
    it, it's sent after `wait` s. If the counter kept reading and didn't go
    up, the banner was wrong and is dropped."""

    def __init__(self, wait=8.0, dark=2.0):
        self.wait, self.dark = wait, dark
        self.held = []      # times of banner kills waiting for the counter
        self.counted = []   # times of counter kills no banner has been paired with yet

    def clear(self):
        self.held.clear()
        self.counted.clear()

    def banner(self, n, now):
        """n banner kills while the counter is readable. Returns how many
        were already counted by it."""
        self.counted = [t for t in self.counted if now - t < self.wait]
        paired = min(n, len(self.counted))
        del self.counted[:paired]
        self.held += [now] * (n - paired)
        return paired

    def counter(self, n, now):
        """n new kills from the counter (they're sent either way)."""
        confirmed = min(n, len(self.held))
        del self.held[:confirmed]
        self.counted += [now] * (n - confirmed)

    def due(self, now, last_read):
        """Held kills whose wait is over: [(time, send?)]. send is True when
        the counter hasn't been read since shortly after that kill."""
        out = []
        while self.held and now - self.held[0] >= self.wait:
            t = self.held.pop(0)
            out.append((t, last_read < t + self.dark))
        return out


# ---------- PC activity (Windows) ----------
def active_window_title():
    if sys.platform != "win32":
        return None
    import ctypes
    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    length = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def active_process_name():
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return None
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not handle:
        return None
    try:
        size = wintypes.DWORD(260)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return None
    finally:
        kernel32.CloseHandle(handle)


def idle_seconds():
    """Seconds since the last keyboard/mouse input (Windows only)."""
    if sys.platform != "win32":
        return None
    import ctypes

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(info)
    ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info))
    kernel32 = ctypes.windll.kernel32
    kernel32.GetTickCount64.restype = ctypes.c_uint64
    elapsed_ms = (kernel32.GetTickCount64() - info.dwTime) & 0xFFFFFFFF
    return elapsed_ms / 1000.0


def activity():
    title = active_window_title() or ""
    proc = active_process_name() or ""
    proc_l = proc.lower()
    gaming = proc_l.startswith("fortnite") or title.strip().lower() == "fortnite"
    return {"app": (proc or title)[:80], "gaming": gaming, "idle_s": idle_seconds()}


# ---------- modes ----------
def make_pool():
    from concurrent.futures import ThreadPoolExecutor
    return ThreadPoolExecutor(max_workers=max(1, min(8, (os.cpu_count() or 2) - 1)))


def run_test(path, templates, hud=None):
    """Score saved screenshots so thresholds and templates can be tuned offline."""
    files = sorted(glob.glob(os.path.join(path, "*.png"))) if os.path.isdir(path) else [path]
    if not files:
        print(f"no .png files at {path}")
        return
    pool = make_pool()
    for f in files:
        img = cv2.imread(f)
        if img is None:
            print(f"{f}: can't read")
            continue
        start = time.time()
        scores = detect(img, templates, pool)
        ms = (time.time() - start) * 1000
        hits = [e for e, s in scores.items() if s >= THRESHOLDS[e]]
        if "elim" in hits and scores.kills > 1:
            hits[hits.index("elim")] = f"elim x{scores.kills}"
        detail = "  ".join(f"{e}={s:.2f}" for e, s in scores.items())
        if hud:
            detail += f"  kill_counter={read_kills(img, hud)}"
        print(f"{os.path.basename(f)}: {detail}   -> {', '.join(hits) or 'nothing'}  ({ms:.0f} ms)")


def _prune_old_files(folder, pattern, keep):
    files = sorted(glob.glob(os.path.join(folder, pattern)), key=os.path.getmtime)
    for path in files[:-keep] if len(files) > keep else ():
        try:
            os.remove(path)
        except OSError:
            pass


def run_live(args, templates, hud=None):
    import mss
    import paho.mqtt.client as mqtt

    client = None
    if args.broker:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="desk-detector")
        client.reconnect_delay_set(min_delay=1, max_delay=10)
        # Online/offline status for the dashboard, like the ESP32s (birth + last will)
        client.will_set(T_STATUS, json.dumps({"online": False}), qos=1, retain=True)
        client.on_connect = lambda c, *_: c.publish(T_STATUS, json.dumps({"online": True}), qos=1, retain=True)
        while True:
            try:
                client.connect(args.broker, args.port)
                break
            except OSError as e:
                print(f"waiting for MQTT broker {args.broker}:{args.port} ({e})...")
                time.sleep(2)
        client.loop_start()
    else:
        print("no --broker given: detecting only, nothing is sent")

    def publish(topic, payload):
        if client:
            qos = 1 if topic == T_GAME else 0
            client.publish(topic, json.dumps(payload), qos=qos)

    confirm = ConfirmFilter(frames=CONFIRM_FRAMES, cooldown=COOLDOWNS, end_after=END_AFTER)
    banner_kills, popup_kills, merger = KillCounter(), KillCounter(), KillMerger()
    # 5 identical reads (~0.5 s) before a new value counts: kills never go
    # away, so waiting costs nothing, and a misread digit rarely lasts that long
    counter = KillCounterTracker(stable=5)
    last_kill = [-1e9]      # when an elim was last sent

    def send_elims(n, now):
        for _ in range(n):
            publish(T_GAME, {"type": "elim"})
        last_kill[0] = now

    COUNTER_FRESH = 6.0  # s: banners only count when the kill counter hasn't been readable this long
    held = HeldKills()
    pool = make_pool()
    saver = None
    if args.save_every:
        os.makedirs(args.save_dir, exist_ok=True)
        # Save screenshots on a background thread so slow PNG writes don't
        # slow down detection (fewer frames = short banners get missed)
        from concurrent.futures import ThreadPoolExecutor
        saver = ThreadPoolExecutor(max_workers=1)
    last_save = last_activity = last_debug = last_log = 0.0
    last_spectating = -1e9
    log = shots = None
    if args.log_dir:
        # A small text log (scores once a second + every event) and a JPEG of
        # the screen at each event, so a missed or doubled event can be looked
        # at afterward without recording the whole game.
        shots = os.path.join(args.log_dir, "shots")
        os.makedirs(shots, exist_ok=True)
        _prune_old_files(args.log_dir, "detector_*.log", 20)
        _prune_old_files(shots, "*.jpg", 200)
        log = open(os.path.join(args.log_dir, time.strftime("detector_%Y%m%d_%H%M%S.log")), "a", buffering=1)
        print(f"logging to {log.name}")
        if saver is None:
            from concurrent.futures import ThreadPoolExecutor
            saver = ThreadPoolExecutor(max_workers=1)
    peak = {}  # highest score per event since the last log line

    def note(text, frame=None, tag=None):
        if log:
            log.write(time.strftime("%H:%M:%S ") + text + "\n")
            if frame is not None:
                name = time.strftime("%H%M%S_") + f"{int(time.time() * 1000) % 1000:03d}_{tag}.jpg"
                saver.submit(cv2.imwrite, os.path.join(shots, name), frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
    frame_no = 0
    loop_times = []
    pending_save = None

    try:
        with mss.mss() as sct:
            monitor = sct.monitors[args.monitor]
            print(f"capturing monitor {args.monitor} ({monitor['width']}x{monitor['height']}) "
                  f"at up to {args.fps} fps; events with templates: {', '.join(templates) or 'none'}")
            while True:
                start = time.monotonic()
                try:
                    frame = cv2.cvtColor(np.array(sct.grab(monitor)), cv2.COLOR_BGRA2BGR)
                except Exception as e:
                    print(f"screen capture skipped ({e})")
                    note(f"capture skipped: {e}")
                    time.sleep(0.5)
                    continue

                if templates:
                    skip = SLOW_EVENTS if frame_no % SLOW_EVERY else set()
                    frame_no += 1
                    scores = detect(frame, templates, pool, skip=skip)
                    if scores.get("spectating", 0) >= THRESHOLDS["spectating"]:
                        last_spectating = start
                    spectating = start - last_spectating < SPECTATING_HOLD

                    # Confirm match_start / eliminated / victory / knocked BEFORE kill reading
                    # so counter.died() / counter.reset() take effect on this exact frame.
                    others = {e: s for e, s in scores.items() if e not in ("elim", "spectating")}
                    seen = {e for e, s in others.items() if s >= THRESHOLDS[e]}
                    strong = {e for e in seen if others[e] >= STRONG_SCORE}
                    for event in confirm.update(seen, start, strong, checked=set(others)):
                        if spectating and event == "knocked":
                            print("(teammate knocked while spectating - not sent)")
                            continue
                        if event == "victory" and VICTORY_KILL:
                            alive = not counter.dead and not spectating \
                                and start - counter.last_read_time < COUNTER_FRESH
                            if alive and start - last_kill[0] >= 3.0:
                                send_elims(1, start)   # before "victory", see VICTORY_KILL
                                print("EVENT: elim x1  (the kill that won the match)")
                                note("EVENT elim x1 victory kill (HUD hidden by the win)", frame, "elim")
                            elif not alive:
                                note("victory while dead/spectating or HUD unseen: no final kill added")
                            held.clear()  # the final kill's banner, if seen, is covered above
                        publish(T_GAME, {"type": event})
                        print(f"EVENT: {event}  (score {scores[event]:.2f})")
                        if event == "eliminated":
                            counter.died()
                        elif event == "match_start":
                            counter.reset(own=0)
                            held.clear()
                        elif event == "victory":
                            counter.reset(own=None)
                        note(f"EVENT {event} score={scores[event]:.2f}", frame, event)

                    # Kills are counted separately so back-to-back kills each count
                    if "elim" in scores:
                        nb = banner_kills.update(scores.banner, start, strong=scores.banner_score >= STRONG_SCORE,
                                                 hold=scores.banner_hold)
                        np_ = popup_kills.update(scores.popup, start, strong=scores.popup_score >= STRONG_SCORE,
                                                 hold=scores.popup_hold)
                        n = merger.add("banner", nb, start) + merger.add("popup", np_, start)
                        if (nb or np_) and not n:
                            note(f"elim {'banner' if nb else 'popup'} x{nb or np_} = kill already counted")
                        if n and start - counter.last_read_time < COUNTER_FRESH:
                            paired = held.banner(n, start)
                            note(f"banner/popup elim x{n} (kill counter is used instead"
                                 + (f"; {paired} already counted by it)" if paired else ")"))
                            n = 0
                        elif n and (spectating or counter.dead):
                            print(f"(teammate's elim x{n} while spectating/dead - not sent)")
                            note(f"elim x{n} NOT SENT (spectating/dead)", frame, "elim_spectating")
                            n = 0
                        elif n:
                            counter.add_external(n)
                            send_elims(n, start)
                            print(f"EVENT: elim x{n}  (on screen {scores.kills}, score {scores.kill_score:.2f})")
                            note(f"EVENT elim x{n} on_screen={scores.kills} score={scores.kill_score:.2f}", frame, "elim")
                    if hud and not spectating:
                        value = read_kills(frame, hud)
                        before = counter.own
                        n = counter.update(value, start)
                        if n:
                            held.counter(n, start)
                            send_elims(n, start)
                            print(f"EVENT: elim x{n}  (kill counter {before} -> {counter.own})")
                            note(f"EVENT elim x{n} kill_counter {before}->{counter.own}", frame, "elim")
                        elif counter.repeats == counter.stable and value != before:
                            note(f"kill counter reads {value} (own {counter.own}, dead={counter.dead})")

                    # Held-back kills the counter never confirmed
                    for t, unreadable in held.due(start, counter.last_read_time):
                        if counter.dead or spectating:
                            note("held elim dropped (dead/spectating)")
                        elif unreadable:
                            counter.add_external(1)
                            send_elims(1, start)
                            print("EVENT: elim x1  (banner; kill counter went unreadable)")
                            note("EVENT elim x1 banner, kill counter unreadable since the kill", frame, "elim")
                        else:
                            note(f"held elim dropped: kill counter still reads {counter.own}")

                    for e, v in scores.items():
                        peak[e] = max(peak.get(e, 0.0), v)
                    peak["kills"] = max(peak.get("kills", 0), scores.kills)
                    if log and start - last_log >= 1:
                        last_log = start
                        note("  ".join(f"{e}={v:.2f}" if e != "kills" else f"kills={v}" for e, v in peak.items()))
                        peak.clear()
                    if args.debug and start - last_debug >= 1:
                        last_debug = start
                        fps = len(loop_times) / max(sum(loop_times), 1e-6)
                        loop_times.clear()
                        print(f"  [{fps:.1f} fps] " + "  ".join(f"{e}={s:.2f}" for e, s in scores.items())
                              + (f"  kills on screen={scores.kills}" if "elim" in scores else ""))

                if start - last_activity >= 5:
                    last_activity = start
                    publish(T_ACTIVITY, activity())

                # skip a screenshot while the last one is still being written (bounded memory)
                writer_free = pending_save is None or pending_save.done()
                if args.save_every and start - last_save >= args.save_every and writer_free:
                    last_save = start
                    pending_save = saver.submit(
                        cv2.imwrite, os.path.join(args.save_dir, f"frame_{int(time.time() * 1000)}.png"),
                        frame, [cv2.IMWRITE_PNG_COMPRESSION, 1])  # fast save, bigger file

                time.sleep(max(0.0, 1.0 / args.fps - (time.monotonic() - start)))
                if args.debug:
                    loop_times.append(time.monotonic() - start)
    finally:
        if log:
            log.close()
        pool.shutdown(wait=False)
        if saver:
            saver.shutdown(wait=True)
        if client:
            # a clean disconnect skips the last will, so say offline ourselves
            # A clean disconnect cancels the last will, so only disconnect once
            # "offline" is confirmed; otherwise just drop the connection and the
            # broker publishes the will for us.
            try:
                info = client.publish(T_STATUS, json.dumps({"online": False}), qos=1, retain=True)
                info.wait_for_publish(2)
                if info.is_published():
                    client.disconnect()
            except (RuntimeError, ValueError):
                pass  # not connected
            client.loop_stop()


def main():
    parser = argparse.ArgumentParser(description="Fortnite screen event detector")
    parser.add_argument("--broker", help="Pi IP address (omit to detect without sending)")
    parser.add_argument("--port", type=int, default=1883)
    parser.add_argument("--fps", type=float, default=10)
    parser.add_argument("--monitor", type=int, default=1, help="1 = primary screen")
    parser.add_argument("--debug", action="store_true", help="print match scores and real fps once a second")
    parser.add_argument("--save-every", type=float, default=0,
                        help="save a full screenshot every N seconds (for making templates)")
    parser.add_argument("--save-dir", default=os.path.join(HERE, "recordings"))
    parser.add_argument("--log-dir", default=os.path.join(HERE, "logs"),
                        help="event log + a screenshot at every event (set to '' to turn off)")
    parser.add_argument("--test", metavar="PATH", help="score a saved screenshot or a folder of them")
    parser.add_argument("--crop", nargs=5, metavar=("SHOT", "X0", "Y0", "X1", "Y1"),
                        help="save a template: box in the screenshot's own pixels (needs --event, --name)")
    parser.add_argument("--event", choices=EVENTS, help="template folder for --crop")
    parser.add_argument("--name", help="template file name for --crop")
    args = parser.parse_args()

    if args.crop:
        if not (args.event and args.name):
            parser.error("--crop needs --event and --name")
        shot, *box = args.crop
        print("saved", save_template(shot, tuple(int(v) for v in box), args.event, args.name))
        return

    templates = load_templates()
    hud = load_hud()
    print("kill counter reading: " + ("on" if hud else f"off (no templates in {HUD_DIR})"))
    if not templates:
        print(f"no templates found in {TEMPLATE_DIR} - see templates/README.md")

    if args.test:
        run_test(args.test, templates, hud)
    else:
        try:
            run_live(args, templates, hud)
        except KeyboardInterrupt:
            print("stopped")


if __name__ == "__main__":
    main()
