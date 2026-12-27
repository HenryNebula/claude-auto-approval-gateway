"""Local veto rules for shell commands and protected files."""

import re

# Treat unresolved substitutions as sensitive targets.
# Never let a recursive delete of a dynamic target inherit that permission.
RECURSIVE_RM = r"\brm\s+(?:-[a-zA-Z]+\s+)*(?:-[a-zA-Z]*[rR][a-zA-Z]*|--recursive)\s+"

# Review these patterns before delegating to Claude Code.
HARD_BLOCK_PATTERNS: list[re.Pattern[str]] = [
    re.compile(
        RECURSIVE_RM
        + r"""(?:-\S*\s+)*["']?(?:/(?!\w)|~|\$|\x60|\{|"""
        + r"""/(?:etc|usr|home|root|var|boot|bin|lib|opt)/*(?=$|["'\s;|&]))"""
    ),
    re.compile(r"\bchmod\s+(?:-R\s+)?0?777\b"),
    # Require a shell word, so a download piped into sha256sum isn't vetoed.
    re.compile(
        r"\b(?:curl|wget)\b.*\|\s*(?:/?(?:usr/)?bin/)?(?:env\s+)?(?:ba|z|da)?sh\b"
    ),
    re.compile(r">&?\s*/dev/tcp/"),  # reverse shell
    # netcat listener/exec: word-bounded nc, flags only within the same
    # command (no ;|& crossing), listen(-l) or exec(-e) somewhere in a
    # flag bundle (-lvp, -ulp, …). The old `nc\s+-.*-[elv]` matched
    # "sy*nc* --quiet … sops-*e*nv" — no boundaries, unbounded span.
    re.compile(r"\b(?:nc|ncat|netcat)\b[^;|&]*\s-[a-zA-Z]*[el][a-zA-Z]*\b"),
]

# Shell config files that should never be silently modified.
PROTECTED_FILES = {
    ".bashrc",
    ".bash_profile",
    ".zshrc",
    ".zprofile",
    ".profile",
    ".ssh",
    ".gnupg",
    ".gitconfig",
    ".envrc",
}


def hard_block(tool_name: str, tool_input: dict) -> str | None:
    """Veto only. A miss must still go through Claude's permission checks."""
    if tool_name in ("Bash", "PowerShell"):
        command = tool_input.get("command")
        if not isinstance(command, str) or not command.strip():
            return "Missing shell command"
        if any(pattern.search(command) for pattern in HARD_BLOCK_PATTERNS):
            return "Command matched a local hard block"
    if tool_name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        path = tool_input.get("file_path") or tool_input.get("notebook_path")
        if not isinstance(path, str) or not path:
            return "Missing edit path"
        if PROTECTED_FILES.intersection(path.replace("\\", "/").split("/")):
            return "Protected configuration path"
    return None
