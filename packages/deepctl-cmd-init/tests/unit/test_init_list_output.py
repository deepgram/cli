"""Tests for the output of dg init --list."""

import json
from unittest.mock import Mock, patch

import pytest
from deepctl_cmd_init.command import InitCommand
from deepctl_cmd_init.models import TemplateInfo, TemplateListResponse
from deepctl_core import AuthManager, Config, DeepgramClient, output


@pytest.mark.parametrize(
    ("format_type", "has_templates"),
    [("json", True), ("json", False), ("default", True)],
)
@patch("deepctl_cmd_init.command.templates_api")
def test_list_output(
    mock_api,
    format_type,
    has_templates,
    capsys,
    monkeypatch,
):
    templates = (
        [
            TemplateInfo(
                name="example",
                title="Example",
                description="Example template",
                language="python",
            )
        ]
        if has_templates
        else []
    )
    mock_api.list_templates.return_value = TemplateListResponse(
        total=len(templates), items=templates
    )
    monkeypatch.setitem(output._output_config, "format", format_type)
    monkeypatch.setitem(output._output_config, "quiet", False)

    config = Mock(spec=Config)
    init_command = InitCommand()
    result = init_command.handle(
        config=config,
        auth_manager=Mock(spec=AuthManager),
        client=Mock(spec=DeepgramClient),
        list=True,
    )
    init_command.output_result(result, config)

    stdout = capsys.readouterr().out
    if format_type == "json":
        assert json.loads(stdout) == [t.model_dump() for t in templates]
    else:
        assert "example" in stdout
        assert "1 template(s)" in stdout
