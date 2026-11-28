"""SongML parser - reads and validates SongML files.

Intentionally forgiving - focuses on extracting meaning rather than strict validation.
"""

from __future__ import annotations

__all__ = ["parse_songml", "is_bar_continuity_warning"]

import re
from typing import Final

from .ast import (
    Bar,
    ChordToken,
    Document,
    ParseError,
    Property,
    Section,
    TextBlock,
)

# Default property values
DEFAULT_TIME_SIGNATURE: Final[str] = "4/4"
DEFAULT_KEY: Final[str] = "Cmaj"
DEFAULT_TEMPO: Final[str] = "100"
DEFAULT_TITLE: Final[str] = "Untitled"

# Section header: [Name - N bars] with an optional trailing ", modifier"
# (e.g. ", same-row" — a layout hint understood by songml-serve).
SECTION_HEADER_RE: Final = re.compile(
    r"^\[(.+?)\s*-\s*(\d+)\s*bars?\s*(?:,\s*([\w-]+)\s*)?\]$", re.IGNORECASE
)
KNOWN_SECTION_MODIFIERS: Final[set[str]] = {"same-row"}

# Property line: "Name: value". Names start with a capital and may carry digits
# and hyphens after it (e.g. "Live-Bar-1", read by songml-serve's bar sync).
PROPERTY_RE: Final = re.compile(r"^([A-Z][A-Za-z0-9-]*)\s*:\s*(.+)$")


def is_comment_line(line: str) -> bool:
    """Check if a line is a full-line comment ('#' or '//' as its first non-space chars).

    Comment lines are recognized unconditionally, before any other line
    classification (property, section header, bar row) is attempted — even
    when they contain '|' characters that would otherwise look like a row.
    """
    stripped = line.strip()
    return stripped.startswith("#") or stripped.startswith("//")


def parse_songml(content: str) -> Document:
    """Parse SongML content into an abstract syntax tree.

    This is a single-pass parser that maintains persistent property state throughout
    the document. Properties declared earlier affect all subsequent sections until
    overridden.

    Args:
        content: Complete SongML document text

    Returns:
        Document object containing parsed properties, sections, and text blocks

    Raises:
        ParseError: If the document contains structural errors such as malformed
                    sections, invalid bar numbering, or timing conflicts

    Default property values:
        - Time: 4/4
        - Key: Cmaj
        - Tempo: 100
        - Title: Untitled

    Example:
        >>> content = '''
        ... Title: My Song
        ... Tempo: 120
        ... [Verse - 4 bars]
        ... | 0 | 1 | 2 | 3 |
        ... | C | F | G | C |
        ... '''
        >>> doc = parse_songml(content)
        >>> len(doc.items)
        3
    """
    lines = content.split("\n")

    # Initialize property state with defaults
    property_state: dict[str, str] = {
        "Time": DEFAULT_TIME_SIGNATURE,
        "Key": DEFAULT_KEY,
        "Tempo": DEFAULT_TEMPO,
        "Title": DEFAULT_TITLE,
    }

    document = Document()
    current_text_block: TextBlock | None = None
    current_section: Section | None = None
    # The section that just met its declared bar count, if the previous
    # structural line closed one. Carried across blank/comment lines only, so
    # the next structural line can blame it for a stray trailing bar row.
    just_completed: Section | None = None
    section_names_seen: set[str] = set()

    line_num = 0
    while line_num < len(lines):
        line = lines[line_num]

        # A completed section stays "blamable" across blank/comment lines but
        # not across any real content line.
        completed = just_completed
        if line.strip() and not is_comment_line(line):
            just_completed = None

        # Try to parse as property
        prop_match = PROPERTY_RE.match(line.strip())
        if prop_match:
            # Properties terminate sections
            if current_section:
                _finalize_section(current_section, document)
                current_section = None

            # Flush text block
            if current_text_block:
                document.items.append(current_text_block)
                current_text_block = None

            # Create property and update state
            prop_name = prop_match.group(1)
            prop_value = prop_match.group(2).strip()
            property_state[prop_name] = prop_value
            document.items.append(Property(prop_name, prop_value, line_num + 1))
            line_num += 1
            continue

        # Try to parse as section header
        section_match = SECTION_HEADER_RE.match(line.strip())
        if section_match:
            # Flush current section
            if current_section:
                _finalize_section(current_section, document)

            # Flush text block
            if current_text_block:
                document.items.append(current_text_block)
                current_text_block = None

            # Start new section
            section_name = section_match.group(1).strip()
            bar_count = int(section_match.group(2))
            modifier = section_match.group(3)

            # Warn on duplicate section names
            if section_names_seen and section_name in section_names_seen:
                document.warnings.append(
                    f'Line {line_num + 1}: Duplicate section name "{section_name}"'
                )
            section_names_seen.add(section_name)

            same_row = False
            if modifier:
                if modifier.lower() in KNOWN_SECTION_MODIFIERS:
                    same_row = True
                else:
                    document.warnings.append(
                        f'Line {line_num + 1}: Unknown section modifier "{modifier}"'
                    )

            current_section = Section(section_name, bar_count, [], line_num + 1, same_row)
            line_num += 1
            continue

        # Check for section header without bar count - this is an error
        invalid_section_match = re.match(r"^\[(.+?)\]$", line.strip())
        if invalid_section_match:
            section_name = invalid_section_match.group(1).strip()
            raise ParseError(
                f'Section "{section_name}" must declare bar count. Use format: [Section Name - N bars]',
                line_num + 1,
            )

        # Check if we're inside a section and this looks like a bar-delimited row
        # (comments never count as a row, even when they contain '|')
        if current_section and "|" in line and not is_comment_line(line):
            # Parse section content starting from this line
            line_num = _parse_section_content(lines, line_num, current_section, property_state)
            # A section closes as soon as its declared bar count is met; finalize
            # it now so any following lines are parsed as fresh top-level items
            # rather than being absorbed into this (already complete) section.
            if len(current_section.bars) >= current_section.bar_count:
                _finalize_section(current_section, document)
                just_completed = current_section
                current_section = None
            continue

        # A bar row with no section to hold it: don't fold it silently into a
        # text block. Either a section header is missing above it, or the
        # section it belongs to already met its declared bar count.
        if "|" in line and not is_comment_line(line):
            if completed is not None:
                raise ParseError(
                    f'Section "{completed.name}" already has its declared '
                    f"{completed.bar_count} bars; this extra bar row belongs to no "
                    "section (miscounted bars, or a missing section header?)",
                    line_num + 1,
                )
            raise ParseError(
                "Bar row outside any section - missing a section header above it?",
                line_num + 1,
            )

        # Otherwise, accumulate as text block
        if current_section:
            # This shouldn't happen - section without bars?
            # We'll let _finalize_section catch this
            pass

        if not current_text_block:
            current_text_block = TextBlock([], line_num + 1)
        current_text_block.lines.append(line)
        line_num += 1

    # Finalize any remaining blocks
    if current_section:
        _finalize_section(current_section, document)
    if current_text_block:
        document.items.append(current_text_block)

    # Validate bar numbering continuity across sections
    _validate_bar_continuity(document)

    return document


def _finalize_section(section: Section, document: Document) -> None:
    """Finalize section: validate bars exist, synthesize empty bars if needed."""
    if not section.bars:
        raise ParseError(f'Section "{section.name}" has no bars', section.line_number)

    # Synthesize empty bars if declared count > parsed count
    if len(section.bars) < section.bar_count:
        last_bar_num = section.bars[-1].number if section.bars else -1
        num_to_synthesize = section.bar_count - len(section.bars)
        for i in range(num_to_synthesize):
            section.bars.append(
                Bar(
                    number=last_bar_num + 1 + i,
                    chords=[],
                    lyrics=None,
                    line_number=section.line_number,
                )
            )
    elif len(section.bars) > section.bar_count:
        raise ParseError(
            f'Section "{section.name}" declares {section.bar_count} bars but has {len(section.bars)}',
            section.line_number,
        )

    document.items.append(section)


def _parse_section_content(
    lines: list[str],
    start_line: int,
    section: Section,
    property_state: dict[str, str],
) -> int:
    """Parse section content (multi-group bar-number/chord/lyric rows).

    Returns the line number to continue parsing from.
    """
    line_num = start_line

    while line_num < len(lines):
        line = lines[line_num]

        # Check if this line ends the section
        if not line.strip():
            line_num += 1
            continue

        # Comments are never parsed as structural content, even with '|' in them
        if is_comment_line(line):
            line_num += 1
            continue

        # Property line terminates section
        if PROPERTY_RE.match(line.strip()):
            break

        # New section header terminates current section
        if SECTION_HEADER_RE.match(line.strip()):
            break

        # No '|', and not blank / comment / property / section header (all
        # handled above): the parser can't place this line inside a section.
        # Bail instead of silently skipping it — a mistyped section header such
        # as "[V2 4 bars]" (missing the "-") or "[V2 - 4 bar]" lands here, and
        # quietly dropping it lets the next section's rows bleed into this one.
        # Free text belongs outside section bodies, or in a comment ("#" / "//").
        if "|" not in line:
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                raise ParseError(
                    f'Section "{stripped[1:-1].strip()}" must declare bar count. '
                    "Use format: [Section Name - N bars]",
                    line_num + 1,
                )
            raise ParseError(
                f'Unexpected text inside section "{section.name}": {stripped!r}. '
                "Inside a section only bar rows, comments, and blank lines are "
                "allowed; a section header must match [Name - N bars].",
                line_num + 1,
            )

        # Parse a row group: bar-numbers, chords, optional lyrics
        line_num = _parse_row_group(lines, line_num, section, property_state)

        # A section is complete once its declared bar count is reached. Stop here
        # so whatever follows is parsed as a fresh top-level item rather than
        # being absorbed into this section. _finalize_section (via the caller)
        # raises if this group overshot the declared count.
        if len(section.bars) >= section.bar_count:
            break

    return line_num


def _skip_comment_lines(lines: list[str], line_num: int) -> int:
    """Advance past any comment lines. Comments are never structural content,
    even where a caller is looking one line ahead for a specific row type."""
    while line_num < len(lines) and is_comment_line(lines[line_num]):
        line_num += 1
    return line_num


def _parse_row_group(
    lines: list[str],
    start_line: int,
    section: Section,
    property_state: dict[str, str],
) -> int:
    """Parse one group of rows: bar-number row, chord row, optional lyric row."""
    line_num = start_line

    # First row: must be bar-numbers or chords
    first_row = lines[line_num]
    cells = _split_bar_row(first_row)

    # Check if first cell starts with digit = bar-number row
    if cells and cells[0].strip() and cells[0].strip()[0].isdigit():
        # This is a bar-number row
        bar_numbers = _parse_bar_number_row(cells, line_num + 1)
        line_num += 1
        line_num = _skip_comment_lines(lines, line_num)

        # Next row must be chords
        if line_num >= len(lines):
            raise ParseError("Bar-number row without following chord row", line_num)

        chord_row = lines[line_num]
        if "|" not in chord_row:
            raise ParseError("Expected chord row after bar-number row", line_num + 1)

        chord_cells = _split_bar_row(chord_row)
        if len(chord_cells) != len(bar_numbers):
            raise ParseError(
                f"Bar-number row has {len(bar_numbers)} cells, chord row has {len(chord_cells)}",
                line_num + 1,
            )

        line_num += 1
        line_num = _skip_comment_lines(lines, line_num)

        # Optional lyric row
        lyric_cells = None
        if line_num < len(lines) and "|" in lines[line_num]:
            next_row = lines[line_num]
            next_cells = _split_bar_row(next_row)

            # Check if this is a lyric row (first cell doesn't start with digit)
            if not (next_cells and next_cells[0].strip() and next_cells[0].strip()[0].isdigit()):
                lyric_cells = next_cells
                if len(lyric_cells) != len(bar_numbers):
                    raise ParseError(
                        f"Lyric row has {len(lyric_cells)} cells, expected {len(bar_numbers)}",
                        line_num + 1,
                    )
                line_num += 1

        # Create bars with timing inference
        _create_bars(section, bar_numbers, chord_cells, lyric_cells, property_state, start_line + 1)
    else:
        # No bar-number row - error for now (could auto-number in future)
        raise ParseError(
            "Section must start with bar-number row (first cell must contain digit)", line_num + 1
        )

    return line_num


def _split_bar_row(line: str) -> list[str]:
    """Split a bar-delimited row into cells."""
    # Remove leading/trailing pipes and split
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return line.split("|")


def _parse_bar_number_row(cells: list[str], line_number: int) -> list[int]:
    """Parse bar-number row: first cell sets counter, auto-increment, validate cells with numbers."""
    if not cells or not cells[0].strip():
        raise ParseError("Bar-number row: first cell must contain a number", line_number)

    first_num_text = cells[0].strip()
    if not first_num_text.isdigit():
        raise ParseError(
            f'Bar-number row: first cell must be a number, got "{first_num_text}"',
            line_number,
        )

    bar_numbers = []
    current_num = int(first_num_text)
    bar_numbers.append(current_num)

    for i, cell in enumerate(cells[1:], start=1):
        cell_text = cell.strip()
        if cell_text:
            # Cell has content - must be a number and must match expected
            if not cell_text.isdigit():
                raise ParseError(
                    f'Bar-number row: cell {i + 1} must be a number, got "{cell_text}"',
                    line_number,
                )
            actual_num = int(cell_text)
            expected_num = current_num + 1
            if actual_num != expected_num:
                raise ParseError(
                    f"Bar-number row: gap detected. Expected {expected_num}, got {actual_num}",
                    line_number,
                )
            current_num = actual_num
        else:
            # Empty cell - auto-increment
            current_num += 1
        bar_numbers.append(current_num)

    return bar_numbers


def _create_bars(
    section: Section,
    bar_numbers: list[int],
    chord_cells: list[str],
    lyric_cells: list[str] | None,
    property_state: dict[str, str],
    line_number: int,
) -> None:
    """Create Bar objects with timing inference."""
    time_sig = property_state.get("Time", "4/4")
    beats_per_bar = _parse_time_signature(time_sig, line_number)

    for i, bar_num in enumerate(bar_numbers):
        chord_text = chord_cells[i].strip()
        lyric_text = lyric_cells[i].strip() if lyric_cells else None

        # Parse chords and infer timing
        chord_tokens = _parse_chord_tokens(chord_text, beats_per_bar, line_number)

        bar = Bar(
            number=bar_num,
            chords=chord_tokens,
            lyrics=lyric_text if lyric_text else None,
            line_number=line_number,
        )
        section.bars.append(bar)


def _parse_time_signature(time_sig: str, line_number: int) -> int:
    """Parse time signature and return beats per bar."""
    match = re.match(r"^(\d+)/(\d+)$", time_sig.strip())
    if not match:
        raise ParseError(f'Invalid time signature format: "{time_sig}"', line_number)

    numerator = int(match.group(1))
    denominator = int(match.group(2))

    if denominator not in [4, 8]:
        raise ParseError(
            f"Time signature denominator must be 4 or 8, got {denominator}", line_number
        )

    return numerator


def _parse_chord_tokens(
    chord_text: str,
    beats_per_bar: int,
    line_number: int,
) -> list[ChordToken]:
    """Parse chord tokens with timing inference.

    Timing rules:
    - '.' = 1 beat (can be prefix, suffix, or standalone)
    - ';' after dots = +0.5 (e.g., '...;F' = 3.5 beats rest then F)
    - Formats: '...;F' (prefix), 'F....' (suffix), 'F . .' (separated)
    - Unmarked chords: first N-1 get 1 beat each, last fills remaining
    """
    if not chord_text:
        return []

    # Split on whitespace
    tokens = chord_text.split()
    if not tokens:
        return []

    chord_tokens = []
    current_beat = 0.0

    i = 0
    while i < len(tokens):
        token = tokens[i]

        # Check if this is a pure dot token or timing marker
        if token == ".":
            # Standalone dot = 1 beat rest
            current_beat += 1.0
            i += 1
            continue

        # Parse timing markers and extract chord text
        # Format 1: [.]*[;]?<chord>[.]* (prefix dots, optional semicolon, chord, suffix dots)
        prefix_dots = 0
        has_semicolon = False
        chord_start_idx = 0

        # Scan for prefix dots
        while chord_start_idx < len(token) and token[chord_start_idx] == ".":
            prefix_dots += 1
            chord_start_idx += 1

        # Check for semicolon after prefix dots
        if chord_start_idx < len(token) and token[chord_start_idx] == ";":
            has_semicolon = True
            chord_start_idx += 1

        # Extract chord text and count suffix dots
        chord_end_idx = len(token)
        while chord_end_idx > chord_start_idx and token[chord_end_idx - 1] == ".":
            chord_end_idx -= 1

        suffix_dots = len(token) - chord_end_idx
        chord_text_part = token[chord_start_idx:chord_end_idx]

        # Chord root case carries no meaning ("em7" and "Em7" are the same chord),
        # so repair the leading letter of the chord and, for slash chords, the
        # leading letter of the bass note too ("em7/g" -> "Em7/G"). This makes
        # casing transparent to every downstream consumer (voicing lookup,
        # MIDI/ABC export) without each of them needing their own forgiving
        # comparison.
        if chord_text_part and chord_text_part[0].islower():
            chord_text_part = chord_text_part[0].upper() + chord_text_part[1:]
        slash_idx = chord_text_part.find("/")
        if slash_idx != -1 and slash_idx + 1 < len(chord_text_part):
            bass_idx = slash_idx + 1
            if chord_text_part[bass_idx].islower():
                chord_text_part = (
                    chord_text_part[:bass_idx]
                    + chord_text_part[bass_idx].upper()
                    + chord_text_part[bass_idx + 1 :]
                )

        # A '.' or ';' left inside the chord text (after stripping prefix/suffix
        # timing markers) means two chords got stuck together without a space,
        # e.g. "Am7..Am7/C" instead of "Am7.. Am7/C". Reject rather than treat
        # the whole blob as one unresolvable chord symbol.
        if "." in chord_text_part or ";" in chord_text_part:
            raise ParseError(
                f'Invalid chord token "{token}": chords must be separated by whitespace '
                f'(e.g. "Am7.. Am7/C", not "Am7..Am7/C")',
                line_number,
            )

        # Calculate beat advancement from prefix timing markers
        prefix_beat_advance = prefix_dots + (0.5 if has_semicolon else 0.0)

        if chord_text_part:
            # This token has a chord
            # Advance position by prefix timing markers
            current_beat += prefix_beat_advance

            # Check for overflow
            if current_beat > beats_per_bar:
                raise ParseError(
                    f"Beat overflow: accumulated {current_beat} beats exceeds {beats_per_bar}",
                    line_number,
                )

            # Duration is determined by suffix dots or by last-chord-fills rule
            if suffix_dots > 0:
                # Explicit duration from suffix dots
                duration = float(suffix_dots)
            else:
                # Check if this is the last chord token (not counting standalone dots)
                is_last_chord = True
                for j in range(i + 1, len(tokens)):
                    next_token = tokens[j]
                    if next_token != ".":
                        # Check if next token has a chord (not just timing markers)
                        temp_idx = 0
                        while temp_idx < len(next_token) and next_token[temp_idx] in ".;":
                            temp_idx += 1
                        if temp_idx < len(next_token):
                            is_last_chord = False
                            break

                if is_last_chord:
                    # Last chord fills remaining (after accounting for any standalone dots ahead)
                    # Count standalone dots that follow
                    dots_ahead = sum(1 for j in range(i + 1, len(tokens)) if tokens[j] == ".")
                    duration = beats_per_bar - current_beat - dots_ahead
                else:
                    # Not last chord: gets 1 beat by default
                    duration = 1.0

            chord_tokens.append(
                ChordToken(text=chord_text_part, start_beat=current_beat, duration_beats=duration)
            )

            current_beat += duration
        else:
            # Pure rest notation (like '...;' without chord)
            current_beat += prefix_beat_advance
            if suffix_dots > 0:
                current_beat += suffix_dots

        i += 1

    return chord_tokens


# Marker substring identifying warnings produced by _validate_bar_continuity, so
# callers that auto-renumber bars (e.g. songml-format) can tell these apart from
# other warnings and drop them once they've fixed the numbering themselves.
_BAR_CONTINUITY_MARKER: Final[str] = "but should continue from bar"


def is_bar_continuity_warning(warning: str) -> bool:
    """Check whether a Document warning came from _validate_bar_continuity."""
    return _BAR_CONTINUITY_MARKER in warning


def _validate_bar_continuity(document: Document) -> None:
    """Validate that bar numbers continue sequentially across sections.

    Adds warnings to document if bar numbering restarts or has gaps between sections.
    Bar numbers should continue from the end of one section to the start of the next.
    """
    expected_next_bar = 1  # First section should start at 1

    for item in document.items:
        if not isinstance(item, Section):
            continue

        if not item.bars:
            continue

        first_bar_num = item.bars[0].number
        last_bar_num = item.bars[-1].number

        # Check if this section starts where we expect
        if first_bar_num != expected_next_bar:
            document.warnings.append(
                f'Line {item.line_number}: Section "{item.name}" starts at bar {first_bar_num}, '
                f"{_BAR_CONTINUITY_MARKER} {expected_next_bar}"
            )

        # Next section should start after the last bar of this section
        expected_next_bar = last_bar_num + 1
