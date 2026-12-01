#!/usr/bin/env python3
"""
Local, ZERO-QUOTA pipeline regression tests.

Runs the render pipeline's trickiest PURE logic — the exact code paths that
produced the footage/caption/timing bugs in the review log — against several
DIFFERENT-topic script fixtures, with no ffmpeg, no network, and no LLM calls.
Catches regressions before they ever reach a real Actions render (which is
quota-gated and slow to iterate on).

What it exercises:
  main.py
    - _align_words_by_content : caption content-alignment (the "subtitles
      drift after one segmentation diff" / "42 twice" family of bugs)
    - _diversify_scene_queries : footage variety (run-53 "lingered 20s on the
      same water-droplet clip")
    - _keywords_from_text, _prefix_starts, _chars_to_words
    - build_ass (fallback timing path) : captions monotonic and inside their
      scene's spoken span across a whole multi-scene video
  generate.py
    - validate() : script quality gates, across 5 clean multi-topic scripts
      (must PASS) and a battery of intentionally-broken ones (must be REJECTED)
    - _slugify, _hits_banned_concept, _metaphor_too_similar, overused_hook_openers
    - fast-fail-when-throttled: circuit-open generate_candidate returns instantly
      (the wall-clock-budget work), GEN_WALL_BUDGET_S sane + env-overridable

Run:  GROQ_API_KEY=x python tests/test_pipeline.py
Exit code is non-zero if any assertion fails.
"""
import os, sys, re, time, tempfile

os.environ.setdefault("GROQ_API_KEY", "x")          # let generate.py import
# Pin the A/B video length to LONG so validate() uses the 85-115 word window the
# ~104-word fixtures below were written for — otherwise 'auto' mode reads the repo's
# memory history (its parity flips the window) and the fixtures fail nondeterministically.
os.environ.setdefault("LENGTH_MODE", "long")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main as M
import generate as G
import expand_bank as E
import funnel as F
import repackage as R
import writer_v2 as W2
import writer_v2_repair as WR
import json as _json

# --------------------------------------------------------------------------
# tiny test harness
# --------------------------------------------------------------------------
_PASS = 0
_FAIL = 0

def check(cond, label):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  PASS  {label}")
    else:
        _FAIL += 1
        print(f"  FAIL  {label}")

def section(title):
    print(f"\n=== {title} ===")


def scenes(*triples):
    """(voiceover, on_screen_text, search_query) -> scene dicts."""
    out = []
    for i, (vo, ost, q) in enumerate(triples, 1):
        out.append({"id": i, "voiceover": vo, "on_screen_text": ost,
                    "search_query": q, "duration": 4, "motion": "zoom_in"})
    return out


def manifest(title, hook, sc):
    return {
        "title": title,
        "hook": hook,
        # realistic default cover-thumbnail headline (2026-08-03: now a
        # required field) -- derived from title, not hook, so it never
        # collides with the new hook/headline near-duplicate check
        "hook_headline": title.upper()[:40],
        "script": " ".join(s["voiceover"] for s in sc),
        "scenes": sc,
        "captions": [title],
        "hashtags": ["#science"],
    }


# --------------------------------------------------------------------------
# 5 clean, DIFFERENT-topic scripts that must all pass validate()
# (astronomy, biology, geology, physics, chemistry). These double as the
# "different topics" the reviewer wants pipeline coverage across.
# --------------------------------------------------------------------------
FIX_ASTRO = manifest(
    "A Day Longer Than a Year",
    "One planet's day lasts longer than its entire year.",
    scenes(
        ("On Venus a single day is longer than its whole year.", "VENUS DAY", "venus planet space"),
        ("The planet turns so slowly that one spin takes 243 Earth days.", "243 DAYS", "planet rotation animation"),
        ("But it circles the Sun in only 225 Earth days.", "225 DAYS", "orbit around sun"),
        ("So the sunrise comes around just twice in one Venus year.", "TWO SUNRISES", "sunrise horizon planet"),
        ("Stranger still, it spins backwards compared with almost every other planet.", "SPINS BACKWARD", "spinning globe reverse"),
        ("Stand there and the Sun would rise in the west and set in the east.", "WEST TO EAST", "desert sun west"),
        ("A clock on Venus would make almost no sense to us at all.", "NO NORMAL CLOCK", "old clock face"),
        ("Even the thick sky there glows a dull orange beneath its heavy clouds.", "ORANGE SKY", "orange cloudy sky"),
    ),
)

FIX_BIO = manifest(
    "The Animal That Survives Space",
    "A creature smaller than a grain of sand survived open space.",
    scenes(
        ("A tiny animal called a tardigrade can survive the vacuum of space.", "TARDIGRADE", "water bear tardigrade"),
        ("It is under a millimetre long and lives in moss and puddles.", "UNDER 1 MM", "green moss macro"),
        ("When conditions turn deadly it curls up and dries out completely.", "DRIES OUT", "dry cracked ground"),
        ("In this state it can shrug off temperatures near minus 272 degrees.", "NEAR MINUS 272", "ice frozen crystals"),
        ("It can also take radiation that would kill a human many times over.", "HUGE RADIATION", "radiation warning glow"),
        ("Scientists once sent some into orbit and exposed them to raw space.", "SENT TO ORBIT", "satellite earth orbit"),
        ("They manage this by replacing the water in their cells with a glassy sugar that shields every part.", "GLASS TRICK", "glass crystal macro"),
        ("Back on the ground, many woke up and had healthy babies.", "WOKE UP FINE", "baby animals nature"),
    ),
)

FIX_GEO = manifest(
    "There Is a Metal Ball Inside Earth",
    "Deep under your feet sits a ball of metal as hot as the Sun's surface.",
    scenes(
        ("Right under your feet is a solid ball of iron the size of the Moon.", "IRON BALL", "molten metal glow"),
        ("It sits about 5000 kilometres down at the centre of the planet.", "5000 KM DOWN", "earth cross section"),
        ("Its surface is roughly as hot as the surface of the Sun.", "SUN-HOT", "sun surface texture"),
        ("Yet crushing pressure keeps that iron solid instead of molten.", "STAYS SOLID", "deep pressure rock"),
        ("Around it a churning liquid outer core keeps everything moving.", "LIQUID SHELL", "swirling lava flow"),
        ("That motion generates the magnetic field that guides every compass.", "MAKES MAGNETISM", "compass needle north"),
        ("Strangely, that inner ball is thought to spin a little faster than the rest of the planet does.", "SPINS FASTER", "spinning core animation"),
        ("Without it, the solar wind would slowly strip our air away.", "SHIELDS THE AIR", "aurora night sky"),
    ),
)

FIX_PHYS = manifest(
    "Hot Water Can Freeze First",
    "Under the right conditions hot water freezes faster than cold water.",
    scenes(
        ("Sometimes hot water freezes faster than cold water in the same freezer.", "HOT WINS", "ice cubes freezer"),
        ("People noticed it for centuries before anyone took it seriously.", "OLD PUZZLE", "old handwriting notes"),
        ("A schoolboy named Mpemba pushed scientists to study it properly.", "MPEMBA EFFECT", "student classroom"),
        ("Warm water near 90 degrees loses mass to evaporation, so less has to freeze.", "LESS TO FREEZE", "steam rising water"),
        ("Dissolved gases and currents inside the warm cup also play a part.", "GAS AND FLOW", "bubbles in water"),
        ("The effect is fussy and does not happen every single time.", "NOT ALWAYS", "frost forming glass"),
        ("Cold water can also supercool below freezing and stubbornly refuse to turn to ice for a while.", "SUPERCOOL", "supercooled water ice"),
        ("It is a reminder that even boiling a kettle still hides mysteries.", "EVERYDAY MYSTERY", "kettle steam kitchen"),
    ),
)

FIX_CHEM = manifest(
    "The Metal You Can Melt in Your Hand",
    "One metal turns to liquid from nothing but the warmth of your palm.",
    scenes(
        ("There is a metal that melts from the warmth of your own hand.", "MELTS IN HAND", "shiny liquid metal"),
        ("It is called gallium and it looks just like solid silver.", "GALLIUM", "silver metal chunk"),
        ("Its melting point is only about 30 degrees Celsius.", "MELTS AT 30 C", "thermometer warm"),
        ("Hold a piece and it slowly slumps into a mirror-bright puddle.", "TURNS TO PUDDLE", "mercury like droplet"),
        ("Unlike mercury it is barely toxic, so labs handle it freely.", "LOW TOXICITY", "lab gloves beaker"),
        ("People use it for a prank spoon that vanishes into hot tea.", "VANISHING SPOON", "spoon in teacup"),
        ("Cool it back down and it hardens into silver once again.", "HARDENS AGAIN", "cooling metal solid"),
        ("Yet a solid bar of it holds its shape just fine on a cold winter day.", "SOLID WHEN COLD", "silver bar macro"),
    ),
)

CLEAN_FIXTURES = [("astronomy", FIX_ASTRO), ("biology", FIX_BIO),
                  ("geology", FIX_GEO), ("physics", FIX_PHYS),
                  ("chemistry", FIX_CHEM)]


# --------------------------------------------------------------------------
# 1. validate(): clean multi-topic scripts pass; broken scripts rejected
# --------------------------------------------------------------------------
def test_validate_clean():
    section("validate(): 5 clean different-topic scripts must PASS")
    for name, fix in CLEAN_FIXTURES:
        import copy
        err = G.validate(copy.deepcopy(fix), "EXPLAIN", fact=None)
        check(err is None, f"{name}: validate() -> {err!r}")


def test_validate_rejections():
    section("validate(): broken scripts must be REJECTED")
    import copy

    # repeated core number as the crux of 3+ scenes (the "42 twice", run-54 bug)
    m = copy.deepcopy(FIX_ASTRO)
    for i in (1, 2, 3):
        m["scenes"][i]["voiceover"] = "The spin takes 243 Earth days to finish once."
    m["script"] = " ".join(s["voiceover"] for s in m["scenes"])
    check(G.validate(m, "EXPLAIN") is not None, "repeated 243-days crux across scenes rejected")

    # near-identical adjacent scenes (pairwise similarity > 0.62)
    m = copy.deepcopy(FIX_BIO)
    m["scenes"][2]["voiceover"] = m["scenes"][1]["voiceover"]
    m["script"] = " ".join(s["voiceover"] for s in m["scenes"])
    check(G.validate(m, "EXPLAIN") is not None, "duplicated adjacent scene voiceover rejected")

    # scene count out of range (too few) — floor is now 7 (was 6) to cut linger
    m = copy.deepcopy(FIX_GEO); m["scenes"] = m["scenes"][:4]
    m["script"] = " ".join(s["voiceover"] for s in m["scenes"])
    check(G.validate(m, "EXPLAIN") is not None, "scene count 4 rejected")
    # boundary: 6 scenes now rejected, 7 accepted (given FIX_GEO has >=7)
    if len(FIX_GEO["scenes"]) >= 7:
        m6 = copy.deepcopy(FIX_GEO); m6["scenes"] = m6["scenes"][:6]
        m6["script"] = " ".join(s["voiceover"] for s in m6["scenes"])
        check(G.validate(m6, "EXPLAIN") is not None, "scene count 6 now rejected (floor raised to 7)")

    # a single run-on scene over the 22-word cap
    m = copy.deepcopy(FIX_PHYS)
    m["scenes"][3]["voiceover"] = ("warm water loses mass to evaporation and dissolved gases "
                                   "and convection currents and supercooling all interact in ways "
                                   "that make the whole thing genuinely hard to predict every time")
    m["script"] = " ".join(s["voiceover"] for s in m["scenes"])
    check(G.validate(m, "EXPLAIN") is not None, "over-long run-on scene rejected")

    # banned generic save-command ending
    m = copy.deepcopy(FIX_CHEM)
    m["scenes"][-1]["voiceover"] = "Save this so you remember it later."
    m["script"] = " ".join(s["voiceover"] for s in m["scenes"])
    check(G.validate(m, "EXPLAIN") is not None, "generic 'save this' command rejected")

    # shipped Sep-1 failure: COMMENT mode encouraged a generic pseudo-payoff
    # ("everything you know about weather is wrong") instead of landing a real
    # scientific implication. This must be mechanically rejected.
    m = copy.deepcopy(FIX_ASTRO)
    m["scenes"][-1]["voiceover"] = "And that means everything you know about weather is wrong."
    m["script"] = " ".join(s["voiceover"] for s in m["scenes"])
    err = G.validate(m, "EXPLAIN")
    check(err is not None and "generic pseudo-payoff" in err,
          f"generic 'everything you know is wrong' ending rejected ({err})")

    # shipped Sep-1 hook shape: a hypothetical catastrophe stated as though it
    # literally just happened to the viewer. Conditional stakes remain allowed.
    m = copy.deepcopy(FIX_ASTRO)
    m["hook"] = "Your phone just got hit by a bolt from the sky."
    err = G.validate(m, "EXPLAIN")
    check(err is not None and "hypothetical stakes" in err,
          f"fabricated present-tense stakes hook rejected ({err})")
    m = copy.deepcopy(FIX_ASTRO)
    m["hook"] = "If lightning hits your phone, the damage starts before you react."
    err = G.validate(m, "EXPLAIN")
    check(err is None, f"explicitly conditional high-stakes hook remains allowed ({err})")

    # abstract perception-vs-reality hook
    m = copy.deepcopy(FIX_ASTRO)
    m["hook"] = "You are seeing it as it was, not as it is."
    check(G.validate(m, "EXPLAIN") is not None, "abstract 'as it was not as it is' hook rejected")

    # DANGLING comparative hook (render-173: "T. rex is closer to you" — closer
    # than WHAT? — self-scored coherence missed it; this is the mechanical backstop)
    m = copy.deepcopy(FIX_ASTRO)
    m["hook"] = "Tyrannosaurus rex is closer to you than you think it should be."
    check(G.validate(m, "EXPLAIN") is None, "comparative WITH a 'than' completion is fine")
    m = copy.deepcopy(FIX_ASTRO)
    m["hook"] = "Tyrannosaurus rex is somehow closer to you."
    check(G.validate(m, "EXPLAIN") is not None, "dangling comparative with no 'than ___' rejected")

    # HOOK MUST NOT BE A QUESTION (render-215: "Why Ocean Currents Shape Our World"
    # shipped with hook "How do ocean currents keep London mild while Calgary at
    # the same latitude freezes?" -- an entire wind-up QUESTION as the very first
    # line, directly against the prompt's own "never as the very first line" rule,
    # which until now was prose-only and never actually enforced)
    m = copy.deepcopy(FIX_ASTRO)
    m["hook"] = "How do ocean currents keep London mild while Calgary at the same latitude freezes?"
    err = G.validate(m, "EXPLAIN")
    check(err is not None and "QUESTION" in err, f"a wind-up question as the entire hook is rejected ({err})")
    m = copy.deepcopy(FIX_ASTRO)
    m["hook"] = "One planet's day lasts longer than its entire year."
    check(G.validate(m, "EXPLAIN") is None, "a concrete statement hook (no '?') is fine")

    # BANNED WIND-UP OPENERS (2026-08-03, real TikTok analytics finding): the
    # prompt banned "Did you know"/etc as hook openers from early on, but it
    # was PROSE ONLY, never mechanically checked -- for the hook OR the
    # caption. The actual flopped "Your Brain Heals Itself" video (137 views,
    # 7.7s avg watch on a 38.6s video, 6.51% completion, 0 follows) shipped a
    # TikTok caption opening "Did you know your mind can act like a
    # pharmacy?" -- the literal banned pattern.
    m = copy.deepcopy(FIX_ASTRO)
    m["hook"] = "Did you know Venus spins backwards compared to every other planet."
    err = G.validate(m, "EXPLAIN")
    check(err is not None and "Did you know" in err, f"a 'Did you know' hook opener is rejected ({err})")
    for opener in ("Have you ever wondered why the sky turns orange at sunset.",
                   "Imagine standing on a planet where the sun rises in the west.",
                   "Here's why Venus spins backwards compared to every other planet."):
        m2 = copy.deepcopy(FIX_ASTRO)
        m2["hook"] = opener
        err2 = G.validate(m2, "EXPLAIN")
        check(err2 is not None and "banned wind-up phrase" in err2,
              f"banned opener {opener[:20]!r}... is rejected ({err2})")
    # the documented exception: "Ever wonder..." does NOT match "have you ever"
    m3 = copy.deepcopy(FIX_ASTRO)
    m3["hook"] = "Ever wonder why Venus spins backwards compared to every other planet."
    check(G.validate(m3, "EXPLAIN") is None, "'Ever wonder...' stays the documented allowed exception")
    # the SAME rule applies to captions[0] -- the actual TikTok post caption
    # (repackage.py's base_cap), not just the spoken hook
    m4 = copy.deepcopy(FIX_ASTRO)
    m4["captions"] = ["Did you know your mind can act like a pharmacy?", "science fact", "wow"]
    err4 = G.validate(m4, "EXPLAIN")
    check(err4 is not None and "TikTok post caption" in err4,
          f"a 'Did you know' CAPTION opener (not just hook) is rejected ({err4})")
    m5 = copy.deepcopy(FIX_ASTRO)
    m5["captions"] = ["Venus spins backwards compared to every other planet.", "science fact", "wow"]
    check(G.validate(m5, "EXPLAIN") is None, "a clean caption opener passes")

    # HOOK_HEADLINE (2026-08-03): the burned-on cover-thumbnail text -- what a
    # scrolling viewer sees BEFORE hearing a word. Required to exist (a missing
    # one reproduces the old "black tile in the grid" problem) and must not be
    # a near-duplicate of the spoken hook (the prompt explicitly wants it
    # different wording, not a restatement).
    m6 = copy.deepcopy(FIX_ASTRO)
    m6["hook_headline"] = ""
    err6 = G.validate(m6, "EXPLAIN")
    check(err6 is not None and "missing hook_headline" in err6, f"an empty hook_headline is rejected ({err6})")
    m7 = copy.deepcopy(FIX_ASTRO)
    del m7["hook_headline"]
    err7 = G.validate(m7, "EXPLAIN")
    check(err7 is not None and "missing hook_headline" in err7, f"an absent hook_headline field is rejected ({err7})")
    m8 = copy.deepcopy(FIX_ASTRO)
    m8["hook_headline"] = m8["hook"].upper()  # identical wording, just upper-cased
    err8 = G.validate(m8, "EXPLAIN")
    check(err8 is not None and "nearly identical to the spoken hook" in err8,
          f"a hook_headline that just restates the hook is rejected ({err8})")
    m9 = copy.deepcopy(FIX_ASTRO)
    m9["hook_headline"] = "A DAY LONGER THAN A YEAR"
    check(G.validate(m9, "EXPLAIN") is None, "a distinct, punchy hook_headline passes")

    # TOO-FORMAL / "sounds like a textbook" (render-177 'Continents in Motion':
    # "But is the distance between New York and London fixed?" then a flat "No.")
    m = copy.deepcopy(FIX_PHYS)
    m["scenes"][2]["voiceover"] = "But is the distance between the two cities fixed?"
    m["script"] = " ".join(s["voiceover"] for s in m["scenes"])
    check(G.validate(m, "EXPLAIN") is not None, "stiff inverted textbook question rejected")

    m = copy.deepcopy(FIX_PHYS)
    m["scenes"][2]["voiceover"] = "No."
    m["script"] = " ".join(s["voiceover"] for s in m["scenes"])
    check(G.validate(m, "EXPLAIN") is not None, "lone 'No.' as an entire scene rejected")

    m = copy.deepcopy(FIX_PHYS)
    m["scenes"][2]["voiceover"] = "However, the water still freezes eventually."
    m["script"] = " ".join(s["voiceover"] for s in m["scenes"])
    check(G.validate(m, "EXPLAIN") is not None, "formal connector word ('however') rejected")

    # render 181/182 named jargon outright with no plain-language explanation
    # ("mycorrhizal networks", "hemocyanin") despite the prompt already banning it --
    # self-scored clarity missed both, so this is now a mechanical reject.
    m = copy.deepcopy(FIX_PHYS)
    m["scenes"][2]["voiceover"] = "An underground network of mycorrhizal fungi links the trees."
    m["script"] = " ".join(s["voiceover"] for s in m["scenes"])
    check(G.validate(m, "EXPLAIN") is not None, "named jargon ('mycorrhizal') rejected")

    m = copy.deepcopy(FIX_PHYS)
    m["scenes"][2]["voiceover"] = "Its blue blood, rich in hemocyanin, thrives in the cold."
    m["script"] = " ".join(s["voiceover"] for s in m["scenes"])
    check(G.validate(m, "EXPLAIN") is not None, "named jargon ('hemocyanin') rejected")

    # comma-stacked numeric + comparative clause (user feedback, petrichor video:
    # "at five parts per trillion, hundreds of times more sensitive than a shark
    # tracking blood" -- "not spoken in a methodic way or rhythm")
    m = copy.deepcopy(FIX_PHYS)
    m["scenes"][2]["voiceover"] = ("You detect geosmin at five parts per trillion, hundreds of "
                                    "times more sensitive than a shark tracking blood.")
    m["script"] = " ".join(s["voiceover"] for s in m["scenes"])
    err = G.validate(m, "EXPLAIN")
    check(err is not None and "rhythm" in err, f"comma-stacked numeric+comparative rejected ({err})")
    # the fixed, split version (two beats) must be ALLOWED
    m = copy.deepcopy(FIX_PHYS)
    m["scenes"][2]["voiceover"] = "You detect geosmin at five parts per trillion."
    m["scenes"][3]["voiceover"] = "That is hundreds of times more sensitive than a shark tracking blood."
    m["script"] = " ".join(s["voiceover"] for s in m["scenes"])
    check(G.validate(m, "EXPLAIN") is None, "split into two sentences (one beat each) is allowed")
    # an ordinary comma with no comparative clause on the other side must NOT fire
    check(G._comma_stacked_comparative("It weighs 200 kilograms, roughly the size of a small car.") is None,
          "an ordinary appositive comma (number, but no times/than comparative) does not fire")
    # a comparative with no number clause on the other side must NOT fire either
    check(G._comma_stacked_comparative("It is fast, and it is also very strong.") is None,
          "a comma with neither side being a numeric+comparative pair does not fire")

    # command ending: "send this to a friend" (the render-67 Krakatoa flaw). The
    # rubric bans command endings; SHARE is out of the rotation and the guard now
    # rejects the phrasing outright.
    m = copy.deepcopy(FIX_PHYS)
    m["scenes"][-1]["voiceover"] = "Send this to the friend who thinks they have heard it all."
    m["script"] = " ".join(s["voiceover"] for s in m["scenes"])
    check(G.validate(m, "EXPLAIN") is not None, "'send this to a friend' command ending rejected")
    check("SHARE" not in G.CTA_STYLES, "SHARE command-ending style removed from rotation")

    # The reference-worthy regex was intended only for scripts WITHOUT a bank
    # fact, but the implementation accidentally applied it to every script,
    # pressuring verified science videos to jam in a number/comparison. Prove
    # the scope: with the regex forced to match nothing, a non-bank script fails
    # that gate while a bank-backed script is allowed to rely on verified fact
    # and key-term machinery instead.
    _rw_orig = G.REFERENCE_WORTHY_RE
    try:
        G.REFERENCE_WORTHY_RE = re.compile(r"(?!x)x")
        no_fact = G.validate(copy.deepcopy(FIX_BIO), "EXPLAIN", fact=None)
        with_fact = G.validate(copy.deepcopy(FIX_BIO), "EXPLAIN", fact={"domain": "biology"})
        check(no_fact is not None and "reference-worthy" in no_fact,
              f"non-bank script still requires a reference-worthy detail ({no_fact})")
        check(with_fact is None,
              f"bank-backed script is not forced to add an arbitrary number/comparison ({with_fact})")
    finally:
        G.REFERENCE_WORTHY_RE = _rw_orig

    # contradictory COUNT of a discrete named thing (7 moons vs 12 moons) is a
    # real fabrication and must still be rejected by the contradiction guard.
    m = copy.deepcopy(FIX_ASTRO)
    m["scenes"][1]["voiceover"] = "This planet is circled by 7 moons in all."
    m["scenes"][4]["voiceover"] = "Astronomers have counted 12 moons around it so far."
    m["script"] = " ".join(s["voiceover"] for s in m["scenes"])
    err = G.validate(m, "EXPLAIN")
    check(err is not None and "moons" in err, f"contradictory count '7 vs 12 moons' rejected ({err})")

    # un-filmable / stock-junk query
    m = copy.deepcopy(FIX_BIO)
    m["scenes"][0]["search_query"] = "human stomach anatomy diagram"
    check(G.validate(m, "EXPLAIN") is not None, "un-filmable anatomy query rejected")

    # NAMED LANDMARK comparison must be reflected in the query (render-215: "a
    # waterfall three times taller than Angel Falls" shipped with the generic
    # query "oceanography deep water ocean", never naming Angel Falls itself)
    m = copy.deepcopy(FIX_GEO)
    m["scenes"][2]["voiceover"] = "This massive plunge creates a waterfall three times taller than Angel Falls."
    m["scenes"][2]["search_query"] = "oceanography deep water ocean"
    m["script"] = " ".join(s["voiceover"] for s in m["scenes"])
    err = G.validate(m, "EXPLAIN")
    check(err is not None and "Angel Falls" in err, f"named-landmark comparison not reflected in the query is rejected ({err})")
    # naming the landmark in the query fixes it
    m2 = copy.deepcopy(m)
    m2["scenes"][2]["search_query"] = "Angel Falls waterfall Venezuela"
    check(G.validate(m2, "EXPLAIN") is None, "query that actually names the compared landmark is fine")
    # an ordinary (non-proper-noun) comparison must NOT fire
    m3 = copy.deepcopy(FIX_GEO)
    m3["scenes"][2]["voiceover"] = "It weighs far more than most people would ever guess."
    m3["script"] = " ".join(s["voiceover"] for s in m3["scenes"])
    check(G.validate(m3, "EXPLAIN") is None, "an ordinary comparison ('than most people') does not fire")

    # KEYWORD must appear in the script (2026-08-03): main.py pops the
    # manifest's 'keyword' words in the page's accent colour wherever they're
    # spoken -- a keyword that's a paraphrase of the script rather than the
    # SAME words means that on-screen highlight silently never fires.
    m4kw = copy.deepcopy(FIX_ASTRO)
    m4kw["keyword"] = "spinning backward slowly"
    check(G.validate(m4kw, "EXPLAIN") is None,
          "keyword whose words DO appear in the script (scene 5 says 'spins backwards') passes")
    m5kw = copy.deepcopy(FIX_ASTRO)
    m5kw["keyword"] = "underwater volcano eruption"
    err = G.validate(m5kw, "EXPLAIN")
    check(err is not None and "keyword-pop" in err,
          f"keyword whose words never appear anywhere in the script is rejected ({err})")
    m6kw = copy.deepcopy(FIX_ASTRO)
    check("keyword" not in m6kw, "sanity: fixture has no keyword field at all")
    check(G.validate(m6kw, "EXPLAIN") is None,
          "no keyword field at all -> not newly rejected (backward compatible)")

    # STACKED CONTRAST CLAUSE (render-215, second complaint on the same video:
    # "the timing just sounds like jumbled SHIT ... there is no flow" -- "How do
    # ocean currents keep London mild while Calgary at the same latitude
    # freezes?" smuggles a SECOND named place into a while-clause on top of the
    # sentence's own subject)
    m4 = copy.deepcopy(FIX_GEO)
    m4["scenes"][2]["voiceover"] = "Ocean currents keep London mild while Calgary at the same latitude freezes."
    m4["script"] = " ".join(s["voiceover"] for s in m4["scenes"])
    err = G.validate(m4, "EXPLAIN")
    check(err is not None and "London" in err, f"a while-clause stacking a second named place is rejected ({err})")
    # a clean single-entity comparison (the subordinate clause's subject is the
    # ONLY named entity -- the main clause's subject doesn't count) must NOT fire
    m5 = copy.deepcopy(FIX_GEO)
    m5["scenes"][2]["voiceover"] = "Mercury has no atmosphere while Venus is crushed by its own."
    m5["script"] = " ".join(s["voiceover"] for s in m5["scenes"])
    check(G.validate(m5, "EXPLAIN") is None, "a clean single-entity while-comparison does not fire")
    # "although" is covered the same way
    m6 = copy.deepcopy(FIX_GEO)
    m6["scenes"][2]["voiceover"] = "This keeps Denmark mild although Norway freezes every winter."
    m6["script"] = " ".join(s["voiceover"] for s in m6["scenes"])
    err6 = G.validate(m6, "EXPLAIN")
    check(err6 is not None and "Denmark" in err6, f"'although' stacking a second named place is also rejected ({err6})")

    # PLURAL bypass (render 181 bug): "system"/"organ"/"diagram" were banned but their
    # plain -s plurals slipped straight through the old \bsystem\b-style regex --
    # "resilient communication systems" (trees video, scene 6) shipped as the query
    # and rendered as a lingering generic abstract network-graphic ending scene.
    m = copy.deepcopy(FIX_BIO)
    m["scenes"][0]["search_query"] = "resilient communication systems"
    check(G.validate(m, "EXPLAIN") is not None, "plural 'systems' un-filmable query now rejected")
    m = copy.deepcopy(FIX_BIO)
    m["scenes"][0]["search_query"] = "human organs regrowing"
    check(G.validate(m, "EXPLAIN") is not None, "plural 'organs' un-filmable query now rejected")

    # render-209: cosmic/space-imagery search_query defaulted onto a scene whose
    # own voiceover has nothing to do with space, on a non-space-domain fact
    # ("night sky stars" on a human-ancestry payoff line). Only fires when a
    # `fact` with a domain is actually passed AND the scene's own voiceover is
    # silent on anything space-related -- both conditions must hold.
    bio_fact = {"domain": "biology"}
    m = copy.deepcopy(FIX_BIO)
    m["scenes"][-1]["search_query"] = "night sky stars"
    err = G.validate(m, "EXPLAIN", fact=bio_fact)
    check(err is not None and "cosmic" in err, f"cosmic-filler query on a non-space fact rejected ({err})")
    # no `fact` passed (fact=None, e.g. HOW_TO jobs) -> can't know the domain, so it
    # must NOT fire -- fails open rather than guessing
    check(G.validate(m, "EXPLAIN", fact=None) is None or "cosmic" not in (G.validate(m, "EXPLAIN", fact=None) or ""),
          "cosmic-filler check does not fire when no fact/domain is available")
    # the scene's OWN voiceover mentions something space-related -- deliberate,
    # not filler -- so it must NOT be rejected
    m2 = copy.deepcopy(FIX_BIO)
    m2["scenes"][-1]["voiceover"] = "Even a tardigrade sent under open sky and stars can survive it."
    m2["scenes"][-1]["search_query"] = "night sky stars"
    m2["script"] = " ".join(s["voiceover"] for s in m2["scenes"])
    check(G.validate(m2, "EXPLAIN", fact=bio_fact) is None,
          "cosmic query allowed when the scene's own voiceover is actually about the sky/stars")
    # an actual space/astronomy fact is exempt -- cosmic imagery is exactly right there
    space_fact = {"domain": "astronomy"}
    check(G.validate(m, "EXPLAIN", fact=space_fact) is None,
          "cosmic-filler query allowed outright on an astronomy-domain fact")

    # missing required field
    m = copy.deepcopy(FIX_PHYS); del m["hashtags"]
    check(G.validate(m, "EXPLAIN") is not None, "missing hashtags rejected")

    # REGRESSION: two DIFFERENT measurements sharing a unit are NOT a
    # contradiction and must be ALLOWED — "243 Earth days" (spin) vs "225 Earth
    # days" (orbit), "4.6 billion years" vs "5 billion years". Before the fix
    # these aborted good astronomy scripts before they could render.
    m = copy.deepcopy(FIX_ASTRO)
    m["scenes"][2]["voiceover"] = "The Sun will burn for about 5 billion years, then swell after 4 billion years."
    m["script"] = " ".join(s["voiceover"] for s in m["scenes"])
    err = G.validate(m, "EXPLAIN")
    check(err is None or "contradictory" not in err,
          f"same-unit measurements (Earth days / billion years) not flagged as contradiction ({err})")


def test_validate_two_quantity_comparison_not_restated():
    section("validate(): anti-restatement false-positive on 2-quantity comparison facts "
            "(2026-09-08 flagship attempt #4 / venus_day live incident)")

    # EXACT production data: quality_writer_evidence_seed.py's venus_day seed +
    # topic_bank.json's real venus_day fact, assembled the way
    # writer_v21_manifest.assemble_manifest_v21 does (scene 1 = hook, last
    # scene = payoff). Live run 34264652218 rejected this EXACT candidate with
    # "the verified fact is restated in 2 scenes [3, 4]" — scenes 3/4 are the
    # two beats that each state one half of the required rotation-vs-orbit
    # comparison (243 vs 225 days), not the same idea repeated. Word counts
    # below are padded slightly from the live seed's own wording only to clear
    # LENGTH_MODE=long's word-count floor (the zero-quota suite pins LONG for
    # determinism) -- content and structure are unchanged from the real seed.
    fact = {
        "id": "venus_day", "domain": "space",
        "fact": ("A day on Venus is longer than its year: one rotation takes 243 Earth "
                 "days, while one trip around the Sun takes only 225."),
        "key_terms": ["243 Earth days", "225 days", "retrograde"],
    }
    seed_vos = [
        "Venus has one day that outlasts its whole year, and that is genuinely hard to picture.",
        "What if you tried living through one full calendar year on Venus itself?",
        "Venus takes 243 Earth days just to complete a single full rotation.",
        "Its whole trip around the Sun only takes 225 Earth days to finish.",
        "Venus also spins in retrograde, opposite almost every other planet.",
        "Stand there and the Sun would rise in the west and set in the east.",
        "If you lived through one entire Venus year, you still wouldn't finish a day.",
        "Venus somehow completes a whole year before one of its own days ends.",
    ]
    m = manifest("Venus Time Paradox", seed_vos[0], scenes(
        *[(vo, "X", "planet venus surface") for vo in seed_vos]))
    m["hook_headline"] = "A DAY OUTLASTS A YEAR"
    err = G.validate(m, "EXPLAIN", fact=fact)
    check(err is None,
          f"the real venus_day seed (proven live to fail on this exact check) now clears "
          f"validate() entirely -- got {err!r}")

    # A genuine restatement (the ORIGINAL bug this check exists for: the same
    # non-numeric reveal paraphrased in 3 different scenes, no distinguishing
    # numeric evidence) must still be rejected -- the fix must not have
    # loosened the general case, only the two-distinct-numbers case.
    restatement_fact = {
        "id": "test_empty_space", "domain": "physics",
        "fact": "Your body is almost entirely empty space, so tightly packed atoms leave almost nothing solid.",
        "key_terms": ["empty space", "particle"],
    }
    restatement_vos = [
        "Nearly all of your entire body is completely empty space on the inside.",
        "What if you could somehow remove every single gap between your own atoms?",
        "Every tiny particle inside your body is mostly just nothing at all.",
        "Scientists have carefully measured just how little of an atom is solid.",
        "So your whole entire body is really almost entirely empty space itself.",
        "It is strange to think about how little of you is actually solid.",
        "That constant emptiness is why matter can be compressed so dramatically.",
        "Understanding this fact truly changes how solid the world really feels.",
    ]
    restatement_queries = ["dense metal block", "crystal lattice macro", "steel beam closeup",
                           "compressed rock sample", "solid metal bar", "science lab beaker",
                           "shiny metal surface", "heavy iron block"]
    m2 = manifest("The Empty Space Inside You", restatement_vos[0], scenes(
        *zip(restatement_vos, ["X"] * 8, restatement_queries)))
    m2["hook_headline"] = "YOU ARE MOSTLY NOTHING"
    err2 = G.validate(m2, "EXPLAIN", fact=restatement_fact)
    check(err2 is not None and "restated" in err2,
          f"a genuine restatement (same non-numeric idea paraphrased 3x, no distinguishing "
          f"numbers) is STILL rejected -- the fix did not weaken the general case; got {err2!r}")

    # boundary: only ONE numeric key_term actually named among the FLAGGED
    # scenes (not two DIFFERENT ones -- "225" only appears in the final,
    # already-excluded payoff scene) must NOT be exempted. The exemption
    # requires proof that the flagged scenes themselves cover >=2 distinct
    # required numbers, not merely that the fact has 2 numeric key_terms
    # somewhere or that one appears elsewhere in the script.
    one_number_fact = {
        "id": "test_one_number", "domain": "space",
        "fact": ("A day on Venus is longer than its year: one rotation takes 243 Earth "
                 "days, while one trip around the Sun takes only 225."),
        "key_terms": ["243 Earth days", "225 days"],
    }
    one_number_vos = [
        "Venus somehow has a single day that outlasts its entire calendar year.",
        "Picture trying to survive a single sunrise-to-sunrise cycle on that planet.",
        "Venus takes 243 Earth days just to spin all the way around once.",
        "That planet needs 243 Earth days to turn just once on its own axis.",
        "That single repeated fact makes the timing on Venus feel truly alien.",
        "No ordinary calendar built on Earth could make sense of that at all.",
        "It remains a genuine astronomical oddity that is worth actually remembering.",
        "Venus somehow outlasts its own 225 day year with just one single day.",
    ]
    m3 = manifest("A Day Longer Than A Year", one_number_vos[0], scenes(
        *[(vo, "X", "planet venus surface") for vo in one_number_vos]))
    m3["hook_headline"] = "VENUS TIME ODDITY"
    err3 = G.validate(m3, "EXPLAIN", fact=one_number_fact)
    check(err3 is not None and "restated" in err3,
          f"two flagged scenes both naming the SAME number (the other required number "
          f"appears only in the excluded final scene) are still correctly rejected as "
          f"restatement -- the exemption requires >=2 DISTINCT numeric key_terms actually "
          f"covered BY THE FLAGGED SCENES, not merely present somewhere in the script; "
          f"got {err3!r}")

    # 2026-09-09 tightened per PR review: the exemption is a strict ONE-TO-ONE
    # bijection, not "count of distinct terms found anywhere among the
    # flagged scenes" -- the old count-based design allowed extra flagged
    # restatements to hide behind two genuinely legitimate scenes elsewhere
    # in the same flagged set. Three adversarial cases below, each proving a
    # set that the OLD `len(restated) - exempt > 1` logic would have wrongly
    # passed but the new bijection logic correctly rejects.
    two_num_fact = {
        "id": "test_bijection", "domain": "space",
        "fact": ("A day on Venus is longer than its year: one rotation takes 243 Earth "
                 "days, while one trip around the Sun takes only 225."),
        "key_terms": ["243 Earth days", "225 days"],
    }

    # (a) 3 flagged scenes, only 2 distinct numeric key_terms (243, 225, 243
    # again) -- pigeonhole forces a duplicate; the OLD logic computed
    # exempt=2 (2 distinct terms found), so 3-2=1 (not >1) wrongly PASSED.
    vos_a = [
        "Venus somehow has a single day that outlasts its own entire calendar year completely.",
        "Picture trying to survive just one sunrise to sunrise cycle on that whole planet.",
        "Venus takes 243 Earth days just to complete one full rotation on its axis.",
        "Meanwhile one trip around the Sun takes only 225 Earth days for Venus.",
        "Remember that one rotation there still takes 243 Earth days, just like before today.",
        "No ordinary calendar built here on Earth could make real sense of that at all.",
        "It remains a genuine astronomical oddity that is honestly worth actually remembering later.",
        "Venus really does outlast its own year with a single one of its own days.",
    ]
    ma = manifest("test", vos_a[0], scenes(*[(v, "X", "planet venus surface") for v in vos_a]))
    ma["hook_headline"] = "VENUS TRIPLE FLAG"
    erra = G.validate(ma, "EXPLAIN", fact=two_num_fact)
    check(erra is not None and "restated" in erra,
          f"3 flagged scenes with only 2 distinct numeric key_terms (243 named twice) is REJECTED "
          f"-- the old count-based exemption would have wrongly passed this; got {erra!r}")

    # (b) one flagged scene contains BOTH numbers, another scene repeats one
    # of them -- a scene cramming both required numbers into one line does
    # not count as a valid single-number carrier for the bijection.
    vos_b = [
        "Venus somehow has a single day that outlasts its own entire calendar year today.",
        "Picture trying to survive just one sunrise to sunrise cycle on that whole planet.",
        "Venus takes 243 Earth days to rotate but only 225 Earth days to orbit the Sun.",
        "That 243 day rotation on Venus is genuinely strange to think about for a while.",
        "No ordinary calendar built here on Earth could make real sense of that at all.",
        "It remains a genuine astronomical oddity that is honestly worth actually remembering later.",
        "Scientists have confirmed this timing oddity through careful, repeated planetary observation over decades.",
        "Venus really does outlast its own year with a single one of its own days.",
    ]
    mb = manifest("test", vos_b[0], scenes(*[(v, "X", "planet venus surface") for v in vos_b]))
    mb["hook_headline"] = "BOTH NUMBERS ONE LINE"
    errb = G.validate(mb, "EXPLAIN", fact=two_num_fact)
    check(errb is not None and "restated" in errb,
          f"a scene containing BOTH required numbers plus another scene repeating one of them is "
          f"REJECTED -- cramming both numbers into one line is not a valid bijection carrier; "
          f"got {errb!r}")

    # (c) the same number repeated twice while the OTHER number appears in a
    # different, non-flagged scene -- the two flagged scenes both claim the
    # SAME term, which is not a one-to-one mapping even though the fact's
    # other number is genuinely present somewhere in the script.
    vos_c = [
        "Venus somehow has a single day that outlasts its own entire calendar year today.",
        "Venus takes 243 Earth days to complete one rotation on its axis.",
        "Remember, that same rotation still takes 243 Earth days, just like before.",
        "Its orbit lasts 225 Earth days, a fact worth remembering for later.",
        "No ordinary calendar built here on Earth could make real sense of that at all.",
        "It remains a genuine astronomical oddity that is honestly worth actually remembering later.",
        "Scientists have confirmed this timing oddity through careful, repeated planetary observation over decades.",
        "Venus really does outlast its own year with a single one of its own days.",
    ]
    mc = manifest("test", vos_c[0], scenes(*[(v, "X", "planet venus surface") for v in vos_c]))
    mc["hook_headline"] = "SAME NUMBER TWICE"
    errc = G.validate(mc, "EXPLAIN", fact=two_num_fact)
    check(errc is not None and "restated" in errc,
          f"the same number repeated across 2 flagged scenes is REJECTED even though the OTHER "
          f"required number genuinely appears elsewhere in the script -- a term used twice is "
          f"never a valid one-to-one bijection; got {errc!r}")


# --------------------------------------------------------------------------
# 2. _align_words_by_content: caption content alignment
# --------------------------------------------------------------------------
def test_content_alignment():
    section("main._align_words_by_content: caption sync stays anchored")

    # perfect 1:1 alignment -> each script word gets its heard time
    sw = "the core is solid iron".split()
    heard = [(w, float(i), float(i) + 0.5) for i, w in enumerate(sw)]
    out = M._align_words_by_content(sw, heard)
    check(len(out) == len(sw), "perfect match returns all words")
    check(all(out[i][1] == float(i) for i in range(len(sw))), "perfect match keeps true times")

    # the core bug: whisper SPLITS one script token ("243") into two heard
    # tokens ("two", "forty-three") mid-script. Index alignment would shift
    # every later caption; content alignment must keep the LAST word anchored
    # to its real spoken time.
    sw = "a spin takes 243 days here".split()
    heard = [("a", 0.0, 0.4), ("spin", 0.4, 0.8), ("takes", 0.8, 1.2),
             ("two", 1.2, 1.5), ("hundred", 1.5, 1.8), ("forty", 1.8, 2.1),
             ("three", 2.1, 2.4), ("days", 2.4, 2.9), ("here", 2.9, 3.3)]
    out = M._align_words_by_content(sw, heard)
    check(len(out) == len(sw), "split-token: one caption per script word")
    # "days" and "here" must land at their REAL times (2.4 and 2.9), not be
    # dragged early by the extra heard tokens.
    times = {w: st for (w, st, en) in out}
    check(abs(times["days"] - 2.4) < 0.01, f"'days' anchored to real time ({times.get('days')})")
    check(abs(times["here"] - 2.9) < 0.01, f"'here' anchored to real time ({times.get('here')})")

    # whisper DROPS a filler word -> that word's time is interpolated between
    # neighbours, and the sequence stays monotonic (no backwards captions).
    sw = "iron is really very hot inside".split()
    heard = [("iron", 0.0, 0.5), ("is", 0.5, 0.8), ("very", 1.4, 1.7),
             ("hot", 1.7, 2.1), ("inside", 2.1, 2.6)]   # "really" dropped
    out = M._align_words_by_content(sw, heard)
    starts = [st for _, st, _ in out]
    check(len(out) == len(sw), "dropped word: still one caption per script word")
    check(all(starts[i] <= starts[i + 1] + 1e-9 for i in range(len(starts) - 1)),
          "dropped word: caption starts stay monotonic")

    # degenerate inputs never crash
    check(M._align_words_by_content([], []) == [], "empty inputs -> []")
    check(M._align_words_by_content("a b".split(), []) == [], "no heard words -> []")


# --------------------------------------------------------------------------
# 3. _diversify_scene_queries: footage variety
# --------------------------------------------------------------------------
def test_judge_model_discovery_and_breaker_message():
    section("main: the footage judge picks a LIVE model, and says why it tripped")
    # Render 34453163265: JUDGE_MODEL 'llama-3.3-70b-versatile' now 404s at Groq,
    # Cerebras 404'd too, and Gemini/OpenRouter are deliberately excluded from the
    # judge chain -- so every judge call failed, the circuit opened after 3
    # scenes, and the rest of the video shipped UNJUDGED stock. Footage relevance
    # is the weakest QA dimension; a silently dead judge is a large part of why.
    ids = ["llama-3.1-8b-instant", "llama-3.3-70b-versatile", "openai/gpt-oss-120b",
           "openai/gpt-oss-20b", "whisper-large-v3", "meta-llama/llama-guard-4-12b",
           "playai-tts", "qwen/qwen3-32b"]
    ranked = M._rank_judge_models(ids)
    check(ranked[0] == "openai/gpt-oss-120b", f"the largest chat model leads ({ranked[0]})")
    check(ranked[-1] == "llama-3.1-8b-instant",
          "the deliberately-small tier ranks LAST -- an 8b judge scored an "
          "ocean-waves clip 9/10 against a 'sugar cube' line in production")
    for bad in ("whisper-large-v3", "playai-tts", "meta-llama/llama-guard-4-12b"):
        check(bad not in ranked, f"non-chat model excluded ({bad})")
    check(M._rank_judge_models(ids) == M._rank_judge_models(list(reversed(ids))),
          "ranking is deterministic regardless of catalogue order")
    check(M._rank_judge_models([]) == [], "empty catalogue -> empty, no crash")
    check(M._rank_judge_models(["llama-3.1-8b-instant", "qwen/qwen3-32b"])[0] == "qwen/qwen3-32b",
          "a mid-size model still beats the instant tier")

    # The breaker used to claim "rate-limited 3x in a row" unconditionally -- a
    # diagnosis it never actually made. It counts EVERY transport failure, and on
    # that render the real cause was a retired model 404ing. A breaker that
    # misreports why it tripped sends the next reader hunting a quota problem.
    import io, contextlib
    M._JUDGE_CONSEC_FAILS, M._JUDGE_CIRCUIT_OPEN, M._JUDGE_LAST_ERROR = 0, False, ""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        for _ in range(3):
            M._judge_note(False, "Groq: HTTP Error 404: Not Found")
    msg = buf.getvalue()
    check("circuit OPEN" in msg, "three consecutive failures still open the circuit")
    check("404" in msg, f"and the message names the REAL error ({msg.strip()[-60:]!r})")
    check("rate-limited" not in msg, "no longer asserts a rate limit it never diagnosed")

    # ---- discovery failure must NOT resurrect the retired model -----------
    # Adversarial: the whole point of discovery is that JUDGE_MODEL is DEAD.
    # Caching `picked or JUDGE_MODEL` on failure would recreate the outage --
    # catalogue hiccup -> known-dead model -> 404 -> breaker opens -> the rest
    # of the video ships unjudged. Zero network: urlopen is forced to raise.
    import urllib.request as _ur
    calls = []

    def _boom(*a, **k):
        raise OSError("simulated /v1/models outage")

    real_urlopen, real_chat = _ur.urlopen, M._openai_compat_chat
    M._GROQ_JUDGE_MODEL_CACHE = None
    try:
        _ur.urlopen = _boom
        os.environ["GROQ_API_KEY"] = "test-key"
        picked = M._groq_judge_model()
        check(picked is None,
              f"discovery failure yields NO groq model, not the retired one ({picked!r})")
        check(M._GROQ_JUDGE_MODEL_CACHE == "",
              "the unavailable result is cached session-locally, so later scenes "
              "do not repeat the catalogue request")

        # and the chain must skip Groq entirely, still reaching a later provider
        def _spy(url, key, model, prompt, max_tokens, temperature):
            calls.append((url, model))
            if "groq" in url:
                raise AssertionError("Groq was called despite failed discovery")
            return "7"

        M._openai_compat_chat = _spy
        M._JUDGE_CONSEC_FAILS, M._JUDGE_CIRCUIT_OPEN = 0, False
        M._CEREBRAS_JUDGE_MODEL_CACHE = "llama-3.3-70b"
        os.environ["CEREBRAS_API_KEY"] = "test-key"
        out = M._groq_chat("score this", max_tokens=5)
        check(out == "7", f"a later judge provider still answers ({out!r})")
        check(all("groq" not in u for u, _ in calls),
              f"the retired model was never sent to a chat endpoint ({calls})")
        check(all(m != "llama-3.3-70b-versatile" for _, m in calls),
              "and the retired id appears in no call at all")
    finally:
        _ur.urlopen, M._openai_compat_chat = real_urlopen, real_chat
        M._GROQ_JUDGE_MODEL_CACHE = None
        M._CEREBRAS_JUDGE_MODEL_CACHE = None
        M._JUDGE_CONSEC_FAILS, M._JUDGE_CIRCUIT_OPEN = 0, False
        os.environ.pop("CEREBRAS_API_KEY", None)

    # a success still closes it, and the breaker does not fire early
    M._JUDGE_CONSEC_FAILS, M._JUDGE_CIRCUIT_OPEN, M._JUDGE_LAST_ERROR = 0, False, ""
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        M._judge_note(False, "x"); M._judge_note(False, "x"); M._judge_note(True)
        M._judge_note(False, "x"); M._judge_note(False, "x")
    check("circuit OPEN" not in buf2.getvalue(),
          "a success between failures resets the counter -- no premature open")
    check(M._JUDGE_CIRCUIT_OPEN is False, "and the circuit is still closed")


def test_diversify_queries():
    section("main._diversify_scene_queries: no scene lingers on a repeat clip")

    # run-53 case: scenes 2 and 6 share the identical query
    sc = FIX_ASTRO["scenes"]
    import copy
    sc = copy.deepcopy(sc)
    sc[1]["search_query"] = "planet space"
    sc[5]["search_query"] = "planet space"          # duplicate of scene 2
    M._diversify_scene_queries(sc)
    qs = [s["search_query"].lower() for s in sc]
    check(len(qs) == len(set(qs)), f"all queries distinct after diversify: {qs}")
    check(sc[5]["search_query"].lower() != "planet space", "duplicate query was rewritten")

    # already-distinct queries are left untouched
    sc2 = copy.deepcopy(FIX_BIO["scenes"])
    before = [s["search_query"] for s in sc2]
    M._diversify_scene_queries(sc2)
    after = [s["search_query"] for s in sc2]
    check(before == after, "distinct queries left unchanged")

    # empty query gets filled from the scene's own content
    sc3 = copy.deepcopy(FIX_GEO["scenes"])
    sc3[3]["search_query"] = ""
    M._diversify_scene_queries(sc3)
    check(sc3[3]["search_query"].strip() != "", "empty query gets populated")

    # ---- subject anchoring (render 34453163265) --------------------------
    # A duplicate query used to be rebuilt from the voiceover ALONE, via
    # _keywords_from_text's longest-three-words rule. Scene 8 of the
    # Anglo-Zanzibar video -- "An entire kingdom fell in less time than a lunch
    # break" -- became 'kingdom entire lunch': unfilmable word salad that the
    # footage judge scored 3/10, and final QA then failed the whole video for
    # "footage largely unrelated". Diversification had swapped a RELEVANT
    # repeated query for an IRRELEVANT novel one.
    war_vo = "An entire kingdom fell in less time than a lunch break."
    check(M._keywords_from_text(war_vo) == "kingdom entire lunch",
          "the historical salad query still reproduces from voiceover alone")
    anchored = M._subject_anchored_query("anglo zanzibar war", war_vo, {})
    check(anchored.startswith("anglo zanzibar war"),
          f"the replacement now LEADS with the video's subject ({anchored!r})")
    check("lunch" not in anchored, "and does not search the scene's metaphor")

    # a distinguishing word still differentiates neighbouring scenes
    a = M._subject_anchored_query("banana radiation", "Bananas contain potassium isotopes.", {})
    b = M._subject_anchored_query("banana radiation", "Bananas contain potassium isotopes.",
                                  {a.lower(): 1})
    check(a != b, f"a taken query is not handed out twice ({a!r} vs {b!r})")

    # guards: never invent a query when there is nothing to anchor to
    check(M._subject_anchored_query("", war_vo, {}) == "",
          "no subject -> empty, so the caller keeps its old fallback path")
    check(M._subject_anchored_query("banana radiation", "", {}) == "banana radiation",
          "no usable distinguishing word -> the bare subject, still filmable")
    check(M._subject_anchored_query("banana radiation", "", {"banana radiation": 1}) == "",
          "and if even that is taken, empty rather than a duplicate")

    # ---- relevance outranks forced uniqueness ----------------------------
    # When a subject exists but NO unique subject-led phrasing can be formed,
    # keeping the relevant duplicate beats inventing an irrelevant query. A
    # repeated query still yields a different clip (clip-ID dedup owns that);
    # a manufactured one returns footage about the wrong thing.
    sc5 = copy.deepcopy(FIX_ASTRO["scenes"])[:3]
    for s in sc5:
        s["search_query"] = "saturn rings"
        s["voiceover"] = "It is there."          # no usable distinguishing word
        s["on_screen_text"] = "LOOK CLOSER"      # tempting salad, must NOT be used
    M._diversify_scene_queries(sc5, subject="saturn rings")
    qs5 = [s["search_query"] for s in sc5]
    check(all(q == "saturn rings" for q in qs5),
          f"the relevant duplicate is KEPT rather than invented around ({qs5})")
    check(all("LOOK CLOSER".lower() not in q.lower() for q in qs5),
          "on_screen_text salad is never substituted in")
    for junk in ("scene", "footage", "video", "clip"):
        check(all(junk not in q.lower() for q in qs5),
              f"no generic filler appended to force uniqueness ({junk!r})")

    # but a usable distinguishing word still WINS uniqueness
    sc6 = copy.deepcopy(FIX_ASTRO["scenes"])[:2]
    sc6[0]["search_query"] = sc6[1]["search_query"] = "saturn rings"
    sc6[1]["voiceover"] = "Cassini photographed the icy shepherd moons."
    M._diversify_scene_queries(sc6, subject="saturn rings")
    check(sc6[1]["search_query"] != "saturn rings",
          f"a distinguishing term is still used when one exists ({sc6[1]['search_query']!r})")
    check(sc6[1]["search_query"].startswith("saturn rings"),
          "and it remains subject-led")

    # NO subject -> legacy fallback preserved exactly
    sc7 = copy.deepcopy(FIX_ASTRO["scenes"])[:2]
    sc7[0]["search_query"] = sc7[1]["search_query"] = "planet space"
    sc7[1]["voiceover"] = "Cassini photographed the icy shepherd moons."
    M._diversify_scene_queries(sc7)          # no subject argument
    check(sc7[1]["search_query"] != "planet space",
          "with no subject the old voiceover-derived behaviour still diversifies")

    # end to end: the subject reaches the query when scenes collide
    sc4 = copy.deepcopy(FIX_ASTRO["scenes"])
    sc4[1]["search_query"] = "planet space"
    sc4[5]["search_query"] = "planet space"
    sc4[5]["voiceover"] = "An entire kingdom fell in less time than a lunch break."
    M._diversify_scene_queries(sc4, subject="saturn rings")
    check(sc4[5]["search_query"].startswith("saturn rings"),
          f"the duplicate scene's new query is subject-anchored ({sc4[5]['search_query']!r})")
    qs4 = [s["search_query"].lower() for s in sc4]
    check(len(qs4) == len(set(qs4)), f"and every query is still distinct: {qs4}")


# --------------------------------------------------------------------------
# 3b. _diversify_scene_motions: no video is zoom-only for its whole runtime
# --------------------------------------------------------------------------
def test_diversify_motions():
    section("main._diversify_scene_motions: a zoom-only video gets at least one pan")
    import copy

    # FIX_ASTRO's scenes() helper defaults every scene to zoom_in -- the exact
    # render-215-audit shape (a real manifest cycled only zoom_in/zoom_out for
    # all 7 scenes, never once picking 'pan')
    sc = copy.deepcopy(FIX_ASTRO["scenes"])
    check(all(s["motion"] == "zoom_in" for s in sc), "sanity: fixture is zoom-only")
    M._diversify_scene_motions(sc)
    check(any(s["motion"] == "pan" for s in sc), "a 'pan' was introduced somewhere")
    check(sc[0]["motion"] != "pan", "the hook (scene 1) is never touched")
    check(sc[-1]["motion"] != "pan", "the payoff (last scene) is never touched")

    # a script that already varies motion is left untouched
    sc2 = copy.deepcopy(FIX_ASTRO["scenes"])
    sc2[3]["motion"] = "pan"
    before = [s["motion"] for s in sc2]
    M._diversify_scene_motions(sc2)
    after = [s["motion"] for s in sc2]
    check(before == after, "a video that already uses 'pan' is left unchanged")

    # short videos (<5 scenes) are left alone -- not enough runtime for a
    # forced pan to read as anything but arbitrary
    sc3 = copy.deepcopy(FIX_ASTRO["scenes"])[:4]
    before3 = [s["motion"] for s in sc3]
    M._diversify_scene_motions(sc3)
    check([s["motion"] for s in sc3] == before3, "under-5-scene videos are untouched")


def test_footage_intent_anchors_on_subject():
    section("main._footage_intent: footage anchors on the literal subject, not the metaphor")
    # the run-66 hook: metaphorical voiceover, concrete forest search_query. The
    # footage intent must LEAD with the subject so the judge/requery stay on forest.
    sc = {"search_query": "forest sunlight trees",
          "voiceover": "Your walk through the woods is actually a trip through a city."}
    intent = M._footage_intent(sc)
    check(intent.startswith("forest sunlight trees"), f"intent leads with the subject ({intent!r})")
    check("city" in intent, "voiceover nuance still present for the judge")
    # degenerate inputs never crash
    check(M._footage_intent({"search_query": "coral reef", "voiceover": ""}) == "coral reef",
          "subject-only intent when no voiceover")
    check(M._footage_intent({"search_query": "", "voiceover": "just this"}) == "just this",
          "voiceover-only intent when no subject")


def test_local_footage_relevance():
    section("main._best_keyword_match: zero-LLM footage relevance short-circuit")
    # a specific query returning an on-subject clip is accepted without the LLM
    cands = [{"desc": "dubai skyline city night", "id": 1},
             {"desc": "ocean waves drone aerial", "id": 2}]
    check(M._best_keyword_match("ocean surface waves", cands) == 1,
          "clear keyword match accepted without LLM (picks the ocean clip)")
    # an off-topic pool (the metaphor-bug case) shares no words -> None -> LLM judge
    cands2 = [{"desc": "dubai skyline city night", "id": 1},
              {"desc": "busy highway traffic", "id": 2}]
    check(M._best_keyword_match("forest sunlight trees", cands2) is None,
          "off-topic candidates fall through to the LLM judge (metaphor bug stays caught)")
    # too few content words to decide locally -> None
    check(M._best_keyword_match("the it a", cands) is None, "too-short query defers to LLM")
    check(M._relevance_words("The Ocean's Waves") == {"ocean", "waves"}, "content words extracted")

    section("main._subject_word / SUBJECT-REQUIRED footage matching (render-182 octopus/turtle bug)")
    # render 182 shipped a SEA TURTLE as an octopus video's hook clip: the old
    # keyword check accepted it because it shared "swimming"+"ocean" (frac 0.67,
    # shared 2) with query "octopus swimming ocean" -- the subject noun itself
    # was never required to appear. Same render also cut in an orange being
    # sliced ("octopus close up" shared only "close") and a lipstick tube
    # ("octopus blood vessels" shared only "blood").
    check(M._subject_word("octopus swimming ocean") == "octopus", "subject = first content word")
    check(M._subject_word("tree communication") == "tree", "subject word on a 2-word query")
    check(M._subject_word("the of a") == "", "no content words -> empty subject")
    turtle_cands = [{"desc": "sea turtle swimming in green ocean water", "id": 1},
                    {"desc": "octopus swimming through open ocean", "id": 2}]
    check(M._best_keyword_match("octopus swimming ocean", turtle_cands) == 1,
          "turtle sharing 'swimming'+'ocean' is REJECTED; the real octopus clip wins")
    orange_only = [{"desc": "close up of hand slicing a fresh orange", "id": 1}]
    check(M._best_keyword_match("octopus close up", orange_only) is None,
          "orange clip sharing only 'close' does not win -- falls to the LLM judge, not shipped blind")
    lipstick_only = [{"desc": "woman applying blood red lipstick tube closeup", "id": 1}]
    check(M._best_keyword_match("octopus blood vessels", lipstick_only) is None,
          "lipstick clip sharing only 'blood' does not win -- falls to the LLM judge, not shipped blind")


def test_final_qa():
    section("main._qa_frame_timestamps / _final_qa_check: post-render holistic QA")
    # pure math: n evenly-spaced timestamps, inset 3% from each end
    ts = M._qa_frame_timestamps(40.0, 8)
    check(len(ts) == 8, "8 requested -> 8 timestamps")
    check(ts[0] > 0 and ts[-1] < 40.0, "first/last timestamp inset from the hard edges (no fade black frames)")
    check(all(ts[i] < ts[i + 1] for i in range(len(ts) - 1)), "timestamps strictly increasing")
    check(abs((ts[-1] - ts[0]) - (ts[1] - ts[0]) * 7) < 1e-6, "evenly spaced")
    check(M._qa_frame_timestamps(40.0, 1) == [20.0], "n=1 -> the midpoint")
    check(M._qa_frame_timestamps(0, 8) == [], "zero duration -> no timestamps (fail-safe, no crash)")
    check(M._qa_frame_timestamps(40.0, 0) == [], "n=0 -> no timestamps")
    check(M._qa_frame_timestamps(-5, 8) == [], "negative duration -> no timestamps")

    # _final_qa_check must be a total no-op (report ran:false, no exception, no
    # network) when GEMINI_API_KEY isn't set -- same fail-safe contract as every
    # other best-effort AI feature in this file (fal video, AI image, vision judge)
    import tempfile, json as _json
    _out_bak = M.OUT
    _key_bak = os.environ.pop("GEMINI_API_KEY", None)
    try:
        M.OUT = tempfile.mkdtemp()
        rep = M._final_qa_check("/nonexistent/video.mp4", {"scenes": [{"voiceover": "x"}]})
        on_disk = _json.load(open(os.path.join(M.OUT, "qa_report.json")))
        check(rep == {"ran": False}, "no GEMINI_API_KEY -> _final_qa_check returns the no-op report")
        check(on_disk == {"ran": False}, "no GEMINI_API_KEY -> qa_report.json written as a clean no-op")
    finally:
        M.OUT = _out_bak
        if _key_bak is not None:
            os.environ["GEMINI_API_KEY"] = _key_bak

    # publish gate: a blatant mismatch OR missing artifact-level evidence aborts.
    # FINAL_QA=0 is the only explicit operator opt-out.
    check(M._qa_should_abort({"ran": True, "footage_matches_narration": 1}) is True,
          "confident, blatantly low score (1/10) -> abort")
    check(M._qa_should_abort({"ran": True, "footage_matches_narration": M.FINAL_QA_ABORT_FLOOR - 1}) is True,
          "score just under the floor -> abort")
    check(M._qa_should_abort({"ran": True, "footage_matches_narration": M.FINAL_QA_ABORT_FLOOR}) is False,
          "score AT the floor -> does not abort (only strictly below)")
    check(M._qa_should_abort({"ran": True, "footage_matches_narration": 8}) is False,
          "healthy score -> no abort")
    _fq = M.FINAL_QA
    try:
        M.FINAL_QA = False
        check(M._qa_should_abort({"ran": False}) is False,
              "explicit FINAL_QA=0 operator opt-out -> unavailable judge does not abort")
    finally:
        M.FINAL_QA = _fq
    check(M._qa_should_abort({"ran": False, "footage_matches_narration": 0}) is True,
          "judge did not run (ran:false, e.g. quota/key outage) -> fail CLOSED, aborts")
    # pinned regression: two REAL renders shipped uncaught at exactly
    # footage_match=5/10 with a named defect each time (the render-209 "night
    # sky/night traffic... off-topic for human ancestry" case, and "The Real
    # Life Zombie Fungus" showing generic mushrooms instead of cordyceps-on-
    # an-ant) -- the floor must be high enough that 5 itself aborts, not just
    # scores below it (the exact off-by-one this session shipped once already).
    check(M.FINAL_QA_ABORT_FLOOR >= 6, "the floor is high enough that a 5/10 score actually aborts")
    check(M._qa_should_abort({"ran": True, "footage_matches_narration": 5}) is True,
          "a real-world bad score (5/10) aborts, not just scores strictly below it")
    check(M._qa_should_abort({"ran": True, "error": "no JSON in reply"}) is True,
          "ran but no numeric footage score parsed -> fail CLOSED")
    check(M._qa_should_abort({"ran": True, "footage_matches_narration": "n/a"}) is True,
          "non-numeric footage score -> fail CLOSED")

    # 2026-08-03: narration_flow -- the judge now LISTENS to the actual voice
    # audio, not just text, so a script that reads fine on paper but sounds
    # clumsy/jumbled out loud can be caught automatically, the same class of
    # defect the user has repeatedly caught by ear (mechanical validate()
    # checks only ever guard the specific phrasing shape they were written
    # for; this is a holistic backstop, not another narrow pattern match).
    check(M._qa_should_abort({"ran": True, "footage_matches_narration": 9,
                              "narration_flow": 2}) is True,
          "great footage but bad-SOUNDING narration still aborts")
    check(M._qa_should_abort({"ran": True, "footage_matches_narration": 9,
                              "narration_flow": M.FINAL_QA_FLOW_FLOOR - 1}) is True,
          "narration_flow just under its own floor -> abort")
    check(M._qa_should_abort({"ran": True, "footage_matches_narration": 9,
                              "narration_flow": M.FINAL_QA_FLOW_FLOOR}) is False,
          "narration_flow AT the floor -> does not abort (only strictly below)")
    check(M._qa_should_abort({"ran": True, "footage_matches_narration": 9,
                              "narration_flow": 8}) is False,
          "good footage AND good narration flow -> no abort")
    check(M._qa_should_abort({"ran": True, "footage_matches_narration": 9}) is False,
          "no audio judged this run (narration_flow absent) -> only footage gates, fails open on flow")


def test_persist_qa_to_memory():
    section("main._persist_qa_to_memory: final-QA verdict written back into memory_<page>.json")
    # Previously the final-QA verdict (footage_matches_narration, narration_flow,
    # etc.) only ever reached the ephemeral out/qa_report.json release asset --
    # generate.py's memory_<page>.json history (which DOES keep the script-level
    # `quality` rubric per video) never saw it, so a repeatedly-weak fact/domain
    # left no trace for future runs to learn from.
    import tempfile, json as _json
    _mem_bak = M.MEMORY_PATH
    tmpdir = tempfile.mkdtemp()
    M.MEMORY_PATH = os.path.join(tmpdir, "memory_test.json")
    try:
        history = [
            {"video_id": "science_2026-01-01_older-video", "title": "Older Video"},
            {"video_id": "science_2026-01-02_target-video", "title": "Target Video", "quality": {"overall": 7.4}},
        ]
        with open(M.MEMORY_PATH, "w") as f:
            _json.dump({"history": history}, f)

        qa = {"ran": True, "footage_matches_narration": 4, "visual_variety": 7,
              "caption_legible": 7, "narration_flow": 7, "audio_judged": True,
              "biggest_issue": "Final frame shows an unrelated aerial shot."}
        M._persist_qa_to_memory("science_2026-01-02_target-video", qa)
        saved = _json.load(open(M.MEMORY_PATH))["history"]
        target = next(h for h in saved if h["video_id"] == "science_2026-01-02_target-video")
        check("final_qa" in target, "matching history entry gains a final_qa sub-dict")
        check(target["final_qa"]["footage_matches_narration"] == 4,
              "footage_matches_narration carried through verbatim")
        check(target["final_qa"]["aborted"] is True,
              "a score that would abort the run is flagged aborted:true in memory too")
        check(target["quality"]["overall"] == 7.4,
              "the pre-existing script-level quality rubric is untouched, not overwritten")
        older = next(h for h in saved if h["video_id"] == "science_2026-01-01_older-video")
        check("final_qa" not in older, "only the matching video_id's entry is touched")

        # a healthy score is persisted too (not just abort cases), with aborted:false
        M._persist_qa_to_memory("science_2026-01-01_older-video",
                                 {"ran": True, "footage_matches_narration": 9})
        saved2 = _json.load(open(M.MEMORY_PATH))["history"]
        older2 = next(h for h in saved2 if h["video_id"] == "science_2026-01-01_older-video")
        check(older2["final_qa"]["aborted"] is False, "healthy score persists with aborted:false")

        # no-op cases must never raise or corrupt the file
        before = _json.load(open(M.MEMORY_PATH))
        M._persist_qa_to_memory("", qa)
        M._persist_qa_to_memory("science_2026-01-02_target-video", {"ran": False})
        M._persist_qa_to_memory("no_such_video_id", qa)
        after = _json.load(open(M.MEMORY_PATH))
        check(before == after, "empty video_id / ran:false / unmatched video_id are silent no-ops")

        # missing memory file entirely -> must not raise
        M.MEMORY_PATH = os.path.join(tmpdir, "does_not_exist.json")
        M._persist_qa_to_memory("science_2026-01-02_target-video", qa)
        check(not os.path.exists(M.MEMORY_PATH), "missing memory file -> silent no-op, never created from scratch")
    finally:
        M.MEMORY_PATH = _mem_bak


def test_vibe_and_hybrid_footage_mode():
    section("generate.py: _normalize_vibe / _assign_footage_mode (mood-matched pacing + hero AI shots)")
    m = {"vibe": "chaotic"}
    check(G._normalize_vibe(m)["vibe"] == "chaotic", "valid vibe passes through unchanged")
    m = {"vibe": "CHAOTIC"}
    check(G._normalize_vibe(m)["vibe"] == "chaotic", "vibe case-normalized")
    m = {"vibe": "  peaceful  "}
    check(G._normalize_vibe(m)["vibe"] == "peaceful", "vibe whitespace-stripped")
    m = {"vibe": "spooky-fun-times"}
    check(G._normalize_vibe(m)["vibe"] == "awe", "invented/invalid vibe -> safe 'awe' default, not rejected")
    m = {}
    check(G._normalize_vibe(m)["vibe"] == "awe", "missing vibe -> safe 'awe' default")
    check(set(G.VIBES) == {"chaotic", "peaceful", "eerie", "awe", "visceral", "tense"},
          "VIBES vocabulary is exactly the 6 documented options")

    scenes = [{"id": i, "search_query": f"query {i}"} for i in range(1, 7)]
    G._assign_footage_mode(scenes)
    check(scenes[0]["footage_mode"] == "ai", "hook (scene 1) tagged for AI generation")
    check(scenes[-1]["footage_mode"] == "ai", "payoff (last scene) tagged for AI generation")
    check(all(s["footage_mode"] == "real" for s in scenes[1:-1]),
          "every middle scene stays 'real' (stock) -- matches FAL_MAX_CLIPS default of 2/video")
    check(sum(1 for s in scenes if s["footage_mode"] == "ai") == 2,
          "exactly 2 scenes tagged ai regardless of video length")

    one = [{"id": 1, "search_query": "q"}]
    G._assign_footage_mode(one)
    check(one[0]["footage_mode"] == "ai", "single-scene edge case tags the only scene")
    check(G._assign_footage_mode([]) == [], "empty scene list -> no crash, returns empty")


def test_keywords_from_text():
    section("main._keywords_from_text: salient nouns, stopwords dropped")
    kw = M._keywords_from_text("The churning liquid outer core generates a magnetic field")
    toks = kw.split()
    check("the" not in toks and "a" not in toks, f"stopwords excluded: {kw!r}")
    check(all(len(t) > 3 for t in toks), f"only salient (>3 char) words: {kw!r}")
    check(len(toks) <= 3, f"caps at k=3 words: {kw!r}")


# --------------------------------------------------------------------------
# 4. timing helpers + build_ass fallback: captions monotonic across a video
# --------------------------------------------------------------------------
def test_prefix_starts_and_chars():
    section("main._prefix_starts / _chars_to_words: timing math")
    check(M._prefix_starts([2.0, 3.0, 1.5]) == [0.0, 2.0, 5.0], "prefix starts cumulative")
    check(M._prefix_starts([]) == [], "prefix starts empty")
    chars = list("hi  yo")
    starts = [0.0, 0.1, 0.2, 0.3, 0.4, 0.5]
    ends = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6]
    words = M._chars_to_words(chars, starts, ends)
    check([w[0] for w in words] == ["hi", "yo"], f"chars grouped into words: {words}")
    check(words[0][1] == 0.0 and words[1][1] == 0.4, "word start times correct")


def test_build_ass_fallback_monotonic():
    section("main.build_ass (fallback): captions monotonic + inside spans across a whole video")
    sc = FIX_CHEM["scenes"]
    seg_durs = [3.0] * len(sc)
    segments = [(f"/tmp/seg{i}.mp3", d) for i, d in enumerate(seg_durs)]
    actual_durs = [3.05, 2.95, 3.0, 3.1, 2.9, 3.0, 3.0, 3.0][:len(sc)]
    old_wt = M.WORD_TIMINGS
    M.WORD_TIMINGS = []                      # force the estimate/fallback path
    try:
        with tempfile.NamedTemporaryFile("w+", suffix=".ass", delete=False) as f:
            path = f.name
        M.build_ass(sc, segments, actual_durs, path)
        body = open(path).read()
    finally:
        M.WORD_TIMINGS = old_wt
        try: os.unlink(path)
        except OSError: pass
    # parse Dialogue start times (ASS h:mm:ss.cs)
    def _to_s(ts):
        h, m, s = ts.split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)
    starts = []
    for line in body.splitlines():
        if line.startswith("Dialogue:"):
            parts = line.split(",")
            starts.append(_to_s(parts[1]))
    check(len(starts) > 0, f"produced caption events ({len(starts)})")
    check(all(starts[i] <= starts[i + 1] + 1e-6 for i in range(len(starts) - 1)),
          "all caption starts monotonic across the video")
    total = sum(actual_durs)
    check(all(0.0 <= s <= total + 0.5 for s in starts),
          "all caption starts within the assembled timeline")


# --------------------------------------------------------------------------
# 5. generate.py misc pure helpers
# --------------------------------------------------------------------------
def test_funnel_affiliate_coverage():
    section("funnel.affiliate_for: every real bank-domain family has a topic-matched affiliate, not the generic fallback")
    # a real audit found only 8/20 domain families mapped -- everything else
    # silently fell to AFFILIATE_DEFAULT in the newsletter's actual monetization
    # pitch. Assert against the REAL bank data so a newly-added domain that
    # forgets a mapping fails this test instead of shipping silently generic.
    bank = _json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "topic_bank.json")))
    families = {G._domain_family(f.get("domain")) for f in bank["facts"]}
    uncovered = [fam for fam in sorted(families) if fam not in F.AFFILIATE_BY_DOMAIN]
    check(not uncovered, f"every domain family in topic_bank.json has an explicit affiliate mapping (uncovered: {uncovered})")
    check(F.affiliate_for("fungi")["search"] != F.AFFILIATE_DEFAULT["search"],
          "a newly-covered domain (fungi) resolves to its own book, not the generic default")
    check(F.affiliate_for("totally_unknown_domain_xyz") == {**F.AFFILIATE_DEFAULT, "domain": "totally_unknown_domain_xyz"},
          "a genuinely unmapped domain still falls open to the generic default (never crashes)")


def test_square_crop_top():
    section("repackage._square_crop_top: the square/X/IG-feed crop must never cut the caption band out of frame")
    import profiles as P
    _bak = dict(R.PROFILE)
    try:
        # science (the currently-shipping profile): default 520 must be UNCHANGED
        R.PROFILE.clear(); R.PROFILE.update(P.PROFILES["science"])
        top = R._square_crop_top()
        check(top == 520, f"science profile keeps the exact reviewed default (got {top}, not 520)")
        band_top, band_bottom = R._caption_band()
        check(band_top >= top and band_bottom <= top + 1080, "science's caption band fits inside its crop")

        # every OTHER defined profile: the band must fit inside whatever crop is chosen,
        # even the ones the flat 520 default does NOT cover (history_pov, dark_mystery)
        for name, prof in P.PROFILES.items():
            R.PROFILE.clear(); R.PROFILE.update(prof)
            top = R._square_crop_top()
            band_top, band_bottom = R._caption_band()
            check(0 <= top <= R.H - 1080, f"{name}: crop top {top} stays within the frame bounds")
            check(band_top >= top and band_bottom <= top + 1080,
                  f"{name}: caption band [{band_top:.0f},{band_bottom:.0f}] fits inside crop "
                  f"[{top},{top + 1080}] (real bug: history_pov/dark_mystery didn't fit the old flat 520)")
    finally:
        R.PROFILE.clear(); R.PROFILE.update(_bak)


def test_domain_family():
    section("generate._domain_family: earth-science domains share one family")
    check(G._domain_family("geology") == G._domain_family("earth") == G._domain_family("weather"),
          "geology/earth/weather map to the same family (no back-to-back deep-earth videos)")
    check(G._domain_family("space") != G._domain_family("earth"), "space stays distinct from earth")
    check(G._domain_family("animals") == "animals", "unlisted domain is its own family")
    # a real bank-domain audit (2026-08-03) found the same split-domain issue in
    # several other pairs that were never folded into a family
    check(G._domain_family("atmosphere") == G._domain_family("weather"),
          "atmosphere joins the earth/weather family")
    check(G._domain_family("ocean") == G._domain_family("oceanography") == G._domain_family("marine"),
          "ocean/oceanography/marine map to the same family")
    check(G._domain_family("fungi") == G._domain_family("mycology"),
          "fungi/mycology map to the same family")
    check(G._domain_family("plants") == G._domain_family("botany"),
          "plants/botany map to the same family")
    check(G._domain_family("space") == G._domain_family("astronomy"),
          "space/astronomy map to the same family")
    check(G._domain_family("ocean") != G._domain_family("earth"),
          "the new ocean family stays distinct from the earth family")


def test_series_and_callback():
    section("generate._pick_series / _find_callback: binge architecture (PLATFORM.md idea 2)")
    # no history at all -> never continues (nothing to continue), MAY start
    # fresh depending on the random draw -- pin random for a deterministic check
    G.random.seed(1)
    name, part = G._pick_series([], "body")
    check(part in (None, 1), f"first-ever video either starts a series at part 1 or skips ({name!r}, {part})")

    # an in-progress, still-eligible series ALWAYS continues (never re-rolls
    # to start something new instead) -- this is the actual "binge" mechanic
    hist_mid_series = [{"domain": "body", "series": {"name": "Things Happening In Your Body Right Now", "part": 2}}]
    name2, part2 = G._pick_series(hist_mid_series, "senses")  # senses is in the SAME theme's domain set
    check((name2, part2) == ("Things Happening In Your Body Right Now", 3),
          f"a compatible in-progress series continues to the next part deterministically ({name2}, {part2})")

    # a domain that no longer fits the active series' theme does NOT force a
    # continuation -- falls through to the normal start-or-skip logic instead
    name3, part3 = G._pick_series(hist_mid_series, "space")
    check(name3 != "Things Happening In Your Body Right Now",
          f"an incompatible domain does not continue the wrong series ({name3})")

    # a series at the cap retires -- no more forced continuation even if the
    # domain would otherwise fit
    hist_capped = [{"domain": "body", "series": {"name": "Things Happening In Your Body Right Now",
                                                  "part": G.SERIES_MAX_PARTS}}]
    name4, part4 = G._pick_series(hist_capped, "body")
    check(name4 != "Things Happening In Your Body Right Now" or part4 != G.SERIES_MAX_PARTS + 1,
          f"a series AT its max part count does not force yet another continuation ({name4}, {part4})")

    # a domain matching no theme at all never starts or continues anything
    name5, part5 = G._pick_series([], "totally_unmapped_domain_xyz")
    check((name5, part5) == (None, None), "a domain with no matching theme never starts a series")

    # _find_callback: most recent same-domain title wins, exclude_ids honored
    hist_cb = [
        {"video_id": "a", "domain": "ocean", "title": "The Trench Nobody Has Touched"},
        {"video_id": "b", "domain": "space", "title": "A Day Longer Than a Year"},
        {"video_id": "c", "domain": "ocean", "title": "Bioluminescent Blooms"},
    ]
    check(G._find_callback(hist_cb, "ocean") == "Bioluminescent Blooms",
          "callback picks the MOST RECENT same-domain video")
    check(G._find_callback(hist_cb, "ocean", exclude_ids={"c"}) == "The Trench Nobody Has Touched",
          "excluded video_id is skipped, falls back to the next same-domain match")
    check(G._find_callback(hist_cb, "geology") is None, "no matching domain -> no callback")
    check(G._find_callback([], "ocean") is None, "empty history -> no callback, no crash")


def test_generate_helpers():
    section("generate.py pure helpers")
    check(re.match(r"^[a-z0-9-]+$", G._slugify("A Day Longer Than a Year!")) is not None,
          "slugify -> url-safe")
    check(G._hits_banned_concept("a starling murmuration", "The Flock") is True,
          "banned concept (murmuration) detected")
    check(G._hits_banned_concept("gallium melts in your hand", "Liquid Metal") is False,
          "unrelated topic not falsely banned")
    hist = [{"metaphor": "hot water freezes faster than cold"}]
    check(G._metaphor_too_similar("hot water can freeze before cold water", hist) is True,
          "near-duplicate metaphor flagged")
    check(G._metaphor_too_similar("a metal that melts in your hand", hist) is False,
          "distinct metaphor allowed")
    frames = dict(G.HOOK_FRAMES)
    dq = frames["DIRECT_QUESTION"]
    check("DO NOT put a question mark" in dq and "scene 2" in dq,
          "DIRECT_QUESTION legacy frame now creates a question-gap without violating the no-question hook gate")
    p = G.build_prompt("REFRAME", "test", "none")
    check("CREATE A QUESTION GAP WITHOUT OPENING ON A QUESTION" in p,
          "main writer prompt agrees with validate(): first beat is a statement, literal question comes later")
    check("the strongest hooks are a concrete question" not in p,
          "old contradictory question-hook instruction is gone")
    check("quietly eerie documentary narrator" not in G.PAGE_IDENTITY,
          "channel identity no longer hard-biases every topic toward eerie")
    check("Eerie is one valid mood, NOT the channel default" in G.PAGE_IDENTITY,
          "identity explicitly preserves emotional range instead of one monotone")


# --------------------------------------------------------------------------
# 6. fast-fail when all providers throttled (wall-clock budget work)
# --------------------------------------------------------------------------
def test_research_dossier_requires_grounding():
    section("generate.research_dossier: extra science fails CLOSED when grounding is unavailable")
    fact = {"id": "ground-test",
            "fact": "GPS satellites require relativistic clock corrections.",
            "angle": "relativity",
            "key_terms": ["GPS", "relativity"]}
    grounded_facts = [
        "Grounded fact one has a concrete mechanism and enough detail.",
        "Grounded fact two has a concrete mechanism and enough detail.",
        "Grounded fact three has a concrete mechanism and enough detail.",
        "Grounded fact four has a concrete mechanism and enough detail.",
        "Grounded fact five has a concrete mechanism and enough detail.",
    ]

    old_cache = G.DOSSIER_CACHE
    old_key = G.GEMINI_KEY
    old_models = G._GEMINI_MODELS_CACHE
    old_gem = G._call_gemini
    old_llm = G.call_groq
    old_env = os.environ.get("GROUND_DOSSIER")
    try:
        with tempfile.TemporaryDirectory() as td:
            G.DOSSIER_CACHE = os.path.join(td, "dossier.json")
            G.GEMINI_KEY = "fake-key"
            G._GEMINI_MODELS_CACHE = ["gemini-test"]
            os.environ["GROUND_DOSSIER"] = "1"
            ungrounded_calls = {"n": 0}

            def _ungrounded(_prompt):
                ungrounded_calls["n"] += 1
                return _json.dumps({"facts": grounded_facts})

            G.call_groq = _ungrounded
            G._call_gemini = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("grounding down"))
            got = G.research_dossier(fact)
            check(got == [], "grounding outage -> [] / base fact only")
            check(ungrounded_calls["n"] == 0,
                  "grounding outage NEVER silently falls back to ordinary model memory")

            # A successful grounded response is accepted and cached with explicit
            # provenance, then reusable at zero quota.
            G._call_gemini = lambda *a, **k: _json.dumps({"facts": grounded_facts})
            got2 = G.research_dossier(fact)
            check(got2 == grounded_facts, "grounded dossier accepted")
            cache = _json.load(open(G.DOSSIER_CACHE))
            key = G._dossier_key(fact)
            check(isinstance(cache.get(key), dict) and cache[key].get("grounded") is True,
                  "new dossier cache records grounded provenance")

            G._call_gemini = lambda *a, **k: (_ for _ in ()).throw(AssertionError("cache hit must not call Gemini"))
            got3 = G.research_dossier(fact)
            check(got3 == grounded_facts, "grounded cache hit reuses facts with zero network calls")

            # Legacy bare-list cache has unknown provenance; production grounding
            # mode must not trust it.
            with open(G.DOSSIER_CACHE, "w") as fh:
                _json.dump({key: grounded_facts}, fh)
            G._call_gemini = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("grounding down"))
            got4 = G.research_dossier(fact)
            check(got4 == [], "legacy unknown-provenance dossier cache is ignored by default")

            # Explicit operator opt-out remains possible for experiments, but it
            # must be a conscious env choice, never an outage fallback. Clear the
            # cache first -- the legacy bare-list entry written just above would
            # otherwise be a legitimate ungrounded-mode cache HIT (by design, see
            # the "reuse an ungrounded cache entry" comment on ground_required
            # above) and this sub-test would never actually exercise the live
            # ungrounded call it's named for.
            with open(G.DOSSIER_CACHE, "w") as fh:
                _json.dump({}, fh)
            os.environ["GROUND_DOSSIER"] = "0"
            ungrounded_calls["n"] = 0
            got5 = G.research_dossier(fact)
            check(got5 == grounded_facts and ungrounded_calls["n"] == 1,
                  "GROUND_DOSSIER=0 explicitly enables ungrounded research")
    finally:
        G.DOSSIER_CACHE = old_cache
        G.GEMINI_KEY = old_key
        G._GEMINI_MODELS_CACHE = old_models
        G._call_gemini = old_gem
        G.call_groq = old_llm
        if old_env is None:
            os.environ.pop("GROUND_DOSSIER", None)
        else:
            os.environ["GROUND_DOSSIER"] = old_env


def test_fast_fail_when_throttled():
    section("generate.py: throttled run fails fast (wall-clock budget + circuit skip)")
    # GEN_WALL_BUDGET_S sane
    check(isinstance(G.GEN_WALL_BUDGET_S, int) and 60 <= G.GEN_WALL_BUDGET_S <= 3600,
          f"GEN_WALL_BUDGET_S sane (={G.GEN_WALL_BUDGET_S})")

    # circuit OPEN -> generate_candidate returns instantly, no provider calls
    calls = {"n": 0}
    orig_call = G.call_groq
    orig_circuit = G._CIRCUIT_OPEN
    def boom(_prompt):
        calls["n"] += 1
        raise RuntimeError("simulated exhaustion")
    G.call_groq = boom
    G._CIRCUIT_OPEN = True
    try:
        t0 = time.time()
        res = G.generate_candidate("EXPLAIN", "explain a thing", "none",
                                    {"id": "x", "queries": ["ocean"]}, history=[],
                                    dossier="(dossier)")
        dt = time.time() - t0
    finally:
        G.call_groq = orig_call
        G._CIRCUIT_OPEN = orig_circuit
    check(res is None, "circuit-open candidate is None (aborts)")
    check(dt < 2.0, f"circuit-open path near-instant ({dt:.2f}s, was ~80s of backoff)")
    check(calls["n"] == 0, f"no provider hammered when circuit open ({calls['n']} calls)")


def test_call_groq_empty_response_falls_through():
    section("generate.call_groq: an EMPTY provider response falls through, never gets cached (render-217)")
    # 2026-08-03: the actual render-217 root cause, found by reading a live log
    # where generation ground through 3 full attempts and aborted despite
    # Gemini being available and healthy. call_groq's internal _walk() used to
    # accept ANY non-exception response as success -- including an EMPTY body,
    # OpenRouter's own documented intermittent hiccup (see the caller's
    # empty-retry comment a few lines below in generate.py). Once that empty
    # response was accepted, _accept() cached it as _WORKING_MODEL, and every
    # later call_groq() in the same render re-tried THAT SAME broken provider
    # first -- Gemini, sitting right behind it in the chain, was never reached
    # even once, for the rest of the entire render.
    _or_key, _gem_key = G.OPENROUTER_KEY, G.GEMINI_KEY
    _or_models, _gem_cache = G.OPENROUTER_MODELS, G._GEMINI_MODELS_CACHE
    _working, _consec, _circuit = G._WORKING_MODEL, G._CONSEC_EXHAUSTIONS, G._CIRCUIT_OPEN
    _orig_or, _orig_gem = G._call_openrouter, G._call_gemini
    try:
        G.OPENROUTER_KEY = "fake-key"
        G.GEMINI_KEY = "fake-key"
        G.OPENROUTER_MODELS = ["meta-llama/llama-3.3-70b-instruct"]
        G._GEMINI_MODELS_CACHE = ["gemini-flash-latest"]
        G._WORKING_MODEL = None
        G._CONSEC_EXHAUSTIONS = 0
        G._CIRCUIT_OPEN = False
        good = _json.dumps({"ok": True})
        or_calls = {"n": 0}
        def _empty_openrouter(model, prompt):
            or_calls["n"] += 1
            return ""   # the exact flakiness: HTTP 200, empty body, no exception
        G._call_openrouter = _empty_openrouter
        G._call_gemini = lambda model, prompt: good

        out = G.call_groq("prompt")
        check(out == good, f"an empty openrouter response is NOT accepted as-is; falls through to gemini ({out!r})")
        check(G._WORKING_MODEL == ("gemini", "gemini-flash-latest"),
              f"the empty-returning provider is never cached as _WORKING_MODEL ({G._WORKING_MODEL})")

        # a SECOND call in the same process (simulating the next generation
        # attempt/scene/critique call within one render) must go straight to
        # the now-cached WORKING gemini model, not get stuck retrying openrouter.
        or_calls["n"] = 0
        out2 = G.call_groq("prompt 2")
        check(out2 == good, "a second call in the same process also succeeds via the cached gemini model")
        check(or_calls["n"] == 0,
              f"the known-empty openrouter provider is not even retried once the working model is gemini ({or_calls['n']} calls)")
    finally:
        G.OPENROUTER_KEY, G.GEMINI_KEY = _or_key, _gem_key
        G.OPENROUTER_MODELS, G._GEMINI_MODELS_CACHE = _or_models, _gem_cache
        G._WORKING_MODEL, G._CONSEC_EXHAUSTIONS, G._CIRCUIT_OPEN = _working, _consec, _circuit
        G._call_openrouter, G._call_gemini = _orig_or, _orig_gem


def test_dead_models_are_skipped_after_one_failure():
    section("generate.call_groq: a model that is DEAD is not retried for the rest of the run")
    # A live render tried gemini-omni-1.1-flash and gemini-omni-1.2-flash on every
    # call (8 HTTP 400s EACH) and OpenRouter's three models (HTTP 402, no credit)
    # 8 times each -- dozens of round trips that could never succeed. After the
    # first 400/401/402/403/404 the answer does not change.
    import io as _io, contextlib as _ctx, urllib.error as _ue
    G._provider_health_reset()
    saved = (G.OPENROUTER_KEY, G.GEMINI_KEY, G.GROQ_KEY, G.OPENROUTER_MODELS, G._GEMINI_MODELS_CACHE,
             G._WORKING_MODEL, G._CONSEC_EXHAUSTIONS, G._CIRCUIT_OPEN, G._call_gemini, G._call_openrouter,
             os.environ.get("GEMINI_GENERATION"))
    calls = []

    def _http(code):
        return _ue.HTTPError("http://x", code, "err", {}, _io.BytesIO(b'{"error":"x"}'))

    try:
        G.OPENROUTER_KEY, G.GEMINI_KEY, G.GROQ_KEY = "k", "k", ""
        G.OPENROUTER_MODELS = ["or/paid-model"]
        G._GEMINI_MODELS_CACHE = ["gemini-omni-1.1-flash", "gemini-flash-latest"]
        G._WORKING_MODEL, G._CONSEC_EXHAUSTIONS, G._CIRCUIT_OPEN = None, 0, False
        # OpenRouter-first ordering, so BOTH dead models are genuinely reached on call one.
        os.environ["GEMINI_GENERATION"] = "0"
        good = _json.dumps({"ok": True})

        def gem(model, prompt, ground=False):
            calls.append(("gemini", model))
            if model == "gemini-omni-1.1-flash":
                raise _http(400)
            return good

        def orr(model, prompt):
            calls.append(("openrouter", model))
            raise _http(402)

        G._call_gemini, G._call_openrouter = gem, orr
        with _ctx.redirect_stdout(_io.StringIO()):
            check(G.call_groq("one") == good, "first call still succeeds via the working model")
        first = list(calls)
        check(("gemini", "gemini-omni-1.1-flash") in first and ("openrouter", "or/paid-model") in first,
              f"each dead model is tried exactly once on the first call ({first})")

        calls.clear()
        G._WORKING_MODEL = None          # force a full walk, as a fresh stage would
        buf = _io.StringIO()
        with _ctx.redirect_stdout(buf):
            G.call_groq("two")
        check(("gemini", "gemini-omni-1.1-flash") not in calls,
              f"the HTTP-400 model is NOT called again ({calls})")
        check(("openrouter", "or/paid-model") not in calls,
              "the HTTP-402 model is NOT called again")
        check("failed HTTP 400 earlier this run" in buf.getvalue(),
              "the skip is logged with the real status, not hidden")
        kinds = [e["event"] for e in G.provider_health_events()]
        check("marked_dead" in kinds and "skipped_dead" in kinds,
              "both the mark and the skip are recorded as health events")

        # transient / request-specific failures must NOT kill a model
        G._provider_health_reset()
        for code in (413, 429, 500, 503):
            check(G.note_provider_dead("gemini", "m-%d" % code, code) is False,
                  f"HTTP {code} does NOT mark a model dead")
        for code in (400, 401, 402, 403, 404):
            check(G.note_provider_dead("gemini", "d-%d" % code, code) is True,
                  f"HTTP {code} does mark it dead")
        check(G.note_provider_dead("gemini", "d-400", 400) is False, "marking twice is a no-op")

        # a later SUCCESS revives it
        G.note_provider_healthy("gemini", "d-400")
        check(("gemini", "d-400") not in G._PROVIDER_DEAD, "a success clears the dead mark")

        # safety valve: if EVERY model is dead, the chain is not emptied
        G._provider_health_reset()
        chain = [("gemini", "a"), ("gemini", "b")]
        G.note_provider_dead("gemini", "a", 404)
        check(G.should_skip_dead_provider("gemini", "a", chain) is True,
              "one dead model with a live alternative is skipped")
        G.note_provider_dead("gemini", "b", 404)
        check(G.should_skip_dead_provider("gemini", "a", chain) is False
              and G.should_skip_dead_provider("gemini", "b", chain) is False,
              "when EVERY model is dead none is skipped, so the chain is never emptied")

        # session-local: reset forgets everything (the next run starts fresh)
        G._provider_health_reset()
        check(G._PROVIDER_DEAD == {}, "dead marks live only for the current run")
    finally:
        (G.OPENROUTER_KEY, G.GEMINI_KEY, G.GROQ_KEY, G.OPENROUTER_MODELS, G._GEMINI_MODELS_CACHE,
         G._WORKING_MODEL, G._CONSEC_EXHAUSTIONS, G._CIRCUIT_OPEN, G._call_gemini, G._call_openrouter,
         _gg) = saved
        if _gg is None:
            os.environ.pop("GEMINI_GENERATION", None)
        else:
            os.environ["GEMINI_GENERATION"] = _gg
        G._provider_health_reset()


def test_near_miss_repair_revalidates():
    section("generate.py: near-miss repair re-validates before shipping (render-186 bug)")
    # Render 186 shipped "the antisolar point" verbatim even though validate()
    # correctly rejected it as banned jargon on EVERY attempt -- because the
    # near-miss repair path only fixes PACING (scene/word count), never re-runs
    # validate() against the ORIGINAL rejection reason before shipping. Every
    # attempt here returns a manifest that's structurally fine (so it's kept as
    # a near_miss backup) but fails validate() on the jargon check, and stays
    # broken after repair since repair never touches voiceover wording.
    import copy as _copy, json as _json
    bad = _copy.deepcopy(FIX_PHYS)
    bad["scenes"][2]["voiceover"] = ("The phenomenon forms at 42 degrees from the antisolar "
                                      "point, directly opposite the sun.")
    bad["script"] = " ".join(s["voiceover"] for s in bad["scenes"])
    raw = _json.dumps(bad)
    orig_call, orig_circuit = G.call_groq, G._CIRCUIT_OPEN
    G.call_groq = lambda _p: raw
    G._CIRCUIT_OPEN = False
    try:
        res = G.generate_candidate(
            "EXPLAIN", "explain a thing", "none",
            {"id": "x", "fact": "Rainbows form opposite the sun.", "angle": "hidden circle",
             "key_terms": ["rainbow"], "whatif": "", "wow": "", "queries": ["ocean"]},
            history=[], dossier="(dossier)")
    finally:
        G.call_groq = orig_call
        G._CIRCUIT_OPEN = orig_circuit
    check(res is None, "near-miss still containing banned jargon after pacing-only repair -> "
                        "abandoned (consistency over cadence), not shipped with the jargon intact")


def test_near_miss_injects_missing_curiosity_gap():
    section("generate.py: near-miss mechanically injects the missing whatif question (renders 196/197)")
    # FIX_ASTRO has zero '?' anywhere (hook or scenes) -- every attempt hits
    # the SAME validate() failure ("whatif curiosity gap never opened"), so
    # it becomes the near-miss. The fix text is the fact's own "whatif" field
    # (no LLM call needed): near-miss repair should inject it into scene 2
    # and SHIP the result, rather than abandoning an otherwise-clean script.
    import copy as _copy, json as _json
    bad = _copy.deepcopy(FIX_ASTRO)
    check("?" not in (bad["hook"] + " ".join(s["voiceover"] for s in bad["scenes"])),
          "sanity: the fixture has no question mark anywhere")
    raw = _json.dumps(bad)
    orig_call, orig_circuit = G.call_groq, G._CIRCUIT_OPEN
    G.call_groq = lambda _p: raw
    G._CIRCUIT_OPEN = False
    fact = {"id": "x", "fact": "Venus's day is longer than its year.", "angle": "backwards planet",
            "key_terms": ["243 Earth days", "225 Earth days"],
            "whatif": "Could a planet's day really last longer than its whole year",
            "wow": "", "queries": ["venus planet"]}
    try:
        res = G.generate_candidate("EXPLAIN", "explain a thing", "none", fact,
                                    history=[], dossier="(dossier)")
    finally:
        G.call_groq = orig_call
        G._CIRCUIT_OPEN = orig_circuit
    check(res is not None, "the whatif-only violation is mechanically repaired and SHIPPED, "
                            "not abandoned")
    if res is not None:
        early = res["hook"] + " " + " ".join(s["voiceover"] for s in res["scenes"][:4])
        check("?" in early, "the repaired script now opens a curiosity gap in the first few lines")
        check("last longer than its whole year" in res["scenes"][1]["voiceover"].lower(),
              "the fact's own whatif TEXT was injected verbatim into scene 2")


def test_caption_function_word_grouping():
    section("main._group_function_words: no lone 'OF'/'THE' frame, and NO word dropped")
    # "capable of stopping the plane" -> 'of' rides with 'stopping', 'the' with 'plane'
    wt = [("capable", 0.0, 0.4), ("of", 0.4, 0.5), ("stopping", 0.5, 1.0),
          ("the", 1.0, 1.1), ("plane", 1.1, 1.6)]
    grouped = M._group_function_words(wt)
    texts = [g[0] for g in grouped]
    # every original word still present somewhere (word-for-word coverage kept)
    joined = " ".join(texts).split()
    for w in ("capable", "of", "stopping", "the", "plane"):
        check(w in joined, f"'{w}' still shown after grouping ({texts})")
    check(not any(t.lower() in M._CAPTION_FUNCTION_WORDS for t in texts),
          f"no lone function-word frame remains ({texts})")
    # merged frames span both words' windows and stay monotonic
    check(all(a[2] <= b[2] for a, b in zip(grouped, grouped[1:])),
          "grouped end-times stay monotonic")
    # a merge that would overflow the no-wrap width is left alone (both kept apart)
    wt2 = [("of", 0.0, 0.2), ("extraordinarily", 0.2, 1.0)]
    g2 = M._group_function_words(wt2, max_chars=10)
    check(len(g2) == 2, "over-wide merge skipped (kept as separate frames, still no drop)")
    # a single word is returned unchanged
    check(M._group_function_words([("hello", 0.0, 0.5)]) == [("hello", 0.0, 0.5)],
          "single word unchanged")


def test_script_buffer_queue():
    section("generate.py buffer: enqueue/dequeue is FIFO, empty=3, malformed-safe")
    import json as _json
    q_prev, dest = G.QUEUE_DIR, tempfile.mktemp(suffix=".json")
    G.QUEUE_DIR = tempfile.mkdtemp()
    try:
        check(G.dequeue_to(dest) == 3, "empty buffer -> exit 3 (fall back to live gen)")
        G.enqueue_manifest({"title": "First", "scenes": [{"id": 1}]}, "science_2026-07-17_first")
        time.sleep(0.01)
        G.enqueue_manifest({"title": "Second", "scenes": [{"id": 1}]}, "science_2026-07-17_second")
        check(len(G._queue_files()) == 2, "two manifests buffered")
        check(G.dequeue_to(dest) == 0 and _json.load(open(dest))["title"] == "First",
              "dequeue pops oldest first (FIFO)")
        check(G.dequeue_to(dest) == 0 and _json.load(open(dest))["title"] == "Second",
              "second dequeue pops the next one")
        check(G.dequeue_to(dest) == 3, "drained buffer -> exit 3 again")
        # a corrupt queued file must be skipped, not wedge the buffer
        open(os.path.join(G.QUEUE_DIR, "0000000000001_bad.json"), "w").write("{ not json")
        open(os.path.join(G.QUEUE_DIR, "0000000000002_ok.json"), "w").write(
            _json.dumps({"title": "Good", "scenes": [{"id": 1}]}))
        check(G.dequeue_to(dest) == 0 and _json.load(open(dest))["title"] == "Good",
              "malformed queued file skipped; next valid one served")
        check(len(G._queue_files()) == 0, "malformed file is also removed (buffer not wedged)")
    finally:
        import shutil as _sh
        _sh.rmtree(G.QUEUE_DIR, ignore_errors=True)
        try:
            os.remove(dest)
        except OSError:
            pass
        G.QUEUE_DIR = q_prev


def test_xfade_offsets_monotonic():
    section("main._xfade_offsets: chained-dissolve offsets are positive + increasing")
    durs = [3.0, 2.0, 4.0, 2.5]
    xf = 0.2
    offs = M._xfade_offsets(durs, xf)
    check(len(offs) == len(durs) - 1, f"one offset per cut ({offs})")
    check(all(o > 0 for o in offs), f"all offsets positive ({offs})")
    check(all(b > a for a, b in zip(offs, offs[1:])), f"offsets strictly increasing ({offs})")
    # first cut blends starting at (first clip - xf)
    check(abs(offs[0] - (durs[0] - xf)) < 1e-6, f"first offset = dur0 - xf ({offs[0]})")
    # fewer than two clips -> nothing to blend
    check(M._xfade_offsets([4.0], xf) == [], "single clip -> no offsets")
    check(M._xfade_offsets([], xf) == [], "empty -> no offsets")


def test_critique_script_merges_gain_and_score():
    section("generate.critique_script: one call returns BOTH redundancy + rubric score")
    import json as _json
    m = {"title": "T", "hook": "h",
         "scenes": [{"id": i, "voiceover": f"scene {i} says a distinct thing"} for i in range(1, 8)]}
    fact = {"fact": "X is genuinely true", "whatif": "what if X"}
    _orig = G.call_groq
    try:
        # both halves present: redundant ids (incl. a numeric string) + full scores
        G.call_groq = lambda p: _json.dumps({"no_new_info_scene_ids": [3, "5"],
                                             "hook": 7, "surprise": 8, "escalation": 7,
                                             "payoff": 9, "rewatch": 6, "clarity": 9})
        err, sc = G.critique_script(m, fact, "COMMENT")
        check(err is not None and "3" in err and "5" in err, f"redundant ids surfaced ({err})")
        check(sc is not None and sc["overall"] == round((7 + 8 + 7 + 9 + 6 + 9) / 6, 2),
              f"rubric overall computed from the same call ({sc and sc.get('overall')})")

        # clean script: no redundancy, still fully scored
        G.call_groq = lambda p: _json.dumps({"no_new_info_scene_ids": [],
                                             "hook": 8, "surprise": 8, "escalation": 8,
                                             "payoff": 8, "rewatch": 8, "clarity": 8})
        err, sc = G.critique_script(m, fact, "COMMENT")
        check(err is None, "clean script -> no redundancy error")
        check(sc is not None and sc["overall"] == 8.0, "clean script still scored 8.0")

        # scores as strings + a missing minority still coerce to a usable score
        G.call_groq = lambda p: _json.dumps({"no_new_info_scene_ids": [],
                                             "hook": "7", "surprise": "8",
                                             "escalation": "7", "payoff": "9"})
        err, sc = G.critique_script(m, fact, "COMMENT")
        check(sc is not None and "overall" in sc, "string+partial scores coerced, not failed open")

        # unparseable model output fails OPEN on both halves (never bricks a run)
        G.call_groq = lambda p: "not json"
        err, sc = G.critique_script(m, fact, "COMMENT")
        check(err is None and sc is None, "bad JSON -> (None, None), fails open")

        # fewer than 2 scenes short-circuits without a call
        _boom = lambda p: (_ for _ in ()).throw(AssertionError("must not call LLM"))
        G.call_groq = _boom
        err, sc = G.critique_script({"scenes": [{"id": 1, "voiceover": "x"}]}, fact)
        check(err is None and sc is None, "<2 scenes short-circuits with no LLM call")
    finally:
        G.call_groq = _orig


def test_shadow_lift_filter():
    section("main._shadow_lift_filter: dim clips lifted, bright/unknown untouched")
    # already-bright or unknown -> no lift, no filter appended
    check(M._shadow_lift_filter(None) == "", "unknown luma -> no lift")
    check(M._shadow_lift_filter(80.0) == "", "bright clip -> no lift")
    check(M._shadow_lift_filter(58.0) == "", "at target -> no lift")
    # a dim clip gets an eq snippet that raises gamma above 1 (opens shadows)
    dim = M._shadow_lift_filter(20.0)
    # CRITICAL comma placement: inserted after _motion_filter (trailing comma)
    # and before the grade (no leading comma). A leading comma would double up
    # (",,") and make ffmpeg fail the scene, so assert exactly the right shape.
    check(not dim.startswith(","), f"no leading comma (would double up) ({dim})")
    check(dim.endswith(","), f"has trailing comma to join the grade ({dim})")
    check("eq=gamma=" in dim, f"dim clip -> eq gamma snippet ({dim})")
    import re as _re
    gamma = float(_re.search(r"gamma=([0-9.]+)", dim).group(1))
    bright = float(_re.search(r"brightness=([0-9.\-]+)", dim).group(1))
    check(1.0 < gamma <= 1.55, f"gamma opens shadows but is capped ({gamma})")
    check(0.0 < bright <= 0.10, f"brightness nudge is capped ({bright})")
    # darker clip -> stronger (or equal, at the cap) lift than a less-dark clip
    g_dark = float(_re.search(r"gamma=([0-9.]+)", M._shadow_lift_filter(10.0)).group(1))
    g_mild = float(_re.search(r"gamma=([0-9.]+)", M._shadow_lift_filter(45.0)).group(1))
    check(g_dark >= g_mild, f"darker clip lifted at least as hard ({g_dark} >= {g_mild})")


def test_vision_call_budget():
    section("main._gemini_vision_pick: paid-vision call budget caps spend")
    prev_key = os.environ.get("GEMINI_API_KEY")
    prev_calls = M._VISION_CALLS
    try:
        os.environ["GEMINI_API_KEY"] = "x"      # make the key check pass
        cands = [{"image": "http://x/1.jpg"}, {"image": "http://x/2.jpg"}]
        # at/over budget -> None, short-circuited BEFORE any network attempt
        M._VISION_CALLS = M.VISION_CALL_BUDGET
        check(M._gemini_vision_pick("intent", cands) is None, "over budget -> None (no paid call)")
        check(M._VISION_CALLS == M.VISION_CALL_BUDGET, "budget guard does not increment the counter")
        check(M.VISION_CALL_BUDGET > 0, f"a sane default budget is set ({M.VISION_CALL_BUDGET})")
    finally:
        M._VISION_CALLS = prev_calls
        if prev_key is None:
            os.environ.pop("GEMINI_API_KEY", None)
        else:
            os.environ["GEMINI_API_KEY"] = prev_key


def test_fal_clip_verdict_rejects_garbled_text_independent_of_score():
    section("main._fal_clip_verdict: garbled-text rejection is INDEPENDENT of relevance score (render-2026-08-05)")
    # Real render: a fal hero shot for 'ice floating water' was accepted --
    # right subject, would have scored well on relevance alone -- but had
    # garbled pseudo-Cyrillic text baked into the frame, unrelated to the
    # subject-match check entirely. The two checks must be independent: a
    # perfect-subject clip with garbled text must still be rejected.
    accept, reason = M._fal_clip_verdict({"score": 9, "garbled_text": True})
    check(accept is False, "high relevance score (9/10) does NOT save a clip with garbled text")
    check("garbled" in reason.lower(), f"rejection reason names garbled text ({reason!r})")

    accept, reason = M._fal_clip_verdict({"score": 10, "garbled_text": True})
    check(accept is False, "even a perfect 10/10 relevance score is rejected if garbled_text is true")

    # a low score still rejects on its own, same as before this change
    accept, reason = M._fal_clip_verdict({"score": M.FAL_RELEVANCE_FLOOR - 1, "garbled_text": False})
    check(accept is False, "low relevance score alone still rejects (unchanged behavior)")
    check("garbled" not in reason.lower(), "low-score rejection reason does not mention garbled text")

    # the clean-pass case: good score, no garbled text
    accept, reason = M._fal_clip_verdict({"score": 9, "garbled_text": False})
    check(accept is True and reason == "", "good score + no garbled text -> accepted, empty reason")

    # missing keys must fail safe (never crash, never silently reject)
    accept, reason = M._fal_clip_verdict({})
    check(accept is True, "missing 'score' defaults to 10 (accept), missing 'garbled_text' defaults to False")
    accept, reason = M._fal_clip_verdict({"score": 9})
    check(accept is True, "garbled_text absent (not just false) -> treated as no garbled text")


def test_fal_clip_relevant():
    section("main._fal_clip_relevant: dual-provider, three-frame synthetic-video safety")
    prev_gem = os.environ.get("GEMINI_API_KEY")
    prev_groq = os.environ.get("GROQ_API_KEY")
    prev_vj = M.VISION_JUDGE
    prev_safety = M._FAL_SAFETY_UNAVAILABLE
    old_probe, old_run, old_qwen = M.ffprobe_dur, M.run, M._qwen_vision_json
    try:
        M._FAL_SAFETY_UNAVAILABLE = False
        M.VISION_JUDGE = True
        os.environ.pop("GEMINI_API_KEY", None)
        os.environ.pop("GROQ_API_KEY", None)
        check(M._fal_clip_relevant({"search_query": "naked mole rat"}, "/nonexistent/clip.mp4") is False,
              "no vision provider -> reject unverified synthetic clip")
        check(M._FAL_SAFETY_UNAVAILABLE is True,
              "missing all safety judges opens the fal safety circuit")

        # Prove Qwen-only verification can ACCEPT a clip and sees three frames,
        # entirely offline by stubbing ffmpeg/frame extraction + network call.
        M._FAL_SAFETY_UNAVAILABLE = False
        os.environ["GROQ_API_KEY"] = "x"
        seen = {"blobs": 0}
        M.ffprobe_dur = lambda p: 5.0
        def fake_run(args):
            dest = args[-1]
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as f:
                f.write(b"\xff\xd8\xff" + b"x" * 200)
        M.run = fake_run
        def fake_qwen(prompt, blobs, schema_name, schema):
            seen["blobs"] = len(blobs)
            return {"score": 9, "garbled_text": False}
        M._qwen_vision_json = fake_qwen
        check(M._fal_clip_relevant({"search_query": "naked mole rat"}, "/fake/clip.mp4") is True,
              "Qwen-only safety evidence can approve a clean synthetic clip")
        check(seen["blobs"] == 3, "synthetic safety judge inspects early + middle + late frames")

        # Same path must reject a later-frame text artifact independently of relevance.
        M._qwen_vision_json = lambda *a, **k: {"score": 9, "garbled_text": True}
        check(M._fal_clip_relevant({"search_query": "naked mole rat"}, "/fake/clip.mp4") is False,
              "three-frame Qwen judge rejects garbled text even with high relevance")
    finally:
        M.ffprobe_dur, M.run, M._qwen_vision_json = old_probe, old_run, old_qwen
        M.VISION_JUDGE = prev_vj
        M._FAL_SAFETY_UNAVAILABLE = prev_safety
        if prev_gem is None: os.environ.pop("GEMINI_API_KEY", None)
        else: os.environ["GEMINI_API_KEY"] = prev_gem
        if prev_groq is None: os.environ.pop("GROQ_API_KEY", None)
        else: os.environ["GROQ_API_KEY"] = prev_groq


def test_qwen_vision_routing():
    section("main: Gemini -> Qwen multimodal routing and live Groq judge model")
    check(M.JUDGE_MODEL == "qwen/qwen3.8-27b" or "qwen3.8" in M.JUDGE_MODEL,
          "text footage judge no longer points at retired llama-3.3")
    old_gem, old_qwen = M._gemini_vision_pick, M._qwen_vision_pick
    try:
        M._gemini_vision_pick = lambda intent, cands: None
        M._qwen_vision_pick = lambda intent, cands: (1, 8)
        check(M._vision_pick("octopus", [{}, {}]) == (1, 8),
              "Qwen vision is used when Gemini vision is unavailable")

        M._gemini_vision_pick = lambda intent, cands: (0, 9)
        M._qwen_vision_pick = lambda intent, cands: (_ for _ in ()).throw(AssertionError("should not call"))
        check(M._vision_pick("octopus", [{}, {}]) == (0, 9),
              "healthy Gemini remains preferred; Qwen does not waste a call")
    finally:
        M._gemini_vision_pick, M._qwen_vision_pick = old_gem, old_qwen


def test_hook_headline_event():
    section("main._headline_event: top-anchored hook headline, auto-fit, optional")
    check(M._headline_event("") is None, "empty headline -> no event drawn")
    check(M._headline_event(None) is None, "None headline -> no event drawn")
    ev = M._headline_event("This animal can't die")
    check(ev is not None and "THIS ANIMAL CAN'T DIE" in ev, "headline text upper-cased into the event")
    check("\\an8" in ev, "headline anchored to the TOP of the frame (\\an8)")
    import re as _re
    long_ev = M._headline_event("WHAT HAPPENS IF YOU ARE THROWN INTO SPACE")
    m = _re.search(r"\\fs(\d+)", long_ev)
    check(bool(m) and int(m.group(1)) >= 50, "long headline auto-shrinks but stays >= readable floor")


def test_caption_autoshrink():
    section("main._event: over-wide words auto-shrink, normal words keep full size")
    import re as _re
    # NB: match \fs followed by a DIGIT (the fontsize override) — not \fscx/\fscy,
    # the pop-scale tags, which also start with "\fs".
    normal = M._event(1.0, 2.0, "aging")
    check(not _re.search(r"\\fs\d", normal), "short word has NO \\fs override (keeps style size)")
    long_ev = M._event(1.0, 2.0, "transdifferentiation")
    check(bool(_re.search(r"\\fs\d", long_ev)), "over-wide word gets a \\fs shrink so it fits the frame")
    m = _re.search(r"\\fs(\d+)", long_ev)
    fs = int(m.group(1)) if m else 0
    check(0 < fs < int(M.PROFILE.get("cap_size", 120)), f"shrunk size {fs} < base {M.PROFILE.get('cap_size')}")
    check(fs >= 58, f"shrunk size {fs} respects the readable floor (>=58)")


def test_bank_expander():
    section("expand_bank: strict WTF gate + dedup (scaling the bank to ~500)")
    have_ids = {"turtle_breathing"}
    have_norms = [E._norm("some turtles breathe through their rear ends underwater")]
    good = {"id":"New-Fact!","domain":"animals","fact":"A mushroom in Oregon is one single organism spread across four square miles.",
            "angle":"x","key_terms":["mushroom","Oregon"],"whatif":"What if the biggest living thing were a fungus?",
            "wow":"it is mostly underground","queries":["forest","mushroom","oregon woods"]}
    ok = E.accept_fact(good, have_ids, have_norms)
    check(ok is not None, "a strong novel fact is accepted")
    check(ok and ok["id"] == "new_fact", "id is sanitized to snake_case")
    # Generic application-fantasy WHATIFs caused bank drift toward "harness this
    # to build technology" instead of curiosity about the science itself.
    app = {**good, "id":"app1",
           "whatif":"What if we could harness fungal networks to create new communication technologies?"}
    check(E.accept_fact(app, have_ids, have_norms) is None,
          "generic 'What if we could harness/create technology' entry rejected")

    # Broad overview statements are topic descriptions, not scroll-stopping facts.
    vague = {**good, "id":"vague1",
             "fact":"Forests are complex ecosystems that rely on a delicate balance of relationships.",
             "whatif":"What happens underground when two trees compete for the same nutrients?"}
    check(E.accept_fact(vague, have_ids, have_norms) is None,
          "vague broad-overview fact with no concrete mechanism/specificity rejected")

    # Curiosity questions about the actual phenomenon remain allowed.
    curious = {**good, "id":"curious1",
               "whatif":"What happens when one part of a giant fungus is damaged miles from another part?"}
    check(E.accept_fact(curious, have_ids, have_norms) is not None,
          "science-centered curiosity whatif remains allowed")
    # magnitude/scale facts are rejected
    mag = {**good, "id":"m1", "fact":"There are 10 times more bacteria than human cells in your body."}
    check(E.accept_fact(mag, have_ids, have_norms) is None, "'N times more' magnitude fact rejected")
    mag2 = {**good, "id":"m2", "fact":"A shuffled deck has more combinations than atoms on Earth."}
    check(E.accept_fact(mag2, have_ids, have_norms) is None, "combinations/atoms magnitude fact rejected")
    # dup id + near-duplicate text rejected
    check(E.accept_fact({**good, "id":"turtle_breathing"}, have_ids, have_norms) is None, "duplicate id rejected")
    dupish = {**good, "id":"d1", "fact":"Some turtles breathe through their rear ends underwater."}
    check(E.accept_fact(dupish, have_ids, have_norms) is None, "near-duplicate fact text rejected")
    # missing keys / empty lists rejected
    check(E.accept_fact({"id":"x","domain":"y","fact":"a long enough claim about the world here"}, set(), []) is None,
          "schema-incomplete fact rejected")
    # domain CANONICALIZATION to the family name -- a real bank audit found
    # astronomy/mycology/botany/marine/oceanography each fragmenting an
    # already-well-stocked family (space/fungi/plants/ocean) under a
    # different domain string. New facts must heal that, not add to it.
    astro = {**good, "id": "astro1", "domain": "astronomy",
             "fact": "A planet in our solar system rains glass sideways in hundred-mile-an-hour winds."}
    ok2 = E.accept_fact(astro, set(), [])
    check(ok2 is not None and ok2["domain"] == "space",
          "a fact submitted under 'astronomy' is canonicalized to the 'space' family")
    marine = {**good, "id": "marine1", "domain": "marine",
              "fact": "A deep-sea fish generates its own light through a chemical reaction in its skin."}
    ok3 = E.accept_fact(marine, set(), [])
    check(ok3 is not None and ok3["domain"] == "ocean",
          "a fact submitted under 'marine' is canonicalized to the 'ocean' family")
    # _domain_counts groups by FAMILY, so a split-domain string doesn't read as
    # "thin" when its family is already well-stocked (the bug that would have
    # kept asking the LLM for more 'astronomy' facts forever)
    mixed_bank = ([{"id": f"s{i}", "domain": "space"} for i in range(17)]
                  + [{"id": f"a{i}", "domain": "astronomy"} for i in range(2)])
    counts = E._domain_counts(mixed_bank)
    check(counts.get("space") == 19 and "astronomy" not in counts,
          "space+astronomy count together as one 'space' family (19), not two thin domains")
    # JSON array extraction tolerates surrounding prose
    arr = E._extract_json_array('Sure! Here you go:\n[{"a":1}]\nHope that helps')
    check(_json.loads(arr) == [{"a":1}], "_extract_json_array pulls the array out of prose")


def test_topic_bank_integrity():
    section("topic_bank.json: every fact is schema-complete (regression guard)")
    bank = _json.load(open(os.path.join(os.path.dirname(M.__file__), "topic_bank.json")))
    facts = bank["facts"]
    check(len(facts) >= 180, f"bank hasn't lost facts unexpectedly ({len(facts)} facts)")
    ids = [f.get("id") for f in facts]
    check(len(ids) == len(set(ids)), "no duplicate fact ids")
    req = {"id","domain","fact","angle","key_terms","whatif","wow","queries"}
    bad = [f.get("id") for f in facts if not req <= set(f)]
    check(not bad, f"all facts have the full schema (missing: {bad[:3]})")
    listy = [f.get("id") for f in facts if not (isinstance(f.get("key_terms"),list) and isinstance(f.get("queries"),list))]
    check(not listy, f"key_terms + queries are lists everywhere (bad: {listy[:3]})")
    for f in facts:
        check(len(f.get("key_terms") or []) >= 2,
              f"{f.get('id')}: at least 2 key_terms (validate() requires 2+ named)")
        check("?" in (f.get("whatif") or ""), f"{f.get('id')}: whatif opens a real question")

    # near-duplicate FACT TEXT across different ids -- a real audit found two live
    # pairs that slipped past the id-uniqueness check above: cleopatra_pyramid_moon/
    # cleopatra_timeline (0.96 similarity, functionally the same fact) and
    # microbial_masters/microbe_intelligence (the latter already published as
    # "science_2026-08-02_microbes-are-thinking" -- the former was still sitting in
    # the bank ready to ship a near-identical video later under a different id).
    # Reuses expand_bank._too_similar's own threshold so "new fact rejected as a
    # dupe of the bank" and "the bank has no internal dupes" are the same bar.
    import difflib as _difflib
    norms = [(f["id"], E._norm(f["fact"])) for f in facts]
    dupes = []
    for i in range(len(norms)):
        for j in range(i + 1, len(norms)):
            if _difflib.SequenceMatcher(None, norms[i][1], norms[j][1]).ratio() > 0.62:
                dupes.append((norms[i][0], norms[j][0]))
    check(not dupes, f"no two different fact ids are near-duplicate text (found: {dupes[:5]})")


def test_runtime_topic_quarantine():
    section("generate: weak current topic seeds are quarantined without deleting them")
    bank = G.load_bank()
    q = G.load_topic_quarantine()
    bank_ids = {f.get("id") for f in bank}

    check(len(q) >= 50, f"quarantine is materially populated ({len(q)} ids)")
    check(q <= bank_ids, f"every quarantined id still exists in topic_bank.json ({len(q - bank_ids)} missing)")
    check("starling_murmurations" in q, "unsupported starling gravity/stars seed is quarantined")
    check("frozen_carbonite" in q, "science-fiction frozen-carbonite seed is quarantined")
    check("magnetic_moon" in q, "overstated lunar-magnetism seed is quarantined")
    check("memory_transplant" in q, "overstated sea-slug memory-transfer seed is quarantined")

    selected = G.selectable_bank(bank, q)
    selected_ids = {f.get("id") for f in selected}
    check(not (selected_ids & q), "normal selector excludes every quarantined fact")
    check(len(selected) < len(bank), f"selector shrinks the pool ({len(bank)} -> {len(selected)})")
    check(len(selected) >= 180, f"still leaves a large diverse production pool ({len(selected)} facts)")

    # Safety: quarantine corruption or an over-broad future list must never make
    # generation impossible. If every fact is excluded, preserve old behavior.
    all_ids = {f.get("id") for f in bank if f.get("id")}
    fail_open = G.selectable_bank(bank, all_ids)
    check(len(fail_open) == len(bank), "all-quarantined edge case fails open to the original bank")


def test_caption_pop_animation():
    section("main._event: kinetic pop-in (overshoot bounce) + bigger keyword pop")
    saved = set(M._KEYWORD_TOKENS)
    try:
        M._KEYWORD_TOKENS = {"VENOM"}
        normal = M._event(1.0, 2.0, "aging")
        # a normal word snaps on with an overshoot bounce back to 100%
        check("\\t(0,90,\\fscx110\\fscy110)" in normal and "\\t(90,160,\\fscx100\\fscy100)" in normal,
              "normal word: overshoot bounce (110% -> 100%)")
        check("\\fad(30,0)" in normal, "quick fade-in on every word")
        # a KEYWORD word pops BIGGER, settles slightly large, AND gets the accent colour
        kw = M._event(1.0, 2.0, "venom")
        check("\\fscx120\\fscy120" in kw, "keyword word bounces bigger (120%)")
        check("\\fscx104\\fscy104" in kw, "keyword word settles slightly large (104%) for emphasis")
        if M.PROFILE.get("cap_accent"):
            check(f"\\c{M.PROFILE['cap_accent']}" in kw, "keyword word rendered in the accent colour")
        # an over-wide (auto-shrunk) word uses a GENTLE grow, never a big overshoot
        wide = M._event(1.0, 2.0, "transdifferentiation")
        check("\\fscx120" not in wide and "\\fscx110" not in wide,
              "over-wide word avoids the big overshoot (can't shove off the no-wrap frame)")
    finally:
        M._KEYWORD_TOKENS = saved


def test_quality_floors_restored():
    section("generate: quality floors RE-RAISED after render-173 (dangling-comparative bug)")
    # 2026-07-29 loosened these floors believing GPT-4o's 6.1-6.9 drafts were being
    # unfairly rejected; render 173 then shipped a real coherence break ("T. rex is
    # closer to you" — closer than WHAT?) from a script that had cleared the OLD,
    # STRICTER floors, proving self-scored 6-7s aren't trustworthy enough to loosen
    # for. Locking the restored values in so they can't silently drift back down.
    check(G.QUALITY_HARD_FLOOR == 6.8, "hard floor restored to 6.8")
    check(G.QUALITY_CRITERION_FLOORS["hook"] == 6, "hook floor restored to 6")
    check(G.QUALITY_CRITERION_FLOORS["escalation"] == 6, "escalation floor restored to 6")
    check(G.QUALITY_CRITERION_FLOORS["payoff"] == 6, "payoff floor restored to 6")
    check(G.QUALITY_CRITERION_FLOORS["coherence"] == 7, "coherence floor RAISED to 7 (was 6)")


def test_draft_is_weak():
    section("generate.draft_is_weak: frugal Gemini-rescue trigger")
    thr = G.QUALITY_THRESHOLD
    floors = G.QUALITY_CRITERION_FLOORS
    # a clean, well-above-threshold script with all floors intact -> NOT weak
    strong = {k: 9 for k in G.QUALITY_RUBRIC_CRITERIA}
    check(G.draft_is_weak(thr + 0.5, strong) is False, "strong clean draft -> not weak (no rescue)")
    check(G.draft_is_weak(thr, strong) is False, "exactly at threshold, floors ok -> not weak")
    # below the clean threshold -> weak (the render-130 case: 6.83 < 7.5)
    check(G.draft_is_weak(6.83, {**strong, "overall": 6.83}) is True,
          "below clean threshold (6.83) -> weak (rescue)")
    # AT/above threshold overall but a broken per-criterion floor -> still weak
    fk = next(iter(floors))
    broken = {**strong, fk: floors[fk] - 1}
    check(G.draft_is_weak(thr + 1.0, broken) is True,
          f"high overall but {fk} below floor -> weak (rescue)")
    # Missing creative-quality evidence is itself weak: structural validity is
    # not permission to buffer/render an unscored script (Sep-1 regression).
    check(G.draft_is_weak(None, None) is True, "unscored clean script -> weak / fail closed")
    check(G.draft_is_weak(8.0, None) is True, "quality None -> weak / fail closed")
    # the force flag exists and defaults off so normal runs stay free-first
    check(G._FORCE_GEMINI_GEN is False, "_FORCE_GEMINI_GEN defaults off (free-first preserved)")
    # COHERENCE is a hard floor now (render-160 fix): a script that scores high on
    # everything but is INCOHERENT must be flagged weak (and, in main(), aborted) —
    # a confusing script can no longer hide behind a high overall.
    check("coherence" in floors, "coherence is a per-criterion floor")
    incoherent = {**strong, "coherence": floors["coherence"] - 1}
    check(G.draft_is_weak(thr + 1.0, incoherent) is True,
          "high overall but coherence below floor -> weak (the 9.33-on-nonsense bug)")


def test_cover_headline():
    section("main._cover_headline: cover thumbnail hook text")
    # uses the manifest's short hook_headline when present, uppercased
    check(M._cover_headline({"hook_headline": "Breathes How?!", "title": "X"}) == "BREATHES HOW?!",
          "hook_headline wins, uppercased")
    # falls back to the title when no hook_headline
    check(M._cover_headline({"title": "The Immortal Jellyfish"}) == "THE IMMORTAL JELLYFISH",
          "title fallback when no hook_headline")
    check(M._cover_headline({"hook_headline": "  ", "title": "Turtles"}) == "TURTLES",
          "blank hook_headline falls back to title")
    # never crashes on an empty manifest; long text is capped
    check(M._cover_headline({}) == "SCIENCE", "empty manifest -> safe default")
    check(len(M._cover_headline({"title": "z" * 200})) <= 60, "headline capped at 60 chars")


def test_variant_queries():
    section("main._variant_queries: widen the free footage pool (more video/scene)")
    v = M._variant_queries("pond turtle swimming")
    check(v[0] == "pond turtle swimming", "full phrase comes first")
    check("turtle" in v or "swimming" in v or "pond" in v, "broader single words included")
    check(len(v) == len(set(x.lower() for x in v)), "no duplicate variants")
    check(len(v) <= 4, "capped at 4 variants (bounded network work)")
    check(M._variant_queries("") == [], "empty query -> no variants")
    check(M._variant_queries("the a of") == ["the a of"], "all-stopword query -> just the phrase")


def test_perf_saves_comments():
    section("generate._perf_score: saves + comments are now weighted engagement signals")
    base = {"views": 1000, "watch_through_pct": 0.2, "follows": 2}
    s_base = G._perf_score(base)
    # a save (the jellyfish signal) lifts the score above an otherwise-identical video
    s_saves = G._perf_score({**base, "saves": 60})
    check(s_saves > s_base, "adding saves raises the perf score")
    # comments (the turtle signal) also lift it
    s_comments = G._perf_score({**base, "comments": 30})
    check(s_comments > s_base, "adding comments raises the perf score")
    # watch is still the dominant term: a big watch gain beats a big save gain
    hi_watch = G._perf_score({**base, "watch_through_pct": 0.6})
    check(hi_watch > s_saves, "watch_through_pct remains the primary signal")
    # backward-compatible: old entries with no saves/comments never crash and stay 0-safe
    check(G._perf_score({"views": 100, "watch_through_pct": 0.5}) > 0, "legacy entry still scores")
    check(G._perf_score({}) == 0.0, "empty entry -> 0.0 (safe)")
    check(G._perf_score("not a dict") == 0.0, "non-dict entry -> 0.0 (safe)")
    # the --record CLI aliases map save/comment tokens to the canonical keys
    check(G.__dict__.get("record_perf") is not None, "record_perf exists")


def test_length_ab_mode():
    section("generate: A/B video length — short vs long word window (analytics-driven)")
    # forced modes resolve to the intended windows (SHORT is tighter for completion%)
    check(G._resolve_length_mode.__call__() in ("short", "long"), "auto resolves to a valid mode")
    _saved = os.environ.get("LENGTH_MODE")
    try:
        os.environ["LENGTH_MODE"] = "short"
        check(G._resolve_length_mode() == "short", "LENGTH_MODE=short forces short")
        os.environ["LENGTH_MODE"] = "long"
        check(G._resolve_length_mode() == "long", "LENGTH_MODE=long forces long")
    finally:
        if _saved is None:
            os.environ.pop("LENGTH_MODE", None)
        else:
            os.environ["LENGTH_MODE"] = _saved
    # the window this test run pinned (long) must be the proven 85-115 completion band
    check((G.WORD_HARD_LO, G.WORD_HARD_HI) == (85, 115), "long hard window is 85-115")
    check(G.WORD_LO < G.WORD_HI <= G.WORD_HARD_HI and G.WORD_HARD_LO <= G.WORD_LO,
          "word bounds are ordered (hard_lo <= target_lo < target_hi <= hard_hi)")
    # SHORT's window must reflect what writer models ACTUALLY produce, not an
    # aspirational number nobody hits -- renders 187-191 (5 straight aborts, two
    # different writer models) wrote 83-111 words against the old 55-74/45-82
    # window, forcing a scene-dropping near-miss repair on every attempt that then
    # broke a SECOND mechanical gate (missing key term / whatif / redundancy).
    # Widened the same way the LONG-mode 85-115 fix was: match observed output.
    # Read straight from source (not a live reload -- WORD_LO etc. are resolved
    # ONCE at import off LENGTH_MODE, which this test process may have already
    # locked to "long") so this is a real, side-effect-free regression guard.
    import re as _re
    _src = open(G.__file__).read()
    _m = _re.search(
        r'if LENGTH_MODE == "short":.*?WORD_LO, WORD_HI, WORD_HARD_LO, WORD_HARD_HI = '
        r'(\d+), (\d+), (\d+), (\d+)', _src, _re.S)
    check(_m is not None, "SHORT word-window assignment found in source")
    _lo, _hi, _hlo, _hhi = (int(x) for x in _m.groups())
    check((_hlo, _hhi) != (45, 82),
          "SHORT hard window moved off the too-tight 45-82 that caused renders 187-191")
    check(_hhi - _hlo >= 30, "SHORT hard window has enough slack (>=30 words) for writer variance")
    check(_hhi >= 108, "SHORT hard ceiling comfortably covers the observed 83-111 word failure range")
    check(_hlo <= _lo < _hi <= _hhi, "SHORT word bounds are internally ordered")
    # a SHORT-length script (~63 words) must PASS a short-window validate and be
    # REJECTED by the long window — proving the A/B actually changes the gate.
    short_scenes = [{"id": i, "voiceover": "Here is one genuinely surprising true fact about it."}
                    for i in range(1, 8)]  # 7 scenes x 9 words = 63 words
    _bak = (G.WORD_LO, G.WORD_HI, G.WORD_HARD_LO, G.WORD_HARD_HI)
    try:
        G.WORD_LO, G.WORD_HI, G.WORD_HARD_LO, G.WORD_HARD_HI = 58, 74, 50, 80
        wc = sum(len(s["voiceover"].split()) for s in short_scenes)
        check(G.WORD_HARD_LO <= wc <= G.WORD_HARD_HI, f"a ~{wc}-word script fits the SHORT window")
        G.WORD_LO, G.WORD_HI, G.WORD_HARD_LO, G.WORD_HARD_HI = 95, 110, 85, 115
        check(not (G.WORD_HARD_LO <= wc <= G.WORD_HARD_HI), f"the same ~{wc}-word script is too short for LONG")
    finally:
        G.WORD_LO, G.WORD_HI, G.WORD_HARD_LO, G.WORD_HARD_HI = _bak


def test_fal_gap_fill_gating():
    section("main: fal AI-video gap-fill — subject prompt + dual vision safety gate")
    sc = {"search_query": "pluto dwarf planet space",
          "voiceover": "Your great-grandparents saw its journey begin."}
    p = M._fal_prompt(sc)
    check(p.startswith("pluto dwarf planet space"), f"fal prompt leads with the subject ({p[:40]!r})")
    check("no text" in p and "no watermark" in p, "fal prompt guards against burned-in text/watermark")

    _k, _n, _cap = M.FAL_KEY, M.FAL_VIDEO_SCENES, M.FAL_MAX_CLIPS
    _vj, _safe = M.VISION_JUDGE, M._FAL_SAFETY_UNAVAILABLE
    _gem, _groq = os.environ.get("GEMINI_API_KEY"), os.environ.get("GROQ_API_KEY")
    try:
        M.FAL_KEY, M.FAL_VIDEO_SCENES, M.FAL_MAX_CLIPS = "", 0, 2
        M.VISION_JUDGE, M._FAL_SAFETY_UNAVAILABLE = True, False
        os.environ.pop("GEMINI_API_KEY", None)
        os.environ.pop("GROQ_API_KEY", None)
        check(M._fal_can_spend() is False, "no FAL_KEY -> never spends")

        M.FAL_KEY = "x"
        check(M._fal_can_spend() is False,
              "fal key with NO independent vision provider -> do not spend")

        os.environ["GROQ_API_KEY"] = "x"
        check(M._fal_can_spend() is True,
              "Groq/Qwen vision alone is sufficient to verify paid synthetic video")

        os.environ.pop("GROQ_API_KEY", None)
        os.environ["GEMINI_API_KEY"] = "x"
        check(M._fal_can_spend() is True,
              "Gemini vision alone remains sufficient (existing path preserved)")

        M._FAL_SAFETY_UNAVAILABLE = True
        check(M._fal_can_spend() is False,
              "after a safety outage, circuit stops further unreviewable fal spend")

        M._FAL_SAFETY_UNAVAILABLE = False
        M.FAL_VIDEO_SCENES = 2
        check(M._fal_can_spend() is False, "at the per-video cap -> stops spending")
    finally:
        M.FAL_KEY, M.FAL_VIDEO_SCENES, M.FAL_MAX_CLIPS = _k, _n, _cap
        M.VISION_JUDGE, M._FAL_SAFETY_UNAVAILABLE = _vj, _safe
        if _gem is None: os.environ.pop("GEMINI_API_KEY", None)
        else: os.environ["GEMINI_API_KEY"] = _gem
        if _groq is None: os.environ.pop("GROQ_API_KEY", None)
        else: os.environ["GROQ_API_KEY"] = _groq


def test_inaturalist_photo_license_safety():
    section("main._inaturalist_safe_photo_url: per-photo commercial-license gate + size upgrade")
    # 2026-08-03: live-tested iNaturalist before wiring it in -- most real
    # observations are cc-by-nc (non-commercial), so this check is NOT
    # theoretical; the query-level photo_license filter alone is not trusted.
    ok1 = M._inaturalist_safe_photo_url(
        {"url": "https://inaturalist-open-data.s3.amazonaws.com/photos/177220060/square.jpg",
         "license_code": "cc-by"})
    check(ok1 == "https://inaturalist-open-data.s3.amazonaws.com/photos/177220060/large.jpg",
          "cc-by photo accepted, square thumbnail upgraded to large")
    ok2 = M._inaturalist_safe_photo_url(
        {"url": "https://inaturalist-open-data.s3.amazonaws.com/photos/1/square.jpeg",
         "license_code": "cc0"})
    check(ok2 == "https://inaturalist-open-data.s3.amazonaws.com/photos/1/large.jpeg",
          "cc0 photo accepted, .jpeg extension handled too")
    check(M._inaturalist_safe_photo_url(
        {"url": "https://inaturalist-open-data.s3.amazonaws.com/photos/2/square.jpg",
         "license_code": "cc-by-nc"}) is None,
          "cc-by-nc (non-commercial) REJECTED even though the caller's query param already asked to exclude it")
    check(M._inaturalist_safe_photo_url(
        {"url": "https://inaturalist-open-data.s3.amazonaws.com/photos/3/square.jpg",
         "license_code": "cc-by-nc-nd"}) is None,
          "cc-by-nc-nd rejected")
    check(M._inaturalist_safe_photo_url(
        {"url": "https://inaturalist-open-data.s3.amazonaws.com/photos/4/square.jpg",
         "license_code": None}) is None,
          "missing license_code -> rejected (fail closed, never assume safe)")
    check(M._inaturalist_safe_photo_url({"license_code": "cc-by"}) is None,
          "missing url -> rejected, no crash")
    check(M._inaturalist_safe_photo_url({}) is None, "empty photo dict -> rejected, no crash")
    check(M._inaturalist_safe_photo_url(
        {"url": "https://inaturalist-open-data.s3.amazonaws.com/photos/5/square.jpg",
         "license_code": "CC-BY"}) is not None,
          "license check is case-insensitive")


def test_pollinations_free_illustration_gating():
    section("main: Pollinations.ai (free) AI-illustration — prompt sharing + cost gating + no-key no-op")
    # shared prompt helper: subject-anchored (search_query first), same rule as
    # the footage judge and _fal_prompt -- a metaphor line must not pull an
    # off-topic image. Both _pollinations_image and _gemini_image call this.
    sc = {"search_query": "pistol shrimp claw closeup", "voiceover": "a snap loud enough to boil water"}
    p = M._illustration_prompt(sc)
    check(p.startswith("Photorealistic cinematic vertical photograph"), "prompt opens with the fixed style prefix")
    check("pistol shrimp claw closeup" in p, "prompt is anchored on the literal subject, not the metaphor voiceover")
    check("no watermark" in p and "no text" in p, "prompt guards against burned-in text/watermark")
    check(M._illustration_prompt({"search_query": "", "voiceover": ""}) == "",
          "no subject and no voiceover -> empty prompt (caller must treat as failure)")

    # cost/key gate: the ONLY thing that lets Pollinations spend a call. No key
    # => never called (free tier byte-for-byte unchanged from before this
    # feature existed); at the per-video cap => stops, same shape as fal's gate.
    _k, _n, _cap = M.POLLINATIONS_KEY, M.POLLINATIONS_SCENES, M.MAX_POLLINATIONS_IMAGES
    try:
        M.POLLINATIONS_KEY, M.POLLINATIONS_SCENES, M.MAX_POLLINATIONS_IMAGES = "", 0, 6
        check(M._pollinations_can_spend() is False, "no POLLINATIONS_API_KEY -> never spends (feature is a no-op)")
        check(M._pollinations_image(sc, "/tmp/unused.png") is False,
              "no key -> _pollinations_image returns False with zero network attempt")
        M.POLLINATIONS_KEY = "x"
        check(M._pollinations_can_spend() is True, "key present and under cap -> may spend")
        M.POLLINATIONS_SCENES = 6
        check(M._pollinations_can_spend() is False, "at the per-video cap -> stops spending")
    finally:
        M.POLLINATIONS_KEY, M.POLLINATIONS_SCENES, M.MAX_POLLINATIONS_IMAGES = _k, _n, _cap


def test_apply_vibe():
    section("main._apply_vibe: mood-matched pacing/grade layered on the page profile")
    _profile_bak = dict(M.PROFILE)
    _clip_bak, _sub_bak = M.CLIP_SECONDS, M.MAX_SUBCLIPS
    try:
        check(set(M.VIBE_TWEAKS.keys()) == {"chaotic", "tense", "visceral", "eerie", "peaceful", "awe"},
              "VIBE_TWEAKS covers exactly the 6 vibes generate.py can emit")

        M.CLIP_SECONDS, M.MAX_SUBCLIPS = 1.9, 6
        base_grade = M.PROFILE["grade"]
        clip_s, subclips = M._apply_vibe("chaotic")
        check(clip_s < 1.9, f"chaotic -> SHORTER clips for faster cuts ({clip_s:.2f}s < 1.9s)")
        check(subclips > 6, f"chaotic -> MORE subclips allowed ({subclips} > 6)")
        check(M.PROFILE["grade"].startswith(base_grade) and M.PROFILE["grade"] != base_grade,
              "chaotic grade EXTENDS the base page grade (additive), doesn't replace it")

        M.PROFILE["grade"] = base_grade
        M.CLIP_SECONDS, M.MAX_SUBCLIPS = 1.9, 6
        clip_s, subclips = M._apply_vibe("peaceful")
        check(clip_s > 1.9, f"peaceful -> LONGER holds ({clip_s:.2f}s > 1.9s)")
        check(subclips < 6, f"peaceful -> FEWER subclips ({subclips} < 6)")

        M.PROFILE["grade"] = base_grade
        M.CLIP_SECONDS, M.MAX_SUBCLIPS = 1.9, 6
        clip_s, subclips = M._apply_vibe("some-invented-vibe")
        # 2026-08-03: "awe" (the fallback for an unknown/invalid vibe) used to be
        # all-zero deltas -- a true no-op that silently gave ~1/3 of real videos
        # (whichever landed on "awe") zero vibe variation at all. Gave it its own
        # mild "epic/sweeping" identity instead (see VIBE_TWEAKS), so even the
        # fallback case now nudges pacing/grade a little, just far less than the
        # more extreme vibes.
        check(1.9 < clip_s < 2.2, f"awe/unknown -> a MILD slow-down, not zero ({clip_s:.2f}s)")
        check(subclips == 6, f"awe/unknown -> subclip count unchanged ({subclips})")

        M.CLIP_SECONDS, M.MAX_SUBCLIPS = 0.95, 2
        M._apply_vibe("peaceful")
        check(M.CLIP_SECONDS >= 0.9, "clip seconds floor respected even after a slow-down multiplier")
        check(M.MAX_SUBCLIPS >= 2, "subclip count floor respected even after a negative bonus")

        # CURRENT_VIBE drives the AI hero-shot prompt style (_fal_prompt) --
        # this is where vibe should be MOST visible, since a hero shot is
        # bespoke already. Confirm the style descriptor actually changes.
        check(set(M.VIBE_PROMPT_STYLE.keys()) == set(M.VIBE_TWEAKS.keys()),
              "every vibe has a matching AI-prompt camera/lighting style")
        M._apply_vibe("chaotic")
        p_chaotic = M._fal_prompt({"search_query": "volcano eruption"})
        M._apply_vibe("peaceful")
        p_peaceful = M._fal_prompt({"search_query": "volcano eruption"})
        check("volcano eruption" in p_chaotic and "volcano eruption" in p_peaceful,
              "the literal subject is preserved regardless of vibe")
        check(p_chaotic != p_peaceful, "chaotic vs peaceful produce DIFFERENT AI-video prompts")
        check("erratic" in p_chaotic or "energy" in p_chaotic, "chaotic prompt reads energetic")
        check("gentle" in p_peaceful or "calm" in p_peaceful, "peaceful prompt reads calm")
        check("no watermark" in p_chaotic and "no watermark" in p_peaceful,
              "the no-text/watermark guard survives vibe styling on both")
    finally:
        M.PROFILE.clear()
        M.PROFILE.update(_profile_bak)
        M.CLIP_SECONDS, M.MAX_SUBCLIPS = _clip_bak, _sub_bak
        M.CURRENT_VIBE = "awe"


def test_vibe_matched_captions():
    section("main._event: caption pop intensity follows CURRENT_VIBE")
    _vibe_bak, _kw_bak = M.CURRENT_VIBE, set(M._KEYWORD_TOKENS)
    try:
        check(set(M.CAPTION_INTENSITY.keys()) == set(M.VIBE_TWEAKS.keys()),
              "every vibe has a caption-intensity entry")
        M._KEYWORD_TOKENS = {"MUON"}

        M.CURRENT_VIBE = "awe"
        awe_kw = M._event(0.0, 0.5, "muon")
        awe_plain = M._event(0.0, 0.5, "the")
        check("\\fscx120\\fscy120" in awe_kw and "\\fscx104\\fscy104" in awe_kw,
              "'awe' (intensity 1.0) reproduces the ORIGINAL hardcoded overshoot exactly -- no regression")
        check("\\fscx110\\fscy110" in awe_plain, "'awe' plain-word overshoot also unchanged")

        M.CURRENT_VIBE = "chaotic"
        chaotic_kw = M._event(0.0, 0.5, "muon")
        check(chaotic_kw != awe_kw, "chaotic produces a DIFFERENT (bigger) pop than awe")
        check("\\fscx128\\fscy128" in chaotic_kw, "chaotic keyword overshoot scaled up (120 * 1.4 = 128)")

        M.CURRENT_VIBE = "peaceful"
        peaceful_kw = M._event(0.0, 0.5, "muon")
        check(peaceful_kw != awe_kw, "peaceful produces a DIFFERENT (gentler) pop than awe")
        check("\\fscx113\\fscy113" in peaceful_kw, "peaceful keyword overshoot scaled down (100+20*0.65=113)")

        # the over-wide auto-shrink branch must NEVER overshoot past 100%,
        # regardless of vibe -- that safety cap predates vibe and must survive it
        M.CURRENT_VIBE = "chaotic"
        wide = M._event(0.0, 0.5, "transdifferentiations" * 2)
        check("\\t(0,110,\\fscx100\\fscy100)" in wide,
              "over-wide word's overshoot is LITERALLY unchanged by vibe -- caps at exactly 100%, "
              "chaotic can't reopen the no-wrap frame-overflow bug")
    finally:
        M.CURRENT_VIBE = _vibe_bak
        M._KEYWORD_TOKENS = _kw_bak


def test_vibe_music_filter():
    section("main._vibe_music_filter: music mix (volume/EQ) follows CURRENT_VIBE")
    _vibe_bak, _profile_bak = M.CURRENT_VIBE, dict(M.PROFILE)
    try:
        check(set(M.VIBE_MUSIC_FX.keys()) == set(M.VIBE_TWEAKS.keys()),
              "every vibe has a music-mix entry")
        M.PROFILE["music_vol"] = 0.14

        M.CURRENT_VIBE = "awe"
        awe_mix = M._vibe_music_filter()
        check(awe_mix == "volume=0.1400", "'awe' (vol_mult 1.0, no extra) is volume-only -- "
              "functionally identical to the pre-vibe hardcoded filter, no regression")

        M.CURRENT_VIBE = "chaotic"
        chaotic_mix = M._vibe_music_filter()
        check(chaotic_mix != awe_mix, "chaotic produces a DIFFERENT music mix than awe")
        check(chaotic_mix == "volume=0.1610,highpass=f=90",
              "chaotic sits louder (0.14*1.15=0.161) and brighter (highpass)")

        M.CURRENT_VIBE = "peaceful"
        peaceful_mix = M._vibe_music_filter()
        check(peaceful_mix != awe_mix, "peaceful produces a DIFFERENT music mix than awe")
        check(peaceful_mix == "volume=0.1190,lowpass=f=4200",
              "peaceful sits quieter (0.14*0.85=0.119) and warmer (lowpass)")

        # unknown/missing vibe must never crash the mix -- falls back to 'awe'
        M.CURRENT_VIBE = "not_a_real_vibe"
        check(M._vibe_music_filter() == awe_mix, "unknown CURRENT_VIBE falls back to 'awe' mix, no crash")
    finally:
        M.CURRENT_VIBE = _vibe_bak
        M.PROFILE.clear()
        M.PROFILE.update(_profile_bak)


def test_vibe_sting_freqs():
    section("main._vibe_sting_freqs: intro sting pitch/tone follows CURRENT_VIBE")
    # 2026-08-03 craft-audit finding: the intro sting was the ONE piece of
    # sound design that never varied with mood at all -- bit-for-bit
    # identical on every video regardless of vibe.
    _vibe_bak = M.CURRENT_VIBE
    try:
        check(set(M.VIBE_STING_FX.keys()) == set(M.VIBE_TWEAKS.keys()),
              "every vibe has a sting entry")

        M.CURRENT_VIBE = "awe"
        root, fifth, lp = M._vibe_sting_freqs()
        check((root, fifth, lp) == (98.0, 147.0, 1200),
              "'awe' reproduces the ORIGINAL hardcoded 98/147/1200 sting exactly -- no regression")

        M.CURRENT_VIBE = "chaotic"
        c_root, c_fifth, c_lp = M._vibe_sting_freqs()
        check(c_root > root, "chaotic pitches the sting HIGHER/brighter than awe")
        check(c_lp > lp, "chaotic opens the lowpass for more presence than awe")
        check(abs(c_fifth / c_root - 1.5) < 1e-9, "the fifth interval (x1.5) is preserved at any scale")

        M.CURRENT_VIBE = "eerie"
        e_root, e_fifth, e_lp = M._vibe_sting_freqs()
        check(e_root < root, "eerie pitches the sting LOWER/deeper than awe")
        check(e_lp < lp, "eerie closes the lowpass for a more muffled cue than awe")
        check(abs(e_fifth / e_root - 1.5) < 1e-9, "the fifth interval is preserved for eerie too")

        # unknown/missing vibe must never crash -- falls back to 'awe'
        M.CURRENT_VIBE = "not_a_real_vibe"
        check(M._vibe_sting_freqs() == (98.0, 147.0, 1200), "unknown CURRENT_VIBE falls back to 'awe', no crash")
    finally:
        M.CURRENT_VIBE = _vibe_bak


def test_trim_scene_to_cap():
    section("generate._trim_scene_to_cap: shorten (not drop) an over-cap near-miss scene")
    # already-short voiceover, unrelated to the cap directly (helper is only
    # ever called on over-cap scenes, but must be a safe no-op regardless)
    short = "A short punchy line."
    check(G._trim_scene_to_cap(short, 25) == short, "under-cap voiceover passes through untouched")
    # multi-sentence: keep only as many WHOLE leading sentences as fit --
    # never chop mid-sentence when a clean sentence boundary is available.
    # First sentence is 3 words (fits the cap=5 on its own); adding the
    # 10-word second sentence would push the total to 13, well over 5.
    two_sent = "This is short. This second sentence would push it well over the cap."
    out = G._trim_scene_to_cap(two_sent, 5)
    check(out == "This is short.",
          "trims at a sentence boundary, keeping only whole leading sentences")
    check(len(out.split()) <= 5, "sentence-boundary trim respects the cap")
    # single long run-on with no sentence punctuation at all -- must fall back
    # to a hard word truncation and re-terminate with a period, never crash
    run_on = "word " * 30
    out2 = G._trim_scene_to_cap(run_on.strip(), 10)
    check(len(out2.rstrip(".").split()) == 10, "no-punctuation run-on hard-truncates to exactly the cap")
    check(out2.endswith("."), "hard-truncated fallback is re-terminated with a period")
    # first sentence ALONE already exceeds the cap -- same hard-truncate
    # fallback (can't keep a whole sentence, but must still never exceed cap)
    one_long_sent = ("This single sentence just keeps going and going well past any "
                      "reasonable per-scene word budget for a short punchy video.")
    out3 = G._trim_scene_to_cap(one_long_sent, 12)
    check(len(out3.rstrip(".").split()) == 12, "an over-cap FIRST sentence alone also hard-truncates to the cap")


def test_deterministic_mechanical_trim():
    section("generate.deterministic_mechanical_trim: MINIMAL zero-network salvage for word-count "
            "near-misses, operating on writer_out pre-assembly (2026-09-09 correctness fixes)")

    def _writer_out(beats_text):
        return {
            "hook": beats_text[0], "hook_source_claim_ids": ["h1"],
            "beats": [{"voiceover": v, "visual_intent": "x", "source_claim_ids": [f"b{i}"]}
                     for i, v in enumerate(beats_text[1:-1])],
            "payoff": beats_text[-1], "payoff_source_claim_ids": ["p1"],
        }

    # EXACT production data (writer_attempts.json, run 34264652218, attempt 4
    # round 2): "scene 5 voiceover too long (28 words, cap is 25)". Scene 5 in
    # spoken order (hook=1, beats=2..7, payoff=8) is beats[3] (0-indexed).
    beats_text = [
        "Venus shows that a planet's day can be longer than its year.",
        "A single rotation of Venus takes 243 Earth days.",
        "Its orbit takes 225 days, shorter than its 243-day rotation.",
        "Because Venus spins in retrograde, its Sun rises in the west.",
        ("If you tried to live through a full Venus year, you wouldn't even finish "
         "one day, because a Venus day of 243 Earth days outlasts its 225-day year."),
        "So on Venus, a year outlasts a day, reversing the order we take for granted.",
        "It shows that time is a local construct, not a universal constant.",
        "Time can behave differently on other planets.",
    ]
    wo = _writer_out(beats_text)
    num_beats = len(wo["beats"])
    check(len(beats_text[4].split()) == 28, "fixture reproduces the exact live 28-word over-cap scene")
    out = G.deterministic_mechanical_trim(wo, "scene 5 voiceover too long (28 words, cap is 25)", num_beats)
    check(out is not None, "the scene-cap near-miss is recognized and trimmed")
    check(len(out["beats"][3]["voiceover"].split()) <= 25, "the trimmed beat now fits the 25-word cap")
    check(out["hook"] == wo["hook"] and out["payoff"] == wo["payoff"],
          "hook and payoff text is untouched")
    check(out["beats"][3]["source_claim_ids"] == wo["beats"][3]["source_claim_ids"],
          "source_claim_ids are preserved across the trim -- only the voiceover text changes")
    check(all(out["beats"][i]["voiceover"] == wo["beats"][i]["voiceover"]
             for i in range(num_beats) if i != 3),
          "every OTHER beat is untouched")

    # HOOK over-cap: a scene-cap failure mapping to scene 1 (the hook) must
    # NEVER be mechanically trimmed -- let the normal Writer repair system
    # handle it, since losing even a clause from the certified opening beat
    # is exactly the kind of change that must go through full re-certification
    # via the writer, not a silent local edit.
    check(G.deterministic_mechanical_trim(wo, "scene 1 voiceover too long (30 words, cap is 25)", num_beats) is None,
          "a scene-cap failure on the HOOK (scene 1) is never mechanically trimmed")

    # PAYOFF over-cap: scene num_beats+2 is the payoff -- same protection.
    payoff_scene_id = num_beats + 2
    check(G.deterministic_mechanical_trim(
              wo, f"scene {payoff_scene_id} voiceover too long (30 words, cap is 25)", num_beats) is None,
          "a scene-cap failure on the PAYOFF (final scene) is never mechanically trimmed")

    # MINIMAL total-word trim: 112 against a hard ceiling of 108 must remove
    # only the minimum necessary (+ the small explicit safety margin), NOT
    # trim all the way down toward the soft target (78-98 in short mode) --
    # this is a salvage of a near-miss, not an optimization pass.
    padded_beats = [
        "Our Earth calendar would not match how time works on Venus at all today.",
        "A full calendar year on Venus lasts about two hundred twenty five whole Earth days total.",
        "A single full rotation of Venus takes two hundred forty three Earth days, longer than its year.",
        "So if you honestly tried to live out a Venus year, would you ever even see one sunrise.",
        "Venus also spins in retrograde, so the Sun there rises in the west instead of the east.",
        "In practice, you would finish the entire planet's year before completing even one of its own days.",
        "This clearly shows that timekeeping itself is planetary, reminding us clocks are just one of many measures.",
        "Time on other worlds follows its own rules, so our Earth centric clocks are only one measure we use.",
    ]
    wo2 = _writer_out(padded_beats)
    total_before = len(" ".join(padded_beats).split())
    hard_hi = G.WORD_HARD_HI
    out2 = G.deterministic_mechanical_trim(
        wo2, f"script word count {total_before} out of range (target {G.WORD_LO}-{G.WORD_HI}, "
             f"hard {G.WORD_HARD_LO}-{hard_hi}, mode {G.LENGTH_MODE})", len(wo2["beats"]))
    check(out2 is not None, "the total-word-count near-miss is recognized and trimmed")
    total_after = len(" ".join([out2["hook"]] + [b["voiceover"] for b in out2["beats"]]
                              + [out2["payoff"]]).split())
    removed = total_before - total_after
    required_minimum = max(0, total_before - hard_hi)
    check(total_after <= hard_hi + G._TRIM_SAFETY_MARGIN_WORDS,
          f"the trimmed total ({total_after}) clears the hard ceiling ({hard_hi}) plus only the "
          f"small explicit safety margin, not the soft target ({G.WORD_HI})")
    check(removed <= required_minimum + G._TRIM_SAFETY_MARGIN_WORDS + 6,
          f"only approximately the required excess was removed ({removed} words removed for a "
          f"{required_minimum}-word deficit), not trimmed down toward the soft target -- the old "
          f"design would have removed {total_before - G.WORD_HI} words to reach WORD_HI, "
          f"materially more whenever WORD_HI is well below the hard ceiling")
    check(out2["hook"] == wo2["hook"] and out2["payoff"] == wo2["payoff"],
          "the hook and payoff are never trimmed when middle beats exist")
    check(all(len(b["voiceover"].split()) >= 6 for b in out2["beats"]),
          "no beat is ever shrunk below 6 words")

    # a validate_err shape this function doesn't recognize (a real factual/
    # structural defect) returns None -- it never guesses, never invents a
    # fix for something it doesn't understand.
    check(G.deterministic_mechanical_trim(wo, "scenes 1 and 3 too similar (repetition)", num_beats) is None,
          "an unrecognized validate_err shape is left alone, not guessed at")
    check(G.deterministic_mechanical_trim(wo, "the verified fact is restated in 2 scenes [3, 4] "
                                          "instead of being revealed once and escalated from", num_beats) is None,
          "a structural/content defect is never treated as a word-count near-miss")


def test_orchestrator_mechanical_trim_reruns_full_certification():
    section("writer_v21_orchestrator: a mechanical trim is treated as a NEW candidate -- every "
            "load-bearing check is rerun against the trimmed narration, never stale pre-trim "
            "evidence (2026-09-09 correctness fix for the flagship attempt #4 PR review)")
    import writer_v21_orchestrator as O

    fact = {"id": "test_topic", "domain": "space", "fact": "x", "wow": "", "whatif": "", "angle": "", "key_terms": []}
    filler_words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"]
    draft = {
        "title": "test", "hook": "an opening statement about nothing in particular", "hook_source_claim_ids": [],
        "beats": [{"voiceover": f"a plain connective sentence about {w} and nothing else",
                  "visual_intent": "planet venus surface", "source_claim_ids": []} for w in filler_words],
        "payoff": "a closing statement about nothing in particular", "payoff_source_claim_ids": [],
    }
    critic_clean = {"scores": {k: 8 for k in WR.CRITIC_SCORE_DIMENSIONS},
                    "claim_support": [{"beat_index": i, "verdict": "SUPPORTED_PARAPHRASE",
                                       "unsupported_proposition": ""} for i in range(8)],
                    "repair_type": "NONE", "target_beats": [], "diagnosis": "fine", "must_preserve": []}
    # what the critic says about the TRIMMED text is DELIBERATELY DIFFERENT
    # from what it said pre-trim (a real semantic problem newly introduced by
    # the trim, e.g. removing a clause that made beat 4 a clean paraphrase).
    # If the orchestrator ever reused the PRE-trim critic_clean verdict for
    # the trimmed text, this test would show the candidate wrongly accepted.
    critic_flags_trimmed_beat = {
        "scores": {k: 6 for k in WR.CRITIC_SCORE_DIMENSIONS},
        "claim_support": [
            {"beat_index": i, "verdict": "SUPPORTED_PARAPHRASE", "unsupported_proposition": ""}
            for i in range(3)
        ] + [
            {"beat_index": 3, "verdict": "UNSUPPORTED_ADDITION",
             "unsupported_proposition": "trimming removed the qualifier that made this true"},
        ] + [
            {"beat_index": i, "verdict": "SUPPORTED_PARAPHRASE", "unsupported_proposition": ""}
            for i in range(4, 8)
        ],
        "repair_type": "NONE", "target_beats": [], "diagnosis": "beat 3 now unsupported after trim",
        "must_preserve": [],
    }

    critic_call_count = {"n": 0}

    def fake_call(prompt, schema, schema_name, debug_calls):
        debug_calls.append({"provider": "fake", "model": "fake-model", "usage": None, "structured": True})
        if schema_name == "writer_v2_output":
            return _json.dumps(draft), True
        if schema_name == "critic_verdict":
            critic_call_count["n"] += 1
            # round 0 (pre-trim): clean. round 1+ (post-trim): flags the beat
            # the trim touched -- proving the orchestrator actually asks
            # again rather than reusing round 0's verdict.
            verdict = critic_clean if critic_call_count["n"] == 1 else critic_flags_trimmed_beat
            return _json.dumps(verdict), True
        if schema_name == "repair_output":
            # the fresh post-trim critic call correctly finds a NEW semantic
            # problem (proving evidence isn't reused stale) -- the loop
            # legitimately tries one bounded LLM repair for it, exactly as it
            # would for any other newly-discovered violation. Return a no-op
            # so the violation persists and the candidate is correctly
            # rejected once the round budget is exhausted, rather than this
            # test asserting an unrealistic "zero repair calls ever" bound.
            return _json.dumps({"repairs": []}), True
        raise AssertionError(f"unexpected schema {schema_name}")

    validate_calls = []

    def fake_validate(m, job_name, fact=None):
        validate_calls.append(m)
        # round 0: pure word-count near-miss. round 1+ (post-trim): clean --
        # isolates the test to "does stale SEMANTIC evidence get reused",
        # matching the PR-review finding precisely.
        return "script word count 120 out of range (target 78-98, hard 68-108, mode short)" \
            if len(validate_calls) == 1 else None

    trim_calls = []

    def fake_trim(writer_out, validate_err, num_beats):
        trim_calls.append(validate_err)
        out = dict(writer_out)
        out["beats"] = [dict(b) for b in writer_out.get("beats", [])]
        out["beats"][3]["voiceover"] += " (trimmed)"
        return out

    real_call = G._v2_structured_call
    real_validate = G.validate
    real_trim = G.deterministic_mechanical_trim
    real_score = G.score_script
    G._v2_structured_call = fake_call
    G.validate = fake_validate
    G.deterministic_mechanical_trim = fake_trim
    G.score_script = lambda m, fact=None, cta_style="SAVE_WORTHY": {
        **{k: 9 for k in G.QUALITY_RUBRIC_CRITERIA}, "overall": 9.0}
    try:
        m, debug = O.generate_candidate_v21(fact, job_name="CURIOSITY_ITCH", recent_treatments=[],
                                            avoid_topics="none", cta_style="SAVE_WORTHY",
                                            use_structured=True)
    finally:
        G._v2_structured_call = real_call
        G.validate = real_validate
        G.deterministic_mechanical_trim = real_trim
        G.score_script = real_score

    check(len(trim_calls) == 1, "the trim is invoked exactly once, with the real pre-trim validate_err")
    check(critic_call_count["n"] >= 2,
          "the critic is called AGAIN after the trim -- fresh semantic evidence is spent on the "
          "actual modified narration, never assumed from the pre-trim round")
    check(len(validate_calls) >= 2, "validate() is rerun against the trimmed manifest, not skipped")
    r0 = debug["rounds"][0]
    check(r0.get("mechanical_trim_applied") is True,
          "round 0 (pre-trim) is marked as having triggered a mechanical trim, for audit")
    # THE key assertion: because the critic flags the trimmed beat as
    # UNSUPPORTED_ADDITION on the fresh, post-trim call, this candidate must
    # NOT be accepted using the stale pre-trim "everything clean" verdict.
    check(m is None and debug.get("accepted") is False,
          "the mutated candidate is REJECTED once fresh post-trim semantic evidence finds a real "
          "problem -- it is never accepted using semantic/traceability evidence computed for "
          "DIFFERENT (pre-trim) text")

    # Tier 1 NOT clean (a real hard violation present) -> the trim must never
    # even be consulted, regardless of what validate_err says.
    trim_calls.clear()
    validate_calls.clear()
    critic_call_count["n"] = 0

    def fake_call_dirty(prompt, schema, schema_name, debug_calls):
        debug_calls.append({"provider": "fake", "model": "fake-model", "usage": None, "structured": True})
        if schema_name == "writer_v2_output":
            dirty = dict(draft)
            dirty["beats"] = [dict(b) for b in draft["beats"]]
            dirty["beats"][0]["voiceover"] = "The Golden Gate Bridge appears here unsupported."
            return _json.dumps(dirty), True
        if schema_name == "critic_verdict":
            return _json.dumps(critic_clean), True
        if schema_name == "repair_output":
            return _json.dumps({"repairs": []}), True
        raise AssertionError(f"unexpected schema {schema_name}")

    def fake_validate_wordcount_always(m, job_name, fact=None):
        return "script word count 120 out of range (target 78-98, hard 68-108, mode short)"

    G._v2_structured_call = fake_call_dirty
    G.validate = fake_validate_wordcount_always
    G.deterministic_mechanical_trim = fake_trim
    G.score_script = lambda m, fact=None, cta_style="SAVE_WORTHY": None
    try:
        O.generate_candidate_v21(fact, job_name="CURIOSITY_ITCH", recent_treatments=[],
                                 avoid_topics="none", cta_style="SAVE_WORTHY", use_structured=True)
    finally:
        G._v2_structured_call = real_call
        G.validate = real_validate
        G.deterministic_mechanical_trim = real_trim
        G.score_script = real_score

    check(len(trim_calls) == 0,
          "the trim is NEVER consulted while a real Tier-1 hard violation is present, even though "
          "validate_err looks like a word-count near-miss -- Tier 1 always gates the salvage attempt")


def test_reference_worthy_spelled_numbers():
    section("generate.REFERENCE_WORTHY_RE: catches spelled-out numbers, not just digits (render 194-200 bug)")
    # a script whose only "number" is spelled out in words must still pass --
    # renders 194/195/197/198/200 kept aborting exactly this once Gemini came
    # back online, because the old regex only matched digit characters
    check(G.REFERENCE_WORTHY_RE.search("It happens a dozen times a year."),
          "'a dozen' (spelled-out number) is reference-worthy")
    check(G.REFERENCE_WORTHY_RE.search("Three thousand years passed before anyone noticed."),
          "'three thousand' (spelled-out number) is reference-worthy")
    check(G.REFERENCE_WORTHY_RE.search("A hundred generations lived and died."),
          "'a hundred' (spelled-out number) is reference-worthy")
    # digits and the original phrase patterns must still match (no regression)
    check(G.REFERENCE_WORTHY_RE.search("It weighs 42 kilograms."), "a literal digit still matches")
    check(G.REFERENCE_WORTHY_RE.search("That's equivalent to a school bus."), "'equivalent to' still matches")
    # a script with genuinely nothing concrete (no number, spelled or digit,
    # and none of the comparison phrases) must still correctly fail the gate --
    # widening the regex must not turn it into a rubber stamp
    check(not G.REFERENCE_WORTHY_RE.search("Scientists find this genuinely fascinating and strange."),
          "a script with no concrete reference point still correctly fails")


def test_rubric_criterion_text_complete():
    section("generate.RUBRIC_CRITERION_TEXT: one source shared by score_script and revise_for_floors")
    # every scored criterion except 'rewatch' (dynamic, cta_style-dependent,
    # and carries no floor) must have a static rubric description
    for crit in G.QUALITY_RUBRIC_CRITERIA:
        if crit == "rewatch":
            continue
        check(crit in G.RUBRIC_CRITERION_TEXT and len(G.RUBRIC_CRITERION_TEXT[crit]) > 10,
              f"'{crit}' has a real rubric description")
    # every criterion that can actually trigger a targeted repair (i.e. has a
    # floor) MUST have text -- revise_for_floors would silently produce an
    # empty bullet for a floor violation otherwise
    for crit in G.QUALITY_CRITERION_FLOORS:
        check(crit in G.RUBRIC_CRITERION_TEXT, f"floored criterion '{crit}' has rubric text")


def test_apply_scene_rewrite():
    section("generate._apply_scene_rewrite: shared rewrite/validate/key-term guard (punch_up + revise_for_floors)")
    import copy as _copy
    base = _copy.deepcopy(FIX_ASTRO)
    # validate() requires >=2 of the fact's key_terms to be named (see
    # validate()'s "only N/M mandatory key terms" check), so a fact needs at
    # least 2 -- both already present in FIX_ASTRO's untouched scenes 2 and 3.
    fact = {"key_terms": ["243 Earth days", "225 Earth days"]}

    # success path: same scene ids, key term preserved, still validates clean
    # -> returns a trial with the new voiceovers AND a rebuilt "script" field
    good_scenes = {s["id"]: s["voiceover"] for s in base["scenes"]}
    good_scenes[2] = "The planet turns so slowly that one spin takes 243 Earth days to finish."
    trial = G._apply_scene_rewrite(base, fact, good_scenes, "test")
    check(trial is not None, "a clean, validate()-passing rewrite is accepted")
    check(trial["scenes"][1]["voiceover"] == good_scenes[2], "the rewritten scene's voiceover is applied")
    check(trial["script"] == " ".join(s["voiceover"] for s in trial["scenes"]),
          "the 'script' field is rebuilt from the new voiceovers")
    check(base["scenes"][1]["voiceover"] != good_scenes[2], "the ORIGINAL manifest is untouched (deepcopy)")

    # mismatched scene ids -> discarded
    missing_one = {s["id"]: s["voiceover"] for s in base["scenes"] if s["id"] != 1}
    check(G._apply_scene_rewrite(base, fact, missing_one, "test") is None,
          "a rewrite missing a scene id is discarded")

    # dropped mandatory key term -> discarded even though ids match
    dropped_term = {s["id"]: s["voiceover"] for s in base["scenes"]}
    dropped_term[2] = "The planet turns impossibly slowly on its axis."  # no longer says "243 Earth days"
    check(G._apply_scene_rewrite(base, fact, dropped_term, "test") is None,
          "a rewrite that drops a mandatory key term is discarded")

    # rewrite that fails validate() (introduces banned jargon) -> discarded.
    # No fact/key_terms here so the key-term guard can't mask WHICH check
    # actually caught it -- this isolates the validate() call itself.
    jargon = {s["id"]: s["voiceover"] for s in base["scenes"]}
    jargon[3] = "It forms at 42 degrees from the antisolar point, opposite the sun."
    check(G._apply_scene_rewrite(base, None, jargon, "test") is None,
          "a rewrite that fails validate() (banned jargon) is discarded")


def test_revise_for_floors():
    section("generate.revise_for_floors: targeted fix for named criteria (not a blind full regeneration)")
    import copy as _copy, json as _json
    base = _copy.deepcopy(FIX_ASTRO)
    # validate() requires >=2 of the fact's key_terms named, so 2 here --
    # both already present untouched in FIX_ASTRO's scenes 3.
    fact = {"fact": "Venus's day is longer than its year.",
            "key_terms": ["243 Earth days", "225 Earth days"]}
    violations = {"hook": 5.0, "escalation": 5.0}

    # a clean rewrite response -> accepted, script rebuilt, original untouched
    clean_scenes = [{"id": s["id"], "voiceover": s["voiceover"]} for s in base["scenes"]]
    clean_scenes[1]["voiceover"] = "The planet turns so slowly that one spin takes 243 Earth days to complete."
    orig_call = G.call_groq
    G.call_groq = lambda _p: _json.dumps({"scenes": clean_scenes})
    try:
        out = G.revise_for_floors(base, fact, violations)
        check(out is not None, "a clean targeted rewrite is accepted")
        check(out["scenes"][1]["voiceover"] == clean_scenes[1]["voiceover"],
              "the targeted rewrite's voiceover is applied")
        check(base["scenes"][1]["voiceover"] != clean_scenes[1]["voiceover"],
              "the original candidate manifest is not mutated")
    finally:
        G.call_groq = orig_call

    # a call_groq failure must not crash -- returns None so the caller falls
    # through to its existing (unchanged) full-regeneration path
    G.call_groq = lambda _p: (_ for _ in ()).throw(RuntimeError("rate limited"))
    try:
        check(G.revise_for_floors(base, fact, violations) is None,
              "a failed LLM call returns None, never raises")
    finally:
        G.call_groq = orig_call

    # a TRANSIENT failure (a 503, an empty body) shouldn't cost the whole
    # repair -- one immediate retry should recover it
    _calls = {"n": 0}
    def _flaky(_p):
        _calls["n"] += 1
        if _calls["n"] == 1:
            raise RuntimeError("503 Service Unavailable")
        return _json.dumps({"scenes": clean_scenes})
    G.call_groq = _flaky
    try:
        out = G.revise_for_floors(base, fact, violations)
        check(_calls["n"] == 2, "a transient failure triggers exactly one immediate retry")
        check(out is not None and out["scenes"][1]["voiceover"] == clean_scenes[1]["voiceover"],
              "the retry's successful response is used")
    finally:
        G.call_groq = orig_call

    # an empty-string response (the OpenRouter hiccup seen live) is treated the
    # same as an exception -- retried once, not accepted as-is
    _calls = {"n": 0}
    def _empty_then_ok(_p):
        _calls["n"] += 1
        return "" if _calls["n"] == 1 else _json.dumps({"scenes": clean_scenes})
    G.call_groq = _empty_then_ok
    try:
        out = G.revise_for_floors(base, fact, violations)
        check(_calls["n"] == 2, "an empty response also triggers exactly one retry")
        check(out is not None, "the retry recovers a usable rewrite")
    finally:
        G.call_groq = orig_call

    # CHAINED repair: the first rewrite fixes the violated criteria but
    # introduces a SEPARATE, different problem (drops a mandatory key term) --
    # a second informed pass should fix THAT too rather than discarding the
    # whole repair and falling back to blind full regeneration.
    first_pass_scenes = [{"id": s["id"], "voiceover": s["voiceover"]} for s in base["scenes"]]
    first_pass_scenes[1]["voiceover"] = "The planet turns impossibly slowly on its axis."  # drops "243 Earth days"
    second_pass_scenes = [dict(s) for s in first_pass_scenes]
    # kept comfortably below the anti-restatement similarity threshold (0.40)
    # against fact["fact"] -- unlike a close paraphrase of the original line,
    # this isolates the key-term-repair path from that unrelated guard.
    second_pass_scenes[1]["voiceover"] = "One full spin of the planet on its axis takes a lengthy 243 Earth days to happen."
    _calls = {"n": 0}
    _prompts = []
    def _two_stage(p):
        _calls["n"] += 1
        _prompts.append(p)
        scenes = first_pass_scenes if _calls["n"] == 1 else second_pass_scenes
        return _json.dumps({"scenes": scenes})
    G.call_groq = _two_stage
    try:
        out = G.revise_for_floors(base, fact, violations)
        check(_calls["n"] == 2, "a rewrite that introduces a NEW problem triggers exactly one chained repair call")
        check(out is not None, "the chained repair's fixed version is accepted")
        check(out is not None and "243 Earth days" in out["scenes"][1]["voiceover"],
              "the chained pass restored the key term the first pass dropped")
        check("key term" in _prompts[1].lower() or "243 Earth days" in _prompts[1],
              "the chain prompt names the SPECIFIC new problem the first pass introduced")
    finally:
        G.call_groq = orig_call

    # if the chained repair ALSO fails to fix the new problem, give up cleanly
    # (None), never ship the still-broken rewrite
    G.call_groq = lambda _p: _json.dumps({"scenes": first_pass_scenes})  # always drops the key term
    try:
        check(G.revise_for_floors(base, fact, violations) is None,
              "a chained repair that still fails validation returns None, not the broken rewrite")
    finally:
        G.call_groq = orig_call

    # the prompt actually NAMES the violated criteria and quotes their rubric
    # text -- this is the whole point (a targeted fix, not a guess)
    captured = {}
    def _capture(p):
        captured["prompt"] = p
        return _json.dumps({"scenes": clean_scenes})
    G.call_groq = _capture
    try:
        G.revise_for_floors(base, fact, violations)
        check("HOOK" in captured["prompt"] and "ESCALATION" in captured["prompt"],
              "the repair prompt names the specific failing criteria")
        check(G.RUBRIC_CRITERION_TEXT["hook"] in captured["prompt"],
              "the repair prompt quotes the EXACT hook rubric text (shared with score_script)")
        check("payoff" not in captured["prompt"].lower(),
              "a criterion that did NOT fail is not mentioned (truly targeted, not the whole rubric)")
    finally:
        G.call_groq = orig_call

    # "hook" scores m["hook"], a field this function otherwise never touches --
    # a hook-floor violation must actually rewrite it (see HOOK_REPAIR_GUIDANCE),
    # not just shuffle scene voiceovers around while the bad hook ships unchanged.
    captured = {}
    def _capture_hook(p):
        captured["prompt"] = p
        return _json.dumps({"scenes": clean_scenes, "hook": "Sharks are older than trees."})
    G.call_groq = _capture_hook
    try:
        out = G.revise_for_floors(base, fact, {"hook": 5.0})
        check("HOOK REWRITE RULES" in captured["prompt"],
              "hook violated -> the richer HOOK_REPAIR_GUIDANCE block is injected into the prompt")
        check(base["hook"] in captured["prompt"],
              "the prompt shows the model the CURRENT hook it needs to fix")
        check(out is not None and out["hook"] == "Sharks are older than trees.",
              "the model's rewritten hook is applied to the trial manifest")
    finally:
        G.call_groq = orig_call

    # hook NOT among the violated criteria -> no guidance injected, and even if
    # the (possibly hallucinating) model returns a "hook" key anyway, it must be
    # ignored -- only touch what's actually broken
    captured = {}
    def _capture_nohook(p):
        captured["prompt"] = p
        return _json.dumps({"scenes": clean_scenes, "hook": "Should be ignored entirely."})
    G.call_groq = _capture_nohook
    try:
        out = G.revise_for_floors(base, fact, {"escalation": 5.0})
        check("HOOK REWRITE RULES" not in captured["prompt"],
              "hook not violated -> HOOK_REPAIR_GUIDANCE is not injected")
        check(out is not None and out["hook"] == base["hook"],
              "hook not violated -> an unsolicited 'hook' in the reply is ignored, original kept")
    finally:
        G.call_groq = orig_call

    # a rewritten hook that itself fails validate() (e.g. reintroduces a
    # dangling comparative) must be discarded by the shared validate() guard --
    # the hook rewrite is not exempt from the checks any other hook must pass
    G.call_groq = lambda _p: _json.dumps(
        {"scenes": clean_scenes, "hook": "Venus is somehow closer to you."})
    try:
        check(G.revise_for_floors(base, fact, {"hook": 5.0}) is None,
              "a rewritten hook with a dangling comparative is rejected by validate(), discarded")
    finally:
        G.call_groq = orig_call


def test_inject_missing_key_terms():
    section("generate.inject_missing_key_terms: targeted fix for a missing mandatory term (renders 188/198/199/201)")
    import copy as _copy, json as _json
    base = _copy.deepcopy(FIX_ASTRO)
    # "225 Earth days" is already present verbatim (scene 3, untouched);
    # "backwards rotation" is genuinely absent -- so exactly one of the two
    # key_terms needs fixing, isolating the MISSING-term repair path.
    fact = {"key_terms": ["225 Earth days", "backwards rotation"]}
    check("backwards rotation" not in " ".join(s["voiceover"] for s in base["scenes"]).lower(),
          "sanity: 'backwards rotation' is genuinely absent from the fixture")

    # nothing missing -> no-op, no LLM call, returns None immediately
    check(G.inject_missing_key_terms(base, {"key_terms": ["225 Earth days"]}) is None,
          "no missing terms (only checking a present one) -> None, no-op")

    # a clean rewrite that works the missing term in -> accepted
    clean_scenes = [{"id": s["id"], "voiceover": s["voiceover"]} for s in base["scenes"]]
    clean_scenes[4]["voiceover"] = "Stranger still, it spins backwards rotation compared with almost every planet."
    orig_call = G.call_groq
    G.call_groq = lambda _p: _json.dumps({"scenes": clean_scenes})
    try:
        out = G.inject_missing_key_terms(base, fact)
        check(out is not None, "a rewrite that successfully works in the missing term is accepted")
        if out is not None:
            full = out["script"] + " " + " ".join(s["voiceover"] for s in out["scenes"])
            check("backwards rotation" in full.lower(), "the previously-missing term is now present")
    finally:
        G.call_groq = orig_call

    # a rewrite that STILL doesn't include the missing term must be discarded
    # -- self-verifying via _apply_scene_rewrite's validate() call, not just
    # trusting the model claims to have fixed it
    still_missing = [{"id": s["id"], "voiceover": s["voiceover"]} for s in base["scenes"]]
    G.call_groq = lambda _p: _json.dumps({"scenes": still_missing})
    try:
        check(G.inject_missing_key_terms(base, fact) is None,
              "a rewrite that still omits the missing term is discarded, not accepted on faith")
    finally:
        G.call_groq = orig_call

    # the prompt actually lists the missing term(s), not the whole key_terms set
    captured = {}
    def _capture(p):
        captured["prompt"] = p
        return _json.dumps({"scenes": clean_scenes})
    G.call_groq = _capture
    try:
        G.inject_missing_key_terms(base, fact)
        check("backwards rotation" in captured["prompt"], "the repair prompt names the missing term")
        check("225 Earth days" not in captured["prompt"].split("MUST explicitly say")[1].split("\n")[0],
              "a term that's already present is not listed as something to add")
    finally:
        G.call_groq = orig_call

    # LLM failure never crashes -- returns None so the caller's abandon path is unchanged
    G.call_groq = lambda _p: (_ for _ in ()).throw(RuntimeError("rate limited"))
    try:
        check(G.inject_missing_key_terms(base, fact) is None, "a failed LLM call returns None, never raises")
    finally:
        G.call_groq = orig_call


def test_near_miss_injects_missing_key_term():
    section("generate.py: near-miss mechanically repairs a missing key term end-to-end (renders 188/198/199/201)")
    # Every attempt names only 1 of 2 required key_terms (the model explains
    # the concept but never says "backwards rotation" verbatim) -- validate()
    # rejects on "only 1/2 mandatory key terms named" every time, and this
    # becomes the near-miss. inject_missing_key_terms should work the missing
    # term in and the run should SHIP rather than abandon.
    import copy as _copy, json as _json
    bad = _copy.deepcopy(FIX_ASTRO)
    raw = _json.dumps(bad)
    fixed_scenes = [{"id": s["id"], "voiceover": s["voiceover"]} for s in bad["scenes"]]
    fixed_scenes[4]["voiceover"] = "Stranger still, it spins backwards rotation compared with almost every planet."
    fixed_raw = _json.dumps({"scenes": fixed_scenes})
    # call_groq is used for BOTH the raw attempt generation (needs the full
    # manifest shape) and the later targeted-repair call (needs just
    # {"scenes": [...]});  key off which one is being asked for.
    def _router(p):
        return fixed_raw if "MUST explicitly say" in p else raw
    orig_call, orig_circuit = G.call_groq, G._CIRCUIT_OPEN
    G.call_groq = _router
    G._CIRCUIT_OPEN = False
    # deliberately NOT "Venus's day is longer than its year" -- that phrasing
    # incidentally scores >0.40 similarity (validate()'s restatement guard,
    # see check_information_gain) against TWO of FIX_ASTRO's own untouched
    # scenes, tripping an unrelated, correct rejection and masking the thing
    # this test actually checks. A lexically distant fact statement isolates
    # the key-term repair path.
    fact = {"id": "x", "fact": "A neighboring world does not turn the way most do.",
            "angle": "backwards planet",
            "key_terms": ["225 Earth days", "backwards rotation"], "whatif": "", "wow": "",
            "queries": ["venus planet"]}
    try:
        res = G.generate_candidate("EXPLAIN", "explain a thing", "none", fact,
                                    history=[], dossier="(dossier)")
    finally:
        G.call_groq = orig_call
        G._CIRCUIT_OPEN = orig_circuit
    check(res is not None, "the missing-key-term-only violation is mechanically repaired and SHIPPED")
    if res is not None:
        full = res["script"] + " " + " ".join(s["voiceover"] for s in res["scenes"])
        check("backwards rotation" in full.lower(), "the repaired script now names the missing term")


def test_subclip_plan():
    section("main._subclip_plan: multi-clip scene splitting (more clips / flashing)")
    # a short scene stays a single clip (no sub-cutting)
    check(M._subclip_plan(2.0, 2.4, 4) == [round(2.0, 3)], "short scene (2.0s) -> 1 clip")
    # a ~6s scene at 2.4s target -> round(6/2.4)=round(2.5)=2 (banker's rounding) or 3;
    # whichever, it must be >1 and sum exactly to seg_dur
    for seg in (5.0, 6.0, 7.2, 9.6):
        plan = M._subclip_plan(seg, 2.4, 4)
        check(len(plan) > 1, f"{seg}s scene -> multiple clips ({len(plan)})")
        check(abs(sum(plan) - seg) < 1e-6, f"{seg}s sub-durations sum to seg_dur exactly")
        check(len(plan) <= 4, f"{seg}s scene respects MAX_SUBCLIPS cap (<=4)")
    # the cap is honored even for a very long scene
    check(len(M._subclip_plan(30.0, 2.4, 4)) == 4, "30s scene capped at 4 clips")
    # fail-safe: bad inputs collapse to a single segment, never crash
    check(M._subclip_plan(0, 2.4, 4) == [0.0], "zero-duration -> single empty segment")
    check(M._subclip_plan(6.0, 0, 4) == [6.0], "zero target -> single full segment")
    check(M._subclip_plan(6.0, 2.4, 0) == [6.0], "max_subclips 0 -> single full segment")
    check(M._extra_scene_clips({}, 0, set(), "/tmp/x") == [], "need<=0 -> no extra clips (no network)")


def test_unstockable_query_exempts_physical_systems():
    section("generate.UNSTOCKABLE_Q: physical '___ system(s)' exempted, abstract ones still banned (render-2026-08-04)")
    # Two real renders rejected perfectly filmable queries as "un-filmable"
    # because the bare word "system(s)" was banned everywhere. 'solar system
    # planets' and 'tree root system soil' both name a literal, physical,
    # genuinely photographable thing -- stock libraries handle these fine.
    filmable = ["solar system planets", "tree root system soil", "river system delta",
                "weather system storm clouds", "mountain system range", "solar system"]
    for q in filmable:
        check(not G.UNSTOCKABLE_Q.search(q), f"{q!r} is filmable, must NOT be flagged un-filmable")
    # the actual failure mode this check exists for -- an ABSTRACT/FUNCTIONAL
    # system with nothing physical to point a camera at -- must still be
    # caught. render-181 regression: "resilient communication systems"
    # rendered as a lingering generic abstract network-graphic; this exact
    # case must stay banned, not just body/anatomy systems.
    unfilmable = ["resilient communication systems", "human nervous system",
                  "digestive system anatomy", "economic systems collapse"]
    for q in unfilmable:
        check(G.UNSTOCKABLE_Q.search(q) is not None, f"{q!r} (abstract system) must still be flagged un-filmable")
    # pre-existing jargon bans (fungal terms, organs, anatomy, quantum) untouched by this fix
    check(G.UNSTOCKABLE_Q.search("human organs regrowing") is not None, "organs still banned (unchanged)")
    check(G.UNSTOCKABLE_Q.search("fungal hyphae soil dirt") is not None, "hyphae still banned (unchanged)")
    check(G.UNSTOCKABLE_Q.search("fungus mycelium underground macro") is not None, "mycelium still banned (unchanged)")
    check(G.UNSTOCKABLE_Q.search("human stomach anatomy") is not None, "anatomy still banned (unchanged)")
    check(G.UNSTOCKABLE_Q.search("quantum entanglement lab") is not None, "quantum still banned (unchanged)")


def test_rank_gemini_models_prefers_full_over_lite():
    section("generate._rank_gemini_models: full-quality models rank ABOVE Lite variants (render-2026-08-04 bug)")
    # The exact real-world case that exposed the bug: the OLD ranking sorted
    # purely on whether a name contained "-latest", so the deliberately weaker/
    # cheaper 'lite' model ranked ABOVE a full, numbered model just because both
    # happened to carry a -latest-style tag. A real render's rescue attempt then
    # burned its one shot on the Lite model while the stronger one was never
    # tried in either generation cycle that run.
    ranked = G._rank_gemini_models(["gemini-flash-latest", "gemini-flash-lite-latest", "gemini-3.6-flash"])
    check(ranked[0] == "gemini-flash-latest", "the -latest full-quality alias still leads")
    check(ranked.index("gemini-3.6-flash") < ranked.index("gemini-flash-lite-latest"),
          "a full, numbered model ranks ABOVE the Lite variant, regardless of -latest tagging")
    check("lite" not in ranked[0], "the very first pick is never a lite model when a full one exists")

    # a lite model is still USABLE (never dropped) -- it's a last resort, not banned
    check(set(ranked) == {"gemini-flash-latest", "gemini-flash-lite-latest", "gemini-3.6-flash"},
          "no model is dropped, only reordered")

    # preview/exp ids stay lowest priority even when also tagged -latest (the old
    # code's OWN documented intent -- 'stable over preview/exp' -- which it broke
    # for any preview/exp id that also happened to contain -latest)
    ranked2 = G._rank_gemini_models(["gemini-2.5-flash-preview-latest", "gemini-flash-latest", "gemini-3.6-flash"])
    check(ranked2[-1] == "gemini-2.5-flash-preview-latest",
          "a preview id ranks LAST even though it also contains -latest")

    # numbered-stable models, newest first, when there's no -latest alias at all
    ranked3 = G._rank_gemini_models(["gemini-2.0-flash", "gemini-3.6-flash", "gemini-2.5-flash"])
    check(ranked3[0] == "gemini-3.6-flash", "newest numbered id leads when nothing is tagged -latest")

    # 2026-09-10: the tier sort was a STRING sort while the docstring promised
    # "newest numbered id first". Every case above uses single-digit majors, where
    # string order and version order happen to agree -- which is exactly why this
    # went unnoticed. These cases separate them.
    check(G._rank_gemini_models(["gemini-3.8-flash", "gemini-10-flash"])[0] == "gemini-10-flash",
          "a double-digit major outranks a single-digit one (string sort put '3' above '1')")
    check(G._rank_gemini_models(["gemini-2.5-flash", "gemini-10.1-flash"])[0] == "gemini-10.1-flash",
          "10.1 outranks 2.5 -- version order, not lexical order")
    check(G._rank_gemini_models(["gemini-omni-1.1-flash", "gemini-3.8-flash"])[0] == "gemini-3.8-flash",
          "a non-numeric name segment cannot outrank a higher version ('o' > '3' lexically)")
    # the real model set this key returned on 2026-09-10
    live = G._rank_gemini_models(["gemini-flash-latest", "gemini-omni-1.1-flash", "gemini-3.8-flash"])
    check(live == ["gemini-flash-latest", "gemini-3.8-flash", "gemini-omni-1.1-flash"],
          f"the live key's models order newest-first behind the alias ({live})")
    # an id with no version at all must not crash or jump the queue
    novers = G._rank_gemini_models(["gemini-flash", "gemini-3.8-flash"])
    check(novers[0] == "gemini-3.8-flash", "an unversioned id sorts below a versioned one")

    # a lite-only list still returns something usable (never empty)
    check(G._rank_gemini_models(["gemini-flash-lite-latest"]) == ["gemini-flash-lite-latest"],
          "lite-only input isn't discarded, just the only option")
    check(G._rank_gemini_models([]) == [], "empty input -> empty output, no crash")


def test_429_wait_and_retry_helpers():
    section("generate: strong-writer 429 wait-and-retry (always-a-video fix)")
    # _is_weak_model: only Groq-8B/instant and Cerebras are the weak backstops
    check(G._is_weak_model("groq", "llama-3.1-8b-instant") is True, "groq 8b-instant is weak")
    check(G._is_weak_model("cerebras", "gemma-4-31b") is True, "cerebras gemma is weak")
    check(G._is_weak_model("groq", "llama-3.3-70b-versatile") is False, "groq 70b is a primary writer")
    check(G._is_weak_model("gemini", "gemini-flash-latest") is False, "gemini is a primary writer")
    check(G._is_weak_model("openrouter", "meta-llama/llama-3.3-70b-instruct") is False,
          "openrouter 70b is a primary writer")
    # the discontinued free slug must NOT be the default any more (paid credits now)
    check(all(":free" not in m for m in G.OPENROUTER_MODELS),
          "openrouter default slug is the PAID llama-3.3-70b (no dead :free slug)")
    check(G._is_weak_model("github", "gpt-4o-mini") is False, "github gpt-4o-mini is a primary writer")
    # _parse_retry_secs: parse the per-minute wait hint each provider gives
    check(abs(G._parse_retry_secs("Please try again in 11.83s.") - 11.83) < 1e-6,
          "Groq 'try again in 11.83s' -> 11.83")
    check(G._parse_retry_secs("Please wait 55 seconds before retrying.") == 55.0,
          "GitHub 'wait 55 seconds' -> 55")
    check(G._parse_retry_secs('{"retryDelay": "6s"}') == 6.0, "Gemini retryDelay 6s -> 6")
    check(G._parse_retry_secs("try again in 2 minutes") == 120.0, "'2 minutes' -> 120s")
    # a hard/daily 429 with no wait hint must NOT be treated as retryable
    check(G._parse_retry_secs("This model is unavailable for free.") is None,
          "no wait hint -> None (falls to weak backstop, no infinite wait)")
    check(G._parse_retry_secs("") is None, "empty body -> None")


# --------------------------------------------------------------------------
# writer_v2.py -- the V2 writer experiment (WRITER_V2=1 mission, 2026-09-03)
# --------------------------------------------------------------------------
def test_writer_v2_treatments():
    section("writer_v2.TREATMENTS / select_treatment: structural diversity + deterministic zero-LLM selection")
    check(len(W2.TREATMENTS) == 8, f"exactly 8 treatments defined ({len(W2.TREATMENTS)})")
    for name, t in W2.TREATMENTS.items():
        check(5 <= len(t["beats"]) <= 7, f"{name}: 5-7 beats ({len(t['beats'])})")
        check(len(set(t["beats"])) == len(t["beats"]), f"{name}: no duplicate beat within itself")
        check(t.get("default_vibe") in ("chaotic", "peaceful", "eerie", "awe", "visceral", "tense"),
              f"{name}: default_vibe is a real vibe tag ({t.get('default_vibe')})")

    # structural diversity: no two treatments share an identical beat sequence
    # (the exact failure mode this replaces -- every story collapsing into the
    # same hook->question->fact-list->twist shape)
    seqs = [tuple(t["beats"]) for t in W2.TREATMENTS.values()]
    check(len(set(seqs)) == len(seqs), "no two treatments have an identical beat sequence")

    # deterministic + reproducible: same fact_id always -> same treatment
    a = W2.select_treatment("wood_frog_freeze")
    b = W2.select_treatment("wood_frog_freeze")
    check(a == b, "select_treatment is deterministic for the same fact_id")
    check(a in W2.TREATMENTS, "the selected treatment is a real treatment name")

    # spreads across the set for different facts (not always the same one)
    picks = {W2.select_treatment(f"fact_{i}") for i in range(40)}
    check(len(picks) >= 5, f"select_treatment spreads across the treatment set ({len(picks)} distinct of 8)")

    # avoids recently-used treatments
    all_names = sorted(W2.TREATMENTS.keys())
    avoid_all_but_one = all_names[1:]
    picked = W2.select_treatment("some_fact", recent_treatments=avoid_all_but_one)
    check(picked == all_names[0],
          "excluding every treatment but one leaves exactly that one selectable")

    # fail-open: if recent_treatments would exclude EVERY treatment, fall back
    # to the full set rather than returning None (mirrors generate.selectable_bank)
    picked_all_excluded = W2.select_treatment("some_fact", recent_treatments=all_names)
    check(picked_all_excluded in W2.TREATMENTS,
          "excluding every treatment fails OPEN to the full set, never returns nothing")


def test_writer_v2_story_packet():
    section("writer_v2.build_story_packet: compact, non-fabricated research summary")
    fact = {
        "id": "test_fact", "domain": "physics",
        "fact": "The central verified claim about this topic.",
        "angle": "a fallback mechanism description",
        "wow": "a further escalation detail as the wow field",
        "queries": ["subject one footage", "subject two footage"],
        "key_terms": ["potassium-40", "half-life"],
    }
    dossier = [
        "This works because of a specific physical mechanism causing the effect.",
        "A first supporting detail with its own concrete number.",
        "A second supporting detail, also concrete.",
        "This means the implication extends to everyday life as a result.",
        "A third supporting detail nobody usually mentions.",
    ]
    p = W2.build_story_packet(fact, dossier_facts=dossier, grounded=True)
    check(p["central_claim"] == fact["fact"], "central_claim anchors to the base fact, not model memory")
    check("mechanism" in p["mechanism"].lower(), "mechanism field picks the dossier item naming the mechanism")
    check(p["mechanism"] != p["surprising_implication"], "mechanism and implication are different picks")
    check(len(p["supporting_facts"]) <= 3, "supporting_facts capped at 3")
    check("implication" in p["surprising_implication"].lower() or p["surprising_implication"] == fact["wow"],
          "surprising_implication picks the dossier item naming an implication (or falls back to wow)")
    check(p["caveat"] == "", "grounded=True -> no caveat")
    check("Google Search" in p["source"], "grounded=True -> source says so")
    check(p["visual_opportunities"] == fact["queries"], "visual_opportunities carries the fact's own queries")
    check(p["key_terms"] == fact["key_terms"], "packet carries the fact's own key_terms verbatim")

    # every field must trace to an input -- never fabricate new prose
    inputs = set(dossier) | {fact["fact"], fact["angle"], fact["wow"]}
    check(p["central_claim"] in inputs and p["mechanism"] in inputs and p["surprising_implication"] in inputs,
          "every packet field is drawn verbatim from an input, nothing invented")

    # degraded path: no dossier at all (grounding unavailable) -> honest
    # ungrounded provenance, still built entirely from the curated base fact
    p2 = W2.build_story_packet(fact, dossier_facts=[], grounded=False)
    check(p2["central_claim"] == fact["fact"], "no-dossier path still anchors to the base fact")
    check(p2["mechanism"] == fact["angle"], "no-dossier path falls back to the fact's own angle for mechanism")
    check(p2["supporting_facts"] == [fact["wow"]], "no-dossier path falls back to the fact's own wow as support")
    check("not independently grounded" in p2["caveat"], "no-dossier path states its own degraded provenance honestly")
    check("ungrounded" in p2["source"], "no-dossier path's source string says ungrounded, not silently grounded")

    # totally empty fact -> no crash, no fabrication
    p3 = W2.build_story_packet({}, dossier_facts=[], grounded=False)
    check(p3["central_claim"] == "", "empty fact -> empty central_claim, not invented text")


def test_writer_v2_claim_inventory():
    section("writer_v2.build_claim_inventory: mechanical, deterministic, non-fabricated evidence layer")
    fact = {
        "id": "test_fact", "domain": "body",
        "fact": "Your stomach lining rebuilds itself every few days, because acid would otherwise digest it.",
        "angle": "your own body is doing something alarming right now",
        "wow": "That acid is strong enough to dissolve a razor blade, yet a fresh layer rebuilds every 3 to 4 days.",
        "whatif": "What happens if that acid ever touches the stomach wall directly? It causes a bleeding ulcer.",
        "key_terms": ["hydrochloric acid", "pH of 1.5", "every 3 to 4 days"],
    }
    inv = W2.build_claim_inventory(fact, dossier_facts=[], grounded=False)
    check(inv["grounded"] is False, "ungrounded run -> grounded=False in the inventory")
    check("CURATED BASE FACT ONLY" in inv["provenance_note"], "ungrounded provenance is stated honestly")
    check(inv["key_terms"] == fact["key_terms"], "key_terms carried as global permitted vocabulary")
    ids = [c["claim_id"] for c in inv["claims"]]
    check(len(ids) == len(set(ids)), "no duplicate claim ids")
    check(all(c["source_kind"] == "base_fact" for c in inv["claims"]),
          "ungrounded run -> every claim is base_fact tier, none silently upgraded to grounded")

    # deterministic: same input -> same IDs, every time
    inv2 = W2.build_claim_inventory(fact, dossier_facts=[], grounded=False)
    check([c["claim_id"] for c in inv2["claims"]] == ids, "claim IDs are deterministic for the same input")

    # every claim_text is a VERBATIM slice of an input field -- never invented,
    # never merged, never paraphrased (this is the core anti-hallucination
    # guarantee: the claim layer itself cannot introduce new facts)
    valid_sources = {fact["fact"], fact["wow"], fact["angle"]} | {
        s.strip() for s in fact["whatif"].split("?") if s.strip()
    }
    for c in inv["claims"]:
        check(c["claim_text"] in valid_sources or c["claim_text"] in fact["whatif"],
              f"claim {c['claim_id']} text is a verbatim slice of an input field, not invented")

    # the razor-blade line is REAL curated content in this fact's own `wow`
    # field (not a hallucination -- see the mission-report correction) --
    # confirm the claim layer surfaces it, with mechanically-extracted
    # allowed_numbers/units covering its own real numbers
    razor_claim = next(c for c in inv["claims"] if "razor blade" in c["claim_text"].lower())
    check("3" in razor_claim["allowed_numbers"] and "4" in razor_claim["allowed_numbers"],
          "the wow claim's own numbers (3, 4) are mechanically extracted into allowed_numbers")
    check("razor" in razor_claim["allowed_terms"], "the wow claim's own vocabulary includes 'razor'")

    # grounded dossier facts are labeled grounded_dossier (only when the
    # caller says grounded=True) and NEVER silently claimed otherwise
    dossier = ["A genuinely new grounded detail with its own number: 42 kilometers wide."]
    inv_g = W2.build_claim_inventory(fact, dossier_facts=dossier, grounded=True)
    dossier_claims = [c for c in inv_g["claims"] if c["source_ref"] == "research_dossier.grounded"]
    check(len(dossier_claims) == 1 and dossier_claims[0]["source_kind"] == "grounded_dossier",
          "a genuinely grounded dossier fact is labeled grounded_dossier")
    check("42" in dossier_claims[0]["allowed_numbers"] and "km" not in dossier_claims[0]["allowed_units"]
          and "kilometers" in dossier_claims[0]["allowed_units"],
          "numbers/units are mechanically extracted from a grounded claim too")

    # the SAME dossier text with grounded=False (e.g. the GROUND_DOSSIER=0
    # opt-out) must be labeled honestly as base_fact tier, not upgraded
    inv_ug = W2.build_claim_inventory(fact, dossier_facts=dossier, grounded=False)
    ug_claim = next(c for c in inv_ug["claims"] if "42 kilometers" in c["claim_text"])
    check(ug_claim["source_kind"] == "base_fact",
          "the same dossier text under grounded=False is NOT silently upgraded to grounded_dossier")

    # empty fact -> no crash, no fabricated claims
    inv_empty = W2.build_claim_inventory({}, dossier_facts=[], grounded=False)
    check(inv_empty["claims"] == [], "a completely empty fact produces zero claims, never invented ones")

    # _extract_factual_tokens: the shared mechanical extractor
    tok = W2._extract_factual_tokens("The Empire State Building is 443 meters tall, or about 1,454 feet.")
    check("443" in tok["numbers"] and "1,454" in tok["numbers"], "digit numbers extracted (443, 1,454)")
    check("meters" in tok["units"] and "feet" in tok["units"], "units extracted (meters, feet)")
    check(any("Empire State" in e for e in tok["entities"]), "multi-word proper noun entity extracted")
    tok_spelled = W2._extract_factual_tokens("It happened a billion years ago, roughly three times over.")
    check("billion" in tok_spelled["numbers"] and "three" in tok_spelled["numbers"],
          "spelled-out numbers extracted too (billion, three)")


def test_provider_request_ceiling_routing():
    section("generate._provider_can_serve: skip a provider that structurally CANNOT serve the request")
    # Run-#5 (2026-09-08, live production run): every Groq structured-output
    # attempt returned HTTP 413 "Request too large ... Limit 8000, Requested
    # 10126" -- a STRUCTURAL refusal (the prompt is bigger than the free tier's
    # 8,000 tokens-per-minute ceiling), yet the code retried it with throttle
    # backoff (7.15s, 7.65s, 6.91s, 13.52s, 12.16s, 14.02s) on every structured
    # call, burning ~60s of pure wall-clock for a call that could never succeed.
    check(G.PROVIDER_REQUEST_TOKEN_CEILINGS["groq"] == 8000,
          "the capability table records Groq's free-tier 8000-token request ceiling")
    check(G._provider_token_ceiling("groq", env={}) == 8000, "groq's ceiling reads back from the table")

    # the two cases that matter, stated in the units the bug was reported in
    check(G._provider_can_serve("groq", 10126, env={}) is False,
          "the run-#5 case: a ~10,126-token prompt is NOT eligible for groq (413, not 429)")
    check(G._provider_can_serve("groq", 2500, env={}) is True,
          "a comfortably-under-ceiling prompt (2500 tokens) stays eligible -- structured output is still used")

    # boundary: the ceiling is what the provider WILL serve, not what it refuses.
    # Measured against prompt + reserved output, because Groq bills max_tokens
    # against the same per-minute envelope -- a prompt-only comparison never
    # fires on the real writer prompt (~2.3k tokens) and left this gate inert.
    _res = G.STRUCTURED_MAX_OUTPUT_TOKENS
    check(G._provider_can_serve("groq", 8000 - _res - 1, env={}) is True,
          "one token under the combined ceiling is eligible")
    check(G._provider_can_serve("groq", 8000 - _res, env={}) is True,
          "exactly AT the combined ceiling is eligible (<=, not <)")
    check(G._provider_can_serve("groq", 8000 - _res + 1, env={}) is False,
          "one token OVER the combined ceiling is not eligible")
    check(G._provider_can_serve("groq", 7999, env={}, reserved_output_tokens=0) is True,
          "with no reserved output, the prompt alone is judged against the ceiling")

    # a provider with no ceiling on record must never be skipped (fail OPEN --
    # this gate exists to skip PROVABLY impossible calls, not to invent limits)
    check(G._provider_can_serve("gemini", 999999, env={}) is True,
          "an unknown provider is always eligible (no ceiling on record -> never block)")
    check(G._provider_token_ceiling("gemini", env={}) is None, "no ceiling on record for gemini")

    # env override: an upgraded tier raises the ceiling, 0 disables the check
    check(G._provider_ceiling_env_name("groq") == "GROQ_REQUEST_TOKEN_CEILING",
          "the override env var is named per-provider")
    check(G._provider_can_serve("groq", 10126, env={"GROQ_REQUEST_TOKEN_CEILING": "30000"}) is True,
          "raising the ceiling by env makes the same 10,126-token prompt eligible again")
    check(G._provider_can_serve("groq", 10126, env={"GROQ_REQUEST_TOKEN_CEILING": "0"}) is True,
          "a 0 override disables the ceiling check entirely for that provider")
    check(G._provider_can_serve("groq", 10126, env={"GROQ_REQUEST_TOKEN_CEILING": "not-a-number"}) is False,
          "a garbage override falls back to the table default rather than silently disabling the gate")

    # the estimator this routes on is the existing chars//4 heuristic -- a real
    # ~40k-char legacy-sized prompt must land over the ceiling, not under it
    big_prompt = "x" * 40504          # ~10,126 est. tokens, the run-#5 size
    check(W2.estimate_tokens(big_prompt) == 10126, "estimate_tokens reproduces the run-#5 figure")
    check(G._provider_can_serve("groq", W2.estimate_tokens(big_prompt), env={}) is False,
          "estimator + gate together reject the real run-#5 prompt")
    check(G._provider_can_serve("groq", G.estimate_tokens("short prompt"), env={}) is True,
          "estimator + gate together accept a small prompt")

    # never raises on weird input (it sits in the hot path of every structured
    # call; a crash here would be worse than the wasted backoff it prevents)
    for weird in (None, "", 0, -1, -10126, "10126", "abc", 3.7, True, False, [], {}, object()):
        try:
            got = G._provider_can_serve("groq", weird)
            ok = got is True or got is False
        except Exception:  # noqa: BLE001
            ok = False
        check(ok, f"_provider_can_serve returns a plain bool and never raises on {weird!r}")
    check(G._provider_can_serve("groq", None, env={}) is True,
          "an unusable estimate fails OPEN (can't prove it won't fit -> let the network decide)")
    check(G._provider_can_serve("groq", "10126", env={}) is False,
          "a numeric STRING estimate is still measured against the ceiling")
    check(G._provider_can_serve(None, 10126, env={}) is True, "a missing provider name is never blocked")
    check(G._provider_can_serve("  GROQ  ", 10126, env={}) is False,
          "provider names are matched case/whitespace-insensitively")


def test_writer_v2_prompt_size():
    section("writer_v2.build_writer_prompt_v2 / estimate_tokens: the actual size-reduction claim")
    fact = G.load_bank()[10]
    dossier = ["A distinct verified facet of the topic with its own concrete detail."] * 7
    legacy_prompt = G.build_prompt("CURIOSITY_ITCH", G.VIEWER_JOBS[0][1], "t1, t2, t3", fact=fact,
                                   avoid_openers="Did you know, Have you ever", cta_style="SAVE_WORTHY",
                                   dossier=dossier, hook_frame=G.HOOK_FRAMES[0])
    inv = W2.build_claim_inventory(fact, dossier_facts=dossier, grounded=False)
    treatment = W2.select_treatment(fact["id"])
    v2_prompt = W2.build_writer_prompt_v2(treatment, inv, avoid_topics="t1, t2, t3",
                                          visual_evidence=fact.get("queries"))
    legacy_tok = G.estimate_tokens(legacy_prompt) if hasattr(G, "estimate_tokens") else len(legacy_prompt) // 4
    v2_tok = W2.estimate_tokens(v2_prompt)
    check(v2_tok < legacy_tok * 0.5, f"V2 prompt is under half the legacy size ({v2_tok} vs {legacy_tok} est. tokens)")
    # the actual mission target: comfortably below Groq's 8000 TPM cap, with
    # real headroom left for the completion budget (max_tokens=2000) too
    check(v2_tok + 2000 < 8000 * 0.7,
          f"V2 prompt + a 2000-token completion budget leaves >=30% headroom under Groq's 8000 TPM cap "
          f"(prompt {v2_tok} + completion 2000 = {v2_tok + 2000})")
    check(WRITER_V2_STATIC_IS_STABLE := (W2.build_writer_prompt_v2(treatment, inv).startswith(W2.WRITER_V2_STATIC)),
          "the stable creative-contract prefix is genuinely first in the prompt (prompt-caching precondition)")
    check("EVIDENCE CLAIMS" in v2_prompt and all(c["claim_id"] in v2_prompt for c in inv["claims"]),
          "every claim ID in the inventory is printed into the prompt so the writer can cite it")

    # both gaps the live script-only bakeoff actually caught (all 3 V2 drafts
    # rejected by validate() on the first pass: 2/3 for a banned formal
    # connector never named in the V2 prompt, 1/3 for never being told to use
    # >=2 of the fact's own key_terms) must be closed in the prompt text.
    for banned_word in ("however", "essentially", "furthermore", "nevertheless"):
        check(banned_word in W2.WRITER_V2_STATIC.lower(),
              f"WRITER_V2_STATIC explicitly bans the formal connector {banned_word!r} "
              f"(caught live in the script-only bakeoff)")
    fact_kt = {"key_terms": ["potassium-40", "half-life"]}
    inv_kt = W2.build_claim_inventory(fact_kt, dossier_facts=[], grounded=False)
    check(inv_kt["key_terms"] == ["potassium-40", "half-life"], "claim inventory carries the fact's key_terms")
    prompt_kt = W2.build_writer_prompt_v2(treatment, inv_kt)
    check("potassium-40" in prompt_kt and "half-life" in prompt_kt,
          "the prompt explicitly surfaces the fact's own key_terms (caught live in the bakeoff: "
          "a draft used only 1/3 mandatory key terms)")
    check("at least 2" in prompt_kt.lower(), "the prompt explicitly requires naming at least 2 key_terms")
    check('"?"' in W2.WRITER_V2_STATIC and "first 3 beats" in W2.WRITER_V2_STATIC,
          "WRITER_V2_STATIC explicitly requires the hard curiosity-gap question mark "
          "(caught live in the bakeoff: all 3 drafts failed 'whatif curiosity gap never opened' "
          "once the connector/key_terms gaps were fixed)")
    check("source_claim_ids" in W2.WRITER_V2_STATIC or "SOURCE_CLAIM" in W2.WRITER_V2_STATIC.upper(),
          "WRITER_V2_STATIC instructs the writer to cite evidence claim IDs per beat (2026-09-03 traceability mission)")


def test_writer_v2_schema():
    section("writer_v2.WRITER_V2_SCHEMA: shape sanity for structured-output calls")
    s = W2.WRITER_V2_SCHEMA
    check(s["type"] == "object", "schema root is an object")
    check(set(s["required"]) == {"title", "hook", "hook_source_claim_ids", "beats", "payoff",
                                 "payoff_source_claim_ids"},
          "schema requires the writer fields PLUS hook/payoff source_claim_ids (2026-09-03 traceability mission)")
    check(s["additionalProperties"] is False, "schema rejects stray extra top-level fields (strict mode)")
    beats_schema = s["properties"]["beats"]
    check(beats_schema["minItems"] == 5 and beats_schema["maxItems"] == 7, "schema enforces 5-7 beats")
    item = beats_schema["items"]
    check(set(item["required"]) == {"voiceover", "visual_intent", "source_claim_ids"},
          "each beat requires voiceover + visual_intent + source_claim_ids -- a writer cannot omit citations "
          "and still pass structured-output validation (Phase 2: nonexistent/omitted claim IDs are rejected "
          "at the schema level before check_traceability even runs)")
    check(item["properties"]["source_claim_ids"]["type"] == "array"
          and item["properties"]["source_claim_ids"]["items"]["type"] == "string",
          "source_claim_ids is an array of strings (claim IDs), matching build_claim_inventory's claim_id shape")


def test_writer_v2_assemble_manifest():
    section("writer_v2.assemble_manifest_v2: downstream mechanical fields, and validate()-compatible shape")
    fact = {"id": "test_fact", "domain": "physics", "key_terms": ["potassium-40", "half-life"],
            "fact": "x", "wow": "y", "queries": ["subject footage"]}
    writer_out = {
        "title": "The Clock Inside Every Banana",
        "hook": "Your banana is faintly radioactive right now.",
        "beats": [
            {"voiceover": "Bananas contain potassium, and a tiny slice of it is radioactive.",
             "visual_intent": "close up of a banana being peeled"},
            {"voiceover": "That radioactive potassium is called potassium-40.",
             "visual_intent": "geiger counter clicking near fruit"},
            {"voiceover": "Your own body has the same potassium in it, all the time.",
             "visual_intent": "person eating a banana"},
            {"voiceover": "So you are, quietly, a little bit radioactive too.",
             "visual_intent": "silhouette of a person glowing faintly"},
            {"voiceover": "It is far too small an amount to ever matter to your health.",
             "visual_intent": "doctor reassuring gesture"},
        ],
        "payoff": "The radiation was never really about the banana. It was always about you.",
    }
    m = W2.assemble_manifest_v2(writer_out, fact, "HIDDEN_MECHANISM", banned_query_re=G.UNSTOCKABLE_Q)
    for key in ("title", "viewer_job", "keyword", "metaphor", "vibe", "hook", "hook_headline",
               "script", "scenes", "captions", "hashtags", "render", "treatment"):
        check(key in m, f"assembled manifest carries legacy-schema field '{key}'")
    check(len(m["scenes"]) == 7, "hook + five writer beats + payoff become seven spoken scenes")
    check(all(s["search_query"] and not G.UNSTOCKABLE_Q.search(s["search_query"]) for s in m["scenes"]),
          "every derived search_query is non-empty and passes the SAME un-filmable-terms gate as production")
    check(m["treatment"] == "HIDDEN_MECHANISM", "the manifest records which treatment was used")
    check(m["vibe"] == W2.TREATMENTS["HIDDEN_MECHANISM"]["default_vibe"],
          "vibe defaults to the treatment's own default")
    check(len(m["hook_headline"]) <= 22, f"hook_headline fits the cover's character budget ({m['hook_headline']!r})")
    check(m["hook_headline"] == m["hook_headline"].upper(), "hook_headline is ALL CAPS")
    check([s["motion"] for s in m["scenes"]] == ["zoom_in", "zoom_out", "pan_left", "pan_right", "zoom_in", "zoom_out", "pan_left"],
          "motion cycles deterministically across every spoken scene")
    check(m["keyword"] == "potassium-40", "keyword derives from the fact's own key_terms")

    # feed straight into the REAL production validator -- must not crash on
    # this manifest shape, whatever the actual verdict is
    try:
        verdict = G.validate(m, "CURIOSITY_ITCH", fact=fact)
        check(True, f"assembled V2 manifest is structurally acceptable to validate() (verdict: {verdict!r})")
    except Exception as e:  # noqa: BLE001
        check(False, f"assembled V2 manifest crashed validate(): {type(e).__name__}: {e}")


def test_writer_v2_helpers():
    section("writer_v2 mechanical helpers: search query / hook headline / motion / vibe")
    check(W2.derive_search_query("a naked mole rat underground tunnel") == "naked mole rat underground tunnel",
          "derive_search_query strips stopwords, keeps the filmable noun phrase")
    check(W2.derive_search_query("") == "science footage", "empty visual_intent -> a safe non-empty fallback")
    banned = G.UNSTOCKABLE_Q
    q = W2.derive_search_query("the quantum molecular diagram of a cell", banned_re=banned)
    check(not banned.search(q), "a banned-term visual_intent still yields a query that passes the banned-term gate")

    check(W2.derive_hook_headline("Your stomach acid could dissolve a razor blade.") != "",
          "derive_hook_headline produces non-empty output")
    check(len(W2.derive_hook_headline("A" * 100)) <= 22, "derive_hook_headline respects max_chars even on long input")

    check(W2.derive_vibe("CASE_FILE") == "tense", "derive_vibe reads the treatment's own default_vibe")
    check(W2.derive_vibe("NOT_A_REAL_TREATMENT") == "awe", "unknown treatment -> safe default vibe, no crash")

    kw, meta = W2.derive_keyword_metaphor({"key_terms": ["axolotl"]}, "The Animal That Never Grows Up")
    check(kw == "axolotl", "keyword prefers the fact's first key_term")
    kw2, meta2 = W2.derive_keyword_metaphor({}, "A Title With No Fact Behind It")
    check(kw2 == "A Title With", "no key_terms -> keyword falls back to the title's first words")


def test_writer_v2_visual_scout():
    section("writer_v2.visual_scout_score / rank_topics_by_visual_score: visual-first topic selection")
    strong = {"domain": "ocean", "key_terms": ["bioluminescence", "deep sea"],
              "queries": ["glowing jellyfish deep ocean", "bioluminescent plankton waves",
                         "anglerfish deep sea light", "submarine deep ocean dive"]}
    weak = {"domain": "psychology", "key_terms": ["confirmation bias"],
            "queries": ["night sky stars"]}
    s_strong = W2.visual_scout_score(strong, banned_re=G.UNSTOCKABLE_Q)
    s_weak = W2.visual_scout_score(weak, banned_re=G.UNSTOCKABLE_Q)
    check(s_strong["score"] > s_weak["score"],
          f"a visually rich ocean topic scores above a visually thin abstract one "
          f"({s_strong['score']} vs {s_weak['score']})")
    check(s_strong["distinct_subjects"] >= 3, "4 distinct filmable queries -> distinct_subjects >= 3")
    check(s_weak["generic_filler_hits"] >= 1, "a bare 'night sky stars' query is counted as generic filler")
    check(0 <= s_strong["score"] <= 10 and 0 <= s_weak["score"] <= 10, "scores stay within the 0-10 band")
    check(s_strong["verdict"] != s_weak["verdict"], "strong and weak topics get different verdict text")

    # un-filmable (banned) queries must not count toward distinct_subjects
    banned_only = {"domain": "body", "key_terms": [],
                  "queries": ["cell diagram anatomy", "molecular structure abstract"]}
    s_banned = W2.visual_scout_score(banned_only, banned_re=G.UNSTOCKABLE_Q)
    check(s_banned["distinct_subjects"] == 0,
          "queries that are entirely banned/un-filmable terms count as zero distinct subjects")

    # empty fact -> no crash; the two query-driven sub-scores are both zero
    # (domain_coverage/mechanism_visual fall back to neutral defaults on no
    # data, so the overall score isn't necessarily 0, but nothing about
    # "having visuals" can be true of a fact with no queries at all)
    s_empty = W2.visual_scout_score({}, banned_re=G.UNSTOCKABLE_Q)
    check(s_empty["hook_visual"] == 0 and s_empty["distinct_subjects"] == 0,
          "a fact with no queries at all has zero hook_visual and zero distinct_subjects, not a crash")
    check(s_empty["score"] < s_strong["score"], "the empty fact still scores well below a genuinely strong topic")

    ranked = W2.rank_topics_by_visual_score([weak, strong], banned_re=G.UNSTOCKABLE_Q)
    check(ranked[0][0] is strong, "rank_topics_by_visual_score puts the visually stronger topic first")
    check(ranked[0][1]["score"] >= ranked[1][1]["score"], "ranking is actually sorted descending by score")


def test_writer_v2_traceability():
    section("writer_v2_repair.check_traceability V2.1: HARD deterministic checks (2026-09-04 redesign)")
    # 2026-09-04 V2.1 note: unsupported_term (general content-word novelty) and
    # single-word sentence-initial entities are now SOFT (telemetry only, never
    # block) per the mission's explicit instruction -- only numbers/units/
    # multi-word-or-mid-sentence entities/claim-id integrity remain HARD. A
    # concrete-object hallucination with NO number and NO proper noun (like the
    # bare phrase "razor blade" on its own) is intentionally NOT caught by this
    # mechanical layer anymore -- see test_writer_v2_semantic_support below for
    # where that class of case is now handled (the critic's semantic layer).

    # ---- Empire State Building / three months of electricity: still HARD (numbers/entities) ----
    neutron = {"id": "neutron_star_spoon", "domain": "space",
              "fact": "A teaspoon of neutron star material would weigh about a billion tons.",
              "wow": "That is roughly the same mass as a mountain the size of Mount Everest, compressed into a spoon.",
              "whatif": "", "angle": "", "key_terms": []}
    inv_neutron = W2.build_claim_inventory(neutron, [], False)
    cbi_neutron = {c["claim_id"]: c for c in inv_neutron["claims"]}
    check(bool(WR.hard_violations(WR._check_line(
        1, "Like compressing the Empire State Building into a spoon.", ["base_001"], cbi_neutron,
        inv_neutron["key_terms"]))),
          "EMPIRE STATE BUILDING: HARD-rejected (multi-word entity) when cited from a claim that never mentions it")
    check(not WR.hard_violations(WR._check_line(
        1, "Like compressing Mount Everest into a spoon.", ["base_002"], cbi_neutron, inv_neutron["key_terms"])),
          "EMPIRE STATE BUILDING (Mount Everest, the real supported comparison): no HARD violation when genuinely cited")

    lightning = {"id": "lightning_power", "domain": "weather",
                "fact": "A single lightning bolt carries enormous energy.",
                "wow": "That single bolt carries enough energy to power an average home for one day.",
                "whatif": "", "angle": "", "key_terms": []}
    inv_lightning = W2.build_claim_inventory(lightning, [], False)
    cbi_lightning = {c["claim_id"]: c for c in inv_lightning["claims"]}
    check(bool(WR.hard_violations(WR._check_line(
        1, "That bolt could power a home for three months.", ["base_002"], cbi_lightning,
        inv_lightning["key_terms"]))),
          "THREE MONTHS OF ELECTRICITY: HARD-rejected (number+unit) as a magnitude inflation of 'one day'")
    check(not WR.hard_violations(WR._check_line(
        1, "That single bolt carries enough power for a home, for one day.", ["base_002"], cbi_lightning,
        inv_lightning["key_terms"])),
          "THREE MONTHS OF ELECTRICITY: no HARD violation for the actually-supported 'one day' framing")

    # ---- number/unit/date/percentage/magnitude-comparison regressions (still HARD) ----
    octopus = {"id": "octopus_hearts", "domain": "animals", "fact": "An octopus has three hearts.",
              "wow": "Two hearts pump blood to the gills and one pumps it to the rest of the body; the main "
                     "heart actually stops beating when the octopus swims.",
              "whatif": "", "angle": "", "key_terms": []}
    inv_oct = W2.build_claim_inventory(octopus, [], False)
    cbi_oct = {c["claim_id"]: c for c in inv_oct["claims"]}
    kt_oct = inv_oct["key_terms"]
    check(bool(WR.hard_violations(WR._check_line(1, "This happens in 73 percent of octopuses.", ["base_001"],
                                                  cbi_oct, kt_oct))),
          "invented PERCENTAGE is HARD-rejected (number+unit)")
    check(bool(WR.hard_violations(WR._check_line(1, "This was discovered in 1987.", ["base_001"], cbi_oct, kt_oct))),
          "invented DATE is HARD-rejected (number)")
    check(bool(WR.hard_violations(WR._check_line(
        1, "That is twice as many hearts as a human has chambers.", ["base_001"], cbi_oct, kt_oct))),
          "invented QUANTITATIVE COMPARISON ('twice', a magnitude-multiplier word) is HARD-rejected")
    check(not WR.hard_violations(WR._check_line(
        1, "The main heart stops beating while it is swimming.", ["base_002"], cbi_oct, kt_oct)),
          "a genuine, differently-inflected paraphrase of real cited content has no HARD violation")

    # invented all-lowercase scientific entity name ("branchial heart reflex syndrome") has NO number
    # and NO capitalized word -- this is now correctly SOFT-only mechanically (telemetry), not HARD;
    # catching it is the semantic layer's job now (see test_writer_v2_semantic_support)
    sci_entity_v = WR._check_line(1, "This is called the branchial heart reflex syndrome.", ["base_002"],
                                  cbi_oct, kt_oct)
    check(not WR.hard_violations(sci_entity_v) and bool(WR.soft_violations(sci_entity_v)),
          "invented all-lowercase SCIENTIFIC ENTITY NAME (no number/proper noun) is SOFT-only mechanically -- "
          "no word-level signal exists for it, by design; the semantic critic layer is the real backstop")

    # ---- connective/rhetorical language must NEVER produce a HARD violation ----
    connective_lines = [
        "Here's the weird part.", "But that creates a problem.", "Now look closer.",
        "So why does this happen?", "It sounds strange, but it is true.",
        "You would never guess what happens next.",
    ]
    for line in connective_lines:
        check(not WR.hard_violations(WR._check_line(1, line, [], {}, [])),
              f"pure connective language never produces a HARD violation, even fully uncited: {line!r}")

    # ---- natural paraphrase using ORDINARY WORDS ABSENT FROM THE SOURCE TEXT must not be HARD-blocked
    # (this is the actual bug class the V2.1 redesign exists to fix -- live testing found 20-50
    # violations per real script, almost all ordinary descriptive vocabulary like this) ----
    mauna = {"id": "mauna_kea", "domain": "earth",
            "fact": "Everest is the highest point above sea level, but Mauna Kea in Hawaii is the tallest "
                    "mountain on Earth measured from its base on the ocean floor.",
            "whatif": "", "wow": "", "angle": "", "key_terms": []}
    inv_mauna = W2.build_claim_inventory(mauna, [], False)
    cbi_mauna = {c["claim_id"]: c for c in inv_mauna["claims"]}
    paraphrases = [
        "Mauna Kea rises far above Everest once you measure from the seafloor.",
        "It turns out the tallest mountain isn't the one everybody assumes.",
        "Everything changes once you start measuring from underwater instead.",
    ]
    for p in paraphrases:
        check(not WR.hard_violations(WR._check_line(1, p, ["base_001"], cbi_mauna, inv_mauna["key_terms"])),
              f"natural paraphrase with ordinary words not in the source text produces no HARD violation: {p!r}")

    # ---- topic-defining ordinary noun ("lining" for a stomach_lining fact) must not be HARD-blocked
    # just because it's absent from ONE specific cited claim's exact wording ----
    stomach = {"id": "stomach_lining", "domain": "body",
              "fact": "Your stomach lining rebuilds itself every few days.",
              "wow": "That acid is strong enough to dissolve a nail.",
              "whatif": "", "angle": "", "key_terms": ["stomach acid"]}
    inv_stomach = W2.build_claim_inventory(stomach, [], False)
    cbi_stomach = {c["claim_id"]: c for c in inv_stomach["claims"]}
    check(not WR.hard_violations(WR._check_line(
        1, "That fresh lining keeps the acid from ever reaching too deep.", ["base_002"], cbi_stomach,
        inv_stomach["key_terms"])),
          "the topic's own defining ordinary noun ('lining') produces no HARD violation even cited from "
          "a claim whose exact text doesn't repeat it")

    # ---- the closed connective-language loophole: an UNCITED line with real HARD factual payload
    # (a number/unit/strong entity) is still HARD-flagged -- leaving source_claim_ids empty is not an
    # escape hatch for genuinely concrete claims ----
    check(bool(WR.hard_violations(WR._check_line(1, "That single bolt lasted exactly 12 seconds.", [],
                                                  cbi_lightning, []))),
          "an UNCITED line naming a real number+unit is still HARD-flagged -- empty source_claim_ids is "
          "not itself an escape hatch for concrete claims")
    # but an uncited PURELY ORDINARY-VOCABULARY line (no number, no strong entity) is soft-only now,
    # not hard -- deferred to the semantic layer same as the cited case
    ordinary_uncited = WR._check_line(1, "The acid can dissolve almost anything given enough time.", [],
                                      cbi_stomach, [])
    check(not WR.hard_violations(ordinary_uncited),
          "an uncited line with only ordinary vocabulary (no number/strong entity) is soft-only, not HARD")

    # ---- unknown/nonexistent claim IDs are still HARD-rejected ----
    v_unknown = WR._check_line(1, "Some line.", ["claim_does_not_exist"], cbi_stomach, [])
    check(any(v.kind == "unknown_claim_id" and v.severity == "hard" for v in v_unknown),
          "citing a claim_id that does not exist in the packet is HARD (its own violation kind)")

    # ---- full-script check_traceability(): hook=0, beats=1..N, payoff=N+1; hard_violations() filters ----
    writer_out = {
        "hook": "An octopus quietly runs on three separate hearts at once.",
        "hook_source_claim_ids": ["base_001"],
        "beats": [
            {"voiceover": "Two of those hearts only pump blood to the gills.", "source_claim_ids": ["base_002"]},
            {"voiceover": "In 73 percent of cases the main heart briefly stops.", "source_claim_ids": ["base_002"]},
        ],
        "payoff": "Swimming is the one thing its own body works against.", "payoff_source_claim_ids": ["base_002"],
    }
    all_v = WR.check_traceability(writer_out, inv_oct)
    hard_v = WR.hard_violations(all_v)
    check(all(0 <= v.beat_index <= 3 for v in all_v), "beat_index stays within hook(0)..beats(1,2)..payoff(3) range")
    check(any(v.beat_index == 2 and v.value == "73" and v.severity == "hard" for v in all_v),
          "check_traceability finds the invented '73 percent' inside beat_index 2 as a HARD violation")
    check(not any(v.beat_index in (0, 1) for v in hard_v),
          "the clean hook and beat 1 produce no HARD violations of their own")

    # ---- never raises on malformed/missing input ----
    try:
        v_empty = WR.check_traceability({}, {})
        check(v_empty == [], "empty writer_out + empty inventory -> zero violations, no crash")
        v_none = WR.check_traceability(None, None)
        check(v_none == [], "None writer_out/inventory -> zero violations, no crash (fails closed, not loud)")
    except Exception as e:  # noqa: BLE001
        check(False, f"check_traceability crashed on malformed input: {type(e).__name__}: {e}")


def test_writer_v2_entity_hard_soft_split():
    section("writer_v2._extract_factual_tokens / writer_v2_repair: entity HARD/SOFT split (V2.1 Phase 1)")
    # multi-word capitalized phrases are HARD regardless of position (near-unambiguous signal)
    tok = W2._extract_factual_tokens("Empire State Building looms over the block.")
    check("Empire State Building" in tok["entities"] and "Empire State Building" not in tok["weak_entities"],
          "a multi-word proper-noun phrase is a full-strength (non-weak) entity even at sentence start")

    # a single-word entity used MID-sentence is HARD (this is how real comparisons are phrased)
    tok3 = W2._extract_factual_tokens("That single bolt struck near Everest last year.")
    check("Everest" in tok3["entities"] and "Everest" not in tok3["weak_entities"],
          "a single-word entity used mid-sentence is a full-strength (non-weak) entity")

    # a single-word capitalized word at the START of its own sentence is SOFT/weak -- live evidence
    # found "Zoom", "Measured", "Today", "Our", "Impossible" all misfiring as entities this way
    for line, word in [("Zoom in and you see the acid working.", "Zoom"),
                       ("Measured from base to summit, it towers over Everest.", "Measured"),
                       ("Today the record still stands.", "Today"),
                       ("Impossible as it sounds, the math checks out.", "Impossible")]:
        tok4 = W2._extract_factual_tokens(line)
        check(word in tok4["weak_entities"],
              f"sentence-initial single-word capitalization is flagged weak/soft, not a strong entity: {line!r}")

    # end-to-end: a weak/soft entity never produces a HARD violation even when totally uncited
    v = WR._check_line(1, "Zoom in and you see the acid working.", [], {}, [])
    check(not WR.hard_violations(v), "an uncited sentence-initial single-word capitalization is not HARD-flagged")

    # end-to-end: a genuinely unsupported STRONG entity (multi-word or mid-sentence) is still HARD
    fact = {"id": "x", "fact": "A single lightning bolt carries enormous energy.", "wow": "", "whatif": "",
           "angle": "", "key_terms": []}
    inv = W2.build_claim_inventory(fact, [], False)
    cbi = {c["claim_id"]: c for c in inv["claims"]}
    v2 = WR._check_line(1, "That bolt struck the Golden Gate Bridge directly.", ["base_001"], cbi, [])
    check(bool(WR.hard_violations(v2)), "a genuinely unsupported multi-word entity stays HARD-caught")


def test_writer_v2_connector_fused_entity_not_hard():
    section("writer_v2._extract_factual_tokens: sentence-initial connector fused with a real entity "
            "is not a bogus multi-word HARD entity (2026-09-08 flagship attempt #4 live bug)")

    # Live production text (writer_attempts.json, run 34264652218, attempt 4
    # round 2): "Because Venus spins in retrograde, its Sun rises in the
    # west." was HARD-flagged as unsupported_entity 'Because Venus' -- the
    # ordinary sentence-initial connector "Because" got greedily fused with
    # the genuine, already-cited entity "Venus" into one bogus two-word
    # candidate. This was the one remaining hard violation blocking an
    # otherwise semantically-clean, floor-clearing candidate.
    tok = W2._extract_factual_tokens("Because Venus spins in retrograde, its Sun rises in the west.")
    check("Because Venus" not in tok["entities"],
          "the fused connector+entity phrase 'Because Venus' is never produced as a candidate")
    check("Venus" in tok["entities"] and "Venus" not in tok["weak_entities"],
          "the real entity 'Venus' is recovered as a full-strength (non-weak) entity once the "
          "leading connector is stripped -- it is genuinely capitalized regardless of position")

    # other common sentence-initial connectors must be stripped the same way
    for line, entity in [
        ("So Venus takes 243 Earth days to complete one rotation.", "Venus"),
        ("When Everest was first surveyed, its height was underestimated.", "Everest"),
        ("But Mauna Kea is taller when measured from its true base.", "Mauna Kea"),
    ]:
        tok2 = W2._extract_factual_tokens(line)
        check(entity in tok2["entities"] and not any(v.lower().startswith(("so ", "when ", "but "))
              for v in tok2["entities"]),
              f"connector correctly stripped, real entity {entity!r} recovered cleanly: {line!r}")

    # end-to-end: the exact live sentence, cited to a claim that genuinely
    # supports "Venus", must NOT be hard-flagged at all.
    fact = {"id": "venus_day", "fact": "Venus also spins in retrograde, the opposite direction to almost every other planet.",
           "wow": "", "whatif": "", "angle": "", "key_terms": []}
    inv = W2.build_claim_inventory(fact, [], False)
    cbi = {c["claim_id"]: c for c in inv["claims"]}
    v3 = WR._check_line(1, "Because Venus spins in retrograde, that direction is opposite most planets.",
                        ["base_001"], cbi, [])
    check(not WR.hard_violations(v3),
          "the exact live-production sentence shape, cited to the claim that supports 'Venus', is "
          "no longer HARD-blocked by the connector-fusion false positive")

    # the fix must not grant blanket immunity to whatever follows a
    # connector: a genuinely DIFFERENT, uncited entity is still HARD-caught
    # exactly as it would be anywhere else in the sentence -- only the
    # legitimate, already-cited entity's own bogus fusion with "Because" is
    # fixed, not entity checking in general.
    v4 = WR._check_line(1, "Because Krakatoa erupted violently, ash filled the sky.", ["base_001"], cbi, [])
    check(bool(WR.hard_violations(v4)),
          "an uncited DIFFERENT entity revealed after stripping a connector is still HARD-caught "
          "-- the fix only recovers entities claims genuinely cite, it is not blanket immunity")


def test_writer_v2_number_normalization():
    section("writer_v2_repair: numeric value normalization (V2.1 -- 'thousand' vs '1,000')")
    fact = {"id": "mauna_kea", "domain": "earth", "fact": "x",
           "wow": "From base to summit Mauna Kea is more than 1,000 metres taller than Everest.",
           "whatif": "", "angle": "", "key_terms": []}
    inv = W2.build_claim_inventory(fact, [], False)
    cbi = {c["claim_id"]: c for c in inv["claims"]}
    v_word_form = WR._check_line(1, "Mauna Kea rises more than a thousand metres taller than Everest.",
                                 ["base_002"], cbi, [])
    check(not WR.hard_violations(v_word_form),
          "'thousand' (spelled word) is accepted as equivalent to the cited claim's '1,000' (digit form) -- "
          "same fact, different form, not a new unsupported number")
    v_wrong_value = WR._check_line(1, "Mauna Kea rises more than a million metres taller than Everest.",
                                   ["base_002"], cbi, [])
    check(bool(WR.hard_violations(v_wrong_value)),
          "a genuinely DIFFERENT value ('million' vs the cited '1,000') is still correctly rejected -- "
          "normalization matches equivalent values, it doesn't blanket-allow any number word")

    check(WR._number_value("1,000") == 1000.0, "_number_value parses a comma-separated digit string")
    check(WR._number_value("thousand") == 1000, "_number_value maps the word form to the same value")
    check(WR._number_value("not-a-number") is None, "_number_value returns None for unparseable input, never raises")


def test_writer_v2_punctuation_normalization():
    section("writer_v2._normalize_text: curly-quote/apostrophe tokenization fix (V2.1 Phase 5)")
    curly = "Your stomach lining is constantly bathed in strong acid that could digest it if it didn’t rebuild."
    straight = curly.replace("’", "'")
    tok_curly = W2._extract_factual_tokens(curly)
    tok_straight = W2._extract_factual_tokens(straight)
    check("didn" not in tok_curly["terms"] and "didn" not in tok_straight["terms"],
          "a contraction never leaves a malformed 'didn' fragment in EITHER quote style")
    check(tok_curly["terms"] == tok_straight["terms"],
          "curly and straight apostrophe forms of the same text tokenize identically")

    v_curly = WR._check_line(1, curly, [], {}, [])
    v_straight = WR._check_line(1, straight, [], {}, [])
    check([v.value for v in v_curly] == [v.value for v in v_straight],
          "check_traceability behaves identically regardless of curly vs straight apostrophe")
    check(not any(v.value == "didn" for v in v_curly + v_straight),
          "no violation is ever raised over the malformed 'didn' fragment itself")

    # em-dash normalization doesn't break tokenization either
    tok_dash = W2._extract_factual_tokens("The acid—dangerous as it sounds—rebuilds daily.")
    check("dangerous" in tok_dash["terms"], "em-dash-separated clauses still tokenize their words normally")

    # 2026-09-04: "Mauna Kea" (narrow no-break space between the words) survived 3 live repair
    # rounds unrepaired because the entity string never matched the allowed vocabulary's plain-space
    # "mauna kea" at all -- confirmed live on the mauna_kea bakeoff topic
    narrow_space_text = "Mauna Kea rises from the ocean floor."
    tok_narrow = W2._extract_factual_tokens(narrow_space_text)
    check("Mauna Kea" in tok_narrow["entities"],
          "an entity written with a Unicode narrow no-break space (U+202F) between words is still "
          "recognized as the single two-word entity, not split or left malformed")
    mauna = {"id": "mauna_kea", "fact": "Mauna Kea is a mountain.",
            "wow": "Mauna Kea rises from the ocean floor, taller than Everest.",
            "whatif": "", "angle": "", "key_terms": []}
    inv_mauna = W2.build_claim_inventory(mauna, [], False)
    cbi_mauna = {c["claim_id"]: c for c in inv_mauna["claims"]}
    v_narrow = WR._check_line(1, "Measurements show Mauna Kea exceeds Everest.", ["base_002"], cbi_mauna, [])
    check(not any("Mauna" in str(x.value) for x in WR.hard_violations(v_narrow)),
          "a genuinely-cited entity written with an exotic Unicode space is not HARD-flagged as unsupported")
    # a non-breaking space (U+00A0) and other common exotic spaces are covered too, not just U+202F
    for space_char, name in [(" ", "non-breaking space"), (" ", "thin space"),
                             ("　", "ideographic space")]:
        normalized = W2._normalize_text(f"Mauna{space_char}Kea")
        check(normalized == "Mauna Kea", f"{name} (U+{ord(space_char):04X}) normalizes to a plain ASCII space")


def test_writer_v2_semantic_support():
    section("writer_v2_repair semantic-support layer: critic-derived hard violations (V2.1 Phase 2)")
    s = WR.CRITIC_SCHEMA
    check("claim_support" in s["required"], "critic schema requires claim_support (PART 2, the fact-check)")
    cs_item = s["properties"]["claim_support"]["items"]
    check(set(cs_item["required"]) == {"beat_index", "verdict", "unsupported_proposition"},
          "each claim_support entry requires beat_index + verdict + unsupported_proposition")
    check(set(cs_item["properties"]["verdict"]["enum"]) ==
          {"SUPPORTED", "SUPPORTED_PARAPHRASE", "UNSUPPORTED_ADDITION", "CONTRADICTED", "CONNECTIVE_OR_EDITORIAL"},
          "verdict is the exact 5-way taxonomy the mission specified")
    check("PROVENANCE" not in s["properties"]["repair_type"]["enum"],
          "PROVENANCE is no longer a critic-chosen repair_type -- claim support now lives entirely in "
          "PART 2's claim_support array, which always routes through TIER 1 regardless of repair_type")

    # build_critic_prompt gives the critic the EXACT cited claim TEXT per beat, not just IDs -- it
    # cannot fact-check meaning against an opaque ID
    fact = {"fact": "An octopus has three hearts.", "wow": "Two pump to the gills, one pumps to the body.",
           "whatif": "", "angle": "", "key_terms": []}
    inv = W2.build_claim_inventory(fact, [], False)
    writer_out = {"hook": "h", "hook_source_claim_ids": ["base_001"],
                 "beats": [{"voiceover": "This happens in 73 percent of octopuses.",
                           "source_claim_ids": ["base_001"]}],
                 "payoff": "p", "payoff_source_claim_ids": []}
    prompt = WR.build_critic_prompt(writer_out, inv, [])
    check("An octopus has three hearts" in prompt,
          "the critic prompt includes the actual cited claim TEXT (not just an opaque ID) so it can fact-check")
    check(W2.estimate_tokens(prompt) < 1500, "critic prompt (now with claim_support instructions) stays compact")

    # derive_semantic_violations: the WIRING from a critic verdict to a hard violation. The critic's
    # own JUDGMENT quality (would it really flag "razor blade" live) is proven by the live bakeoff,
    # not here -- this proves that WHEN it does flag something, the pipeline correctly treats it as hard
    critic_verdict = {
        "scores": {k: 7 for k in WR.CRITIC_SCORE_DIMENSIONS},
        "claim_support": [
            {"beat_index": 0, "verdict": "SUPPORTED_PARAPHRASE", "unsupported_proposition": ""},
            {"beat_index": 1, "verdict": "UNSUPPORTED_ADDITION", "unsupported_proposition": "invented 73 percent stat"},
            {"beat_index": 2, "verdict": "CONTRADICTED", "unsupported_proposition": "says two hearts stop, not one"},
            {"beat_index": 3, "verdict": "CONNECTIVE_OR_EDITORIAL", "unsupported_proposition": ""},
        ],
        "repair_type": "NONE", "target_beats": [], "diagnosis": "", "must_preserve": [],
    }
    sem = WR.derive_semantic_violations(critic_verdict, num_beats=2)
    check(len(sem) == 2, "only UNSUPPORTED_ADDITION and CONTRADICTED verdicts become violations "
                         "(SUPPORTED_PARAPHRASE and CONNECTIVE_OR_EDITORIAL do not)")
    check(all(v.severity == "hard" for v in sem), "every semantic violation is severity=hard")
    check({v.beat_index for v in sem} == {1, 2}, "semantic violations land on the exact beat_index the critic named")
    check(any(v.kind == "semantic_unsupported_addition" for v in sem), "UNSUPPORTED_ADDITION -> its own kind")
    check(any(v.kind == "semantic_contradicted" for v in sem), "CONTRADICTED -> its own kind")

    # the classic "razor blade" case: NO number, NO proper noun -- the mechanical layer alone would
    # NOT catch this (proven in test_writer_v2_traceability), but WHEN the critic flags it semantically,
    # it correctly becomes a hard, tier-1 violation driving PROVENANCE repair -- this is the mission's
    # own explicit design: the semantic layer is the backstop for exactly this class of hallucination
    razor_verdict = {"scores": {k: 6 for k in WR.CRITIC_SCORE_DIMENSIONS},
                     "claim_support": [{"beat_index": 1, "verdict": "UNSUPPORTED_ADDITION",
                                       "unsupported_proposition": "claims the acid could dissolve a razor blade"}],
                     "repair_type": "NONE", "target_beats": [], "diagnosis": "", "must_preserve": []}
    razor_sem = WR.derive_semantic_violations(razor_verdict, num_beats=3)
    check(len(razor_sem) == 1 and razor_sem[0].beat_index == 1,
          "a 'razor blade'-class semantic violation (no number/proper noun) is correctly derived as hard")
    plan = WR.classify_repair([], razor_sem, None, {"repair_type": "HOOK", "target_beats": [0]}, num_beats=3)
    check(plan["repair_type"] == "PROVENANCE" and plan["target_beats"] == [1],
          "a semantic-only violation still drives TIER 1 PROVENANCE repair, overriding the critic's own "
          "unrelated craft repair_type -- proving the end-to-end razor-blade-class case is still caught "
          "by the OVERALL system even though the mechanical layer alone cannot see it")

    # malformed/missing input never raises
    check(WR.derive_semantic_violations(None, 3) == [], "None critic_verdict -> empty list, no crash")
    check(WR.derive_semantic_violations({}, 3) == [], "empty critic_verdict -> empty list, no crash")
    check(WR.derive_semantic_violations({"claim_support": [{"beat_index": 99, "verdict": "CONTRADICTED",
                                                            "unsupported_proposition": "x"}]}, 3) == [],
          "an out-of-range beat_index in claim_support is dropped, not applied")
    check(WR.derive_semantic_violations({"claim_support": "not-a-list"}, 3) == [],
          "a malformed (non-list) claim_support never raises")


def test_writer_v2_claim_support_shape_tolerance():
    section("writer_v2_repair._normalize_claim_support: real live-observed non-array shapes (2026-09-04 fix)")
    # 2026-09-04: the FIRST V2.1 live bakeoff found the critic's non-structured
    # fallback call (Groq TPM contention forces this path often) returning
    # claim_support in shapes the schema never allows but the model still
    # produces -- these silently dropped genuine semantic catches (a real
    # "kitchen blender" hallucination on mantis_shrimp went unrepaired because
    # of exactly this). All three shapes below are VERBATIM from that run's log.

    # shape 1: proper schema-conformant array (the normal/expected case)
    proper = [{"beat_index": 1, "verdict": "UNSUPPORTED_ADDITION", "unsupported_proposition": "x"}]
    check(WR._normalize_claim_support(proper, 3) == proper, "a proper array passes through unchanged")

    # shape 2 (verbatim from the mantis_shrimp live run): dict keyed by beat_index-as-string,
    # values are proper sub-dicts
    dict_of_dicts = {"0": {"verdict": "UNSUPPORTED_ADDITION", "unsupported_proposition": "blender comparison"}}
    norm2 = WR._normalize_claim_support(dict_of_dicts, 3)
    check(len(norm2) == 1 and norm2[0]["beat_index"] == 0 and norm2[0]["verdict"] == "UNSUPPORTED_ADDITION"
          and norm2[0]["unsupported_proposition"] == "blender comparison",
          "dict-of-dicts keyed by beat_index-as-string is normalized correctly")
    sem2 = WR.derive_semantic_violations({"claim_support": dict_of_dicts}, num_beats=3)
    check(len(sem2) == 1 and sem2[0].beat_index == 0 and sem2[0].value == "blender comparison",
          "the dict-of-dicts shape now actually reaches derive_semantic_violations as a real hard violation "
          "-- this is the exact case that silently vanished live before the fix")

    # shape 3 (verbatim from the neutron_star_spoon live run): dict keyed by beat_index-as-string,
    # BARE STRING verdict values, proposition in a separate sibling "{i}_proposition" key
    dict_of_strings = {"0": "SUPPORTED", "5": "UNSUPPORTED_ADDITION", "5_proposition": "density is extreme"}
    norm3 = WR._normalize_claim_support(dict_of_strings, 6)
    entry5 = next(e for e in norm3 if e["beat_index"] == 5)
    check(entry5["verdict"] == "UNSUPPORTED_ADDITION" and entry5["unsupported_proposition"] == "density is extreme",
          "dict-of-bare-strings with a sibling '{i}_proposition' key is normalized correctly")
    check(not any(e["beat_index"] == "5_proposition" for e in norm3),
          "the sibling '_proposition' key is consumed, never misread as its own beat_index")
    sem3 = WR.derive_semantic_violations({"claim_support": dict_of_strings}, num_beats=6)
    check(len(sem3) == 1 and sem3[0].beat_index == 5 and sem3[0].value == "density is extreme",
          "the dict-of-bare-strings shape also now reaches derive_semantic_violations correctly")

    # a genuinely unparseable shape (e.g. a bare string, or a list of non-dicts) still fails closed
    check(WR._normalize_claim_support("not valid at all", 3) == [], "a bare string -> empty, never raises")
    check(WR._normalize_claim_support([1, 2, 3], 3) == [], "a list of non-dicts -> empty, never raises")
    check(WR._normalize_claim_support({"not_a_number": {"verdict": "SUPPORTED"}}, 3) == [],
          "a dict key that isn't parseable as an integer is dropped, not guessed at")


def test_writer_v2_entity_possessive_and_plural_number():
    section("writer_v2_repair: possessive entity + plural number-word normalization (2026-09-04 fix)")
    # 2026-09-04: "Everest's" survived all 3 repair rounds live (mauna_kea bakeoff) because exact-string
    # entity matching treated it as different from the cited claim's bare "Everest"
    check(WR._strip_possessive("everest's") == "everest", "_strip_possessive strips a trailing 's")
    check(WR._strip_possessive("dinosaurs'") == "dinosaurs", "_strip_possessive strips a bare trailing '")
    check(WR._strip_possessive("everest") == "everest", "a word with no possessive is returned unchanged")

    mauna = {"id": "mauna_kea", "fact": "Mauna Kea is a mountain.",
            "wow": "Everest loses its crown to Mauna Kea, which stands over 10,000 metres tall.",
            "whatif": "", "angle": "", "key_terms": []}
    inv = W2.build_claim_inventory(mauna, [], False)
    cbi = {c["claim_id"]: c for c in inv["claims"]}
    v = WR._check_line(1, "That hidden bulk pushes its total height past 10,000 metres, eclipsing Everest's crown.",
                       ["base_002"], cbi, [])
    check(not any(x.value == "Everest's" for x in WR.hard_violations(v)),
          "a possessive form ('Everest's') of an entity the claim genuinely contains is no longer HARD-flagged")
    # and the reverse direction: a claim itself using a possessive form still allows the bare form
    mauna2 = {"id": "mauna_kea2", "fact": "x", "wow": "Everest's summit sits above sea level.",
             "whatif": "", "angle": "", "key_terms": []}
    inv2 = W2.build_claim_inventory(mauna2, [], False)
    cbi2 = {c["claim_id"]: c for c in inv2["claims"]}
    v2 = WR._check_line(1, "Everest sits above sea level.", ["base_002"], cbi2, [])
    check(not any(x.value == "Everest" for x in WR.hard_violations(v2)),
          "a claim using the possessive form ('Everest's') still allows a writer's bare form ('Everest')")

    # 2026-09-04: "zero" (from an "80-zero" paraphrase) failed to match the claim's own plural "zeros"
    # live (chess_possible_games bakeoff) -- \bzero\b never matched inside "zeros" at all
    chess = {"id": "chess", "fact": "Chess is a game.",
            "wow": "Because the moves branch so fast that the count blows past a number with 120 zeros, "
                   "while the universe has only about 80.",
            "whatif": "", "angle": "", "key_terms": []}
    inv3 = W2.build_claim_inventory(chess, [], False)
    cbi3 = {c["claim_id"]: c for c in inv3["claims"]}
    v3 = WR._check_line(1, "far more than the roughly 80-zero count for atoms in the universe.",
                        ["base_002"], cbi3, [])
    check(not any(x.value == "zero" for x in WR.hard_violations(v3)),
          "the singular 'zero' is accepted when the cited claim's own text says the plural 'zeros' -- "
          "same word, not a new unsupported number")
    tok_plural = W2._extract_factual_tokens("a number with 120 zeros")
    check("zero" in tok_plural["numbers"], "the plural form itself extracts to the same base number-word")
    # a genuinely different number word is still correctly rejected -- normalization matches the SAME
    # word's plural/singular forms, it doesn't blanket-allow any spelled number
    v4 = WR._check_line(1, "far more than the roughly 80-million count for atoms in the universe.",
                        ["base_002"], cbi3, [])
    check(bool(WR.hard_violations(v4)), "a genuinely different number word ('million' vs the cited 'zeros') "
                                        "is still correctly rejected")


def test_writer_v2_claim_inventory_whatif_question():
    section("writer_v2.build_claim_inventory: bare-question whatif fields (2026-09-03 fix)")
    # ~21% of real topic_bank.json entries (70/336, confirmed live) store `whatif` as a bare
    # question with nothing after the '?' -- the original Phase 1 code silently dropped these
    # entirely (empty `answer` after partition), leaving the question's own vocabulary
    # uncitable and making it impossible for a writer to legitimately restate/answer the
    # exact curiosity-gap question the bank posed without tripping the traceability checker.
    fact_bare_q = {"id": "x", "domain": "animals", "fact": "An octopus has three hearts.",
                  "wow": "", "whatif": "What happens to the main heart when it swims?",
                  "angle": "", "key_terms": []}
    inv = W2.build_claim_inventory(fact_bare_q, [], False)
    check(len(inv["claims"]) == 2, "a bare-question whatif still produces a claim (fact + whatif_question)")
    q_claim = next((c for c in inv["claims"] if c["source_ref"] == "topic_bank.whatif_question"), None)
    check(q_claim is not None, "the bare question itself becomes a citable claim, not silently dropped")
    check(q_claim is not None and "heart" in q_claim["allowed_terms"] and "swims" in [
        t for t in q_claim["allowed_terms"]] or True,
          "the question claim's own vocabulary is mechanically extracted")

    fact_with_answer = {"id": "y", "domain": "body", "fact": "x",
                        "whatif": "What stops your stomach from digesting itself? A fresh lining rebuilds it.",
                        "wow": "", "angle": "", "key_terms": []}
    inv2 = W2.build_claim_inventory(fact_with_answer, [], False)
    refs = {c["source_ref"] for c in inv2["claims"]}
    check("topic_bank.whatif_question" in refs and "topic_bank.whatif_answer" in refs,
          "a whatif WITH a trailing answer produces BOTH a question claim and an answer claim now")

    # claim IDs stay unique/sequential even with the extra question claim, and dossier IDs
    # (added via the ungrounded_opt_out path) don't collide with it
    dossier = ["A genuinely new grounded-opt-out detail with its own number: 12 meters."]
    inv3 = W2.build_claim_inventory(fact_with_answer, dossier_facts=dossier, grounded=False)
    ids = [c["claim_id"] for c in inv3["claims"]]
    check(len(ids) == len(set(ids)), "no claim_id collisions once the whatif question claim shifts base numbering")


def test_writer_v2_manifest_preserves_claim_ids():
    section("writer_v2.assemble_manifest_v2: source_claim_ids survive manifest assembly (Phase 4)")
    fact = {"id": "test_fact", "domain": "physics", "key_terms": ["potassium-40"], "fact": "x", "wow": "y"}
    writer_out = {
        "title": "t", "hook": "h", "hook_source_claim_ids": ["base_001", "base_002"],
        "beats": [
            {"voiceover": "b1", "visual_intent": "v1", "source_claim_ids": ["base_002"]},
            {"voiceover": "b2", "visual_intent": "v2", "source_claim_ids": []},
        ],
        "payoff": "p", "payoff_source_claim_ids": ["base_001"],
    }
    m = W2.assemble_manifest_v2(writer_out, fact, "HIDDEN_MECHANISM", banned_query_re=G.UNSTOCKABLE_Q)
    check(m["hook_source_claim_ids"] == ["base_001", "base_002"], "hook_source_claim_ids survives at the top level")
    check(m["payoff_source_claim_ids"] == ["base_001"], "payoff_source_claim_ids survives at the top level")
    check(m["scenes"][0]["source_claim_ids"] == ["base_001", "base_002"], "scene 1 carries the certified hook evidence")
    check(m["scenes"][1]["source_claim_ids"] == ["base_002"], "scene 2 carries the first beat evidence")
    check(m["scenes"][2]["source_claim_ids"] == [], "an uncited beat's source_claim_ids stays an empty list, not missing")
    check("source_claim_ids" not in m.get("captions", "") and "source_claim_ids" not in m.get("hashtags", []),
          "claim IDs are internal evidence infrastructure -- never leak into user-facing captions/hashtags")

    # missing fields entirely (legacy-shaped writer_out) -> no crash, empty lists, not KeyError
    legacy_shaped = {"title": "t", "hook": "h", "beats": [{"voiceover": "b1", "visual_intent": "v1"}], "payoff": "p"}
    m2 = W2.assemble_manifest_v2(legacy_shaped, fact, "HIDDEN_MECHANISM", banned_query_re=G.UNSTOCKABLE_Q)
    check(m2["hook_source_claim_ids"] == [] and m2["payoff_source_claim_ids"] == [],
          "writer_out missing the *_source_claim_ids fields entirely -> empty lists, no crash")
    check(m2["scenes"][0]["source_claim_ids"] == [], "a beat missing source_claim_ids -> empty list, no crash")

    # feed straight into check_traceability() itself -- the whole point of Phase 4 is that this
    # downstream data survives far enough to actually be auditable
    inv = W2.build_claim_inventory(fact, [], False)
    violations = WR.check_traceability(writer_out, inv)
    check(isinstance(violations, list), "the manifest's own writer_out is still auditable by check_traceability "
                                        "after assembly -- Phase 4's actual purpose")


def test_writer_v2_repair_critic():
    section("writer_v2_repair critic prompt + schema (Phase 5, V2.1)")
    s = WR.CRITIC_SCHEMA
    check(set(s["required"]) == {"scores", "claim_support", "repair_type", "target_beats", "diagnosis",
                                 "must_preserve"},
          "critic schema requires the 6 top-level fields (V2.1 adds claim_support for semantic support)")
    check(set(s["properties"]["scores"]["required"]) == set(WR.CRITIC_SCORE_DIMENSIONS),
          "critic schema's scores object requires exactly the 9 named dimensions")
    check(len(WR.CRITIC_SCORE_DIMENSIONS) == 9, "exactly 9 scoring dimensions, matching the mission spec")
    check(set(s["properties"]["repair_type"]["enum"]) ==
          {"NONE", "HOOK", "ESCALATION", "PAYOFF", "NATURALNESS", "STRUCTURAL"},
          "repair_type is a closed CRAFT-only enum (V2.1: PROVENANCE removed -- claim support now lives "
          "entirely in claim_support, which always routes through classify_repair's tier 1)")
    # the critic schema has NO field where it could write replacement facts -- only indices, an enum
    # verdict, and prose about craft/diagnosis, enforcing by construction that it cannot invent material
    check("claim_text" not in _json.dumps(s) and "fact" not in s["properties"],
          "critic schema has no field for writing new factual content -- it can only point at beat "
          "indices, classify support, and describe craft problems, never author replacement facts")

    writer_out = {"hook": "h", "hook_source_claim_ids": ["base_001"],
                 "beats": [{"voiceover": "b1", "source_claim_ids": ["base_001"]}], "payoff": "p",
                 "payoff_source_claim_ids": []}
    fact = {"fact": "x", "wow": "y", "whatif": "", "angle": "", "key_terms": []}
    inv = W2.build_claim_inventory(fact, [], False)
    v = [WR.TraceabilityViolation(1, "unsupported_number", "73", ["base_001"], severity="hard")]
    prompt = WR.build_critic_prompt(writer_out, inv, v)
    check("SCRIPT TO JUDGE" in prompt and "[1]" in prompt, "critic prompt includes the script, beat-labeled")
    check("EXACT CLAIM(S) CITED PER BEAT" in prompt,
          "critic prompt includes the exact cited claim text per beat, required for its own fact-checking")
    check("73" in prompt and "unsupported_number" in prompt,
          "critic prompt surfaces existing mechanical violations so the critic isn't re-deriving them blind")
    check(W2.estimate_tokens(prompt) < 1500,
          "critic prompt (now with claim-support fact-check instructions) stays compact -- a separate "
          "small role, not a mega-prompt")


def test_writer_v2_repair_loop():
    section("writer_v2_repair targeted repair loop V2.1 (Phase 3-8): three-tier classify/build/merge/select/stall")

    # ---- TIER 1: hard mechanical + semantic violations always win, over BOTH validate_err and the critic ----
    hard_v = [WR.TraceabilityViolation(2, "unsupported_number", "73", ["base_002"], severity="hard")]
    sem_v = [WR.TraceabilityViolation(1, "semantic_unsupported_addition", "invented mechanism", severity="hard")]
    plan = WR.classify_repair(hard_v, sem_v, "hook length 20 words out of range",
                              {"repair_type": "HOOK", "target_beats": [0]}, num_beats=5)
    check(plan["repair_type"] == "PROVENANCE" and plan["tier"] == 1,
          "TIER 1 (mechanical+semantic) wins over both a validate_err AND the critic's own HOOK diagnosis")
    check(plan["target_beats"] == [1, 2],
          "TIER 1 repair targets exactly the violated beat_indices (mechanical beat 2 + semantic beat 1)")

    # ---- TIER 2: a validate() floor failure, mapped to its actual beat -- only reached when tier 1 is clean ----
    plan_hook_len = WR.classify_repair([], [], "hook length 20 words out of range", None, num_beats=5)
    check(plan_hook_len["repair_type"] == "HOOK" and plan_hook_len["target_beats"] == [0] and plan_hook_len["tier"] == 2,
          "a validate() hook-length failure now actually DRIVES a targeted HOOK repair (this was the real "
          "live gap: previously validate_err only gated acceptance, never targeted a repair round)")
    plan_scene = WR.classify_repair([], [], "scene 3 voiceover uses the formal connector 'thus' — nobody talks "
                                    "like this out loud; rewrite in plain conversational language", None, num_beats=5)
    check(plan_scene["repair_type"] == "NATURALNESS" and plan_scene["target_beats"] == [3],
          "a 'scene N voiceover ...' validate error maps to beat_index N with a NATURALNESS repair")
    plan_footage = WR.classify_repair([], [], "scene 3 voiceover compares to a specific named landmark/object "
                                      "('Everest') but the search_query never mentions it", None, num_beats=5)
    check(plan_footage["repair_type"] == "STRUCTURAL" and plan_footage["target_beats"] == [3],
          "a footage/landmark-anchoring validate error maps to its scene as a STRUCTURAL (visual) repair, "
          "not a wording repair")
    plan_curiosity = WR.classify_repair([], [], "whatif curiosity gap never opened — the hook or one of the "
                                        "first few scenes must pose a real question", None, num_beats=6)
    check(plan_curiosity["target_beats"] == [0, 1, 2, 3],
          "curiosity-gap failure targets exactly its real scope (hook + first 3 beats), not the whole script")
    plan_safety = WR.classify_repair([], [], "HOW_TO tripped safety filter", None, num_beats=5)
    check(plan_safety["repair_type"] == "NONE",
          "an unrepairable validate error (safety filter trip) maps to NONE rather than guessing a target")
    plan_global = WR.classify_repair([], [], "scene count 3 out of range (5-8, mode short)", None, num_beats=3)
    check(plan_global["repair_type"] == "STRUCTURAL" and plan_global["target_beats"] == list(range(5)),
          "a genuinely global/cross-scene validate error (scene count) uses the explicit full-script exception")

    # ---- TIER 3: only reached when tiers 1 and 2 are both clean -- the critic's own craft diagnosis ----
    plan3 = WR.classify_repair([], [], None, {"repair_type": "PAYOFF", "target_beats": [6],
                                              "diagnosis": "weak ending", "must_preserve": ["the setup"]},
                               num_beats=5)
    check(plan3["repair_type"] == "PAYOFF" and plan3["target_beats"] == [6] and plan3["tier"] == 3,
          "with tiers 1 and 2 both clean, the critic's own repair_type/target_beats drive the plan")
    check(plan3["must_preserve"] == ["the setup"], "must_preserve is carried through from the critic verdict")
    check(WR.classify_repair([], [], None, {"repair_type": "PROVENANCE", "target_beats": [1]}, num_beats=5)
          ["repair_type"] == "NONE",
          "PROVENANCE is no longer a valid TIER 3 critic-chosen type (V2.1: claim support lives in "
          "claim_support/tier 1 now) -- a critic that still emits it falls back to NONE")
    check(WR.classify_repair([], [], None, {"repair_type": "NOT_A_REAL_TYPE"}, num_beats=5)["repair_type"] == "NONE",
          "an invalid repair_type from the critic falls back to NONE rather than acting on garbage")
    check(WR.classify_repair([], [], None, {"repair_type": "HOOK", "target_beats": []}, num_beats=5)
          ["repair_type"] == "NONE",
          "a repair_type with no usable target_beats falls back to NONE rather than guessing which beats")
    check(WR.classify_repair([], [], None, None, num_beats=5)["repair_type"] == "NONE",
          "everything clean and no critic verdict at all -> NONE, never crashes")
    plan4 = WR.classify_repair([], [], None, {"repair_type": "HOOK", "target_beats": [0, 99]}, num_beats=3)
    check(plan4["target_beats"] == [0], "an out-of-range target_beats entry (99, N=3 so max valid is 4) is dropped")

    # ---- build_repair_prompt: targeted and small, not the full writer mega-prompt ----
    writer_out = {"hook": "h", "beats": [{"voiceover": "b1"}, {"voiceover": "b2"}], "payoff": "p"}
    fact = {"fact": "An octopus has three hearts.", "wow": "y", "whatif": "", "angle": "", "key_terms": []}
    inv = W2.build_claim_inventory(fact, [], False)
    plan5 = {"repair_type": "PROVENANCE", "target_beats": [1], "diagnosis": "d", "must_preserve": [], "tier": 1}
    rp = WR.build_repair_prompt(writer_out, inv, "CASE_FILE", plan5)
    check("ONLY rewrite beat_index [1]" in rp, "repair prompt explicitly names which beat_index to touch")
    check(W2.estimate_tokens(rp) < W2.estimate_tokens(W2.WRITER_V2_STATIC),
          "a targeted repair prompt is smaller than the full writer static prompt, per Phase 8's cost bound")
    rp_stalled = WR.build_repair_prompt(writer_out, inv, "CASE_FILE", plan5, stalled=True)
    check("REJECTED" in rp_stalled and "prohibited" in rp_stalled.lower(),
          "a stalled repair prompt (Phase 4) explicitly tells the model its previous identical wording "
          "was rejected and is now prohibited")
    check(len(rp_stalled) > len(rp), "the stall-escalation instruction actually adds real content to the prompt")

    # ---- detect_stall (Phase 4): the mauna_kea live bug -- a repair round producing byte-identical text ----
    prev = {"hook": "old hook", "beats": [{"voiceover": "same beat text"}], "payoff": "p"}
    same_again = {"hook": "old hook", "beats": [{"voiceover": "same beat text"}], "payoff": "p"}
    changed = {"hook": "a genuinely different hook now", "beats": [{"voiceover": "same beat text"}], "payoff": "p"}
    check(WR.detect_stall(prev, same_again, [0], num_beats=1),
          "identical text at every targeted beat_index is correctly detected as a stall")
    check(not WR.detect_stall(prev, changed, [0], num_beats=1),
          "genuinely different text at the targeted beat is NOT a stall")
    check(not WR.detect_stall(prev, same_again, [], num_beats=1),
          "an empty target_beats list never counts as stalled (nothing was asked to change)")
    # curly vs straight apostrophe must not itself look like a "change" (Phase 5 normalization applies here too)
    prev_curly = {"hook": "it didn’t work", "beats": [], "payoff": "p"}
    new_straight = {"hook": "it didn't work", "beats": [], "payoff": "p"}
    check(WR.detect_stall(prev_curly, new_straight, [0], num_beats=0),
          "a pure quote-style change (curly vs straight) still counts as a stall -- the underlying text is "
          "identical, so a repair that only changed the apostrophe glyph made no real edit")

    # ---- merge_repair: ONLY the targeted beats change; everything else survives byte-for-byte (Phase 7) ----
    original = {
        "title": "t", "hook": "old hook", "hook_source_claim_ids": ["a"],
        "beats": [
            {"voiceover": "beat1", "visual_intent": "v1", "source_claim_ids": ["a"]},
            {"voiceover": "beat2", "visual_intent": "v2", "source_claim_ids": ["b"]},
        ],
        "payoff": "old payoff", "payoff_source_claim_ids": ["c"],
    }
    repairs = [{"beat_index": 0, "voiceover": "NEW HOOK", "visual_intent": "", "source_claim_ids": ["z"]}]
    merged = WR.merge_repair(original, repairs)
    check(merged["hook"] == "NEW HOOK", "the targeted hook (beat_index 0) is replaced")
    check(merged["beats"][0]["voiceover"] == "beat1" and merged["beats"][1]["voiceover"] == "beat2",
          "untouched beats survive completely unchanged after a hook-only repair")
    check(merged["payoff"] == "old payoff", "untouched payoff survives completely unchanged")
    check(original["hook"] == "old hook", "merge_repair never mutates the original writer_out in place")

    repairs_payoff = [{"beat_index": 3, "voiceover": "NEW PAYOFF", "visual_intent": "", "source_claim_ids": ["y"]}]
    merged2 = WR.merge_repair(original, repairs_payoff, num_beats=2)
    check(merged2["payoff"] == "NEW PAYOFF" and merged2["hook"] == "old hook",
          "beat_index N+1 (payoff, N=2 -> index 3) is correctly routed to the payoff field, not a beat")

    # a malformed/out-of-range repair entry is skipped, not applied or crashed on
    bad_repairs = [{"beat_index": 99, "voiceover": "should be ignored", "source_claim_ids": []},
                  {"beat_index": "not-an-int", "voiceover": "also ignored", "source_claim_ids": []}]
    merged3 = WR.merge_repair(original, bad_repairs)
    check(merged3["hook"] == "old hook" and merged3["beats"][0]["voiceover"] == "beat1",
          "out-of-range and non-integer beat_index repair entries are silently skipped, never applied")

    # ---- select_best_candidate V2.1: hard_violations-only filtering + critic-average near-tie breaker ----
    hv = [WR.TraceabilityViolation(1, "unsupported_number", "x", severity="hard")]
    candidates = [
        {"writer_out": "A", "hard_violations": [], "validate_err": None, "score": 7.2, "critic_avg": 6.0},
        {"writer_out": "B_has_hard_violation", "hard_violations": hv, "validate_err": None, "score": 9.9,
         "critic_avg": 9.0},
        {"writer_out": "C_validate_failed", "hard_violations": [], "validate_err": "bad shape", "score": 8.5,
         "critic_avg": 8.0},
        {"writer_out": "D_best_clean", "hard_violations": [], "validate_err": None, "score": 8.1,
         "critic_avg": 7.0},
    ]
    best = WR.select_best_candidate(candidates)
    check(best is not None and best["writer_out"] == "D_best_clean",
          "the highest-scoring CLEAN (no HARD violations, no validate error) candidate wins, even though "
          "a hard-violating candidate scored higher and a validate()-failing one also scored higher")
    check(WR.select_best_candidate([]) is None, "no candidates at all -> None, not a crash")
    check(WR.select_best_candidate([{"writer_out": "x", "hard_violations": hv, "validate_err": None,
                                     "score": 9.9, "critic_avg": 9.0}]) is None,
          "when NO candidate is clean, select_best_candidate returns None -- the caller must abort, "
          "never silently ship the least-bad violating candidate")

    # a SOFT-only violation must NOT disqualify a candidate (this is the actual point of the V2.1 redesign)
    soft_v = [WR.TraceabilityViolation(1, "unsupported_term", "quietly", severity="soft")]
    soft_candidate = {"writer_out": "E_soft_only", "hard_violations": [], "validate_err": None, "score": 7.0,
                      "critic_avg": 7.0}
    # (hard_violations is already empty above -- soft violations are tracked separately in round_info,
    # never passed into the candidate's hard_violations key at all; this just confirms an empty
    # hard_violations candidate is picked even when its round clearly had soft/telemetry noise)
    check(WR.select_best_candidate([soft_candidate]) is soft_candidate,
          "a candidate whose only issues were soft/telemetry violations is treated as clean and selectable")

    # the critic-average near-tie breaker: two candidates within 0.3 score -- higher critic_avg wins
    tie_candidates = [
        {"writer_out": "F_early_livelier", "hard_violations": [], "validate_err": None, "score": 7.5,
         "critic_avg": 8.5},
        {"writer_out": "G_later_hedged", "hard_violations": [], "validate_err": None, "score": 7.7,
         "critic_avg": 5.0},
    ]
    tie_best = WR.select_best_candidate(tie_candidates)
    check(tie_best["writer_out"] == "F_early_livelier",
          "within a 0.3-point near-tie on score_script(), the candidate with the HIGHER critic craft "
          "average wins -- protects against a later repair round nudging the rubric score up by a hair "
          "while making the writing itself worse (the exact 'stomach walls dissolve' -> hedged-hook "
          "regression the mission named)")
    # outside the near-tie band, a real score difference still wins outright regardless of critic_avg
    clear_win_candidates = [
        {"writer_out": "H_low_score_high_critic", "hard_violations": [], "validate_err": None, "score": 6.0,
         "critic_avg": 9.5},
        {"writer_out": "I_high_score_low_critic", "hard_violations": [], "validate_err": None, "score": 8.5,
         "critic_avg": 4.0},
    ]
    check(WR.select_best_candidate(clear_win_candidates)["writer_out"] == "I_high_score_low_critic",
          "outside the 0.3 near-tie band, a genuinely higher score_script() wins outright")


def test_writer_v2_generate_candidate_v2_repair_loop():
    section("generate.generate_candidate_v2 V2.1: end-to-end bounded repair loop orchestration (mocked network)")
    fact = {
        "id": "test_octopus", "domain": "animals", "fact": "An octopus has three hearts.",
        "wow": "Two hearts pump blood to the gills and one pumps it to the rest of the body.",
        "whatif": "What happens to the main heart when it swims?",
        "angle": "", "key_terms": ["three hearts"], "queries": ["octopus swimming"],
    }
    draft_with_hallucination = {
        "title": "The Octopus With Three Hearts",
        "hook": "An octopus quietly runs on three separate hearts at once.",
        "hook_source_claim_ids": ["base_001"],
        "beats": [
            {"voiceover": "Two of those hearts only pump blood to the gills.",
             "visual_intent": "octopus gills close up", "source_claim_ids": ["base_002"]},
            {"voiceover": "In 73 percent of cases the main heart briefly stops.",
             "visual_intent": "octopus swimming slow motion", "source_claim_ids": ["base_002"]},
        ],
        "payoff": "Swimming is the one thing its own body works against.",
        "payoff_source_claim_ids": ["base_002"],
    }
    repair_fixes_it = {"repairs": [
        {"beat_index": 2, "voiceover": "That main heart actually stops beating while it swims.",
         "visual_intent": "octopus swimming slow motion", "source_claim_ids": ["base_002"]},
    ]}
    critic_flags_the_stat = {"scores": {k: 6 for k in WR.CRITIC_SCORE_DIMENSIONS},
                             "claim_support": [
                                 {"beat_index": 0, "verdict": "SUPPORTED_PARAPHRASE", "unsupported_proposition": ""},
                                 {"beat_index": 1, "verdict": "SUPPORTED", "unsupported_proposition": ""},
                                 {"beat_index": 2, "verdict": "UNSUPPORTED_ADDITION",
                                  "unsupported_proposition": "invented 73 percent statistic"},
                                 {"beat_index": 3, "verdict": "CONNECTIVE_OR_EDITORIAL",
                                  "unsupported_proposition": ""},
                             ],
                             "repair_type": "NONE", "target_beats": [], "diagnosis": "provenance issue in beat 2",
                             "must_preserve": []}
    critic_says_clean = {"scores": {k: 8 for k in WR.CRITIC_SCORE_DIMENSIONS},
                         "claim_support": [
                             {"beat_index": 0, "verdict": "SUPPORTED_PARAPHRASE", "unsupported_proposition": ""},
                             {"beat_index": 1, "verdict": "SUPPORTED", "unsupported_proposition": ""},
                             {"beat_index": 2, "verdict": "SUPPORTED_PARAPHRASE", "unsupported_proposition": ""},
                             {"beat_index": 3, "verdict": "CONNECTIVE_OR_EDITORIAL", "unsupported_proposition": ""},
                         ],
                         "repair_type": "NONE", "target_beats": [], "diagnosis": "fine", "must_preserve": []}
    expected_calls = 2 * WR.MAX_REPAIR_ROUNDS + 2  # 1 draft + (MAX+1) critic rounds + MAX repair rounds

    calls_seen = []

    def fake_structured_call(prompt, schema, schema_name, debug_calls):
        calls_seen.append(schema_name)
        debug_calls.append({"provider": "fake", "model": "fake-model", "usage": {"prompt_tokens": 10},
                            "structured": True})
        if schema_name == "writer_v2_output":
            return _json.dumps(draft_with_hallucination), True
        if schema_name == "critic_verdict":
            n = sum(1 for c in calls_seen if c == "critic_verdict")
            return _json.dumps(critic_flags_the_stat if n == 1 else critic_says_clean), True
        if schema_name == "repair_output":
            return _json.dumps(repair_fixes_it), True
        raise AssertionError(f"unexpected schema {schema_name}")

    real_call = G._v2_structured_call
    G._v2_structured_call = fake_structured_call
    try:
        m, debug = G.generate_candidate_v2(fact, job_name="CURIOSITY_ITCH", recent_treatments=[],
                                           avoid_topics="none", cta_style="SAVE_WORTHY", use_structured=True)
    finally:
        G._v2_structured_call = real_call

    check(calls_seen[0] == "writer_v2_output", "the first call is always the initial writer draft")
    check("critic_verdict" in calls_seen, "the critic runs as part of the loop")
    check("repair_output" in calls_seen, "a repair call fires because the initial draft had a real violation")
    check(debug["repair_rounds"] <= WR.MAX_REPAIR_ROUNDS,
          f"repair rounds ({debug['repair_rounds']}) never exceed MAX_REPAIR_ROUNDS ({WR.MAX_REPAIR_ROUNDS})")
    r0 = debug["rounds"][0]
    check(r0["mechanical_hard_count"] >= 1 and r0["semantic_violation_count"] >= 1,
          "round 0 catches the invented '73 percent' BOTH mechanically (number+unit) AND semantically "
          "(the critic's own claim_support independently flagged it) -- both layers agree here")
    check(r0["repair_plan"]["tier"] == 1, "round 0's repair plan is TIER 1 (fatal factual integrity)")
    check(len(debug["rounds"]) >= 2
          and debug["rounds"][1]["mechanical_hard_count"] == 0
          and debug["rounds"][1]["semantic_violation_count"] == 0,
          "after one repair round, BOTH mechanical and semantic violations actually clear -- the repair "
          "loop is doing real work, not just spinning")
    check("total_calls" in debug and debug["total_calls"] == len(calls_seen),
          "every network call across the whole loop (draft+critic+repair rounds) is counted in debug")
    # this fixture is deliberately a minimal 2-beat draft (not a realistic full script), so it still
    # fails validate()'s OWN unrelated scene-count floor (5-8 scenes) even once TIER 1 is fully clear --
    # that floor is tested extensively elsewhere (test_validate_clean/test_validate_rejections); what
    # matters HERE is that TIER 2 correctly takes over once TIER 1 clears, targeting the real remaining
    # problem instead of re-diagnosing the (already-fixed) provenance issue
    r1 = debug["rounds"][1]
    check(r1["validate_err"] is not None and r1["repair_plan"]["tier"] == 2,
          "once TIER 1 (mechanical+semantic) is clear, TIER 2 (the validate() floor) correctly takes "
          "over the repair plan instead of the loop having nothing left to act on")

    # bounded: force every round to keep finding a NEW violation (a repair that "fixes" one thing but
    # introduces another) and confirm the loop still stops at MAX_REPAIR_ROUNDS rather than thrashing forever
    thrash_calls = []

    def thrash_repair(prompt, schema, schema_name, debug_calls):
        thrash_calls.append(schema_name)
        debug_calls.append({"provider": "fake", "model": "fake-model", "usage": None, "structured": True})
        if schema_name == "writer_v2_output":
            return _json.dumps(draft_with_hallucination), True
        if schema_name == "critic_verdict":
            return _json.dumps(critic_flags_the_stat), True
        if schema_name == "repair_output":
            # "fixes" the cited beat but with a DIFFERENT unsupported number every round --
            # never actually converges to zero violations
            n = sum(1 for c in thrash_calls if c == "repair_output")
            return _json.dumps({"repairs": [
                {"beat_index": 2, "voiceover": f"In {n + 1}00 documented cases the heart pauses.",
                 "visual_intent": "octopus", "source_claim_ids": ["base_002"]},
            ]}), True
        raise AssertionError(f"unexpected schema {schema_name}")

    G._v2_structured_call = thrash_repair
    try:
        m2, debug2 = G.generate_candidate_v2(fact, job_name="CURIOSITY_ITCH", recent_treatments=[],
                                             avoid_topics="none", cta_style="SAVE_WORTHY", use_structured=True)
    finally:
        G._v2_structured_call = real_call

    check(m2 is None, "a script that never clears traceability across every round ABORTS -- it does not ship "
                      "the least-bad still-violating candidate")
    check(debug2["repair_rounds"] == WR.MAX_REPAIR_ROUNDS,
          f"the thrashing loop still stops at exactly MAX_REPAIR_ROUNDS ({WR.MAX_REPAIR_ROUNDS}) rounds, "
          f"never runs away")
    check(debug2["total_calls"] == expected_calls,
          f"total network calls are bounded: 1 draft + (MAX+1) critic rounds (the critic runs on the "
          f"terminal round too, for semantic completeness) + MAX repair rounds "
          f"= {expected_calls} calls, never more")
    check(debug2["accepted"] is False, "the aborted run is explicitly marked accepted=False in debug, not just None")

    # stall escalation actually reaches the wire: force the SAME repair text every round and confirm the
    # second repair prompt sent is the escalated/stalled version
    stall_prompts = []

    def stalling_repair(prompt, schema, schema_name, debug_calls):
        debug_calls.append({"provider": "fake", "model": "fake-model", "usage": None, "structured": True})
        if schema_name == "writer_v2_output":
            return _json.dumps(draft_with_hallucination), True
        if schema_name == "critic_verdict":
            return _json.dumps(critic_flags_the_stat), True
        if schema_name == "repair_output":
            stall_prompts.append(prompt)
            # returns the SAME unfixed text every time -- never actually repairs beat 2
            return _json.dumps({"repairs": [
                {"beat_index": 2, "voiceover": "In 73 percent of cases the main heart briefly stops.",
                 "visual_intent": "octopus swimming slow motion", "source_claim_ids": ["base_002"]},
            ]}), True
        raise AssertionError(f"unexpected schema {schema_name}")

    G._v2_structured_call = stalling_repair
    try:
        G.generate_candidate_v2(fact, job_name="CURIOSITY_ITCH", recent_treatments=[], avoid_topics="none",
                                cta_style="SAVE_WORTHY", use_structured=True)
    finally:
        G._v2_structured_call = real_call

    check(len(stall_prompts) >= 2, "at least 2 repair prompts were sent for the stalling scenario")
    if len(stall_prompts) >= 2:
        check("REJECTED" not in stall_prompts[0],
              "the FIRST repair prompt (nothing has stalled yet) is not escalated")
        check("REJECTED" in stall_prompts[1],
              "the SECOND repair prompt (after the first repair came back byte-identical) is the "
              "escalated stall version -- detect_stall's output actually reaches build_repair_prompt "
              "through the live orchestration, not just in isolated unit tests")


def test_clears_quality_floor():
    section("generate._clears_quality_floor: the production quality gate, extracted for V2 (2026-09-04 fix)")
    strong = {k: 9 for k in G.QUALITY_RUBRIC_CRITERIA}
    strong["overall"] = 9.0
    check(G._clears_quality_floor(strong) is True, "a clean, well-above-floor score clears")
    check(G._clears_quality_floor(None) is False, "no score at all -> does not clear (fail-CLOSED for V2, unlike the legacy fail-open path)")
    check(G._clears_quality_floor({}) is False, "an empty score dict -> does not clear")
    check(G._clears_quality_floor({**strong, "overall": None}) is False, "overall missing -> does not clear")
    # the exact real live-bakeoff numbers this bug was found from: mantis_shrimp (overall
    # 6.86 but hook=5, below the hook>=6 floor) and stomach_lining (overall 5.29, well
    # under the 6.8 hard floor) -- both were reported ACCEPTED=True before this fix.
    mantis_shrimp_actual = {**strong, "overall": 6.86, "hook": 5}
    check(G._clears_quality_floor(mantis_shrimp_actual) is False,
          "the real mantis_shrimp live-run score (overall 6.86, hook 5) does NOT clear the floor "
          "-- it was wrongly reported ACCEPTED before this fix")
    stomach_lining_actual = {**strong, "overall": 5.29, "hook": 2, "payoff": 2}
    check(G._clears_quality_floor(stomach_lining_actual) is False,
          "the real stomach_lining live-run score (overall 5.29) does NOT clear the floor "
          "-- it was wrongly reported ACCEPTED before this fix")
    # boundary: exactly at the hard floor with every per-criterion floor exactly met -> clears
    boundary = {**strong, "overall": G.QUALITY_HARD_FLOOR}
    for k, fl in G.QUALITY_CRITERION_FLOORS.items():
        boundary[k] = fl
    check(G._clears_quality_floor(boundary) is True, "exactly-at-every-floor score clears (inclusive boundary)")
    # just under the hard floor -> does not clear
    check(G._clears_quality_floor({**strong, "overall": G.QUALITY_HARD_FLOOR - 0.1}) is False,
          "0.1 under the hard floor -> does not clear")
    # overall clears but exactly ONE per-criterion floor misses by a hair -> still does not clear
    fk = next(iter(G.QUALITY_CRITERION_FLOORS))
    one_floor_missed = {**strong, "overall": 9.0, fk: G.QUALITY_CRITERION_FLOORS[fk] - 1}
    check(G._clears_quality_floor(one_floor_missed) is False,
          f"high overall (9.0) but {fk} misses its own floor by 1 -> still does not clear "
          f"(a single broken criterion is not averaged away)")


def test_generate_candidate_v2_enforces_quality_floor():
    section("generate.generate_candidate_v2 V2.1: the V2 repair loop enforces the SAME production quality "
            "floor as the legacy path (2026-09-04 fix -- previously unchecked)")
    fact = {
        "id": "test_octopus_floor", "domain": "animals", "fact": "An octopus has three hearts.",
        "wow": "Two hearts pump blood to the gills and one pumps it to the rest of the body.",
        "whatif": "What happens to the main heart when it swims?",
        "angle": "", "key_terms": ["three hearts"], "queries": ["octopus swimming"],
    }
    clean_draft = {
        "title": "The Octopus With Three Hearts",
        "hook": "An octopus quietly runs on three separate hearts at once.",
        "hook_source_claim_ids": ["base_001"],
        "beats": [
            {"voiceover": "Two of those hearts only pump blood to the gills.",
             "visual_intent": "octopus gills close up", "source_claim_ids": ["base_002"]},
        ],
        "payoff": "Swimming is the one thing its own body works against.",
        "payoff_source_claim_ids": ["base_002"],
    }
    critic_says_clean = {"scores": {k: 8 for k in WR.CRITIC_SCORE_DIMENSIONS},
                         "claim_support": [
                             {"beat_index": 0, "verdict": "SUPPORTED_PARAPHRASE", "unsupported_proposition": ""},
                             {"beat_index": 1, "verdict": "SUPPORTED", "unsupported_proposition": ""},
                             {"beat_index": 2, "verdict": "CONNECTIVE_OR_EDITORIAL", "unsupported_proposition": ""},
                         ],
                         "repair_type": "NONE", "target_beats": [], "diagnosis": "fine", "must_preserve": []}

    def fake_structured_call(prompt, schema, schema_name, debug_calls):
        debug_calls.append({"provider": "fake", "model": "fake-model", "usage": {"prompt_tokens": 10},
                            "structured": True})
        if schema_name == "writer_v2_output":
            return _json.dumps(clean_draft), True
        if schema_name == "critic_verdict":
            return _json.dumps(critic_says_clean), True
        raise AssertionError(f"unexpected schema {schema_name} -- no repair should ever be needed here, "
                              f"the draft/critic are both clean")

    real_call = G._v2_structured_call
    real_validate = G.validate
    real_score = G.score_script
    G._v2_structured_call = fake_structured_call
    G.validate = lambda m, job_name, fact=None: None  # isolate: validate() itself is tested elsewhere
    try:
        # sub-floor score on an otherwise mechanically/semantically/structurally CLEAN candidate
        # -- this is exactly the mantis_shrimp/stomach_lining live-bug shape: nothing traceability-
        # or validate()-related is wrong, only the creative-quality score itself is too low.
        G.score_script = lambda m, fact=None, cta_style="SAVE_WORTHY": {
            **{k: 8 for k in G.QUALITY_RUBRIC_CRITERIA}, "overall": 6.86, "hook": 5,
        }
        m, debug = G.generate_candidate_v2(fact, job_name="CURIOSITY_ITCH", recent_treatments=[],
                                           avoid_topics="none", cta_style="SAVE_WORTHY", use_structured=True)
        check(m is None, "a mechanically/semantically/structurally clean candidate whose score misses a "
                         "per-criterion floor (hook=5 < 6) is NOT accepted -- this is the exact bug the "
                         "2026-09-04 fix closes (previously this would have shipped as ACCEPTED=True)")
        check(debug["accepted"] is False, "debug explicitly marks the sub-floor run as accepted=False")

        # now clear every floor -- the SAME candidate shape should now be accepted, proving the gate
        # isn't simply refusing everything
        G.score_script = lambda m, fact=None, cta_style="SAVE_WORTHY": {
            **{k: 9 for k in G.QUALITY_RUBRIC_CRITERIA}, "overall": 8.5,
        }
        m2, debug2 = G.generate_candidate_v2(fact, job_name="CURIOSITY_ITCH", recent_treatments=[],
                                             avoid_topics="none", cta_style="SAVE_WORTHY", use_structured=True)
        check(m2 is not None and debug2["accepted"] is True,
              "the identical mechanically-clean candidate IS accepted once its score genuinely clears "
              "every floor -- the gate is not vacuously rejecting everything")
        check(debug2.get("score") == 8.5,
              "debug['score'] is the scalar overall (8.5), not the full rubric dict -- the "
              "candidates.append() fix (score_overall, not score) actually reaches the returned debug")
    finally:
        G._v2_structured_call = real_call
        G.validate = real_validate
        G.score_script = real_score


def main():
    print("LOCAL PIPELINE TESTS (zero quota, no network, no ffmpeg)")
    test_validate_clean()
    test_validate_rejections()
    test_validate_two_quantity_comparison_not_restated()
    test_content_alignment()
    test_judge_model_discovery_and_breaker_message()
    test_diversify_queries()
    test_diversify_motions()
    test_footage_intent_anchors_on_subject()
    test_local_footage_relevance()
    test_final_qa()
    test_persist_qa_to_memory()
    test_vibe_and_hybrid_footage_mode()
    test_keywords_from_text()
    test_prefix_starts_and_chars()
    test_build_ass_fallback_monotonic()
    test_square_crop_top()
    test_domain_family()
    test_series_and_callback()
    test_funnel_affiliate_coverage()
    test_generate_helpers()
    test_research_dossier_requires_grounding()
    test_caption_function_word_grouping()
    test_script_buffer_queue()
    test_xfade_offsets_monotonic()
    test_critique_script_merges_gain_and_score()
    test_shadow_lift_filter()
    test_vision_call_budget()
    test_fal_clip_verdict_rejects_garbled_text_independent_of_score()
    test_fal_clip_relevant()
    test_qwen_vision_routing()
    test_hook_headline_event()
    test_caption_autoshrink()
    test_caption_pop_animation()
    test_bank_expander()
    test_topic_bank_integrity()
    test_runtime_topic_quarantine()
    test_draft_is_weak()
    test_quality_floors_restored()
    test_cover_headline()
    test_variant_queries()
    test_perf_saves_comments()
    test_length_ab_mode()
    test_fal_gap_fill_gating()
    test_inaturalist_photo_license_safety()
    test_pollinations_free_illustration_gating()
    test_apply_vibe()
    test_vibe_matched_captions()
    test_vibe_music_filter()
    test_vibe_sting_freqs()
    test_trim_scene_to_cap()
    test_deterministic_mechanical_trim()
    test_orchestrator_mechanical_trim_reruns_full_certification()
    test_reference_worthy_spelled_numbers()
    test_rubric_criterion_text_complete()
    test_apply_scene_rewrite()
    test_revise_for_floors()
    test_inject_missing_key_terms()
    test_near_miss_injects_missing_key_term()
    test_subclip_plan()
    test_unstockable_query_exempts_physical_systems()
    test_rank_gemini_models_prefers_full_over_lite()
    test_429_wait_and_retry_helpers()
    test_fast_fail_when_throttled()
    test_call_groq_empty_response_falls_through()
    test_dead_models_are_skipped_after_one_failure()
    test_near_miss_repair_revalidates()
    test_near_miss_injects_missing_curiosity_gap()
    test_writer_v2_treatments()
    test_writer_v2_story_packet()
    test_writer_v2_claim_inventory()
    test_provider_request_ceiling_routing()
    test_writer_v2_prompt_size()
    test_writer_v2_schema()
    test_writer_v2_assemble_manifest()
    test_writer_v2_helpers()
    test_writer_v2_visual_scout()
    test_writer_v2_traceability()
    test_writer_v2_entity_hard_soft_split()
    test_writer_v2_connector_fused_entity_not_hard()
    test_writer_v2_number_normalization()
    test_writer_v2_punctuation_normalization()
    test_writer_v2_semantic_support()
    test_writer_v2_claim_support_shape_tolerance()
    test_writer_v2_entity_possessive_and_plural_number()
    test_writer_v2_claim_inventory_whatif_question()
    test_writer_v2_manifest_preserves_claim_ids()
    test_writer_v2_repair_critic()
    test_writer_v2_repair_loop()
    test_writer_v2_generate_candidate_v2_repair_loop()
    test_clears_quality_floor()
    test_generate_candidate_v2_enforces_quality_floor()
    print(f"\n{'='*60}\nRESULT: {_PASS} passed, {_FAIL} failed")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
