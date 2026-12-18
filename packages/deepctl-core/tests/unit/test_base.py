"""Unit tests for BaseCommand class."""

from typing import Any, Dict, List
from unittest.mock import MagicMock, Mock, patch

import click
import pytest
from click.testing import CliRunner
from deepctl_core import (
    AuthManager,
    BaseCommand,
    BaseResult,
    Config,
    DeepgramClient,
)
from deepctl_core.base_command import UnexpectedCommandError

# Mirrors the full key set of deepctl_core.output._output_config so a patched
# stand-in can't drift from the real global. Spread with a format override,
# e.g. {**_OUTPUT_CONFIG_DEFAULTS, "format": "json"}, at each patch site.
_OUTPUT_CONFIG_DEFAULTS = {
    "format": "default",
    "quiet": False,
    "verbose": False,
    "color": True,
    "agentic": False,
}


class TestBaseCommand:
    """Test suite for BaseCommand class."""

    @pytest.fixture
    def mock_command_class(self):
        """Create a mock command class for testing."""

        class MockCommand(BaseCommand):
            name = "test"
            help = "Test command"

            def handle(
                self,
                config: Config,
                auth_manager: AuthManager,
                client: DeepgramClient,
                **kwargs,
            ) -> Any:
                """Mock handle method."""
                return {"result": "success"}

        return MockCommand

    @pytest.fixture
    def mock_context(self):
        """Create a mock Click context."""
        ctx = Mock(spec=click.Context)
        ctx.obj = {"config": Config()}
        ctx.command = Mock(params=[])
        return ctx

    @pytest.mark.unit
    def test_constructor_requires_name(self):
        """Test that constructor requires a name."""
        with pytest.raises(ValueError, match="Command must have a name"):

            class NoNameCommand(BaseCommand):
                help = "Test command"

                def handle(
                    self,
                    config: Config,
                    auth_manager: AuthManager,
                    client: DeepgramClient,
                    **kwargs,
                ) -> Any:
                    pass

            NoNameCommand()

    @pytest.mark.unit
    def test_constructor_requires_help(self):
        """Test that constructor requires help text."""
        with pytest.raises(ValueError, match="Command must have help text"):

            class NoHelpCommand(BaseCommand):
                name = "test"

                def handle(
                    self,
                    config: Config,
                    auth_manager: AuthManager,
                    client: DeepgramClient,
                    **kwargs,
                ) -> Any:
                    pass

            NoHelpCommand()

    @pytest.mark.unit
    def test_constructor_with_valid_metadata(self, mock_command_class):
        """Test that constructor works with valid metadata."""
        command = mock_command_class()
        assert command.name == "test"
        assert command.help == "Test command"
        assert command.short_help is None
        assert command.requires_auth is False
        assert command.requires_project is False
        assert command.ci_friendly is True

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    def test_execute_successful(
        self,
        mock_client_class,
        mock_auth_class,
        mock_command_class,
        mock_context,
    ):
        """Test successful command execution."""
        # Setup mocks
        mock_auth_instance = Mock()
        mock_client_instance = Mock()
        mock_auth_class.return_value = mock_auth_instance
        mock_client_class.return_value = mock_client_instance

        # Create and execute command
        command = mock_command_class()
        with patch.object(command, "output_result") as mock_output:
            command.execute(mock_context, test_arg="value")

        # Verify AuthManager and DeepgramClient were created
        mock_auth_class.assert_called_once_with(mock_context.obj["config"], None, None)
        mock_client_class.assert_called_once_with(
            mock_context.obj["config"], mock_auth_instance
        )

        # Verify guard was not called (requires_auth is False by default)
        mock_auth_instance.guard.assert_not_called()

        # Verify get_project_id was not called (requires_project is False by default)
        mock_auth_instance.get_project_id.assert_not_called()

        # Verify output_result was called with the result
        mock_output.assert_called_once_with(
            {"result": "success"}, mock_context.obj["config"]
        )

    @pytest.mark.unit
    @patch("deepctl_core.base_command.Config")
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    def test_execute_without_config_in_context(
        self,
        mock_client_class,
        mock_auth_class,
        mock_config_class,
        mock_command_class,
    ):
        """Test command execution when config is not in context."""
        # Setup mocks
        mock_config_instance = Mock()
        mock_auth_instance = Mock()
        mock_client_instance = Mock()
        mock_config_class.return_value = mock_config_instance
        mock_auth_class.return_value = mock_auth_instance
        mock_client_class.return_value = mock_client_instance

        # Create context without config
        ctx = Mock(spec=click.Context)
        ctx.obj = {}
        ctx.command = Mock(params=[])

        # Create and execute command
        command = mock_command_class()
        with patch.object(command, "output_result") as mock_output:
            command.execute(ctx, test_arg="value")

        # Verify Config was created
        mock_config_class.assert_called_once()

        # Verify AuthManager and DeepgramClient were created with new config
        mock_auth_class.assert_called_once_with(mock_config_instance, None, None)
        mock_client_class.assert_called_once_with(
            mock_config_instance, mock_auth_instance
        )

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    def test_execute_with_auth_required_success(
        self, mock_client_class, mock_auth_class, mock_context
    ):
        """Test command execution with authentication required and successful auth."""
        # Setup mocks
        mock_auth_instance = Mock()
        mock_client_instance = Mock()
        mock_auth_class.return_value = mock_auth_instance
        mock_client_class.return_value = mock_client_instance

        # Create command that requires auth
        class AuthCommand(BaseCommand):
            name = "auth_test"
            help = "Test auth command"
            requires_auth = True

            def handle(
                self,
                config: Config,
                auth_manager: AuthManager,
                client: DeepgramClient,
                **kwargs,
            ) -> Any:
                return {"authenticated": True}

        command = AuthCommand()
        with patch.object(command, "output_result") as mock_output:
            command.execute(mock_context)

        # Verify auth guard was called
        mock_auth_instance.guard.assert_called_once()

        # Verify output was called with result
        mock_output.assert_called_once_with(
            {"authenticated": True}, mock_context.obj["config"]
        )

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    def test_execute_external_auth_bypasses_deepgram_guard(
        self, mock_client_class, mock_auth_class, mock_context
    ):
        """AWS-backed commands must not require an unrelated Deepgram API key."""

        class ExternalAuthCommand(BaseCommand):
            name = "external_auth_test"
            help = "Test external auth"
            requires_auth = True

            def uses_external_auth(self, **kwargs: Any) -> bool:
                return bool(kwargs.get("external"))

            def handle(
                self,
                config: Config,
                auth_manager: AuthManager,
                client: DeepgramClient,
                **kwargs: Any,
            ) -> Any:
                return {"external": True}

        auth_manager = Mock()
        mock_auth_class.return_value = auth_manager
        command = ExternalAuthCommand()
        with patch.object(command, "output_result") as mock_output:
            command.execute(mock_context, external=True)

        auth_manager.guard.assert_not_called()
        mock_output.assert_called_once_with(
            {"external": True}, mock_context.obj["config"]
        )

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    @patch("deepctl_core.base_command.console")
    def test_execute_with_auth_required_failure(
        self, mock_console, mock_client_class, mock_auth_class, mock_context
    ):
        """Test command execution with authentication required and failed auth."""
        # Setup mocks
        mock_auth_instance = Mock()
        mock_auth_instance.guard.side_effect = Exception("Authentication failed")
        mock_auth_class.return_value = mock_auth_instance

        # Create command that requires auth
        class AuthCommand(BaseCommand):
            name = "auth_test"
            help = "Test auth command"
            requires_auth = True

            def handle(
                self,
                config: Config,
                auth_manager: AuthManager,
                client: DeepgramClient,
                **kwargs,
            ) -> Any:
                return {"authenticated": True}

        command = AuthCommand()

        # Execute should raise SystemExit (guard already printed the error)
        with pytest.raises(SystemExit):
            command.execute(mock_context)

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    def test_execute_with_project_required_success(
        self, mock_client_class, mock_auth_class, mock_context
    ):
        """Test command execution with project required and project ID available."""
        # Setup mocks
        mock_auth_instance = Mock()
        mock_auth_instance.get_project_id.return_value = "test-project-id"
        mock_client_instance = Mock()
        mock_auth_class.return_value = mock_auth_instance
        mock_client_class.return_value = mock_client_instance

        # Create command that requires project
        class ProjectCommand(BaseCommand):
            name = "project_test"
            help = "Test project command"
            requires_project = True

            def handle(
                self,
                config: Config,
                auth_manager: AuthManager,
                client: DeepgramClient,
                **kwargs,
            ) -> Any:
                return {"project": auth_manager.get_project_id()}

        command = ProjectCommand()
        with patch.object(command, "output_result") as mock_output:
            command.execute(mock_context)

        # Verify get_project_id was called twice (once in execute, once in handle)
        assert mock_auth_instance.get_project_id.call_count == 2

        # Verify output was called with result
        mock_output.assert_called_once_with(
            {"project": "test-project-id"}, mock_context.obj["config"]
        )

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    @patch("deepctl_core.base_command.print_error")
    def test_execute_with_project_required_failure(
        self, mock_print_error, mock_client_class, mock_auth_class, mock_context
    ):
        """Test command execution with project required but no project ID."""
        # Setup mocks
        mock_auth_instance = Mock()
        mock_auth_instance.get_project_id.return_value = None
        mock_auth_class.return_value = mock_auth_instance

        # Create command that requires project
        class ProjectCommand(BaseCommand):
            name = "project_test"
            help = "Test project command"
            requires_project = True

            def handle(
                self,
                config: Config,
                auth_manager: AuthManager,
                client: DeepgramClient,
                **kwargs,
            ) -> Any:
                return {"project": "should not reach here"}

        command = ProjectCommand()

        # Execute should raise ClickException
        with pytest.raises(click.ClickException, match="Project ID required"):
            command.execute(mock_context)

        # Verify error was printed to stderr via print_error
        mock_print_error.assert_called_once_with(
            "Project ID is required for this command. "
            "Set DEEPGRAM_PROJECT_ID or configure via profile."
        )

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    @patch("deepctl_core.base_command.stderr_console")
    def test_execute_keyboard_interrupt(
        self,
        mock_stderr_console,
        mock_client_class,
        mock_auth_class,
        mock_command_class,
        mock_context,
    ):
        """Test command execution when KeyboardInterrupt is raised."""
        # Setup mocks
        mock_auth_instance = Mock()
        mock_client_instance = Mock()
        mock_auth_class.return_value = mock_auth_instance
        mock_client_class.return_value = mock_client_instance

        # Create command that raises KeyboardInterrupt
        class InterruptCommand(BaseCommand):
            name = "interrupt_test"
            help = "Test interrupt command"

            def handle(
                self,
                config: Config,
                auth_manager: AuthManager,
                client: DeepgramClient,
                **kwargs,
            ) -> Any:
                raise KeyboardInterrupt()

        command = InterruptCommand()

        # Execute should raise click.Abort
        with pytest.raises(click.Abort):
            command.execute(mock_context)

        # Verify cancellation message was printed to stderr
        mock_stderr_console.print.assert_called_once_with(
            "\n[yellow]Command cancelled by user[/yellow]"
        )

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    @patch("deepctl_core.base_command.print_error")
    def test_execute_general_exception(
        self,
        mock_print_error,
        mock_client_class,
        mock_auth_class,
        mock_command_class,
        mock_context,
    ):
        """Test command execution when a general exception is raised."""
        # Setup mocks
        mock_auth_instance = Mock()
        mock_client_instance = Mock()
        mock_auth_class.return_value = mock_auth_instance
        mock_client_class.return_value = mock_client_instance

        # Create command that raises an exception
        class ErrorCommand(BaseCommand):
            name = "error_test"
            help = "Test error command"

            def handle(
                self,
                config: Config,
                auth_manager: AuthManager,
                client: DeepgramClient,
                **kwargs,
            ) -> Any:
                raise RuntimeError("Something went wrong")

        command = ErrorCommand()

        # Execute should raise ClickException
        with pytest.raises(click.ClickException, match="Something went wrong"):
            command.execute(mock_context)

        # Verify error was printed to stderr via print_error
        mock_print_error.assert_called_once_with("Command failed: Something went wrong")

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    @patch("deepctl_core.base_command.print_error")
    def test_execute_click_exception_passes_through_unchanged(
        self,
        mock_print_error,
        mock_client_class,
        mock_auth_class,
        mock_command_class,
        mock_context,
    ):
        """A ClickException from handle() is the command's message to the user."""
        raised = click.ClickException("File not found: recording.wav")

        class UserErrorCommand(BaseCommand):
            name = "user_error_test"
            help = "Test user error command"

            def handle(self, config, auth_manager, client, **kwargs) -> Any:
                try:
                    raise FileNotFoundError("recording.wav")
                except FileNotFoundError:
                    raise raised

        with pytest.raises(click.ClickException) as exc_info:
            UserErrorCommand().execute(mock_context)

        assert exc_info.value is raised
        assert not isinstance(exc_info.value, UnexpectedCommandError)
        mock_print_error.assert_not_called()

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    @patch("deepctl_core.base_command.print_error")
    def test_execute_unexpected_error_is_wrapped_with_its_cause(
        self,
        mock_print_error,
        mock_client_class,
        mock_auth_class,
        mock_command_class,
        mock_context,
    ):
        """Any other exception becomes UnexpectedCommandError from the original."""
        original = KeyError("missing")

        class BugCommand(BaseCommand):
            name = "bug_test"
            help = "Test bug command"

            def handle(self, config, auth_manager, client, **kwargs) -> Any:
                raise original

        with pytest.raises(UnexpectedCommandError) as exc_info:
            BugCommand().execute(mock_context)

        assert exc_info.value.__cause__ is original
        assert isinstance(exc_info.value, click.ClickException)
        mock_print_error.assert_called_once_with("Command failed: 'missing'")

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    @patch("deepctl_core.base_command.stderr_console")
    @patch("deepctl_core.base_command.print_error")
    def test_execute_general_exception_verbose(
        self,
        mock_print_error,
        mock_stderr_console,
        mock_client_class,
        mock_auth_class,
        mock_command_class,
    ):
        """Test command execution with exception in verbose mode."""
        # Setup mocks with verbose config
        config = Mock(spec=Config)
        config.get.return_value = True  # output.verbose returns True
        ctx = Mock(spec=click.Context)
        ctx.obj = {"config": config}
        ctx.command = Mock(params=[])

        mock_auth_instance = Mock()
        mock_client_instance = Mock()
        mock_auth_class.return_value = mock_auth_instance
        mock_client_class.return_value = mock_client_instance

        # Create command that raises an exception
        class ErrorCommand(BaseCommand):
            name = "error_test"
            help = "Test error command"

            def handle(
                self,
                config: Config,
                auth_manager: AuthManager,
                client: DeepgramClient,
                **kwargs,
            ) -> Any:
                raise RuntimeError("Something went wrong")

        command = ErrorCommand()

        # Execute should raise ClickException
        with pytest.raises(click.ClickException, match="Something went wrong"):
            command.execute(ctx)

        # Verify error and traceback went to stderr
        mock_print_error.assert_called_once_with("Command failed: Something went wrong")
        mock_stderr_console.print_exception.assert_called_once()

    @pytest.mark.unit
    def test_output_result_none(self, mock_command_class):
        """Test output_result with None result."""
        command = mock_command_class()
        config = Mock(spec=Config)

        # Should return without output
        command.output_result(None, config)

        # No assertions needed - just verify it doesn't crash

    @pytest.mark.unit
    @patch("deepctl_core.base_command.console")
    @patch(
        "deepctl_core.output._output_config",
        {**_OUTPUT_CONFIG_DEFAULTS, "format": "json"},
    )
    def test_output_result_json_dict(self, mock_console, mock_command_class):
        """Test output_result with JSON format and dict result."""
        command = mock_command_class()
        config = Mock(spec=Config)

        result = {"key": "value", "number": 42}
        command.output_result(result, config)

        # Verify print_json was called with JSON string
        import json

        mock_console.print_json.assert_called_once_with(json.dumps(result, indent=2))

    @pytest.mark.unit
    @patch("deepctl_core.base_command.console")
    @patch(
        "deepctl_core.output._output_config",
        {**_OUTPUT_CONFIG_DEFAULTS, "format": "json"},
    )
    def test_output_result_json_list(self, mock_console, mock_command_class):
        """Test output_result with JSON format and list result."""
        command = mock_command_class()
        config = Mock(spec=Config)

        result = [{"id": 1}, {"id": 2}]
        command.output_result(result, config)

        import json

        mock_console.print_json.assert_called_once_with(json.dumps(result, indent=2))

    @pytest.mark.unit
    @patch("deepctl_core.base_command.console")
    @patch(
        "deepctl_core.output._output_config",
        {**_OUTPUT_CONFIG_DEFAULTS, "format": "json"},
    )
    def test_output_result_json_string(self, mock_console, mock_command_class):
        """Test output_result with JSON format and string result."""
        command = mock_command_class()
        config = Mock(spec=Config)

        result = "simple string"
        command.output_result(result, config)

        # String results should be wrapped in object
        import json

        mock_console.print.assert_called_once()
        actual_output = mock_console.print.call_args[0][0]
        expected_data = {"result": "simple string"}
        assert json.loads(actual_output) == expected_data

    @pytest.mark.unit
    @patch(
        "deepctl_core.output._output_config",
        {**_OUTPUT_CONFIG_DEFAULTS, "format": "json"},
    )
    def test_output_result_pydantic_model(self, mock_command_class):
        """Test output_result with Pydantic model."""
        from pydantic import BaseModel

        class TestModel(BaseModel):
            name: str
            value: int

        command = mock_command_class()
        config = Mock(spec=Config)

        result = TestModel(name="test", value=123)

        with patch.object(command, "_output_json") as mock_output_json:
            command.output_result(result, config)

            # Verify model was converted to dict
            mock_output_json.assert_called_once_with({"name": "test", "value": 123})

    @pytest.mark.unit
    @patch(
        "deepctl_core.output._output_config",
        {**_OUTPUT_CONFIG_DEFAULTS, "format": "json"},
    )
    def test_output_result_list_of_pydantic_models(self, mock_command_class):
        """Test output_result with list of Pydantic models."""
        from pydantic import BaseModel

        class TestModel(BaseModel):
            name: str
            value: int

        command = mock_command_class()
        config = Mock(spec=Config)

        result = [
            TestModel(name="test1", value=1),
            TestModel(name="test2", value=2),
        ]

        with patch.object(command, "_output_json") as mock_output_json:
            command.output_result(result, config)

            # Verify models were converted to dicts
            mock_output_json.assert_called_once_with(
                [{"name": "test1", "value": 1}, {"name": "test2", "value": 2}]
            )

    @pytest.mark.unit
    @patch("deepctl_core.base_command.console")
    @patch(
        "deepctl_core.output._output_config",
        {**_OUTPUT_CONFIG_DEFAULTS, "format": "yaml"},
    )
    def test_output_result_yaml(self, mock_console, mock_command_class):
        """Test output_result with YAML format."""
        command = mock_command_class()
        config = Mock(spec=Config)

        result = {"key": "value", "nested": {"inner": "data"}}
        command.output_result(result, config)

        # Verify YAML output
        import yaml

        expected_yaml = yaml.dump(result, default_flow_style=False)
        # Machine-readable payloads go out verbatim: Rich must not interpret
        # markup, highlight, or wrap them.
        mock_console.print.assert_called_once_with(
            expected_yaml, markup=False, highlight=False, soft_wrap=True
        )

    @pytest.mark.unit
    @patch("deepctl_core.base_command.console")
    @patch(
        "deepctl_core.output._output_config",
        {**_OUTPUT_CONFIG_DEFAULTS, "format": "table"},
    )
    def test_output_result_table_list_of_dicts(self, mock_console, mock_command_class):
        """Test output_result with table format and list of dicts."""
        command = mock_command_class()
        config = Mock(spec=Config)

        result = [{"name": "Alice", "age": 30}, {"name": "Bob", "age": 25}]
        command.output_result(result, config)

        # Verify table was created and printed
        mock_console.print.assert_called_once()
        # Check that Table was created
        assert any("Table" in str(call) for call in mock_console.print.call_args_list)

    @pytest.mark.unit
    @patch("deepctl_core.base_command.console")
    @patch(
        "deepctl_core.output._output_config",
        {**_OUTPUT_CONFIG_DEFAULTS, "format": "table"},
    )
    def test_output_result_table_dict(self, mock_console, mock_command_class):
        """Test output_result with table format and dict."""
        command = mock_command_class()
        config = Mock(spec=Config)

        result = {"name": "Alice", "age": 30, "city": "NYC"}
        command.output_result(result, config)

        # Verify table was created and printed
        mock_console.print.assert_called_once()

    @pytest.mark.unit
    @patch("deepctl_core.base_command.console")
    @patch(
        "deepctl_core.output._output_config",
        {**_OUTPUT_CONFIG_DEFAULTS, "format": "csv"},
    )
    def test_output_result_csv_list_of_dicts(self, mock_console, mock_command_class):
        """Test output_result with CSV format and list of dicts."""
        command = mock_command_class()
        config = Mock(spec=Config)

        result = [{"name": "Alice", "age": 30}, {"name": "Bob", "age": 25}]
        command.output_result(result, config)

        # Verify CSV output
        mock_console.print.assert_called_once()
        output = mock_console.print.call_args[0][0]
        assert "name,age" in output
        assert "Alice,30" in output
        assert "Bob,25" in output

    @pytest.mark.unit
    @patch("deepctl_core.base_command.console")
    @patch(
        "deepctl_core.output._output_config",
        {**_OUTPUT_CONFIG_DEFAULTS, "format": "csv"},
    )
    def test_output_result_csv_dict(self, mock_console, mock_command_class):
        """Test output_result with CSV format and dict."""
        command = mock_command_class()
        config = Mock(spec=Config)

        result = {"name": "Alice", "age": 30}
        command.output_result(result, config)

        # Verify CSV output with key-value format
        mock_console.print.assert_called_once()
        output = mock_console.print.call_args[0][0]
        assert "Key,Value" in output
        assert "name,Alice" in output
        assert "age,30" in output

    @pytest.mark.unit
    @patch("deepctl_core.base_command.stderr_console")
    @patch("deepctl_core.base_command.console")
    @patch(
        "deepctl_core.output._output_config",
        {**_OUTPUT_CONFIG_DEFAULTS, "format": "unknown"},
    )
    def test_output_result_unknown_format(
        self, mock_console, mock_stderr_console, mock_command_class
    ):
        """Test output_result with unknown format falls back to JSON."""
        command = mock_command_class()
        config = Mock(spec=Config)

        result = {"key": "value"}

        with patch.object(command, "_output_json") as mock_output_json:
            command.output_result(result, config)

        # The complaint goes to stderr so it cannot corrupt the JSON we fall
        # back to on stdout.
        mock_stderr_console.print.assert_called_once_with(
            "[red]Unknown output format:[/red] unknown"
        )
        mock_console.print.assert_not_called()
        mock_output_json.assert_called_once_with(result)

    @pytest.mark.unit
    def test_confirm_ci_mode_returns_default(self, mock_command_class):
        """Test confirm in CI mode returns default value."""

        # Create command with ci_friendly=False (CI mode)
        class CICommand(BaseCommand):
            name = "ci_test"
            help = "Test CI command"
            ci_friendly = False

            def handle(
                self,
                config: Config,
                auth_manager: AuthManager,
                client: DeepgramClient,
                **kwargs,
            ) -> Any:
                pass

        command = CICommand()

        # Test with default=True
        assert command.confirm("Continue?", default=True) is True

        # Test with default=False
        assert command.confirm("Continue?", default=False) is False

    @pytest.mark.unit
    @patch("deepctl_core.base_command._agentic", False)
    @patch("click.confirm")
    def test_confirm_interactive_mode_success(
        self, mock_click_confirm, mock_command_class
    ):
        """Test confirm in interactive mode when user confirms."""
        command = mock_command_class()
        mock_click_confirm.return_value = True

        result = command.confirm("Continue?", default=False)

        assert result is True
        mock_click_confirm.assert_called_once_with("Continue?", default=False)

    @pytest.mark.unit
    @patch("deepctl_core.base_command._agentic", False)
    @patch("click.confirm")
    def test_confirm_interactive_mode_declined(
        self, mock_click_confirm, mock_command_class
    ):
        """Test confirm in interactive mode when user declines."""
        command = mock_command_class()
        mock_click_confirm.return_value = False

        result = command.confirm("Continue?", default=True)

        assert result is False
        mock_click_confirm.assert_called_once_with("Continue?", default=True)

    @pytest.mark.unit
    @patch("deepctl_core.base_command._agentic", False)
    @patch("click.confirm")
    def test_confirm_interactive_mode_abort(
        self, mock_click_confirm, mock_command_class
    ):
        """Test confirm in interactive mode when user aborts (Ctrl+C)."""
        command = mock_command_class()
        mock_click_confirm.side_effect = click.Abort()

        result = command.confirm("Continue?", default=True)

        assert result is False
        mock_click_confirm.assert_called_once_with("Continue?", default=True)

    @pytest.mark.unit
    def test_prompt_ci_mode_with_default(self, mock_command_class):
        """Test prompt in CI mode returns default when provided."""

        # Create command with ci_friendly=False (CI mode)
        class CICommand(BaseCommand):
            name = "ci_test"
            help = "Test CI command"
            ci_friendly = False

            def handle(
                self,
                config: Config,
                auth_manager: AuthManager,
                client: DeepgramClient,
                **kwargs,
            ) -> Any:
                pass

        command = CICommand()

        # Test with default value
        result = command.prompt("Enter value:", default="default_value")
        assert result == "default_value"

    @pytest.mark.unit
    @patch("click.prompt")
    def test_prompt_ci_mode_without_default(self, mock_click_prompt):
        """Test prompt in CI mode still prompts when no default."""

        # Create command with ci_friendly=False (CI mode)
        class CICommand(BaseCommand):
            name = "ci_test"
            help = "Test CI command"
            ci_friendly = False

            def handle(
                self,
                config: Config,
                auth_manager: AuthManager,
                client: DeepgramClient,
                **kwargs,
            ) -> Any:
                pass

        command = CICommand()
        mock_click_prompt.return_value = "user_input"

        # Test without default value - should still prompt
        result = command.prompt("Enter value:")
        assert result == "user_input"
        mock_click_prompt.assert_called_once_with(
            "Enter value:", default=None, hide_input=False
        )

    @pytest.mark.unit
    @patch("deepctl_core.base_command._agentic", False)
    @patch("click.prompt")
    def test_prompt_interactive_mode(self, mock_click_prompt, mock_command_class):
        """Test prompt in interactive mode."""
        command = mock_command_class()
        mock_click_prompt.return_value = "user_input"

        result = command.prompt("Enter value:", default="default")

        assert result == "user_input"
        mock_click_prompt.assert_called_once_with(
            "Enter value:", default="default", hide_input=False
        )

    @pytest.mark.unit
    @patch("click.prompt")
    def test_prompt_with_hidden_input(self, mock_click_prompt, mock_command_class):
        """Test prompt with hidden input (password mode)."""
        command = mock_command_class()
        mock_click_prompt.return_value = "secret_password"

        result = command.prompt("Enter password:", hide_input=True)

        assert result == "secret_password"
        mock_click_prompt.assert_called_once_with(
            "Enter password:", default=None, hide_input=True
        )

    @pytest.mark.unit
    @patch("click.prompt")
    def test_prompt_abort_raises_exception(self, mock_click_prompt, mock_command_class):
        """Test prompt raises ClickException when user aborts."""
        command = mock_command_class()
        mock_click_prompt.side_effect = click.Abort()

        with pytest.raises(click.ClickException, match="User cancelled input"):
            command.prompt("Enter value:")

    @pytest.mark.unit
    def test_validate_file_path_valid_file(self, mock_command_class, tmp_path):
        """Test validate_file_path with a valid file."""
        command = mock_command_class()

        # Create a temporary file
        test_file = tmp_path / "test.txt"
        test_file.write_text("test content")

        assert command.validate_file_path(str(test_file)) is True

    @pytest.mark.unit
    def test_validate_file_path_nonexistent(self, mock_command_class):
        """Test validate_file_path with non-existent path."""
        command = mock_command_class()

        assert command.validate_file_path("/non/existent/file.txt") is False

    @pytest.mark.unit
    def test_validate_file_path_directory(self, mock_command_class, tmp_path):
        """Test validate_file_path with a directory path."""
        command = mock_command_class()

        # Create a temporary directory
        test_dir = tmp_path / "test_dir"
        test_dir.mkdir()

        assert command.validate_file_path(str(test_dir)) is False

    @pytest.mark.unit
    def test_validate_file_path_empty(self, mock_command_class):
        """Test validate_file_path with empty path."""
        command = mock_command_class()

        assert command.validate_file_path("") is False

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "url,expected",
        [
            # Valid URLs
            ("http://example.com", True),
            ("https://example.com", True),
            ("http://example.com/path", True),
            ("https://example.com/path/to/resource", True),
            ("http://example.com:8080", True),
            ("https://example.com:443/path", True),
            ("http://localhost", True),
            ("http://localhost:8000", True),
            ("http://192.168.1.1", True),
            ("https://192.168.1.1:8443/api", True),
            ("http://sub.domain.example.com", True),
            ("https://sub.domain.example.co.uk", True),
            # Invalid URLs
            ("example.com", False),  # Missing protocol
            ("ftp://example.com", False),  # Wrong protocol
            ("http://", False),  # Missing domain
            ("http:///path", False),  # Missing domain
            ("http://example", False),  # Missing TLD
            ("http://example..com", False),  # Double dot
            # Port number (regex doesn't validate range)
            ("http://example.com:999999", True),
            ("", False),  # Empty string
            ("not a url", False),  # Plain text
            ("http://exam ple.com", False),  # Space in domain
        ],
    )
    def test_validate_url(self, mock_command_class, url, expected):
        """Test validate_url with various URL formats."""
        command = mock_command_class()
        assert command.validate_url(url) is expected

    @pytest.mark.unit
    def test_get_arguments_default(self, mock_command_class):
        """Test get_arguments returns empty list by default."""
        command = mock_command_class()
        assert command.get_arguments() == []

    @pytest.mark.unit
    def test_get_arguments_override(self):
        """Test get_arguments can be overridden in subclasses."""

        class CommandWithArgs(BaseCommand):
            name = "args_test"
            help = "Test command with arguments"

            def handle(
                self,
                config: Config,
                auth_manager: AuthManager,
                client: DeepgramClient,
                **kwargs,
            ) -> Any:
                pass

            def get_arguments(self) -> list[dict[str, Any]]:
                return [
                    {"name": "--option1", "type": str, "help": "First option"},
                    {
                        "name": "--option2",
                        "type": int,
                        "default": 42,
                        "help": "Second option",
                    },
                ]

        command = CommandWithArgs()
        args = command.get_arguments()

        assert len(args) == 2
        assert args[0]["name"] == "--option1"
        assert args[0]["type"] == str
        assert args[1]["name"] == "--option2"
        assert args[1]["default"] == 42


class TestGuidedAttribute:
    """Verify _guided attribute lifecycle: __init__ default + execute() wiring."""

    @pytest.fixture
    def mock_command_class(self):
        class MockCommand(BaseCommand):
            name = "test"
            help = "Test command"

            def handle(self, *args, **kwargs):
                MockCommand.captured_guided = self._guided
                return None

        MockCommand.captured_guided = None
        return MockCommand

    @pytest.mark.unit
    def test_init_defaults_guided_to_true(self, mock_command_class):
        cmd = mock_command_class()
        assert cmd._guided is True

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    def test_execute_sets_guided_false_when_user_provided_args(
        self, _client_class, _auth_class, mock_command_class
    ):
        cmd = mock_command_class()
        ctx = Mock(spec=click.Context)
        ctx.obj = {"config": Config()}
        ctx.command_path = "deepctl test"
        ctx.params = {}
        ctx.command = Mock()
        ctx.command.params = [_param("foo")]
        src = Mock()
        src.name = "COMMANDLINE"
        ctx.get_parameter_source = lambda _name: src

        with patch("deepctl_core.base_command._agentic", False):
            cmd.execute(ctx)

        assert mock_command_class.captured_guided is False

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    def test_execute_sets_guided_true_for_bare_invocation(
        self, _client_class, _auth_class, mock_command_class
    ):
        cmd = mock_command_class()
        ctx = Mock(spec=click.Context)
        ctx.obj = {"config": Config()}
        ctx.command_path = "deepctl test"
        ctx.params = {}
        ctx.command = Mock()
        ctx.command.params = [_param("foo")]
        src = Mock()
        src.name = "DEFAULT"
        ctx.get_parameter_source = lambda _name: src

        with patch("deepctl_core.base_command._agentic", False):
            cmd.execute(ctx)

        assert mock_command_class.captured_guided is True


class TestExitCodes:
    """A command that reports failure must not exit 0 (#98).

    Scripts and CI branch on the exit code, not on the "status" field buried in
    the payload, so `if dg -o json keys; then` took the success branch on a
    failed call.
    """

    @pytest.fixture
    def command(self):
        class MockCommand(BaseCommand):
            name = "test"
            help = "Test command"
            result: Any = None

            def handle(self, *args, **kwargs):
                return MockCommand.result

        return MockCommand

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("status", "expected"),
        [
            ("error", 1),
            # 2, not the shell's 130: llms-full.txt publishes
            # "0 = success, 1 = error, 2 = user interrupt", and main.py's
            # KeyboardInterrupt handler already exits 2.
            ("cancelled", 2),
            ("success", 0),
            ("succeeded", 0),
            ("info", 0),
            ("dry_run", 0),
            ("warning", 0),
            ("anything-unrecognised", 0),
        ],
    )
    def test_exit_code_for_status(self, command, status, expected):
        assert command().exit_code_for(BaseResult(status=status)) == expected

    @pytest.mark.unit
    def test_exit_code_for_result_without_status(self, command):
        assert command().exit_code_for(None) == 0
        assert command().exit_code_for({"not": "a result"}) == 0

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    def test_execute_exits_nonzero_on_error_result(
        self, _client_class, _auth_class, command
    ):
        cmd = command()
        command.result = BaseResult(status="error", message="API connection failed")

        with pytest.raises(SystemExit) as exc:
            cmd.execute(_exit_code_ctx())

        assert exc.value.code == 1

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    def test_execute_exits_zero_on_success_result(
        self, _client_class, _auth_class, command
    ):
        cmd = command()
        command.result = BaseResult(status="success", message="done")

        # No SystemExit at all — a successful command must fall through.
        cmd.execute(_exit_code_ctx())


class TestMachineReadablePayloads:
    """yaml/csv payloads must reach stdout byte-for-byte.

    Rich's default print treats square brackets as style markup and deletes
    them, and hard-wraps at the console width; both silently corrupt user data
    such as an API key comment of "[ci] runner".
    """

    @pytest.fixture
    def command(self):
        class MockCommand(BaseCommand):
            name = "test"
            help = "Test command"

            def handle(self, *args, **kwargs):
                return None

        return MockCommand()

    @staticmethod
    def _capture(command, method, payload):
        import io

        from rich.console import Console

        buffer = io.StringIO()
        # Deliberately narrow: a wrapping console would break the long value.
        with patch(
            "deepctl_core.base_command.console",
            Console(file=buffer, width=40, no_color=True),
        ):
            getattr(command, method)(payload)
        return buffer.getvalue()

    @pytest.mark.unit
    def test_yaml_preserves_brackets_and_does_not_wrap(self, command):
        comment = "[bold red]staging[/bold red] key " + "x" * 60
        out = self._capture(command, "_output_yaml", {"comment": comment})

        assert "[bold red]staging[/bold red] key" in out
        assert "x" * 60 in out

    @pytest.mark.unit
    def test_csv_preserves_brackets_and_does_not_wrap(self, command):
        comment = "[ci] runner " + "y" * 60
        out = self._capture(command, "_output_csv", {"comment": comment})

        assert "[ci] runner" in out
        assert "y" * 60 in out

    @pytest.mark.unit
    def test_json_preserves_brackets(self, command):
        out = self._capture(command, "_output_json", {"comment": "[ci] runner"})

        assert "[ci] runner" in out


def _exit_code_ctx():
    """A minimal Click context good enough to drive BaseCommand.execute."""
    ctx = Mock(spec=click.Context)
    ctx.obj = {"config": Config()}
    ctx.command_path = "deepctl test"
    ctx.params = {}
    ctx.command = Mock()
    ctx.command.params = []
    src = Mock()
    src.name = "DEFAULT"
    ctx.get_parameter_source = lambda _name: src
    return ctx


class TestConfirmPromptGating:
    """Verify confirm() and prompt() respect _guided alongside _agentic and ci_friendly."""

    @pytest.fixture
    def command(self):
        class MockCommand(BaseCommand):
            name = "test"
            help = "Test command"
            ci_friendly = True

            def handle(self, *args, **kwargs):
                return None

        return MockCommand()

    @pytest.mark.unit
    def test_confirm_calls_click_when_guided_and_not_agentic(self, command):
        command._guided = True
        with (
            patch("deepctl_core.base_command._agentic", False),
            patch("deepctl_core.base_command.click.confirm", return_value=True) as mock,
        ):
            assert command.confirm("OK?", default=False) is True
        mock.assert_called_once()

    @pytest.mark.unit
    def test_confirm_returns_default_when_not_guided(self, command):
        command._guided = False
        with (
            patch("deepctl_core.base_command._agentic", False),
            patch("deepctl_core.base_command.click.confirm") as mock,
        ):
            assert command.confirm("OK?", default=False) is False
        mock.assert_not_called()

    @pytest.mark.unit
    def test_confirm_returns_default_when_agentic(self, command):
        command._guided = True
        with (
            patch("deepctl_core.base_command._agentic", True),
            patch("deepctl_core.base_command.click.confirm") as mock,
        ):
            assert command.confirm("OK?", default=True) is True
        mock.assert_not_called()

    @pytest.mark.unit
    def test_confirm_returns_default_when_not_ci_friendly(self, command):
        command.ci_friendly = False
        command._guided = True
        with (
            patch("deepctl_core.base_command._agentic", False),
            patch("deepctl_core.base_command.click.confirm") as mock,
        ):
            assert command.confirm("OK?", default=False) is False
        mock.assert_not_called()

    @pytest.mark.unit
    def test_prompt_calls_click_when_guided(self, command):
        command._guided = True
        with (
            patch("deepctl_core.base_command._agentic", False),
            patch(
                "deepctl_core.base_command.click.prompt", return_value="user-input"
            ) as mock,
        ):
            assert command.prompt("Name?", default="alice") == "user-input"
        mock.assert_called_once()

    @pytest.mark.unit
    def test_prompt_returns_default_when_not_guided(self, command):
        command._guided = False
        with (
            patch("deepctl_core.base_command._agentic", False),
            patch("deepctl_core.base_command.click.prompt") as mock,
        ):
            assert command.prompt("Name?", default="alice") == "alice"
        mock.assert_not_called()

    @pytest.mark.unit
    def test_prompt_with_no_default_still_prompts_when_not_guided(self, command):
        # Pre-existing safety: prompt() only short-circuits when default is not None
        command._guided = False
        with (
            patch("deepctl_core.base_command._agentic", False),
            patch(
                "deepctl_core.base_command.click.prompt", return_value="typed"
            ) as mock,
        ):
            assert command.prompt("Name?", default=None) == "typed"
        mock.assert_called_once()


class TestIsGuided:
    """Verify is_guided() distinguishes bare invocations from scripted ones."""

    @pytest.fixture
    def command(self):
        class MockCommand(BaseCommand):
            name = "test"
            help = "Test command"

            def handle(self, *args, **kwargs):
                return None

        return MockCommand()

    @staticmethod
    def _ctx_with_sources(sources):
        ctx = Mock(spec=click.Context)
        ctx.command = Mock()
        ctx.command.params = [_param(n) for n in sources.keys()]

        def get_source(name):
            src_name = sources.get(name)
            if src_name is None:
                return None
            src = Mock()
            src.name = src_name
            return src

        ctx.get_parameter_source = get_source
        return ctx

    @pytest.mark.unit
    def test_bare_invocation_is_guided(self, command):
        ctx = self._ctx_with_sources(
            {"foo": "DEFAULT", "bar": "DEFAULT", "baz": "DEFAULT_MAP"}
        )
        with patch("deepctl_core.base_command._agentic", False):
            assert command.is_guided(ctx) is True

    @pytest.mark.unit
    def test_any_commandline_arg_breaks_guided(self, command):
        ctx = self._ctx_with_sources(
            {"foo": "DEFAULT", "bar": "COMMANDLINE", "baz": "DEFAULT"}
        )
        with patch("deepctl_core.base_command._agentic", False):
            assert command.is_guided(ctx) is False

    @pytest.mark.unit
    def test_env_var_breaks_guided(self, command):
        ctx = self._ctx_with_sources({"foo": "DEFAULT", "bar": "ENVIRONMENT"})
        with patch("deepctl_core.base_command._agentic", False):
            assert command.is_guided(ctx) is False

    @pytest.mark.unit
    def test_agentic_short_circuits_to_false(self, command):
        ctx = self._ctx_with_sources({"foo": "DEFAULT", "bar": "DEFAULT"})
        with patch("deepctl_core.base_command._agentic", True):
            assert command.is_guided(ctx) is False


class TestTelemetryContext:
    """BaseCommand records the command path and flag names, never values."""

    @pytest.fixture(autouse=True)
    def _reset(self):
        from deepctl_core.telemetry_context import reset_command_context

        reset_command_context()
        yield
        reset_command_context()

    @staticmethod
    def _invoke(args):
        """Run a real root -> group -> leaf Click tree and record from the leaf."""
        from deepctl_core.telemetry_context import command_context

        class MockCommand(BaseCommand):
            name = "listen"
            help = "Test command"

            def handle(self, *args, **kwargs):
                return None

        command = MockCommand()

        @click.group()
        @click.option("--api-key")
        @click.option("--output", "-o")
        def root(api_key, output):
            pass

        @root.command()
        @click.argument("source", required=False)
        @click.option("--model")
        @click.option("--language")
        @click.pass_context
        def listen(ctx, source, model, language):
            command._record_telemetry_context(ctx)

        result = CliRunner().invoke(root, args, prog_name="/home/someone/bin/dg")
        assert result.exit_code == 0, result.output
        return command_context()

    @pytest.mark.unit
    def test_records_command_path_with_fixed_program_name(self):
        context = self._invoke(["listen"])
        assert context["command"] == "dg listen"

    @pytest.mark.unit
    def test_records_flag_names_from_every_level_but_no_values(self):
        context = self._invoke(
            ["--api-key", "VALUE-SENTINEL", "-o", "json", "listen",
             "ARG-SENTINEL.wav", "--model", "nova-3"]
        )
        assert context["flags"] == "--api-key,--model,--output"
        assert "SENTINEL" not in repr(context)
        assert "nova-3" not in repr(context)
        assert "json" not in repr(context)

    @pytest.mark.unit
    def test_no_flags_records_empty(self):
        assert self._invoke(["listen"])["flags"] == ""

    @pytest.mark.unit
    def test_record_swallows_exceptions(self):
        class MockCommand(BaseCommand):
            name = "test"
            help = "Test command"

            def handle(self, *args, **kwargs):
                return None

        with patch(
            "deepctl_core.telemetry_context.record_command",
            side_effect=RuntimeError("boom"),
        ):
            MockCommand()._record_telemetry_context(Mock())


def _param(name):
    p = Mock()
    p.name = name
    return p


class TestExecuteStreamSafety:
    """The execute loop must not crash when stdout/stderr is closed.

    Background: ``dg mcp --transport stdio`` runs under an MCP host (Claude
    Desktop, Codex, etc.) which closes stdio when it disconnects. Any
    write to the closed stream after that point raises ``ValueError:
    I/O operation on closed file`` or ``BrokenPipeError``. We trap these
    around the ``output_result`` call so the CLI exits cleanly instead of
    surfacing a confusing crash to the user (or to Sentry).

    See DX-CLI-4 / DX-CLI-5 in Sentry.
    """

    @pytest.fixture
    def mock_command_class(self):
        class MockCommand(BaseCommand):
            name = "test"
            help = "Test command"

            def handle(
                self,
                config: Config,
                auth_manager: AuthManager,
                client: DeepgramClient,
                **kwargs: Any,
            ) -> Any:
                return {"result": "ok"}

        return MockCommand

    @pytest.fixture
    def mock_context(self):
        ctx = Mock(spec=click.Context)
        ctx.obj = {"config": Config()}
        ctx.command = Mock(params=[])
        return ctx

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    def test_execute_swallows_closed_stdout_value_error(
        self,
        _client_class,
        _auth_class,
        mock_command_class,
        mock_context,
    ):
        command = mock_command_class()
        with patch.object(
            command,
            "output_result",
            side_effect=ValueError("I/O operation on closed file."),
        ):
            command.execute(mock_context)

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    def test_execute_swallows_broken_pipe(
        self,
        _client_class,
        _auth_class,
        mock_command_class,
        mock_context,
    ):
        command = mock_command_class()
        with patch.object(
            command,
            "output_result",
            side_effect=BrokenPipeError(),
        ):
            command.execute(mock_context)

    @pytest.mark.unit
    @patch("deepctl_core.base_command.AuthManager")
    @patch("deepctl_core.base_command.DeepgramClient")
    def test_execute_propagates_unrelated_value_error(
        self,
        _client_class,
        _auth_class,
        mock_command_class,
        mock_context,
    ):
        """A ValueError that isn't about a closed stream is a real bug, surface it."""
        command = mock_command_class()
        with patch.object(
            command,
            "output_result",
            side_effect=ValueError("totally unrelated"),
        ):
            with pytest.raises(click.ClickException):
                command.execute(mock_context)
