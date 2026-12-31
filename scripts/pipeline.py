import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import gspread
import requests
from google.oauth2.service_account import Credentials

from media_builder import (
    download_clips,
    generate_thumbnail,
    mix_ambient_bed,
    render_long_video,
    render_vertical_reel,
    synthesize_voiceover,
    upload_video_to_github_release,
)
from publishers import (
    upload_to_facebook_reel,
    upload_to_instagram_reel,
    upload_to_youtube,
    upload_youtube_thumbnail,
)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

# Complete set of tailored templates matching all 36 topics in analytics_review.py's TOPIC_POOL
TOPIC_TEMPLATES: dict[str, dict[str, str]] = {
    "confirmation bias": {
        "pixabay_keywords": "person reading newspaper desk, magnifying glass clues, focus",
        "hook_title": "Your Brain Deletes Proof You're Wrong",
        "yt_title": "Why Confirmation Bias Traps Smart People | Psychology Shorts",
        "script_body": (
            "You don't look for the truth first—you look for permission to stay right. "
            "Confirmation bias filters out warnings and highlights coincidences that flatter your belief. "
            "Before you decide, ask: what evidence would prove me wrong today?"
        ),
    },
    "spotlight effect": {
        "pixabay_keywords": "stage spotlight dark room, crowd walking city, reflection",
        "hook_title": "Nobody Is Watching You That Closely",
        "yt_title": "The Spotlight Effect: Why Everyone Overthinks | Psychology Shorts",
        "script_body": (
            "That awkward moment felt like a stadium floodlight, right? "
            "The spotlight effect tricks you into believing strangers track your flaws—when most people "
            "are stuck inside their own heads. Ship the work and drop the stage fright."
        ),
    },
    "anchoring bias": {
        "pixabay_keywords": "ship anchor ocean, price tag shopping, scales balance",
        "hook_title": "The First Number Controls Your Wallet",
        "yt_title": "Anchoring Bias: How First Numbers Hack Decisions | Psychology Shorts",
        "script_body": (
            "Cross out a high price and suddenly a steep bill feels like a bargain. "
            "Anchoring bias locks your brain onto the very first number you see, even if it's random. "
            "Reset your baseline by pricing value from scratch before negotiating."
        ),
    },
    "dunning kruger effect": {
        "pixabay_keywords": "mountain peak fog, climbing cliff, compass",
        "hook_title": "Confidence Peaks Before Competence",
        "yt_title": "Dunning-Kruger Effect Explained in 30 Seconds",
        "script_body": (
            "A little knowledge feels like mastery—until real reps expose the gaps. "
            "The Dunning-Kruger curve is why beginners often sound louder than veterans. "
            "Treat early certainty as a warning sign to test your assumptions."
        ),
    },
    "zeigarnik effect": {
        "pixabay_keywords": "unfinished puzzle pieces, notebook pen desk, alarm clock",
        "hook_title": "Unfinished Tasks Hijack Your Sleep",
        "yt_title": "The Zeigarnik Effect: Why Open Loops Drain Focus",
        "script_body": (
            "Your mind rarely nags you about finished work—it loops on what you left hanging. "
            "The Zeigarnik effect keeps open tabs running in memory until you define the next micro-step. "
            "Write one concrete action to quiet the loop."
        ),
    },
    "halo effect": {
        "pixabay_keywords": "sunlight lens flare portrait, suit tie walking, camera lens",
        "hook_title": "One Trait Can Fool Your Whole Judgment",
        "yt_title": "The Halo Effect: How One Impression Biases Everything",
        "script_body": (
            "If someone looks polished or speaks fast, your brain assumes they're also honest and sharp. "
            "That's the halo effect bleeding one trait across unrelated skills. "
            "Score competence and charisma on separate ledgers."
        ),
    },
    "bystander effect": {
        "pixabay_keywords": "crowd street city walking, blurred people, dark street",
        "hook_title": "More People Means Less Help",
        "yt_title": "The Bystander Effect: Why Crowds Freeze in Emergencies",
        "script_body": (
            "When a hundred people watch a problem, everyone assumes someone else will step up. "
            "That's the bystander effect diffusing responsibility across the room. "
            "If you need help, point to one person directly and give a single task."
        ),
    },
    "baader meinhof phenomenon": {
        "pixabay_keywords": "red car driving city, crowd patterns, eye closeup",
        "hook_title": "Why You Suddenly See It Everywhere",
        "yt_title": "The Baader-Meinhof Phenomenon Explained | Psychology Shorts",
        "script_body": (
            "Learn a new word today and you'll hear it three times before dinner. "
            "The world didn't change—your brain just stopped filtering it out. "
            "Once your attention flags a pattern, your memory makes it feel like a coincidence."
        ),
    },
    "paradox of choice": {
        "pixabay_keywords": "wall of choices shelves, indecisive person, crossroads",
        "hook_title": "Too Many Options Kill Action",
        "yt_title": "Paradox of Choice: Why More Options Make You Miserable",
        "script_body": (
            "Scrolling past a hundred options doesn't make you freer—it makes you second-guess. "
            "The paradox of choice turns decisions into homework and breeds buyer's remorse. "
            "Pick a top three, decide, and close the tab."
        ),
    },
    "hedonic treadmill": {
        "pixabay_keywords": "treadmill running gym, luxury car keys, sunrise",
        "hook_title": "Every Upgrade Resets to Normal",
        "yt_title": "The Hedonic Treadmill: Why Upgrades Fade Fast",
        "script_body": (
            "The upgrade you dreamed about last month becomes wallpaper in three weeks. "
            "The hedonic treadmill pulls happiness back toward baseline after both wins and losses. "
            "Build systems you enjoy daily instead of chasing finish-line highs."
        ),
    },
    "fundamental attribution error": {
        "pixabay_keywords": "two people arguing silhouette, mirror reflection, traffic jam",
        "hook_title": "You Judge Others Worse Than Yourself",
        "yt_title": "Fundamental Attribution Error: Why We Blame Character",
        "script_body": (
            "When you cut someone off in traffic, you're having a rough morning. "
            "When they do it to you, they're a terrible driver. "
            "We excuse our mistakes with context and blame everyone else's character."
        ),
    },
    "availability heuristic": {
        "pixabay_keywords": "breaking news screen, airplane clouds sky, newspaper stack",
        "hook_title": "Your Brain Confuses Vivid With Likely",
        "yt_title": "The Availability Heuristic: How News Hacks Your Fear",
        "script_body": (
            "Dramatic stories stick in memory, so your brain thinks they happen every day. "
            "That's why rare disasters feel scarier than everyday risks. "
            "Check the actual base rate before letting a headline steer your choice."
        ),
    },
    "reciprocity principle": {
        "pixabay_keywords": "handshake business deal, coffee cup table, giving gift",
        "hook_title": "A Small Favor Triggers a Big Yes",
        "yt_title": "The Reciprocity Principle: The Psychology of Favors",
        "script_body": (
            "Give someone a small, unasked-for favor and they'll feel a quiet urge to return it. "
            "Human brains hate feeling indebted, which makes reciprocity one of the oldest social triggers. "
            "Always pause and notice if a gift comes with an invisible string."
        ),
    },
    "social proof": {
        "pixabay_keywords": "people waiting line cafe, smartphone likes, crowd cheering",
        "hook_title": "Why You Trust Crowds Over Logic",
        "yt_title": "Social Proof: Why Popular Doesn't Mean Right",
        "script_body": (
            "A packed restaurant looks better than an empty one—even with the exact same chef. "
            "When you're uncertain, your brain copies the crowd to save energy. "
            "Ask whether you actually want it, or you just saw everyone else choosing it."
        ),
    },
    "mere exposure effect": {
        "pixabay_keywords": "headphones music listening, billboard city night, coffee shop",
        "hook_title": "Familiarity Tricks You Into Liking It",
        "yt_title": "The Mere Exposure Effect: Why Repetition Wins",
        "script_body": (
            "A song you skipped the first time often becomes your favorite by the fifth listen. "
            "Your brain mistakes familiarity for safety and trust. "
            "That's why consistent presence quietly beats flashy one-time impressions."
        ),
    },
    "prattfall effect": {
        "pixabay_keywords": "spilled coffee desk, laughing friends, stage microphone",
        "hook_title": "Small Mistakes Make You More Likable",
        "yt_title": "The Pratfall Effect: Why Perfection Feels Fake",
        "script_body": (
            "A capable person who spills coffee instantly becomes easier to trust. "
            "Perfection creates distance, while small flaws make competence feel human. "
            "Own your minor slip-ups instead of pretending to be flawless."
        ),
    },
    "pygmalion effect": {
        "pixabay_keywords": "coach mentoring athlete, classroom chalkboard, sunrise runner",
        "hook_title": "High Expectations Build Higher Results",
        "yt_title": "The Pygmalion Effect: How Belief Shapes Performance",
        "script_body": (
            "People quietly rise—or shrink—to match what you expect from them. "
            "High expectations change how you coach, listen, and give feedback without noticing. "
            "Treat people like they can grow, and they usually prove you right."
        ),
    },
    "ben franklin effect": {
        "pixabay_keywords": "borrowing book hands, two people talking cafe, library shelf",
        "hook_title": "Ask for a Favor to Win Them Over",
        "yt_title": "The Ben Franklin Effect: Why Favors Build Friendship",
        "script_body": (
            "Want someone to like you more? Don't just do them a favor—ask them for a small one. "
            "When someone helps you, their brain decides: I must like this person to be helping them. "
            "A tiny request often breaks tension faster than a compliment."
        ),
    },
    "peak end rule": {
        "pixabay_keywords": "fireworks night sky, rollercoaster track, sunset beach",
        "hook_title": "You Only Remember the Peak and End",
        "yt_title": "The Peak-End Rule: How Memory Rewrites Experiences",
        "script_body": (
            "Your brain doesn't average an entire experience—it saves a highlight reel. "
            "You judge a trip, movie, or meeting mostly by its strongest moment and its final minute. "
            "Nail the closing moment and people remember the whole thing fondly."
        ),
    },
    "ikea effect": {
        "pixabay_keywords": "assembling furniture tools, wooden workshop, hands building",
        "hook_title": "You Overvalue What You Built Yourself",
        "yt_title": "The IKEA Effect: Why Effort Inflates Value",
        "script_body": (
            "A crooked shelf you assembled yourself feels more valuable than a flawless one you bought. "
            "Labor creates emotional attachment that blinds you to objective quality. "
            "Step back and ask: would I buy this if someone else had made it?"
        ),
    },
    "survivorship bias": {
        "pixabay_keywords": "vintage airplane sky, trophy shelf, empty stadium",
        "hook_title": "You Only Study the Winners Who Survived",
        "yt_title": "Survivorship Bias: The Hidden Flaw in Success Stories",
        "script_body": (
            "You hear from the founder who dropped out and won—never the thousand who didn't. "
            "Copying only visible winners ignores the invisible graveyard of identical bets. "
            "Always look for the data that didn't make it to the spotlight."
        ),
    },
    "gamblers fallacy": {
        "pixabay_keywords": "flipping coin slow motion, casino dice table, clock gears",
        "hook_title": "A Coin Never Remembers Its Last Flip",
        "yt_title": "The Gambler's Fallacy: Why Streaks Fool Your Brain",
        "script_body": (
            "Five heads in a row doesn't mean tails is 'due' next. "
            "Random events don't keep a scoreboard to balance themselves out. "
            "Your brain craves patterns so badly it invents fairness where none exists."
        ),
    },
    "barnum effect": {
        "pixabay_keywords": "night sky stars astrology, crystal ball dark, reading book",
        "hook_title": "Why Generic Advice Feels Personal",
        "yt_title": "The Barnum Effect: How Horoscopes Fool Smart Minds",
        "script_body": (
            "'You're independent on the outside, yet still crave acceptance.' Sounds eerily accurate, right? "
            "Vague statements fit almost everyone, yet your brain fills in personal memories to make them feel custom. "
            "That's the Barnum effect at work."
        ),
    },
    "framing effect": {
        "pixabay_keywords": "picture frame museum, glass half full water, chess board",
        "hook_title": "Same Facts, Completely Opposite Reaction",
        "yt_title": "The Framing Effect: How Wording Controls Decisions",
        "script_body": (
            "'Ninety percent fat-free' sells way faster than 'ten percent fat.' "
            "Same math, completely different emotional reaction. "
            "Flip every claim into its opposite phrasing before you trust your gut."
        ),
    },
    "scarcity principle": {
        "pixabay_keywords": "sand hourglass running out, empty store shelf, countdown clock",
        "hook_title": "Limited Time Kills Your Logic",
        "yt_title": "The Scarcity Principle: Why 'Only 2 Left' Works",
        "script_body": (
            "The moment something looks rare or expiring, your urgency spikes and your standards drop. "
            "Fear of missing out feels stronger than taking time to think clearly. "
            "If it wouldn't be worth it tomorrow, it isn't a deal today."
        ),
    },
    "curiosity gap": {
        "pixabay_keywords": "closed door keyhole light, mystery fog forest, question mark",
        "hook_title": "Half the Story Hooks Your Brain",
        "yt_title": "The Curiosity Gap: Why Cliffhangers Work Every Time",
        "script_body": (
            "Give away the whole answer and attention vanishes; give half of it and your brain aches to close the loop. "
            "That mental itch between what you know and what you want to know is the curiosity gap. "
            "It's why cliffhangers keep you watching until the last second."
        ),
    },
    "decoy effect": {
        "pixabay_keywords": "coffee cup sizes table, menu board cafe, shopping cart",
        "hook_title": "The Middle Option Is a Trap",
        "yt_title": "The Decoy Effect: How Menus Hack Your Order",
        "script_body": (
            "Why does a café sell a medium cup only slightly cheaper than a large? "
            "The medium isn't meant to be bought—it's a decoy designed to make the large look like a steal. "
            "Compare price to what you actually need, not to the option beside it."
        ),
    },
    "sunk cost fallacy": {
        "pixabay_keywords": "train tracks horizon, digging hole, clock ticking",
        "hook_title": "Stop Paying for a Dead Plan",
        "yt_title": "The Sunk Cost Fallacy: When to Walk Away",
        "script_body": (
            "Past effort is already spent; throwing good hours after bad won't refund it. "
            "The sunk cost fallacy confuses loyalty to history with smart future odds. "
            "Judge every commitment only by what happens next."
        ),
    },
    "loss aversion": {
        "pixabay_keywords": "coins falling slow motion, holding tight hands, hourglass",
        "hook_title": "Losing ₹500 Hurts Twice As Much",
        "yt_title": "Loss Aversion: Why We Fear Losing More Than Winning",
        "script_body": (
            "Most people don't chase upside—they run from regret. "
            "Loss aversion makes a setback sting roughly twice as hard as an equal gain feels good, "
            "which often keeps you stuck in bad habits."
        ),
    },
    "status quo bias": {
        "pixabay_keywords": "comfortable sofa living room, locked door key, routine coffee",
        "hook_title": "Your Brain Protects Bad Defaults",
        "yt_title": "Status Quo Bias: Why Change Feels Harder Than It Is",
        "script_body": (
            "Staying put feels safe even when it's slowly costing you. "
            "Status quo bias treats any change as a risk and treats doing nothing as free. "
            "Remember: keeping a bad default is still a decision."
        ),
    },
    "negativity bias": {
        "pixabay_keywords": "rain storm dark clouds, cracked glass, lonely bench",
        "hook_title": "One Insult Erases Ten Compliments",
        "yt_title": "Negativity Bias: Why Bad Memories Stick Longer",
        "script_body": (
            "Ten people can praise your work, and one rude comment will ruin your entire evening. "
            "Your brain evolved to remember threats far more vividly than rewards. "
            "Notice the bias so one bad moment doesn't rewrite your whole day."
        ),
    },
    "cognitive dissonance": {
        "pixabay_keywords": "two paths fork road, person thinking window, tangled rope",
        "hook_title": "Why You Make Excuses for Mistakes",
        "yt_title": "Cognitive Dissonance: The Pain of Contradiction",
        "script_body": (
            "When your actions clash with your values, your brain feels genuine discomfort. "
            "Instead of fixing the habit, it's often easier to invent a clever excuse. "
            "Honest growth starts the moment you stop rationalizing the gap."
        ),
    },
    "reactance theory": {
        "pixabay_keywords": "do not enter sign, closed gate fence, rebellious silhouette",
        "hook_title": "Ban It and Everyone Wants It More",
        "yt_title": "Reactance Theory: Why 'Don't Do That' Backfires",
        "script_body": (
            "Tell someone they can't do something and watch how fast they suddenly want to. "
            "Reactance kicks in whenever people feel their freedom is being squeezed. "
            "Give people choices instead of orders if you want real cooperation."
        ),
    },
    "self serving bias": {
        "pixabay_keywords": "mirror reflection person, podium trophy, pointing finger",
        "hook_title": "You Take Credit and Blame Luck",
        "yt_title": "Self-Serving Bias: How Ego Edits Your Story",
        "script_body": (
            "When a project succeeds, it was your hard work; when it flops, it was bad timing. "
            "Self-serving bias protects your ego—at the cost of actually learning. "
            "Own your part in the misses and you'll improve twice as fast."
        ),
    },
    "planning fallacy": {
        "pixabay_keywords": "calendar pages flipping, stopwatch timer, late night desk",
        "hook_title": "Every Task Takes Longer Than You Think",
        "yt_title": "The Planning Fallacy: Why Deadlines Always Slip",
        "script_body": (
            "You estimate how long a task takes in a perfect world with zero interruptions. "
            "Real life always adds delays, revisions, and surprise errands. "
            "Add a buffer to your best-case guess and you'll finally finish on time."
        ),
    },
    "parkinsons law": {
        "pixabay_keywords": "hourglass sand desk, laptop typing fast, deadline clock",
        "hook_title": "Work Expands to Fill Every Hour",
        "yt_title": "Parkinson's Law: Why Shorter Deadlines Win",
        "script_body": (
            "Give yourself a full week for a two-hour job and it will magically eat the entire week. "
            "Work stretches to match whatever deadline you allow. "
            "Cut your timeline in half and watch distractions disappear."
        ),
    },
}


def _normalize_topic(topic: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (topic or "").lower()).strip()


def build_promoted_topic_payload(
    topic: str, video_id: str, hook: str = "", change: str = ""
) -> dict[str, str]:
    clean_topic = " ".join((topic or "").strip().split())
    key = _normalize_topic(clean_topic)
    template = TOPIC_TEMPLATES.get(key)

    if template:
        hook_title = template["hook_title"]
        yt_title = template["yt_title"]
        script_body = template["script_body"]
        pixabay_keywords = template["pixabay_keywords"]
    else:
        titled = clean_topic.title() if clean_topic else "Mindset Shift"
        hook_title = f"Why {titled} Changes Everything"
        yt_title = f"{titled} Explained Simply | Psychology Shorts"
        script_body = (
            f"{titled}. "
            + (f"Focus: {change}. " if change else "")
            + (f"Inspired by hook: {hook}. " if hook else "")
            + f"In everyday decisions, {clean_topic} quietly shapes what you ignore and what you chase."
        ).strip()
        pixabay_keywords = f"{clean_topic}, mind thinking abstract, dark moody lighting"

    ig_fb_caption = f"{yt_title}\n\n{script_body}"
    return {
        "video_id": video_id,
        "hook_title": hook_title,
        "yt_title": yt_title,
        "script_body": script_body,
        "pixabay_keywords": pixabay_keywords,
        "ig_fb_caption": ig_fb_caption,
    }


def require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return val


def get_sheets_client() -> gspread.Client:
    raw_json = require_env("GOOGLE_SERVICE_ACCOUNT_JSON")
    info = json.loads(raw_json)
    creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    return gspread.authorize(creds)


def search_pixabay_videos(api_key: str, query: str, limit: int = 3) -> list[str]:
    clean_query = (query.split(",")[0] if query else "psychology").strip()
    resp = requests.get(
        "https://pixabay.com/api/videos/",
        params={"key": api_key, "q": clean_query, "per_page": max(limit, 3)},
        timeout=30,
    )
    resp.raise_for_status()
    hits = resp.json().get("hits", [])
    urls = []
    for h in hits:
        videos = h.get("videos", {})
        for quality in ("large", "medium", "small"):
            if quality in videos and videos[quality].get("url"):
                urls.append(videos[quality]["url"])
                break
    return urls[:limit]


def refresh_youtube_access_token(
    client_id: str, client_secret: str, refresh_token: str
) -> str:
    resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    resp.raise_for_status()
    token = resp.json().get("access_token")
    if not token:
        raise RuntimeError("YouTube token refresh did not return access_token")
    return token


def verify_meta_targets(page_id: str, page_token: str, ig_user_id: str) -> dict:
    fb_resp = requests.get(
        f"https://graph.facebook.com/v21.0/{page_id}",
        params={"fields": "id,name", "access_token": page_token},
        timeout=30,
    )
    fb_resp.raise_for_status()

    ig_resp = requests.get(
        f"https://graph.facebook.com/v21.0/{ig_user_id}",
        params={"fields": "id,username", "access_token": page_token},
        timeout=30,
    )
    ig_resp.raise_for_status()
    return {"fb": fb_resp.json(), "ig": ig_resp.json()}


def load_published_platforms(analytics_ws) -> dict[str, set[str]]:
    published: dict[str, set[str]] = {}
    for rec in analytics_ws.get_all_records():
        vid = str(rec.get("video_id", "")).strip()
        platform = str(rec.get("platform", "")).strip().lower()
        if not vid or not platform:
            continue
        if platform.startswith("media_release_"):
            continue
        published.setdefault(vid, set()).add(platform)
    return published


def _find_improvement_worksheet(sh: gspread.Spreadsheet, preferred_name: str):
    target_norm = " ".join(preferred_name.strip().lower().split())
    for ws in sh.worksheets():
        ws_norm = " ".join(ws.title.strip().lower().split())
        if ws_norm == target_norm:
            return ws
    for ws in sh.worksheets():
        ws_norm = " ".join(ws.title.strip().lower().split())
        if "improvement" in ws_norm or "next plan" in ws_norm:
            return ws
    return None


def _pick_field(rec: dict, candidates: tuple[str, ...]) -> str:
    lowered = {str(k).strip().lower(): v for k, v in rec.items()}
    for cand in candidates:
        val = lowered.get(cand.lower())
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def _parse_topics(raw_topics: str) -> list[str]:
    parts = re.split(r"[,;\n]+", raw_topics or "")
    cleaned: list[str] = []
    seen: set[str] = set()
    for p in parts:
        t = re.sub(r"\s+", " ", p).strip(" -•\t")
        if not t:
            continue
        key = t.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(t)
    return cleaned


def _slug_id(topic: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", topic.upper())
    code = "-".join(words[:3]) if words else "TOPIC"
    return f"IMP-{code[:24]}"


def log_improvement_plan(
    sh: gspread.Spreadsheet,
    sheet_name: str = "Improvement and Next Plan",
    max_items: int = 10,
) -> None:
    try:
        ws = _find_improvement_worksheet(sh, sheet_name)
        if ws is None:
            print(f"[improvement-plan] tab '{sheet_name}' not found; skipping audit")
            return

        rows = ws.get_all_records()
        non_empty = []
        for idx, rec in enumerate(rows, start=2):
            week_of = _pick_field(rec, ("week_of",))
            hook = _pick_field(rec, ("top_performing_hook",))
            pattern = _pick_field(rec, ("retention_or_engagement_pattern",))
            change = _pick_field(rec, ("what_to_change",))
            topics = _pick_field(rec, ("next_batch_topics",))
            if any((week_of, hook, pattern, change, topics)):
                non_empty.append((idx, week_of, hook, pattern, change, topics))

        if not non_empty:
            print(
                f"[improvement-plan] tab='{ws.title}' has 0 filled rows (columns: week_of, top_performing_hook, retention_or_engagement_pattern, what_to_change, next_batch_topics)"
            )
            return

        print(f"[improvement-plan] tab='{ws.title}' filled_rows={len(non_empty)}")
        for row_idx, week_of, hook, pattern, change, topics in non_empty[
            -max(max_items, 1) :
        ]:
            print(
                f"[improvement-plan] row={row_idx} | week={week_of or '-'} | hook={hook or '-'} | change={change or '-'} | next_topics={topics or '-'}"
            )
    except Exception as exc:
        print(f"[improvement-plan] audit warning ({exc})", file=sys.stderr)


def promote_ready_improvements(
    sh: gspread.Spreadsheet,
    planner_ws,
    sheet_name: str = "Improvement and Next Plan",
    max_promote: int = 5,
) -> int:
    try:
        ws = _find_improvement_worksheet(sh, sheet_name)
        if ws is None:
            print(f"[improvement-promote] tab '{sheet_name}' not found; skipping")
            return 0

        rows = ws.get_all_records()
        latest_row = None
        for idx, rec in enumerate(rows, start=2):
            topics_raw = _pick_field(rec, ("next_batch_topics",))
            change = _pick_field(rec, ("what_to_change",))
            hook = _pick_field(rec, ("top_performing_hook",))
            if topics_raw:
                latest_row = (idx, hook, change, topics_raw)

        if not latest_row:
            print("[improvement-promote] no next_batch_topics found; skipping")
            return 0

        row_idx, hook, change, topics_raw = latest_row
        topics = _parse_topics(topics_raw)

        planner_headers = planner_ws.row_values(1)
        existing_rows = planner_ws.get_all_records()
        existing_ids = {
            str(r.get("video_id", "")).strip().lower()
            for r in existing_rows
            if str(r.get("video_id", "")).strip()
        }
        existing_hooks = {
            str(r.get("hook_title", "")).strip().lower()
            for r in existing_rows
            if str(r.get("hook_title", "")).strip()
        }

        promoted = 0
        for topic in topics:
            if promoted >= max(max_promote, 1):
                break

            video_id = _slug_id(topic)
            suffix = 2
            while video_id.lower() in existing_ids:
                video_id = f"{_slug_id(topic)}-{suffix}"
                suffix += 1

            payload = build_promoted_topic_payload(
                topic=topic,
                video_id=video_id,
                hook=hook,
                change=change,
            )
            if (
                topic.lower() in existing_hooks
                or payload["hook_title"].lower() in existing_hooks
            ):
                continue

            field_map = {
                "video_id": payload["video_id"],
                "format": "short",
                "status": "PENDING",
                "pixabay_keywords": payload["pixabay_keywords"],
                "hook_title": payload["hook_title"],
                "script_body": payload["script_body"],
                "thumb_text": payload["hook_title"],
                "yt_title": payload["yt_title"],
                "yt_description": payload["script_body"],
                "yt_tags": "psychology,humanbehavior,mindset",
                "ig_fb_caption": payload["ig_fb_caption"],
            }

            new_row = [field_map.get(str(h).strip().lower(), "") for h in planner_headers]
            planner_ws.append_row(new_row, value_input_option="USER_ENTERED")
            existing_ids.add(video_id.lower())
            existing_hooks.add(topic.lower())
            existing_hooks.add(payload["hook_title"].lower())
            promoted += 1
            print(
                f"[improvement-promote] from row={row_idx} added {video_id} ('{payload['hook_title']}') as PENDING"
            )

        print(f"[improvement-promote] total promoted={promoted}")
        return promoted
    except Exception as exc:
        print(f"[improvement-promote] warning ({exc})", file=sys.stderr)
        return 0


def main() -> int:
    sheet_id = require_env("GOOGLE_SHEET_ID")
    pixabay_key = require_env("PIXABAY_API_KEY")
    yt_client_id = require_env("YT_CLIENT_ID")
    yt_client_secret = require_env("YT_CLIENT_SECRET")
    yt_refresh_token = require_env("YT_REFRESH_TOKEN")
    fb_page_id = require_env("FB_PAGE_ID")
    fb_page_token = require_env("FB_PAGE_ACCESS_TOKEN")
    ig_user_id = require_env("IG_USER_ID")
    gh_repo = require_env("GITHUB_REPOSITORY")
    gh_token = require_env("GITHUB_TOKEN")
    tts_voice = os.environ.get("TTS_VOICE", "en-US-BrianMultilingualNeural").strip()
    tts_rate = os.environ.get("TTS_RATE", "-8%").strip()
    tts_pitch = os.environ.get("TTS_PITCH", "-2Hz").strip()
    ambient_music_path = os.environ.get("AMBIENT_MUSIC_PATH", "").strip()
    ambient_music_volume = float(os.environ.get("AMBIENT_MUSIC_VOLUME", "0.65"))
    ambient_music_mode = os.environ.get("AMBIENT_MUSIC_MODE", "procedural").strip()
    improvement_sheet_name = os.environ.get(
        "IMPROVEMENT_SHEET_NAME", "Improvement and Next Plan"
    ).strip()
    improvement_log_limit = int(os.environ.get("IMPROVEMENT_LOG_LIMIT", "10"))
    promote_improvements = (
        os.environ.get("PROMOTE_IMPROVEMENTS", "false").strip().lower() == "true"
    )
    max_promote_per_run = int(os.environ.get("MAX_PROMOTE_PER_RUN", "5"))
    publish_live = os.environ.get("PUBLISH_LIVE", "false").lower() == "true"
    max_rows_per_run = int(os.environ.get("MAX_ROWS_PER_RUN", "1"))

    gc = get_sheets_client()
    sh = gc.open_by_key(sheet_id)
    log_improvement_plan(
        sh,
        sheet_name=improvement_sheet_name,
        max_items=improvement_log_limit,
    )

    planner = sh.worksheet("Planner")
    analytics = sh.worksheet("Platform_Analytics")

    if promote_improvements:
        promote_ready_improvements(
            sh,
            planner,
            sheet_name=improvement_sheet_name,
            max_promote=max_promote_per_run,
        )

    records = planner.get_all_records()
    headers = planner.row_values(1)
    status_col = headers.index("status") + 1
    published_by_video = load_published_platforms(analytics)

    pending_rows = []
    for idx, row in enumerate(records, start=2):
        status = str(row.get("status", "")).strip().upper()
        vid = str(row.get("video_id", f"ROW-{idx}")).strip()
        if status == "PENDING":
            if len(published_by_video.get(vid, set())) >= (
                3 if str(row.get("format", "short")).strip().lower() != "long" else 1
            ):
                planner.update_cell(idx, status_col, "PUBLISHED")
                print(
                    f"{vid}: already has all platform rows in Platform_Analytics; marking PUBLISHED"
                )
                continue
            pending_rows.append((idx, row))

    if not pending_rows:
        print("No PENDING rows found in Planner.")
        return 0

    selected_rows = pending_rows[:max_rows_per_run]
    print(
        f"Found {len(pending_rows)} PENDING row(s); processing {len(selected_rows)} in this run."
    )

    yt_access_token = refresh_youtube_access_token(
        yt_client_id, yt_client_secret, yt_refresh_token
    )
    meta_info = verify_meta_targets(fb_page_id, fb_page_token, ig_user_id)
    print(
        "Verified YouTube OAuth refresh and Meta targets:",
        meta_info["ig"].get("username"),
    )

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    for row_num, row in selected_rows:
        video_id = str(row.get("video_id", f"ROW-{row_num}")).strip()
        media_format = str(row.get("format", "short")).strip().lower()
        if media_format not in ("short", "long"):
            media_format = "short"

        keywords = str(row.get("pixabay_keywords", "psychology")).strip()
        script_text = str(
            row.get("script_body") or row.get("hook_title") or ""
        ).strip()
        hook_title = str(row.get("hook_title") or video_id).strip()
        thumb_text = str(row.get("thumb_text") or hook_title).strip()
        yt_title = str(row.get("yt_title") or hook_title).strip()
        yt_description = str(row.get("yt_description") or script_text).strip()
        yt_tags = str(row.get("yt_tags") or "psychology,humanbehavior").strip()
        ig_fb_caption = str(
            row.get("ig_fb_caption") or f"{hook_title}\n\n{script_text}".strip()
        ).strip()
        clip_limit = 6 if media_format == "long" else 3
        cue_max_words = 8 if media_format == "long" else 4
        cue_wrap_width = 52 if media_format == "long" else 24

        try:
            clips = search_pixabay_videos(pixabay_key, keywords, limit=clip_limit)
            print(f"{video_id} ({media_format}): found {len(clips)} Pixabay clip(s)")

            with TemporaryDirectory() as tmp:
                work_dir = Path(tmp)
                audio_path = work_dir / "voiceover.mp3"
                cues_path = work_dir / "cues.json"
                out_mp4 = work_dir / f"{video_id}.mp4"
                thumb_path = work_dir / f"{video_id}_thumb.jpg"

                duration = synthesize_voiceover(
                    script_text,
                    audio_path,
                    tts_voice,
                    cues_out=cues_path,
                    max_words=cue_max_words,
                    wrap_width=cue_wrap_width,
                    rate=tts_rate,
                    pitch=tts_pitch,
                )
                mixed_audio_path = mix_ambient_bed(
                    voice_mp3=audio_path,
                    out_mp3=work_dir / "voiceover_mixed.mp3",
                    work_dir=work_dir,
                    music_path=ambient_music_path,
                    volume=ambient_music_volume,
                    mode=ambient_music_mode,
                )
                cue_count = (
                    len(json.loads(cues_path.read_text(encoding="utf-8")))
                    if cues_path.exists()
                    else 0
                )
                print(f"{video_id}: duration={duration:.1f}s, cue_count={cue_count}")
                downloaded = download_clips(clips, work_dir, limit=clip_limit)

                if media_format == "long":
                    render_long_video(
                        downloaded,
                        mixed_audio_path,
                        hook_title,
                        out_mp4,
                        work_dir,
                        script_body=script_text,
                        cues_path=cues_path,
                    )
                else:
                    render_vertical_reel(
                        downloaded,
                        mixed_audio_path,
                        hook_title,
                        out_mp4,
                        work_dir,
                        script_body=script_text,
                        cues_path=cues_path,
                    )

                generate_thumbnail(out_mp4, thumb_text, thumb_path, work_dir)

                media_url = upload_video_to_github_release(
                    out_mp4, video_id, gh_repo, gh_token
                )
                print(
                    f"{video_id}: hosted {media_format} URL -> {media_url} ({duration:.1f}s)"
                )

                thumb_url = ""
                if thumb_path.exists():
                    thumb_url = upload_video_to_github_release(
                        thumb_path,
                        video_id,
                        gh_repo,
                        gh_token,
                        content_type="image/jpeg",
                        asset_name=f"{video_id}_thumb.jpg",
                    )
                    print(f"{video_id}: hosted thumbnail URL -> {thumb_url}")

                if not publish_live:
                    planner.update_cell(row_num, status_col, "RENDERED_DRY_RUN")
                    analytics.append_row([
                        now_iso,
                        video_id,
                        f"media_release_{media_format}",
                        0,
                        0,
                        0,
                        0,
                        f"format={media_format}; duration={duration:.1f}s; url={media_url}; thumb={thumb_url}",
                    ])
                else:
                    done_platforms = published_by_video.setdefault(video_id, set())
                    yt_platform = (
                        "youtube_shorts" if media_format == "short" else "youtube_long"
                    )

                    yt_url = ""
                    if yt_platform not in done_platforms:
                        yt_url = upload_to_youtube(
                            mp4_path=out_mp4,
                            access_token=yt_access_token,
                            title=yt_title,
                            description=yt_description,
                            tags_csv=yt_tags,
                            is_short=(media_format == "short"),
                        )
                        if thumb_path.exists():
                            try:
                                upload_youtube_thumbnail(
                                    yt_url, thumb_path, yt_access_token
                                )
                                print(f"{video_id}: custom YouTube thumbnail uploaded")
                            except Exception as thumb_exc:
                                print(
                                    f"{video_id}: thumbnail upload warning ({thumb_exc})",
                                    file=sys.stderr,
                                )

                        analytics.append_row([
                            now_iso,
                            video_id,
                            yt_platform,
                            0,
                            0,
                            0,
                            0,
                            f"url={yt_url}; media={media_url}; thumb={thumb_url}",
                        ])
                        done_platforms.add(yt_platform)
                    else:
                        print(f"{video_id}: skipping {yt_platform} (already logged)")

                    if media_format == "short":
                        if "facebook_reels" not in done_platforms:
                            fb_url = upload_to_facebook_reel(
                                mp4_path=out_mp4,
                                page_id=fb_page_id,
                                page_token=fb_page_token,
                                caption=ig_fb_caption,
                            )
                            analytics.append_row([
                                now_iso,
                                video_id,
                                "facebook_reels",
                                0,
                                0,
                                0,
                                0,
                                f"url={fb_url}",
                            ])
                            done_platforms.add("facebook_reels")
                        else:
                            print(f"{video_id}: skipping facebook_reels (already logged)")

                        if "instagram_reels" not in done_platforms:
                            ig_url = upload_to_instagram_reel(
                                ig_user_id=ig_user_id,
                                page_token=fb_page_token,
                                video_url=media_url,
                                caption=ig_fb_caption,
                            )
                            analytics.append_row([
                                now_iso,
                                video_id,
                                "instagram_reels",
                                0,
                                0,
                                0,
                                0,
                                f"url={ig_url}",
                            ])
                            done_platforms.add("instagram_reels")
                        else:
                            print(f"{video_id}: skipping instagram_reels (already logged)")

                    planner.update_cell(row_num, status_col, "PUBLISHED")
        except Exception as exc:
            planner.update_cell(row_num, status_col, "FAILED")
            print(f"Error processing {video_id}: {exc}", file=sys.stderr)
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
