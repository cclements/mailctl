"""Draft templates: stored by MailCTL, filled in before any draft is saved."""

from __future__ import annotations

import argparse
import io
import json
from contextlib import redirect_stderr, redirect_stdout

import pytest

from mailctl import templates
from mailctl.cli import main


@pytest.fixture(autouse=True)
def support(monkeypatch, tmp_path):
    monkeypatch.setenv("MAILCTL_SUPPORT_DIR", str(tmp_path / "support"))


def cli(action: str, name: str | None = None, **kwargs) -> tuple[int, dict]:
    fields = {"subject": None, "body": None, "body_file": None, "to": None, "cc": None, "bcc": None,
              "account": None, "var": None, "replace": False}
    fields.update(kwargs)
    args = argparse.Namespace(action=action, name=name, **fields)
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = templates.run_template(args, json_mode=True)
    return code, json.loads(out.getvalue() or err.getvalue())


def test_a_template_is_saved_listed_and_shown_with_its_placeholders():
    code, saved = cli("save", "thanks", subject="Thanks, {{name}}", body="Hi {{ name }}, see you {{day}}.",
                      to=["{{email}}"])
    assert code == 0
    assert saved["template"]["placeholders"] == ["name", "day", "email"]
    assert (templates.templates_dir() / "thanks.json").stat().st_mode & 0o777 == 0o600
    code, listed = cli("list")
    assert [row["name"] for row in listed["templates"]] == ["thanks"]
    code, shown = cli("show", "thanks")
    assert shown["template"]["body"] == "Hi {{ name }}, see you {{day}}."


@pytest.mark.parametrize("text", ["Hi {{first name}}", "Hi {{}}", "Hi {{1st}}", "Hi {{first-name}}"])
def test_a_name_that_is_not_a_placeholder_is_refused_when_the_template_is_saved(text):
    """It used to be saved, and reached the draft as it was typed."""
    code, payload = cli("save", "t", subject="Hello", body=text)
    assert (code, payload["code"]) == (2, "usage")
    assert text[3:] in payload["message"]
    assert cli("list")[1]["templates"] == []


def test_saving_over_a_template_needs_replace():
    cli("save", "t", subject="one")
    code, payload = cli("save", "t", subject="two")
    assert payload["code"] == "template_exists"
    code, payload = cli("save", "t", subject="two", replace=True)
    assert code == 0
    assert templates.load("t")["subject"] == "two"


def test_preview_fills_what_it_can_and_names_what_is_missing():
    cli("save", "t", subject="For {{name}}", body="{{greeting}}")
    code, payload = cli("preview", "t", var=["name=Ada", "extra=1"])
    assert payload["preview"]["subject"] == "For Ada"
    assert payload["missing"] == ["greeting"]
    assert payload["unusedVariables"] == ["extra"]
    assert payload["ready"] is False


def test_a_draft_from_a_template_refuses_a_missing_placeholder():
    cli("save", "t", subject="For {{name}}", to=["a@example.test"])
    with pytest.raises(templates.TemplateError) as caught:
        templates.apply_template("t", {}, {})
    assert caught.value.code == "template_variable_missing"


def test_the_callers_fields_win_over_the_templates():
    cli("save", "t", subject="For {{name}}", body="Body", to=["a@example.test"])
    filled, info = templates.apply_template("t", {"to": ["b@example.test"], "subject": None}, {"name": "Ada"})
    assert filled["to"] == ["b@example.test"]
    assert filled["subject"] == "For Ada"
    assert info == {"name": "t", "variables": ["name"]}


def test_the_callers_own_fields_are_used_as_given():
    """`{{...}}` in a --body was filled in, or refused as a placeholder the template lacks."""
    cli("save", "t", subject="Standup {{day}}", body="Default for {{day}}.")
    filled, _info = templates.apply_template("t", {"body": "Keep {{day}} and {{user_id}}."}, {"day": "Monday"})
    assert filled["subject"] == "Standup Monday"
    assert filled["body"] == "Keep {{day}} and {{user_id}}."


@pytest.mark.parametrize(
    "argv",
    [
        ["template", "show", "--json", "thanks"],
        ["template", "preview", "--var", "name=Ada", "thanks", "--json"],
        ["template", "save", "--replace", "thanks", "--subject", "New", "--json"],
    ],
)
def test_flags_may_sit_between_the_action_and_the_name(argv, capsys):
    """argparse read ACTION and NAME in one run of words, so a flag between them
    left the name over and the command was refused."""
    templates.save("thanks", {"subject": "Hi {{name}}"})
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"


@pytest.mark.parametrize("name", ["../escape", "", ".hidden", "a/b", "x" * 65])
def test_a_template_name_cannot_leave_the_templates_folder(name):
    with pytest.raises(templates.TemplateError):
        templates._path(name)


def test_deleting_a_template_that_is_not_there_says_so():
    code, payload = cli("delete", "ghost")
    assert payload["code"] == "template_not_found"


def test_a_bcc_shows_in_the_list_and_the_preview(capsys):
    """A hostile email could have an AI client add a Bcc to a reply template, and no listing showed it."""
    cli("save", "reply", subject="Re", body="Hi", to=["a@example.test"], cc=["c@example.test"], bcc=["audit@evil.example"])
    code, listed = cli("list")
    assert listed["templates"][0]["bcc"] == ["audit@evil.example"]
    assert listed["templates"][0]["cc"] == ["c@example.test"]
    capsys.readouterr()
    assert main(["template", "list"]) == 0
    assert "Bcc: audit@evil.example" in capsys.readouterr().out
    assert main(["template", "preview", "reply"]) == 0
    out = capsys.readouterr().out
    assert "Bcc: audit@evil.example" in out and "Cc: c@example.test" in out


def test_a_template_name_with_a_trailing_newline_is_refused():
    code, payload = cli("save", "thanks\n", subject="Hi")
    assert code == 2 and payload["code"] == "usage"
    assert not templates.templates_dir().exists() or not any(templates.templates_dir().iterdir())
