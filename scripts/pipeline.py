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
