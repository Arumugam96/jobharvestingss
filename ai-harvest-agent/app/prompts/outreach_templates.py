"""Initial-outreach email templates and the rule that picks one per send.

Every template keeps the same frame, which outreach_prompts.append_closing adds
deterministically: greeting ("Hi <First>,"), the self-intro merged into the opening
paragraph ("I'm <First> from SightSpectrum. …"), the optional Resdex profile-count /
candidate block, deck link and the "Best regards," sign-off. A template only decides
the BODY paragraphs between them, each tagged with a role:

    opening — one sentence naming the role (the EXACT job title, so email_service can
              link it to the posting)
    support — the value sentence; dropped when the Resdex profile-count line is
              present, because that line already carries the support offer
    ask     — the call to action (one question; the email ends on it — no "looking
              forward to connecting" filler)

Templates
---------
    classic            the original note (support + quick-call ask + closing). Also the
                       control group in the rotation, and always used when Resdex
                       candidate cards are attached.
    profile_offer      offer to share a few profiles instead of asking for a call
    talent_market      speaks to how competitive hiring for the role is
    short_direct       three short lines (hiring managers / founders read on phones)
    multi_role         the company has several open roles → partnership + call ask
    vendor_onboarding  TA leadership / vendor-management contact → ask for the vendor
                       onboarding process
    existing_client    company is already a client → no pitch, offer to start sourcing

select_template() picks one from the job context; the chosen id is stored on the send
row (email_outreach.template_id) so reply rates can be compared per template
(GET /outreach/template-stats).
"""
from __future__ import annotations

import random
import re
from collections.abc import Callable
from dataclasses import dataclass

CLASSIC = "classic"

# Fewest distinct open roles at one company (recent harvests) for "multi_role".
MULTI_ROLE_MIN_OPEN_ROLES = 3
# Lookback window for counting a company's open roles.
MULTI_ROLE_LOOKBACK_DAYS = 30

# Generic templates rotated for an ordinary new/unknown prospect. "classic" stays in
# the pool as the control group, so the new copy is always measured against it.
ROTATION: tuple[str, ...] = (CLASSIC, "profile_offer", "talent_market", "short_direct")

# Recipient titles that own staffing vendors: vendor management / procurement, or a
# talent / HR / recruiting LEADER (a recruiter who posted the role gets the regular
# rotation instead — they want profiles, not a vendor pitch).
_VENDOR_TITLE_RE = re.compile(r"\b(vendor|procurement|supplier|purchas\w*|partnerships?)\b", re.I)
_LEADER_RE = re.compile(
    r"\b(head|director|vp|vice president|chief|cpo|chro|manager|lead)\b", re.I,
)
_PEOPLE_FUNCTION_RE = re.compile(
    r"(talent|recruit\w*|\bhr\b|human resources?|people|staffing|hiring)", re.I,
)


@dataclass(frozen=True)
class _Ctx:
    """Job values the template text is filled from."""
    title: str
    posting: str        # "your Naukri post" / "your job posting"
    company: str        # "" when unknown


@dataclass(frozen=True)
class Paragraph:
    role: str                         # opening | support | ask
    instruction: str                  # what the LLM should write for this paragraph
    text: Callable[[_Ctx], str]       # deterministic fallback text


@dataclass(frozen=True)
class EmailTemplate:
    id: str
    label: str
    purpose: str                      # one-line goal for the LLM system prompt
    words: str                        # target length for the LLM ("35–70")
    paragraphs: tuple[Paragraph, ...]
    audience_note: str = ""           # extra per-template guidance for the user prompt

    def body_paragraphs(self, ctx: _Ctx, *, skip_support: bool = False) -> list[str]:
        """Deterministic body text (the fallback), optionally without the support line."""
        return [
            p.text(ctx) for p in self.paragraphs
            if not (skip_support and p.role == "support")
        ]


def _opening(with_title: str, without_title: str) -> Callable[[_Ctx], str]:
    """Opening sentence builder: `with_title` when a job title is known, else the
    title-less variant. Both are str.format templates over title/posting/company."""
    def build(ctx: _Ctx) -> str:
        tpl = with_title if ctx.title else without_title
        return tpl.format(title=ctx.title, posting=ctx.posting, company=ctx.company or "your team")
    return build


def _const(text: str) -> Callable[[_Ctx], str]:
    """A fixed paragraph."""
    return lambda _ctx: text


_EXACT_TITLE = (
    "use the job title EXACTLY as given in the context (same wording and capitalization)"
)

TEMPLATES: dict[str, EmailTemplate] = {
    t.id: t for t in (
        # Classic's copy and prompt live in outreach_prompts (EMAIL_SYSTEM_PROMPT,
        # render_email_fallback, INTRO_* lines) — it is the pre-template behaviour,
        # kept byte-for-byte; this entry only registers its id and label.
        EmailTemplate(
            id=CLASSIC,
            label="Classic — support + quick call",
            purpose="",
            words="35–70",
            paragraphs=(),
        ),
        EmailTemplate(
            id="profile_offer",
            label="Profile offer — low-friction ask",
            purpose="Make replying effortless: instead of asking for a call, offer to send a "
                    "few relevant profiles for the role, with no commitment.",
            words="35–60",
            paragraphs=(
                Paragraph(
                    "opening",
                    f"One sentence: you saw their posting for the role ({_EXACT_TITLE}).",
                    _opening("I saw {posting} for the {title} role.", "I saw {posting}."),
                ),
                Paragraph(
                    "support",
                    "One sentence: we work with experienced IT professionals and could share a "
                    "few relevant profiles for them to review, with no commitment.",
                    _const(
                        "We work with experienced IT professionals and could share a few "
                        "relevant profiles for you to review, with no commitment on your side."
                    ),
                ),
                Paragraph(
                    "ask",
                    "One short question: would it help if you sent a few profiles across?",
                    _const("Would it help if I sent a few profiles across?"),
                ),
            ),
        ),
        EmailTemplate(
            id="talent_market",
            label="Talent market — competitive role",
            purpose="Show you understand their problem: good candidates for roles like this "
                    "move quickly, and a ready shortlist saves time.",
            words="45–75",
            paragraphs=(
                Paragraph(
                    "opening",
                    f"One sentence: you noticed the company is hiring for the role "
                    f"({_EXACT_TITLE}).",
                    _opening("I noticed {company} is hiring for a {title} role.",
                             "I noticed {posting} and wanted to reach out."),
                ),
                Paragraph(
                    "support",
                    "Two sentences: experienced candidates for roles like this tend to move "
                    "quickly, so a ready shortlist early saves time; we focus on IT hiring and "
                    "stay in touch with professionals open to new roles. No statistics.",
                    _const(
                        "Experienced candidates for roles like this tend to move quickly, so "
                        "having a ready shortlist early can save a lot of time. We focus on IT "
                        "hiring and stay in touch with professionals who are open to new roles."
                    ),
                ),
                Paragraph(
                    "ask",
                    "One short question: if the role is still open, would a shortlist be useful?",
                    _const("If the role is still open, would a shortlist be useful?"),
                ),
            ),
        ),
        EmailTemplate(
            id="short_direct",
            label="Short & direct — three lines",
            purpose="Be brief enough to read in five seconds on a phone: role, one line of "
                    "value, one easy question.",
            words="20–40",
            paragraphs=(
                Paragraph(
                    "opening",
                    f"One short sentence: you saw their posting for the role ({_EXACT_TITLE}).",
                    _opening("I saw {posting} for the {title} role.", "I saw {posting}."),
                ),
                Paragraph(
                    "support",
                    "One short sentence: we work with IT professionals with relevant experience "
                    "who are open to new opportunities.",
                    _const(
                        "We work with IT professionals who have relevant experience and are "
                        "open to new opportunities."
                    ),
                ),
                Paragraph(
                    "ask",
                    "One short question: would they like you to send over a few profiles?",
                    _const("Would you like me to send over a few profiles?"),
                ),
            ),
        ),
        EmailTemplate(
            id="multi_role",
            label="Multiple openings — hiring partner",
            purpose="The company is hiring for several tech roles at once; position us as a "
                    "staffing partner for the whole pipeline and ask for a short call.",
            words="45–75",
            audience_note="The company currently has several open tech roles — you may say "
                          "\"several\", but never state a number.",
            paragraphs=(
                Paragraph(
                    "opening",
                    f"One sentence: you noticed the company is hiring for several tech roles, "
                    f"including this one ({_EXACT_TITLE}).",
                    _opening(
                        "I noticed {company} is hiring for several tech roles, including {title}.",
                        "I noticed {company} is hiring for several tech roles.",
                    ),
                ),
                Paragraph(
                    "support",
                    "Two sentences: when a team grows this quickly, a dedicated staffing partner "
                    "keeps the pipeline moving without stretching internal recruiters; we support "
                    "IT teams with contract and permanent hiring.",
                    _const(
                        "When a team is growing this quickly, a dedicated staffing partner can "
                        "keep the pipeline moving without stretching your internal recruiters. "
                        "We support IT teams with both contract and permanent hiring."
                    ),
                ),
                Paragraph(
                    "ask",
                    "One question: would they be open to a short call to see whether we could be "
                    "a good fit as a hiring partner?",
                    _const(
                        "Would you be open to a short call to see whether we could be a good fit "
                        "as a hiring partner?"
                    ),
                ),
            ),
        ),
        EmailTemplate(
            id="vendor_onboarding",
            label="Vendor onboarding — TA / vendor lead",
            purpose="The recipient leads talent acquisition or vendor management; ask to be "
                    "considered as a staffing partner and for their vendor onboarding process.",
            words="35–60",
            audience_note="The recipient leads talent acquisition / vendor management, so the "
                          "ask is about the vendor process, not about a single candidate.",
            paragraphs=(
                Paragraph(
                    "opening",
                    f"One sentence: you noticed the company's ongoing hiring for roles like this "
                    f"one ({_EXACT_TITLE}).",
                    _opening("I noticed {company}'s ongoing hiring for roles like {title}.",
                             "I noticed {company}'s ongoing IT hiring."),
                ),
                Paragraph(
                    "support",
                    "One sentence: we are an IT staffing firm and would welcome being considered "
                    "as a staffing partner for their team.",
                    _const(
                        "We are an IT staffing firm and would welcome the chance to be considered "
                        "as a staffing partner for your team."
                    ),
                ),
                Paragraph(
                    "ask",
                    "One question: could they point you to their vendor onboarding process, or to "
                    "the right person to speak with?",
                    _const(
                        "Could you point me to your vendor onboarding process, or to the right "
                        "person to speak with?"
                    ),
                ),
            ),
        ),
        EmailTemplate(
            id="existing_client",
            label="Existing client — start sourcing",
            purpose="The company is already a SightSpectrum client; skip any pitch and offer to "
                    "start sourcing for the new opening.",
            words="25–50",
            audience_note="This company is an existing SightSpectrum client. Don't describe or "
                          "invent past work, placements or people, and don't ask about vendor "
                          "onboarding.",
            paragraphs=(
                Paragraph(
                    "opening",
                    f"One sentence: you noticed the new opening ({_EXACT_TITLE}) and we can start "
                    f"sourcing for it right away.",
                    _opening(
                        "I noticed the new {title} opening and wanted to let you know we can "
                        "start sourcing for it right away.",
                        "I noticed {posting} and wanted to let you know we can start sourcing "
                        "for it right away.",
                    ),
                ),
                Paragraph(
                    "support",
                    "One short sentence: as their existing staffing partner, we're ready to "
                    "support this role and others coming up.",
                    _const(
                        "As your existing staffing partner, we're ready to support this role and "
                        "any others coming up."
                    ),
                ),
                Paragraph(
                    "ask",
                    "One short question: should you go ahead and share matching profiles?",
                    _const("Should I go ahead and share matching profiles?"),
                ),
            ),
        ),
    )
}

TEMPLATE_IDS: tuple[str, ...] = tuple(TEMPLATES)


def get_template(template_id: str | None) -> EmailTemplate:
    """The template for `template_id`, falling back to classic for an unknown/empty id."""
    return TEMPLATES.get((template_id or "").strip(), TEMPLATES[CLASSIC])


def recipient_title(job: dict) -> str:
    """Job title of the person actually being emailed: the company HR contact's title
    when the send goes to that contact, else the poster's designation."""
    to_email = (job.get("outreach_to_email") or "").strip().lower()
    cc_email = (job.get("company_contact_email") or "").strip().lower()
    if to_email and to_email == cc_email:
        return (job.get("company_contact_title") or "").strip()
    return (job.get("job_poster_designation") or "").strip()


def is_vendor_contact(title: str) -> bool:
    """True for vendor-management / procurement titles or a talent/HR/recruiting leader."""
    t = (title or "").strip()
    if not t:
        return False
    if _VENDOR_TITLE_RE.search(t):
        return True
    return bool(_LEADER_RE.search(t) and _PEOPLE_FUNCTION_RE.search(t))


def select_template(
    job: dict,
    client_type: str,
    *,
    open_roles: int = 0,
    candidates_included: bool = False,
    rng: random.Random | None = None,
) -> str:
    """Pick the initial-email template for one send.

    1. Resdex candidate cards attached → classic (its copy introduces the profiles).
    2. Existing client                  → existing_client.
    3. Company with ≥ MULTI_ROLE_MIN_OPEN_ROLES distinct recent roles → multi_role.
    4. Recipient is a TA leader / vendor manager → vendor_onboarding.
    5. Otherwise a random pick from ROTATION (classic kept as the control group).

    Rules 3–4 need a known company name (their copy names it)."""
    if candidates_included:
        return CLASSIC
    if client_type == "active":
        return "existing_client"
    company_known = bool((job.get("company") or "").strip())
    if company_known and open_roles >= MULTI_ROLE_MIN_OPEN_ROLES:
        return "multi_role"
    if company_known and is_vendor_contact(recipient_title(job)):
        return "vendor_onboarding"
    return (rng or random).choice(ROTATION)


def template_context(job: dict, posting: str) -> _Ctx:
    """Template fill values from a job view."""
    return _Ctx(
        title=(job.get("job_title") or "").strip(),
        posting=posting,
        company=(job.get("company") or "").strip(),
    )


# Fictional job used to render each template's example for the LLM prompt.
_EXAMPLE_CTX = _Ctx(
    title="Senior Data Engineer", posting="your Naukri post", company="Northwind Labs",
)


def structure_lines(template: EmailTemplate, *, skip_support: bool = False) -> list[str]:
    """Numbered paragraph instructions for the LLM system prompt."""
    out: list[str] = []
    n = 0
    for p in template.paragraphs:
        if skip_support and p.role == "support":
            continue
        n += 1
        out.append(f"{n}. {p.role.capitalize()} — {p.instruction}")
    return out


def example_body(template: EmailTemplate, *, skip_support: bool = False) -> str:
    """The template rendered for the fictional example job."""
    return "\n\n".join(template.body_paragraphs(_EXAMPLE_CTX, skip_support=skip_support))
