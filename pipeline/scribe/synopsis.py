"""Writes the session synopsis with Claude, in two passes: first a plain list of what happened
(so nothing gets made up or skipped), then the synopsis itself in the campaign's house style.

The style guide, examples, recent sessions and transcript are marked for prompt caching, so the
second pass and any redrafts reuse them at a fraction of the cost.
"""
import logging
import re

import anthropic

from .datarepo import DataRepo

log = logging.getLogger(__name__)

MAX_TRANSCRIPT_CHARS = 450_000  # beyond this, take notes in parts and write from the notes

NOTES_INSTRUCTIONS = """Read the transcript above and write working notes for the synopsis. These notes are for the writer, not the players.

Use these headings:

## What happened
Every scene in order, as short bullets: where the gang is, what they do, what they decide and why, who they talk to and what's learned, how fights go (setup, standout moments, who goes down, who lands the finishing blow, how it ends), loot or items that matter, and how the session ends. Note when the party splits up and who's in each group.

## Character moments
Conversations, arguments, apologies, jokes the table loved, relationship beats, and anything said on watch or in private.

## Names
Every NPC, place, item, faction and spell that comes up, spelled exactly as in the glossary. If the transcript's version of a name doesn't match anything in the glossary, give your best spelling and mark it (new).

## Unsure
Anything you couldn't work out: garbled names, who said or did something, or what a moment was about. Say what you'd guess. Write "Nothing" if there's nothing.

Speech-to-text makes mistakes, especially with fantasy names, and people talk over each other. Leave out everything out of character: rules talk, dice, breaks, food, tech trouble and real-life chat. The DM speaks for NPCs and narrates; treat that as what happens in the story."""

SYNOPSIS_INSTRUCTIONS = """Now write the synopsis for this session, following the style guide and matching the example synopses as closely as you can in structure, length, tone and humor.

Base it on the transcript and your notes above. Don't add events, motives or dialogue that aren't supported by them. Where something is unclear, write around it.

Keep to the style guide's length however long the session was: a few paragraphs, about 250–500 words, never more than 600. Your notes cover everything; the synopsis keeps only what matters for the story and cuts the rest.

Write only the synopsis paragraphs: no "Session" heading, no title, no preamble, nothing after the last paragraph."""

MAX_WORDS = 550

TRIM_INSTRUCTIONS = """Here is a draft of the synopsis:

<draft>
{draft}
</draft>

It's {words} words, which is too long. Rewrite it at about 400 words, in a few paragraphs. Keep the main events, decisions, revelations and the character moments that change something, in the same order and house style; cut or compress everything else. Write only the synopsis paragraphs."""

REDRAFT_INSTRUCTIONS = """Here is the current draft of the synopsis:

<current_draft>
{draft}
</current_draft>

The reviewer asked for these changes:

<feedback>
{feedback}
</feedback>

Rewrite the synopsis with those changes, keeping everything else that was right. Follow the same rules as before: house style, nothing unsupported by the transcript, and only the synopsis paragraphs in your reply."""


OUTLINE_INSTRUCTIONS = """There's no recording for this session. Instead, someone who was there wrote down what happened:

<outline>
{outline}
</outline>

Write the synopsis for this session from that outline, following the style guide and matching the example synopses as closely as you can in structure, tone and humor. Turn the points into flowing paragraphs in the house voice, in the order they happened. You can add the small connecting words a reader needs to follow along, but don't add events, outcomes, dialogue or motives the outline doesn't give. A short outline makes a short synopsis: don't pad it. If the outline is already written as a synopsis, keep its content and bring it into the house style.

Write only the synopsis paragraphs: no "Session" heading, no title, no preamble, nothing after the last paragraph."""

OUTLINE_REDRAFT_INSTRUCTIONS = """Here is the current draft of the synopsis:

<current_draft>
{draft}
</current_draft>

The reviewer asked for these changes:

<feedback>
{feedback}
</feedback>

Rewrite the synopsis with those changes, keeping everything else that was right. Follow the same rules as before: house style, nothing the outline and the reviewer's changes don't support, and only the synopsis paragraphs in your reply."""


def _system(repo: DataRepo, slug: str) -> str:
    camp = repo.campaign(slug)
    style = repo.read_text(f'campaigns/{slug}/style.md')
    background = repo.read_text(f'campaigns/{slug}/background.md')
    cast = repo.cast(slug)
    glossary = repo.glossary(slug)

    cast_lines = []
    for c in cast:
        who = c.get('player') or c.get('displayName') or c.get('discordName')
        if (c.get('role') or '').lower() == 'dm':
            cast_lines.append(f'- {who}: the DM')
        elif c.get('character'):
            note = f" ({c['notes']})" if c.get('notes') else ''
            cast_lines.append(f"- {who} plays {c['character']}{note}")
    gloss_lines = []
    for g in glossary:
        extra = ', '.join(x for x in (g.get('kind'), g.get('notes')) if x)
        gloss_lines.append(f"- {g['term']}" + (f' — {extra}' if extra else ''))

    return f"""You write the session synopses for {camp.get('name', slug)}, a D&D campaign. Every synopsis so far was written by hand by the same person, and yours should read like theirs: same voice, structure and level of detail. Players read these to remember what happened last time, so accuracy matters as much as style.

<style_guide>
{style}
</style_guide>

<campaign_background>
{background}
</campaign_background>

<cast>
Transcript lines are labeled "Character (Player)", or "DM (Name)" for the DM.
{chr(10).join(cast_lines) or '- (not filled in yet; speakers are labeled by Discord name)'}
</cast>

<glossary>
Correct spellings of names in this campaign. Match misheard names in the transcript to these.
{chr(10).join(gloss_lines)}
</glossary>"""


def _reference_block(repo: DataRepo, slug: str, number: int) -> str:
    camp = repo.campaign(slug)
    index = repo.index(slug)
    k = int(camp.get('recentContextCount', 3))
    recent = [e for e in index if e.get('stage') == 'approved' and (e.get('number') or 0) < number]
    recent = sorted(recent, key=lambda e: e['number'], reverse=True)[:k]
    recent_ids = {e['id'] for e in recent}
    # Examples can come from another campaign ("eversong/session-0119"), handy for a new campaign
    # that has no synopses of its own yet.
    examples = []
    for ref in camp.get('exampleSessions', []):
        ex_slug, ex_sid = ref.split('/', 1) if '/' in ref else (slug, ref)
        if not (ex_slug == slug and ex_sid in recent_ids):
            examples.append((ex_slug, ex_sid))

    def synopsis(s: str, sid: str) -> str:
        return repo.read_text(f'{repo.session_dir(s, sid)}/synopsis.md').strip()

    def title(s: str, sid: str) -> str:
        name = repo.campaign(s).get('name', s) if s != slug else ''
        t = repo.status(s, sid).get('title') or sid
        return f'{name}, {t}' if name else t

    parts = ['<example_synopses>',
             'Hand-written synopses chosen as good examples of the house style.']
    if any(ex_slug != slug for ex_slug, _ in examples):
        parts.append('Some come from a different campaign by the same writer: copy how they are written, '
                     'never their characters, places or events.')
    for ex_slug, ex_sid in examples:
        parts.append(f'<example title="{title(ex_slug, ex_sid)}">\n{synopsis(ex_slug, ex_sid)}\n</example>')
    parts.append('</example_synopses>\n')
    parts.append('<recent_sessions>\nThe sessions right before this one, oldest first, for continuity.')
    if not recent:
        parts.append('(None yet: this is the first session of the campaign to be written up.)')
    for e in reversed(recent):
        parts.append(f'<session title="{e.get("title")}">\n{synopsis(slug, e["id"])}\n</session>')
    parts.append('</recent_sessions>')
    return '\n'.join(parts)


class Writer:
    def __init__(self, api_key: str):
        self.client = anthropic.Anthropic(api_key=api_key, max_retries=6)

    def _call(self, model: str, system: str, blocks: list[dict], max_tokens: int) -> str:
        resp = self.client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=[{'type': 'text', 'text': system, 'cache_control': {'type': 'ephemeral'}}],
            messages=[{'role': 'user', 'content': blocks}],
        )
        u = resp.usage
        log.info('Claude: %s in (%s cached), %s out, stop=%s', u.input_tokens,
                 getattr(u, 'cache_read_input_tokens', 0), u.output_tokens, resp.stop_reason)
        return ''.join(b.text for b in resp.content if b.type == 'text').strip()

    def write(self, repo: DataRepo, slug: str, number: int, transcript: str, table_notes: str = '',
              feedback: str | None = None, draft: str | None = None, notes: str | None = None) -> tuple[str, str]:
        """Returns (notes, synopsis)."""
        settings = repo.settings()
        model = settings.get('model') or 'claude-sonnet-5-5'
        max_out = int(settings.get('maxOutputTokens') or 6000)
        system = _system(repo, slug)
        reference = {'type': 'text', 'text': _reference_block(repo, slug, number),
                     'cache_control': {'type': 'ephemeral'}}

        extra = f'\n\n<table_notes>\nNotes taken at the table with Craig\'s /note command:\n{table_notes.strip()}\n</table_notes>' \
            if table_notes.strip() else ''

        if len(transcript) <= MAX_TRANSCRIPT_CHARS:
            source = {'type': 'text', 'text': f'<transcript>\n{transcript}\n</transcript>{extra}',
                      'cache_control': {'type': 'ephemeral'}}
            if notes is None:
                notes = self._call(model, system, [reference, source, {'type': 'text', 'text': NOTES_INSTRUCTIONS}], 6000)
            blocks = [reference, source, {'type': 'text', 'text': f'<notes>\n{notes}\n</notes>'}]
        else:
            if notes is None:
                part_notes = []
                parts = _split(transcript, MAX_TRANSCRIPT_CHARS)
                for i, part in enumerate(parts, 1):
                    src = {'type': 'text', 'text': f'<transcript part="{i} of {len(parts)}">\n{part}\n</transcript>{extra}'}
                    part_notes.append(self._call(model, system, [reference, src, {'type': 'text', 'text': NOTES_INSTRUCTIONS}], 6000))
                notes = '\n\n'.join(f'# Part {i}\n\n{n}' for i, n in enumerate(part_notes, 1))
            blocks = [reference, {'type': 'text', 'text': f'The transcript was too long to include, so work from these notes.\n\n<notes>\n{notes}\n</notes>{extra}'}]

        if feedback and draft:
            blocks.append({'type': 'text', 'text': SYNOPSIS_INSTRUCTIONS})
            blocks.append({'type': 'text', 'text': REDRAFT_INSTRUCTIONS.format(draft=draft, feedback=feedback)})
        else:
            blocks.append({'type': 'text', 'text': SYNOPSIS_INSTRUCTIONS})
        synopsis = clean(self._call(model, system, blocks, max_out))
        if len(synopsis.split()) > MAX_WORDS:
            # Long sessions pull the draft long however firmly the instructions say otherwise.
            log.info('Draft is %d words; asking for a shorter one', len(synopsis.split()))
            blocks.append({'type': 'text', 'text': TRIM_INSTRUCTIONS.format(
                draft=synopsis, words=len(synopsis.split()))})
            synopsis = clean(self._call(model, system, blocks, max_out))
        return notes, synopsis

    def write_from_outline(self, repo: DataRepo, slug: str, number: int, outline: str,
                       feedback: str | None = None, draft: str | None = None) -> str:
        """One pass: the outline is already the notes, so Claude writes the synopsis straight from it."""
        settings = repo.settings()
        model = settings.get('model') or 'claude-sonnet-5-5'
        max_out = int(settings.get('maxOutputTokens') or 6000)
        blocks = [{'type': 'text', 'text': _reference_block(repo, slug, number), 'cache_control': {'type': 'ephemeral'}},
                  {'type': 'text', 'text': OUTLINE_INSTRUCTIONS.format(outline=outline.strip())}]
        if feedback and draft:
            blocks.append({'type': 'text', 'text': OUTLINE_REDRAFT_INSTRUCTIONS.format(draft=draft, feedback=feedback)})
        return clean(self._call(model, _system(repo, slug), blocks, max_out))


def clean(text: str) -> str:
    text = text.strip()
    text = re.sub(r'^(#+\s*)?(Session\s+\d+.*|Synopsis.*)\n+', '', text, flags=re.I)
    return text.strip() + '\n'


def _split(text: str, size: int) -> list[str]:
    lines, parts, cur = text.split('\n'), [], []
    count = 0
    for line in lines:
        if count + len(line) > size and cur:
            parts.append('\n'.join(cur))
            cur, count = [], 0
        cur.append(line)
        count += len(line) + 1
    if cur:
        parts.append('\n'.join(cur))
    return parts
