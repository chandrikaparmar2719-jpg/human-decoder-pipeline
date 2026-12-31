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
}


def _normalize_topic(topic: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (
