#!/usr/bin/env python3
"""AI fixer for the tiann/KernelSU sync into this non-GKI branch.

The sync workflow applies tiann's changes since the last sync as one change.
When that leaves conflicts, or tiann changed the kernel side, this script asks
an OpenAI-compatible chat API to finish the job:

1. Resolve every conflict hunk. Each hunk is shown in diff3 form (this
   branch, tiann at the last sync, tiann now) together with tiann's change to
   the file and the commits behind it.
2. Run the checks: no conflict markers, .github/scripts/compile-test.sh
   (KernelSU builds into the test kernel) and .github/scripts/check-uapi.py
   (the kernel's UAPI copy and ioctl table match uapi/). Ask for
   search/replace edits to kernel/ files until they pass.

It never writes .github/, build files, shell scripts, kernel/setup.sh or
kernel/manager/apk_sign.c (the manager signature check). A conflict in one of
those is settled by keeping this branch's version, and listed in the notes
for a person to look at.

Configuration (environment):
  AI_API_KEY   key for the API, sent only to AI_API_URL
  AI_API_URL   chat completions URL, e.g. https://host/v1/chat/completions
  AI_MODEL     model name, or several separated by commas, tried in order
  SYNC_BASE    tiann commit taken in by the last sync
  SYNC_UPSTREAM  tiann commit being taken in now
  AI_NOTES     where to write notes in Vietnamese for the sync issue
  KEPT_DELETED_FILE  list of tiann-changed files this branch keeps deleted
  AI_MAX_ROUNDS, AI_HTTP_TIMEOUT, AI_MAX_SECONDS, AI_MAX_TOKENS,
  AI_REASONING_EFFORT  limits, see below

When the API is overloaded, rate limited or slow, the fixer waits and tries
every model again, until AI_MAX_SECONDS runs out. The models' answers are
written to the log, which helps to see why a sync went the way it did.

Exit codes: 0 finished and checked, 1 the AI could not finish, 2 not
configured, 3 the API gave no usable answer (busy, out of quota, refused).
"""

import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def env_int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


ROOT = Path.cwd().resolve()
BASE = os.environ.get("SYNC_BASE", "").strip()
UPSTREAM = os.environ.get("SYNC_UPSTREAM", "").strip()
NOTES_PATH = os.environ.get("AI_NOTES", "").strip()
KEPT_DELETED_FILE = os.environ.get("KEPT_DELETED_FILE", "").strip()
MAX_ROUNDS = env_int("AI_MAX_ROUNDS", 4)
HTTP_TIMEOUT = env_int("AI_HTTP_TIMEOUT", 420)
MAX_SECONDS = env_int("AI_MAX_SECONDS", 3000)
MAX_TOKENS = env_int("AI_MAX_TOKENS", 32768)
EFFORT = os.environ.get("AI_REASONING_EFFORT", "high").strip()
COMPILE_TIMEOUT = env_int("AI_COMPILE_TIMEOUT", 1800)
BATCH_MAX_HUNKS = 8
BATCH_MAX_CHARS = 60000
CONTEXT_LINES = 30
DIFF_CAP = 12000
LOG_CAP = 20
ERROR_CAP = 6000
SNIPPET_CAP = 16000
INSPECT_LIMIT = 2

# Settled by keeping this branch's version; never written by the AI.
PROTECTED = {"kernel/Makefile", "kernel/setup.sh", "kernel/manager/apk_sign.c"}
BUILD_NAMES = {"Makefile", "Kbuild", "Kconfig", "CMakeLists.txt"}
BUILD_SUFFIXES = (".mk", ".sh", ".bash", ".gradle", ".kts", ".cmake", ".py", ".yml", ".yaml")

MARKER_RE = re.compile(r"^(<{7}|\|{7}|>{7})( |$)", re.M)
SEPARATOR_RE = re.compile(r"^={7}$", re.M)
HUNK_RE = re.compile(
    r"^<{7}(?: [^\n]*)?\n(?P<ours>.*?)"
    r"(?:^\|{7}(?: [^\n]*)?\n(?P<base>.*?))?"
    r"^={7}\n(?P<theirs>.*?)"
    r"^>{7}(?: [^\n]*)?(?:\n|\Z)",
    re.M | re.S,
)
INCLUDE_RE = re.compile(r'^\s*#\s*include\s*[<"]([^>"]+)[>"]', re.M)
# A 429 is a daily quota only when the body says so; rate limits per minute
# come back as 429 too, with a retryDelay to wait out.
DAILY_QUOTA_RE = re.compile(r"per[ _-]?day|insufficient_quota", re.I)
RETRY_DELAY_RE = re.compile(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"')
# Pauses between rounds over all models when every one of them is
# overloaded (HTTP 503), rate limited or timing out; the last one repeats
# until AI_MAX_SECONDS runs out.
ROUND_PAUSES = (30, 60, 120, 180, 300)
# A model that keeps answering 429 is out of quota, whatever the body says.
MAX_429_IN_A_ROW = 4

BRANCH_CONTEXT = """\
The repository is gnadgnaoh/KernelSU, branch nongki: tiann/KernelSU plus
backslashxx's xxKSU work, which runs KernelSU on non-GKI kernels (Linux 3.x to
5.x). It is built into a Linux 4.14 arm64 kernel with CONFIG_KSU=y and
CONFIG_KSU_TAMPER_SYSCALL_TABLE=y. Rules for this branch:
- Keep its non-GKI design: syscall table tampering, LSM and arm64 branch-link
  hooks, kernel/downstream, kernel/infra, kernel/kernel_compat.h, its #if
  kernel version guards and tab indentation.
- kernel/ is a unity build: kernel/ksu.c #includes every .c file, so a new .c
  file has to be added there. kernel/Makefile stays as it is.
- kernel/include/uapi/ is this branch's own copy of uapi/ (tiann has a symlink
  there), with constants as #define. A change to uapi/*.h needs the same change
  there, and every KSU_IOCTL_* needs a row in the ioctl table of
  kernel/supercall/dispatch.c, with the permission check tiann uses.
- KERNEL_SU_UAPI_VERSION must be the same in uapi/supercall.h and
  kernel/include/uapi/supercall.h, or the manager refuses to work. If a change
  raises it, its kernel side has to be ported completely.
- Take tiann's fixes and features where they make sense on a non-GKI kernel,
  adapted to this branch's structure and to old kernel APIs with the compat
  helpers it already has. Leave out what only makes sense on GKI (tracepoint
  hooks, Kbuild/DDK, LKM-only paths).
- Never weaken a permission check, the manager signature check or a SELinux
  rule.
- Files this branch deleted are GKI-only and stay deleted."""

WHOLE_FILE_CHARS = int(os.environ.get("AI_WHOLE_FILE_CHARS", "120000"))

SYSTEM_HUNKS = BRANCH_CONTEXT + """

You are given conflict hunks from applying tiann's latest changes. Each hunk
shows OURS (this branch), BASE (tiann's file at the last sync) and THEIRS
(tiann's file now), so tiann's change is BASE -> THEIRS. For every hunk, write
the text that replaces the whole hunk: OURS with tiann's change carried over
where it belongs, or OURS unchanged when tiann's change does not apply here.
Keep the lines outside the hunk in mind: the Before/After context is not part
of the hunk and must not be repeated. Never output conflict markers.
If carrying tiann's change over also needs changes outside the hunks (for
example in a function this branch has in place of tiann's), make them with
edits to .c and .h files under kernel/, using the whole files given below:
each search text must be copied exactly from outside the hunks and match once.
Set cannot_fix to true only if even that cannot make the port right.
Return only this JSON object:
{"summary": "<1-3 sentences in Vietnamese: what was taken from tiann, what this branch kept>",
 "cannot_fix": false,
 "resolutions": [{"id": 0, "replacement": "<exact text>"}],
 "edits": [{"path": "kernel/...", "search": "exact unique text", "replace": "new text"}]}"""

SYSTEM_FIX = BRANCH_CONTEXT + """

The conflicts are resolved, but the checks below fail. Fix them with minimal
search/replace edits to .c and .h files under kernel/ (never kernel/Makefile,
kernel/setup.sh or kernel/manager/apk_sign.c). Compile errors come from
building kernel/ as drivers/kernelsu/ in the test kernel. A UAPI check failure
means kernel/include/uapi/ or the ioctl table lacks something uapi/ has: port
tiann's kernel side for it (look at tiann's tree with the inspect tools).
Each search text must match exactly once in its file. If it cannot be fixed
safely, set cannot_fix to true.
Return only this JSON object:
{"summary": "<1-3 sentences in Vietnamese>", "cannot_fix": false,
 "edits": [{"path": "kernel/...", "search": "exact unique text", "replace": "new text"}]}
If you need more context first, you may instead return (at most twice):
{"thought": "what is missing", "inspect": [
  {"tool": "read_file", "path": "kernel/...", "ref": "local|upstream|base", "start_line": 1, "end_line": 200},
  {"tool": "search_code", "query": "regex", "path": "kernel/", "ref": "local|upstream"},
  {"tool": "tiann_diff", "path": "kernel/..."}]}
"local" is the working tree, "upstream" tiann's tree now, "base" tiann's tree at
the last sync; tiann_diff shows tiann's change to a path (base -> upstream)."""

notes = {"protected": [], "kept_theirs_deleted": [], "resolved": [], "summaries": [], "rounds": [], "result": ""}


def log(msg):
    print(msg, flush=True)


SECRET_NAME_RE = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|(_|^)(API_?KEY|PRIVATE_KEY|ACCESS_KEY)|_KEY(_ID)?$")


def clean_env():
    """The environment for git and the compile test, without the API key or
    anything else that looks like a credential."""
    return {k: v for k, v in os.environ.items()
            if not k.upper().startswith("AI_") and not SECRET_NAME_RE.search(k.upper())}


ENV = clean_env()


def run(cmd, timeout=None, check=False):
    r = subprocess.run(cmd, cwd=ROOT, env=ENV, text=True, capture_output=True, timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed: {r.stderr.strip()[:500]}")
    return r


def git(*args, check=True):
    return run(["git", *args], check=check)


def rel_ok(raw):
    """Normalised repository path, or None if it leaves the repository."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    rel = os.path.normpath(raw.strip().replace("\\", "/").lstrip("/")).replace("\\", "/")
    if rel in ("", ".", "..") or rel.startswith("../") or rel == ".git" or rel.startswith(".git/"):
        return None
    full = (ROOT / rel).resolve()
    if not str(full).startswith(str(ROOT) + os.sep):
        return None
    # Not even through a symlink: .git/config holds the checkout's token.
    if full == ROOT / ".git" or str(full).startswith(str(ROOT / ".git") + os.sep):
        return None
    return rel


def is_protected(rel):
    name = rel.rsplit("/", 1)[-1]
    return (rel.startswith(".github/") or rel in PROTECTED or name in BUILD_NAMES
            or name.endswith(BUILD_SUFFIXES))


def fix_target_ok(rel):
    return rel.startswith("kernel/") and rel.endswith((".c", ".h")) and not is_protected(rel)


def content_ok(rel, new_text, old_texts):
    """Refuse text that would pull outside files into the build."""
    if re.search(r"\.incbin\b|__has_embed|#\s*embed\b", new_text):
        return False, "uses .incbin or #embed"
    known = set()
    for t in old_texts:
        known.update(INCLUDE_RE.findall(t or ""))
    for inc in INCLUDE_RE.findall(new_text):
        if inc in known:
            continue
        if inc.startswith(("/", "~")) or ".." in inc.split("/") or ".git" in inc or "proc/" in inc:
            return False, f"includes {inc}"
    return True, ""


def leaves_markers(new_text, inputs):
    """Whether text from the AI still has conflict markers. A bare =======
    line counts only when no input had one: it can be a Markdown underline."""
    if MARKER_RE.search(new_text):
        return True
    return bool(SEPARATOR_RE.search(new_text)) and not any(SEPARATOR_RE.search(t or "") for t in inputs)


def extract_json(text):
    if not isinstance(text, str):
        return None
    s = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", s, re.S | re.I)
    for cand in ([fence.group(1)] if fence else []) + [s]:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    start = s.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(s)):
            ch = s[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(s[start:i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        pass
                    break
        start = s.find("{", start + 1)
    return None


class ApiUnavailable(RuntimeError):
    """The API gave no usable answer: overloaded, rate limited, out of quota
    or refusing the key. This is not the AI failing at the task."""


class Client:
    def __init__(self, key, url, models, started):
        self.key, self.url, self.models, self.started = key, url, models, started
        self.active = None
        self.dead = {}
        self.dropped = {}
        self.calls = self.tokens_in = self.tokens_out = 0
        self.seen_429 = False
        self.in_a_row_429 = {}
        self.problem = ""

    def remaining(self):
        return MAX_SECONDS - (time.monotonic() - self.started)

    def deadline(self):
        if self.remaining() <= 0:
            raise RuntimeError(f"time limit ({MAX_SECONDS}s) reached")

    def label(self, name):
        return f"model #{self.models.index(name) + 1}"

    def payload(self, name, messages):
        dropped = self.dropped.setdefault(name, set())
        payload = {"model": name, "temperature": 0, "messages": messages}
        if MAX_TOKENS > 0 and "max_tokens" not in dropped:
            payload["max_tokens"] = MAX_TOKENS
        if "response_format" not in dropped:
            payload["response_format"] = {"type": "json_object"}
        if EFFORT and "reasoning_effort" not in dropped:
            payload["reasoning_effort"] = EFFORT
        return payload

    def ask_model(self, name, messages):
        """Asks one model once. Returns ("ok", answer), ("retry", seconds) for
        a temporary problem, ("bad", None) for an answer that is not JSON,
        or ("skip", None) when the model cannot take this request."""
        dropped = self.dropped.setdefault(name, set())
        while True:
            self.deadline()
            req = urllib.request.Request(
                self.url, data=json.dumps(self.payload(name, messages)).encode(), method="POST",
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.key}"})
            t0 = time.monotonic()
            log(f"AI: asking {self.label(name)}...")
            try:
                timeout = max(min(30, HTTP_TIMEOUT), min(HTTP_TIMEOUT, self.remaining()))
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                choice = data["choices"][0]
                content = (choice.get("message") or {}).get("content") or ""
                if isinstance(content, list):
                    content = "\n".join(p.get("text", "") for p in content if isinstance(p, dict))
            except urllib.error.HTTPError as e:
                try:
                    body = e.read().decode("utf-8", "replace")[:20000]
                except Exception:  # noqa: BLE001
                    body = ""
                short = " ".join(body.split())[:300]
                code = e.code
                if code == 400:
                    for opt in ("reasoning_effort", "max_tokens", "response_format"):
                        if opt not in dropped and (opt != "max_tokens" or MAX_TOKENS > 0) and (opt != "reasoning_effort" or EFFORT):
                            log(f"AI: HTTP 400 [{short}]; retrying without {opt}")
                            dropped.add(opt)
                            break
                    else:
                        log(f"AI: HTTP 400 [{short}]")
                        self.problem = "HTTP 400"
                        return "skip", None
                    continue
                if code in (401, 403, 404):
                    log(f"AI: HTTP {code} [{short}]; not using {self.label(name)} again")
                    self.dead[name] = f"HTTP {code}"
                    self.problem = f"HTTP {code}"
                    return "skip", None
                if code == 429:
                    self.in_a_row_429[name] = self.in_a_row_429.get(name, 0) + 1
                    if not self.seen_429:
                        self.seen_429 = True
                        log(f"AI: first HTTP 429 in full: {' '.join(body.split())[:2000]}")
                    if DAILY_QUOTA_RE.search(body) or self.in_a_row_429[name] >= MAX_429_IN_A_ROW:
                        log(f"AI: {self.label(name)} is out of quota for today")
                        self.dead[name] = "out of quota for today"
                        self.problem = "HTTP 429 (daily quota)"
                        return "skip", None
                    m = RETRY_DELAY_RE.search(body)
                    hdr = e.headers.get("Retry-After", "") if e.headers else ""
                    wait = float(m.group(1)) if m else float(hdr) if hdr.strip().isdigit() else 30.0
                    log(f"AI: HTTP 429 (rate limit) from {self.label(name)}; it asks to wait {wait:.0f}s")
                    self.problem = "HTTP 429 (rate limit)"
                    return "retry", min(max(wait, 5.0), 120.0)
                log(f"AI: HTTP {code} from {self.label(name)} [{short}]")
                self.problem = f"HTTP {code}"
                return ("retry", 0.0) if code >= 500 or code == 408 else ("skip", None)
            except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError, KeyError, IndexError,
                    TypeError, AttributeError) as e:
                log(f"AI: {self.label(name)} failed after {time.monotonic() - t0:.0f}s: {e}")
                self.problem = f"{type(e).__name__}: {str(e)[:120]}"
                return "retry", 0.0
            self.in_a_row_429[name] = 0
            usage = data.get("usage") or {}
            self.calls += 1
            self.tokens_in += int(usage.get("prompt_tokens") or 0)
            self.tokens_out += int(usage.get("completion_tokens") or 0)
            finish = choice.get("finish_reason")
            log(f"AI: answer in {time.monotonic() - t0:.0f}s (in={usage.get('prompt_tokens')}, "
                f"out={usage.get('completion_tokens')}, finish={finish})")
            log("AI said: " + capped(content, 6000).replace("\n", "\n  | "))
            obj = extract_json(content)
            if obj is None:
                log(f"AI: the answer is not JSON (length {len(content)}, finish={finish})")
                self.problem = "answer was not JSON"
                return "bad", None
            return "ok", obj

    def ask(self, messages):
        bad = {}
        pauses = list(ROUND_PAUSES)
        while True:
            order = ([self.active] if self.active else []) + [m for m in self.models if m != self.active]
            live = [m for m in order if m not in self.dead and bad.get(m, 0) < 2]
            if not live:
                if len(self.dead) == len(self.models):
                    raise ApiUnavailable("no model can be used: " + ", ".join(
                        f"{self.label(m)} {why}" for m, why in self.dead.items()))
                raise RuntimeError(f"no model gave a usable answer ({self.problem})")
            wait = None
            for name in live:
                status, val = self.ask_model(name, messages)
                if status == "ok":
                    self.active = name
                    return val
                if status == "retry":
                    wait = max(wait or 0.0, val)
                else:
                    bad[name] = bad.get(name, 0) + (1 if status == "bad" else 2)
            if wait is None:
                continue
            pause = max(wait, pauses.pop(0) if len(pauses) > 1 else pauses[0])
            if self.remaining() < pause + 120:
                raise ApiUnavailable(f"the API stayed unavailable until the time limit ({self.problem})")
            log(f"AI: no model could answer this round ({self.problem}); trying again in {pause:.0f}s")
            time.sleep(pause)


def capped(text, cap):
    return text if len(text) <= cap else text[:cap] + f"\n... [{len(text) - cap} more characters cut]"


def tiann_diff(rel):
    if not (BASE and UPSTREAM):
        return "(range unknown)"
    out = git("diff", BASE, UPSTREAM, "--", rel, check=False).stdout
    return capped(out, DIFF_CAP) if out.strip() else "(tiann did not change this path)"


def tiann_log(rel=None, limit=LOG_CAP):
    if not (BASE and UPSTREAM):
        return "(range unknown)"
    cmd = ["log", "--no-merges", "--format=%h %s", f"-n{limit}", f"{BASE}..{UPSTREAM}"]
    if rel:
        cmd += ["--", rel]
    return git(*cmd, check=False).stdout.strip() or "(none)"


def unmerged_entries():
    out = git("status", "--porcelain=v1", "-z").stdout
    entries = []
    for item in out.split("\0"):
        if len(item) > 3 and item[:2] in ("DD", "AU", "UD", "UA", "DU", "AA", "UU"):
            entries.append((item[:2], item[3:]))
    return entries


def settle_special_entries():
    """Statuses that are not text conflicts, plus protected files."""
    text_conflicts = []
    for xy, rel in unmerged_entries():
        if xy in ("DU", "DD"):
            git("rm", "-q", "--", rel)
            log(f"  {rel}: deleted on this branch, stays deleted")
        elif xy == "UD":
            git("add", "--", rel)
            notes["kept_theirs_deleted"].append(rel)
            log(f"  {rel}: tiann deleted it, this branch keeps it")
        elif is_protected(rel):
            if git("checkout", "--ours", "--", rel, check=False).returncode != 0:
                git("rm", "-q", "--", rel)
            else:
                git("add", "--", rel)
            notes["protected"].append(rel)
            log(f"  {rel}: protected, kept as this branch has it")
        elif xy in ("AU", "UA"):
            text = (ROOT / rel).read_text(encoding="utf-8", errors="replace") if (ROOT / rel).is_file() else ""
            if MARKER_RE.search(text):
                text_conflicts.append(rel)
            else:
                git("add", "--", rel)
        else:
            text_conflicts.append(rel)
    return text_conflicts


def hunk_payload(gid, rel, idx, count, text, m):
    line_no = text.count("\n", 0, m.start()) + 1
    before = "\n".join(text[:m.start()].splitlines()[-CONTEXT_LINES:])
    after = "\n".join(text[m.end():].splitlines()[:CONTEXT_LINES])
    parts = [f"### Hunk id={gid} | file={rel} (hunk {idx + 1} of {count}, line {line_no})",
             f"Before:\n````\n{before}\n````",
             f"OURS (this branch):\n````\n{m.group('ours')}````"]
    if m.group("base") is not None:
        parts.append(f"BASE (tiann at the last sync):\n````\n{m.group('base')}````")
    parts.append(f"THEIRS (tiann now):\n````\n{m.group('theirs')}````")
    parts.append(f"After:\n````\n{after}\n````")
    return "\n".join(parts) + "\n"


def said_cannot(res):
    return str(res.get("cannot_fix")).strip().lower() in ("true", "1", "yes")


def resolve_conflicts(files, client):
    states, items, extra = {}, [], []
    for rel in files:
        path = ROOT / rel
        if not path.is_file():
            raise RuntimeError(f"{rel} is unmerged but not a regular file")
        git("checkout", "--conflict=diff3", "--", rel, check=False)
        text = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        matches = list(HUNK_RE.finditer(text))
        if not matches:
            if MARKER_RE.search(text):
                raise RuntimeError(f"cannot parse the conflict markers in {rel}")
            git("add", "--", rel)
            continue
        states[rel] = (text, matches)
        for idx, m in enumerate(matches):
            gid = len(items)
            items.append((gid, rel, idx, hunk_payload(gid, rel, idx, len(matches), text, m)))
    if not items:
        return
    batches, cur, size = [], [], 0
    for it in items:
        if cur and (len(cur) >= BATCH_MAX_HUNKS or size + len(it[3]) > BATCH_MAX_CHARS):
            batches.append(cur)
            cur, size = [], 0
        cur.append(it)
        size += len(it[3])
    if cur:
        batches.append(cur)
    log(f"AI: resolving {len(items)} hunk(s) in {len(states)} file(s), {len(batches)} request(s)")
    answers = {}
    for n, batch in enumerate(batches, 1):
        files_here = sorted({it[1] for it in batch})
        context = "\n".join(
            f"### tiann's change to {rel}\nCommits:\n{tiann_log(rel)}\n````diff\n{tiann_diff(rel)}\n````"
            for rel in files_here)
        prompt = (f"## tiann commits being taken in\n{tiann_log(limit=80)}\n\n{context}\n\n"
                  f"## Conflict hunks (request {n} of {len(batches)})\n" + "\n".join(it[3] for it in batch))
        whole, budget = [], WHOLE_FILE_CHARS
        for rel in files_here:
            body = states[rel][0]
            if fix_target_ok(rel) and len(body) <= budget:
                whole.append(f"### This branch's whole {rel}, conflicts marked\n````\n{body}\n````")
                budget -= len(body)
        if whole:
            prompt += "\n\n## Whole files, for edits outside the hunks\n" + "\n".join(whole)
        res = client.ask([{"role": "system", "content": SYSTEM_HUNKS}, {"role": "user", "content": prompt}])
        if said_cannot(res):
            raise RuntimeError(f"the AI could not resolve these hunks: {str(res.get('summary', ''))[:500]}")
        if res.get("summary"):
            notes["summaries"].append(str(res["summary"])[:1000])
        for r in res.get("resolutions") or []:
            if isinstance(r, dict) and isinstance(r.get("id"), int) and isinstance(r.get("replacement"), str):
                answers[r["id"]] = r["replacement"].replace("\r\n", "\n")
        extra += [ed for ed in res.get("edits") or [] if isinstance(ed, dict)]
    for rel, (text, matches) in states.items():
        out, pos = [], 0
        for idx, m in enumerate(matches):
            gid = next(it[0] for it in items if it[1] == rel and it[2] == idx)
            if gid not in answers:
                raise RuntimeError(f"the AI gave no resolution for hunk {gid} in {rel}")
            rep = answers[gid]
            if leaves_markers(rep, [m.group("ours"), m.group("base"), m.group("theirs")]):
                raise RuntimeError(f"the resolution of hunk {gid} in {rel} still has conflict markers")
            ok, why = content_ok(rel, rep, [m.group("ours"), m.group("base"), m.group("theirs")])
            if not ok:
                raise RuntimeError(f"refused the resolution of hunk {gid} in {rel}: {why}")
            if rep and not rep.endswith("\n"):
                rep += "\n"
            out += [text[pos:m.start()], rep]
            pos = m.end()
        out.append(text[pos:])
        (ROOT / rel).write_text("".join(out), encoding="utf-8", newline="\n")
        git("add", "--", rel)
        notes["resolved"].append(f"{rel} ({len(matches)} hunk)")
        log(f"  resolved {rel} ({len(matches)} hunk(s))")
    for ed in extra:
        ok, msg = apply_edit(ed)
        log(f"  {msg} (outside the hunks)")
        if not ok:
            raise RuntimeError(f"could not apply the AI's edit outside the hunks: {msg}")
        notes["resolved"].append(f"{msg} (ngoài vùng xung đột)")


def changed_files():
    out = git("diff", "--cached", "--name-only", "--diff-filter=d", "-z", "HEAD").stdout
    return [p for p in out.split("\0") if p]


def map_error_path(raw):
    raw = raw.replace("\\", "/")
    m = re.search(r"(?:^|/)drivers/kernelsu/(.+)$", raw)
    if m:
        return "kernel/" + m.group(1)
    m = re.search(r"(?:^|/)(kernel/.+)$", raw)
    if m and (ROOT / m.group(1)).is_file():
        return m.group(1)
    return None


def compile_report(output):
    lines = output.splitlines()
    keep = [i for i, l in enumerate(lines) if re.search(r"\berror\b|\bError\b|undefined reference|fatal", l)]
    picked = []
    for i in keep[:40]:
        picked.extend(lines[max(0, i - 2):i + 4])
    text = "\n".join(dict.fromkeys(picked)) or "\n".join(lines[-60:])
    return capped(text, ERROR_CAP)


def verify():
    problems = []
    left = [rel for _, rel in unmerged_entries()]
    if left:
        problems.append("Unmerged paths are left: " + ", ".join(left))
    marked = []
    for rel in changed_files():
        p = ROOT / rel
        if p.is_file() and MARKER_RE.search(p.read_text(encoding="utf-8", errors="replace")):
            marked.append(rel)
    if marked:
        problems.append("Conflict markers are left in: " + ", ".join(marked))
    if problems:
        return False, "\n".join(problems), []
    log("Checking: compile test...")
    try:
        r = run(["bash", ".github/scripts/compile-test.sh"], timeout=COMPILE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, "The compile test timed out.", []
    if r.returncode != 0:
        out = r.stdout + "\n" + r.stderr
        files = []
        for m in re.finditer(r"([\w./-]+\.[ch]):(\d+)(?::\d+)?:\s*(?:fatal )?error", out):
            rel = map_error_path(m.group(1))
            if rel:
                files.append((rel, int(m.group(2))))
        return False, "KernelSU does not compile into the test kernel:\n" + compile_report(out), files
    log("Checking: UAPI...")
    r = run(["python3", "-I", ".github/scripts/check-uapi.py"])
    if r.returncode != 0:
        return False, r.stdout.strip()[-ERROR_CAP:], []
    return True, "", []


def snippets(locations):
    by_file = {}
    for rel, line in locations:
        by_file.setdefault(rel, set()).add(line)
    blocks, used = [], 0
    for rel, wanted in list(by_file.items())[:5]:
        p = ROOT / rel
        if not p.is_file():
            continue
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        ranges = []
        for ln in sorted(wanted)[:3]:
            lo, hi = max(1, ln - 30), min(len(lines), ln + 30)
            if ranges and lo <= ranges[-1][1] + 1:
                ranges[-1] = (ranges[-1][0], max(hi, ranges[-1][1]))
            else:
                ranges.append((lo, hi))
        for lo, hi in ranges:
            body = "\n".join(f"{i:5d} {lines[i - 1]}" for i in range(lo, hi + 1))
            blk = f"### {rel} (lines {lo}-{hi} of {len(lines)})\n````c\n{body}\n````\n"
            if used + len(blk) > SNIPPET_CAP:
                return "\n".join(blocks)
            blocks.append(blk)
            used += len(blk)
    return "\n".join(blocks)


def read_ref(rel, ref):
    if ref == "local":
        p = ROOT / rel
        return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else None
    commit = {"upstream": UPSTREAM, "base": BASE}.get(ref)
    if not commit:
        return None
    r = git("show", f"{commit}:{rel}", check=False)
    return r.stdout if r.returncode == 0 else None


def inspect(item):
    if not isinstance(item, dict):
        return "Malformed request."
    tool = item.get("tool")
    rel = rel_ok(item.get("path", "")) if item.get("path") else ""
    if rel is None:
        return "Invalid path."
    if tool == "read_file":
        if not rel:
            return "path is required."
        text = read_ref(rel, item.get("ref", "local"))
        if text is None:
            return f"{rel} does not exist at {item.get('ref', 'local')}."
        lines = text.splitlines()
        try:
            lo = max(1, int(item.get("start_line", 1)))
            hi = min(len(lines), max(lo, int(item.get("end_line", lo + 199))), lo + 299)
        except (TypeError, ValueError):
            lo, hi = 1, min(len(lines), 200)
        body = "\n".join(f"{i:5d} {lines[i - 1]}" for i in range(lo, hi + 1))
        return capped(f"[{rel} @ {item.get('ref', 'local')}, lines {lo}-{hi} of {len(lines)}]\n{body}", 12000)
    if tool == "search_code":
        query = item.get("query")
        if not isinstance(query, str) or not query:
            return "query is required."
        cmd = ["grep", "-n", "-E", "-e", query]
        ref = item.get("ref", "local")
        if ref == "upstream" and UPSTREAM:
            cmd.append(UPSTREAM)
        elif ref != "local":
            return "ref must be local or upstream."
        if rel:
            cmd += ["--", rel]
        lines = git(*cmd, check=False).stdout.splitlines()
        return capped("\n".join(lines[:60]) or "(no matches)", 8000)
    if tool == "tiann_diff":
        return tiann_diff(rel) if rel else "path is required."
    return f"Unknown tool {tool!r}."


def apply_edit(ed):
    rel = rel_ok(ed.get("path", ""))
    search, replace = ed.get("search"), ed.get("replace")
    if not rel or not fix_target_ok(rel):
        return False, f"refused path {ed.get('path')!r}"
    if not isinstance(search, str) or not search or not isinstance(replace, str):
        return False, f"{rel}: search and replace are required"
    p = ROOT / rel
    if not p.is_file():
        return False, f"{rel} does not exist"
    cur = p.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    search, replace = search.replace("\r\n", "\n"), replace.replace("\r\n", "\n")
    n = cur.count(search)
    how = ""
    if n == 1:
        start = cur.index(search)
        end = start + len(search)
    else:
        span = loose_find(cur, search) if n == 0 else None
        if not span:
            return False, f"{rel}: the search text matches {n} times"
        # The AI got the spacing wrong (tabs, spaces, line ends); the text
        # itself matches once. Keep the file's spacing around the match.
        start, end = span
        lead = search[:len(search) - len(search.lstrip())]
        trail = search[len(search.rstrip()):]
        if lead and replace.startswith(lead):
            replace = replace[len(lead):]
        if trail and replace.endswith(trail):
            replace = replace[:-len(trail)]
        how = " (spacing ignored)"
    ok, why = content_ok(rel, replace, [cur])
    if not ok or leaves_markers(replace, [cur]):
        return False, f"{rel}: refused ({why or 'conflict markers'})"
    p.write_text(cur[:start] + replace + cur[end:], encoding="utf-8", newline="\n")
    git("add", "--", rel)
    return True, f"edited {rel}{how}"


def loose_find(text, search):
    """Where search matches text once when runs of whitespace count as equal."""
    words = search.split()
    if not words:
        return None
    hits = list(re.finditer(r"\s+".join(re.escape(w) for w in words), text))
    return (hits[0].start(), hits[0].end()) if len(hits) == 1 else None


def fix_round(rnd, report, locations, client):
    prompt = (f"Round {rnd} of {MAX_ROUNDS}.\n## Failing checks\n````\n{report}\n````\n\n"
              f"## Code around the errors\n{snippets(locations) or '(no kernel/ file named in the errors)'}\n\n"
              f"## Files changed by this sync\n" + "\n".join(changed_files()[:80]))
    messages = [{"role": "system", "content": SYSTEM_FIX}, {"role": "user", "content": prompt}]
    inspects = 0
    while True:
        res = client.ask(messages)
        if not res.get("inspect"):
            break
        messages.append({"role": "assistant", "content": json.dumps(res)[:20000]})
        if inspects >= INSPECT_LIMIT:
            if inspects > INSPECT_LIMIT:
                res = {}
                break
            inspects += 1
            messages.append({"role": "user", "content": "No more inspect requests. Return the edits JSON now."})
            continue
        inspects += 1
        log(f"  AI inspects: {str(res.get('thought', ''))[:200]}")
        items = res["inspect"] if isinstance(res["inspect"], list) else [res["inspect"]]
        answers = [f"### {i}: {json.dumps(it)[:200]}\n{inspect(it)}" for i, it in enumerate(items[:5], 1)]
        messages.append({"role": "user", "content": capped("\n\n".join(answers), 40000) + "\n\nNow return the edits JSON."})
    if said_cannot(res):
        raise RuntimeError(f"the AI could not fix the checks: {str(res.get('summary', ''))[:500]}")
    applied = []
    for ed in res.get("edits") or []:
        if isinstance(ed, dict):
            ok, msg = apply_edit(ed)
            log(f"  {msg}")
            if ok:
                applied.append(msg)
    notes["rounds"].append(f"Vòng {rnd}: {str(res.get('summary', ''))[:600]} ({len(applied)} chỗ sửa)")
    if not applied:
        log("  no edit could be applied")


def write_notes(client):
    if not NOTES_PATH:
        return
    out = ["### AI xử lý đồng bộ", ""]
    if notes["resolved"]:
        out.append("Xung đột AI đã giải: " + ", ".join(f"`{r}`" for r in notes["resolved"]))
    if notes["protected"]:
        out.append("File được bảo vệ, giữ nguyên bản của nhánh (cần người xem thay đổi của tiann): "
                   + ", ".join(f"`{r}`" for r in notes["protected"]))
    if notes["kept_theirs_deleted"]:
        out.append("tiann xoá nhưng nhánh này vẫn giữ: " + ", ".join(f"`{r}`" for r in notes["kept_theirs_deleted"]))
    for s in notes["summaries"]:
        out.append(f"- {s}")
    for s in notes["rounds"]:
        out.append(f"- {s}")
    if len(out) > 2:
        out.append("")
    out.append(notes["result"])
    if client:
        out.append(f"({client.calls} lần gọi AI, {client.tokens_in} token vào, {client.tokens_out} token ra)")
    Path(NOTES_PATH).write_text("\n".join(out) + "\n", encoding="utf-8")


def main():
    started = time.monotonic()
    key = os.environ.get("AI_API_KEY", "").strip()
    url = os.environ.get("AI_API_URL", "").strip()
    models = [m.strip() for m in os.environ.get("AI_MODEL", "").split(",") if m.strip()]
    if not (key and url and models):
        log("AI fixer not configured: set AI_API_KEY, AI_API_URL and AI_MODEL.")
        notes["result"] = "Kết quả: AI chưa được cấu hình (cần AI_API_KEY, AI_API_URL và AI_MODEL)."
        write_notes(None)
        return 2
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" and parsed.hostname not in ("127.0.0.1", "localhost"):
        log("AI_API_URL must use https.")
        notes["result"] = "Kết quả: AI_API_URL phải dùng https."
        write_notes(None)
        return 2
    client = Client(key, url, models, started)
    log(f"AI: {len(models)} model(s) in AI_MODEL, tried in that order.")
    if len(models) == 1:
        log("AI: with one model there is nothing to fall back on while it is busy; "
            "AI_MODEL takes several, separated by commas.")
    try:
        files = settle_special_entries()
        if files:
            resolve_conflicts(files, client)
        for rnd in range(1, MAX_ROUNDS + 1):
            client.deadline()
            ok, report, locations = verify()
            if ok:
                notes["result"] = "Kết quả: không còn xung đột, KernelSU biên dịch được, UAPI khớp."
                log(f"Done after {rnd - 1} fix round(s), {client.calls} AI call(s).")
                return 0
            log(f"Checks fail (round {rnd} of {MAX_ROUNDS}):\n{report[:3000]}")
            fix_round(rnd, report, locations, client)
        ok, report, _ = verify()
        if ok:
            notes["result"] = "Kết quả: không còn xung đột, KernelSU biên dịch được, UAPI khớp."
            return 0
        notes["result"] = "Kết quả: AI chưa làm xong, kiểm tra vẫn lỗi."
        log(f"Checks still fail:\n{report[:3000]}")
        return 1
    except ApiUnavailable as e:
        notes["result"] = (f"Kết quả: không gọi được API AI ({str(e)[:300]}). "
                           "Đây là lỗi phía API (quá tải, hết quota, sai key), không phải AI sửa sai.")
        log(f"AI fixer stopped, the API gave no usable answer: {e}")
        return 3
    except Exception as e:  # noqa: BLE001
        notes["result"] = f"Kết quả: AI dừng giữa chừng ({str(e)[:300]})."
        log(f"AI fixer stopped: {e}")
        return 1
    finally:
        write_notes(client)


if __name__ == "__main__":
    sys.exit(main())
