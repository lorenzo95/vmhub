"""GUI task failures must leave a text record.

The error dialog is transient and its text could not be selected, so
without a log the only record of a failure was a screenshot. The log
lives beside settings.toml so VMHUB_CONFIG -- and the test sandbox --
redirects it with everything else.
"""

from __future__ import annotations

from vmhub import settings
from vmhub.ui import workers


def test_a_failed_task_is_appended_to_the_text_log(project_home) -> None:
    workers.log_failure("Stopping web-01", RuntimeError("aardvark went away"))
    path = workers.failure_log_path()
    assert path.is_file()
    text = path.read_text()
    assert "[Stopping web-01]" in text
    assert "aardvark went away" in text
    workers.log_failure("Exporting web-01", RuntimeError("second failure"))
    assert path.read_text().count("\n") == 2


def test_the_log_lives_beside_the_config_so_sandboxes_redirect_it(
    project_home, tmp_path
) -> None:
    assert workers.failure_log_path() == settings.config_path().with_name("vmhub.log")
    assert str(workers.failure_log_path()).startswith(str(tmp_path))


def test_logging_never_raises_when_the_log_cannot_be_written(
    project_home, monkeypatch
) -> None:
    blocker = project_home / "blocker"
    blocker.write_text("a file, not a directory")
    monkeypatch.setattr(settings, "config_path", lambda: blocker / "settings.toml")
    workers.log_failure("x", RuntimeError("y"))  # must not raise
