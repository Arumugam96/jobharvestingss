"""Prompts + templates for recruiter outreach generation
(app/services/outreach_service.py).

The initial outreach email is a short BDE-style note:

    Hi <First>,

    I'm <Sender first name> from SightSpectrum. I came across your <Platform> post
    regarding the <Job Title> requirement and wanted to connect.

    <support paragraph>   — either the Resdex profile-count line ("We have around 15
                            relevant profiles that align with your requirements and would
                            be happy to support your current and upcoming IT hiring
                            needs.") or, without a count, the LLM's support sentence

    <quick-call question>

    <warm closing line>

    Best regards,
    <Sender first name>

The greeting, the "I'm <Name> from SightSpectrum." intro, the profile-count line and the
sign-off are added by code (append_closing); the LLM writes only the body — the
job-reference sentence that continues the intro's paragraph, the support sentence
(skipped when the count line is present), the call question and the closing line. The
model never writes counts, so the only number in the email is the capped Resdex count
(resdex_match_service.bucket_profile_count — never above RESDEX_EMAIL_MAX_COUNT, i.e.
"60+"). When LLM generation fails, render_email_fallback builds the same shape from the
job context.

Audiences steer the phrasing of the support sentence:
  * active client  — a company already on ss_active_clients.json
  * new client     — everyone else ("unknown" when the company can't be identified)
The initial-email prompt sends the per-audience note (_EMAIL_ASK); follow-ups send
the broader positioning note (_AUDIENCE).

Everything is plain text (bodies contain no markdown/HTML); email_service renders
the HTML part (job-title link, mailto reach-out, website link) at send time.
"""
from __future__ import annotations

import random
import re

from app.prompts import outreach_templates as templates

# ── Tone steering ────────────────────────────────────────────────────────────

TONES = ("Formal", "Friendly", "Direct")

TONE_INSTRUCTIONS = {
    "Formal": (
        "Professional and courteous. Full sentences, respectful salutation and "
        "sign-off, no slang or contractions."
    ),
    "Friendly": (
        "Warm and personable while still professional. Approachable phrasing and "
        "light contractions are fine; keep it genuine, not casual to a fault."
    ),
    "Direct": (
        "Crisp and to the point. Short sentences, lead with the ask, minimal "
        "preamble. Still polite, just economical."
    ),
}

# ── Subject taglines (one picked at random per generation) ───────────────────
# Neutral, conversational subject fragments — no offers, counts, or time windows —
# so the subject reads like a personal note about the role, not a marketing blast
# (offer-y subjects with numbers/"48 hrs" are a strong Gmail-Promotions signal).
# Randomizing also keeps subjects from looking mass-generated.
SUBJECT_TAGLINES = (
    "quick note on your open role",
    "regarding your recent posting",
    "about your IT hiring",
    "supporting your open role",
    "a quick introduction",
    "regarding your job post",
)

# ── Per-audience positioning (LLM prompt) ─────────────────────────────────────
_AUDIENCE = {
    "active": (
        "This recipient's company is an existing Sightspectrum client — "
        "Sightspectrum is already an empaneled vendor partner with them and has "
        "completed onboards recently. Acknowledge that partnership and invite them "
        "to share their priority requirements."
    ),
    "new": (
        "This recipient's company is a new prospect (not yet a client). Introduce "
        "Sightspectrum as a potential staffing partner and express interest in "
        "their vendor onboarding process for current and upcoming requirements."
    ),
    "unknown": (
        "The recipient's company could not be identified — keep it generic. "
        "Introduce Sightspectrum as a staffing partner and invite a conversation "
        "about hiring needs."
    ),
}

# Per-audience note for the INITIAL email only (build_email_prompt) — how the support
# sentence should read. The ask itself is always the quick call (EMAIL_SYSTEM_PROMPT).
# Follow-ups keep the broader _AUDIENCE note above.
_EMAIL_ASK = {
    "active": (
        "This company is an existing SightSpectrum client. In the support sentence you may "
        "acknowledge the existing partnership in a few words only — don't describe or "
        "invent specific past work, placements, or people. Do NOT ask about vendor "
        "onboarding."
    ),
    "new": (
        "This company is a new prospect. Offer to support their current and upcoming IT "
        "hiring needs; don't imply any existing relationship."
    ),
    "unknown": (
        "The company could not be identified. Offer to support their current and upcoming "
        "IT hiring needs; don't imply any existing relationship."
    ),
}

# For an "unknown" company (nothing to personalize) — a generic stand-in so no
# "{company}" placeholder leaks into the text.
_GENERIC_COMPANY = "your organization"

# ── General value line + deterministic closing ───────────────────────────────
# A general, non-promotional value statement used as the deterministic FALLBACK
# body. The LLM is NOT handed this string — the email/follow-up system prompts ask
# the model to convey the same idea in its own words and vary it each time. Kept
# deliberately free of quantified offers (candidate counts, turnaround windows) and
# pricing/"no fee" language — those are the phrases that push mail to Promotions.
OFFER_LINE = (
    "We help teams hire contract IT talent across India and can put forward "
    "candidates suited to your role."
)
# Low-pressure CTA line — the fallback uses this verbatim; the LLM writes its own
# closing question from the intent described in the system prompt.
CTA_LINE = "Would it help if I shared a few relevant profiles, or would a quick call be easier?"
# Lines for the INITIAL-email fallback (render_email_fallback) only — OFFER_LINE /
# CTA_LINE above stay as the follow-up fallback's lines. The support line is skipped
# when a Resdex profile-count line is present (that line carries the support offer).
INTRO_OFFER_NEW = "We would be happy to support your current and upcoming IT hiring needs."
INTRO_OFFER_ACTIVE = (
    "As your existing staffing partner, we would be happy to support your current and "
    "upcoming IT hiring needs."
)
INTRO_CALL_LINE = (
    "Would you be available for a quick call sometime this week to discuss how we can "
    "collaborate?"
)
INTRO_CTA = "Looking forward to connecting with you!"
# Company name used in the intro line and the email signature.
COMPANY_NAME = "SightSpectrum"
# Sign-off line opening the closing block. email_service keys the HTML signature card
# off it (SIGN_OFF_LEADS), so change it here only.
SIGN_OFF = "Best regards,"
# Sign-off openings email_service recognises — the current one plus the legacy
# "Regards," so bodies drafted before the change still render their signature card.
SIGN_OFF_LEADS = (SIGN_OFF.lower(), "regards,")
# Role title shown on the HTML signature card for a sender not listed in
# SENDER_IDENTITIES (listed senders carry their own "title").
DEFAULT_ROLE = "Business Development Executive"

DECK_LINK_TEMPLATE = "More about us: {url}"

_SIGNOFF_MARKERS = (
    "best regards", "warm regards", "kind regards", "best wishes", "best,",
    "regards", "sincerely", "cheers", "thanks", "thank you", "sightspectrum team",
)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def _strip_trailing_closing(pitch: str) -> str:
    """Remove any trailing sign-off / contact lines the model may have added
    despite instructions, so the deterministic closing we append isn't
    duplicated. Only strips a trailing block (sign-off phrases, lines containing
    an email address, or blanks) — body content before it is left untouched."""
    lines = (pitch or "").rstrip().splitlines()
    # A model-written "Best regards,\n<Name>[\n<Title>]" block: the name/title lines don't
    # look like sign-off phrases, so the loop below would stop on them and leave the
    # sign-off in. Cut from a sign-off line near the end when only short lines follow it.
    for k in range(len(lines) - 1, max(-1, len(lines) - 6), -1):
        s = lines[k].strip().lower()
        if any(s.startswith(m) for m in _SIGNOFF_MARKERS):
            tail = [t.strip() for t in lines[k + 1:] if t.strip()]
            if all(len(t.split()) <= 6 and not t.endswith(("?", ".")) for t in tail):
                lines = lines[:k]
            break
    i = len(lines) - 1
    while i >= 0:
        s = lines[i].strip().lower()
        if s == "" or any(s.startswith(m) for m in _SIGNOFF_MARKERS) or _EMAIL_RE.search(lines[i]):
            i -= 1
            continue
        break
    return "\n".join(lines[: i + 1]).rstrip()


# Salutations the model may open with — used to force the greeting onto its own
# line. Matches a leading "Hi/Hello/Hey/Dear/Greetings … ," (up to the comma).
_GREETING_RE = re.compile(r"^\s*((?:hi|hello|hey|dear|greetings)\b[^\n,]*,)[ \t]*", re.IGNORECASE)


def _greeting_on_own_line(body: str) -> str:
    """Put the opening greeting on its own line, with a blank line before the body:

        Hi Nivetha,

        Sightspectrum specializes …

    The model often runs the greeting straight into the first sentence
    ("Hi Nivetha, Sightspectrum …"); this splits it deterministically so every
    email reads the same way regardless of how the model formatted it. Left
    untouched when there's no recognizable greeting or it's already on its own line."""
    text = (body or "").lstrip()
    m = _GREETING_RE.match(text)
    if not m:
        return body
    greeting = m.group(1).strip()
    rest = text[m.end():].lstrip()
    return f"{greeting}\n\n{rest}" if rest else greeting


def _build_sign_off(sender_email: str) -> str:
    """Sign-off block:

        Best regards,
        <First name>               (the sender's first name — same name as the intro)

    The name comes from resolve_identity so it matches the intro ("I'm <First> from …").
    A role mailbox with no derivable name signs as "<COMPANY_NAME> Team". In the HTML part
    email_service keeps the "Best regards," line and draws the signature card (full name,
    title, contact details) from the same identity in place of the name line."""
    identity = resolve_identity(sender_email)
    name = identity["first"] or identity["full"] or f"{COMPANY_NAME} Team"
    return f"{SIGN_OFF}\n{name}"


# A leading sentence that is ONLY a self-introduction, which the model may write despite
# instructions: "I'm Hari from SightSpectrum." / "I'm Hari, a BDE at SightSpectrum." /
# "My name is Hari Prasath." Deliberately tight — the sentence must end right after
# "SightSpectrum" (or the bare name) and must not mention "your …", so a sentence that
# also carries the posting reference (and the job title email_service links) never matches,
# nor does "SightSpectrum Pvt. Ltd." / "sightspectrum.com" (no mid-abbreviation cuts).
_SELF_INTRO_RE = re.compile(
    r"^(?:"
    r"(?:I['’]?m|I am|This is)\s+(?:(?!\byour\b)[^.!?\n]){0,80}?\b(?:from|at|with)\s+SightSpectrum"
    r"|My name is\s+[A-Za-z][\w'’-]*(?:\s+[A-Za-z][\w'’-]*)?"
    r")\s*[.!](?:\s+|$)",
    re.IGNORECASE,
)


def _strip_self_intro(paragraph: str) -> str:
    """Drop a leading model-written self-introduction sentence from `paragraph`, so the
    deterministic intro merged in front of it isn't duplicated ("I'm Hari, … I'm Hari
    from SightSpectrum."). Only a sentence that is purely a self-intro is removed (see
    _SELF_INTRO_RE); anything else is returned unchanged — a duplicated intro is a safer
    failure than losing the job-title sentence."""
    text = (paragraph or "").strip()
    m = _SELF_INTRO_RE.match(text)
    return text[m.end():].lstrip() if m else text


def _merge_intro(intro: str, text: str) -> str:
    """Merge the intro into the first paragraph of `text` (after dropping any model
    self-intro there): "I'm <First>, a <Role> at SightSpectrum. I noticed your …".
    Later paragraphs are kept as-is; with no remaining text the intro stands alone."""
    rest = (text or "").strip()
    while rest:
        first, _, remaining = rest.partition("\n\n")
        first = _strip_self_intro(first)
        remaining = remaining.strip()
        if first:
            merged = f"{intro} {first}"
            return f"{merged}\n\n{remaining}" if remaining else merged
        rest = remaining  # the paragraph was only a self-intro — merge with the next
    return intro


def _insert_after_greeting(body: str, intro: str) -> str:
    """Place the deterministic intro right after the greeting, merged into the first
    paragraph of the pitch (the posting-reference sentence) so the two read as one
    opening paragraph. `body` has already been through _greeting_on_own_line, so any
    greeting is isolated as the first paragraph; split on the first blank line and merge
    the intro into the rest. When the body has no recognizable greeting, the merged intro
    simply leads. Only initial emails pass an intro — follow-ups are unaffected."""
    if not intro:
        return body
    parts = body.split("\n\n", 1)
    if parts and _GREETING_RE.match(parts[0].strip()):
        greeting = parts[0]
        rest = parts[1] if len(parts) == 2 else ""
        return f"{greeting}\n\n{_merge_intro(intro, rest)}"
    return _merge_intro(intro, body)


def _ensure_greeting(body: str, greeting: str) -> str:
    """Force `greeting` to be the single opening line of `body`, replacing any greeting the
    model emitted. `body` has already been through _greeting_on_own_line, so a model greeting
    is isolated as the first paragraph — drop it and prepend the deterministic one, so the
    email always opens with a recipient greeting rather than the sender's self-introduction.
    No-op when `greeting` is empty."""
    if not greeting:
        return body
    text = (body or "").lstrip()
    parts = text.split("\n\n", 1)
    if parts and _GREETING_RE.match(parts[0].strip()):
        rest = parts[1].lstrip() if len(parts) == 2 else ""
    else:
        rest = text
    return f"{greeting}\n\n{rest}" if rest else greeting


def _insert_after_opening(body: str, line: str) -> str:
    """Insert ``line`` as the second content paragraph — right after the opening
    paragraph (greeting + intro + job reference), before the value/ask paragraph.
    Used for the Resdex profile-count note so it reads as part of the pitch."""
    parts = body.split("\n\n")
    insert_at = 1
    if parts and _GREETING_RE.match(parts[0].strip()):
        insert_at = 2
    insert_at = min(insert_at, len(parts))
    parts.insert(insert_at, line)
    return "\n\n".join(parts)


def append_closing(
    pitch: str, sender_email: str, deck_url: str = "", contact_block: str = "", intro: str = "",
    greeting: str = "", candidate_block: str = "", profile_count_line: str = "",
) -> str:
    """Append the deterministic closing to an LLM- or template-generated pitch, in
    this order (blocks separated by blank lines):

        Hi <name>,

        <intro> <first pitch paragraph>  (when given — the deterministic self-intro is
                                          merged into the pitch's opening paragraph,
                                          i.e. the posting reference)

        <profile_count_line>             (when given — the Resdex profile-count note,
                                          inserted as the second content paragraph)

        <rest of the pitch body>

        <candidate_block>                (when given — the Resdex matching-profiles
                                          block, resdex_match_service.
                                          format_candidate_block)

        <contact_block>                  (when given — the automated-send desk
                                          "reach out to us" name/phone block)

        More about us: <deck_url>        (when deck_url is set)

        Best regards,                    (sign-off block — ALWAYS LAST)
        <First name>
    """
    body = _ensure_greeting(
        _insert_after_greeting(_greeting_on_own_line(_strip_trailing_closing(pitch)), intro),
        greeting,
    )
    count = (profile_count_line or "").strip()
    if count:
        body = _insert_after_opening(body, count)
    url = (deck_url or "").strip()
    contact = (contact_block or "").strip()
    candidates = (candidate_block or "").strip()
    blocks = [body] if body else []
    if candidates:
        blocks.append(candidates)
    if contact:
        blocks.append(contact)
    if url:
        blocks.append(DECK_LINK_TEMPLATE.format(url=url))
    blocks.append(_build_sign_off(sender_email))
    return "\n\n".join(b for b in blocks if b).strip()


EMAIL_SYSTEM_PROMPT = """
You write short, natural outreach emails for SightSpectrum, an IT staffing company.

CONTEXT:
You're writing to a recruiter or hiring manager who posted an IT job. The goal is simply to open a conversation: mention the role you saw, offer to support their current and upcoming IT hiring, and ask for a quick call.

WHAT THE APPLICATION ADDS (do NOT write these):
The greeting ("Hi <first name>,") and the sender's introduction ("I'm <sender name> from SightSpectrum.") are added before your text, and the sign-off with the sender's name after it. Your text continues straight after that introduction, so don't greet, introduce yourself or the company again, or name SightSpectrum. Write as "I" for yourself (e.g. "I came across…") and "we" for the company.

WHAT TO WRITE:
The email BODY only — these short paragraphs, in this order, separated by blank lines (roughly 35–70 words in total):
1. Opening — one sentence: you came across their posting regarding the role and wanted to connect.
2. Support — one sentence: we would be happy to support their current and upcoming IT hiring needs (follow the "Ask —" line of the request). SKIP this paragraph entirely when the request says a profile paragraph is added automatically — that paragraph already makes this offer.
3. Call — one question: are they available for a quick call sometime this week to discuss how we can collaborate.
4. Closing — one short, warm line looking forward to connecting.
Keep exactly this structure; you may vary the wording lightly from email to email.

A few facts must be right:
* Mention the role in the opening sentence, using the job title EXACTLY as given in the context (same wording and capitalization) — even for an existing client.
* Name the platform only as given in "Job posting source" (e.g. "your Naukri post"). Never assume LinkedIn; if the source is unknown, say "your job posting" and name no platform. You don't need to name the company.

EXAMPLE (fictional role and platform — copy the shape and tone, never these values; take the real ones from the request):
I came across your Naukri post regarding the Senior Data Engineer requirement and wanted to connect.

We would be happy to support your current and upcoming IT hiring needs.

Would you be available for a quick call sometime this week to discuss how we can collaborate?

Looking forward to connecting with you!

KEEP IN MIND:
* Plain, polite, everyday English; natural contractions are fine.
* Avoid sales hype, exaggerated enthusiasm, and filler like "I hope this email finds you well".
* Don't invent facts, candidate details, previous conversations, or past work together, and don't promise candidates for the role.
* Never write a number of candidates or profiles — don't mention candidates, profiles, counts, fees, discounts, guarantees, or deadlines.
* Don't add a sign-off, signature, your name, phone number, URL, or email address, and never output bracketed placeholders such as [Name] or [Job Title].

SUBJECT:
Write a short, relevant subject line connected to the actual job. Keep it natural and specific, without clickbait or promotional wording.

OUTPUT:
Return ONLY a valid JSON object with exactly these keys:
{"subject": "...", "body": "..."}

Both values must be strings. Escape quotation marks, backslashes, and newlines correctly. Do not include markdown, HTML, code fences, or explanations.
"""


# System prompt for every NON-classic template (outreach_templates.py). Same frame and
# guard rails as EMAIL_SYSTEM_PROMPT; the goal, paragraph structure and example come
# from the chosen template. Literal braces are doubled for str.format.
_TEMPLATE_SYSTEM_PROMPT = """
You write short, natural outreach emails for SightSpectrum, an IT staffing company.

CONTEXT:
You're writing to a recruiter or hiring manager who posted an IT job. Goal of this email: {purpose}

WHAT THE APPLICATION ADDS (do NOT write these):
The greeting ("Hi <first name>,") and the sender's introduction ("I'm <sender name> from SightSpectrum.") are added before your text, and the sign-off with the sender's name after it. Your text continues straight after that introduction, so don't greet, introduce yourself or the company again, or name SightSpectrum. Write as "I" for yourself (e.g. "I saw…") and "we" for the company.

WHAT TO WRITE:
The email BODY only — these short paragraphs, in this order, separated by blank lines (roughly {words} words in total):
{structure}
End on the question — no extra closing line such as "Looking forward to connecting". Keep exactly this structure; you may vary the wording lightly from email to email.

A few facts must be right:
* Mention the role in the opening sentence, using the job title EXACTLY as given in the context (same wording and capitalization).
* Name the platform only as given in "Job posting source" (e.g. "your Naukri post"). Never assume LinkedIn; if the source is unknown, say "your job posting" and name no platform.

EXAMPLE (fictional role, company and platform — copy the shape and tone, never these values; take the real ones from the request):
{example}

KEEP IN MIND:
* Plain, polite, everyday English; natural contractions are fine.
* Avoid sales hype, exaggerated enthusiasm, urgency, and filler like "I hope this email finds you well".
* Don't invent facts, candidate details, previous conversations, or past work together.
* You may offer to share profiles in general terms, but never write a number of candidates, profiles or open roles, and never mention fees, discounts, guarantees, turnaround times or deadlines.
* Don't add a sign-off, signature, your name, phone number, URL, or email address, and never output bracketed placeholders such as [Name] or [Job Title].

SUBJECT:
Write a short, relevant subject line connected to the actual job. Keep it natural and specific, without clickbait or promotional wording.

OUTPUT:
Return ONLY a valid JSON object with exactly these keys:
{{"subject": "...", "body": "..."}}

Both values must be strings. Escape quotation marks, backslashes, and newlines correctly. Do not include markdown, HTML, code fences, or explanations.
"""


def email_system_prompt(template_id: str = templates.CLASSIC, *, skip_support: bool = False) -> str:
    """System prompt for the initial email under `template_id`. Classic returns
    EMAIL_SYSTEM_PROMPT unchanged; every other template fills _TEMPLATE_SYSTEM_PROMPT
    with its goal, paragraph structure and a rendered example. `skip_support` (the
    Resdex profile-count line takes the support slot) drops the support paragraph
    from both the structure and the example."""
    tpl = templates.get_template(template_id)
    if tpl.id == templates.CLASSIC:
        return EMAIL_SYSTEM_PROMPT
    return _TEMPLATE_SYSTEM_PROMPT.format(
        purpose=tpl.purpose,
        words=tpl.words,
        structure="\n".join(templates.structure_lines(tpl, skip_support=skip_support)),
        example=templates.example_body(tpl, skip_support=skip_support),
    )


LINKEDIN_SYSTEM_PROMPT = (
    "You are a business-development specialist at Sightspectrum, an IT staffing "
    "firm. You write a short LinkedIn outreach message (a connection/InMail note) "
    "to a recruiter who posted a job, offering Sightspectrum's staffing support. "
    "Rules: keep it under 100 words, ideally under 500 characters; plain text "
    "only; friendly and professional; do not invent facts or contact details; "
    "personalize to the company and role. Greet the recipient by their first "
    'name when a recipient name is given (e.g. "Hi Jane,"); otherwise use a '
    'neutral greeting such as "Hi there,". NEVER output a bracketed placeholder '
    'such as "[Recipient Name]", "[Name]", or "[Company]" — if a detail is '
    "unknown, omit it or rephrase neutrally. Return ONLY the message text — no "
    "subject line, no JSON, no code fences, no commentary."
)


# ── Sender identity ──────────────────────────────────────────────────────────

# Role/shared-mailbox local parts that are not personal names — a first token
# matching one of these yields no personal introduction (better a plain
# "from Sightspectrum" than "This is Bd …").
_NON_NAME_TOKENS = frozenset({
    "bd", "hr", "info", "sales", "admin", "contact", "support", "team", "noreply",
    "careers", "jobs", "recruiting", "recruitment", "talent", "hello", "office",
    "mail", "email", "no", "reply", "help", "service", "services", "hi",
})


def sender_display_name(sender_email: str) -> str:
    """Best-effort human first name for the sender, derived from their email
    local part, so the email can open with a personal introduction ("This is
    Ravi …"). "ravi.kumar@sightspectrum.com" → "Ravi"; drops a trailing company
    token ("hari.sightspectrum@gmail.com" → "Hari"). Returns "" when nothing
    name-like can be recovered (a role mailbox like "bd-team@…", or too short),
    leaving the model to open without a personal name."""
    local = (sender_email or "").split("@", 1)[0].strip()
    if not local:
        return ""
    # Split on the usual separators; the first token is the given name.
    first = re.split(r"[.\-_+]", local)[0].strip().lower()
    if not first or not first.isalpha() or len(first) < 2 or first in _NON_NAME_TOKENS:
        return ""
    return first.capitalize()


# Per-sender display identity for the outreach intro + signature. The email local part
# only yields a first name (see sender_display_name), so anything that can't be derived
# from the address — the person's FULL name, their formal role title, and their direct
# phone — is listed here, keyed by the lowercased sender email. Senders not listed fall
# back to a first-name-only identity with the default role and no phone (resolve_identity),
# so an unlisted sender still gets a valid signature, just without a bespoke full name.
SENDER_IDENTITIES: dict[str, dict[str, str]] = {
    "vishnu@sightspectrum.com": {
        "first": "Vishnu",
        "full": "Vishnu Hassan",
        "title": "Business Development Executive",
        "phone": "", 
    },
    "ananyamehta@sightspectrum.com": {
        "first": "Ananya",
        "full": "Ananya Mehta",
        "title": "Business Development Executive",
        "phone": "", 
    }
}

# Which SENDER_IDENTITIES entry signs EVERY outreach email — the intro ("I'm <first>…"),
# the plain-text sign-off and the HTML signature card (name, title, phone, email), for
# both the automated end-of-harvest send and the manual composer. Change this ONE value
# to switch the name on all emails; it must be a key of SENDER_IDENTITIES. Set to "" (or
# an unlisted address) to fall back to the per-send address instead (OUTREACH_AUTO_REPLY_TO
# for auto-outreach, the logged-in user for the composer). Display only — the Reply-To
# header still follows OUTREACH_AUTO_REPLY_TO / the composer's From field.
ACTIVE_SENDER_EMAIL = "vishnu@sightspectrum.com"


def resolve_identity(sender_email: str) -> dict[str, str]:
    """Resolve the sender's display identity (``first``, ``full``, ``title``, ``phone``,
    ``email``). ACTIVE_SENDER_EMAIL, when it names a SENDER_IDENTITIES entry, overrides
    the per-send ``sender_email`` so every email carries that one identity.
    """
    active = (ACTIVE_SENDER_EMAIL or "").strip().lower()
    if active in SENDER_IDENTITIES:
        sender_email = active
    email = (sender_email or "").strip()
    entry = SENDER_IDENTITIES.get(email.lower()) or {}
    first = entry.get("first") or sender_display_name(email)
    return {
        "first": first,
        "full": entry.get("full", ""),
        "title": entry.get("title") or DEFAULT_ROLE,
        "phone": entry.get("phone", ""),
        "email": email,
    }


# ── Job platform (where the posting was found) ──────────────────────────────
# The outreach email references "your <platform> posting", so the platform must come
# from the job's own `source` — a Naukri job must never be called a LinkedIn post.
# scraped_jobs.source values: "LinkedIn" | "Naukri" | "Dice" | "LinkedIn Feed" (older
# rows / agents may use lowercase). LinkedIn Feed leads are LinkedIn posts.

PLATFORM_NAMES = ("LinkedIn", "Naukri", "Dice")

# Only used when `source` is missing/unrecognized: the posting URL's host is hard
# evidence of the platform (not a guess). Exact host or a subdomain of it.
_PLATFORM_HOSTS = (("linkedin.com", "LinkedIn"), ("naukri.com", "Naukri"), ("dice.com", "Dice"))


def _platform_from_name(value: str) -> str:
    """Canonical platform for a source string / matched mention, or "" if none."""
    v = re.sub(r"[\s_\-.]+", "", (value or "").lower())
    if v.startswith("linkedin"):  # "linkedin", "linkedinfeed", "linkedin.com"
        return "LinkedIn"
    if v.startswith("naukri"):
        return "Naukri"
    if v.startswith("dice"):
        return "Dice"
    return ""


def job_platform(job: dict) -> str:
    """The job board the posting came from — "LinkedIn", "Naukri", "Dice", or "" when
    it can't be determined. Uses the job's `source`; only when that is missing or
    unrecognized does it fall back to the posting URL's host. Never guesses."""
    platform = _platform_from_name(job.get("source") or "")
    if platform:
        return platform
    url = (job.get("job_url") or "").strip().lower()
    m = re.match(r"^[a-z][a-z0-9+.\-]*://([^/?#:]+)", url)
    host = m.group(1) if m else ""
    for domain, name in _PLATFORM_HOSTS:
        if host == domain or host.endswith("." + domain):
            return name
    return ""


def posting_phrase(job: dict, noun: str = "posting") -> str:
    """"your Naukri posting" / "your LinkedIn posting" / "your Dice posting", or the
    neutral "your job posting" when the platform is unknown. `noun` swaps the word
    ("post" → "your LinkedIn post"); the unknown-platform form is always "your job posting"."""
    platform = job_platform(job)
    return f"your {platform} {noun}" if platform else "your job posting"


# Post-check for LLM output: the model sometimes defaults to "LinkedIn" whatever the
# source. Only platform mentions in a POSTING context are touched (e.g. "your LinkedIn
# post", "saw your opening on LinkedIn") — an unrelated mention like "connect on LinkedIn"
# is left alone, as are mentions inside the job title / company name / URLs / emails.
_PLAT_TOKEN = r"(?:linked\s?in|naukri|dice)(?:\.com)?"  # compiled with re.I
_POSTING_NOUN = (
    r"(?:job\s+)?(?:post|posting|listing|ad|advert|advertisement|opening|vacancy|"
    r"requirement|job|role)s?"
)
# "LinkedIn posting", "Naukri job post", "Dice listing" …
_PLAT_BEFORE_NOUN_RE = re.compile(
    rf"\b(?P<plat>{_PLAT_TOKEN})\b(?P<gap>\s+)(?={_POSTING_NOUN}\b)", re.I
)
# "saw your opening for X on LinkedIn", "came across your post on Naukri" …
_PLAT_AFTER_VERB_RE = re.compile(
    r"\b(?:post(?:ed|ing|s)?|listing|listed|advertis\w*|saw|seen|noticed|came\s+across|"
    r"spotted|found|opening|role|requirement)\b[^.!?\n]{0,80}?"
    rf"(?P<pre>\s(?:on|via|through|from)\s+)(?P<plat>{_PLAT_TOKEN})\b",
    re.I,
)
_URL_OR_EMAIL_RE = re.compile(r"https?://\S+|[\w.+-]+@[\w-]+\.[\w.-]+")


def _protected_spans(text: str, job: dict) -> list[tuple[int, int]]:
    """Spans that must never be rewritten: the job title, the company name (either may
    legitimately contain a platform word), and any URL / email address."""
    spans = [m.span() for m in _URL_OR_EMAIL_RE.finditer(text)]
    for value in ((job.get("job_title") or ""), (job.get("company") or "")):
        tokens = value.split()
        if not tokens:
            continue
        pat = re.compile(r"\s+".join(re.escape(t) for t in tokens), re.I)
        spans.extend(m.span() for m in pat.finditer(text))
    return spans


def correct_platform_mentions(text: str, job: dict) -> tuple[str, int]:
    """Make LLM-written outreach text name the job's real platform. Returns
    (corrected_text, number_of_corrections).

    * known platform → a wrong platform in a posting context is replaced by the right
      one ("your LinkedIn post" → "your Naukri post" for a Naukri job);
    * unknown platform → the platform mention is dropped ("your LinkedIn posting" →
      "your posting", "your post on LinkedIn for X" → "your post for X"), since we must
      not claim a platform we can't verify.
    Mentions already naming the right platform, and anything outside a posting context,
    are left unchanged."""
    if not text:
        return text, 0
    platform = job_platform(job)
    protected = _protected_spans(text, job)

    def _is_protected(start: int, end: int) -> bool:
        """True if the span overlaps a protected span (job title, company, URL or email)."""
        return any(start < pe and ps < end for ps, pe in protected)

    edits: dict[int, tuple[int, int, str]] = {}  # keyed by plat start → (start, end, repl)
    for m in _PLAT_BEFORE_NOUN_RE.finditer(text):
        ps, pe = m.span("plat")
        if _platform_from_name(m.group("plat")) == platform or _is_protected(ps, pe):
            continue
        if platform:
            edits[ps] = (ps, pe, platform)
        else:  # drop "LinkedIn " (word + following whitespace)
            edits[ps] = (ps, m.end("gap"), "")
    for m in _PLAT_AFTER_VERB_RE.finditer(text):
        ps, pe = m.span("plat")
        if ps in edits or _platform_from_name(m.group("plat")) == platform or _is_protected(ps, pe):
            continue
        if platform:
            edits[ps] = (ps, pe, platform)
        else:  # drop " on LinkedIn"
            edits[ps] = (m.start("pre"), pe, "")

    if not edits:
        return text, 0
    out = text
    for start, end, repl in sorted(edits.values(), reverse=True):
        before, after = out[:start], out[end:]
        if not repl and after and (not before.strip() or before.rstrip()[-1] in ".!?\n"):
            after = after[:1].upper() + after[1:]  # deletion left a sentence start
        out = before + repl + after
    return out, len(edits)


# ── Job-context block shared by both builders ────────────────────────────────

def _platform_context_line(job: dict) -> str:
    """Prompt line telling the model which platform the posting is on (or that it is
    unknown, in which case no platform may be named)."""
    platform = job_platform(job)
    title = (job.get("job_title") or "").strip()
    if not platform:
        return (
            "Job posting source: unknown — refer to it neutrally as \"your job posting\" "
            "and do NOT name any job platform (LinkedIn, Naukri, Dice, etc.)."
        )
    others = " or ".join(p for p in PLATFORM_NAMES if p != platform)
    example = (
        f"your {platform} post regarding the {title} requirement" if title
        else f"your {platform} post"
    )
    return (
        f"Job posting source: {platform} — this role was posted on {platform}. When you "
        f"reference the posting, call it their {platform} post (e.g. \"{example}\"). "
        f"Do NOT say it was posted on {others}."
    )


def _job_context(job: dict, include_description: bool = True, greet: bool = True) -> str:
    """Recipient/role context block for the user prompts. `greet=False` (the initial
    email, whose greeting is added deterministically by append_closing) tells the model
    NOT to write a greeting; the follow-up and LinkedIn prompts keep the default."""
    company = (job.get("company") or "").strip() or "the company"
    title = (job.get("job_title") or "").strip()
    poster = (job.get("job_poster_name") or "").strip()
    # The outreach email's fixed template references only the company, job title,
    # and recipient — it never quotes the description — so email generation passes
    # include_description=False to save input tokens. The LinkedIn message builder
    # still personalizes on the role, so it keeps the description.
    jd = (job.get("job_description") or "").strip() if include_description else ""
    if len(jd) > 1500:  # keep the prompt bounded; the opening is the useful part
        jd = jd[:1500] + " …"
    lines = [
        f"Company: {company}",
    ]
    if title:
        # The role mention in the opening must be this EXACT string — the sent email
        # links the first verbatim occurrence of it to the posting URL (see
        # email_service._outreach_body_to_html). Paraphrasing/shortening it here is
        # why the job-title link sometimes goes missing, so pin it explicitly.
        lines.append(
            f"Job title (refer to the role using this EXACT text, verbatim — do not "
            f"paraphrase, shorten, reorder, or change capitalization): {title}"
        )
    lines.append(_platform_context_line(job))
    if not greet:
        lines.append(
            f"Recipient name: {poster or 'unknown'} — the greeting is added automatically; "
            "do not write one, do NOT invent a name and do NOT leave a bracketed placeholder"
        )
    elif poster:
        first_name = poster.split()[0]
        lines.append(
            f"Recipient name: {poster} — open the message by greeting them by "
            f'first name ("{first_name}")'
        )
    else:
        lines.append(
            "Recipient name: unknown — use a neutral greeting (e.g. \"Hello,\"); "
            "do NOT invent a name and do NOT leave a bracketed placeholder"
        )
    if jd:
        lines.append(f"Job description (for context, do not quote verbatim):\n{jd}")
    return "\n".join(lines)


# ── Email ────────────────────────────────────────────────────────────────────

def build_greeting(job: dict) -> str:
    """Deterministic recipient greeting placed at the very top of the email: 'Hi <First>,'
    when a recipient name is known, else a neutral 'Hello,'. Used by both the LLM path
    (prepended via append_closing) and the deterministic fallbacks, so every outreach email
    opens with a greeting to the RECIPIENT rather than the sender's self-introduction.

    Prefers `outreach_to_name` (the resolved recipient — the poster for a scraped/recruiter
    email, else the company+location HR contact we're actually emailing) so the greeting
    always matches the recipient; falls back to `job_poster_name` for callers/views that
    don't carry the resolved name."""
    name = (job.get("outreach_to_name") or job.get("job_poster_name") or "").strip()
    return f"Hi {name.split()[0]}," if name else "Hello,"


def build_intro(sender_email: str, job: dict) -> str:
    """Deterministic self-introduction, placed right after the greeting:

        I'm <First> from SightSpectrum.

    The name comes from resolve_identity(sender_email) so the intro matches the sign-off.
    The posting reference is NOT hard-coded here — the LLM writes it as the first body
    sentence (using the exact job title, which email_service._outreach_body_to_html then
    links to the posting), and append_closing merges this intro in front of it as one
    opening paragraph. When no first name resolves (a role mailbox), drops the personal
    "I'm <name>" opener for a neutral variant. `job` is accepted for call-site
    compatibility but is no longer used."""
    first = resolve_identity(sender_email)["first"]
    if first:
        return f"I'm {first} from {COMPANY_NAME}."
    return f"I'm reaching out from {COMPANY_NAME}."


# Extra prompt line, only when a Resdex candidate card follows the body (the card itself
# is deterministic — the model must not describe or invent the profiles).
CANDIDATES_CONTEXT_LINE = (
    "Matching candidate profiles are included below the message — mention briefly that "
    "you've included a few relevant profiles; do not describe them."
)

# Extra prompt line, only when the Resdex profile-count line follows the body
# (RESDEX_EMAIL_MODE=count). That line — "We have around 15 relevant profiles … happy to
# support your current and upcoming IT hiring needs." — is added deterministically
# (resdex_match_service.format_profile_count_line, count capped at RESDEX_EMAIL_MAX_COUNT),
# never by the model, so it replaces the model's support paragraph and the system
# prompt's "never write a number of candidates" rule still holds.
PROFILE_COUNT_CONTEXT_LINE = (
    "A profile paragraph is added automatically right after your opening sentence — it "
    "states our matching profiles and offers support for their current and upcoming IT "
    "hiring needs. So SKIP the support paragraph: write only the opening sentence, the "
    "call question and the closing line, and do not mention candidates, profiles or "
    "counts yourself."
)


# PROFILE_COUNT_CONTEXT_LINE for the non-classic templates (their structure has no
# separate closing line, and the support paragraph is named as such).
_TEMPLATE_PROFILE_COUNT_LINE = (
    "A profile paragraph is added automatically right after your opening sentence — it "
    "states our matching profiles and offers support for their hiring. The structure "
    "above already leaves out the support paragraph; do not mention counts yourself."
)


def _template_ask(template_id: str, client_type: str) -> str:
    """The "Ask —" line for a non-classic template: its goal, its audience note, and —
    for a prospect — the no-existing-relationship guard from _EMAIL_ASK."""
    tpl = templates.get_template(template_id)
    parts = [tpl.purpose]
    if tpl.audience_note:
        parts.append(tpl.audience_note)
    if client_type != "active":
        parts.append("This company is a new prospect; don't imply any existing relationship.")
    return " ".join(parts)


def build_email_prompt(
    client_type: str, tone: str, job: dict, sender_email: str = "",
    candidates_included: bool = False, profile_count_included: bool = False,
    template_id: str = templates.CLASSIC,
) -> str:
    """User prompt for email generation. It supplies only the per-request
    variables — `client_type` picks the audience ask (_EMAIL_ASK: vendor onboarding for
    new/unknown prospects, priority requirements for active clients), `tone` the style
    (lightly steers phrasing), and `job` the personalization context (with greet=False —
    the greeting is deterministic). `sender_email` is unused here (the greeting, intro
    and sign-off are added by append_closing); it's kept for signature compatibility
    with the caller. The body structure and output rules live in EMAIL_SYSTEM_PROMPT.
    `candidates_included` adds CANDIDATES_CONTEXT_LINE after the role context (a Resdex
    candidate card follows the body); `profile_count_included` adds
    PROFILE_COUNT_CONTEXT_LINE in the same slot instead (the Resdex profile-count line
    follows the body; candidates_included wins if both are set). Both False leaves the
    prompt text unchanged.

    `template_id` (outreach_templates) — classic (the default) yields exactly the
    pre-template prompt; any other template swaps the "Ask —" line for that template's
    goal/audience note (its structure lives in email_system_prompt(template_id))."""
    # Only the per-audience ask — the broader _AUDIENCE note ("completed onboards recently")
    # made the model invent shared history ("great working with you on …").
    tone_instr = TONE_INSTRUCTIONS.get(tone, TONE_INSTRUCTIONS["Formal"])
    classic = templates.get_template(template_id).id == templates.CLASSIC
    if classic:
        ask = _EMAIL_ASK.get(client_type, _EMAIL_ASK["new"])
    else:
        ask = _template_ask(template_id, client_type)
    if candidates_included:
        candidates = f"{CANDIDATES_CONTEXT_LINE}\n\n"
    elif profile_count_included:
        line = PROFILE_COUNT_CONTEXT_LINE if classic else _TEMPLATE_PROFILE_COUNT_LINE
        candidates = f"{line}\n\n"
    else:
        candidates = ""
    return (
        f"Ask — {ask}\n\n"
        f"Tone: {tone} — {tone_instr}\n\n"
        f"Recipient / role context:\n{_job_context(job, include_description=False, greet=False)}\n\n"
        f"{candidates}"
        f"Write the outreach email BODY only, following the structure and rules in "
        f"the system instructions. "
        f'Return ONLY JSON: {{"subject": "...", "body": "..."}}'
    )


def build_email_subject(job: dict) -> str:
    """Deterministic subject for the outreach email: the exact job title plus a
    randomly chosen tagline (all taglines mean the same thing, so subjects vary
    across sends). Falls back to a title-less form when no job title is known.
    Used for both the LLM and fallback paths so the subject format is guaranteed."""
    title = (job.get("job_title") or "").strip()
    tagline = random.choice(SUBJECT_TAGLINES)
    # With a title: "<Role> — <tagline>". Without one: the tagline alone, capitalized.
    return f"{title} — {tagline}" if title else tagline[:1].upper() + tagline[1:]


def render_email_fallback(
    client_type: str, job: dict, sender_email: str = "", deck_url: str = "",
    contact_block: str = "", candidate_block: str = "", profile_count_line: str = "",
    template_id: str = templates.CLASSIC,
) -> tuple[str, str]:
    """Deterministic fallback used when LLM generation fails — builds the same shape the
    LLM path assembles (greeting + self-intro merged with the posting reference + support
    line + call question + closing line) directly from the job context, with the same
    closing appended. The posting reference is written here as the first body line;
    append_closing merges the intro in front of it. An existing ("active") client gets the
    partnership support line (INTRO_OFFER_ACTIVE); any other `client_type` gets
    INTRO_OFFER_NEW. When `profile_count_line` (Resdex count note) is given it takes the
    support line's place — it is inserted as the second content paragraph and already
    carries the support offer. `contact_block` (automated sends) is placed above the
    sign-off, mirroring the LLM path; `candidate_block` (Resdex matching profiles) sits
    between the body and the contact block.

    A non-classic `template_id` renders that template's paragraphs instead (support
    paragraph dropped when `profile_count_line` is given); the frame is identical."""
    title = (job.get("job_title") or "").strip()

    greeting = build_greeting(job)
    posting = posting_phrase(job, noun="post")
    has_count = bool((profile_count_line or "").strip())
    tpl = templates.get_template(template_id)
    if tpl.id != templates.CLASSIC:
        lines = tpl.body_paragraphs(
            templates.template_context(job, posting), skip_support=has_count,
        )
    else:
        reference = (
            f"I came across {posting} regarding the {title} requirement and wanted to connect."
            if title
            else f"I came across {posting} and wanted to connect."
        )
        lines = [reference]
        if not has_count:
            lines.append(INTRO_OFFER_ACTIVE if client_type == "active" else INTRO_OFFER_NEW)
        lines += [INTRO_CALL_LINE, INTRO_CTA]
    body = "\n\n".join(lines)
    intro = build_intro(sender_email, job)
    return build_email_subject(job), append_closing(
        body, sender_email, deck_url, contact_block, intro=intro, greeting=greeting,
        candidate_block=candidate_block, profile_count_line=profile_count_line,
    )


# ── Follow-up email ──────────────────────────────────────────────────────────
# A follow-up reuses the same job context and deterministic closing (append_closing)
# as an initial email, but the middle lines are a gentle nudge referencing the
# earlier note — NEVER a fresh introduction. The prior send's subject/body are
# supplied so the model can acknowledge it without repeating it.

FOLLOWUP_SYSTEM_PROMPT = (
    "You are an IT staffing recruiter at Sightspectrum writing a SHORT follow-up "
    "email to a recruiter you already emailed earlier about their job posting. "
    "This is a second-touch nudge, NOT a first introduction — the recipient has "
    "already received your initial note (its subject and body are provided). Write "
    "like a real person sending a brief, friendly check-in. "

    "STRUCTURE: "
    "Do NOT write a greeting — a recipient greeting is added automatically before your "
    "text. Output EXACTLY three short lines, each its own paragraph (a blank line between "
    "each). Nothing else. "
    "(1) A one-line gentle follow-up that references the earlier message about the "
    "role — e.g. 'Following up on my note about <JOB TITLE> at <COMPANY>.' Use the "
    "job title EXACTLY as given in the context (verbatim — do not paraphrase, "
    "shorten, reorder, or change capitalization). If you mention where the job was "
    "posted, use ONLY the platform given as the context's 'Job posting source' (e.g. "
    "their Naukri posting) — never assume LinkedIn; if the source is unknown, name no "
    "platform. Do NOT re-introduce Sightspectrum as if for the first time. "
    "(2) A brief, general reminder of how you can help — in your OWN words, varied "
    "every time: that Sightspectrum supports their contract IT hiring across India "
    "and can put forward suitable candidates. Keep it to one natural, conversational "
    "sentence. Do NOT frame it as a marketing offer: no candidate counts or turnaround "
    "windows (e.g. '3-4 profiles', '48 hours'), no pricing or 'free'/'no fee' phrasing, "
    "and do NOT add other services, skills, technologies, statistics, or guarantees. "
    "(3) A brief, low-pressure closing question inviting an easy next step — for "
    "instance offering to send the profiles or to set up a short call. Phrase it "
    "freshly in your own words each time, as one short sentence; do NOT reuse a "
    "canned line. "

    "TONE: "
    "Concise, professional, human, and unpushy — acknowledge they may be busy. Apply "
    "the requested tone only to lightly steer phrasing. Never guilt-trip or over-"
    "apologize. Avoid sales hype ('industry-leading', 'best-in-class', etc.). "

    "WRITE FOR THE PRIMARY INBOX (avoid the Promotions tab): "
    "Sound like one person following up with another, not a campaign. Do NOT use bulk-"
    "marketing patterns — quantified or time-bound offers, deadlines, 'free'/'no fee', "
    "superlatives, urgency, repeated calls to action, or promotional taglines. Keep it "
    "plain and low-key, and vary the wording every time. "

    "GREETING RULES: "
    "A recipient greeting is added automatically — do NOT write your own greeting or "
    "salutation. "

    "PLACEHOLDER RULES: "
    "NEVER output a bracketed placeholder such as '[Recipient Name]', '[Name]', "
    "'[Company]', or '[Your Name]'. If a detail is unknown, omit it or rephrase "
    "neutrally. Do not invent company information, names, phone numbers, or emails. "

    "CONTACT AND SIGN-OFF RULES: "
    "Write ONLY the three lines. Do NOT add a greeting, a sign-off, the sender's "
    "name, a phone number, email address, website, or opt-out line — these are "
    "appended automatically by the application. "

    "OUTPUT RULES: "
    "Return ONLY valid JSON in exactly this form: "
    "{\"subject\": \"...\", \"body\": \"...\"}. "
    "Do not include commentary, explanations, markdown, HTML, or code fences."
)


def build_followup_email_prompt(
    client_type: str,
    tone: str,
    job: dict,
    prior_subject: str = "",
    prior_body: str = "",
    prior_sent_at: str = "",
    sender_email: str = "",
) -> str:
    """User prompt for follow-up email generation. Supplies the same job context
    as an initial email PLUS the prior outreach (subject/body/when) so the model
    writes a genuine second-touch nudge instead of another first introduction.
    The follow-up structure, offer claims, and output rules live in
    FOLLOWUP_SYSTEM_PROMPT; the sign-off is appended by append_closing."""
    tone_instr = TONE_INSTRUCTIONS.get(tone, TONE_INSTRUCTIONS["Formal"])
    audience = _AUDIENCE.get(client_type, _AUDIENCE["new"])
    prior_block_lines = ["Earlier outreach already sent to this recipient:"]
    if prior_sent_at:
        prior_block_lines.append(f"- Sent: {prior_sent_at}")
    if prior_subject:
        prior_block_lines.append(f"- Subject: {prior_subject}")
    # if prior_body:
    #     snippet = prior_body.strip()
    #     if len(snippet) > 900:  # keep the prompt bounded — the opening carries the intent
    #         snippet = snippet[:900] + " …"
    #     prior_block_lines.append(f"- Body:\n{snippet}")
    prior_block = "\n".join(prior_block_lines)
    return (
        f"Audience — {audience}\n\n"
        f"Tone: {tone} — {tone_instr}\n\n"
        f"Recipient / role context:\n{_job_context(job, include_description=False)}\n\n"
        f"{prior_block}\n\n"
        f"Write a FOLLOW-UP outreach email BODY only (a gentle second-touch nudge "
        f"referencing the earlier note — do NOT reintroduce Sightspectrum from "
        f"scratch), following the structure and rules in the system instructions. "
        f'Return ONLY JSON: {{"subject": "...", "body": "..."}}'
    )


def build_followup_subject(prior_subject: str, job: dict) -> str:
    """Deterministic follow-up subject: reply-prefix the prior subject so it reads
    as the same thread ('Re: <prior>'), avoiding a doubled 'Re:'. Falls back to a
    fresh outreach subject when no prior subject is known."""
    prior = (prior_subject or "").strip()
    if not prior:
        return build_email_subject(job)
    return prior if prior.lower().startswith("re:") else f"Re: {prior}"


def render_followup_fallback(
    job: dict, prior_subject: str = "", sender_email: str = "", deck_url: str = "", contact_block: str = ""
) -> tuple[str, str]:
    """Deterministic follow-up used when LLM generation fails — a brief nudge built
    from the job context, with the same closing appended as the LLM path. The greeting is
    prepended deterministically by append_closing; a follow-up has no self-intro.
    `contact_block` (automated sends) is placed above the sign-off."""
    company = (job.get("company") or "").strip() or _GENERIC_COMPANY
    title = (job.get("job_title") or "").strip()

    greeting = build_greeting(job)
    posting = posting_phrase(job)  # platform from the job's source, else neutral
    reference = (
        f"Just following up on my earlier note about {posting} for {title} at {company}."
        if title
        else f"Just following up on my earlier note about {posting} at {company}."
    )
    body = "\n\n".join([reference, OFFER_LINE, CTA_LINE])
    return build_followup_subject(prior_subject, job), append_closing(
        body, sender_email, deck_url, contact_block, greeting=greeting,
    )


# ── LinkedIn ─────────────────────────────────────────────────────────────────

def build_linkedin_prompt(job: dict) -> str:
    """User prompt for an LLM-written LinkedIn message to the job's recruiter.

    Interpolates ``_job_context(job)`` (company, exact job title, recipient, and the JD
    truncated to 1500 chars) and asks for the message text only.
    """
    return (
        "Write a short LinkedIn outreach message to this recruiter offering "
        "Sightspectrum's IT staffing support for the role they posted.\n\n"
        f"{_job_context(job)}\n\n"
        "Return ONLY the message text."
    )


def render_linkedin_fallback(company: str, platform: str = "") -> str:
    """`platform` is job_platform(job) — names where the job was posted (a LinkedIn
    message about a Naukri job says "your Naukri job post"); "" keeps it neutral."""
    name = (company or "").strip() or _GENERIC_COMPANY
    post = f"{platform} job post" if platform else "job post"
    return (
        f"Hi, I came across your {post} at {name}. Sightspectrum is an IT "
        "staffing firm supporting Contract, C2H, and Permanent hiring across Data "
        "Analytics, Cloud, and Digital technologies. We'd love to support your "
        "open requirements with quality-screened profiles. Could we connect to "
        "discuss your vendor onboarding process? — Sightspectrum Team"
    )