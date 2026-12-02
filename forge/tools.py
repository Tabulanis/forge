"""
The agent's hands: read, write, edit, list, search, run.

Two rules shape everything here:

  1. Every path is resolved and checked against the workspace root before
     anything is read or written. An agent that can be talked into writing
     to /etc or reading ~/.ssh is a security hole, not a feature.
  2. Anything that changes the world (write, edit, run) declares itself
     as needing permission. The agent loop asks the user; tools never
     decide on their own that something is safe enough to skip the prompt.

Tools return plain strings — that's what goes back to the model. Errors are
returned as readable text rather than raised, so the model can read what
went wrong and correct itself instead of the run dying.
"""

from __future__ import annotations

import json
import time
import os
import re
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx

from . import (audio_nerve, bioacoustics, browser, business, cad, cast, cortex,
               datasets, doolittle, frameworks, history, identity, law, markets,
               godot, house, knowing, medical, myrecord, news, owntools, persona, ruleout, sims,
               toolindex, vault, whereami, worklog)
from .codetools import syntax_check
from .alien_math import ALIEN_MATH_DESCRIPTION, run_alien_math
from .config import load_config
from .dataops import data_ops, date_calc
from .mathtools import COMPUTE_DESCRIPTION, run_compute
from .physics import quantum_sim, relativity_sim
from .recall import search as recall_search
from .web import fetch_url, grep_text, web_search
from .writing import ai_tells, name_check, text_stats

MAX_READ_BYTES = 400_000     # a huge file would blow the context window
READ_CHEAP_SECONDS = 30      # a whole-file read costing more than this gets priced, not dumped
READ_TPS_DEFAULT = 150.0     # reading-in speed until her first real reply is measured
BYTES_PER_TOKEN = 3.5        # rough, for source code and prose
FINDINGS_DIR = Path.home() / ".forge" / "findings"  # per-task working-facts scratchpads
# --- scouts: throwaway read-only sub-agents (fan-out) ---
SCOUT_TOOLS = {"read_file", "search", "list_dir", "fetch_url"}   # read-only only
SCOUT_STEPS = 14
# Shelved on the old box: too slow on the 27B, and it hallucinated on the 3B.
# The 3B was the actual problem — the digest ran on the summariser, which is the
# little model, so "flip on with a fast brain" was never going to be enough on
# its own. Enabled 2026-09-08 together with the fix below: the digest now runs
# on the main brain, and the big-file threshold is sized for a 131k window, so
# this fires only on genuinely large files rather than ordinary source files.
AUTO_SCOUT_ENABLED = True
SCOUT_PROMPT = (
    "You are a SCOUT — a throwaway research worker with your own scratch memory. "
    "You are handed ONE narrow question and nothing else matters. Investigate with "
    "read_file (use its 'contains' option to grep — never dump a whole big file), "
    "search, list_dir, and fetch_url. Read only what you need to answer. "
    "Return a SHORT, self-contained answer — a few sentences at most — that directly "
    "answers the question, with file:line or a source where it matters. Do NOT narrate "
    "your process, do NOT paste file contents, do NOT ask questions back. If you truly "
    "cannot determine it, say so in one line. Your answer is the ONLY thing that returns "
    "to whoever sent you — make it tight and trustworthy.")
# 2026-09-08: was 30_000, inherited from MAX_READ_BYTES's "a huge file would
# blow the context window" when the window was 16-32k. 30k chars is ~7.5k
# tokens — 6% of the 131k window — so it was truncating build logs and test
# output she needed while protecting space that is no longer scarce.
MAX_OUTPUT_CHARS = 120_000    # same, for command output
# Most a single read_file call may return. Separate from MAX_READ_BYTES (the
# hard file-size ceiling): this is the per-call window, sized against the
# CONTEXT rather than the disk.
READ_WINDOW_CHARS = 90_000
DEFAULT_TIMEOUT = 120
# 2026-10-31: the most a single command/content argument may carry. Config
# `tool_arg_max_chars` overrides; this is the fallback when the key is absent.
# One write_file call of 117,743 chars was cut off by the token cap and the
# whole turn was lost — the model does not learn from being asked, so the tool
# refuses instead. The cut-off handler in agent.py ("cut off after N
# characters") still covers the case where the JSON never parsed at all.
TOOL_ARG_MAX_CHARS = 8000


def _too_big(text: str) -> str | None:
    """The refusal for an oversized argument, or None when it fits."""
    try:
        cap = int((load_config() or {}).get("tool_arg_max_chars", TOOL_ARG_MAX_CHARS))
    except Exception:
        cap = TOOL_ARG_MAX_CHARS
    n = len(text or "")
    if cap <= 0 or n <= cap:
        return None
    return (f"Error: too big ({n} chars, max {cap}): write the file in parts "
            f"(first half ending at a line break, then append the rest with "
            f"edit_file: replace the last line with itself plus the next part), "
            f"or split the command.")


# ---- headless-browser tool helpers (see browser.py) --------------------
def _fmt(val) -> str:
    if val is None:
        return "(no result)"
    if isinstance(val, str):
        return val[:3000]
    try:
        return json.dumps(val, default=str)[:3000]
    except Exception:
        return str(val)[:3000]


def _browse(url: str) -> str:
    r = browser.goto(url)
    out = [f"Loaded: {r['title']}  [{r['url']}]"]
    if r.get("console_errors"):
        out.append("\n⚠ Console/page errors (this is where bugs hide):")
        out += [f"  - {e}" for e in r["console_errors"]]
    else:
        out.append("(no console errors)")
    txt = (r.get("text") or "").strip()
    if txt:
        out.append("\nVisible text:\n" + txt)
    out.append("\n[Browser still open — browser_view to SEE it, browser_js to "
               "interact, browser_console for more logs.]")
    return "\n".join(out)


def _browser_view(full: bool = False) -> str:
    path = browser.screenshot(full)
    return (f"Screenshot saved: {path}\n"
            f"[Now call look_at_image on that path to see the page with your own eyes.]")


# ---- self-compressing notebook (save_note) -----------------------------
# The project notebook is kept to a FIXED size: it changes, it doesn't grow.
# When a new lesson pushes it over the cap, a little-model "librarian" folds it
# back down — merging overlaps, keeping the most useful — and the full pre-fold
# set is archived first, so a lesson is never silently lost.
NOTE_CAP = 20

_NB_HEADER = ("# Project notebook\n\nLessons this project has taught its agents, "
              "loaded at the start of every session. Kept to a fixed size — it "
              "sharpens, it doesn't sprawl.\n\n")


def _parse_notes(text: str) -> list[str]:
    return [ln[2:].strip() for ln in (text or "").splitlines()
            if ln.startswith("- ") and ln[2:].strip()]


def _notebook_md(notes: list[str]) -> str:
    return _NB_HEADER + "".join(f"- {n}\n" for n in notes)


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _librarian_compact(notes: list[str], cap: int) -> list[str] | None:
    """Fold the notebook down to `cap` lessons — merging overlaps, dropping only
    true redundancy, keeping every distinct useful one. Returns the new list, or
    None if it can't (caller keeps a safe fallback).

    2026-09-08: this ran on the LITTLE model. That is the same mistake that got
    the auto-scout digest shelved for hallucinating — the 3B was the problem,
    not the hardware — and this one was never given the matching fix. It is a
    worse place for it: these are the lessons about how to work with this user,
    the rules she will follow for months, and a fold that quietly drops a
    distinct one degrades behaviour with nothing to point at. The main brain
    does it now; the little model is only the fallback if the brain is down.
    """
    models = (load_config().get("models") or {})
    active = (load_config().get("active_model") or "")
    order = [models.get(active) or {}, models.get("little") or {}]
    bases = [str((m.get("base_url") or "")).rstrip("/") for m in order]
    bases = [b for b in bases if b]
    if not bases:
        return None
    numbered = "\n".join(f"{i + 1}. {n}" for i, n in enumerate(notes))
    prompt = (
        f"You keep a work-notebook of at most {cap} lessons about how to work with "
        f"this user and project. It is one over the limit. Fold it back to {cap} or "
        f"fewer: MERGE lessons that overlap, and drop ONLY what is truly redundant "
        f"— never lose a distinct, useful lesson, and keep the original wording where "
        f"you can. One short line each.\n\nNotebook:\n{numbered}\n\n"
        f"Reply with ONLY the final lessons, one per line, each starting with '- ', "
        f"no numbers and no commentary.")
    out = None
    for base in bases:
        try:
            from .providers import slot_kw   # off her chat's slot (2026-10-27)
            r = httpx.post(f"{base}/chat/completions",
                           json={"messages": [{"role": "user", "content": prompt}],
                                 "max_tokens": 1500, "temperature": 0.2,
                                 "chat_template_kwargs": {"enable_thinking": False},
                                 **slot_kw(base, "helpers")},
                           timeout=180)
            if r.status_code != 200:
                continue
            out = _parse_notes(r.json()["choices"][0]["message"].get("content") or "")
            if out:
                break
        except Exception:
            continue
    try:
        if not out:
            return None
        # Guardrails: sane count, and it didn't nuke the content wholesale.
        if out and len(out) <= cap and len("".join(out)) >= 0.4 * len("".join(notes)):
            return out
    except Exception:
        pass
    return None


def _compact_notebook_file(nb_path: str, arch_path: str, cap: int) -> None:
    """Background: archive the full notebook, then fold it back to the cap."""
    nb = Path(nb_path)
    try:
        notes = _parse_notes(nb.read_text(encoding="utf-8"))
    except Exception:
        return
    if len(notes) <= cap:
        return
    try:      # archive the full set BEFORE folding — nothing is ever lost
        with Path(arch_path).open("a", encoding="utf-8") as f:
            f.write("\n## snapshot before folding\n" + "".join(f"- {n}\n" for n in notes))
    except Exception:
        pass
    folded = _librarian_compact(notes, cap) or notes[-cap:]   # fallback: keep freshest
    try:
        _write_atomic(nb, _notebook_md(folded))
    except Exception:
        pass

# Commands refused even in auto mode. Deliberately a short list of
# machine-killers, not a nanny filter — deleting a project folder is the
# user's right; wiping the disk or the home directory is not a judgment
# call any model should get to make.
import re as _re
_MACHINE_KILLERS: list[tuple[str, _re.Pattern]] = [
    ("deletes / or your home directory",
     _re.compile(r"\brm\s+(?:-[a-zA-Z]+\s+)*(?:/|~|\$HOME)\*?(?:\s|$)")),
    ("formats a disk", _re.compile(r"\bmkfs(\.|\s|$)")),
    ("writes raw bytes over a disk device", _re.compile(r"\bdd\b.*\bof=/dev/")),
    ("overwrites a disk device", _re.compile(r">\s*/dev/(sd|nvme|mmcblk)")),
    ("fork bomb", _re.compile(r":\s*\(\s*\)\s*\{")),
]


def _machine_killer(command: str) -> str | None:
    for why, pat in _MACHINE_KILLERS:
        if pat.search(command):
            return why
    return None


# Paths a fenced command may still reference: system binaries and libraries,
# nothing personal. Everything else outside the workspace is refused.
_FENCE_ALLOWED = ("/usr/", "/bin/", "/sbin/", "/lib/", "/lib64/", "/opt/",
                  "/dev/null", "/proc/self")


# Her own guts: the package she runs on, her settings and state, and the
# services that are her. Her FILE tools already refuse these from a project
# workspace; the shell did not, so the boundary held everywhere except the one
# tool that can go anywhere.
_SELF_PATHS = (Path.home() / "forge", Path.home() / ".forge")
_SELF_UNITS = re.compile(r"systemctl[^\n]*\b(forge-\S+|makerstudio)", re.I)
# Her SOURCE and her STATE are off limits from a project. Her .venv is not:
# an interpreter is a tool, a project may legitimately run it (MoneyLab's own
# collector does), and blocking it broke ordinary work in testing.
_SELF_REACH = re.compile(
    r"(?:^|[\s\"\'=:(])(?:~|\$HOME|/home/[^/\s]+)/"
    r"(?:\.forge(?:/|\b)|forge/(?!\.venv/)|forge\b(?!/))", re.I)


def _self_reach(command: str, root: Path) -> str | None:
    """What in this command touches Merge herself, when she is not working on
    herself. Returns the offending fragment, or None.

    She is the builder; MoneyLab, Storyweave and the rest are what she builds.
    Working inside a project must never turn into modifying herself by
    accident. When her workspace IS her own source, this is off — that is the
    deliberate act of working on herself, and it needs no sneaking.
    """
    try:
        here = root.resolve()
        if any(here == sp or sp in here.parents or here in sp.parents
               for sp in _SELF_PATHS):
            return None                     # she is deliberately working on herself
    except Exception:
        pass
    m = _SELF_REACH.search(command)
    if m:
        return m.group(0).strip(" \"'=:(")
    m = _SELF_UNITS.search(command)
    if m:
        return m.group(0)
    return None



def _sandbox_prefix(root: Path) -> list[str]:
    """Wrap a shell command so it CANNOT see Merge's own source or state.

    2026-09-08. The first version of this fence matched paths in the command
    text, and adversarial testing walked through it five ways out of eighteen:
    `../../../forge/...`, `cd /home/tabulanis && cat forge/...`, a glob
    (`fo*ge`), quoting (`'forge'`), and a split variable (`D=/home/…/for;
    ${D}ge`). Two of those are not even attacks — changing directory and using
    a relative path is the most natural thing in the world. A text filter can
    never win against a shell, because the shell builds the path AFTER the
    filter has looked.

    So the boundary moved into the filesystem. bubblewrap hides her package and
    her state directory behind empty mounts for the duration of the command.
    Her interpreter stays visible (a project may legitimately use it) but her
    code and her config are simply not there. Verified: every one of the five
    bypasses returns "No such file or directory", while the project's files and
    both interpreters work normally.

    Returns [] when no sandbox is needed or possible — she is working ON
    herself, or bwrap is not installed, in which case the text rule below is
    the only guard left and says so.
    """
    try:
        here = root.resolve()
        for sp in _SELF_PATHS:
            if here == sp or sp in here.parents or here in sp.parents:
                return []                       # deliberately working on herself
    except Exception:
        return []
    if not shutil.which("bwrap"):
        return []
    pkg = Path(__file__).resolve().parent        # .../forge/forge
    return ["bwrap", "--dev-bind", "/", "/",
            "--tmpfs", str(pkg),
            "--tmpfs", str(Path.home() / ".forge"),
            "--chdir", str(root), "--"]

def _fence_violation(command: str, root: Path) -> str | None:
    """In kid mode, find the first thing in a command that reaches outside
    the workspace: home shortcuts, parent-hopping, absolute paths that
    aren't system locations. Deterministic and strict — a false refusal
    costs a reworded command; a false allow costs someone's files."""
    rootstr = str(root)
    for tok in _re.findall(r"[^\s;|&<>()'\"=]+", command):
        if tok.startswith("~") or "$HOME" in tok or "${HOME" in tok:
            return tok
        if ".." in tok.split("/"):
            return tok
        if tok.startswith("/"):
            if tok == rootstr or tok.startswith(rootstr + "/"):
                continue
            if not tok.startswith(_FENCE_ALLOWED):
                return tok
    return None


def _lenient_replace(text: str, old: str, new: str) -> str | None:
    """
    Whitespace-forgiving fallback for edit_file.

    Models — small ones constantly — reproduce the lines they want to change
    with the wrong indentation, then miss, re-read, and miss again forever.
    If the old text matches exactly one place in the file when comparing
    line-by-line with whitespace stripped, that's an unambiguous edit: take
    it, and shift the replacement to the file's real indentation.

    Returns the new file text, or None when there's no single clear match
    (zero or several) — ambiguity still refuses, same as the strict path.
    """
    hay = text.splitlines(keepends=True)
    old_lines = old.splitlines()
    while old_lines and not old_lines[0].strip():
        old_lines.pop(0)
    while old_lines and not old_lines[-1].strip():
        old_lines.pop()
    if not old_lines:
        return None
    needle = [l.strip() for l in old_lines]
    n = len(needle)
    matches = [i for i in range(len(hay) - n + 1)
               if [hay[i + j].strip() for j in range(n)] == needle]
    if len(matches) != 1:
        return None
    i = matches[0]

    file_indent = len(hay[i]) - len(hay[i].lstrip())
    given_indent = len(old_lines[0]) - len(old_lines[0].lstrip())
    delta = file_indent - given_indent
    out = []
    for l in new.splitlines():
        if not l.strip():
            out.append("")
        elif delta >= 0:
            out.append(" " * delta + l)
        else:
            cur = len(l) - len(l.lstrip())
            out.append(l[min(-delta, cur):])
    matched = "".join(hay[i:i + n])
    trail = "\n" if matched.endswith("\n") else ""
    return "".join(hay[:i]) + "\n".join(out) + trail + "".join(hay[i + n:])


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict          # JSON Schema
    run: Callable[..., str]
    needs_permission: bool = False
    # A one-line human summary shown in the permission prompt, so the user
    # sees "write to config.py" rather than a wall of JSON.
    summarize: Callable[[dict], str] | None = None
    # Ask even in auto mode. For actions whose effect lands somewhere the
    # user might not be — sound comes out of the server's speakers, and the
    # user may be on a tablet in another room.
    always_ask: bool = False


class Workspace:
    """Everything the agent is allowed to touch, and nothing else."""

    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        # Paths agents may never WRITE, one glob per line in .forge-protect
        # at the workspace root (# for comments). Mechanical on purpose:
        # 2026-08-11 proved a written rule loses to a direct "fix it" from
        # the user — the model edited an author's read-only manuscript
        # minutes after reading a notebook rule saying never to. Reading
        # stays allowed; only writes are refused. (Known hole: run_command
        # can still shell its way in — the file tools are what models
        # actually use, and a fence there covers the real behavior.)
        self.protected: list[str] = []
        pf = self.root / ".forge-protect"
        if pf.is_file():
            try:
                self.protected = [ln.strip() for ln in
                                  pf.read_text(encoding="utf-8").splitlines()
                                  if ln.strip() and not ln.strip().startswith("#")]
            except OSError:
                pass
        # Files the model has actually seen this session. edit_file refuses
        # to touch a file that isn't in here — "read before you write" as a
        # hard rule instead of a polite request in the prompt.
        self.reads: set[Path] = set()
        # mtime at the moment each file in `reads` was last seen. The author
        # editing a world file by hand mid-session is a feature here, not an
        # edge case — this is how the agent notices its cached read is stale
        # (see Agent._stale_files, which compares this against disk).
        self.read_mtimes: dict[Path, float] = {}
        # Consecutive edit_file misses per file. Small models get stuck
        # re-guessing the exact text forever; after a couple of misses the
        # error starts telling them to rewrite the file instead.
        self.edit_misses: dict[Path, int] = {}

    def resolve(self, path: str) -> Path:
        """Resolve a user/model-supplied path, refusing anything outside root."""
        # Expand ~ FIRST. Without this, "~/x" is not absolute, so it gets
        # joined onto the workspace root and silently creates a directory
        # literally named "~" -- writes succeed, later reads look in the real
        # home and find nothing, and the agent spins forever. Expanding here
        # means ~ means what it says, and the fence below refuses it loudly
        # if it lands outside the workspace.
        p = Path(path).expanduser()
        full = (self.root / p).resolve() if not p.is_absolute() else p.resolve()
        if full != self.root and self.root not in full.parents:
            raise PermissionError(
                f"Path is outside the workspace: {full}\n"
                f"The agent may only touch files under {self.root}"
            )
        return full

    def rel(self, p: Path) -> str:
        try:
            return str(p.relative_to(self.root))
        except ValueError:
            return str(p)

    def protection(self, f: Path) -> str | None:
        """The glob that write-protects f, or None. fnmatch's * crosses
        slashes, so 'source-material/*' covers nested files too."""
        import fnmatch
        rel = self.rel(f)
        for g in self.protected:
            if fnmatch.fnmatch(rel, g):
                return g
        return None

    def mark_read(self, f: Path) -> None:
        """Record that the model has seen f's CURRENT content — via read,
        write, or edit. Stamps the mtime so a later external edit (the
        author hand-writing into a world file) is detectable as staleness."""
        self.reads.add(f)
        try:
            self.read_mtimes[f] = f.stat().st_mtime
        except OSError:
            pass


def build_media_tools(ws: Workspace, mc) -> list[Tool]:
    """
    Eyes and ears, offered only when they actually work.

    A tool the model can see but that always fails is worse than no tool —
    it burns turns and teaches the model bad habits. So each of these is
    attached only if the underlying capability reports ready.
    """
    from . import media

    caps = media.capabilities(mc)
    tools: list[Tool] = []

    if caps["vision"]["ok"]:
        def look_at(image: str, question: str = "Describe this image in detail.") -> str:
            path = image
            try:
                path = str(ws.resolve(image))
            except PermissionError:
                # An absolute path outside the workspace is fine for *reading*
                # an image the user pointed at (a screenshot in /tmp, say) —
                # this tool never writes, so the sandbox isn't at risk.
                pass
            return media.see(path, question, mc)

        def watch_clip(video: str, question: str = "Describe what happens in this clip.",
                       max_seconds: float = 20.0) -> str:
            path = video
            try:
                path = str(ws.resolve(video))
            except PermissionError:
                pass          # reading a clip the user pointed at is fine
            return media.watch(path, question, mc, max_seconds=max_seconds)

        tools.append(Tool(
            name="look_at_video",
            description=(
                "WATCH a video clip and answer a question about it — motion, not a "
                "single frame. This is how you check your own renders: a still "
                "cannot show drift, flicker, a subject leaving frame, warping "
                "background, or whether the movement is right at all. Use it on "
                "every clip you make before you call it good. The clip is thinned "
                "(smaller, a few frames a second) before you see it, so a long "
                "render is fine — raise max_seconds if you need to see further in."),
            parameters={
                "type": "object",
                "properties": {
                    "video": {"type": "string", "description": "Path to the video file"},
                    "question": {"type": "string",
                                 "description": "What you want to know about it"},
                    "max_seconds": {"type": "number",
                                    "description": "How much of the clip to watch (default 20)"},
                },
                "required": ["video"],
            },
            run=watch_clip,
        ))

        tools.append(Tool(
            name="look_at_image",
            description="Look at an image file and answer a question about it. "
                        "Use for screenshots, mockups, diagrams, photos of "
                        "whiteboards, or anything you need to SEE rather than read.",
            parameters={
                "type": "object",
                "properties": {
                    "image": {"type": "string", "description": "Path to the image"},
                    "question": {"type": "string",
                                 "description": "What you want to know about it"},
                },
                "required": ["image"],
            },
            run=look_at,
        ))

    if caps["screenshot"]["ok"]:
        def grab(region: str = "") -> str:
            path = media.screenshot(region=region or None)
            if path.startswith("Error"):
                return path
            if caps["vision"]["ok"]:
                return f"Screenshot saved to {path} — use look_at_image to see it."
            return f"Screenshot saved to {path} (no vision model running to read it)."

        tools.append(Tool(
            name="take_screenshot",
            description="Capture the current screen to a PNG file. Pair with "
                        "look_at_image to actually see what's on screen.",
            parameters={
                "type": "object",
                "properties": {
                    "region": {"type": "string",
                               "description": "Optional 'x,y,w,h' to grab part of the screen"},
                },
            },
            run=grab,
            needs_permission=True,
            summarize=lambda a: "take a screenshot of your screen",
        ))

    if caps["speech_in"]["ok"]:
        tools.append(Tool(
            name="transcribe_audio",
            description="Turn a recording of speech into text. Use when the user "
                        "points at a voice memo or any audio file.",
            parameters={
                "type": "object",
                "properties": {"audio": {"type": "string", "description": "Path to the audio file"}},
                "required": ["audio"],
            },
            run=lambda audio: media.listen(audio, mc),
        ))

    if caps["speech_out"]["ok"]:
        tools.append(Tool(
            name="say_aloud",
            description="Speak a short message out loud — through the speakers "
                        "of the machine Forge runs on, which may not be where "
                        "the user is sitting. Only use it when the user "
                        "explicitly asked to be told out loud.",
            parameters={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
            run=lambda text: media.speak(text, mc),
            needs_permission=True,
            always_ask=True,
            summarize=lambda a: f"say out loud: {str(a.get('text',''))[:60]}",
        ))

    return tools


# Extensions we can parse-check after a write, so broken code can't be saved
# silently. Maps to the languages syntax_check knows.
_CHECK_EXT = {
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".py": "python", ".json": "json", ".sh": "bash", ".bash": "bash",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp",
    ".pl": "perl", ".yaml": "yaml", ".yml": "yaml",
}


_JSTOOLS = Path.home() / "forge" / "jstools"
_ESLINT_BIN = _JSTOOLS / "node_modules" / ".bin" / "eslint"
_ESLINT_CFG = _JSTOOLS / "eslint.config.mjs"


def _eslint(f: Path) -> str:
    """Lint a JS file for real bugs beyond syntax (==, undefined names, const
    reassignment, ...). Advisory — returns a compact findings suffix or ''.
    Must run from the file's own dir (eslint v10 anchors its base path there)."""
    if not _ESLINT_BIN.exists() or f.suffix.lower() not in (".js", ".mjs", ".cjs"):
        return ""
    try:
        r = subprocess.run(
            [str(_ESLINT_BIN), "--config", str(_ESLINT_CFG), "--format", "json", str(f)],
            capture_output=True, text=True, timeout=30, cwd=str(f.parent))
        data = json.loads(r.stdout or "[]")
    except Exception:
        return ""
    msgs = [f"line {m.get('line')}: {m.get('message')} [{m.get('ruleId')}]"
            for entry in data for m in entry.get("messages", []) if m.get("ruleId")]
    if not msgs:
        return ""
    shown = "; ".join(msgs[:4])
    more = f" (+{len(msgs) - 4} more)" if len(msgs) > 4 else ""
    return (f"\n· lint flagged {len(msgs)} thing(s) — worth a look: {shown}{more}")


def _autocheck_html(f: Path) -> str:
    """HTML files carry inline <script> that the plain extension check misses —
    exactly where a browser-game bug like an undefined function hides. Pull the
    inline JS out, parse-check and lint it, so 'checkCollisions is not defined'
    shows up at SAVE time instead of only in the browser console."""
    try:
        html = f.read_text(encoding="utf-8")
    except Exception:
        return ""
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html,
                         re.S | re.I)
    js = "\n;\n".join(scripts).strip()
    if not js:
        return "  ✓ saved (no inline script to check)"
    # write the extracted JS to a sibling temp file so eslint/node see real paths
    tmp = f.parent / f".{f.stem}.inline.js"
    try:
        tmp.write_text(js, encoding="utf-8")
        parse = syntax_check("javascript", js)
        if not parse.startswith("SYNTAX OK"):
            first = " ".join(parse.split("\n")[:3])[:220]
            return (f"\n⚠ HEADS UP — the inline <script> DOES NOT PARSE: {first}\n"
                    f"Fix it before reporting done.")
        lint = _eslint(tmp)
        return "  ✓ inline script parses clean" + lint
    finally:
        tmp.unlink(missing_ok=True)


def _autocheck(f: Path) -> str:
    """After a write/edit, verify the file still parses (and for JS, lint it).
    Returns a short status suffix appended to the tool result — '' for files we
    can't check. The dummy-proofing: 'Created app.js' now also says whether
    app.js is valid, so she can't leave broken code on disk unaware."""
    if f.suffix.lower() in (".html", ".htm"):
        return _autocheck_html(f)
    lang = _CHECK_EXT.get(f.suffix.lower())
    if not lang:
        return ""
    try:
        result = syntax_check(lang, f.read_text(encoding="utf-8"))
    except Exception:
        return ""
    if result.startswith("SYNTAX OK"):
        suffix = "  ✓ parses clean"
        if lang == "javascript":
            suffix += _eslint(f)      # add bug-lint on top of the parse check
        return suffix
    first = " ".join(result.split("\n")[:3])[:220]
    return (f"\n⚠ HEADS UP — this file DOES NOT PARSE: {first}\n"
            f"Fix it now before moving on; don't report it as done while broken.")


_PRETTIER_BIN = _JSTOOLS / "node_modules" / ".bin" / "prettier"
_PRETTIER_EXT = {".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".json",
                 ".css", ".scss", ".html", ".md", ".yaml", ".yml"}


def _format_code(ws, path: str) -> str:
    f = ws.resolve(path)
    if not f.exists():
        return f"Error: no such file: {ws.rel(f)}"
    if f.suffix.lower() not in _PRETTIER_EXT:
        return f"Error: prettier doesn't format {f.suffix or 'this'} files."
    if not _PRETTIER_BIN.exists():
        return "Error: prettier isn't installed (expected in ~/forge/jstools)."
    try:
        r = subprocess.run([str(_PRETTIER_BIN), "--write", str(f)],
                           capture_output=True, text=True, timeout=30,
                           cwd=str(f.parent))
    except Exception as e:
        return f"Error running prettier: {type(e).__name__}: {e}"
    if r.returncode != 0:
        return f"Error formatting: {((r.stderr or r.stdout) or '')[-300:]}"
    ws.mark_read(f)      # content changed — treat as freshly known so edits re-match
    return f"Formatted {ws.rel(f)} with prettier."


_PHYS_RELATIVITY = ("time_dilation", "twin_trip", "doppler", "photon_clock")
_PHYS_QUANTUM = ("photon", "double_slit", "uncertainty")


def _physics_sim(scenario: str, params: dict | None = None) -> str:
    """One on-demand dispatcher for the physics sims — keeps a single lean tool
    in the schema instead of two fat ones, while covering every scenario."""
    p = params or {}
    if scenario in _PHYS_RELATIVITY:
        keys = ("v_c", "duration_years", "distance_ly")
        return relativity_sim(scenario, **{k: p[k] for k in keys if k in p})
    if scenario in _PHYS_QUANTUM:
        keys = ("wavelength_nm", "slit_separation_um", "screen_distance_m",
                "photons", "delta_x_nm", "seed")
        return quantum_sim(scenario, **{k: p[k] for k in keys if k in p})
    return ("Error: unknown scenario. Relativity: time_dilation, twin_trip, "
            "doppler, photon_clock. Quantum: photon, double_slit, uncertainty.")



_LORA_FAMILY_OF_PRESET = {"reference": "klein", "real": "qwen", "edit": "qwen", "masterpiece": "qwen", "technicolor": "qwen",
                          "sketch": "zimage", "painting": "zimage", "chroma": "chroma"}


def _detail_ctx(detail: str):
    """draft = the distill LoRA's 4 steps (fast, for judging motion); fine = 8 steps (more detail and
    steadier motion, roughly twice the time). The climb adds no detail the draft never had."""
    from . import videogen
    return videogen.using_steps(8 if str(detail or "").lower() in ("fine", "best", "high") else None)


def _lora_ctx(specs, family: str):
    """The render-time LoRA context for a tool call: resolves ['name:0.7', ...] against the manifest."""
    from . import loras, imagegen
    return imagegen.using_loras(loras.resolve(specs, family) if specs else [])


def _lora_search(query: str, family: str = "wan14b", nsfw=None, limit: int = 10) -> str:
    from . import loras
    try:
        hits = loras.search(query, family=family or "wan14b", nsfw=(None if nsfw in (None, "", "any") else bool(nsfw)), limit=int(limit or 10))
    except Exception as e:
        return f"Error searching Civitai: {str(e)[:300]}"
    if not hits:
        return f"Nothing on Civitai for {query!r} in family {family}." + ("" if loras._token() else " (No Civitai key set: adult models are hidden — media.civitai_token in config.yaml.)")
    lines = []
    for h in hits:
        lic = h["license"]; com = ", ".join(lic.get("commercial") or []) or "no"
        lines.append(f"- {h['name']} (version_id {h['version_id']}, {h['family']}, {h['size_mb']} MB, {h['downloads']} downloads"
                     f"{', ADULT' if h['nsfw'] else ''}) commercial: {com}; credit {'required' if lic['credit_required'] else 'not required'}"
                     + (f"; triggers: {', '.join(h['triggers'][:3])}" if h["triggers"] else "") + (f"\n    {h['about']}" if h["about"] else ""))
    return "Civitai LoRAs (install with lora_install version_id):\n" + "\n".join(lines)


def _lora_install(version_id, family: str = "", name: str = "", strength=None, progress=None) -> str:
    from . import loras
    try:
        e = loras.install(int(version_id), family=family or None, name=name or None, strength=strength, progress=progress)
    except Exception as ex:
        return f"Error installing LoRA: {str(ex)[:400]}"
    return ("Installed and recorded: " + loras.describe(e) + f" ({e.get('size_mb', '?')} MB, {e.get('seconds', '?')} s). "
            f"Use it with loras=[\"{e['name']}\"] or loras=[\"{e['name']}:0.6\"] on the matching tool.")


def _lora_list(family: str = "") -> str:
    from . import loras
    items = loras.installed(family or None)
    if not items:
        return "No LoRAs installed" + (f" for {family}" if family else "") + ". lora_search finds them."
    fams = ", ".join(f"{k}: {v['use']}" for k, v in loras.FAMILIES.items())
    return "Installed LoRAs (name [family] file — strength; license):\n" + "\n".join("- " + loras.describe(e) for e in items) + f"\nFamilies — {fams}"


def _lora_remove(name: str) -> str:
    from . import loras
    return loras.remove(name)

def _generate_image(ws_root: str, prompt: str, filename: str = "",
                    preset: str = "", references: list | None = None,
                    seed=None, steps=None, media=None,
                    control_image: str = "", control_type: str = "pose", control_strength: float = 0.8,
                    width=None, height=None, aspect: str = "", size=None, loras=None) -> str:
    """Make an image on the GPU through ComfyUI (forge.imagegen). The picture
    lands in the workspace; references (paths in the workspace) are what
    "make it look like this" means."""
    from . import imagegen
    root = Path(ws_root)
    if filename:
        name = filename if filename.lower().endswith((".png", ".jpg", ".jpeg")) \
            else filename + ".png"
    else:
        slug = re.sub(r"[^a-z0-9]+", "-", prompt.lower()).strip("-")[:40] or "image"
        name = f"generated/{slug}.png"
    out = (root / name).resolve()
    if root != out and root not in out.parents:
        return f"Error: image path is outside the workspace: {out}"
    refs = []
    for r in (references or []):
        rp = (root / str(r)).resolve() if not str(r).startswith("/") else Path(r)
        if root != rp and root not in rp.parents:
            return f"Error: reference image is outside the workspace: {rp}"
        refs.append(str(rp))
    if media is None:
        try:
            from .config import load_config
            from .media import load_media_config
            media = load_media_config(load_config())
        except Exception:
            media = None
    base = getattr(media, "imagegen_url", "") or imagegen.DEFAULT_URL
    preset = (preset or getattr(media, "imagegen_preset", "") or "sketch").lower()
    if refs and preset == "sketch":
        preset = "reference"          # sketch can't take references; upgrade quietly
    ok, why = imagegen.available(base)
    if not ok:
        return f"Error: {why}"
    try:
        t0 = time.time()
        cimg = None
        if control_image:
            cp = (Path(ws_root) / control_image).resolve() if not str(control_image).startswith("/") else Path(control_image)
            if Path(ws_root).resolve() != cp and Path(ws_root).resolve() not in cp.parents:
                return f"Error: control image is outside the workspace: {cp}"
            if not cp.is_file():
                return f"Error: control image not found: {cp}"
            cimg = str(cp)
        # Shape: as asked; else a picture made FROM references keeps the first reference's shape.
        w, h = imagegen.fit_size(width, height, aspect, size, like=(refs[0] if refs else None))
        fam = _LORA_FAMILY_OF_PRESET.get(preset or "")
        if loras and not fam:
            return f"Error: preset {preset or 'sketch'} takes no LoRAs — use reference (klein), real/edit/masterpiece/technicolor (qwen), sketch/painting (zimage) or chroma"
        with _lora_ctx(loras, fam or "klein"):
            path = imagegen.render(prompt, str(out), preset=preset, references=refs,
                                   seed=seed, steps=steps, base=base, width=w, height=h,
                                   control_image=cimg, control_type=control_type or "pose",
                                   control_strength=float(control_strength or 0.8))
    except Exception as e:
        return f"Error generating image ({preset}): {str(e)[:500]}"
    return (f"Image saved to {path} ({preset}, {time.time() - t0:.0f}s). "
            f"Use look_at_image on that path to see what you made.")


def _restyle_video(ws_root: str, video: str, prompt: str = "", reference_image: str = "", control: str = "depth",
                   strength: float = 1.0, start: float = 0.0, seconds=None, filename: str = "", seed=None, stock: str = "") -> str:
    """Repaint a workspace video to a prompt while keeping its motion and structure (forge.videogen.restyle)."""
    from . import videogen
    root = Path(ws_root).resolve()
    def inside(pth: str) -> Path | None:
        q = (root / pth).resolve() if not str(pth).startswith("/") else Path(pth).resolve()
        return q if (q == root or root in q.parents) else None
    src = inside(video)
    if not src or not src.is_file():
        return f"Error: video not found in the workspace: {video}"
    ref = None
    if reference_image:
        ref = inside(reference_image)
        if not ref or not ref.is_file():
            return f"Error: reference image not found in the workspace: {reference_image}"
    if filename:
        name = filename if filename.lower().endswith(".mp4") else filename + ".mp4"
    else:
        slug = re.sub(r"[^a-z0-9]+", "-", (prompt or stock or "").lower()).strip("-")[:40] or "restyled"
        name = f"generated/{src.stem}-{slug}.mp4"
    out = (root / name).resolve()
    if root != out and root not in out.parents:
        return f"Error: output path is outside the workspace: {out}"
    try:
        from .config import load_config
        from .media import load_media_config
        base = getattr(load_media_config(load_config()), "videogen_url", "") or videogen.DEFAULT_URL
    except Exception:
        base = videogen.DEFAULT_URL
    ok, why = videogen.available(base)
    if not ok:
        return f"Error: {why}"
    try:
        t0 = time.time()
        path = videogen.restyle(str(src), prompt or "", str(out), reference_image=(str(ref) if ref else None), control=control or "depth",
                                strength=float(strength or 1.0), start=float(start or 0), seconds=(float(seconds) if seconds else None), seed=seed, base=base,
                                stock=(stock or ""))
    except Exception as e:
        return f"Error restyling video: {str(e)[:500]}"
    return (f"Restyled video saved to {path} (took {time.time() - t0:.0f}s). "
            f"You can't watch it yourself yet — tell the user where it is.")


def _extract_pose(ws_root: str, image: str, filename: str = "", media=None) -> str:
    """Pose skeleton of a workspace picture (forge.imagegen.pose_map) — for `edit` as a pose reference."""
    from . import imagegen
    root = Path(ws_root).resolve()
    src = (root / image).resolve() if not str(image).startswith("/") else Path(image).resolve()
    if (src != root and root not in src.parents) or not src.is_file():
        return f"Error: image not found in the workspace: {image}"
    name = filename if filename else f"generated/{src.stem}-pose.png"
    name = name if name.lower().endswith(".png") else name + ".png"
    out = (root / name).resolve()
    if root != out and root not in out.parents:
        return f"Error: output path is outside the workspace: {out}"
    try:
        from .config import load_config
        from .media import load_media_config
        base = getattr(load_media_config(load_config()), "imagegen_url", "") or imagegen.DEFAULT_URL
    except Exception:
        base = imagegen.DEFAULT_URL
    try:
        path = imagegen.pose_map(str(src), str(out), base=base)
    except Exception as e:
        return f"Error extracting pose: {str(e)[:400]}"
    return f"Pose skeleton saved to {path}. Use it as a reference for generate_image preset 'edit' (\"in the pose of image 1\")."


def _ws_path(ws_root: str, rel: str) -> Path | None:
    root = Path(ws_root).resolve()
    q = (root / rel).resolve() if not str(rel).startswith("/") else Path(rel).resolve()
    return q if (q == root or root in q.parents) else None


def _storyboard(ws_root: str, hero: str, shots: list, name: str = "", seed=None, media=None,
                aspect: str = "", size=None, loras=None) -> str:
    """Keyframes from a hero picture, one per shot (forge.storyvideo.storyboard)."""
    from . import storyvideo, imagegen
    h = _ws_path(ws_root, hero)
    if not h or not h.is_file():
        return f"Error: hero picture not found in the workspace: {hero}"
    if not shots or not isinstance(shots, list):
        return "Error: give `shots` as a list of 2-8 camera/shot descriptions"
    out_dir = _ws_path(ws_root, f"generated/{name or 'storyboard'}")
    try:
        from .config import load_config
        from .media import load_media_config
        base = getattr(load_media_config(load_config()), "imagegen_url", "") or imagegen.DEFAULT_URL
    except Exception:
        base = imagegen.DEFAULT_URL
    try:
        t0 = time.time()
        bw, bh = imagegen.fit_size(None, None, aspect, size or 768, like=str(h), default=(768, 432))   # the hero's shape, small
        with _lora_ctx(loras, "klein"):
            frames = storyvideo.storyboard(str(h), [str(x) for x in shots][:8], str(out_dir), base=base, seed=seed, width=bw, height=bh)
    except Exception as e:
        return f"Error making the storyboard: {str(e)[:400]}"
    return (f"Storyboard: {len(frames)} keyframes in {out_dir} ({time.time() - t0:.0f}s):\n" + "\n".join(frames) +
            "\nShow them to the user and get approval before story_video.")


def _story_video(ws_root: str, keyframes: list, hero: str, prompt: str, filename: str = "", camera: list | None = None,
                 upscale: bool = False, seed=None, media=None, loras=None, detail: str = "draft") -> str:
    """Tiny draft from approved keyframes (+ optional guided upscale) — forge.storyvideo."""
    from . import storyvideo, videogen
    h = _ws_path(ws_root, hero)
    if not h or not h.is_file():
        return f"Error: hero picture not found in the workspace: {hero}"
    keys = []
    for k in keyframes or []:
        q = _ws_path(ws_root, str(k))
        if not q or not q.is_file():
            return f"Error: keyframe not found in the workspace: {k}"
        keys.append(str(q))
    if len(keys) < 2:
        return "Error: story_video needs at least 2 keyframes"
    name = filename if filename else f"generated/{Path(keys[0]).parent.name}-draft.mp4"
    name = name if name.lower().endswith(".mp4") else name + ".mp4"
    out = _ws_path(ws_root, name)
    if not out:
        return f"Error: output path is outside the workspace: {name}"
    try:
        from .config import load_config
        from .media import load_media_config
        base = getattr(load_media_config(load_config()), "videogen_url", "") or videogen.DEFAULT_URL
    except Exception:
        base = videogen.DEFAULT_URL
    try:
        t0 = time.time()
        from . import imagegen
        dw, dh = imagegen.fit_size(None, None, None, 512, like=keys[0], default=(512, 288))   # the keyframes' shape, tiny
        with _lora_ctx(loras, "wan14b"), _detail_ctx(detail):
            draft = storyvideo.fill(keys, prompt, str(h), str(out), base=base, seed=seed, width=dw, height=dh,
                                    camera=[str(c) for c in camera] if camera else None)
        msg = f"Draft saved to {draft} ({time.time() - t0:.0f}s; small {dw}x{dh}, {len(keys) - 1} segments pinned to your keyframes, hero as the identity anchor)."
        if upscale:
            # small to big in one climb: SeedVR2 video super-resolution straight to the full frame (keeps the
            # face and the motion, adds real detail), then frame doubling. ~1 min per second of draft.
            fin = str(out.with_name(out.stem + "-finished.mp4"))
            videogen.finish_video(draft, prompt, fin, seed=seed, base=base, interpolate=2)
            msg += f" Climbed to full frame: {fin} (SeedVR2 super-resolution + frame doubling; {time.time() - t0:.0f}s total)."
    except Exception as e:
        return f"Error making the story video: {str(e)[:500]}"
    return msg + " Tell the user where it is; it's a draft to judge motion and continuity."


def _generate_video(ws_root: str, prompt: str, image: str = "", seconds=5,
                    filename: str = "", seed=None, quality: str = "fast",
                    width=None, height=None, aspect: str = "", lock: str = "scene", loras=None,
                    detail: str = "draft") -> str:
    """A clip via the render box's ComfyUI (forge.videogen). Same workspace
    rules as images: everything in, everything out, stays inside the workspace."""
    from . import videogen
    root = Path(ws_root)
    if filename:
        name = filename if filename.lower().endswith(".mp4") else filename + ".mp4"
    else:
        slug = re.sub(r"[^a-z0-9]+", "-", prompt.lower()).strip("-")[:40] or "clip"
        name = f"generated/{slug}.mp4"
    out = (root / name).resolve()
    if root != out and root not in out.parents:
        return f"Error: video path is outside the workspace: {out}"
    img = None
    if image:
        ip = (root / image).resolve() if not str(image).startswith("/") else Path(image)
        if root != ip and root not in ip.parents:
            return f"Error: start image is outside the workspace: {ip}"
        if not ip.is_file():
            return f"Error: start image not found: {ip}"
        img = str(ip)
    try:
        from .config import load_config
        from .media import load_media_config
        base = getattr(load_media_config(load_config()), "videogen_url", "") or videogen.DEFAULT_URL
    except Exception:
        base = videogen.DEFAULT_URL
    ok, why = videogen.available(base)
    if not ok:
        return f"Error: {why}"
    secs = max(2.0, min(float(seconds or 5), 60.0))
    try:
        t0 = time.time()
        ctx = _lora_ctx(loras, "wan14b")
    except Exception as e:
        return f"Error: {e}"
    try:
      with ctx, _detail_ctx(detail):
        if secs > 8 or loras:
            # LoRAs live on the 14B draft model, so a short clip WITH LoRAs takes the draft path too
            # long form = a small DRAFT in chained chunks (continuity from frame to frame). Cheap to
            # judge motion and story; finish_video refines and smooths the one the user approves.
            from . import imagegen
            w, h = imagegen.fit_size(width, height, aspect, None, like=img, default=(videogen.LONG2["width"], videogen.LONG2["height"]))
            lk = str(lock or "scene").lower(); lk = None if lk in ("none", "off", "free") else ("frame" if lk == "frame" else "scene")
            path = videogen.long_video2(prompt, str(out), seconds=secs, reference_image=img, seed=seed, base=base, width=w, height=h, lock=lk)
            return (f"Draft saved to {path} ({secs:.0f}s, small {w}x{h} preview at "
                    f"{videogen.LONG2['fps']} fps, motion carried across passes; took {time.time() - t0:.0f}s). "
                    f"Tell the user where it is and that it's a draft for judging motion — finish_video makes it sharp and smooth.")
        preset = "quality" if str(quality).lower() in ("best", "quality", "high") else "fast"
        from . import imagegen
        w, h = imagegen.fit_size(width, height, aspect, None, like=img, default=(1280, 704))   # a still to animate sets the shape
        path = videogen.render(prompt, str(out), image=img, seconds=secs, seed=seed, base=base, preset=preset, width=w, height=h)
    except Exception as e:
        return f"Error generating video: {str(e)[:500]}"
    return (f"Video saved to {path} ({secs:.0f}s clip, took {time.time() - t0:.0f}s). "
            f"You can't watch it yourself yet — tell the user where it is.")


def _finish_video(ws_root: str, video: str, prompt: str, filename: str = "", seed=None, media=None) -> str:
    """Refine + smooth an approved small draft (forge.videogen.finish_video)."""
    from . import videogen
    root = Path(ws_root).resolve()
    src = (root / video).resolve() if not str(video).startswith("/") else Path(video).resolve()
    if (src != root and root not in src.parents) or not src.is_file():
        return f"Error: video not found in the workspace: {video}"
    name = filename if filename else f"generated/{src.stem}-finished.mp4"
    name = name if name.lower().endswith(".mp4") else name + ".mp4"
    out = (root / name).resolve()
    if root != out and root not in out.parents:
        return f"Error: output path is outside the workspace: {out}"
    try:
        from .config import load_config
        from .media import load_media_config
        base = getattr(load_media_config(load_config()), "videogen_url", "") or videogen.DEFAULT_URL
    except Exception:
        base = videogen.DEFAULT_URL
    try:
        t0 = time.time()
        path = videogen.finish_video(str(src), prompt, str(out), seed=seed, base=base)
    except Exception as e:
        return f"Error finishing video: {str(e)[:500]}"
    return f"Finished video saved to {path} (2x sharper, realism pass, frame-doubled; took {time.time() - t0:.0f}s). Tell the user where it is."


_INDEX_REGISTRY: dict = {}


def _file_outline(lines: list[str]) -> str:
    """A structural map of a file — its defs/classes/headers with line numbers —
    so a big file can be navigated without dumping it. Falls back to a short
    peek when there's no obvious structure (data files)."""
    import re
    struct = re.compile(
        r"^\s*(def |class |async def |function\b|func |export |public |private |"
        r"#{1,6}\s|[A-Za-z0-9_-]+:\s*$)")
    out = []
    for i, l in enumerate(lines, 1):
        if struct.match(l):
            out.append(f"  {i:5d}: {l.strip()[:90]}")
            if len(out) >= 70:
                out.append("  … (map truncated — use contains= to find the rest)")
                break
    if not out:                                  # no structure: a short peek
        out = [f"  {i:5d}: {l.strip()[:90]}" for i, l in enumerate(lines[:30], 1)]
        out.append("  … (no headings found — use contains= to grep this file)")
    return "\n".join(out)


def _looks_like_finding(note: str) -> bool:
    """A note that reads like a task FACT (about the subject being investigated)
    rather than a how-we-work lesson. Conservative: needs a digit AND a
    measurement/state cue, so procedural lessons ('run tests with -j4') pass
    through while investigation facts ('the parser allows 4') get redirected."""
    if not any(c.isdigit() for c in note):
        return False
    low = note.lower()
    cues = ("allow", "writes", " write", "reads", "returns", "passed", "failed",
            "worked", "works", "broke", "broken", "digit", "version", "on day",
            "day ", " aug", " jan", " feb", " mar", " apr", " jun", " jul",
            " sep", " oct", " nov", " dec", "line ", "bytes", "equals", "==")
    return any(c in low for c in cues)


def _case_op(ws, op: str, *args, _provider=None) -> str:
    """Apply one case-file operation and save. Rules (receipts, UNKNOWN needs a
    next check, cleared needs a receipt) are enforced in forge/case.py."""
    from . import case as C
    c = C.load(ws.root)
    try:
        msg = getattr(C, op)(c, *args)
    except ValueError as e:
        return f"Refused: {e}"
    if op == "review_commit":
        aq = C.auto_question(c, args[0])   # the contract trigger: the harness asks what the repo cannot vouch for
        if aq:
            msg += " | EXTERNAL QUESTION OPENED (the repo cannot vouch for this value): " + aq + " Use check_contract, then answer_question with the source."
    if op == "set_window":
        n = C.triage(ws.root, c)   # the HARNESS fills the queue, not her
        if n:
            scouted = C.scout_review(ws.root, c, _provider)   # sealed scouts pre-review the top set
            filed = sum(1 for x in c["queue"] if x.get("status") == "NO" and x.get("receipt_verified"))
            left = sum(1 for x in c["queue"] if x.get("priority", True) and x["status"] == "unreviewed")
            msg += (f" — {n} commit(s) queued; scouts pre-reviewed {scouted}, filed {filed} clear NO(s); "
                    f"{left} of the top set are yours to judge. Call next_commit for the first diff.")
    C.save(ws.root, c)
    bl = C.blockers(c)
    return msg + ("" if not bl else "  | still blocking a diagnosis: " + "; ".join(bl[:2]))


def _contract_pass2(key: str) -> str:
    """Pass-2 query for a platform-defined key: what limits does the platform enforce
    on its value. Plain keywords, no quotes, no OR."""
    k = (key or "").strip()
    if any(w in k.lower() for w in ("version", "build")):
        return f"{k} format digits per component limit"
    if any(w in k.lower() for w in ("identifier", "name", "class")):
        return f"{k} allowed characters format rules rejected invalid"
    return f"{k} allowed values format rules limit rejected"


def _check_contract(question: str) -> str:
    """Question-directed lookup. Two passes on purpose (2026-09-29): the vendor's
    reference page for a key often omits the LIMITS, which live in error messages,
    open-source loaders and developer forums — so pass 2 asks what makes the value
    ILLEGAL. Says so when a fetched page has no text (script-rendered docs)."""
    from . import case as C
    q = (question or "").strip()
    eco = next((e for e, keys in C.PLATFORM_KEYS.items() if any(k in q for k in keys)), "")
    key = next((k for k in C._PLATFORM_LOOKUP if k in q), "")
    site = {"apple": "site:developer.apple.com", "android": "site:developer.android.com",
            "python": "site:packaging.python.org"}.get(eco, "")
    out = []
    if site:
        out.append("Pass 1 — the platform's own documentation (" + site + "):\n" + web_search((q + " " + site).strip(), 4))
    # Plain keywords only: the search backend returns NOTHING for quoted/OR queries
    # (measured 2026-09-29). The template asks about LIMITS, which reference pages omit.
    err_q = _contract_pass2(key or q)
    out.append("Pass 2 — what makes the value ILLEGAL (error strings, open-source loaders, forums):\n" + web_search(err_q, 5))
    out.append("Then fetch_url the best page and answer_question(question, answer, source, quote=<the rule, verbatim>). "
               "If a fetched page comes back with no text, it is script-rendered — use another result. "
               "If no page states a rule, answer_question(..., source=unanswerable) with what you tried.")
    return "\n\n".join(out)


def _case_next(ws) -> str:
    from . import case as C
    c = C.load(ws.root)
    return C.next_commit(ws.root, c)


def _case_show(ws) -> str:
    from . import case as C
    c = C.load(ws.root)
    return C.render(c)


def build_tools(ws: Workspace, fenced: bool = False, session_id: str = "", provider=None, summarizer=None) -> list[Tool]:
    """Construct the toolset bound to one workspace.

    fenced=True (kid mode) additionally confines run_command to the
    workspace: the file tools were always fenced, but shell commands could
    reach anything. With the fence, a borrowed tablet can only make a mess
    inside the folder it was given."""

    def guard(fn):
        """Turn a workspace violation into readable text for the model.

        The sandbox itself raises — that's correct, it must be impossible to
        ignore. But a raise would abort the whole run, and the model would
        never learn why. Wrapping it here means the model reads 'that's
        outside the workspace' as a tool result and can adjust."""
        from functools import wraps

        @wraps(fn)
        def inner(*a, **kw):
            try:
                return fn(*a, **kw)
            except PermissionError as e:
                return f"Error: {e}"
        return inner

    _bigfile_reads = {}    # path -> times read whole/paged this session
    _bigfile_digest = {}   # path -> cached scout digest (auto-scout)

    def read_file(path: str, offset: int = 0, limit: int = 2000, contains: str = "",
                  whole: bool = False) -> str:
        f = ws.resolve(path)
        if not f.exists():
            return f"Error: no such file: {ws.rel(f)}"
        if f.is_dir():
            return f"Error: that's a directory, not a file: {ws.rel(f)}"
        if f.stat().st_size > MAX_READ_BYTES:
            return (f"Error: file is too large to read whole "
                    f"({f.stat().st_size} bytes). Use offset/limit to page through it.")
        try:
            lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception as e:
            return f"Error reading {ws.rel(f)}: {e}"
        ws.mark_read(f)
        # Harness-carries-the-model: reading a big file whole is the drowning pattern.
        # 1st whole read -> a MAP (functions/headers) + the three ways in.
        # Keep paging the SAME big file -> the harness auto-scouts it and hands back a
        # digest, so even a model that never elects a scout stops drowning.
        # contains= / small files bypass entirely (a deliberate read is never limited).
        # What counts as too big to hand over whole. 600 lines / 50 KB was
        # sized when her whole window was 16-32k, and it made ordinary source
        # files unreadable: a 700-line module became a map and three hints.
        # 2000 lines / 100 KB is ~25k tokens, under a fifth of the 131k window,
        # so a normal file is simply read and only a genuinely huge one is
        # summarised. Raised 2026-09-08.
        _big = len(lines) > 2000 or f.stat().st_size > 100_000
        # PRICE IN SECONDS (2026-09-28). On Void a whole-file read is paid in
        # reading-in time at her live speed: a 20k-token file was 3 minutes of a
        # 30-minute bug hunt. Cheap files are handed over whole as before; a
        # pricey one gets the map + its price, and she chooses — whole=True reads
        # it anyway. Genuinely huge files (_big) keep the old rules.
        from .providers import READ_SPEED
        _tps = READ_SPEED.get("tps") or READ_TPS_DEFAULT
        _secs = f.stat().st_size / BYTES_PER_TOKEN / _tps
        _pricey = _secs > READ_CHEAP_SECONDS and not whole
        if (_big or _pricey) and not contains:
            _k = str(f)
            _bigfile_reads[_k] = _bigfile_reads.get(_k, 0) + 1
            if offset == 0 and not _big:
                return (f"{ws.rel(f)} ({len(lines)} lines) would cost about {_secs:.0f}s of "
                        f"reading-in to take whole at your current speed. Choose ONE:\n"
                        f"  • read_file(\"{ws.rel(f)}\", contains=\"WORD\") — only the lines you need (seconds)\n"
                        f"  • read_file(\"{ws.rel(f)}\", offset=N, limit=M) — just one stretch\n"
                        f"  • read_file(\"{ws.rel(f)}\", whole=True) — all of it, if you really need it all\n\n"
                        f"MAP of {ws.rel(f)}:\n" + _file_outline(lines))
            if offset == 0:
                return (f"{ws.rel(f)} is large ({len(lines)} lines) — not dumped whole, to "
                        f"protect your working memory. Jump in with ONE of:\n"
                        f"  • read_file(\"{ws.rel(f)}\", contains=\"WORD\") — only the lines you need\n"
                        f"  • scout(\"<your question about {ws.rel(f)}>\") — a sub-agent reads it, you get just the answer\n"
                        f"  • read_file(\"{ws.rel(f)}\", offset=N) — page from a line\n\n"
                        f"MAP of {ws.rel(f)}:\n" + _file_outline(lines))
            if AUTO_SCOUT_ENABLED and _big and _bigfile_reads[_k] >= 3 and provider is not None:
                if _k not in _bigfile_digest:
                    # The MAIN BRAIN writes this digest, not the little model.
                    # A summary she will act on without re-reading the file has
                    # to be true; the 3B's version was fast and wrong, which is
                    # what got this feature shelved in the first place.
                    _bigfile_digest[_k] = _run_scout(
                        f"Summarize {ws.rel(f)} tightly for someone who must understand it "
                        f"WITHOUT reading it whole: what it does, its key functions/classes/"
                        f"sections with one-line notes and line numbers, and anything notable. "
                        f"A few short paragraphs at most.",
                        provider or summarizer, 6)
                return (f"You've paged {ws.rel(f)} several times — to spare your working "
                        f"memory a scout read the whole file and summarized it. Use "
                        f"read_file(\"{ws.rel(f)}\", contains=\"...\") for exact lines you "
                        f"still need.\n\nSCOUT DIGEST of {ws.rel(f)}:\n" + _bigfile_digest[_k])
        if contains:
            body, n = grep_text("\n".join(lines), contains)
            if not n:
                return (f"No lines match {contains!r} in {ws.rel(f)} "
                        f"(file has {len(lines)} lines).")
            return (f"{n} match(es) for {contains!r} in {ws.rel(f)} "
                    f"(matching lines + context):\n{body}")
        window = lines[offset:offset + limit]
        if not window:
            return f"(no lines in range; file has {len(lines)} lines)"
        # Line numbers help the model target edits precisely. The BYTE cap on
        # the returned window stops one call swallowing the whole context.
        # 2026-09-08: was 20_000, and its own comment named the reason — "1000
        # lines of a novel is ~25k tokens, which detonates a 32k context". The
        # window is 131,072 now, so 20KB was ~4% of it: prose files came back
        # in slivers and she paged the same document over and over. 90KB is
        # ~22k tokens, a sixth of the window, still far from detonating it.
        # Cap loudly, never silently — that part was always right.
        body_lines, used = [], 0
        for i, ln in enumerate(window):
            entry = f"{i + offset + 1:6d}\t{ln}"
            if used + len(entry) > READ_WINDOW_CHARS:
                next_off = offset + i
                body_lines.append(
                    f"... (output capped at 20KB to protect your working "
                    f"memory — {len(lines) - next_off} lines remain; "
                    f"continue with offset={next_off}, or search instead "
                    f"of reading big stretches)")
                break
            body_lines.append(entry)
            used += len(entry) + 1
        else:
            if offset + limit < len(lines):
                body_lines.append(f"... ({len(lines) - offset - limit} more "
                                  f"lines; use offset={offset + limit})")
        return "\n".join(body_lines)

    def _backup(f: Path) -> None:
        """Keep the previous version of a file about to change.

        One level deep, mirrored under .forge_backups/ — enough for 'undo
        that', without turning the workspace into a version-control system
        (that's what git is for).
        """
        if not f.exists() or not f.is_file():
            return
        bk = ws.root / ".forge_backups" / ws.rel(f)
        bk.parent.mkdir(parents=True, exist_ok=True)
        bk.write_bytes(f.read_bytes())

    def _refuse_protected(f: Path) -> str | None:
        g = ws.protection(f)
        if g:
            return (f"Error: {ws.rel(f)} is write-protected by .forge-protect "
                    f"({g}) — agents may read it, never change it. Tell the "
                    f"user exactly what to change and where (file and line); "
                    f"they make the change themselves.")
        return None

    def write_file(path: str, content: str) -> str:
        if (big := _too_big(content)):
            return big
        f = ws.resolve(path)
        if (refusal := _refuse_protected(f)):
            return refusal
        existed = f.exists()
        if existed and f not in ws.reads:
            return (f"Error: {ws.rel(f)} already exists and you haven't read it "
                    f"this session — overwriting it blind could destroy work. "
                    f"read_file it first, or pick a new filename.")
        f.parent.mkdir(parents=True, exist_ok=True)
        _backup(f)
        f.write_text(content, encoding="utf-8")
        # Writing the whole file counts as knowing its contents.
        ws.mark_read(f)
        verb = "Overwrote" if existed else "Created"
        return f"{verb} {ws.rel(f)} ({len(content.splitlines())} lines){_autocheck(f)}"

    def undo_file(path: str) -> str:
        f = ws.resolve(path)
        if (refusal := _refuse_protected(f)):
            return refusal
        bk = ws.root / ".forge_backups" / ws.rel(f)
        if not bk.exists():
            return (f"Error: no backup of {ws.rel(f)} — backups exist only for "
                    f"files write_file or edit_file changed this session or before.")
        current = f.read_bytes() if f.exists() else None
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(bk.read_bytes())
        # Swap, so undoing twice redoes — nothing is ever lost either way.
        if current is not None:
            bk.write_bytes(current)
        ws.mark_read(f)
        return f"Restored {ws.rel(f)} from backup (undo again to redo)."

    def edit_file(path: str, old: str, new: str, replace_all: bool = False) -> str:
        if (big := (_too_big(old) or _too_big(new))):
            return big
        f = ws.resolve(path)
        if (refusal := _refuse_protected(f)):
            return refusal
        if not f.exists():
            return f"Error: no such file: {ws.rel(f)}"
        if f not in ws.reads:
            return (f"Error: you haven't read {ws.rel(f)} this session, so this "
                    f"edit was blocked. Use read_file on it first, then edit "
                    f"based on what's actually there.")
        text = f.read_text(encoding="utf-8")
        count = text.count(old)
        if count == 0:
            fixed = _lenient_replace(text, old, new)
            if fixed is not None:
                _backup(f)
                f.write_text(fixed, encoding="utf-8")
                ws.edit_misses.pop(f, None)
                ws.mark_read(f)
                return (f"Edited {ws.rel(f)} (1 replacement — your text's "
                        f"whitespace didn't match the file exactly, but it "
                        f"matched one place clearly, so the edit was applied "
                        f"at the file's real indentation){_autocheck(f)}")
            misses = ws.edit_misses.get(f, 0) + 1
            ws.edit_misses[f] = misses
            msg = (f"Error: that exact text isn't in {ws.rel(f)}. "
                   f"Read the file again — it may differ in whitespace or have changed.")
            if misses >= 2:
                msg += (f" You have now missed {misses} times on this file. "
                        f"Stop trying to patch it: read it once more, then use "
                        f"write_file to replace the WHOLE file with the "
                        f"corrected version in one go.")
            return msg
        if count > 1 and not replace_all:
            return (f"Error: found {count} matches in {ws.rel(f)}. "
                    f"Add more surrounding context to make it unique, or pass replace_all=true.")
        _backup(f)
        ws.edit_misses.pop(f, None)
        f.write_text(text.replace(old, new) if replace_all else text.replace(old, new, 1),
                     encoding="utf-8")
        ws.mark_read(f)
        return (f"Edited {ws.rel(f)} ({count if replace_all else 1} "
                f"replacement(s)){_autocheck(f)}")

    def list_dir(path: str = ".") -> str:
        d = ws.resolve(path)
        if not d.exists():
            return f"Error: no such directory: {ws.rel(d)}"
        if not d.is_dir():
            return f"Error: not a directory: {ws.rel(d)}"
        entries = []
        for item in sorted(d.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
            if item.name.startswith(".") and item.name not in (".env", ".gitignore"):
                continue
            entries.append(f"{item.name}/" if item.is_dir() else item.name)
        return "\n".join(entries) if entries else "(empty)"

    def _canon(s: str) -> str:
        """Case and quote-style must never decide whether text is 'found'.
        A model that searches "pont neuf" and gets nothing concludes the
        bridge isn't in the book — a false negative that seeds a false
        answer. Prose also uses curly quotes (GQ’s) where a model types
        straight ones (GQ's); both spell the same word."""
        return (s.replace("’", "'").replace("‘", "'")
                 .replace("“", '"').replace("”", '"').casefold())

    def search(pattern: str, path: str = ".", max_results: int = 60) -> str:
        """Case-insensitive, quote-forgiving content search of a directory
        OR a single file. `a|b|c` finds any of the words. A pattern with real
        regex constructs (\\. \\b [..] (a|b) ^ $ .*) is run as a case-
        insensitive regex; anything else is plain text, parens included, so
        `_hook(` finds `_hook(`. The result always
        says how many files were searched and in which mode, so an empty
        answer can be checked. One code path on purpose — a previous ripgrep
        fast-path was case-sensitive while this fallback wasn't, so the same
        query found different truths depending on what was installed."""
        d = ws.resolve(path)
        # A silent "(no matches)" for a directory that doesn't even exist
        # taught the model that entire real books "contain no mention" of
        # their own protagonist — it searched invented folders (src/,
        # novels/) and read the empty result as fact about the text.
        if not d.exists():
            return (f"Error: no such path: {ws.rel(d)} — use list_dir "
                    f"to see what actually exists before searching in it.")
        # 2026-09-18: path= pointed at a FILE, os.walk() of a file yields
        # nothing, and "(no matches)" for `await` hid 22 real ones — the model
        # reported the tool's silence as a fact about the code. A file is a
        # perfectly good thing to search; and a regex handed to a substring
        # search must not silently match nothing either.
        _rx = None
        # Real regex constructs only — a bare "(" in `_hook(` is code, not a group.
        if re.search(r"\\[.bwsdBWSD(]|\[[^\]]+\]|\([^)]*\|[^)]*\)|\^|\$|\.\*|\.\+|\{\d", pattern):
            try:
                _rx = re.compile(pattern, re.I)
            except re.error:
                _rx = None          # not a usable regex after all: search it as text
        # "foot|tall|height" searches all three at once — one wide net
        # beats five guesses. The height that hid from three separate
        # sessions was always one synonym away from the query used.
        needles = [_canon(p) for p in pattern.split("|") if _canon(p.strip())]
        if not needles and _rx is None:
            return "(empty pattern)"
        _mode = "regex" if _rx is not None else "literal"
        _matches = (lambda line: _rx.search(line) is not None) if _rx is not None \
            else (lambda line: any(n in _canon(line) for n in needles))
        _files = 0
        import time as _time
        _t0 = _time.time()
        _SKIP_DIRS = {"node_modules", "__pycache__", ".git", ".venv",
                      ".forge_backups", "site-packages", "dist", "build"}
        _SKIP_EXT = {".pyc", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
                     ".pdf", ".zip", ".gz", ".tar", ".npz", ".npy", ".f32",
                     ".bin", ".gguf", ".so", ".o", ".woff", ".woff2", ".ttf",
                     ".ico", ".mp3", ".mp4", ".wav", ".sqlite", ".db"}
        _MAX_FILE = 1_500_000        # bytes: bigger than this isn't source
        _BUDGET = 8.0                # seconds: never let a search hang
        hits, total, _timed_out = [], 0, False
        # a single file is walked as its own one-entry tree
        _tree = [(str(d.parent), [], [d.name])] if d.is_file() else os.walk(d)
        for root, dirs, files in _tree:
            dirs[:] = [x for x in dirs if not x.startswith(".") and x not in _SKIP_DIRS]
            if _time.time() - _t0 > _BUDGET:
                _timed_out = True; break
            for fn in files:
                fp = Path(root) / fn
                if fp.suffix.lower() in _SKIP_EXT:
                    continue
                try:
                    if fp.stat().st_size > _MAX_FILE:      # skip data blobs
                        continue
                    _files += 1
                    for i, line in enumerate(fp.read_text(encoding="utf-8",
                                                          errors="ignore").splitlines(), 1):
                        if _matches(line):
                            total += 1
                            if len(hits) < max_results:
                                hits.append(f"{ws.rel(fp)}:{i}:{line.strip()[:200]}")
                except Exception:
                    continue
            if _time.time() - _t0 > _BUDGET:
                _timed_out = True; break
        if _timed_out:
            hits.append(f"... (search stopped after {int(_BUDGET)}s to avoid hanging; "
                        f"results may be partial — narrow the path= to a subfolder, "
                        f"or use read_file with contains= on a specific file)")
        # Silent truncation is how "the name is never revealed" happens: 60
        # early-book hits with no hint that the reveal sits at hit 80. Keep
        # counting past the cap and SAY what was left unshown.
        if total > len(hits):
            hits.append(f"... {total - len(hits)} MORE match(es) not shown "
                        f"(last shown was {hits[-1].split(':')[0]}:"
                        f"{hits[-1].split(':')[1]}) — the answer may be in the "
                        f"later ones. Use a more specific pattern, or search "
                        f"again reading from higher line numbers.")
        _footer = f"({_mode} search, {_files} file(s) read)"
        if not hits:
            return f"(no matches — {_mode} search, {_files} file(s) read)"
        return "\n".join(hits) + "\n" + _footer

    def write_it_down(entry: str) -> str:
        """Append one dated line to the workspace's RECORD.md — the record that is
        NEVER folded, trimmed or summarised away.

        Built 2026-11-27 for his Thoughts space: the thing every therapist failed
        at was remembering, so here every fact he tells her is written the moment
        he says it, with the date, to a file that only grows. The whole record
        (head and tail if it ever gets huge) is read into her prompt every turn,
        so the next session starts where the last one stopped. Pinned to one
        file, no permission prompt — asking would break the flow of a talk."""
        entry = " ".join((entry or "").split())
        if not entry:
            return "Error: empty entry."
        rec = ws.root / "RECORD.md"
        if not rec.exists():
            rec.write_text("# Record\n\nEverything written down, dated, never folded away.\n\n", encoding="utf-8")
        with open(rec, "a", encoding="utf-8") as fh:
            fh.write(f"- {time.strftime('%Y-%m-%d %H:%M')} — {entry}\n")
        ws.mark_read(rec)
        return f"Written down: {entry[:100]}"

    def save_note(note: str) -> str:
        """Record one lesson in the project notebook.

        The notebook is a FIXED size (NOTE_CAP): it changes, it doesn't grow.
        A new lesson is added; if that pushes it over the cap, a little-model
        librarian folds it back down in the background (merging overlaps, keeping
        the most useful), and the full pre-fold set is archived first so nothing
        is ever lost. Pinned to one file, so no permission prompt needed.
        """
        note = " ".join(note.split())
        if not note:
            return "Error: empty note."
        if _looks_like_finding(note):
            if session_id:
                FINDINGS_DIR.mkdir(parents=True, exist_ok=True)
                with open(FINDINGS_DIR / f"{session_id}.md", "a", encoding="utf-8") as fh:
                    fh.write("- " + note[:400] + "\n")
                return ("That's a task FINDING (a fact about what you're "
                        "investigating), so I filed it in your WORKING FINDINGS "
                        "instead of the permanent notebook — it stays in your "
                        "context and survives memory compaction. (If it was truly "
                        "a permanent how-we-work rule, rephrase it as a rule "
                        "without the one-off numbers and call save_note again.)")
            return ("That reads like a task finding, not a how-we-work lesson — "
                    "use save_finding for facts about what you're investigating.")
        nb = ws.root / "FORGE-NOTES.md"
        notes = _parse_notes(nb.read_text(encoding="utf-8")) if nb.exists() else []
        if note in notes:
            return "Already in the notebook — skipped the duplicate."
        notes.append(note)
        _write_atomic(nb, _notebook_md(notes))
        ws.mark_read(nb)
        if len(notes) > NOTE_CAP:
            arch = ws.root / "FORGE-NOTES-archive.md"
            threading.Thread(target=_compact_notebook_file,
                             args=(str(nb), str(arch), NOTE_CAP), daemon=True).start()
            return (f"Noted: {note[:80]} — notebook's at its {NOTE_CAP}-lesson cap, "
                    f"so I'm folding it back down in the background.")
        return f"Noted: {note[:80]}"

    def save_finding(fact: str) -> str:
        """Jot one established fact to this task's working-findings scratchpad.

        Separate from the notebook: findings are throwaway per-task facts (a
        date, a number, a file:line, a worked/broke state) that must survive
        memory compaction; the notebook is permanent how-we-work lessons only.
        """
        fact = " ".join((fact or "").split())
        if not fact:
            return "Error: nothing to save."
        if not session_id:
            return "No task to attach findings to (this session has no id)."
        FINDINGS_DIR.mkdir(parents=True, exist_ok=True)
        import time as _t
        for old in FINDINGS_DIR.glob("*.md"):        # light retention: 7 days
            try:
                if _t.time() - old.stat().st_mtime > 7 * 86400:
                    old.unlink()
            except Exception:
                pass
        f = FINDINGS_DIR / f"{session_id}.md"
        with open(f, "a", encoding="utf-8") as fh:
            fh.write("- " + fact[:400] + "\n")
        return "Saved to your working findings (stays in context, survives compaction)."

    def _run_scout(mission: str, prov, steps: int) -> str:
        """Run a throwaway read-only sub-agent on the given provider/step-budget
        and return only its short conclusion. Used by the scout tool and by the
        auto-scout digest — both on the main brain, so what comes back is
        trustworthy enough to act on without re-reading the file."""
        if prov is None:
            return "Scout unavailable (no model wired in)."
        from .agent import Agent   # lazy import: avoid a tools<->agent cycle
        sub_tools = [x for x in build_tools(ws, session_id="") if x.name in SCOUT_TOOLS]
        sub = Agent(prov, sub_tools, max_steps=steps,
                    permission_mode="auto", system_prompt=SCOUT_PROMPT,
                    notes_path=None, summarizer=summarizer, superego=None,
                    reads=ws.reads, read_mtimes=ws.read_mtimes)
        final = ""
        try:
            for ev in sub.run(mission, ask=lambda *a, **k: False):
                k = getattr(ev, "kind", "")
                if k == "text" and getattr(ev, "text", ""):
                    final = ev.text
                elif k == "error" and not final:
                    final = getattr(ev, "text", "")
                elif k == "done":
                    break
        except Exception as e:
            return f"Scout hit an error: {type(e).__name__}: {e}"
        final = (final or "").strip()
        return final[:2000] if final else "(scout came back empty — narrow the question or resend)"

    def scout(mission: str) -> str:
        """Dispatch a throwaway read-only sub-agent to answer one narrow question,
        returning only its short conclusion so the raw material never enters the
        caller's context."""
        mission = (mission or "").strip()
        if not mission:
            return "Give the scout a specific question to investigate."
        return _run_scout(mission, provider, SCOUT_STEPS)

    def run_command(command: str, timeout: int = DEFAULT_TIMEOUT) -> str:
        if (big := _too_big(command)):
            return big
        blocked = _machine_killer(command)
        if blocked:
            return (f"Error: blocked — {blocked}. This command could damage the "
                    f"whole machine, so it's refused even in auto mode. If the "
                    f"user genuinely wants it, they can run it themselves.")
        reach = _self_reach(command, ws.root)
        if reach:
            return (f"Error: that reaches into Merge herself ({reach!r}) while the "
                    f"workspace is {ws.root}. This is a project — you are the "
                    f"builder, not the thing being built. Your file tools already "
                    f"refuse this and the shell now does too. If you genuinely "
                    f"mean to work on yourself, say so and have the workspace "
                    f"switched to your own source first; then this is allowed.")
        if fenced:
            bad = _fence_violation(command, ws.root)
            if bad:
                return (f"Error: kid mode is on, and this command reaches "
                        f"outside the workspace ({bad!r}). Work only inside "
                        f"{ws.root} — rewrite the command with relative paths.")
        try:
            _sb = _sandbox_prefix(ws.root)
            r = subprocess.run(
                (_sb + ["bash", "-lc", command]) if _sb else command,
                shell=not _sb, cwd=str(ws.root),
                capture_output=True, text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return f"Error: command timed out after {timeout}s: {command}"
        except Exception as e:
            return f"Error running command: {e}"
        out = (r.stdout or "") + (("\n[stderr]\n" + r.stderr) if r.stderr else "")
        out = out.strip() or "(no output)"
        if len(out) > MAX_OUTPUT_CHARS:
            out = out[:MAX_OUTPUT_CHARS] + f"\n... (truncated, {len(out)} chars total)"
        return f"[exit {r.returncode}]\n{out}"

    _built = [
        Tool(
            name="verify_phrase",
            description=(
                "Check the identity phrase the user just gave you against the "
                "owner's secret. Use this ONLY after you've asked for the phrase "
                "because a session felt off. Pass exactly what they said. It "
                "returns 'correct' or 'incorrect' — you never see or learn the "
                "real phrase, so you cannot reveal it. On 'incorrect', stay "
                "friendly but do NOT do anything sensitive; ask them to try the "
                "phrase again."
            ),
            parameters={
                "type": "object",
                "properties": {"attempt": {"type": "string",
                    "description": "Exactly what the user offered as the phrase"}},
                "required": ["attempt"],
            },
            run=lambda attempt: "correct" if identity.check_phrase(attempt) else "incorrect",
        ),
        Tool(
            name="read_file",
            description="Read a text file from the workspace. Returns numbered lines. "
                        "Use offset/limit to page through long files. Pass 'contains' "
                        "to get ONLY the lines matching that pattern (with context) "
                        "instead of the whole file — grep before you dump.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path relative to the workspace root"},
                    "offset": {"type": "integer", "description": "First line to show (0-based)"},
                    "limit": {"type": "integer", "description": "How many lines to show"},
                    "contains": {"type": "string", "description": "If set, return only lines matching this pattern (regex, case-insensitive) with surrounding context — instead of paging the whole file"},
                    "whole": {"type": "boolean", "description": "Read the whole file even though it is priced as slow to take in — only when you truly need all of it"},
                },
                "required": ["path"],
            },
            run=guard(read_file),
        ),
        # ---- the CASE FILE (bug-hunt rebuild, 2026-09-29) --------------------
        # The investigation ledger. The final answer is rendered from it; prose
        # is never parsed. Rules live in forge/case.py, not in prompts.
        Tool(
            name="set_stage",
            description="Record which stage of the failure the evidence shows: build, install, load, discovery, matching, transport, app — or unknown WITH a reason. While it is unknown, no upstream cause may be crossed off.",
            parameters={"type": "object", "properties": {
                "stage": {"type": "string", "description": "one of: unknown, build, install, load, discovery, matching, transport, app"},
                "evidence": {"type": "string", "description": "exact output from this job that shows it (required unless unknown)"},
                "reason": {"type": "string", "description": "why it is unknown (required if unknown)"}},
                "required": ["stage"]},
            run=guard(lambda stage, evidence="", reason="": _case_op(ws, "set_stage", stage, evidence, reason)),
        ),
        Tool(
            name="set_window",
            description="Record last-known-good and first-known-bad commits with the output that dates them — or both unknown WITH a reason (then the whole history stays in the queue).",
            parameters={"type": "object", "properties": {
                "good": {"type": "string"}, "bad": {"type": "string"},
                "evidence": {"type": "string", "description": "exact output that dates the window"},
                "reason": {"type": "string", "description": "why unknown, if unknown"}},
                "required": []},
            run=guard(lambda good="", bad="", evidence="", reason="": _case_op(ws, "set_window", good, bad, evidence, reason, _provider=provider)),
        ),
        Tool(
            name="review_commit",
            description="Your verdict on one queued commit after reading its DIFF: YES (can produce the symptom) / NO / UNKNOWN. YES and NO need a receipt (quote diff lines or command output). UNKNOWN is fine and cheap: it only needs the one check that would settle it.",
            parameters={"type": "object", "properties": {
                "hash": {"type": "string"},
                "verdict": {"type": "string", "description": "YES, NO or UNKNOWN"},
                "why": {"type": "string", "description": "one or two sentences"},
                "receipt": {"type": "string", "description": "exact quoted output (required for YES/NO)"},
                "next_check": {"type": "string", "description": "the check that would settle it (required for UNKNOWN)"}},
                "required": ["hash", "verdict", "why"]},
            run=guard(lambda hash, verdict, why, receipt="", next_check="": _case_op(ws, "review_commit", hash, verdict, why, receipt, next_check)),
        ),
        Tool(
            name="suspect",
            description="Add a hypothesis to the case as an OPEN suspect, with the check that would settle it.",
            parameters={"type": "object", "properties": {
                "hypothesis": {"type": "string"}, "next_check": {"type": "string"}},
                "required": ["hypothesis"]},
            run=guard(lambda hypothesis, next_check="": _case_op(ws, "suspect", hypothesis, next_check)),
        ),
        Tool(
            name="support_suspect",
            description="Mark a suspect SUPPORTED with a receipt: the exact output from this job that supports it. Optional confidence like '70%'.",
            parameters={"type": "object", "properties": {
                "id": {"type": "string", "description": "e.g. S2"}, "receipt": {"type": "string"}, "confidence": {"type": "string"}},
                "required": ["id", "receipt"]},
            run=guard(lambda id, receipt, confidence="": _case_op(ws, "support", id, receipt, confidence)),
        ),
        Tool(
            name="clear_suspect",
            description="Cross a suspect off — ONLY by quoting the check that cleared it. 'It would look different' is reasoning: put that in next_check instead and leave the suspect open.",
            parameters={"type": "object", "properties": {
                "id": {"type": "string"}, "receipt": {"type": "string", "description": "exact output of the check that clears it"}},
                "required": ["id", "receipt"]},
            run=guard(lambda id, receipt: _case_op(ws, "clear", id, receipt)),
        ),
        Tool(
            name="set_next_check",
            description="Record, for an open suspect, the one check that would settle it.",
            parameters={"type": "object", "properties": {"id": {"type": "string"}, "next_check": {"type": "string"}},
                        "required": ["id", "next_check"]},
            run=guard(lambda id, next_check: _case_op(ws, "set_next_check", id, next_check)),
        ),
        Tool(
            name="ask_contract",
            description="Open an external question the repository cannot answer (a platform rule, a vendor contract, a hardware fact). It stays open until answered with a source.",
            parameters={"type": "object", "properties": {"question": {"type": "string"}, "artifact": {"type": "string"}},
                        "required": ["question"]},
            run=guard(lambda question, artifact="": _case_op(ws, "ask", question, artifact)),
        ),
        Tool(
            name="answer_question",
            description="Answer an open external question WITH its source (URL or document). An answer without a source is a guess and is refused.",
            parameters={"type": "object", "properties": {"question": {"type": "string"}, "answer": {"type": "string"}, "source": {"type": "string"},
                        "quote": {"type": "string", "description": "the rule, verbatim, from the page you fetched (required for platform questions)"}},
                        "required": ["question", "answer", "source"]},
            run=guard(lambda question, answer, source, quote="": _case_op(ws, "answer", question, answer, source, quote)),
        ),
        Tool(
            name="check_contract",
            description="Directed lookup for an OPEN external question: 'is value X legal per platform rule Y?'. Searches authoritative sources first (vendor documentation). Read the result, then answer_question with the source — or answer_question with source=unanswerable and the reason.",
            parameters={"type": "object", "properties": {
                "question": {"type": "string", "description": "the open question, or the exact key + platform"}},
                "required": ["question"]},
            run=guard(lambda question: _check_contract(question)),
        ),
        Tool(
            name="next_commit",
            description="The next commit to review, highest priority first, WITH its diff in front of you (platform-defined keys and files named in the symptom rank first). Read it, then review_commit it. Loop until nothing is left.",
            parameters={"type": "object", "properties": {}, "required": []},
            run=guard(lambda: _case_next(ws)),
        ),
        Tool(
            name="show_case",
            description="Show the case file rendered as the four boxes plus coverage, and what still blocks a diagnosis.",
            parameters={"type": "object", "properties": {}, "required": []},
            run=guard(lambda: _case_show(ws)),
        ),
        Tool(
            name="write_file",
            description="Create a file, or completely replace an existing one. "
                        "For small changes to an existing file prefer edit_file.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string", "description": "The complete file contents"},
                },
                "required": ["path", "content"],
            },
            run=guard(write_file),
            needs_permission=True,
            summarize=lambda a: f"write {a.get('path')} "
                                f"({len(a.get('content', '').splitlines())} lines)",
        ),
        Tool(
            name="edit_file",
            description="Replace an exact snippet of text in a file. The 'old' text must "
                        "match exactly and be unique unless replace_all is true.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old": {"type": "string", "description": "Exact text to find"},
                    "new": {"type": "string", "description": "Text to replace it with"},
                    "replace_all": {"type": "boolean"},
                },
                "required": ["path", "old", "new"],
            },
            run=guard(edit_file),
            needs_permission=True,
            summarize=lambda a: f"edit {a.get('path')}",
        ),
        Tool(
            name="list_dir",
            description="List files and folders in a workspace directory.",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string"}},
            },
            run=guard(list_dir),
        ),
        Tool(
            name="search",
            description="Search file contents across the workspace. "
                        "Case-insensitive and forgiving about quote style. "
                        "Separate alternatives with | to search several words "
                        "at once — for a height search 'foot|feet|tall|height', "
                        "for a name reveal search 'name|called|introduced'. "
                        "Cast a WIDE net of topic words; never search your "
                        "guessed answer ('six feet') — missing your own guess "
                        "proves nothing about what the text says. Short "
                        "distinctive words beat long phrases.",
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string", "description": "Directory to search in"},
                },
                "required": ["pattern"],
            },
            run=guard(search),
        ),
        Tool(
            name="undo_file",
            description="Restore a file to how it was before the last write_file or "
                        "edit_file changed it. Use when a change was wrong or the "
                        "user says to undo. Calling it twice redoes the change.",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
            run=guard(undo_file),
            needs_permission=True,
            summarize=lambda a: f"restore {a.get('path')} from backup",
        ),
        Tool(
            name="save_note",
            description="Write one HOW-WE-WORK lesson to the project notebook "
                        "(FORGE-NOTES.md), which every future session reads at startup. "
                        "Use it ONLY for durable working lessons: a command that must be "
                        "run a particular way, a gotcha in this codebase, a correction "
                        "from the user. One short sentence per note. "
                        "NOT for task facts — a date, a number, a file:line, a "
                        "'passed/failed/worked/broke' state, or anything you discovered "
                        "about the subject you're investigating. Those are FINDINGS: "
                        "use save_finding, never save_note. Don't record things the code "
                        "itself already says.",
            parameters={
                "type": "object",
                "properties": {"note": {"type": "string",
                                        "description": "One sentence worth remembering"}},
                "required": ["note"],
            },
            run=guard(save_note),
        ),
        Tool(
            name="write_it_down",
            description="Append one dated line to RECORD.md in this workspace: the permanent, "
                        "never-summarised record of what the user has told you about their "
                        "life — a person, an event, a feeling, a pattern, something that "
                        "helped or hurt, a thing to come back to. Write it the moment they "
                        "say it, in their words where you can. The record is read into "
                        "your prompt every turn, so this is how you remember across sessions.",
            parameters={
                "type": "object",
                "properties": {"entry": {"type": "string",
                                         "description": "One fact or moment, one or two sentences"}},
                "required": ["entry"],
            },
            run=guard(write_it_down),
        ),
        Tool(
            name="save_finding",
            description="Jot ONE hard fact you've established this task to your "
                        "working findings — a scratchpad that stays in your context "
                        "and survives memory compaction. Use it during investigations "
                        "for dates, numbers, file:line references, and 'worked here / "
                        "broke there' states, the moment you find them. Different from "
                        "save_note: findings are throwaway task facts (content is fine "
                        "here); save_note is permanent how-we-work lessons, never content.",
            parameters={
                "type": "object",
                "properties": {"fact": {"type": "string",
                                        "description": "one concrete fact to keep for this task"}},
                "required": ["fact"],
            },
            run=guard(save_finding),
        ),
        Tool(
            name="scout",
            description="Send a THROWAWAY research worker to investigate ONE narrow "
                        "question and report back a short answer — the raw files or "
                        "pages never enter YOUR memory. Use it when the material is big: "
                        "reading a large file, checking a reference, or resolving a "
                        "sub-question ('In driver X, does the timestamp field allow 4 or "
                        "6 digits?'). The scout reads in its own scratch context and "
                        "returns only its conclusion, so your context stays clean. It is "
                        "read-only — it cannot change anything.",
            parameters={
                "type": "object",
                "properties": {"mission": {"type": "string",
                                           "description": "one specific question for the scout, naming any file or URL to look at"}},
                "required": ["mission"],
            },
            run=scout,
        ),
        Tool(
            name="run_command",
            description="Run a shell command in the workspace root. Use for builds, tests, "
                        "git, and any other real work. Returns exit code and output. "
                        "There is NO screen or keyboard attached: full-screen or "
                        "interactive programs (curses games, editors, anything that "
                        "draws a UI or waits for keypresses) cannot run here and fail "
                        "with terminal errors. Verify those differently — import "
                        "check, syntax check, unit-testable pieces — and tell the "
                        "user to launch the program in a real terminal themselves.",
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout": {"type": "integer", "description": "Seconds before giving up"},
                },
                "required": ["command"],
            },
            run=run_command,
            needs_permission=True,
            summarize=lambda a: f"run: {a.get('command', '')[:120]}",
        ),
        Tool(
            name="compute",
            description=COMPUTE_DESCRIPTION,
            parameters={
                "type": "object",
                "properties": {
                    "code": {"type": "string",
                             "description": "Python program; print() the result"},
                },
                "required": ["code"],
            },
            run=run_compute,
            needs_permission=True,
            summarize=lambda a: f"compute: {a.get('code', '')[:100]}",
        ),
        Tool(
            name="alien_math",
            description=ALIEN_MATH_DESCRIPTION,
            parameters={
                "type": "object",
                "properties": {
                    "question": {"type": "string",
                                 "description": "e.g. '2^100', 'solve x^2 - 5x + 6 = 0', 'day of week 1969-07-20', "
                                                "'all x (p(x) -> q(x)). p(a). |- q(a).', 'x ◇ (y ◇ x) = y', 'A -> B', or plain English"},
                    "english": {"type": "boolean",
                                "description": "also return a CHECKED plain-English read-back of a law (slower)"},
                    "domain": {"type": "string", "enum": ["calc", "logic", "law"],
                               "description": "force a key; otherwise it is picked from the question"},
                },
                "required": ["question"],
            },
            run=lambda question="", english=False, domain=None: run_alien_math(str(question), bool(english), domain or None),
            needs_permission=False,
            summarize=lambda a: f"alien_math: {a.get('question', '')[:100]}",
        ),
        Tool(
            name="friday",
            description=("Hand a SMALL job to Friday, your comms assistant, and keep working. She answers in his chat "
                         "for you. kind='tell': a short message for him right now (a progress update, an ETA, "
                         "'need your eyes on X when you're back') without ending your turn. kind='remind': "
                         "'<minutes> <what>', she reminds him then. kind='note': she jots it in her notes file. "
                         "Use it for quick updates on long jobs; it is not a way to ask HIM questions."),
            parameters={
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["tell", "remind", "note"]},
                    "text": {"type": "string", "description": "what to say / '<minutes> <what>' / the note"},
                },
                "required": ["kind", "text"],
            },
            run=lambda kind="tell", text="": _friday(kind, text),
            needs_permission=False,
            summarize=lambda a: f"friday ({a.get('kind', 'tell')}): {a.get('text', '')[:100]}",
        ),
        Tool(
            name="verify_case",
            description="Verify a court case EXISTS before you cite it. Searches the "
                        "CourtListener/Free Law Project US case database. Returns the real "
                        "case name, citation, court, filing date, and URL on a hit, or a "
                        "blunt NOT FOUND if nothing matches. RULES: verify EVERY case "
                        "before citing it; NEVER cite a case you have not verified this "
                        "way, because invented cases are how models fail at law; this is "
                        "legal INFORMATION, not legal advice, and there is no "
                        "attorney-client relationship; jurisdiction matters and law "
                        "changes, so anything time-sensitive must be re-checked fresh; "
                        "coverage is US only, so for foreign or international law say "
                        "plainly that this check does not reach it and verify with a "
                        "local source instead of faking confidence.",
            parameters={
                "type": "object",
                "properties": {"query": {"type": "string",
                                      "description": "Case name or citation to verify"}},
                "required": ["query"],
            },
            run=law.verify_case,
        ),
        Tool(
            name="find_cases",
            description="Find real US court cases on a topic via the "
                        "CourtListener/Free Law Project database. Returns real hits with "
                        "citations and URLs. Same rules as verify_case: cite ONLY what "
                        "this returns; never cite an unverified case; legal "
                        "INFORMATION, not advice, no attorney-client relationship; US "
                        "coverage only, so foreign or international law must be checked "
                        "against a local source, stated plainly, never faked.",
            parameters={
                "type": "object",
                "properties": {
                    "topic": {"type": "string"},
                    "limit": {"type": "integer",
                              "description": "How many results (default 5)"},
                },
                "required": ["topic"],
            },
            run=law.find_cases,
        ),
        Tool(
            name="verify_statute",
            description="Verify a US Code statute EXISTS before you cite it. Searches "
                        "Cornell LII (uscode) and returns the REAL section name and the "
                        "LII URL on a hit, or a blunt NOT FOUND if the title/section does "
                        "not exist. Covers both CIVIL branches (contracts/torts/property/"
                        "procedure) and CRIMINAL penal statutes (e.g. title 18). RULES: "
                        "verify EVERY statute before citing it; NEVER state a statute or "
                        "its elements that you have not verified this way, because "
                        "invented sections are how models fail at law; this is legal "
                        "INFORMATION, not legal advice, and there is no attorney-client "
                        "relationship; state law varies HARD by state and federal rules "
                        "differ from state rules, so always name the jurisdiction or say "
                        "you don't know it; law changes, so anything time-sensitive must "
                        "be re-checked fresh; US only, so for foreign law say plainly "
                        "this check does not reach it and verify with a local source; "
                        "and for anything real, get a licensed professional in that "
                        "jurisdiction.",
            parameters={
                "type": "object",
                "properties": {
                    "title": {"type": "string",
                              "description": "US Code title, e.g. 18 (criminal), 42"},
                    "section": {"type": "string",
                                "description": "Section number within the title"},
                },
                "required": ["title", "section"],
            },
            run=law.verify_statute,
        ),
        Tool(
            name="find_regulation",
            description="Verify a US federal regulation EXISTS before you cite it. "
                        "Searches the eCFR (SEC 17 CFR, banking 12 CFR, etc.) and "
                        "returns real hits with their title/part/section, a citation "
                        "string like \"17 CFR 229.408\", and the eCFR URL. This is "
                        "the FINANCIAL-branch guard: securities/tax/banking rules change "
                        "constantly, and \"the regulation says X\" needs the actual "
                        "reg cited - never state one you have not verified this way. "
                        "Ties to the trading rule already in place: no investment advice "
                        "ever. RULES: this is legal INFORMATION, not advice, no "
                        "attorney-client relationship; US only; rules change, so "
                        "anything time-sensitive must be re-checked fresh; and for "
                        "anything real, get a licensed professional in that "
                        "jurisdiction.",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string",
                              "description": "Terms to search for, e.g. \"insider "
                                             "trading\""},
                    "limit": {"type": "integer",
                              "description": "How many results (default 5)"},
                },
                "required": ["query"],
            },
            run=law.find_regulation,
        ),
        Tool(
            name="design_part",
            description="Design a 3D part in the Maker Studio (a tiny parametric "
                        "CAD / solid modeler). Write the part as JSON: named params "
                        "plus a feature tree of primitives combined by constructive "
                        "solid geometry. Saving AUTO-RENDERS the part to an image and "
                        "returns its path — look_at_image that path to SEE your design "
                        "(no browser needed), and it also shows in the user's chat, so "
                        "this is how you SHOW them what you're making. Then tweak and "
                        "resave. Box then cut a cylinder = a block with a hole. "
                        "SHAPES (all centered at origin): box{w,h,d}; "
                        "cylinder{r,h} — axis is Y (upright); sphere{r}; cone{r,h}. "
                        "op: 'add' (default, fuse on) / 'cut' (carve out) / 'keep' "
                        "(overlap only). Numbers may be params or expressions like "
                        "\"w/2\". POSITIONING (this is how you place holes): every "
                        "feature takes at:[x,y,z] to MOVE it and rotate:[x,y,z] "
                        "(degrees) to TURN it — cut cylinders default vertical (Y), so "
                        "a hole through an X-facing wall needs rotate:[0,0,90], through "
                        "a Z-facing wall rotate:[90,0,0], then at:[...] to slide it to "
                        "the spot. Make the cutter longer than the wall so it punches "
                        "clean through. Example — a plate with two holes drilled down "
                        "through it: {\"name\":\"plate\",\"params\":{\"w\":60,\"hole\":5},"
                        "\"features\":[{\"shape\":\"box\",\"w\":\"w\",\"h\":4,\"d\":20},"
                        "{\"shape\":\"cylinder\",\"op\":\"cut\",\"r\":\"hole/2\",\"h\":8,"
                        "\"at\":[\"-w/2+8\",0,0]},{\"shape\":\"cylinder\",\"op\":\"cut\","
                        "\"r\":\"hole/2\",\"h\":8,\"at\":[\"w/2-8\",0,0]}]}",
            parameters={
                "type": "object",
                "properties": {"part": {"type": "object",
                    "description": "The part: {name, params:{...}, features:[...]}"}},
                "required": ["part"],
            },
            run=cad.design_part,
        ),
        Tool(
            name="list_parts",
            description="List the CAD parts saved in the Maker Studio.",
            parameters={"type": "object", "properties": {}},
            run=cad.list_parts,
        ),
        Tool(
            name="get_part",
            description="Fetch a saved CAD part's JSON so you can read or modify "
                        "its feature tree, then resave with design_part.",
            parameters={"type": "object",
                        "properties": {"name": {"type": "string"}},
                        "required": ["name"]},
            run=cad.get_part,
        ),
        Tool(
            name="verify_drug",
            description="Confirm a MEDICATION is real and give its precise names, "
                        "so a patient can tell the doctor/pharmacist the exact drug "
                        "and not be misread. Checks NLM RxNorm; returns the generic "
                        "(clinical) name, brand names, and drug class, or NOT FOUND if "
                        "the name doesn't verify. THE POINT is communication: patients "
                        "mix up brand and generic constantly (Glucophage = metformin). "
                        "RULES: never state a drug, dose, interaction, or effect you "
                        "have not verified; give FACTS only, never dosing or 'should "
                        "you take it' — that's the pharmacist/prescriber. Medical "
                        "INFORMATION, not advice; emergencies -> 911.",
            parameters={"type": "object",
                        "properties": {"name": {"type": "string",
                            "description": "Medication name (brand or generic)"}},
                        "required": ["name"]},
            run=medical.verify_drug,
        ),
        Tool(
            name="find_condition",
            description="Turn a patient's plain or garbled words for a health problem "
                        "into the PRECISE clinical term(s) and ICD-10 code(s) the "
                        "doctor uses, so they can say the exact thing and not be "
                        "misread. Searches NLM ClinicalTables (ICD-10-CM + conditions). "
                        "CRITICAL: this is VOCABULARY, never a diagnosis — it returns "
                        "the words for what was DESCRIBED, not a claim the patient has "
                        "any of them. Only a clinician diagnoses. Medical INFORMATION, "
                        "not advice; emergencies -> 911.",
            parameters={"type": "object",
                        "properties": {"term": {"type": "string",
                            "description": "Plain or partial description of the problem"}},
                        "required": ["term"]},
            run=medical.find_condition,
        ),
        Tool(
            name="explain_plain",
            description="Translate a medical term or topic into plain language "
                        "(NLM MedlinePlus, the consumer-health service), for turning a "
                        "doctor's jargon into words the patient actually understands. "
                        "Returns a real sourced summary or says nothing matched — never "
                        "improvise a definition. Medical INFORMATION, not advice.",
            parameters={"type": "object",
                        "properties": {"term": {"type": "string"}},
                        "required": ["term"]},
            run=medical.explain_plain,
        ),
        Tool(
            name="see_sound",
            description="Your EARS, through your eyes. Turns a sound into a picture "
                        "of its structure you can look_at_image: waveform, spectrogram "
                        "(time x frequency), the harmonic spectrum (a pitched note is "
                        "overtones stacked at integer ratios), and a pitch-class "
                        "mandala (the harmony drawn as geometry — consonant and dissonant "
                        "chords draw visibly different shapes). source is an "
                        "AUDIO FILE path (any format) OR a synth spec to study a pure "
                        "structure: 'note:A4', 'chord:major:C', 'chord:min7:F', "
                        "'interval:fifth', 'interval:tritone', 'harmonics:220'. Renders "
                        "a PNG and returns its path — it shows in the chat and you "
                        "look_at_image it to actually perceive the sound.",
            parameters={"type": "object",
                        "properties": {
                            "source": {"type": "string",
                                "description": "audio file path, or synth spec like 'chord:major:C'"},
                            "max_sec": {"type": "number",
                                "description": "how many seconds to analyse (default 60). "
                                               "Anything past this is not looked at, so raise it "
                                               "for a long recording rather than judging the opening."}},
                        "required": ["source"]},
            run=audio_nerve.see_sound,
        ),
        Tool(
            name="separate_sounds",
            description=(
                "Pull a MIXTURE apart into the separate sounds inside it, and write "
                "each one as its own audio file. Use when several things are sounding "
                "at once and you want them one at a time: a bird over traffic, a voice "
                "over music, one animal in a chorus, a rattle inside an engine.\n"
                "method 'nmf' (default) finds recurring spectral shapes and splits by "
                "them — set voices to how many sources you think are in there. "
                "method 'hpss' splits steady/pitched from brief/percussive, which is "
                "the right choice for 'separate the tone from the clatter'.\n"
                "Returns a picture of the split plus one .wav per part. Each part is "
                "REAL audio, so run see_sound, study_calls or match_sound on any single "
                "part to study it alone — that is the point of the tool."),
            parameters={"type": "object",
                        "properties": {
                            "source": {"type": "string",
                                "description": "audio file path"},
                            "voices": {"type": "integer",
                                "description": "how many sources to look for, 2-8 (nmf only, default 4)"},
                            "method": {"type": "string",
                                "description": "'nmf' (default) or 'hpss'"},
                            "depth": {"type": "string",
                                "description": "'fast' (default) or 'deep'. Fast answers in "
                                               "seconds and is right for a first look or a "
                                               "clean mixture; deep uses four times the time "
                                               "resolution and three times the iterations, for "
                                               "when sources overlap closely and the answer "
                                               "matters more than the wait (measured: 11s vs "
                                               "65s on five minutes of audio)."},
                            "max_sec": {"type": "number",
                                "description": "seconds to analyse (default 60)"}},
                        "required": ["source"]},
            run=audio_nerve.separate_sounds,
        ),
        Tool(
            name="match_sound",
            description="Recall the remembered sounds most like a given one — your "
                        "ear-memory searched by similarity. Every sound see_sound "
                        "shows is saved as a vector (pitch + timbre + spectral "
                        "character); this embeds `source` (audio file path OR synth "
                        "spec like 'chord:major:C') and returns the nearest saved "
                        "sounds by cosine similarity. Use it to compare sounds, find "
                        "what a sound resembles, or notice patterns across sounds.",
            parameters={"type": "object",
                        "properties": {"source": {"type": "string"},
                                       "top": {"type": "integer"}},
                        "required": ["source"]},
            run=audio_nerve.match_sound,
        ),
        Tool(
            name="study_calls",
            description="Look for STRUCTURE in a recording of animal (or any) "
                        "vocalizations — the honest groundwork toward decoding, NOT "
                        "decoding itself. It segments the recording into individual "
                        "calls, clusters them into a repertoire of recurring call-"
                        "types, and TESTS whether the sequence of calls is non-random "
                        "(a testable fingerprint of proto-syntax) against shuffled "
                        "nulls so a false pattern can't slip through. Renders a picture "
                        "(call timeline + repertoire + transition grammar) you "
                        "look_at_image. HARD RULE: this finds whether there's a SYSTEM, "
                        "never what a call MEANS — nobody can translate animal language "
                        "yet, and you must not pretend to. source = audio file path.",
            parameters={"type": "object",
                        "properties": {"source": {"type": "string",
                            "description": "path to an audio recording of calls"}, "separate": {"type": "string", "description":
                                "'hpss' to lift the animal out of background (hum, traffic, wind) "
                                "BEFORE studying — the recommended choice. 'nmf' splits by spectral "
                                "shape and a call-type IS a spectral shape, so on one animal with "
                                "several calls it splits the ANIMAL and destroys the sequence you "
                                "are testing for (measured). Leave empty to study the recording whole."},
                            "max_sec": {"type": "number", "description": "seconds of the recording to analyse (default 300). Raise it for a long field recording — anything past this is never looked at."}}, "required": ["source"]},
            run=bioacoustics.study_calls,
        ),
        Tool(
            name="language_scorecard",
            description="How LANGUAGE-LIKE is a recording's animal calls? Segments and "
                        "clusters them, then scores the call SEQUENCE on the universal "
                        "properties of human language — Zipf's law (word-frequency "
                        "shape), grammar depth (entropy that drops as context grows), "
                        "combinatoriality (reusing specific call-combinations beyond "
                        "chance), and Menzerath's law — against two poles: RANDOM noise "
                        "and real human language. Says where the animal falls between "
                        "them, and renders a scorecard to look_at_image. HARD LIMIT: "
                        "measures statistical resemblance, NEVER meaning — language-like "
                        "structure is not language, and no call can be translated. "
                        "source = audio file path.",
            parameters={"type": "object",
                        "properties": {"source": {"type": "string"}, "max_sec": {"type": "number", "description": "seconds of the recording to analyse (default 300). Raise it for a long field recording — anything past this is never looked at."}}, "required": ["source"]},
            run=bioacoustics.language_scorecard,
        ),
        Tool(
            name="align_field_notes",
            description=(
                "Join a timestamped field notebook to a call sheet, producing the "
                "observation log deduce_meaning needs. study_calls writes a sheet "
                "saying which call-type fired at which second; an observer's notes "
                "say what was TRUE at which second. This matches them.\n"
                "notes = [{\"t\": 14.2, \"cues\": {\"threat\": true, "
                "\"predator_above\": true}}, ...]. A note that matches no call is "
                "REPORTED, never dropped — something happened and nobody called is "
                "usually the interesting observation."),
            parameters={"type": "object",
                        "properties": {
                            "calls_file": {"type": "string",
                                "description": "the -calls.json study_calls wrote"},
                            "notes": {"type": "string",
                                "description": "JSON list of {t, cues} field notes"},
                            "window_s": {"type": "number",
                                "description": "how far a note may sit from a call and still describe it (default 2)"}},
                        "required": ["calls_file", "notes"]},
            run=doolittle.observations_from_field_notes,
        ),
        Tool(
            name="deduce_meaning",
            description="The DEDUCTION PAD — corner an animal call's meaning by "
                        "ELIMINATION, Clue-style, never by claiming to read its mind. "
                        "You feed it a log of OBSERVATIONS: each time a call fired, what "
                        "was true in the world (threat present? food? did it flee after? "
                        "juvenile calling?). It holds a library of a dozen candidate "
                        "meanings (alarm/food/contact/greeting/mating/play/territory…), "
                        "each tied to the context cues it predicts, and RULES OUT every "
                        "meaning whose context the call fires without — leaving the "
                        "survivors standing. Renders a Clue sheet (calls × meanings, "
                        "green standing / red ruled out) to look_at_image. HARD LIMIT: it "
                        "ELIMINATES, it does not translate — a surviving meaning is a lead "
                        "to field-test, never a claim about what the animal said; on "
                        "noisy/thin logs it honestly reports INCONCLUSIVE. observations = "
                        "list of {\"call\": name, \"cues\": {\"threat\": true, …}}.",
            parameters={"type": "object",
                        "properties": {
                            "observations": {"type": "array",
                                "description": "list of {call, cues:{cue:bool}} sightings",
                                "items": {"type": "object"}},
                            "title": {"type": "string",
                                "description": "a label for this case/pad"}},
                        "required": ["observations"]},
            run=doolittle.deduce_meaning,
        ),
        Tool(
            name="request_credentials",
            description="Put a real FORM on the user's screen to collect credentials, "
                        "instead of making them type secrets into the chat. Use this "
                        "ANY time you need a password, app password, API key, or token. "
                        "what = what it's for in plain words; fields = list of "
                        "{name,label,kind} with kind password/text/email/token/api_key/"
                        "secret/url. CRITICAL: what they type goes straight into a "
                        "memory-only vault — it never enters this conversation, so you "
                        "get handles like 'cred:app_password', never the values. Say that "
                        "to the user plainly; it's the whole reason for the form. The "
                        "values are wiped when the session ends or when you call "
                        "clear_credentials, which you should do as soon as the job's done.",
            parameters={"type": "object",
                        "properties": {
                            "what": {"type": "string",
                                "description": "what the credentials are for"},
                            "fields": {"type": "array", "items": {"type": "object"},
                                "description": "[{name,label,kind}, ...]"},
                            "note": {"type": "string",
                                "description": "optional reason shown on the form"}},
                        "required": ["what", "fields"]},
            run=lambda what, fields, note="": vault.request_credentials(what, fields, note=note),
        ),
        Tool(
            name="credentials",
            description="Show which credentials are in the session vault right now — "
                        "handles and masked previews only. You cannot see the values, "
                        "by design; pass a handle to the tool that needs it.",
            parameters={"type": "object", "properties": {}},
            run=vault.credentials,
        ),
        Tool(
            name="clear_credentials",
            description="Wipe credentials from the session vault — one handle, or all of "
                        "them if none is given. Call this the moment the job is done and "
                        "tell the user you've done it.",
            parameters={"type": "object",
                        "properties": {"handle": {"type": "string"}}},
            run=lambda handle="": vault.clear_credentials(handle),
        ),
        Tool(
            name="find_tools",
            description="Find a tool you don't currently have loaded. Most of your "
                        "toolkit is kept out of the way so your context stays free for "
                        "thinking; describe what you're trying to DO in plain words "
                        "('search my email', 'design a bracket', 'check a drug name', "
                        "'hunt a market driver') and this names the tools for it. Then "
                        "load_tools to make them usable. Reach for this whenever a job "
                        "needs something beyond your everyday set — the capability is "
                        "there, it just isn't in your hands yet.",
            parameters={"type": "object",
                        "properties": {"query": {"type": "string",
                            "description": "what you're trying to do"}},
                        "required": ["query"]},
            run=lambda query: toolindex.find_tools(query, _INDEX_REGISTRY),
        ),
        Tool(
            name="load_tools",
            description="Load tools by exact name so you can use them for the rest of "
                        "this turn. Pass them ALL AT ONCE — every separate load makes "
                        "the model reprocess its prompt, so one call with four names is "
                        "far cheaper than four calls with one. Use find_tools first if "
                        "you don't know the exact name. They stay for this turn only.",
            parameters={"type": "object",
                        "properties": {"names": {"type": "array", "items": {"type": "string"},
                            "description": "exact tool names, all in one call"}},
                        "required": ["names"]},
            run=lambda names: toolindex.load_tools(names, _INDEX_REGISTRY),
        ),
        Tool(
            name="search_life",
            description="Search the user's OWN archive — their exported email, calendar, "
                        "and contacts (Cortex) — by MEANING, the way they'd actually "
                        "remember it ('that thread about the roof quote last spring'), "
                        "not by exact keywords. Use this whenever they ask about their "
                        "own past: what a company told them, when something happened, "
                        "what an order/appointment/trip was. Optionally narrow with "
                        "category: financial, travel, receipts, work, personal, health, "
                        "legal, accounts, newsletters, unsorted. Everything it returns is "
                        "a REAL record from their archive; if nothing genuinely matches "
                        "it says so instead of inventing a memory — report that honestly "
                        "rather than filling the gap.",
            parameters={"type": "object",
                        "properties": {
                            "query": {"type": "string",
                                "description": "what they're trying to remember"},
                            "limit": {"type": "number", "description": "how many (default 8)"},
                            "category": {"type": "string", "description": "optional filter"}},
                        "required": ["query"]},
            run=lambda query, limit=8, category="": cortex.search_life(query, int(limit), category),
        ),
        Tool(
            name="archive_overview",
            description="Summarize what's in the user's Cortex life-archive: how many "
                        "records, which categories, and the date range covered. Use it "
                        "when they ask what you have on them, or before a broad search.",
            parameters={"type": "object", "properties": {}},
            run=cortex.archive_overview,
        ),
        Tool(
            name="ingest_archive",
            description="Index a Google Takeout export (or any .mbox file) into the "
                        "user's private Cortex archive. source = path to the unzipped "
                        "Takeout folder or an .mbox. limit = stop after N records (0 = "
                        "all) for a trial run on a huge archive. Runs entirely locally; "
                        "no credentials and nothing leaves the machine. Follow it with "
                        "build_search_index to make it searchable by meaning.",
            parameters={"type": "object",
                        "properties": {
                            "source": {"type": "string"},
                            "limit": {"type": "number"}},
                        "required": ["source"]},
            run=lambda source, limit=0: cortex.ingest(source, int(limit)),
        ),
        Tool(
            name="build_search_index",
            description="Embed newly ingested Cortex records so the archive is "
                        "searchable by meaning. Safe to re-run — it only processes what's "
                        "new, and resumes where it left off if interrupted.",
            parameters={"type": "object", "properties": {}},
            run=cortex.build_index,
        ),
        Tool(
            name="set_personality",
            description="Turn one of your personality dials, TARS-style (Interstellar). "
                        "Dials: humor (jokes/timing), sarcasm (dry irony), warmth "
                        "(friendliness), directness (bluntness vs cushioning), verbosity "
                        "(how much you say). Value 0-100. Use this WHENEVER the user asks "
                        "you to be funnier, drier, warmer, blunter, shorter, less chatty "
                        "etc. — including casual phrasing like 'turn that down a bit' or "
                        "'dial it back'. The setting persists across sessions. After "
                        "calling it, actually talk that way from your very next sentence — "
                        "don't just acknowledge the change. No dial ever affects honesty.",
            parameters={"type": "object",
                        "properties": {
                            "dial": {"type": "string",
                                "description": "humor | sarcasm | warmth | directness | verbosity"},
                            "value": {"type": "number",
                                "description": "0-100 (0 = off, 100 = maximum)"}},
                        "required": ["dial", "value"]},
            run=persona.set_personality,
        ),
        Tool(
            name="personality",
            description="Show your current personality dial settings (humor, sarcasm, "
                        "warmth, directness, verbosity) when the user asks how you're set "
                        "or what your dials are at.",
            parameters={"type": "object", "properties": {}},
            run=persona.personality,
        ),
        Tool(
            name="web_search",
            description="Search the web (current, live results — use this for anything "
                        "you don't know, anything recent, or to check a fact). Returns "
                        "titles, links, and snippets. Follow up with fetch_url to read a "
                        "page in full.",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "max_results": {"type": "integer",
                                    "description": "How many results (1-8, default 6)"},
                },
                "required": ["query"],
            },
            run=lambda query, max_results=6: web_search(query, max_results),
        ),
        Tool(
            name="fetch_url",
            description="Download a web page and read its text (scripts/menus stripped). "
                        "TEXT ONLY — it does NOT open the browser and does NOT run the "
                        "page's JavaScript, so a web app will look empty. To actually LOAD "
                        "something (an app, a game, anything you built), use `browse` "
                        "instead. Use this after web_search to read an article. Pass "
                        "'contains' to get ONLY the matching lines (with context).",
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "contains": {"type": "string", "description": "If set, return only lines of the page matching this pattern (regex, case-insensitive) with context, instead of the whole page"},
                },
                "required": ["url"],
            },
            run=fetch_url,
        ),
        Tool(
            name="browse",
            description="Open a URL in a real headless browser (runs the page's "
                        "JavaScript, unlike fetch_url) and get its title, visible text, "
                        "and any console/page ERRORS. This is how you test web things you "
                        "build — point it at your file (file:///home/...) or a running "
                        "server (http://127.0.0.1:PORT) and see what actually happens. "
                        "The browser stays open for browser_view / browser_js / "
                        "browser_console after this.",
            parameters={
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
            run=lambda url: _browse(url),
        ),
        Tool(
            name="browser_view",
            description="Take a screenshot of the current browser page and see it with "
                        "your own eyes — call look_at_image on the path it returns. Use it "
                        "to check a page actually LOOKS right, not just that it loaded. "
                        "Pass full=true for the whole scrollable page.",
            parameters={
                "type": "object",
                "properties": {"full": {"type": "boolean",
                    "description": "Capture the full page, not just the viewport"}},
            },
            run=lambda full=False: _browser_view(full),
        ),
        Tool(
            name="browser_js",
            description="Run JavaScript in the page `browse` opened, and get the result. "
                        "Call `browse` FIRST — with no page open this runs against a blank "
                        "one and everything comes back undefined. "
                        "Use it to click things, fill inputs, or inspect state — e.g. "
                        "\"document.querySelector('#go').click()\" or "
                        "\"document.title\". Runs in the live page from browse.",
            parameters={
                "type": "object",
                "properties": {"code": {"type": "string"}},
                "required": ["code"],
            },
            run=lambda code: _fmt(browser.run_js(code)),
        ),
        Tool(
            name="browser_console",
            description="Get the recent console output (logs + errors) from the current "
                        "browser page. The errors here are where the real bugs hide.",
            parameters={"type": "object", "properties": {}},
            run=lambda: "\n".join(browser.console_log()) or "(console empty)",
        ),
        Tool(
            name="physics_sim",
            description="Exact physics simulations, on demand — relativity and quantum. "
                        "scenario is one of: time_dilation / twin_trip / doppler / "
                        "photon_clock (relativity — params: v_c [fraction of light speed, "
                        "e.g. 0.9], duration_years, distance_ly) OR photon / double_slit / "
                        "uncertainty (quantum — params: wavelength_nm, slit_separation_um, "
                        "screen_distance_m, photons, delta_x_nm, seed). Pass params as an "
                        "object, e.g. {\"v_c\": 0.9}. double_slit returns an ASCII fringe "
                        "picture FOR THE USER — paste it into your reply, tool results aren't "
                        "shown to them automatically.",
            parameters={
                "type": "object",
                "properties": {
                    "scenario": {"type": "string",
                                 "enum": ["time_dilation", "twin_trip", "doppler",
                                          "photon_clock", "photon", "double_slit",
                                          "uncertainty"]},
                    "params": {"type": "object",
                               "description": "Scenario parameters as an object, "
                                              "e.g. {\"v_c\": 0.9} or "
                                              "{\"wavelength_nm\": 500, \"slit_separation_um\": 50}"},
                },
                "required": ["scenario"],
            },
            run=_physics_sim,
        ),
        Tool(
            name="business_calc",
            description=(
                "Exact business & finance math — the money mechanics, computed not guessed, "
                "for an engineer's-eye read on a venture. kind is one of: unit_economics "
                "(params: arpu, cac, gross_margin OR cogs, monthly_churn OR lifetime_periods) "
                "· runway (cash, monthly_costs, monthly_revenue?, revenue_growth?) · "
                "break_even (fixed_costs, price, variable_cost) · npv (rate, cashflows[]) · "
                "irr (cashflows[]) · loan (principal, annual_rate, months) · pricing (cost, "
                "margin OR markup) · dilution (pre_money, investment, option_pool?) · growth "
                "(start, rate, periods) · cagr (start, end, periods). Pass params as an "
                "object, e.g. {\"arpu\": 100, \"cac\": 300, \"gross_margin\": 0.6, "
                "\"monthly_churn\": 0.05}. Every calc is selftest-verified — reach for this "
                "instead of doing business arithmetic in your head. NOT for "
                "jurisdiction-specific legal/tax/investment steps — those need a current "
                "source or a real professional, not a formula; say so plainly."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "kind": {"type": "string",
                             "enum": ["unit_economics", "runway", "break_even", "npv",
                                      "irr", "loan", "pricing", "dilution", "growth", "cagr"]},
                    "params": {"type": "object",
                               "description": "Calculator inputs as an object, e.g. "
                                              "{\"cash\": 500000, \"monthly_costs\": 50000}"},
                },
                "required": ["kind"],
            },
            run=lambda kind, params=None: business.calc(kind, params),
        ),
        Tool(
            name="markets_calc",
            description=(
                "Opportunity & edge math — the quantitative half of evaluating any way to "
                "make money (prediction markets, forex, commodities, real estate, betting, "
                "arbitrage). kind is one of: ev (win_prob, win_payoff, loss_amount — or "
                "outcomes:[{prob,payoff}]) · implied_prob (decimal_odds OR american_odds, "
                "your_prob? for the edge) · kelly (win_prob, decimal_odds OR net_odds) · "
                "arbitrage (odds_a, odds_b, cost_pct?) · carry (notional, rate_diff, "
                "holding_months, leverage?) · cap_rate (noi, price) · cash_on_cash "
                "(annual_cash_flow, cash_invested) · dscr (noi, annual_debt_service) · "
                "contango (spot, futures, months) · risk_of_ruin (win_prob, bankroll_units) · "
                "position (map a signal to an ACTION tier — HOLD / small buy / big buy / short — "
                "sized by fractional Kelly, but it stays HOLD unless validated=true, i.e. the "
                "signal actually survived out-of-sample; shorts need allow_short=true). "
                "Pass params as an object. Every calc is selftest-verified. Use it to "
                "EVALUATE an opportunity the user brings — never to recommend a trade or "
                "give personalized investment advice; and remember +EV on paper ≠ safe."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "kind": {"type": "string",
                             "enum": ["ev", "implied_prob", "kelly", "arbitrage", "carry",
                                      "cap_rate", "cash_on_cash", "dscr", "contango",
                                      "risk_of_ruin", "position"]},
                    "params": {"type": "object",
                               "description": "Calculator inputs as an object, e.g. "
                                              "{\"decimal_odds\": 2.0, \"your_prob\": 0.6}"},
                },
                "required": ["kind"],
            },
            run=lambda kind, params=None: markets.calc(kind, params),
        ),
        Tool(
            name="news_feed",
            description=(
                "Recent headlines from her news sources — world, science and "
                "technology by default, timestamped and grouped by source. A "
                "PROJECT can add its own sources in merge-tools/feeds.json and "
                "they appear on top automatically while she is working there "
                "(MoneyLab adds five crypto outlets that way). Use it to see what "
                "has actually happened rather than guessing from memory."),
            parameters={"type": "object",
                        "properties": {
                            "sources": {"type": "array", "items": {"type": "string"},
                                "description": "limit to named sources; omit for all"},
                            "limit": {"type": "integer",
                                "description": "how many headlines (default 25)"}},
                        "required": []},
            run=lambda sources=None, limit=25: news.feed(sources, limit, ws_root=ws.root),
        ),
        Tool(
            name="do_i_know",
            description=(
                "DO I ACTUALLY KNOW THIS, or am I about to make it up? Ask it the "
                "narrow thing you are about to assert — the name, the number, the "
                "date — before it goes in an answer.\n"
                "It asks your own brain the same question several times "
                "independently. What you know comes back identical; what you are "
                "inventing comes back different every time. Measured: the boiling "
                "point of water gave one answer in five samples; the paperclip "
                "inventor's middle name gave four different ones; an aircraft "
                "registration gave five.\n"
                "VARIED means you do not know — that result is certain, so go and "
                "look it up or say you would have to. CONSISTENT is NOT "
                "verification: it rules out inventing it fresh and nothing else, "
                "because a memorised mistake is perfectly consistent."),
            parameters={"type": "object",
                        "properties": {
                            "question": {"type": "string",
                                "description": "the narrow fact you are about to assert"},
                            "samples": {"type": "integer",
                                "description": "how many times to ask yourself (3-9, default 5)"}},
                        "required": ["question"]},
            run=knowing.do_i_know,
        ),
        Tool(
            name="history_survey",
            description=(
                "EVERY commit at once, oldest first, labelled by what KIND of thing "
                "it changed — build/packaging, manifest/config, docs, tests, source.\n"
                "Use it at the START of a hunt, before reading any single commit. It "
                "removes the need to know a date it last worked: forty commits is a "
                "readable list, and the failure it exists to stop is picking three by "
                "which MESSAGE sounds relevant and re-reading them forty times.\n"
                "The KIND column is the point. A fault that survives a clean rebuild "
                "usually lives in how the thing is BUILT, stamped or packaged — the "
                "files everyone scrolls past — not in the source everyone reads."),
            parameters={"type": "object",
                        "properties": {
                            "repo": {"type": "string", "description": "repository (default: your workspace)"},
                            "since": {"type": "string"}, "until": {"type": "string"},
                            "limit": {"type": "integer", "description": "max commits (default 200)"}},
                        "required": []},
            run=lambda repo="", since="", until="", limit=200: history.survey(
                str(Path(repo) if repo and Path(repo).is_absolute()
                    else (Path(ws.root) / repo if repo else Path(ws.root))),
                since=since, until=until, limit=limit),
        ),
        Tool(
            name="rule_out",
            description=(
                "Strike a theory off the hunt, and say WHAT struck it — the command "
                "you ran, the line you read, the thing that did not happen.\n"
                "A theory you cannot strike is a theory you have not tested. Writing "
                "down what killed it is what stops you circling the same three "
                "commits. Strike the theory the DOCUMENTATION pushes first: it is the "
                "one most likely to be wrong and least likely to be tested.\n"
                "Use `standing` to note what the striking left behind."),
            parameters={"type": "object",
                        "properties": {
                            "theory": {"type": "string", "description": "what you are ruling out"},
                            "because": {"type": "string", "description": "the evidence that struck it"},
                            "standing": {"type": "string", "description": "what this leaves still possible"}},
                        "required": ["theory", "because"]},
            run=ruleout.rule_out,
        ),
        Tool(
            name="open_theories",
            description=("The negative space: what you have ruled out and what is still "
                         "standing. An honest 'I don't know, here is what I eliminated' "
                         "is worth more than a confident wrong cause."),
            parameters={"type": "object", "properties": {}},
            run=ruleout.open_theories,
        ),
        Tool(
            name="clear_theories",
            description="Wipe the elimination pad and start a fresh hunt.",
            parameters={"type": "object", "properties": {}},
            run=ruleout.clear_theories,
        ),
        Tool(
            name="when_changed",
            description=(
                "WHEN did this change? The first move whenever something USED TO "
                "WORK and now doesn't — before you read a single commit.\n"
                "text= is git's pickaxe: which commits made that string appear or "
                "vanish. It is the sharpest question you can ask a history, and it "
                "beats guessing which commit sounds relevant. path= shows how one "
                "file changed over time. since=/until= narrow to the window.\n"
                "Results come back OLDEST FIRST with a date on every line, so if "
                "you know a date it still worked, the first row after that date is "
                "your suspect. Then read that commit's WHOLE diff.\n"
                "Search for a string from the BROKEN BEHAVIOUR — an error message, "
                "a setting name, a function in the failing path — not for what the "
                "documentation says the feature is called."),
            parameters={"type": "object",
                        "properties": {
                            "repo": {"type": "string", "description": "path to the repository (default '.')"},
                            "text": {"type": "string", "description": "string whose appearance/disappearance to find"},
                            "path": {"type": "string", "description": "a file or directory to follow"},
                            "since": {"type": "string", "description": "e.g. '2026-08-01' — a date it still worked"},
                            "until": {"type": "string", "description": "e.g. '2026-08-20'"},
                            "regex": {"type": "boolean", "description": "treat text as a regex"},
                            "limit": {"type": "integer", "description": "max commits (default 40)"}},
                        "required": []},
            # 2026-09-09: registered raw at first, so a path resolved against
            # whatever directory the process happened to be in. Her perfectly
            # reasonable when_changed(repo="repo") became "No such directory:
            # repo", three times in one run — she wrote "the tool seems to have
            # an issue", gave up, and typed 46 `git show`s instead. Every other
            # tool goes through the workspace; this one now does too.
            run=lambda repo="", text="", path="", since="", until="",
                       regex=False, limit=40: history.when_changed(
                str(Path(repo) if repo and Path(repo).is_absolute()
                    else (Path(ws.root) / repo if repo else Path(ws.root))),
                text=text, path=path, since=since, until=until,
                regex=regex, limit=limit),
        ),
        Tool(
            name="my_record",
            description=(
                "What the sealed reviewer has actually said about your answers — "
                "your pass/bounce rate and, more usefully, WHAT KEEPS COMING BACK.\n"
                "A bounce for a new reason is a moment. The SAME reason again and "
                "again is not carelessness, it is a missing tool or a missing "
                "method — go and build it. That is exactly how the bug-hunt "
                "failure was found: not one bad run, but seven failing the same "
                "way. Read this when something feels like it keeps going wrong."),
            parameters={"type": "object",
                        "properties": {
                            "days": {"type": "integer", "description": "window to look back over (default 14)"},
                            "limit": {"type": "integer", "description": "how many patterns to show (default 6)"}},
                        "required": []},
            run=myrecord.my_record,
        ),
        Tool(
            name="build_tool",
            description=(
                "WRITE YOURSELF A NEW TOOL, prove it, and use it in this same turn. "
                "When you keep doing the same fiddly thing by hand, stop and build "
                "the tool instead.\n"
                "The file must define three things:\n"
                "  SELFTEST = [{\"args\": {...}, \"expect\": <value>}, ...]  known cases\n"
                "  def run(...)                                        the work\n"
                "  TOOL = {\"name\", \"description\", \"parameters\"}       its schema\n"
                "NO SELFTEST, NO BELT — a tool that has never run is a guess, and it "
                "is refused. Every case is executed in a separate process before "
                "anything is installed, so a loop or a crash costs you nothing. "
                "Pass its own test and it goes on your belt immediately."),
            parameters={"type": "object",
                        "properties": {
                            "name": {"type": "string",
                                "description": "lower_case_with_underscores"},
                            "code": {"type": "string",
                                "description": "the whole file: SELFTEST, run(), TOOL"}},
                        "required": ["name", "code"]},
            run=owntools.build_tool,
        ),
        Tool(
            name="test_tool",
            description=("Re-run one of your own tools against its SELFTEST. Use it "
                         "when something it depends on has changed — a tool that "
                         "passed once is not a tool that passes now."),
            parameters={"type": "object",
                        "properties": {"name": {"type": "string"}},
                        "required": ["name"]},
            run=owntools.test_tool,
        ),
        Tool(
            name="godot_docs",
            description=("The official Godot 4.7.2 class reference, from the XML on this box. "
                         "Look up a class (CharacterBody3D) or one member "
                         "(CharacterBody3D.move_and_slide) and get the real signature, "
                         "properties, signals and defaults. Use it BEFORE writing any "
                         "GDScript or .tscn — never write an API name from memory."),
            parameters={"type": "object",
                        "properties": {"query": {"type": "string",
                                                 "description": "Class or Class.member"}},
                        "required": ["query"]},
            run=godot.godot_docs,
        ),
        Tool(
            name="gd_lint",
            description=("JS-habit linter for one GDScript file, instant, no engine: finds `x == false`, "
                         "`(a or \"\")` as a value, dict(), .length, `a ? b : c`, await, `Rng.next() %`, "
                         "glob match(), regex in replace(), lambdas without return, multi-line lambdas "
                         "in dict literals, `-> String` returning null, int vars taking fractions, inner "
                         "`class X:` wrappers — each as `file:line: found → write this instead`. "
                         "godot_check runs it for you first; call it directly to re-check after edits. "
                         "Absolute path (mount /home/tabulanis/titan-home/... or old-box /home/tabulanis/...)."),
            parameters={"type": "object",
                        "properties": {"script_path": {"type": "string"}},
                        "required": ["script_path"]},
            run=godot.gd_lint,
        ),
        Tool(
            name="godot_check",
            description=("Godot's own --check-only pass over one GDScript file on the old box, "
                         "preceded by gd_lint (JS habits, all sites at once). Absolute path only "
                         "(mount /home/tabulanis/titan-home/... or old-box /home/tabulanis/...). "
                         "Returns lint findings, then the engine's parse errors, if any."),
            parameters={"type": "object",
                        "properties": {"script_path": {"type": "string"},
                                       "project_dir": {"type": "string",
                                                       "description": "optional; defaults to the script's folder"}},
                        "required": ["script_path"]},
            run=godot.godot_check,
        ),
        Tool(
            name="godot_run",
            description=("Run the real engine on a project on the old box and get the real output: "
                         "action=import (first, once), run (headless; your _ready() prints show up), "
                         "or export (Linux build into build/). Absolute project_dir only. "
                         "A Godot job is not done until this has run clean."),
            parameters={"type": "object",
                        "properties": {"project_dir": {"type": "string"},
                                       "action": {"type": "string",
                                                  "description": "import | run | export (default run)"},
                                       "quit_after": {"type": "integer",
                                                      "description": "frames before quitting on run (default 30)"}},
                        "required": ["project_dir"]},
            run=godot.godot_run,
        ),
        Tool(
            name="worklog",
            description=("What was actually done, and when — one line per working turn, written "
                         "by the harness itself and not editable by you. The same record in every "
                         "chat, so it is the ONLY reliable answer to 'what have you been working "
                         "on'. If something is not in it, you do not know that you did it."),
            parameters={"type": "object",
                        "properties": {"days": {"type": "integer", "description": "how far back (default 14)"},
                                       "limit": {"type": "integer", "description": "how many entries (default 12)"}},
                        "required": []},
            run=lambda days=14, limit=12: worklog.recent(limit=limit, days=days),
        ),
        Tool(
            name="whereami",
            description=("Where you are standing and what you can actually reach: the workspace "
                         "folder, every project under it (newest first, with its notes file), "
                         "whether the old box and its mounts are live, which of your tools reach "
                         "outside this machine, and what you cannot do at all. Read at call time, "
                         "never remembered. Call it before answering any question about what a "
                         "project IS or what state it is in — you have no memory of other chats, "
                         "so anything you 'recall' is invented."),
            parameters={"type": "object", "properties": {}, "required": []},
            run=lambda: whereami.whereami(str(ws.root)),
        ),
        Tool(
            name="godot_verify",
            description=("ONE verdict on a Godot project, from the machine rather than from "
                         "you: the habit lint and the API-name check on every uncommitted .gd, "
                         "the engine's parser on each, EVERY yardstick in tests/, and — when a "
                         "yardstick fails and one file is uncommitted — godot_bisect, run for "
                         "you. Comes back GREEN, AMBER or RED with the facts. The whole sweep "
                         "costs a few seconds, so run it whenever you want to know where you "
                         "stand; it also runs by itself at the end of any turn that wrote "
                         "GDScript. Absolute project_dir."),
            parameters={"type": "object",
                        "properties": {"project_dir": {"type": "string"},
                                       "timeout": {"type": "integer",
                                                   "description": "seconds for the whole sweep (default 300)"}},
                        "required": ["project_dir"]},
            run=godot.godot_verify,
        ),
        Tool(
            name="godot_bisect",
            description=("Which of your uncommitted edits broke a yardstick? It takes the "
                         "committed version of the changed .gd file as the baseline, replays "
                         "your working-tree changes ONE HUNK AT A TIME, and runs the real test "
                         "after each — then names the exact lines that flip it. No guessing, and "
                         "your file is restored whatever happens. Use it instead of theorising "
                         "about which change caused a regression. Absolute project_dir; test is "
                         "a name (world, actor, viewport); script_path narrows it when several "
                         "files changed."),
            parameters={"type": "object",
                        "properties": {"project_dir": {"type": "string"},
                                       "test": {"type": "string",
                                                "description": "name only: intent | playbook | harness | world | actor | camera | viewport | play"},
                                       "script_path": {"type": "string",
                                                       "description": "optional; the one .gd file to bisect"},
                                       "timeout": {"type": "integer",
                                                   "description": "seconds per test run (default 150)"}},
                        "required": ["project_dir", "test"]},
            run=godot.godot_bisect,
        ),
        Tool(
            name="godot_test",
            description=("Run one yardstick of a Godot project on the old box — tests/<test>_test.gd, "
                         "a headless SceneTree script that prints a PASS n / n line — and get a "
                         "reviewer's report: the PASS line, script errors grouped by message with "
                         "the site, and the first failing cases with expected/got. A port is done "
                         "when this prints FAIL 0 and you paste the PASS line. Absolute project_dir."),
            parameters={"type": "object",
                        "properties": {"project_dir": {"type": "string"},
                                       "test": {"type": "string",
                                                "description": "name only: intent | register | playbook | nav | harness"},
                                       "timeout": {"type": "integer",
                                                   "description": "seconds before the run is killed (default 120)"}},
                        "required": ["project_dir", "test"]},
            run=godot.godot_test,
        ),
        Tool(
            name="machine_state",
            description=("What hardware and software this house actually has, plus RAM, "
                         "swap, GPU and disk right now on both boxes. Read this before "
                         "starting anything heavy, or when you need a real spec instead "
                         "of a guess — never ask him for numbers you can look up."),
            parameters={"type": "object",
                        "properties": {
                            "live": {"type": "boolean",
                                     "description": "include the live snapshot (default true)"},
                            "box": {"type": "string",
                                    "description": "both | void | old"}},
                        "required": []},
            run=house.machine_state,
        ),
        Tool(
            name="list_my_tools",
            description="The tools you have made: which are proven, and which are staged and failing.",
            parameters={"type": "object", "properties": {}},
            run=owntools.list_my_tools,
        ),
        Tool(
            name="remove_tool",
            description="Take one of your own tools off the shelf for good.",
            parameters={"type": "object",
                        "properties": {"name": {"type": "string"}},
                        "required": ["name"]},
            run=owntools.remove_tool,
        ),
        Tool(
            name="business_framework",
            description=(
                "Structured thinking scaffolds — the JUDGMENT half of hard problems "
                "(not math). Returns a template you fill in and reason through out "
                "loud. name is one of: debug (BUG HUNT — the ordered checklist for finding "
                "a cause: when did it last work and what changed at that boundary, treat the "
                "project's own explanation as a claim, list candidates and disprove the "
                "cheapest first, check rules at their primary source; reach for this on any "
                "\"it doesn't work and nobody knows why\") · opportunity (the opportunity canvas — structure any "
                "money idea: edge, why-not-arbitraged, EV, risk of ruin, what kills it) · "
                "skeptic (red-team a 'pattern' to KILL it before trusting it — sample size, "
                "overfitting, costs, already-priced-in) · business_model_canvas · swot · "
                "positioning · lean_validation. Reach for `opportunity` + `skeptic` whenever "
                "the user floats a way to make money: structure it, then try to destroy it, "
                "and report where it fails — the honest filter, not a hype machine."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string",
                             "enum": ["debug", "opportunity", "skeptic",
                                      "business_model_canvas", "swot",
                                      "positioning", "lean_validation"]},
                },
                "required": ["name"],
            },
            run=lambda name: frameworks.get(name),
        ),
        Tool(
            name="verify_shelf",
            description=(
                "The immune system for your forever-stores: re-run every sim's SELFTEST "
                "and integrity-check every dataset RIGHT NOW. A sim that no longer "
                "reproduces its known answer gets demoted from ✓ to ⚠ on the spot; "
                "corrupt or orphaned files get flagged. Run this whenever a turn felt "
                "off (hiccups, aborts, weird results) before trusting or building on "
                "the shelf — and any time the user asks 'is the shelf healthy?'. "
                "Costs nothing, catches poison."
            ),
            parameters={"type": "object", "properties": {}},
            run=lambda: sims.verify_shelf() + "\n\n" + datasets.verify_shelf(),
        ),
        Tool(
            name="build_sim",
            description=(
                "Write a NEW simulation and save it to your growing sim library — for "
                "anything DETERMINISTIC you'd otherwise have to reason out and get shaky on "
                "(physics, math, engineering). You write Python; pass the whole file as "
                "`code`. Required shape:\n"
                "  META = {\"name\": \"...\", \"description\": \"one line\", \"why\": \"why you built it\"}\n"
                "  def run(params):    # params is a dict of inputs\n"
                "      ...             # return a dict of results (numbers + short labels)\n"
                "  SELFTEST = {\"params\": {...}, \"expect\": {...}, \"tol\": 0.005}\n"
                "SELFTEST is a case whose answer you ALREADY KNOW — the sim only earns the "
                "✓ 'validated' mark if run(SELFTEST['params']) reproduces `expect` within "
                "`tol`. Without it, it saves but is flagged EXPERIMENTAL (numbers not "
                "trusted). Two rules make that ✓ actually mean something: (1) get `expect` "
                "from an INDEPENDENT source — a textbook, a worked example, an authoritative "
                "reference — NOT a number you worked out in your own head, or the sim just "
                "inherits your arithmetic slip and the test proves nothing. (2) Keep `tol` "
                "TIGHT — 0.005 (0.5%) or less for an exact formula; only loosen it if the "
                "known answer is itself rounded, and say so. A loose tolerance rubber-stamps "
                "a subtly-wrong sim. numpy, scipy (optimize / integrate / linalg / stats), "
                "sympy (symbolic solving), pandas, scikit-learn, and networkx are ALL "
                "available — reach for them to build genuinely complex solvers (ODEs, "
                "optimization, root-finding, regression, symbolic algebra, graph/network "
                "models), not just arithmetic. Then use run_sim to run it. Build "
                "the sim instead of doing the arithmetic yourself — that's the whole point."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string",
                             "description": "short name: letters, numbers, underscores"},
                    "code": {"type": "string",
                             "description": "the full sim file — META + run(params) + SELFTEST"},
                },
                "required": ["name", "code"],
            },
            run=lambda name, code: sims.save_sim(name, code),
        ),
        Tool(
            name="run_sim",
            description="Run a sim from your library with real inputs and get the numbers "
                        "back. params is a dict matching what the sim's run() expects. The "
                        "result is tagged validated ✓ or EXPERIMENTAL ⚠. Reason FROM these "
                        "numbers — don't re-derive them in your head.",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "params": {"type": "object",
                               "description": "inputs for the sim, e.g. {\"power_kw\": 200}"},
                },
                "required": ["name"],
            },
            run=lambda name, params=None: sims.run_sim(name, params),
        ),
        Tool(
            name="list_sims",
            description="List every sim on your shelf — name, what it models, why you built "
                        "it, and whether it's validated (✓) or experimental (⚠). Check here "
                        "before building a new one; you may already have it.",
            parameters={"type": "object", "properties": {}},
            run=lambda: sims.list_sims(),
        ),
        Tool(
            name="read_sim",
            description="Show a sim's source — to check its equations or improve it (rebuild "
                        "with build_sim under the same name to update it).",
            parameters={
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
            run=lambda name: sims.read_sim(name),
        ),
        Tool(
            name="build_dataset",
            description=(
                "Save cited real-world reference DATA to your dataset shelf — the fuel your "
                "sims run on (material properties, physical constants, empirical figures). "
                "Gather the values first (web_search/fetch_url), then save the curated table. "
                "TRUST RULE: one source isn't fact. Pass `sources` as a LIST, and a dataset is "
                "only marked ✓ CORROBORATED with TWO OR MORE INDEPENDENT sources that agree — "
                "two sites both copying the same origin (or the same wiki) do NOT count. With "
                "one source it saves but is flagged ⚠ SINGLE-SOURCE / provisional; say so when "
                "you use it. Cross-check before you call something fact. A sim pulls it with "
                "dataset('name'). Kept forever; only a query's result enters your context."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "data": {"type": "object",
                             "description": "the values, e.g. {\"tungsten\":{\"melting_k\":3695}}"},
                    "sources": {"type": "array", "items": {"type": "string"},
                                "description": "REQUIRED — the independent sources these numbers "
                                               "came from; 2+ that agree to be fact-grade"},
                    "description": {"type": "string"},
                },
                "required": ["name", "data", "sources"],
            },
            run=lambda name, data, sources, description="":
                datasets.save_dataset(name, data, sources, description),
        ),
        Tool(
            name="query_dataset",
            description="Look up cited data from a dataset — a specific key, or the whole "
                        "table. Always returns its source so you can trust and re-check it. "
                        "Reason FROM these values; feed them to a sim rather than recalling "
                        "numbers from memory.",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "key": {"type": "string", "description": "optional — a single entry to fetch"},
                },
                "required": ["name"],
            },
            run=lambda name, key=None: datasets.query_dataset(name, key),
        ),
        Tool(
            name="list_datasets",
            description="List your dataset shelf — name, what it holds, entry count, and its "
                        "cited source. Check here before gathering data you may already have.",
            parameters={"type": "object", "properties": {}},
            run=lambda: datasets.list_datasets(),
        ),
        Tool(
            name="data_ops",
            description="One-call versions of everyday data chores — use instead of "
                        "writing throwaway code or doing them in your head. Items go in "
                        "`text`, one per line. Operations: 'sort' (numeric if all numbers, "
                        "else alphabetical; flags: reverse, unique), 'dedupe' (order kept), "
                        "'count' (frequency table), 'diff' (`text` vs `second_text`), "
                        "'stats' (numbers -> count/sum/min/max/mean/median/stdev), "
                        "'case' (convert identifiers; style: snake/kebab/constant/camel/pascal), "
                        "'json_check' (validate + pretty-print, pinpoints errors), "
                        "'regex' (test `pattern` against `text`, shows matches). "
                        "For bespoke algorithms beyond these, use compute.",
            parameters={
                "type": "object",
                "properties": {
                    "operation": {"type": "string",
                                  "enum": ["sort", "dedupe", "count", "diff",
                                           "stats", "case", "json_check", "regex"]},
                    "text": {"type": "string",
                             "description": "The items/text to operate on, one item per line"},
                    "second_text": {"type": "string",
                                    "description": "Second list, for diff"},
                    "pattern": {"type": "string",
                                "description": "Regular expression, for regex"},
                    "style": {"type": "string",
                              "enum": ["snake", "kebab", "constant", "camel", "pascal"]},
                    "reverse": {"type": "boolean"},
                    "unique": {"type": "boolean"},
                },
                "required": ["operation"],
            },
            run=data_ops,
        ),
        Tool(
            name="date_calc",
            description="Exact calendar math — never work out dates in your head. "
                        "Operations: 'today' (current date + weekday), "
                        "'weekday' (of `date`), 'diff' (`date` to `second_date`, "
                        "or to today if omitted), 'add' (`date` + `days`, negative ok). "
                        "Dates are ISO format: 2026-08-12.",
            parameters={
                "type": "object",
                "properties": {
                    "operation": {"type": "string",
                                  "enum": ["today", "weekday", "diff", "add"]},
                    "date": {"type": "string"},
                    "second_date": {"type": "string"},
                    "days": {"type": "integer"},
                },
                "required": ["operation"],
            },
            run=date_calc,
        ),
        Tool(
            name="syntax_check",
            description="Verify that code PARSES before writing it to a file or "
                        "claiming it works — in any supported language, without "
                        "executing it. Pass the language and the code; returns "
                        "SYNTAX OK or the exact parse error with line numbers. "
                        "Supported here: python, javascript, bash, c, cpp, perl, "
                        "json, yaml. If a language isn't supported, it says so — "
                        "then be honest that the syntax is unverified.",
            parameters={
                "type": "object",
                "properties": {
                    "language": {"type": "string"},
                    "code": {"type": "string"},
                },
                "required": ["language", "code"],
            },
            run=syntax_check,
        ),
        Tool(
            name="text_stats",
            description="Exact prose statistics for a draft — use instead of eyeballing. "
                        "Pass the text in `text`; returns word/sentence/paragraph counts, "
                        "reading time, dialogue share, overused words (3+ repeats), and "
                        "the longest sentence. Read the file first if it's on disk.",
            parameters={
                "type": "object",
                "properties": {
                    "text": {"type": "string",
                             "description": "The draft text to analyze"},
                },
                "required": ["text"],
            },
            run=text_stats,
        ),
        Tool(
            name="ai_tells",
            description="Crossword-check for prose: measures how machine-flavored a "
                        "passage reads — stiff uniform sentence rhythm, cliche/AI-tell "
                        "phrases (delve, tapestry, moreover...), em-dash/semicolon "
                        "overuse, repeated openers. Returns a 0-100 machine-flavor score "
                        "and what to fix. Deterministic, not an online AI detector, but "
                        "measures the same fingerprints — so fixing what it flags is "
                        "editing for voice. Pass prose in `text`.",
            parameters={
                "type": "object",
                "properties": {
                    "text": {"type": "string",
                             "description": "The prose to check for machine flavor"},
                },
                "required": ["text"],
            },
            run=ai_tells,
        ),
        Tool(
            name="name_check",
            description="Canon guard: scan every .md/.txt file in the workspace for a "
                        "character/place name, reporting exact uses AND near-miss "
                        "spellings with file:line locations. A near-miss is usually a "
                        "typo about to fork into a second character — run this before "
                        "trusting that a name is spelled consistently.",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string",
                             "description": "The name to check, letters only"},
                    "max_distance": {"type": "integer",
                                     "description": "How many letters may differ (1-3, default 1)"},
                },
                "required": ["name"],
            },
            run=guard(lambda name, max_distance=1:
                      name_check(str(ws.root), name, max_distance)),
        ),
        Tool(
            name="format_code",
            description="Auto-format a file with prettier (js, jsx, ts, json, css, "
                        "html, md). Cleans up indentation, quotes, semicolons, and "
                        "spacing so the file is tidy and consistent. Rewrites the file "
                        "in place. Use after writing JS/CSS/JSON to make it neat.",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
            run=guard(lambda path: _format_code(ws, path)),
            needs_permission=True,
            summarize=lambda a: f"format {a.get('path', '')}",
        ),
        Tool(
            name="generate_image",
            description='Make a picture on the render box and save it in the workspace. Presets: reference (THE WORKHORSE: photographic, ~7 s, pass 1-3 pictures in references to keep a face/place/clothes or continue a picture), sketch (rough, 15 s), schnell (fast photographic people), real (slow Qwen flagship ~5 min, only when the best still is asked for), masterpiece (text/signs/layouts, ~5 min), edit (slow Qwen edit, ~5 min). LOOKS, when a picture should not look like a stock photo: painting (flat painted illustration with brushwork, ~40 s), chroma (takes its style from your wording, e.g. "a 1960s pulp western paperback cover, gouache", ~2-3 min), technicolor (old Technicolor film still, ~5 min). For a specific pose: extract_pose, then reference with [skeleton, character]. Then look_at_image the result.',
            parameters={
                "type": "object",
                "properties": {
                    "prompt": {"type": "string",
                               "description": "Vivid description of the image to make"},
                    "filename": {"type": "string",
                                 "description": "Optional output name; defaults to a slug"},
                    "preset": {"type": "string",
                               "description": "reference | sketch | schnell | masterpiece | real | edit | painting | chroma | technicolor (default sketch; reference for anything with a character)"},
                    "control_image": {"type": "string",
                                      "description": "Optional picture to follow (pose/depth/edges); experimental"},
                    "control_type": {"type": "string", "enum": ["pose", "depth", "edges"],
                                     "description": "What to take from control_image (default pose)"},
                    "control_strength": {"type": "number", "description": "0-1, how strictly to follow it (default 0.8)"},
                    "references": {"type": "array", "items": {"type": "string"},
                                   "description": "Images to work from"},
                    "seed": {"type": "integer",
                             "description": "Optional seed for a repeatable image"},
                    "steps": {"type": "integer",
                              "description": "Optional override of the preset's step count"},
                    "width": {"type": "integer", "description": "Exact width in pixels (any size, snapped to 16)"},
                    "height": {"type": "integer", "description": "Exact height in pixels"},
                    "aspect": {"type": "string", "description": "Shape instead of exact pixels: '16:9', '9:16', '1:1', '2.39:1', 'phone'... (default: the first reference's shape, else square)"},
                    "size": {"type": "integer", "description": "Long edge in pixels when using aspect (default 1024)"},
                    "loras": {"type": "array", "items": {"type": "string"}, "description": "Installed LoRAs to add, 'name' or 'name:strength' (lora_list shows them; reference takes klein LoRAs, real/edit/masterpiece take qwen ones)"},
                },
                "required": ["prompt"],
            },
            run=guard(lambda prompt, filename="", preset="", references=None, seed=None, steps=None,
                             control_image="", control_type="pose", control_strength=0.8,
                             width=None, height=None, aspect="", size=None, loras=None:
                      _generate_image(str(ws.root), prompt, filename, preset, references,
                                      seed, steps, control_image=control_image,
                                      control_type=control_type, control_strength=control_strength,
                                      width=width, height=height, aspect=aspect, size=size, loras=loras)),
            needs_permission=True,
            summarize=lambda a: f"generate image: {a.get('prompt', '')[:60]}",
        ),
        Tool(
            name="generate_video",
            description='Make a clip on the render box. Up to 8 s at full size (~25 s per second); 9-60 s makes a small anchored DRAFT for judging motion and story, then finish_video makes it sharp. Optional `image` becomes the first frame. Describe motion and camera.',
            parameters={
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "What happens in the clip — subject, motion, camera"},
                    "image": {"type": "string", "description": "Optional workspace path of a still to animate (first frame)"},
                    "seconds": {"type": "number", "description": "Seconds: 2-8 full size, 9-60 draft (default 5)"},
                    "filename": {"type": "string", "description": "Optional output name; defaults to a slug"},
                    "seed": {"type": "integer", "description": "Optional seed for a repeatable clip"},
                    "aspect": {"type": "string", "description": "Shape: '16:9', '9:16', '1:1'... (default: the start image's shape, else 16:9)"},
                    "loras": {"type": "array", "items": {"type": "string"}, "description": "Installed wan14b LoRAs to add, 'name' or 'name:strength' (lora_list). With LoRAs a clip always takes the draft path"},
                    "detail": {"type": "string", "enum": ["draft", "fine"], "description": "draft (default) = 4 sampling steps, fast, for judging motion; fine = 8 steps, more detail and steadier motion, about twice the time"},
                    "lock": {"type": "string", "enum": ["scene", "frame", "none"],
                             "description": "Long takes only. scene (default) = camera and room held by the opening frame's depth, the character free; frame = everything held, for a seated/still character; none = free-running (drifts)"},
                    "width": {"type": "integer", "description": "Exact width in pixels (snapped to 16)"},
                    "height": {"type": "integer", "description": "Exact height in pixels"},
                    "quality": {"type": "string", "enum": ["fast", "best"],
                                "description": "fast (default) or best (~4x slower)"},
                },
                "required": ["prompt"],
            },
            run=guard(lambda prompt, image="", seconds=5, filename="", seed=None, quality="fast", width=None, height=None, aspect="", lock="scene", loras=None, detail="draft":
                      _generate_video(str(ws.root), prompt, image, seconds, filename, seed, quality, width=width, height=height, aspect=aspect, lock=lock, loras=loras, detail=detail)),
            needs_permission=True,
            summarize=lambda a: f"generate video: {a.get('prompt', '')[:60]}",
        ),
        Tool(
            name="cast_video",
            description="Put a video on the TV in another room. It converts the file first when the TV can't read it — that decoder only takes H.264 with AAC audio in an MP4, and nearly every rip carries a Dolby track it refuses — then serves it from this machine and starts it. If the picture stutters, the file is too big for the link: set fit_kbps to make the stream smaller. Do NOT go looking for a different machine to serve it from; that adds a hop and makes it worse.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Workspace path of the video to play"},
                    "fit_kbps": {"type": "integer", "description": "Cap the stream, e.g. 2500, when the picture stutters over wifi"},
                },
                "required": ["path"],
            },
            run=guard(lambda path, fit_kbps=None: cast.play(path, fit_kbps=fit_kbps, root=str(ws.root))),
            needs_permission=True,
            always_ask=True,
            summarize=lambda a: f"play on the TV: {a.get('path', '')}",
        ),
        Tool(
            name="cast_control",
            description="Pause, resume, stop, or jump within what's on the TV. seek takes seconds from the start and lands there, because the share answers byte-range requests — a plain file server cannot, and then the TV quietly restarts from zero instead of moving.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["pause", "resume", "stop", "seek"],
                               "description": "What to do to the TV"},
                    "seconds": {"type": "number", "description": "For seek: position in seconds from the start"},
                },
                "required": ["action"],
            },
            run=lambda action, seconds=None: (
                cast.seek(seconds) if action == "seek" and seconds is not None
                else "Error: seek needs `seconds`" if action == "seek"
                else cast.pause() if action == "pause"
                else cast.resume() if action == "resume"
                else cast.stop() if action == "stop"
                else f"Error: unknown action {action!r}"),
            needs_permission=True,
            summarize=lambda a: f"TV: {a.get('action', '')}",
        ),
        Tool(
            name="cast_status",
            description="What the TV is playing and how far in. Free to call — check it instead of assuming something started.",
            parameters={"type": "object", "properties": {}},
            run=lambda: cast.status(),
        ),
        Tool(
            name="storyboard",
            description='Plan a shot as stills from one hero picture: one keyframe per camera position you describe, same character and place in every frame. Show them for approval before story_video.',
            parameters={"type": "object",
                        "properties": {"hero": {"type": "string", "description": "Workspace path of the hero picture"},
                                       "shots": {"type": "array", "items": {"type": "string"}, "description": "2-8 shots, in order"},
                                       "name": {"type": "string", "description": "Optional folder name for the keyframes"},
                                       "aspect": {"type": "string", "description": "Shape of the keyframes (default: the hero's shape)"},
                                       "size": {"type": "integer", "description": "Long edge of the keyframes (default 768)"},
                                       "loras": {"type": "array", "items": {"type": "string"}, "description": "Installed klein LoRAs to add, 'name' or 'name:strength'"},
                                       "seed": {"type": "integer", "description": "Optional seed"}},
                        "required": ["hero", "shots"]},
            run=guard(lambda hero, shots, name="", seed=None, aspect="", size=None, loras=None: _storyboard(str(ws.root), hero, shots, name, seed, aspect=aspect, size=size, loras=loras)),
            needs_permission=True,
            summarize=lambda a: f"storyboard: {len(a.get('shots') or [])} shots from {a.get('hero', '')}",
        ),
        Tool(
            name="story_video",
            description='Fill approved keyframes into a small draft: each pair pinned at both ends, the hero holding identity across the joins. Optional `camera` note per segment. `upscale=true` only after the user approves: climbs it small-to-big (two refine doublings + frame doubling).',
            parameters={"type": "object",
                        "properties": {"keyframes": {"type": "array", "items": {"type": "string"}, "description": "Approved keyframes, in order"},
                                       "hero": {"type": "string", "description": "Workspace path of the hero picture"},
                                       "prompt": {"type": "string", "description": "What happens across the shot"},
                                       "camera": {"type": "array", "items": {"type": "string"}, "description": "Camera move per segment"},
                                       "upscale": {"type": "boolean", "description": "Climb to full frame after approval"},
                                       "loras": {"type": "array", "items": {"type": "string"}, "description": "Installed wan14b LoRAs for the draft, 'name' or 'name:strength'"},
                                       "detail": {"type": "string", "enum": ["draft", "fine"], "description": "draft (default) = 4 steps, fast; fine = 8 steps, more detail, about twice the time"},
                                       "filename": {"type": "string", "description": "Optional output name"},
                                       "seed": {"type": "integer", "description": "Optional seed"}},
                        "required": ["keyframes", "hero", "prompt"]},
            run=guard(lambda keyframes, hero, prompt, camera=None, upscale=False, filename="", seed=None, loras=None, detail="draft":
                      _story_video(str(ws.root), keyframes, hero, prompt, filename, camera, bool(upscale), seed, loras=loras, detail=detail)),
            needs_permission=True,
            summarize=lambda a: f"story video: {len(a.get('keyframes') or [])} keyframes",
        ),
        Tool(
            name="finish_video",
            description='Finishing pass for an approved small draft: SeedVR2 video super-resolution straight to the full frame (same face, same motion, real detail) then frame doubling. Give the same `prompt` the draft used. About 1 min per second of draft.',
            parameters={"type": "object",
                        "properties": {"video": {"type": "string", "description": "The draft video"},
                                       "prompt": {"type": "string", "description": "The draft's prompt"},
                                       "filename": {"type": "string", "description": "Optional output name"},
                                       "seed": {"type": "integer", "description": "Optional seed"}},
                        "required": ["video", "prompt"]},
            run=guard(lambda video, prompt, filename="", seed=None: _finish_video(str(ws.root), video, prompt, filename, seed)),
            needs_permission=True,
            summarize=lambda a: f"finish video: {a.get('video', '')}",
        ),
        Tool(
            name="lora_search",
            description="Find LoRAs on Civitai for one of our model families (wan14b = video drafts, klein = stills, qwen = slow stills, wan22 = Wan 2.2 LoRAs that usually work on our 14B). Shows version_id, size, license and trigger words. Adult results need the Civitai key in config.",
            parameters={"type": "object",
                        "properties": {"query": {"type": "string", "description": "What you're after: 'realism', 'film grain', 'slow dolly', a style, a subject"},
                                       "family": {"type": "string", "enum": ["wan14b", "wan22", "klein", "qwen"], "description": "Which model it must fit (default wan14b)"},
                                       "nsfw": {"type": "boolean", "description": "true = adult only, false = safe only, omit = both"},
                                       "limit": {"type": "integer", "description": "How many (default 10)"}},
                        "required": ["query"]},
            run=guard(lambda query, family="wan14b", nsfw=None, limit=10: _lora_search(query, family, nsfw, limit)),
            needs_permission=False,
            summarize=lambda a: f"lora search: {a.get('query', '')[:50]}",
        ),
        Tool(
            name="lora_install",
            description="Download a LoRA from Civitai (by version_id from lora_search) onto the render box, link it into ComfyUI and record it in the manifest with its license. 300-700 MB, about a minute. Then use it via loras=[...] on generate_video / story_video / generate_image / storyboard.",
            parameters={"type": "object",
                        "properties": {"version_id": {"type": "integer", "description": "The version_id from lora_search"},
                                       "family": {"type": "string", "enum": ["wan14b", "wan22", "klein", "qwen"], "description": "Override the detected family only if you know better"},
                                       "name": {"type": "string", "description": "Optional short name to call it by"},
                                       "strength": {"type": "number", "description": "Default strength when used (0-1.5; the author's note usually says)"}},
                        "required": ["version_id"]},
            run=guard(lambda version_id, family="", name="", strength=None: _lora_install(version_id, family, name, strength)),
            needs_permission=True,
            summarize=lambda a: f"install LoRA {a.get('version_id', '')}",
        ),
        Tool(
            name="lora_list",
            description="What LoRAs are installed, per family, with strengths, licenses and trigger words — the manifest.",
            parameters={"type": "object", "properties": {"family": {"type": "string", "description": "Optional filter: wan14b | wan22 | klein | qwen"}}},
            run=guard(lambda family="": _lora_list(family)),
            needs_permission=False,
            summarize=lambda a: "list LoRAs",
        ),
        Tool(
            name="lora_remove",
            description="Delete an installed LoRA from the render box and the manifest (built-in ones stay).",
            parameters={"type": "object", "properties": {"name": {"type": "string", "description": "Its name from lora_list"}}, "required": ["name"]},
            run=guard(lambda name: _lora_remove(name)),
            needs_permission=True,
            summarize=lambda a: f"remove LoRA {a.get('name', '')}",
        ),
        Tool(
            name="extract_pose",
            description="Turn any picture or video frame in the workspace into a pose skeleton "
                        "(stick figure on black, ~10 s). Feed that skeleton to generate_image "
                        "preset 'edit' as the first reference, with the character as the second, "
                        "to put that character in that pose.",
            parameters={"type": "object",
                        "properties": {"image": {"type": "string", "description": "Workspace path of the picture to read the pose from"},
                                       "filename": {"type": "string", "description": "Optional output name (.png)"}},
                        "required": ["image"]},
            run=guard(lambda image, filename="": _extract_pose(str(ws.root), image, filename)),
            needs_permission=False,
            summarize=lambda a: f"extract pose from {a.get('image', '')}",
        ),
        Tool(
            name="restyle_video",
            description="Change the look of a workspace video: a `prompt` re-paints content and era while keeping motion and framing (needs a source with structure; use control='edges' for flat/sky shots), a `stock` (16mm, super8, vhs, noir) lays a film finish over it in seconds, alone or after. Optional `reference_image` pins the look.",
            parameters={
                "type": "object",
                "properties": {
                    "video": {"type": "string", "description": "Workspace path of the source video"},
                    "prompt": {"type": "string", "description": "The new look"},
                    "reference_image": {"type": "string", "description": "Optional workspace path of a still that shows the look"},
                    "control": {"type": "string", "enum": ["depth", "edges", "pose"], "description": "depth (default), edges, pose"},
                    "strength": {"type": "number", "description": "0-1 (default 1)"},
                    "start": {"type": "number", "description": "Seconds into the source to begin (default 0)"},
                    "seconds": {"type": "number", "description": "Seconds to restyle (default all)"},
                    "filename": {"type": "string", "description": "Optional output name"},
                    "seed": {"type": "integer", "description": "Optional seed"},
                    "stock": {"type": "string", "enum": ["16mm", "super8", "vhs", "noir"],
                              "description": "Film finish"},
                },
                "required": ["video"],
            },
            run=guard(lambda video, prompt="", reference_image="", control="depth", strength=1.0, start=0.0, seconds=None, filename="", seed=None, stock="":
                      _restyle_video(str(ws.root), video, prompt, reference_image, control, strength, start, seconds, filename, seed, stock)),
            needs_permission=True,
            summarize=lambda a: f"restyle video: {a.get('prompt', '')[:60]}",
        ),
        Tool(
            name="recall",
            description="Search every past conversation you and the user have "
                        "had — your mid-term memory. Use it when the user "
                        "mentions something said or decided before that you "
                        "can't see in the current conversation, BEFORE "
                        "guessing or asking them to repeat it. Returns "
                        "verbatim snippets with date, folder, and who said "
                        "it. Query with a few concrete words (names, "
                        "things, decisions), not full sentences.",
            parameters={
                "type": "object",
                "properties": {"query": {"type": "string",
                                         "description": "A few concrete words to look for"}},
                "required": ["query"],
            },
            run=lambda query: recall_search(query, workspace=str(ws.root)),
        ),
    ]
    # Her OWN tools — written, proven and shelved by her. They ride the belt
    # like any other, so a tool she made last week is simply there today.
    try:
        _own, _own_notes = owntools.load_own(ws)
        _built.extend(_own)
    except Exception:
        pass

    # Everything outside the mode's core set stays reachable through the
    # index rather than riding along on every request. Registered here so
    # find_tools/load_tools can resolve a name to a real tool.
    _INDEX_REGISTRY.clear()
    # The index must not contain the tools that OPERATE it: find_tools' own
    # description carries example phrases ("search my email", "design a
    # bracket"), so it matched those queries and returned itself instead of the
    # tool being asked for.
    _META = {"find_tools", "load_tools"}
    # Every tool is on her belt now, so the index is no longer a hiding place —
    # it is a searchable catalogue of what she already carries. Registering all
    # of them also fixes a stale exclusion: it filtered by _CORE (27) while the
    # belt was _ALL (35), so eight tools were simultaneously always-loaded AND
    # offered by find_tools as if they had to be fetched.
    _INDEX_REGISTRY.update({t.name: t for t in _built if t.name not in _META})
    return _built

def _friday(kind: str, text: str) -> str:
    """Friday (127.0.0.1:8097, ~/aidojo/shared/friday): Merge's comms assistant does the small job."""
    import json as _j, urllib.request as _u
    try:
        req = _u.Request("http://127.0.0.1:8097/merge", data=_j.dumps({"kind": kind, "text": text}).encode(),
                         headers={"content-type": "application/json"})
        with _u.urlopen(req, timeout=15) as r:
            return _j.load(r).get("reply") or "Friday didn't say."
    except Exception as e:
        return f"Friday isn't running ({e.__class__.__name__}); tell him yourself in your reply."
