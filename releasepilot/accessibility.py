"""Boundary parser for Playwright MCP 0.0.68 full YAML-like accessibility text.

Controls are projected by role and bounded accessible name. The parser holds no
list of expected label strings: what the planner may observe is limited by origin,
the single `main` landmark, supported roles, length and count, not by a vocabulary.
"""
import re
from dataclasses import dataclass, field
from .core import L, Observation
from .reasons import Reason, from_legacy


class EvidenceError(ValueError):
    """An evidence or control failure with a typed code. str() is the stable message."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code or from_legacy(message)


MAX_CONTROLS = 12
MAX_NOTES = 4
NOTE_CHARS = 240
ROLES = ("combobox", "button")
CONTROL = re.compile(
    r'^\s*- (combobox|button) "([^"\n]{1,80})"((?: \[[^\]\n]+\])*)\s*:?\s*$'
)
REF = re.compile(r"\[ref=(e\d{1,6})\]")
MAIN = re.compile(r"^(\s*)- main(?: \[[^\]\n]+\])*:?\s*$")
PARAGRAPH = re.compile(r"^\s*- paragraph(?: \[[^\]\n]+\])*:\s*(.+?)\s*$")
RECEIPT = re.compile(
    r"Quote ([0-9a-f]{32}) \| (member|standard) \| INR (\d{1,9}) \| HTTP (\d{3})"
)
FAILURE = re.compile(r"Request failed \| (member|standard) \| HTTP ([45]\d\d)")
ESTIMATE = re.compile(r"Estimate \| (member|standard) \| INR (\d{1,9}) \| HTTP (\d{3})")
ESTIMATE_FAILURE = re.compile(r"Estimate failed \| (member|standard) \| HTTP ([45]\d\d)")
STATES = {
    "Request pending": ("quote", "pending"),
    "Request outcome unknown": ("quote", "outcome_unknown"),
    "Estimate outcome unknown": ("preview", "outcome_unknown"),
}


@dataclass
class Page:
    controls: dict
    selected: str | None
    obs: Observation
    notes: list = field(default_factory=list)


def _indent(line):
    return len(line) - len(line.lstrip(" "))


def _result_observation(title):
    if m := RECEIPT.fullmatch(title):
        return Observation(
            kind="quote", quote_id=m[1], customer=m[2], displayed=int(m[3]), http=int(m[4])
        )
    if m := FAILURE.fullmatch(title):
        return Observation(kind="quote", customer=m[1], http=int(m[2]))
    if m := ESTIMATE.fullmatch(title):
        return Observation(kind="preview", customer=m[1], displayed=int(m[2]), http=int(m[3]))
    if m := ESTIMATE_FAILURE.fullmatch(title):
        return Observation(kind="preview", customer=m[1], http=int(m[2]))
    if title in STATES:
        kind, state = STATES[title]
        return Observation(kind=kind, ui_state=state)
    if title == "Unsupported page variant":
        raise EvidenceError("unsupported_variant", Reason.PAGE_IDENTITY)
    return None


def parse_page(text, url):
    if (
        len(text) > L["snapshot_chars"]
        or re.findall(r"^- Page URL: (.+)$", text, re.M) != [url]
        or "### Open tabs" in text
    ):
        raise EvidenceError("page_identity_or_size")
    blocks = re.findall(
        r"^### Snapshot\n\x60{3}yaml\n(.*?)\n\x60{3}$", text, re.M | re.S
    )
    if len(blocks) != 1:
        raise EvidenceError("snapshot_format")
    controls, notes, observations = {}, [], []
    main_indent = None  # indent of the `main` landmark while inside it
    seen_main = 0
    lines = blocks[0].splitlines()
    for i, line in enumerate(lines):
        if main_indent is not None and line.strip() and _indent(line) <= main_indent:
            main_indent = None
        if m := MAIN.fullmatch(line):
            seen_main += 1
            main_indent = len(m[1])
            continue
        heading = re.fullmatch(r'\s*- heading "([^"]+)"(?: \[[^\]]+\])*:?', line)
        if heading:
            seen = _result_observation(heading[1])
            if seen is not None:
                observations.append(seen)
        if main_indent is None:
            continue  # outside the supported page scope: never projected
        control = CONTROL.fullmatch(line)
        if control:
            refs = REF.findall(control[3])
            if len(refs) != 1 or refs[0] in controls:
                raise EvidenceError("ambiguous_ref")
            controls[refs[0]] = {
                "role": control[1],
                "label": control[2],
                "disabled": "[disabled]" in control[3],
            }
            if len(controls) > MAX_CONTROLS:
                raise EvidenceError("too_many_controls", Reason.EVIDENCE_AMBIGUOUS)
            continue
        para = PARAGRAPH.fullmatch(line)
        if para and len(notes) < MAX_NOTES:
            notes.append(para[1].strip('"')[:NOTE_CHARS])
    if seen_main > 1:
        raise EvidenceError("ambiguous_main", Reason.EVIDENCE_AMBIGUOUS)
    if len(observations) > 1:
        raise EvidenceError("ambiguous_receipt")
    obs = observations[0] if observations else Observation()
    count = re.search(r"^- Console: (\d+) errors, \d+ warnings$", text, re.M)
    obs.console_errors = int(count[1]) if count else 0
    selected = re.findall(
        r'^\s*- option "(Standard|Member)"[^\n]*\[selected\]', blocks[0], re.M
    )
    if len(selected) > 1:
        raise EvidenceError("ambiguous_selection")
    return Page(controls, selected[0].lower() if selected else None, obs, notes)


def parse(text, url):
    """1.0-compatible (controls, selected, observation) view of parse_page()."""
    page = parse_page(text, url)
    return page.controls, page.selected, page.obs
