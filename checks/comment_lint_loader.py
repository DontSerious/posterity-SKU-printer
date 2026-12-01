"""Loads the one comment_lint.py, ~/.claude/skills/delete-comment/scripts/comment_lint.py (private-claude#21); this repo carries no copy.

  comment_lint_loader.py check|update|init|rename|stats|selftest   runs it as its own command line

The directory comes from COMMENT_LINT_DIR when that is set. A runner on a machine without ~/.claude ships the file and sets it.
Without the file this exits 1 naming the path and the variable; it never skips.
"""
import importlib.util
import os
import sys

ENV = "COMMENT_LINT_DIR"
DEFAULT = os.path.join("~", ".claude", "skills", "delete-comment", "scripts")


def path():
    return os.path.join(os.path.expanduser(os.environ.get(ENV) or DEFAULT), "comment_lint.py")


def load():
    where = path()
    if not os.path.isfile(where):
        sys.exit(f"comment_lint: {where} is missing; set {ENV} to the directory that holds comment_lint.py (default {DEFAULT})")
    spec = importlib.util.spec_from_file_location("comment_lint", where)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    sys.exit(load().main())
