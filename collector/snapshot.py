#!/usr/bin/env python3
"""Read-only snapshot of Claude Code / megavibe sessions on this host, printed as JSON.

Stdlib only and Python 3.6 compatible so it can be piped to a remote `python3 -` over ssh.
Never emits transcript text: only ids, model names, tool names and counts.
"""
import calendar, datetime, glob, json, os, re, shutil, socket, subprocess, sys, time

HOME = os.path.expanduser("~")
TAIL = 400_000            # bytes of transcript tail read per session
STALE_AGENT_S = 6 * 3600  # orphans of crashed runs measured at 5+ days; only alive sessions are inspected anyway
WARN_GB, CRIT_GB = 15, 8  # same thresholds as megavibe's disk-watch
SHELLS = {"bash", "zsh", "sh", "dash", "fish"}
BG_MIN_AGE_S = int(os.environ.get("OBSERVER_BG_MIN_AGE_S", "20"))  # younger shells are the current foreground tool call
WAIT_LABEL = re.compile(r"^[A-Za-z][A-Za-z ]{0,39}$")
ISO = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]{8,12}Z$")
TOKEN_KEYS = (("input", "input_tokens"), ("output", "output_tokens"),
              ("cacheWrite", "cache_creation_input_tokens"), ("cacheRead", "cache_read_input_tokens"))
DETAIL_MAX_BYTES = 200_000_000   # a transcript or subagent log bigger than this is skipped in the detail view
SESSION_ID = re.compile(r"^[0-9A-Za-z-]{1,64}$")
HISTORY_HEAD = 65_536     # bytes of a transcript's start read for its first cwd/timestamp/branch
HISTORY_LIMIT = 200
TMP_DIRS = ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/")
TMP_PROJECT = ("-tmp-", "-private-tmp-", "-var-folders-", "-private-var-folders-")
WARNINGS = []

# A non-interactive ssh shell often lacks the directories tmux and ps live in.
os.environ["PATH"] = os.pathsep.join(
    [os.environ.get("PATH", "")] + ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"])


def warn(msg):
    if msg not in WARNINGS:
        WARNINGS.append(msg)


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def run(cmd):
    try:
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              universal_newlines=True, timeout=5).stdout
    except FileNotFoundError:
        return None
    except Exception:
        return ""


def etime_s(text):
    """ps etime ([[dd-]hh:]mm:ss) -> seconds, or None."""
    try:
        days, _, rest = text.rpartition("-")
        parts = [int(x) for x in rest.split(":")]
        secs = 0
        for x in parts:
            secs = secs * 60 + x
        return secs + (int(days) * 86400 if days else 0)
    except ValueError:
        return None


def process_table():
    """pid -> parent pid, pid -> executable basename, pid -> seconds running. Never reads arguments."""
    parent, comm, running = {}, {}, {}
    out = run(["ps", "-axo", "pid=,ppid=,etime=,comm="])
    if not out:
        warn("ps failed: tmux location and Codex jobs unavailable")
        return parent, comm, running
    for line in out.splitlines():
        p = line.split(None, 3)
        if len(p) == 4 and p[0].isdigit() and p[1].isdigit():
            pid = int(p[0])
            parent[pid], comm[pid] = int(p[1]), os.path.basename(p[3].strip())
            running[pid] = etime_s(p[2])
    return parent, comm, running


def tmux_panes():
    panes = {}
    out = run(["tmux", "list-panes", "-a", "-F", "#{pane_pid} #{session_name}:#{window_name}"])
    if out is None:
        warn("tmux not found on PATH: where shows 'terminal'")
        return panes
    for line in out.splitlines():
        pid, _, loc = line.partition(" ")
        if pid.isdigit():
            panes[int(pid)] = loc
    return panes


def locate(pid, parent, panes):
    seen = 0
    while pid and seen < 40:
        if pid in panes:
            return "tmux " + panes[pid]
        pid = parent.get(pid, 0)
        seen += 1
    return "terminal"


def transcript_path(session_id):
    hits = glob.glob(os.path.join(HOME, ".claude/projects/*", session_id + ".jsonl"))
    return hits[0] if hits else None


def read_tail(path):
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - TAIL))
        data = f.read()
    lines = data.split(b"\n")
    return lines[1:] if size > TAIL else lines


def inspect_transcript(path):
    out = {"model": None, "agents": [], "pendingTools": [], "lastWriteAgeS": None}
    if not path:
        return out
    out["lastWriteAgeS"] = int(time.time() - os.path.getmtime(path))
    last_msg, last_uses, results = None, {}, set()
    for raw in read_tail(path):
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        m = d.get("message")
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if d.get("type") == "assistant":
            model = m.get("model")
            if isinstance(model, str) and model and not model.startswith("<"):
                out["model"] = model
            # one reply is written as several lines sharing message.id: keep only the latest reply's tool calls
            if m.get("id") != last_msg:
                last_msg, last_uses = m.get("id"), {}
            for b in blocks:
                if b.get("type") == "tool_use" and b.get("id"):
                    last_uses[b["id"]] = str(b.get("name", "?"))
        for b in blocks:
            if b.get("type") == "tool_result" and b.get("tool_use_id"):
                results.add(b["tool_use_id"])
    out["agents"] = running_agents(path)
    out["pendingTools"] = sorted({n for i, n in last_uses.items()
                                  if i not in results and n not in ("Agent", "Task", "Workflow")})
    return out


def running_agents(transcript):
    """Agents still running for a session: `finished` is absent from <session>/subagents/*.meta.json
    until the agent stops (593 finished vs 8 unfinished, all days old, measured 2026-11-23).
    The transcript's tool_use/tool_result pairing cannot be used: async agents return a result at launch."""
    out = []
    for m in glob.glob(os.path.join(transcript[:-len(".jsonl")], "subagents", "agent-*.meta.json")):
        try:
            with open(m) as f:
                meta = json.load(f)
            if not isinstance(meta, dict) or meta.get("finished"):
                continue
            log = m[:-len(".meta.json")] + ".jsonl"
            # the log appears a moment after the meta file: fall back to the meta file's own age
            stamp = os.path.getmtime(log if os.path.exists(log) else m)
            if time.time() - stamp > STALE_AGENT_S:
                continue
        except (OSError, ValueError):
            continue
        out.append({"type": meta.get("agentType"), "model": meta.get("model")})
    return out


def provider(model):
    if not model:
        return None
    m = model.lower()
    for key, name in (("claude", "claude"), ("gpt", "codex"), ("gemini", "gemini")):
        if key in m:
            return name
    return "unknown"


def disk():
    try:
        free = shutil.disk_usage(HOME).free / 1e9
    except OSError:
        warn("disk usage unavailable")
        return {"freeGB": None, "level": "unknown"}
    level = "critical" if free < CRIT_GB else "warn" if free < WARN_GB else "ok"
    return {"freeGB": round(free, 1), "level": level}


def read_launches():
    """~/.megavibe/launches/<pid>.json, written by the `megavibe` wrapper: {pid, launcher, parentSessionId, startedAt}."""
    out = {}
    for f in glob.glob(os.path.join(HOME, ".megavibe/launches/*.json")):
        try:
            with open(f) as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and type(d.get("pid")) is int and isinstance(d.get("startedAt"), (int, float)):
            par, ppid = d.get("parentSessionId"), d.get("parentPid")
            out[d["pid"]] = {"startedAt": d["startedAt"],
                             "parentSessionId": par if isinstance(par, str) and SESSION_ID.match(par) else None,
                             "parentPid": ppid if type(ppid) is int else None}
    return out


PHASES = ("chat", "research", "spec", "build", "review", "done")


def read_phase(sid):
    """Work phase a session declared in ~/.megavibe/phase/<session id>: one line, `<phase>` or `<epoch>\t<phase>`
    with phase one of PHASES. Anything else (missing, odd, oversized) is None. Whoever writes the file owns it."""
    try:
        with open(os.path.join(HOME, ".megavibe/phase", sid)) as fh:
            fields = fh.read(200).split("\n", 1)[0].split()
    except (OSError, ValueError):   # ValueError: undecodable bytes; a bad marker must not drop the session card
        return None
    return next((f for f in fields if f in PHASES), None)


def background_shells(pid, parent, comm, running):
    """Approximate count of background work: shells running directly under the session's claude process.
    Monitors and background Bash commands run that way (checked on one live session, 2026-11-23); a command
    started with `exec` and an MCP server launched through a shell are the known misses and false hits.
    Counts only; no names, commands or arguments."""
    return sum(1 for c, p in parent.items()
               if p == pid and comm.get(c) in SHELLS and (running.get(c) or 0) >= BG_MIN_AGE_S)


def codex_jobs(parent, comm, running, panes, by_pid, sessions):
    """Running `codex` processes (the native binary of `codex exec`) and the session each belongs to.
    Linked by process ancestry, or, for the context watcher that megavibe runs in tmux session mvw-<first 8
    characters of the session id>, by that name. Not linked when neither applies. Arguments are never read."""
    jobs = []
    for pid, name in comm.items():
        if name != "codex" or comm.get(parent.get(pid)) == "codex":
            continue
        link, via, x, hops = None, None, parent.get(pid), 0
        while x and x > 1 and hops < 40:
            if x in by_pid:
                link, via = by_pid[x], "process"
                break
            m = re.match(r"^mvw-([0-9a-f]{8})", panes.get(x, ""))
            if m:
                link = next((r["sessionId"] for r in sessions if r["sessionId"].startswith(m.group(1))), None)
                via = "watcher" if link else None
                break
            x, hops = parent.get(x), hops + 1
        jobs.append({"kind": "codex", "runningS": running.get(pid), "parentSessionId": link, "via": via})
    return jobs


def safe_name(v, default="?"):
    return re.sub(r"[^A-Za-z0-9_.:-]", "?", v)[:40] if isinstance(v, str) and v else default


def plan_usage():
    """Account-wide plan usage the megavibe statusline logs (5-hour and 7-day windows), or None."""
    path = os.path.join(HOME, ".megavibe/usage/claude.jsonl")
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 8192))
            lines = f.read().split(b"\n")
    except OSError:
        return None
    for raw in reversed(lines):
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(d, dict) or not isinstance(d.get("t"), (int, float)):
            continue
        out = {"at": int(d["t"] * 1000)}
        for key, name in (("fh", "fiveHour"), ("sd", "sevenDay")):
            w = d.get(key)
            if isinstance(w, dict) and isinstance(w.get("p"), (int, float)):
                out[name] = {"pct": w["p"], "resetsAt": int(w["r"] * 1000) if isinstance(w.get("r"), (int, float)) else None}
        if "fiveHour" in out or "sevenDay" in out:
            return out
    return None


def codex_usage():
    """Account-wide Codex plan usage from the newest rate_limits record in recent Codex rollouts, or None."""
    root = os.path.join(os.environ.get("CODEX_HOME") or os.path.join(HOME, ".codex"), "sessions")
    found = []
    try:
        for dp, _, fns in os.walk(root):
            for fn in fns:
                if fn.startswith("rollout-") and fn.endswith(".jsonl"):
                    fp = os.path.join(dp, fn)
                    found.append((os.path.getmtime(fp), fp))
    except OSError:
        return None
    for _, fp in sorted(found, reverse=True)[:8]:
        try:
            with open(fp, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 262144))
                lines = f.read().split(b"\n")
        except OSError:
            continue
        for raw in reversed(lines):
            if b"rate_limits" not in raw:
                continue
            try:
                d = json.loads(raw)
                rl = d["payload"]["rate_limits"]
                ts = d["timestamp"]
            except (ValueError, KeyError, TypeError):
                continue
            if not isinstance(rl, dict) or rl.get("limit_id", "codex") != "codex":
                continue
            try:
                at = int(calendar.timegm(time.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S")) * 1000)
            except (ValueError, TypeError):
                continue
            out = {"at": at}
            for w in (rl.get("primary"), rl.get("secondary")):
                if not isinstance(w, dict) or not isinstance(w.get("used_percent"), (int, float)):
                    continue
                name = {300: "fiveHour", 10080: "sevenDay"}.get(w.get("window_minutes"))
                if name:
                    r = w.get("resets_at")
                    out[name] = {"pct": w["used_percent"], "resetsAt": int(r * 1000) if isinstance(r, (int, float)) else None}
            if "fiveHour" in out or "sevenDay" in out:
                return out
    return None


SLASH = re.compile(r"<command-name>/?([0-9A-Za-z_.:-]{1,64})</command-name>")


_MIN = {}


def epoch(ts):
    """Seconds for an ISO timestamp already matched by ISO; the minute part is cached (strptime is slow on big logs)."""
    k = ts[:16]
    if k not in _MIN:
        _MIN[k] = calendar.timegm(time.strptime(k, "%Y-%m-%dT%H:%M"))
    return _MIN[k] + int(ts[17:19])


ACTIVE_GAP_S = 600   # a pause longer than this between two lines is not counted as working time


def aggregate(path, since=None):
    """Totals for one transcript: assistant messages (deduplicated by message.id: one reply is written as several
    lines with the same usage), tokens, models and tool calls. Counts and names only, never text.
    With `since` (an ISO timestamp) lines before it are ignored and `active` (seconds of work) is measured."""
    msgs, tools_seen, skills_seen, first, last = {}, {}, {}, None, None
    skills_slash, pending, active, prev = [], None, 0, None
    with open(path, "rb") as f:
        for raw in f:
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            ts = d.get("timestamp")
            if isinstance(ts, str) and ISO.match(ts):
                if since and ts < since:
                    continue
                first, last = first or ts, ts
                if since:
                    try:
                        e = epoch(ts)
                    except ValueError:   # shaped like a timestamp but not a date (month 13, "10:00:0."): skip the line
                        continue
                    if prev is not None and 0 < e - prev <= ACTIVE_GAP_S:
                        active += e - prev
                    prev = e
            m = d.get("message")
            if d.get("type") == "user" and isinstance(m, dict):
                # A skill typed as /name is no Skill tool call: it is a user line carrying <command-name>, followed
                # by a line that loads the skill body. Built-ins (/clear, /model) lack the second line.
                c = m.get("content")
                txt = c if isinstance(c, str) else " ".join(
                    b.get("text", "") for b in c if isinstance(b, dict) and isinstance(b.get("text"), str)
                ) if isinstance(c, list) else ""
                hit = SLASH.search(txt)
                if hit:
                    pending = hit.group(1)
                elif pending:
                    if "Base directory for this skill" in txt:
                        skills_slash.append(safe_name(pending))
                    pending = None
            if d.get("type") != "assistant" or not isinstance(m, dict):
                continue
            if m.get("id") and isinstance(m.get("usage"), dict):
                msgs[m["id"]] = (m.get("model"), m["usage"])
            content = m.get("content")
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id"):
                        tools_seen[b["id"]] = safe_name(b.get("name"))
                        inp = b.get("input")
                        if b.get("name") == "Skill" and isinstance(inp, dict) and isinstance(inp.get("skill"), str):
                            skills_seen[b["id"]] = safe_name(inp["skill"])
    tokens, models, tools = {k: 0 for k, _ in TOKEN_KEYS}, {}, {}
    for model, u in msgs.values():
        for k, src in TOKEN_KEYS:
            v = u.get(src)
            tokens[k] += v if type(v) is int else 0
        if isinstance(model, str) and not model.startswith("<"):
            models[safe_name(model)] = models.get(safe_name(model), 0) + 1
    for n in tools_seen.values():
        tools[n] = tools.get(n, 0) + 1
    skills = {}
    for n in skills_seen.values():
        skills[n] = skills.get(n, 0) + 1
    for n in skills_slash:
        skills[n] = skills.get(n, 0) + 1
    return {"messages": len(msgs), "tokens": tokens, "models": models, "tools": tools, "skills": skills,
            "first": first, "last": last, "active": active}


def codex_for_session(cwd, first, last):
    """Codex rollouts started in this session's cwd between its first and last activity: runs, models (turn count
    each) and tokens. Linked by cwd and time only: runs in a scratch cwd (`codex-review.sh --as-reviewer`) cannot be
    attributed and are left out. Names and counts only."""
    root = os.path.join(os.environ.get("CODEX_HOME") or os.path.join(HOME, ".codex"), "sessions")
    if not (cwd and first and last and os.path.isdir(root)):
        return None
    try:
        t0 = datetime.datetime.strptime(first[:10], "%Y-%m-%d")
        t1 = datetime.datetime.strptime(last[:10], "%Y-%m-%d")
    except ValueError:
        return None
    files, day = [], t1 + datetime.timedelta(days=1)   # newest day first: a cap drops the oldest runs
    while day >= t0 - datetime.timedelta(days=1) and len(files) < 5000:
        files += sorted(glob.glob(os.path.join(root, day.strftime("%Y/%m/%d"), "rollout-*.jsonl")))
        day -= datetime.timedelta(days=1)
    out = {"runs": 0, "models": {}, "tokens": {"input": 0, "output": 0, "cacheRead": 0}}
    for f in files[:5000]:
        try:
            if os.path.getsize(f) > DETAIL_MAX_BYTES:
                continue
            meta, usage, models = None, None, {}
            with open(f, "rb") as fh:
                for raw in fh:
                    if b'"session_meta"' in raw[:200] and meta is None:
                        meta = json.loads(raw).get("payload") or {}
                        ts = meta.get("timestamp")
                        if meta.get("cwd") != cwd or not (isinstance(ts, str) and first <= ts <= last):
                            meta = False
                            break
                    elif b'"turn_context"' in raw[:200]:
                        m = (json.loads(raw).get("payload") or {}).get("model")
                        if isinstance(m, str):
                            models[safe_name(m)] = models.get(safe_name(m), 0) + 1
                    elif b'"token_count"' in raw[:300]:
                        u = ((json.loads(raw).get("payload") or {}).get("info") or {}).get("total_token_usage")
                        usage = u if isinstance(u, dict) else usage
            if not meta:
                continue
        except (OSError, ValueError, AttributeError):
            continue
        out["runs"] += 1
        for m, n in models.items():
            out["models"][m] = out["models"].get(m, 0) + n
        if usage:
            def num(k):
                v = usage.get(k)
                return v if type(v) is int and v >= 0 else 0
            cached = num("cached_input_tokens")
            out["tokens"]["input"] += max(0, num("input_tokens") - cached)   # Codex input includes cached tokens
            out["tokens"]["output"] += num("output_tokens")
            out["tokens"]["cacheRead"] += cached
    return out if out["runs"] else None


def session_cwd(path):
    try:
        with open(path, "rb") as fh:
            head = fh.read(HISTORY_HEAD)
    except OSError:
        return None
    for raw in head.split(b"\n")[:-1]:
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if isinstance(d, dict) and isinstance(d.get("cwd"), str):
            return d["cwd"]
    return None


def detail(sid):
    """Everything the click-through panel shows for one session, computed on demand (a transcript can be large)."""
    out = {"host": socket.gethostname().split(".")[0], "sessionId": sid, "found": False, "truncated": False}
    path = transcript_path(sid) if SESSION_ID.match(sid) else None
    if not path or os.path.getsize(path) > DETAIL_MAX_BYTES:
        out["truncated"] = bool(path)
        return out
    main_agg = aggregate(path)
    out["found"] = True
    out["session"] = {"messages": main_agg["messages"], "tokens": main_agg["tokens"], "models": main_agg["models"],
                      "toolCalls": sum(main_agg["tools"].values()),
                      "tools": sorted(main_agg["tools"].items(), key=lambda kv: -kv[1])[:8],
                      "skills": sorted(main_agg["skills"].items(), key=lambda kv: -kv[1])[:12],
                      "first": main_agg["first"], "last": main_agg["last"]}
    try:
        out["codex"] = codex_for_session(session_cwd(path), main_agg["first"], main_agg["last"])
    except Exception:   # a new Codex log format must not take the Claude sections down
        out["codex"] = None
    groups, total = {}, {"count": 0, "running": 0, "messages": 0, "tokens": {k: 0 for k, _ in TOKEN_KEYS}}
    for m in sorted(glob.glob(os.path.join(path[:-len(".jsonl")], "subagents", "agent-*.meta.json")))[:500]:
        try:
            with open(m) as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        log = m[:-len(".meta.json")] + ".jsonl"
        running = False
        try:
            if not meta.get("finished"):
                running = time.time() - os.path.getmtime(log if os.path.exists(log) else m) <= STALE_AGENT_S
        except OSError:
            pass
        g = groups.setdefault((safe_name(meta.get("agentType")), safe_name(meta.get("model"))),
                              {"count": 0, "running": 0, "messages": 0, "tokens": {k: 0 for k, _ in TOKEN_KEYS}})
        g["count"] += 1
        g["running"] += 1 if running else 0
        try:
            if os.path.exists(log) and os.path.getsize(log) <= DETAIL_MAX_BYTES:
                a = aggregate(log)
                g["messages"] += a["messages"]
                for k in g["tokens"]:
                    g["tokens"][k] += a["tokens"][k]
        except OSError:
            out["truncated"] = True
    rows = []
    for (typ, model), g in groups.items():
        rows.append(dict(g, type=typ, model=model))
        total["count"] += g["count"]; total["running"] += g["running"]; total["messages"] += g["messages"]
        for k in total["tokens"]:
            total["tokens"][k] += g["tokens"][k]
    out["agents"] = dict(total, byType=sorted(rows, key=lambda r: -r["count"]))
    out["projectSessions"] = len(glob.glob(os.path.join(os.path.dirname(path), "*.jsonl")))
    return out


def is_tmp(cwd):
    return isinstance(cwd, str) and (cwd + "/").startswith(TMP_DIRS)


def history(include_tmp=False, limit=HISTORY_LIMIT):
    """Past and present sessions of this host, newest first, from the transcripts alone (stat plus the first 64 KB of
    each file, never a full parse). Sessions whose cwd is a temp directory (headless workers, reviewer and
    summary scratch runs) are left out unless include_tmp. Counts and names only, never text."""
    files = []
    for f in glob.glob(os.path.join(HOME, ".claude/projects/*/*.jsonl")):
        try:
            st = os.stat(f)
        except OSError:
            continue
        files.append((st.st_mtime, st.st_size, f))
    files.sort(reverse=True)
    rows, hidden = [], 0
    for mtime, size, f in files:
        sid = os.path.basename(f)[:-len(".jsonl")]
        if not SESSION_ID.match(sid):
            continue
        proj = os.path.basename(os.path.dirname(f))
        if not include_tmp and proj.startswith(TMP_PROJECT):
            hidden += 1
            continue
        cwd = branch = first = None
        try:
            with open(f, "rb") as fh:
                head = fh.read(HISTORY_HEAD)
        except OSError:
            continue
        for raw in head.split(b"\n")[:-1]:   # the last piece may be cut mid-line
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if isinstance(d, dict) and isinstance(d.get("cwd"), str):
                cwd = d["cwd"]
                b, ts = d.get("gitBranch"), d.get("timestamp")
                branch = re.sub(r"[^A-Za-z0-9_./:-]", "?", b)[:80] if isinstance(b, str) and b else None
                first = ts if isinstance(ts, str) and ISO.match(ts) else None
                break
        if not include_tmp and is_tmp(cwd):
            hidden += 1
            continue
        rows.append({"sessionId": sid, "cwd": cwd, "project": proj, "branch": branch, "first": first,
                     "lastMs": int(mtime * 1000), "bytes": size})
        if len(rows) >= limit:
            break
    return {"host": socket.gethostname().split(".")[0], "history": rows, "hiddenTmp": hidden,
            "total": len(files), "capped": len(rows) >= limit}


def repo_of(cwd):
    """Repository name for a working directory: a linked worktree resolves to its main repository through the
    `.git` file (no subprocess); a directory that is gone falls back to its own name."""
    if not isinstance(cwd, str) or not cwd:
        return "?"
    p = cwd.rstrip("/")
    try:
        with open(os.path.join(p, ".git")) as fh:
            m = re.match(r"gitdir:\s*(.+?)/\.git/worktrees/", fh.read().strip())
        if m:
            p = m.group(1)
    except (OSError, UnicodeDecodeError):
        p = re.sub(r"/\.claude/worktrees/.*$", "", p)
    return safe_name(os.path.basename(p) or p, "?")


def stats(days=7):
    """Work of the last `days` days on this host, per repository and in total: sessions, messages, tokens, models,
    tools and working time, from transcripts and subagent logs touched in the window. Temp-dir sessions (headless
    workers) are left out. Counts and names only, never text."""
    cutoff = time.time() - days * 86400
    since = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(cutoff))
    repos, skipped = {}, 0

    def bucket(name):
        return repos.setdefault(name, {"repo": name, "sessions": 0, "messages": 0, "toolCalls": 0, "activeS": 0,
                                       "tokens": {k: 0 for k, _ in TOKEN_KEYS}, "models": {}, "tools": {}})

    def add(b, a):
        b["messages"] += a["messages"]
        for k in b["tokens"]:
            b["tokens"][k] += a["tokens"][k]
        for src, dst in ((a["models"], b["models"]), (a["tools"], b["tools"])):
            for n, c in src.items():
                dst[n] = dst.get(n, 0) + c
        b["toolCalls"] += sum(a["tools"].values())
        b["activeS"] += a["active"]

    for f in glob.glob(os.path.join(HOME, ".claude/projects/*/*.jsonl")):
        try:
            if os.path.getmtime(f) < cutoff:
                continue
            if os.path.basename(os.path.dirname(f)).startswith(TMP_PROJECT) or os.path.getsize(f) > DETAIL_MAX_BYTES:
                skipped += 1
                continue
            cwd = session_cwd(f)
            if is_tmp(cwd):
                skipped += 1
                continue
            a = aggregate(f, since)
            subs = [x for x in sorted(glob.glob(os.path.join(f[:-len(".jsonl")], "subagents", "agent-*.jsonl")))[:500]
                    if os.path.getmtime(x) >= cutoff and os.path.getsize(x) <= DETAIL_MAX_BYTES]
            sub_aggs = [aggregate(x, since) for x in subs]
        except OSError:
            continue
        if not a["messages"] and not any(x["messages"] for x in sub_aggs):
            continue
        b = bucket(repo_of(cwd))
        b["sessions"] += 1
        add(b, a)
        for x in sub_aggs:   # subagents run alongside the main thread: their tokens count, their clock time does not
            x["active"] = 0
            add(b, x)
    rows = sorted(repos.values(), key=lambda r: -r["tokens"]["output"])
    return {"host": socket.gethostname().split(".")[0], "days": days, "since": since, "repos": rows, "skippedTmp": skipped}


def session_row(s, parent, panes):
    pid, sid = s.get("pid"), s.get("sessionId")
    if type(pid) is not int or pid <= 1 or not alive(pid):
        return None
    if not isinstance(sid, str) or not SESSION_ID.match(sid):
        return None
    t = inspect_transcript(transcript_path(sid))
    status = s.get("status")
    attention = None
    if s.get("waitingFor") or status == "waiting":
        # The registry reports every wait itself: status "waiting" with waitingFor "input needed"
        # (AskUserQuestion) or "permission prompt" (tool approval), both observed 2026-11-23.
        # A transcript heuristic for prompts was removed once this was confirmed: it false-alarmed.
        label = s.get("waitingFor")
        label = label if isinstance(label, str) and WAIT_LABEL.match(label) else "waiting for input"
        attention = {"kind": "waiting", "why": label}
    started = s.get("startedAt")
    return {
        "sessionId": sid, "pid": pid, "name": s.get("name"), "cwd": s.get("cwd"),
        "kind": s.get("kind"), "version": s.get("version"), "status": status,
        "startedAt": started if isinstance(started, (int, float)) else None, "updatedAt": s.get("updatedAt"),
        "where": locate(pid, parent, panes), "model": t["model"], "provider": provider(t["model"]),
        "agents": len(t["agents"]), "agentList": t["agents"], "attention": attention,
        "phase": read_phase(sid),
    }


def snapshot():
    """One snapshot of this host as a dict (the server calls this in-process; main() prints it for ssh)."""
    del WARNINGS[:]
    parent, comm, running = process_table()
    panes = tmux_panes()
    sessions, skipped = [], 0
    for f in glob.glob(os.path.join(HOME, ".claude/sessions/*.json")):
        try:
            with open(f) as fh:
                s = json.load(fh)
            row = session_row(s, parent, panes) if isinstance(s, dict) else None
        except Exception as e:  # one odd file must not hide the other sessions
            skipped += 1
            warn("session file skipped: " + type(e).__name__)
            continue
        if row:
            sessions.append(row)
    # Sub-sessions. Primary link: the launch record `megavibe` writes (works through tmux, ssh, anything), joined
    # by pid and accepted only if its start time matches the session's (pid reuse). Fallback: a session spawned
    # from another one's tool (e.g. `claude -p`) has that session's `claude` process as an ancestor.
    by_pid = {r["pid"]: r["sessionId"] for r in sessions}
    known = set(by_pid.values())
    by_start = {r["pid"]: r["startedAt"] for r in sessions}
    launches = read_launches()
    for r in sessions:
        rec = launches.get(r["pid"])
        matched = bool(rec) and r["startedAt"] is not None and abs(rec["startedAt"] * 1000 - r["startedAt"]) < 300_000
        r["launchedBy"] = "megavibe" if matched else None
        link = rec["parentSessionId"] if matched else None
        ppid = rec["parentPid"] if matched else None
        if ppid in by_pid and ppid != r["pid"] and (by_start.get(ppid) or 0) <= (r["startedAt"] or 0) + 5000:
            link = by_pid[ppid]   # the parent's session id changes on /clear; its pid does not. A parent started before its child: a reused pid did not
        elif link == r["sessionId"] or link not in known:
            link = None
        x, hops = parent.get(r["pid"]), 0
        while link is None and x and x > 1 and hops < 40:
            if x in by_pid and x != r["pid"]:
                link = by_pid[x]
            x, hops = parent.get(x), hops + 1
        r["parentSessionId"] = link
    for r in sessions:
        r["bgShells"] = background_shells(r["pid"], parent, comm, running)
    jobs = codex_jobs(parent, comm, running, panes, by_pid, sessions)
    sessions.sort(key=lambda x: x["startedAt"] or 0)
    return {"host": socket.gethostname().split(".")[0], "collectedAt": int(time.time() * 1000),
            "python": "%d.%d.%d" % sys.version_info[:3], "disk": disk(), "plan": plan_usage(), "codexPlan": codex_usage(), "sessions": sessions,
            "jobs": jobs, "warnings": list(WARNINGS)}


def main():
    json.dump(snapshot(), sys.stdout)
    sys.stdout.write("\n")


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--stats":
        json.dump(stats(int(sys.argv[2]) if sys.argv[2:3] and sys.argv[2].isdigit() else 7), sys.stdout)
        sys.stdout.write("\n")
    elif len(sys.argv) >= 2 and sys.argv[1] == "--history":
        json.dump(history(include_tmp=sys.argv[2:3] == ["tmp"]), sys.stdout)
        sys.stdout.write("\n")
    elif len(sys.argv) == 3 and sys.argv[1] == "--detail":
        json.dump(detail(sys.argv[2]), sys.stdout)
        sys.stdout.write("\n")
    else:
        main()
