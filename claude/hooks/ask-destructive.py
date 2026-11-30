#!/usr/bin/env python3
"""PreToolUse hook that asks before a destructive Bash command.

Claude Code runs this hook before every Bash call. The hook parses the command
the way a shell would: it splits compound commands, unwraps `sh -c`, `sudo`
and similar wrappers, reduces `/bin/rm` to `rm`, and skips git's global
options. When a command deletes, discards or overwrites work, the hook answers
"ask", so the user confirms it even in bypassPermissions mode.

The reason in the prompt has three parts: the check that fired, facts that the
hook measured (file counts, uncommitted changes, remote commits), and the
description that the agent wrote for the call.

A text check stops accidents, not an attacker: a command can still hide its
meaning, for example in base64 piped into `sh`. Only the Bash sandbox limits
what a command can reach.
"""
import json
import os
import re
import shlex
import subprocess
import sys
import time

SEPARATORS = {";", "&&", "||", "|", "|&", "&", "(", ")"}
PIPES = {"|", "|&"}
# Programs that run their arguments as another command.
WRAPPERS = {"sudo", "doas", "env", "command", "builtin", "exec", "nice", "nohup", "time", "noglob", "xargs", "stdbuf", "caffeinate"}
# Wrappers whose first argument is a value, not the command.
WRAPPERS_WITH_VALUE = {"timeout": 1}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
INTERPRETERS = SHELLS | {"python", "python3", "perl", "ruby", "node"}
DOWNLOADERS = {"curl", "wget"}
ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# -c alone or in a bundle such as -lc or -ec: the next word is the script.
SHELL_SCRIPT_FLAG = re.compile(r"^-[a-zA-Z]*c$")
SUBSTITUTION = re.compile(r"\$\(([^()]*)\)|`([^`]*)`")
# An interpreter that runs a download through $(...), `...` or <(...), with no pipe.
DOWNLOAD_INTO_INTERPRETER = re.compile(r"\b(sh|bash|zsh|dash|ksh|fish|python3?|perl|ruby|node)\b[^|;&\n]*?(\$\(|<\(|`)\s*(curl|wget)\b")

# git options that come before the subcommand, and those that take a value.
GIT_OPTIONS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}
OPEN_MODES = {"777", "0777", "a+rwx", "ugo+rwx", "a=rwx", "ugo=rwx", "o+w", "a+w"}

# Limits that keep the hook fast on a huge folder or a slow repository.
MAX_COUNTED_FILES = 100_000
WALK_SECONDS = 2.0
GIT_TIMEOUT_SECONDS = 3
MAX_LISTED_ITEMS = 5
BYTES_PER_KB = 1024
SIZE_UNITS = ["B", "KB", "MB", "GB", "TB"]
MAX_DESCRIPTION_CHARS = 300


def main():
    payload = json.load(sys.stdin)
    if payload.get("tool_name") != "Bash":
        return
    tool_input = payload.get("tool_input") or {}
    command = tool_input.get("command") or ""
    cwd = payload.get("cwd") or os.getcwd()
    try:
        findings = inspect_command(command, cwd)
    except Exception as error:  # A bug here must not let a destructive command through silently.
        findings = [f"The destructive-command hook failed on this command ({type(error).__name__}: {error}), so it asks instead."]
    if not findings:
        return
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "ask",
        "permissionDecisionReason": build_reason(findings, tool_input.get("description")),
    }}))


def build_reason(findings, description):
    parts = list(findings)
    if description:
        parts.append(f'Agent\'s reason: "{description.strip()[:MAX_DESCRIPTION_CHARS]}"')
    else:
        parts.append("Agent's reason: none given.")
    return "\n\n".join(parts)


def inspect_command(command, cwd):
    """Returns one finding text for each destructive operation in the command."""
    try:
        segments = split_segments(command)
    except ValueError:
        # Unbalanced quotes: the shell would reject it too, so only a coarse scan is possible.
        return coarse_scan(command)
    findings = []
    download = DOWNLOAD_INTO_INTERPRETER.search(command)
    if download:
        findings.append(f"Runs a downloaded script: {command.strip()[:MAX_DESCRIPTION_CHARS]}\nThe {download.group(1)} interpreter executes whatever the download returns, unread.")
    current_dir = cwd
    for index, (words, operator) in enumerate(segments):
        words = unwrap(words)
        if not words:
            continue
        program = os.path.basename(words[0])
        if program == "cd" and len(words) > 1:
            current_dir = resolve(words[1], current_dir)
            continue
        next_words = unwrap(segments[index + 1][0]) if index + 1 < len(segments) else []
        piped_into = os.path.basename(next_words[0]) if operator in PIPES and next_words else None
        findings.extend(inspect_words(words, program, current_dir, piped_into))
    for match in SUBSTITUTION.finditer(command):
        findings.extend(inspect_command(match.group(1) or match.group(2), cwd))
    return dedupe(findings)


def split_segments(command):
    """Splits a command line into simple commands, each with the operator after it."""
    lexer = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    segments, words = [], []
    for token in lexer:
        if token in SEPARATORS:
            segments.append((words, token))
            words = []
        else:
            words.append(token)
    segments.append((words, None))
    return segments


def unwrap(words):
    """Drops leading variable assignments and wrapper programs such as sudo or timeout."""
    words = list(words)
    while words:
        program = os.path.basename(words[0])
        if ENV_ASSIGNMENT.match(words[0]):
            words = words[1:]
        elif program in WRAPPERS:
            words = words[1:]
            while words and words[0].startswith("-"):
                words = words[1:]
        elif program in WRAPPERS_WITH_VALUE:
            words = words[1:]
            while words and words[0].startswith("-"):
                words = words[1:]
            words = words[WRAPPERS_WITH_VALUE[program]:]
        else:
            return words
    return words


def inspect_words(words, program, cwd, piped_into):
    script_flag = next((i for i, word in enumerate(words[1:], 1) if SHELL_SCRIPT_FLAG.match(word)), None)
    if program in SHELLS and script_flag is not None:
        script_index = script_flag + 1
        return inspect_command(words[script_index], cwd) if script_index < len(words) else []
    if program == "eval":
        return inspect_command(" ".join(words[1:]), cwd)
    if program in DOWNLOADERS and piped_into in INTERPRETERS:
        return [f"Runs a downloaded script: {display(words)} | {piped_into}\nThe {piped_into} interpreter executes whatever the download returns, unread."]
    if program == "rm":
        return check_rm(words, cwd)
    if program == "find":
        return check_find(words, cwd)
    if program == "git":
        return check_git(words, cwd)
    if program == "chmod":
        return check_chmod(words)
    if program in {":", "true"} or words[0].startswith(">"):
        return check_truncate(words, cwd)
    return []


def check_rm(words, cwd):
    flags, targets = split_flags(words[1:])
    short = "".join(flag[1:] for flag in flags if not flag.startswith("--"))
    recursive = "r" in short or "R" in short or "--recursive" in flags
    if not recursive:
        return []
    forced = "f" in short or "--force" in flags
    title = "Recursive forced delete" if forced else "Recursive delete"
    facts = [describe_path(target, cwd) for target in targets] or ["No target path given."]
    return [f"{title}: {display(words)}\n" + "\n".join(facts)]


def check_find(words, cwd):
    deletes = "-delete" in words
    exec_index = next((i for i, word in enumerate(words) if word in {"-exec", "-execdir", "-ok", "-okdir"}), None)
    runs_rm = exec_index is not None and exec_index + 1 < len(words) and os.path.basename(words[exec_index + 1]) == "rm"
    if not (deletes or runs_rm):
        return []
    roots = [word for word in words[1:] if not word.startswith(("-", "(", ")", "!"))][:1] or ["."]
    return [f"Deletes every file that find matches: {display(words)}\n{describe_path(roots[0], cwd)}"]


def check_git(words, cwd):
    repo_dir, index = cwd, 1
    while index < len(words) and words[index].startswith("-"):
        option = words[index]
        name = option.split("=", 1)[0]
        if name in GIT_OPTIONS_WITH_VALUE and "=" not in option:
            if option == "-C" and index + 1 < len(words):
                repo_dir = resolve(words[index + 1], repo_dir)
            index += 2
        else:
            index += 1
    if index >= len(words):
        return []
    subcommand, args = words[index], words[index + 1:]
    checker = GIT_CHECKS.get(subcommand)
    return checker(words, args, repo_dir) if checker else []


def check_git_push(words, args, repo_dir):
    flags, positional = split_flags(args)
    force_flags = {"--force", "--force-with-lease", "--mirror", "--delete", "--prune"}
    forced = any(flag.split("=", 1)[0] in force_flags for flag in flags)
    forced = forced or any(flag.startswith("-") and not flag.startswith("--") and ("f" in flag or "d" in flag) for flag in flags)
    plus_refspecs = [ref for ref in positional[1:] if ref.startswith("+") or ref.startswith(":")]
    if not (forced or plus_refspecs):
        return []
    remote = positional[0] if positional else "origin"
    branches = [ref.lstrip("+:").split(":")[-1] for ref in positional[1:]] or [git(repo_dir, "branch", "--show-current") or "the current branch"]
    facts = []
    for branch in branches:
        lost = git(repo_dir, "log", "--oneline", f"HEAD..{remote}/{branch}")
        if lost is None:
            facts.append(f"{remote}/{branch}: no remote-tracking branch here, so the hook cannot list what the push overwrites.")
        elif lost:
            commits = lost.splitlines()
            facts.append(f"{remote}/{branch} has {len(commits)} commit(s) that HEAD does not have, and the push discards them:\n" + list_items(commits))
        else:
            facts.append(f"{remote}/{branch} (as last fetched) has no commit that HEAD lacks.")
    return [f"Overwrites remote history: {display(words)}\n" + "\n".join(facts)]


def check_git_clean(words, args, repo_dir):
    flags, _ = split_flags(args)
    if any(flag in {"-n", "--dry-run"} or (not flag.startswith("--") and "n" in flag) for flag in flags):
        return []
    preview = git(repo_dir, "clean", "-n", *[flag for flag in flags if flag not in {"-i", "--interactive"}])
    lines = [line.replace("Would remove ", "") for line in (preview or "").splitlines()]
    fact = f"It deletes {len(lines)} untracked path(s):\n{list_items(lines)}" if lines else "git clean -n lists nothing to delete right now."
    return [f"Deletes untracked files: {display(words)}\n{fact}"]


def check_git_reset(words, args, repo_dir):
    if "--hard" not in args:
        return []
    return [f"Discards uncommitted changes: {display(words)}\n{describe_changes(repo_dir, [])}"]


def check_git_checkout(words, args, repo_dir):
    forced = any(flag in {"-f", "--force"} for flag in args)
    if "--" not in args and not forced and "." not in args:
        return []
    paths = args[args.index("--") + 1:] if "--" in args else []
    return [f"Discards uncommitted changes: {display(words)}\n{describe_changes(repo_dir, paths)}"]


def check_git_restore(words, args, repo_dir):
    flags, paths = split_flags(args)
    staged_only = any(flag in {"--staged", "-S"} for flag in flags) and not any(flag in {"--worktree", "-W"} for flag in flags)
    if staged_only:
        return []
    return [f"Discards uncommitted changes: {display(words)}\n{describe_changes(repo_dir, paths)}"]


def check_git_stash(words, args, repo_dir):
    if not args or args[0] not in {"drop", "clear"}:
        return []
    entries = (git(repo_dir, "stash", "list") or "").splitlines()
    target = entries if args[0] == "clear" else entries[:1] if len(args) == 1 else [entry for entry in entries if entry.startswith(args[1])]
    fact = f"It deletes {len(target)} stash entr(ies):\n{list_items(target)}" if target else "The stash holds no matching entry."
    return [f"Deletes stashed work: {display(words)}\n{fact}"]


def check_git_branch(words, args, repo_dir):
    flags, names = split_flags(args)
    short = "".join(flag[1:] for flag in flags if not flag.startswith("--"))
    force_delete = "D" in short or (("d" in short or "--delete" in flags) and ("f" in short or "--force" in flags))
    if not force_delete:
        return []
    facts = []
    for name in names:
        unmerged = git(repo_dir, "log", "--oneline", f"HEAD..{name}")
        if unmerged:
            facts.append(f"{name} has {len(unmerged.splitlines())} commit(s) that HEAD does not have, and they become unreachable.")
        else:
            facts.append(f"{name}: every commit is already in HEAD." if unmerged == "" else f"{name}: the hook could not read this branch.")
    return [f"Force-deletes a branch: {display(words)}\n" + "\n".join(facts)]


GIT_CHECKS = {
    "push": check_git_push,
    "clean": check_git_clean,
    "reset": check_git_reset,
    "checkout": check_git_checkout,
    "restore": check_git_restore,
    "stash": check_git_stash,
    "branch": check_git_branch,
}


def check_chmod(words):
    flags, rest = split_flags(words[1:])
    if not rest or rest[0] not in OPEN_MODES:
        return []
    recursive = any(flag in {"-R", "--recursive"} for flag in flags)
    scope = "recursively, for every file below" if recursive else "for"
    return [f"Gives every user write access: {display(words)}\nMode {rest[0]} applies {scope} {', '.join(rest[1:]) or 'the target'}."]


def check_truncate(words, cwd):
    """A bare redirect such as `> file` or `: > file` empties the file."""
    redirect_index = next((i for i, word in enumerate(words) if word in {">", ">|"}), None)
    if redirect_index is None or redirect_index + 1 >= len(words):
        return []
    if any(word for word in words[:redirect_index] if word not in {":", "true"}):
        return []
    target = words[redirect_index + 1]
    path = resolve(target, cwd)
    if not os.path.isfile(path):
        return []
    return [f"Empties a file: {display(words)}\n{target} holds {format_size(os.path.getsize(path))} now, and the redirect leaves 0 B."]


def coarse_scan(command):
    patterns = [r"\brm\s+-\w*[rR]", r"\bgit\b.*\bpush\b.*(-f\b|--force)", r"\bgit\b.*\b(clean|reset\s+--hard)\b"]
    if any(re.search(pattern, command) for pattern in patterns):
        return [f"The command has unbalanced quotes, so the hook could not parse it, and it mentions a destructive operation:\n{command[:MAX_DESCRIPTION_CHARS]}"]
    return []


def describe_path(target, cwd):
    if re.search(r"[$*?\[{`]", target):
        return f"{target}: holds a variable or a glob, so the hook cannot measure what it matches."
    path = resolve(target, cwd)
    if not os.path.lexists(path):
        return f"{target}: does not exist."
    if os.path.islink(path) or os.path.isfile(path):
        return f"{target}: one file of {format_size(os.path.getsize(path) if os.path.isfile(path) else 0)}{tracking_note(path)}."
    files, size, complete = count_tree(path)
    counted = f"{files:,} files ({format_size(size)})" if complete else f"more than {files:,} files (counting stopped)"
    return f"{target}: {counted}{tracking_note(path)}."


def count_tree(path):
    deadline = time.monotonic() + WALK_SECONDS
    files, size = 0, 0
    for root, _, names in os.walk(path):
        for name in names:
            files += 1
            try:
                size += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass  # The file vanished during the walk, so it adds nothing.
            if files >= MAX_COUNTED_FILES or time.monotonic() > deadline:
                return files, size, False
    return files, size, True


def tracking_note(path):
    directory = path if os.path.isdir(path) else os.path.dirname(path)
    tracked = git(directory, "ls-files", "--", path)
    if tracked is None:
        return ", outside any git repository"
    tracked_count = len(tracked.splitlines())
    if not tracked_count:
        return ", none of it tracked by git"
    dirty = git(directory, "status", "--porcelain", "--untracked-files=no", "--", path) or ""
    dirty_count = len(dirty.splitlines())
    changes = f", {dirty_count} with uncommitted changes" if dirty_count else ", all committed"
    return f", {tracked_count:,} tracked by git{changes}"


def describe_changes(repo_dir, paths):
    status = git(repo_dir, "status", "--porcelain", "--untracked-files=no", "--", *paths)
    if status is None:
        return "The hook could not read the repository status."
    changed = status.splitlines()
    if not changed:
        return "No tracked file has uncommitted changes right now."
    return f"{len(changed)} tracked file(s) lose their uncommitted changes:\n{list_items(changed)}"


def git(directory, *args):
    """Runs a read-only git command. Returns its output, or None when git fails."""
    try:
        result = subprocess.run(["git", "-C", directory, *args], capture_output=True, text=True, timeout=GIT_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def split_flags(args):
    flags, positional, after_separator = [], [], False
    for arg in args:
        if after_separator or not arg.startswith("-") or arg == "-":
            positional.append(arg)
        elif arg == "--":
            after_separator = True
        else:
            flags.append(arg)
    return flags, positional


def resolve(target, cwd):
    return os.path.normpath(os.path.join(cwd, os.path.expanduser(target)))


def list_items(items):
    shown = [f"  {item.strip()}" for item in items[:MAX_LISTED_ITEMS]]
    if len(items) > MAX_LISTED_ITEMS:
        shown.append(f"  and {len(items) - MAX_LISTED_ITEMS} more")
    return "\n".join(shown)


def format_size(size):
    for unit in SIZE_UNITS:
        if size < BYTES_PER_KB or unit == SIZE_UNITS[-1]:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= BYTES_PER_KB
    return f"{size} B"


def display(words):
    return " ".join(shlex.quote(word) for word in words)


def dedupe(findings):
    return list(dict.fromkeys(findings))


if __name__ == "__main__":
    main()
