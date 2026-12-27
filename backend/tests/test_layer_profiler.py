"""Tests for the static layer model (backend/layer_profiler.py).

Self-contained: puts the backend dir on sys.path itself so the suite runs
with plain `python -m pytest` from either the repo root or backend/. Nothing
here imports the FastAPI app, so it needs no third-party packages.
"""

import json
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

from layer_profiler import LAYER_INSTRUCTIONS, profile_layers  # noqa: E402


def instructions(layers):
    return [layer["instruction"] for layer in layers]


def lines_of(layers):
    return [layer["line"] for layer in layers]


# --- empty / degenerate input ------------------------------------------------


def test_empty_input_produces_no_layers():
    assert profile_layers("") == []
    assert profile_layers("   \n\n  ") == []
    assert profile_layers(None) == []


def test_comments_and_blank_lines_only():
    assert profile_layers("# just a comment\n\n   \n# another\n") == []


def test_config_only_dockerfile_has_no_layers():
    dockerfile = (
        "# syntax=docker/dockerfile:1\n"
        "FROM python:3.11-slim-bookworm\n"
        "ARG VERSION=1\n"
        "ENV PYTHONUNBUFFERED=1\n"
        "LABEL org.opencontainers.image.title=demo\n"
        "WORKDIR /app\n"
        "USER appuser\n"
        "EXPOSE 8000\n"
        "VOLUME /data\n"
        "STOPSIGNAL SIGTERM\n"
        "HEALTHCHECK CMD curl -f http://localhost:8000/ || exit 1\n"
        'CMD ["uvicorn", "main:app"]\n'
        'ENTRYPOINT ["/entrypoint.sh"]\n'
        "SHELL [\"/bin/bash\", \"-c\"]\n"
    )
    assert profile_layers(dockerfile) == []


# --- one layer per RUN / COPY / ADD ------------------------------------------


def test_each_layer_instruction_produces_exactly_one_layer():
    dockerfile = (
        "FROM alpine:3.20\n"
        "RUN apk add --no-cache curl\n"
        "COPY app.py /app/app.py\n"
        "ADD payload.tar.gz /opt/\n"
    )
    layers = profile_layers(dockerfile)
    assert instructions(layers) == ["RUN", "COPY", "ADD"]
    assert [layer["index"] for layer in layers] == [1, 2, 3]
    assert lines_of(layers) == [2, 3, 4]


def test_layer_instruction_set_is_exactly_run_copy_add():
    assert LAYER_INSTRUCTIONS == {"RUN", "COPY", "ADD"}


def test_instruction_matching_is_case_insensitive():
    dockerfile = "FROM alpine:3.20\nrun echo hi\nCopy a b\nadd c d\n"
    assert instructions(profile_layers(dockerfile)) == ["RUN", "COPY", "ADD"]


def test_onbuild_does_not_create_a_layer():
    dockerfile = "FROM alpine:3.20\nONBUILD RUN apk add curl\nONBUILD COPY . /src\n"
    assert profile_layers(dockerfile) == []


# --- continuations -----------------------------------------------------------


def test_continuation_lines_do_not_create_extra_layers():
    dockerfile = (
        "FROM ubuntu:24.04\n"
        "RUN apt-get update && \\\n"
        "    apt-get install -y curl && \\\n"
        "    rm -rf /var/lib/apt/lists/*\n"
        'CMD ["app"]\n'
    )
    layers = profile_layers(dockerfile)
    assert instructions(layers) == ["RUN"]
    assert layers[0]["line"] == 2


def test_a_continuation_line_starting_with_run_is_not_an_instruction():
    # Without joining, the second line would parse as its own RUN.
    dockerfile = "FROM alpine:3.20\nRUN echo one && \\\nRUN echo two\n"
    layers = profile_layers(dockerfile)
    assert instructions(layers) == ["RUN"]
    assert layers[0]["line"] == 2
    assert "echo two" in layers[0]["text"]


def test_comments_between_instructions_keep_original_line_numbers():
    dockerfile = (
        "FROM alpine:3.20\n"
        "\n"
        "# install curl\n"
        "RUN apk add --no-cache curl\n"
        "\n"
        "COPY app /app\n"
    )
    assert lines_of(profile_layers(dockerfile)) == [4, 6]


# --- heredocs ----------------------------------------------------------------


def test_heredoc_body_is_not_parsed_as_instructions():
    dockerfile = (
        "FROM alpine:3.20\n"
        "RUN <<EOF\n"
        "RUN apk add --no-cache curl\n"
        "COPY . /src\n"
        "EOF\n"
        "COPY real /real\n"
    )
    layers = profile_layers(dockerfile)
    assert instructions(layers) == ["RUN", "COPY"]
    assert lines_of(layers) == [2, 6]


def test_heredoc_without_terminator_does_not_swallow_the_file():
    # "<<" as ordinary shell text - no terminator exists, so nothing is skipped.
    dockerfile = "FROM alpine:3.20\nRUN echo 'a << b'\nCOPY real /real\n"
    layers = profile_layers(dockerfile)
    assert instructions(layers) == ["RUN", "COPY"]


def test_heredoc_with_dash_terminator():
    dockerfile = (
        "FROM alpine:3.20\n"
        "RUN <<-EOF\n"
        "RUN apk add curl\n"
        "\tEOF\n"
        "COPY real /real\n"
    )
    assert instructions(profile_layers(dockerfile)) == ["RUN", "COPY"]


# --- stages ------------------------------------------------------------------


def test_layers_carry_their_stage_name_and_index():
    dockerfile = (
        "FROM python:3.11-slim AS builder\n"
        "RUN pip wheel -r requirements.txt -w /wheels\n"
        "FROM python:3.11-slim AS runtime\n"
        "COPY --from=builder /wheels /wheels\n"
        "RUN pip install --no-index /wheels/*.whl\n"
    )
    layers = profile_layers(dockerfile)
    assert [layer["stage"] for layer in layers] == ["builder", "runtime", "runtime"]
    assert [layer["stage_index"] for layer in layers] == [0, 1, 1]


def test_unnamed_stages_are_numbered():
    dockerfile = "FROM alpine:3.20\nRUN echo a\nFROM alpine:3.20\nRUN echo b\n"
    layers = profile_layers(dockerfile)
    assert [layer["stage"] for layer in layers] == ["0", "1"]


def test_copy_from_an_earlier_stage_is_a_layer_of_the_current_stage():
    dockerfile = (
        "FROM alpine:3.20 AS build\n"
        "RUN make\n"
        "FROM scratch\n"
        "COPY --from=build /out /out\n"
    )
    layers = profile_layers(dockerfile)
    assert layers[-1]["stage"] == "1"
    assert layers[-1]["stage_index"] == 1


def test_layer_before_any_from_does_not_crash():
    layers = profile_layers("RUN echo orphan\n")
    assert instructions(layers) == ["RUN"]
    assert layers[0]["stage"] == "0"


# --- honesty about sizes -----------------------------------------------------


def test_no_layer_ever_reports_a_fabricated_size():
    dockerfile = (
        "FROM alpine:3.20\n"
        "RUN apk add --no-cache curl\n"
        "COPY . /app\n"
        "ADD https://example.com/big.tar.gz /opt/\n"
    )
    layers = profile_layers(dockerfile)
    assert layers
    for layer in layers:
        assert layer["size_bytes"] is None
        assert isinstance(layer["size_reason"], str) and layer["size_reason"]


def test_report_is_json_serialisable():
    layers = profile_layers("FROM alpine:3.20\nRUN echo hi\nCOPY a b\n")
    assert json.loads(json.dumps(layers)) == layers


# --- layer-folding hint ------------------------------------------------------


def test_consecutive_runs_in_one_stage_get_a_fold_hint():
    dockerfile = (
        "FROM alpine:3.20\n"
        "RUN apk add --no-cache curl\n"
        "RUN apk add --no-cache git\n"
        "COPY . /app\n"
    )
    layers = profile_layers(dockerfile)
    assert layers[0]["notes"] == []
    assert len(layers[1]["notes"]) == 1
    assert "saves a layer" in layers[1]["notes"][0]
    assert layers[2]["notes"] == []


def test_runs_in_different_stages_get_no_fold_hint():
    dockerfile = "FROM alpine:3.20 AS a\nRUN echo one\nFROM alpine:3.20 AS b\nRUN echo two\n"
    layers = profile_layers(dockerfile)
    assert all(layer["notes"] == [] for layer in layers)


def test_non_run_instruction_resets_the_fold_hint():
    dockerfile = (
        "FROM alpine:3.20\n"
        "RUN echo one\n"
        "COPY a b\n"
        "RUN echo two\n"
    )
    layers = profile_layers(dockerfile)
    assert layers[0]["notes"] == []
    assert layers[2]["notes"] == []


# --- escape directive --------------------------------------------------------


def test_backtick_escape_directive_is_honoured():
    dockerfile = (
        "# escape=`\n"
        "FROM alpine:3.20\n"
        "RUN echo one && `\n"
        "    echo two\n"
        'CMD ["app"]\n'
    )
    layers = profile_layers(dockerfile)
    assert instructions(layers) == ["RUN"]
    assert layers[0]["line"] == 3


def test_syntax_directive_does_not_shift_line_numbers():
    dockerfile = "# syntax=docker/dockerfile:1\nFROM alpine:3.20\nRUN echo hi\n"
    layers = profile_layers(dockerfile)
    assert instructions(layers) == ["RUN"]
    assert layers[0]["line"] == 3


def test_escape_directive_after_a_comment_is_not_honoured():
    # Docker stops looking for parser directives once a comment is seen.
    dockerfile = "# a plain comment\n# escape=`\nFROM alpine:3.20\nRUN echo one\n"
    layers = profile_layers(dockerfile)
    assert instructions(layers) == ["RUN"]
    assert layers[0]["line"] == 4


# --- long text ---------------------------------------------------------------


def test_long_instruction_text_is_truncated():
    long_arg = "x" * 600
    layers = profile_layers(f"FROM alpine:3.20\nRUN {long_arg}\n")
    assert len(layers[0]["text"]) <= 240
    assert layers[0]["text"].endswith("...")


# --- regression guard on the repo's own Dockerfiles --------------------------


def test_repo_dockerfiles_profile_sensibly():
    # backend/Dockerfile is not touched by any open PR, so pin it exactly:
    # COPY requirements.txt, RUN pip install, COPY . .
    backend = (BACKEND_DIR / "Dockerfile").read_text()
    layers = profile_layers(backend)
    assert instructions(layers) == ["COPY", "RUN", "COPY"]
    assert lines_of(layers) == [9, 10, 12]
    assert all(layer["size_bytes"] is None for layer in layers)

    # frontend/Dockerfile is being rewritten by an open PR, so only assert the
    # invariants that survive any edit to it.
    frontend = (REPO_ROOT / "frontend" / "Dockerfile").read_text()
    frontend_layers = profile_layers(frontend)
    assert frontend_layers
    assert set(instructions(frontend_layers)) <= {"RUN", "COPY", "ADD"}
    assert all(layer["size_bytes"] is None for layer in frontend_layers)
    assert [layer["index"] for layer in frontend_layers] == list(
        range(1, len(frontend_layers) + 1)
    )
