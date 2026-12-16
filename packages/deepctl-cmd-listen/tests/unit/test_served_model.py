"""The model that served a Flux stream, read from the ``Connected`` frame.

A Flux model name with no version (``flux-general-en``) resolves on the
server to a versioned one, and which version that is changes over time. The
server names the resolved model in the first frame of a ``/v2/listen``
stream:

    {"type": "Connected", "model_info": [{"uuid": "...", "name": "..."}]}

``model_info`` is optional, and the server leaves it out when it has nothing
to report. The frames here are written from the API spec, not captured from
the API.
"""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest
from deepctl_cmd_listen import messages as msg
from deepctl_cmd_listen.command import ListenCommand, _served_model
from deepctl_core import Config, output

from .test_listen_command import _install_websockets, _stdin_pipe
from .test_live_command import _fmt, _Replay, _results, _stream

UUID = "7f3c1a52-9d0e-4b8a-a6c1-2e5d8f904b17"
REQUESTED = "flux-general-en"
SERVED = "flux-general-en-v1.0"


def _connected(model_info=...):
    frame = {"type": "Connected", "request_id": "r-1", "sequence_id": 0}
    if model_info is not ...:
        frame["model_info"] = model_info
    return json.dumps(frame)


def _named(name):
    return [{"uuid": UUID, "name": name}]


def _end_of_turn(text):
    return json.dumps(
        {"type": "TurnInfo", "event": "EndOfTurn", "turn_index": 0, "transcript": text}
    )


@pytest.fixture
def command():
    return ListenCommand()


@pytest.fixture(autouse=True)
def plain_output(monkeypatch):
    """INFO lines print, and in the form a person sees."""
    monkeypatch.setitem(output._output_config, "quiet", False)
    monkeypatch.setitem(output._output_config, "agentic", False)


def _receive(command, frame, state, *, requested=REQUESTED):
    command._handle_ws_message(
        frame,
        [],
        diarize=False,
        interim=False,
        v2_state=state,
        requested_model=requested,
    )


# ── Reading model_info ─────────────────────────────────────────────────────


def test_the_name_of_the_one_entry_is_the_served_model():
    assert _served_model(_named(SERVED)) == SERVED


@pytest.mark.parametrize(
    "info",
    [
        None,  # the field is absent
        [],
        {},
        {"a": {"name": "nova-3", "version": "x"}},  # the prerecorded shape
        "flux-general-en-v1.0",
        [None],
        ["flux-general-en-v1.0"],
        [{"uuid": UUID}],
        [{"uuid": UUID, "name": None}],
        [{"uuid": UUID, "name": 15}],
        [{"uuid": UUID, "name": "   "}],
    ],
)
def test_anything_else_is_no_served_model(info):
    assert _served_model(info) is None


def test_an_entry_with_no_name_is_passed_over():
    assert _served_model([{"uuid": UUID}, *_named(SERVED)]) == SERVED


def test_a_name_reaches_the_terminal_as_one_printable_line():
    """The name is server text: no escape sequence or newline survives."""
    assert _served_model(_named("flux\x1b[31m-en\nv1.0")) == "flux?[31m-en?v1.0"


# ── The Connected frame ────────────────────────────────────────────────────


def test_a_version_the_user_did_not_name_is_reported_on_stderr(command, capsys):
    state = command._new_v2_state()
    _receive(command, _connected(_named(SERVED)), state)
    captured = capsys.readouterr()
    assert state["served_model"] == SERVED
    assert captured.out == ""
    assert (
        msg.N_LISTEN_SERVED_MODEL.format(served=SERVED, requested=REQUESTED)
        in captured.err
    )


def test_the_model_asked_for_is_recorded_without_a_line(command, capsys):
    state = command._new_v2_state()
    _receive(command, _connected(_named(SERVED)), state, requested=SERVED)
    captured = capsys.readouterr()
    assert state["served_model"] == SERVED
    assert captured.out == captured.err == ""


@pytest.mark.parametrize("frame", [_connected(), _connected([])])
def test_a_server_that_does_not_report_the_model_changes_nothing(
    command, capsys, frame
):
    state = command._new_v2_state()
    _receive(command, frame, state)
    captured = capsys.readouterr()
    assert state["served_model"] is None
    assert captured.out == captured.err == ""


def test_the_line_prints_once_per_stream(command, capsys):
    state = command._new_v2_state()
    _receive(command, _connected(_named(SERVED)), state)
    _receive(command, _connected(_named("another-model")), state)
    assert state["served_model"] == SERVED
    assert capsys.readouterr().err.count("Served by") == 1


def test_quiet_hides_the_line_and_keeps_the_record(command, capsys, monkeypatch):
    monkeypatch.setitem(output._output_config, "quiet", True)
    state = command._new_v2_state()
    _receive(command, _connected(_named(SERVED)), state)
    assert state["served_model"] == SERVED
    assert capsys.readouterr().err == ""


def test_an_agent_reads_it_as_an_info_line(command, capsys, monkeypatch):
    monkeypatch.setitem(output._output_config, "agentic", True)
    _receive(command, _connected(_named(SERVED)), command._new_v2_state())
    assert capsys.readouterr().err.startswith("INFO: Served by ")


def test_names_are_printed_as_text_not_markup(command, capsys):
    state = command._new_v2_state()
    _receive(
        command,
        _connected(_named("flux-[bold]en[/bold]")),
        state,
        requested="flux-[red]x[/red]",
    )
    err = capsys.readouterr().err
    assert "flux-[bold]en[/bold]" in err
    assert "flux-[red]x[/red]" in err


def test_a_stderr_that_fails_does_not_end_the_stream(command, monkeypatch):
    def broken(*_args, **_kwargs):
        raise OSError("stderr is gone")

    monkeypatch.setattr("deepctl_cmd_listen.command.print_info", broken)
    state = command._new_v2_state()
    _receive(command, _connected(_named(SERVED)), state)
    assert state["served_model"] == SERVED


def test_a_stream_that_is_not_flux_ignores_the_frame(command, capsys):
    command._handle_ws_message(
        _connected(_named(SERVED)),
        [],
        diarize=False,
        interim=False,
        requested_model="nova-3",
    )
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


# ── The result ─────────────────────────────────────────────────────────────


def _flux_result(command, monkeypatch, frames):
    _stdin_pipe(monkeypatch, b"\0" * 3200)
    _install_websockets(monkeypatch, _Replay(frames))
    return _stream(command, model=REQUESTED, api_version=2, interim=False)


def test_the_json_result_names_both_models(command, monkeypatch, capsys):
    """``model`` stays what was asked for; ``served_model`` is added. stdout
    holds the one result, and the line about the model is on stderr."""
    _fmt(monkeypatch, "json")
    result = _flux_result(
        command,
        monkeypatch,
        [_connected(_named(SERVED)), _end_of_turn("hello world")],
    )
    assert capsys.readouterr().out == ""
    command.output_result(result, Mock(spec=Config))
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "success"
    assert payload["model"] == REQUESTED
    assert payload["served_model"] == SERVED
    assert payload["transcript"] == "hello world"


def test_the_yaml_result_names_the_served_model(command, monkeypatch, capsys):
    import yaml

    _fmt(monkeypatch, "yaml")
    result = _flux_result(
        command, monkeypatch, [_connected(_named(SERVED)), _end_of_turn("hi")]
    )
    command.output_result(result, Mock(spec=Config))
    assert yaml.safe_load(capsys.readouterr().out)["served_model"] == SERVED


def test_the_result_has_no_field_when_the_server_reports_no_model(
    command, monkeypatch, capsys
):
    _fmt(monkeypatch, "json")
    result = _flux_result(command, monkeypatch, [_connected(), _end_of_turn("hello")])
    command.output_result(result, Mock(spec=Config))
    payload = json.loads(capsys.readouterr().out)
    assert payload["model"] == REQUESTED
    assert "served_model" not in payload


def test_a_stream_on_another_model_has_no_field(command, monkeypatch, capsys):
    """Only Flux reports a served model, even if a frame claims one."""
    _fmt(monkeypatch, "json")
    _stdin_pipe(monkeypatch, b"\0" * 3200)
    _install_websockets(
        monkeypatch, _Replay([_connected(_named(SERVED)), *_results("hello")])
    )
    result = _stream(command)
    command.output_result(result, Mock(spec=Config))
    payload = json.loads(capsys.readouterr().out)
    assert payload["model"] == "nova-3"
    assert "served_model" not in payload


def test_a_person_sees_the_line_and_then_the_transcript(command, monkeypatch, capsys):
    _fmt(monkeypatch, "default", "default")
    _flux_result(
        command,
        monkeypatch,
        [_connected(_named(SERVED)), _end_of_turn("hello world")],
    )
    captured = capsys.readouterr()
    assert captured.out == "hello world\n"
    assert f"Served by {SERVED} (requested {REQUESTED})." in captured.err
