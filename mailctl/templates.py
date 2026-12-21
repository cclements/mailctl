"""Draft templates: reusable subject, body and recipients with {{placeholders}}.

A template is one JSON file in MailCTL's own Application Support folder. It never
touches Mail: MailCTL fills it in, shows the result with `template preview`,
and `draft-create --template NAME --var key=value` saves the filled-in draft.
Every placeholder must have a value before anything is saved, so a draft never
reaches Drafts with `{{name}}` still in it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from .atomic import write_private
from .capability_policy import LOCAL_SUMMARIES
from .jsonutil import emit_error, emit_json
from .paths import support_dir

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")
PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
BRACES = re.compile(r"\{\{.*?\}\}", re.DOTALL)
FIELDS = ("subject", "body", "to", "cc", "bcc", "account")
MAX_BODY_CHARS = 100_000


class TemplateError(Exception):
    def __init__(self, message: str, *, code: str = "usage", exit_code: int = 2):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


def templates_dir() -> Path:
    return support_dir() / "templates"


def _path(name: str) -> Path:
    if not NAME.fullmatch(name or ""):
        raise TemplateError(
            f"{name!r} is not a template name. Use up to 64 letters, digits, spaces, and . _ -, "
            "starting with a letter or digit.",
        )
    return templates_dir() / f"{name}.json"


def load(name: str) -> dict[str, Any]:
    path = _path(name)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise TemplateError(f"There is no template called {name}.", code="template_not_found", exit_code=1) from None
    except (OSError, ValueError) as exc:
        raise TemplateError(f"The template {name} cannot be read: {exc}", code="template_unreadable", exit_code=1) from exc
    if not isinstance(data, dict):
        raise TemplateError(f"The template {name} is not a JSON object.", code="template_unreadable", exit_code=1)
    return data


def placeholders(template: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for field in FIELDS:
        value = template.get(field)
        for text in value if isinstance(value, list) else [value]:
            for match in PLACEHOLDER.finditer(str(text or "")):
                if match.group(1) not in found:
                    found.append(match.group(1))
    return found


def _summary(name: str, template: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": name,
        "subject": template.get("subject") or "",
        "to": template.get("to") or [],
        # Shown so a recipient added out of sight, a Bcc above all, is seen.
        "cc": template.get("cc") or [],
        "bcc": template.get("bcc") or [],
        "account": template.get("account") or "",
        "placeholders": placeholders(template),
        "updatedAt": template.get("updatedAt"),
    }


def list_all() -> list[dict[str, Any]]:
    folder = templates_dir()
    if not folder.is_dir():
        return []
    rows = []
    for path in sorted(folder.glob("*.json")):
        try:
            rows.append(_summary(path.stem, load(path.stem)))
        except TemplateError:
            continue
    return rows


def save(name: str, fields: dict[str, Any], *, replace: bool = False) -> dict[str, Any]:
    path = _path(name)
    if path.exists() and not replace:
        raise TemplateError(
            f"There is already a template called {name}. Pass --replace to overwrite it.",
            code="template_exists",
            exit_code=1,
        )
    body = fields.get("body") or ""
    if len(body) > MAX_BODY_CHARS:
        raise TemplateError(f"A template body can be at most {MAX_BODY_CHARS} characters.")
    for field in FIELDS:
        value = fields.get(field) or ""
        for text in value if isinstance(value, (list, tuple)) else [value]:
            for match in BRACES.finditer(str(text)):
                if not PLACEHOLDER.fullmatch(match.group(0)):
                    raise TemplateError(
                        f"{match.group(0)} in the {field} is not a placeholder. A placeholder's name is letters, "
                        "digits and _, with no spaces inside it and no digit first, such as {{first_name}}."
                    )
    template: dict[str, Any] = {
        "subject": fields.get("subject") or "",
        "body": body,
        "to": list(fields.get("to") or []),
        "cc": list(fields.get("cc") or []),
        "bcc": list(fields.get("bcc") or []),
        "account": fields.get("account") or "",
        "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    try:
        write_private(path, json.dumps(template, indent=2, ensure_ascii=False), replace=replace)
    except FileExistsError as exc:
        raise TemplateError(f"There is already a template called {name}.", code="template_exists", exit_code=1) from exc
    return template


def delete(name: str) -> bool:
    try:
        _path(name).unlink()
    except FileNotFoundError:
        return False
    return True


def render(template: dict[str, Any], variables: dict[str, str]) -> tuple[dict[str, Any], list[str], list[str]]:
    """Fill every placeholder. Returns the filled fields, the missing names, the unused ones."""
    missing: list[str] = []
    used: set[str] = set()

    def fill(text: str) -> str:
        def one(match: re.Match[str]) -> str:
            key = match.group(1)
            if key in variables:
                used.add(key)
                return variables[key]
            if key not in missing:
                missing.append(key)
            return match.group(0)

        return PLACEHOLDER.sub(one, text)

    filled: dict[str, Any] = {}
    for field in FIELDS:
        value = template.get(field)
        if isinstance(value, list):
            filled[field] = [fill(str(item)) for item in value]
        else:
            filled[field] = fill(str(value or ""))
    unused = sorted(set(variables) - used)
    return filled, missing, unused


def apply_template(
    name: str, fields: dict[str, Any], variables: dict[str, str]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fill a template, put the caller's own fields over it, and refuse gaps.

    A field the caller gave wins over the template's, and is used as given:
    only the template's own fields are filled, so `{{...}}` in a --body stays
    as typed. Recipients given on the command line replace the template's
    rather than add to them.
    """
    template = load(name)
    given = {field: fields[field] for field in FIELDS if fields.get(field) not in (None, "", [])}
    filled, missing, unused = render({key: value for key, value in template.items() if key not in given}, variables)
    filled.update(given)
    if missing:
        raise TemplateError(
            f"The template {name} needs a value for {', '.join(missing)}. "
            + " ".join(f"--var {key}=..." for key in missing),
            code="template_variable_missing",
        )
    info = {"name": name, "variables": sorted(variables)}
    if unused:
        info["unusedVariables"] = unused
    return filled, info


def parse_variables(pairs: list[str] | None) -> dict[str, str]:
    values: dict[str, str] = {}
    for pair in pairs or []:
        key, sep, value = pair.partition("=")
        if not sep or not key.strip():
            raise TemplateError(f"--var takes NAME=VALUE, not {pair!r}.")
        values[key.strip()] = value
    return values


def register(sub: Any) -> None:
    parser = sub.add_parser(
        "template",
        help=LOCAL_SUMMARIES["template"],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Draft templates. A template holds a subject, body, recipients, and account;\n"
            "any of them can carry {{name}} placeholders. Use one with\n"
            "`mailctl draft-create --template NAME --var name=value`.\n\n"
            "  list     Every template (default)\n"
            "  show     One template and its placeholders\n"
            "  save     Create a template from the options below\n"
            "  preview  Fill a template with --var values; saves nothing\n"
            "  delete   Remove a template"
        ),
    )
    parser.add_argument("action", nargs="?", default="list", choices=("list", "show", "save", "delete", "preview"), metavar="ACTION")
    parser.add_argument("name", nargs="?", metavar="NAME", help="Template name")
    parser.add_argument("--subject", help="Subject line")
    parser.add_argument("--body", help="Body as plain text")
    parser.add_argument("--body-file", metavar="FILE", help="Read the body from a file")
    parser.add_argument("--to", action="append", metavar="ADDRESS", help="Recipient; repeat for several")
    parser.add_argument("--cc", action="append", metavar="ADDRESS", help="Cc recipient; repeat for several")
    parser.add_argument("--bcc", action="append", metavar="ADDRESS", help="Bcc recipient; repeat for several")
    parser.add_argument("--account", help="Mail account to send from")
    parser.add_argument("--var", action="append", metavar="NAME=VALUE", help="With preview: a placeholder's value")
    parser.add_argument("--replace", action="store_true", help="With save: overwrite a template of the same name")
    parser.add_argument("--json", action="store_true", help="Print JSON")
    parser.add_argument("--no-color", action="store_true", help="Print without colors")


def _command(args: argparse.Namespace) -> dict[str, Any]:
    action = getattr(args, "action", None) or "list"
    name = getattr(args, "name", None)
    if action == "list":
        rows = list_all()
        return {"status": "ok", "count": len(rows), "templates": rows}
    if not name:
        raise TemplateError(f"`mailctl template {action}` needs a template name.")
    if action == "show":
        template = load(name)
        return {"status": "ok", "template": {**template, "name": name, "placeholders": placeholders(template)}}
    if action == "delete":
        if not delete(name):
            raise TemplateError(f"There is no template called {name}.", code="template_not_found", exit_code=1)
        return {"status": "ok", "deleted": name}
    if action == "save":
        body = getattr(args, "body", None)
        if body is not None and getattr(args, "body_file", None):
            raise TemplateError("Give --body or --body-file, not both.")
        if getattr(args, "body_file", None):
            path = Path(args.body_file).expanduser()
            try:
                body = path.read_text(encoding="utf-8")
            except OSError as exc:
                raise TemplateError(f"Could not read {path}: {exc}", code="body_unreadable", exit_code=1) from exc
            except UnicodeDecodeError as exc:
                raise TemplateError(
                    f"{path} is not UTF-8 text. Save it as UTF-8 and try again.", code="body_unreadable", exit_code=1
                ) from exc
        fields = {
            "subject": getattr(args, "subject", None),
            "body": body,
            "to": getattr(args, "to", None),
            "cc": getattr(args, "cc", None),
            "bcc": getattr(args, "bcc", None),
            "account": getattr(args, "account", None),
        }
        template = save(name, fields, replace=bool(getattr(args, "replace", False)))
        return {"status": "ok", "template": {**template, "name": name, "placeholders": placeholders(template)}}
    # preview: fill what can be filled and say what is missing. Nothing is saved.
    template = load(name)
    filled, missing, unused = render(template, parse_variables(getattr(args, "var", None)))
    return {
        "status": "ok" if not missing else "partial",
        "name": name,
        "preview": filled,
        "missing": missing,
        "unusedVariables": unused,
        "ready": not missing,
    }


def run_template(args: argparse.Namespace, *, json_mode: bool) -> int:
    try:
        payload = _command(args)
    except TemplateError as exc:
        emit_error(code=exc.code, message=str(exc))
        return exc.exit_code
    if json_mode:
        emit_json(payload)
        return 0
    if "templates" in payload:
        for row in payload["templates"]:
            marks = ", ".join(row["placeholders"]) or "no placeholders"
            print(f"{row['name']}  {row['subject']}  ({marks})")
            for label, key in (("Cc", "cc"), ("Bcc", "bcc")):
                if row.get(key):
                    print(f"  {label}: {', '.join(row[key])}")
        if not payload["templates"]:
            print("No templates yet. Save one with `mailctl template save NAME --subject ... --body ...`.")
        return 0
    if "preview" in payload:
        preview = payload["preview"]
        print(f"To: {', '.join(preview.get('to') or [])}")
        for label, key in (("Cc", "cc"), ("Bcc", "bcc")):
            if preview.get(key):
                print(f"{label}: {', '.join(preview[key])}")
        print(f"Subject: {preview.get('subject')}")
        print()
        print(preview.get("body"))
        if payload["missing"]:
            print(f"\nmissing: {', '.join(payload['missing'])}")
        return 0
    emit_json(payload)
    return 0


__all__ = [
    "TemplateError",
    "apply_template",
    "delete",
    "list_all",
    "load",
    "parse_variables",
    "placeholders",
    "register",
    "render",
    "run_template",
    "save",
    "templates_dir",
]
