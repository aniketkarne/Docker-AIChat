"""Static layer model for a Dockerfile.

BuildKit writes a filesystem layer for every ``RUN``, ``COPY`` and ``ADD``
instruction. Every other instruction (``FROM``, ``ENV``, ``ARG``, ``LABEL``,
``EXPOSE``, ``USER``, ``WORKDIR``, ``VOLUME``, ``CMD``, ``ENTRYPOINT``,
``HEALTHCHECK``, ``ONBUILD``, ``STOPSIGNAL``, ``SHELL``) only updates image
configuration and creates no layer.

What this module can tell you:

* Which instructions create layers, in order, with the source line each one
  starts on.
* Which build stage each layer belongs to.
* Which consecutive ``RUN`` instructions in one stage could be folded into a
  single ``RUN`` to save a layer.

What it cannot tell you:

* The byte size of a layer. That is not a property of the Dockerfile - it
  depends on what a command downloads, what the build context holds and what
  the base image already contains. ``size_bytes`` is therefore always ``None``
  rather than a number this module invented. Real sizes need a build plus
  ``docker history --format '{{.Size}}' <image>``.
"""

import re

# Instructions that write a filesystem layer.
LAYER_INSTRUCTIONS = frozenset({"RUN", "COPY", "ADD"})

# Instructions that only update image configuration.
CONFIG_INSTRUCTIONS = frozenset(
    {
        "FROM",
        "ENV",
        "ARG",
        "LABEL",
        "EXPOSE",
        "USER",
        "WORKDIR",
        "VOLUME",
        "CMD",
        "ENTRYPOINT",
        "HEALTHCHECK",
        "ONBUILD",
        "STOPSIGNAL",
        "SHELL",
    }
)

# Parser directives are only recognised before the first comment, blank line
# or instruction.
_DIRECTIVE_RE = re.compile(r"^#\s*(syntax|escape|check)\s*=\s*(\S+)\s*$", re.IGNORECASE)

_INSTRUCTION_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_]*)\s*(.*)$", re.DOTALL)

_FROM_RE = re.compile(
    r"^(?:--platform=\S+\s+)?(?P<image>\S+)(?:\s+AS\s+(?P<alias>[A-Za-z0-9][A-Za-z0-9_.-]*))?\s*$",
    re.IGNORECASE,
)

# A shell heredoc redirect. ``<<-`` strips leading tabs from the terminator.
_HEREDOC_RE = re.compile(r"<<(-?)\s*[\"']?([A-Za-z_][A-Za-z0-9_]*)[\"']?")

_SIZE_REASON = {
    "RUN": "depends on what the command downloads and writes; needs a build to measure",
    "COPY": "depends on what the build context holds at build time; needs a build to measure",
    "ADD": "depends on the source - a local path, an archive to extract, or a URL to download",
}

_MAX_TEXT = 240


def _parse_escape_directive(lines):
    """Return the line-continuation character for this Dockerfile."""
    for raw in lines:
        match = _DIRECTIVE_RE.match(raw.strip())
        if not match:
            break
        if match.group(1).lower() == "escape" and match.group(2) in ("\\", "`"):
            return match.group(2)
    return "\\"


def _heredoc_delimiters(instruction, arguments):
    """Return the heredoc terminators opened by this instruction's arguments."""
    if instruction not in LAYER_INSTRUCTIONS:
        return []
    return [match.group(2) for match in _HEREDOC_RE.finditer(arguments)]


def _consume_heredoc(lines, index, delimiters):
    """Skip heredoc bodies starting at ``index``.

    Returns the index of the first line after the last terminator. A
    delimiter with no matching terminator is ignored so that ``<<`` used as
    plain shell syntax never swallows the rest of the file.
    """
    for delimiter in delimiters:
        cursor = index
        while cursor < len(lines):
            if lines[cursor].strip() == delimiter:
                index = cursor + 1
                break
            cursor += 1
        else:
            # No terminator - treat the line as ordinary shell text.
            return index
    return index


def _logical_instructions(text):
    """Yield ``(lineno, instruction, arguments)`` for every instruction.

    Continuation lines are joined, comments and blank lines are skipped, and
    heredoc bodies are consumed so that a ``RUN`` inside one is never read as
    an instruction of its own. ``lineno`` is the 1-based line the instruction
    starts on in the original text.
    """
    lines = text.splitlines()
    escape = _parse_escape_directive(lines)
    index = 0
    total = len(lines)

    while index < total:
        raw = lines[index]
        lineno = index + 1
        index += 1

        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue

        parts = [stripped]
        while parts[-1].endswith(escape) and index < total:
            parts[-1] = parts[-1][: -len(escape)]
            parts.append(lines[index].strip())
            index += 1

        joined = " ".join(part for part in parts if part).strip()
        match = _INSTRUCTION_RE.match(joined)
        if not match:
            continue

        instruction = match.group(1).upper()
        arguments = match.group(2).strip()
        yield lineno, instruction, arguments

        index = _consume_heredoc(lines, index, _heredoc_delimiters(instruction, arguments))


def _truncate(text):
    if len(text) <= _MAX_TEXT:
        return text
    return text[: _MAX_TEXT - 3] + "..."


def profile_layers(dockerfile):
    """Return one dict per filesystem layer the Dockerfile creates.

    Each dict carries ``index`` (1-based over the whole Dockerfile),
    ``instruction``, ``stage``, ``stage_index``, ``line``, ``text``,
    ``size_bytes`` (always ``None`` - see the module docstring),
    ``size_reason`` and ``notes``.
    """
    if not dockerfile or not str(dockerfile).strip():
        return []

    text = str(dockerfile)
    layers = []
    stage_index = -1
    stage_name = None
    previous_run_stage = None

    for lineno, instruction, arguments in _logical_instructions(text):
        if instruction == "FROM":
            stage_index += 1
            from_match = _FROM_RE.match(arguments)
            alias = from_match.group("alias") if from_match else None
            stage_name = alias or str(stage_index)
            previous_run_stage = None
            continue

        if instruction not in LAYER_INSTRUCTIONS:
            continue

        if stage_name is None:
            # A layer instruction before any FROM - Docker rejects this, but
            # report it against a synthetic stage rather than crashing.
            stage_index = 0
            stage_name = "0"

        notes = []
        if instruction == "RUN" and previous_run_stage == stage_name:
            notes.append(
                "consecutive RUN in the same stage - folding it into the previous "
                "RUN with && saves a layer"
            )
        previous_run_stage = stage_name if instruction == "RUN" else None

        layers.append(
            {
                "index": len(layers) + 1,
                "instruction": instruction,
                "stage": stage_name,
                "stage_index": stage_index,
                "line": lineno,
                "text": _truncate(f"{instruction} {arguments}".strip()),
                "size_bytes": None,
                "size_reason": _SIZE_REASON[instruction],
                "notes": notes,
            }
        )

    return layers


def profile(dockerfile):
    """Alias kept for callers that read better as ``profile(...)``."""
    return profile_layers(dockerfile)
