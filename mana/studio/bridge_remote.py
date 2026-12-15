"""ManaBot Studio bridge: the part that runs inside a Mana sandbox (nima, nima2, sajad).

OpenBot's Mana bridge (src/main/mana/studio-bridge.ts) uploads this file to /workspace/.manabot-bridge/ in each account
through the hub and calls it there. It reads Mana Studio and Mana Terminal and answers them; it never deletes anything.

  bridge_remote.py watch  <base64 JSON {since, max, owners: {sid: [agent names]}, sessions: [sid]}>
      Long-poll: returns as soon as something an agent or Nima cares about changed, or after max seconds:
      {"sig", "changed", "cards": [...], "asks": [...], "sessions": {sid: state}, "owners": {sid: [names]}}
  bridge_remote.py answer-card <base64 JSON {card, decision: approve|reject}>
  bridge_remote.py answer-ask  <base64 JSON {ask, session, action: approve|reject|send|_text, text, values}>
      Relay Nima's press once. Results: answered | gone (no longer waiting; nothing sent) | refused | error.
  bridge_remote.py projects | start | set-model | handoff | send | status | stop | probe <base64 JSON>
      The mana_studio agent tool (src/main/mana/studio-tool.ts). OpenBot checks who may act on which session; this
      side only does the Studio work. Messages are sent under the calling agent's own name.

Owners: sessions an OpenBot agent started or watches. Sources: the bridge's own list (argument), the crew tool's
owned.json / linked.json of earlier versions, and the session row's startedBy. Sessions Nima runs himself in Studio
are not reported (their questions and cards stay in Studio).
"""
import base64, hashlib, json, re, sys, time, uuid
from pathlib import Path

sys.path[:0] = ["/workspace/mana-studio", "/workspace"]
from firebase_helper import firebase  # noqa: E402

STUDIO = Path("/workspace/mana-studio")
CFG = json.loads((STUDIO / "config.json").read_text())
APP, UID = CFG["studio_path"], CFG["owner_uid"]
LEGACY_DIRS = ["/workspace/manabot/home/OpenBot/Shared/studio", "/workspace/.studio-liaison"]
TERMINAL = ("complete", "completed", "done", "failed", "cancelled", "aborted", "error")
CARD_TTL_MS = 600000   # Mana Terminal declines a card nobody answered within 10 minutes
ASK_RE = re.compile(r"\b(I (still )?need your|need your (ok|okay|yes|approval|answer|go-ahead|decision)|"
                    r"please (confirm|approve|reply|type|answer|choose|decide|tell me)|(type|reply|say|send) [\"'`\u201c]|"
                    r"waiting (on|for) (you|nima)|your (ok|okay|approval|go-ahead|yes|answer) (to|before|for)|should I\b|do you want|"
                    r"tell me|let me know|whenever you're ready|when you're ready|over to you|your turn|can you |could you )", re.I)


def out(obj):
    print(json.dumps(obj, ensure_ascii=False, default=str))


def arr(v):
    return [x for x in (v.values() if isinstance(v, dict) else v or []) if isinstance(x, dict)]


def api(method, path, body=None):
    import urllib.request, urllib.error
    try:
        port = json.loads((STUDIO / "state" / "port.json").read_text())["port"]
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"X-Sender-Uid": UID, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except Exception as e:
        return {"ok": False, "error": "Studio not reachable: %s" % e}


def legacy_starters():
    """{sid: agent name} of sessions started with the crew tool of earlier versions (owned.json)."""
    res = {}
    for d in LEGACY_DIRS:
        try:
            data = json.loads((Path(d) / "owned.json").read_text())
        except Exception:
            continue
        for sid, v in data.items():
            if isinstance(v, dict) and isinstance(v.get("agent"), str):
                res.setdefault(sid, v["agent"])
    return res


def legacy_owners():
    """{sid: [agent names]} from the crew tool files of earlier versions (owned.json, linked.json)."""
    res = {}
    for d in LEGACY_DIRS:
        for name in ("owned.json", "linked.json"):
            try:
                data = json.loads((Path(d) / name).read_text())
            except Exception:
                continue
            for sid, v in data.items():
                names = [v.get("agent")] if isinstance(v, dict) else v if isinstance(v, list) else []
                for n in names:
                    if isinstance(n, str) and n and n not in res.setdefault(sid, []):
                        res[sid].append(n)
    return res


def merge_owners(given, rows):
    owners = {sid: list(v) for sid, v in legacy_owners().items()}
    for sid, names in (given or {}).items():
        for n in names:
            if n not in owners.setdefault(sid, []):
                owners[sid].append(n)
    for sid, s in rows.items():
        by = isinstance(s, dict) and s.get("startedBy")
        if isinstance(by, str) and by and by not in owners.setdefault(sid, []):
            owners[sid].append(by)
    return {k: v for k, v in owners.items() if v}


def card_owners():
    return (firebase.read(APP + "/background-work/view") or {}).get("cardOwners") or {}


def pending_cards(rows, owners):
    import mana_terminal as MT
    cards = MT.cards()
    by_card = card_owners() if cards else {}; res = []
    for c in cards:
        sid = by_card.get(c.get("id"))
        s = (rows.get(sid) or firebase.read(APP + "/data/sessions/" + sid) or {}) if sid else {}
        ws = c.get("waitSince") or 0
        res.append({"card": c.get("id"), "kind": c.get("kind"), "mode": c.get("mode"), "machine": c.get("label"),
                    "cwd": c.get("cwd"), "cmd": str(c.get("cmd") or "")[:1500], "description": c.get("description"),
                    "note": c.get("note") or c.get("message"), "session": sid, "title": s.get("title"),
                    "project": s.get("folder"), "owners": owners.get(sid, []) if sid else [],
                    "waitSince": ws, "expiresAt": ws + CARD_TTL_MS if ws else None})
    return res


def last_ai(chat):
    """Newest finished AI reply of a chat (id, text, time), or Nones while one is written. Only the account that wrote
    the reply has its streamEvents (the Studio sync never copies them), so a question is asked from one account only."""
    meta = firebase.read(UID + "/chats-metadata/" + chat) or {}
    if meta.get("isGenerating"): return None, None, 0
    mid = meta.get("lastAiMessageId")
    if not mid: return None, None, 0
    m = firebase.read(UID + "/chats/" + chat + "/messages/" + mid) or {}
    if m.get("isGenerating") or not m.get("streamEvents"): return None, None, 0
    txt = m.get("content") or ""
    if not txt.strip():
        txt = "".join(str(e.get("content") or "") for e in arr(m.get("streamEvents")) if e.get("type") == "content")
    return mid, txt, m.get("timestamp") or m.get("serverWriteTs") or 0


def question_key(sid, txt):
    """One ask per session question (14 Dec 2026): the id comes from the question itself (the reply's last paragraph,
    lowercased, punctuation folded), not from the message id. A session that asks the same thing again in a new turn,
    or a question that leaves the snapshot and comes back, keeps its id, so it is never shown or answered twice."""
    paras = [p.strip() for p in re.split(r"\n\s*\n", txt or "") if p.strip()]
    last = re.sub(r"\W+", " ", (paras[-1] if paras else (txt or ""))[-400:].lower()).strip()
    return hashlib.sha1(("q:%s:%s" % (sid, last)).encode()).hexdigest()[:12]


def pending_asks(rows, owners, carded, work=None):
    """Questions for Nima in agent-linked sessions: an unanswered decision page, or a finished reply that waits on him
    (status needs-you/blocked, an off-spec status, or 'working' whose reply ends by asking him). Not while the
    session's own turn still runs (work: agents > 0): a message mid-turn is thinking aloud, not a question yet."""
    res = []
    for sid, s in rows.items():
        if not isinstance(s, dict) or s.get("archived") or sid not in owners: continue
        base = {"session": sid, "title": s.get("title"), "project": s.get("folder"), "machine": s.get("machine"),
                "owners": owners[sid], "summary": (s.get("summary") or "")[:400]}
        pid = s.get("decision")
        if isinstance(pid, str) and pid:
            page = firebase.read(APP + "/data/decisions/" + sid + "/" + pid) or {}
            rounds = page.get("rounds") or {}
            if rounds:
                rk = max(rounds, key=lambda k: int(str(k).lstrip("r") or 0)); rnd = rounds[rk] or {}
                if not rnd.get("answers") and not rnd.get("withdrawn"):
                    qs = [{"id": q.get("id"), "title": q.get("title"), "basis": (q.get("basis") or "")[:300],
                           "options": [{"value": o.get("value"), "label": o.get("label"), "recommended": bool(o.get("recommended"))}
                                       for o in arr(q.get("options"))]} for q in arr(rnd.get("questions"))]
                    fp = "d:%s:%s:%s" % (sid, pid, rk)
                    res.append(dict(base, ask=hashlib.sha1(fp.encode()).hexdigest()[:12], kind="decision", page=pid, round=rk,
                                    pageTitle=page.get("title"), questions=qs))
                    continue
        st = s.get("status")
        if st in TERMINAL + ("stopped", "archived", "idle", "review") or not s.get("chatId") or sid in carded: continue
        if ((work or {}).get(sid) or {}).get("agents"): continue
        mid, txt, ts = last_ai(s["chatId"])
        if not mid or not txt.strip(): continue
        if st == "working":
            tail = txt[-900:]
            if not (ASK_RE.search(tail) or "?" in tail[-400:]): continue
        if ts and (s.get("updatedAt") or 0) - ts > 15 * 60000: continue
        key = question_key(sid, txt)
        done = s.get("askAnswered") if isinstance(s.get("askAnswered"), dict) else {}
        # Never re-create an answered question: the same question again, or a reply that predates the answer.
        if done.get("ask") == key or (ts and (done.get("at") or 0) >= ts): continue
        res.append(dict(base, ask=key, kind="question", status=st, messageId=mid, question=txt[-1800:]))
    return res


WORK_KEYS = ("state", "active", "agents", "jobs", "approvals", "pendingResults")


def open_todos(row, n=8):
    """The session's open todo items (Studio Plus todos), so an event carries them and nobody asks for status."""
    t = (row or {}).get("todos") or {}
    items = t.get("items") if isinstance(t, dict) and "items" in t else t
    if isinstance(items, dict):
        items = [items[k] for k in sorted(items, key=lambda k: int(k) if str(k).isdigit() else 10 ** 9)]
    return [{"content": str(x.get("content"))[:200], "status": x.get("status")} for x in (items or [])
            if isinstance(x, dict) and x.get("status") in ("pending", "in_progress")][:n]


def receipt_kind(r):
    r = r.get("kind") if isinstance(r, dict) else r
    return None if r in (None, "", False) else str(r)[:200]


def session_states(rows, sids, work):
    res, starters = {}, legacy_starters()
    for sid in sids:
        s = rows.get(sid)
        if not isinstance(s, dict): continue
        w = work.get(sid) or {}
        by = starters.get(sid) or s.get("startedBy")
        res[sid] = {"title": s.get("title"), "status": s.get("status"), "starter": by if isinstance(by, str) else None, "summary": (s.get("summary") or "")[:600],
                    "updatedAt": s.get("updatedAt"), "createdAt": s.get("createdAt"), "archived": bool(s.get("archived")),
                    "receipt": receipt_kind(s.get("receipt")),
                    "work": {k: w.get(k) for k in WORK_KEYS},
                    # Everything a captain needs with the event itself (14 Dec 2026): no status call after a wake.
                    "todos": open_todos(s), "model": s.get("model"), "effort": s.get("effort"),
                    "lastQuiet": s.get("lastQuiet") if isinstance(s.get("lastQuiet"), dict) else None}
    return res


JEV_FRESH_MS = 10 * 60000


def jev_questions():
    """Studio's open "does this green result need a model turn?" questions (background_work.jev_gate), newest 10."""
    node = firebase.read(APP + "/background-work/jev") or {}
    now = int(time.time() * 1000)
    out = []
    for qid, q in (node.items() if isinstance(node, dict) else []):
        if not isinstance(q, dict) or q.get("verdict") or q.get("doneAt"): continue
        if now - (q.get("askedAt") or 0) > JEV_FRESH_MS: continue
        out.append({"id": qid, "session": q.get("session") or "", "askedAt": q.get("askedAt") or 0,
                    "result": str(q.get("result") or "")[-4000:], "sessionTitle": str(q.get("sessionTitle") or "")[:120],
                    "sessionStatus": str(q.get("sessionStatus") or "")[:40], "sessionSummary": str(q.get("sessionSummary") or "")[:600]})
    return sorted(out, key=lambda q: q["askedAt"])[-10:]


def snapshot(args, full, cache):
    """full: read every session row (finds new owners and open questions); else only the rows agents own, like the
    earlier watcher, so a look every 3 s stays cheap."""
    if full or "owners" not in cache:
        rows = firebase.read(APP + "/data/sessions") or {}
        owners = cache["owners"] = merge_owners(args.get("owners"), rows)
    else:
        owners = cache["owners"]
        rows = {sid: firebase.read(APP + "/data/sessions/" + sid) or {} for sid in owners}
    work = (api("GET", "/work").get("sessions") or {})
    report = set(args.get("sessions") or []) | set(owners)
    cards = pending_cards(rows, owners)
    if full:
        cache["asks"] = pending_asks(rows, owners, set(card_owners().values()), work)
    snap = {"sessions": session_states(rows, sorted(report), work), "cards": cards, "asks": cache.get("asks") or [],
            "owners": owners}
    if args.get("jev"):
        snap["jev"] = jev_questions()
    return snap


def signature(snap):
    sess = {k: [v["status"], v["updatedAt"], v["work"].get("state"), v["work"].get("active"), v["work"].get("approvals"),
                v["work"].get("jobs"), v["work"].get("pendingResults")] for k, v in snap["sessions"].items()}
    cards = sorted(str(c["card"]) for c in snap["cards"])
    asks = sorted(str(x["ask"]) for x in snap["asks"])
    jev = sorted(str(x["id"]) for x in snap.get("jev") or [])
    return hashlib.sha1(json.dumps([sess, cards, asks] + ([jev] if jev else []), sort_keys=True, default=str).encode()).hexdigest()[:16]


def cmd_watch(args):
    since, limit = args.get("since") or "-", float(args.get("max") or 240)
    t0, n, cache = time.time(), 0, {}
    if args.get("jev"):                                   # the live bridge answers Studio's Jev questions: Studio may ask
        try: firebase.update(APP + "/background-work", {"jevAlive": int(time.time() * 1000)}, track_history=False)
        except Exception: pass
    while True:
        snap = snapshot(args, n % 4 == 0, cache)          # every 4th look reads everything (open questions, new owners)
        sig = signature(snap)
        if sig != since or time.time() - t0 > limit:
            out(dict(snap, sig=sig, changed=sig != since, secs=round(time.time() - t0, 1), looks=n + 1))
            return
        n += 1
        time.sleep(3)


def cmd_jev_verdict(args):
    """The bridge's answer to a Studio Jev question: verdict turn|skip and Jev's P(nothing)."""
    qid, verdict = str(args.get("id") or ""), args.get("verdict")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", qid) or verdict not in ("turn", "skip"):
        out({"ok": False, "error": "bad id or verdict"}); return
    q = firebase.read(APP + "/background-work/jev/" + qid)
    if not isinstance(q, dict):
        out({"ok": False, "error": "no such question"}); return
    if q.get("verdict") or q.get("doneAt"):
        out({"ok": True, "already": q.get("verdict") or "done"}); return
    p = args.get("p")
    firebase.update(APP + "/background-work/jev/" + qid, {"verdict": verdict, "p": p if isinstance(p, (int, float)) else None,
                                                          "by": "jev", "at": int(time.time() * 1000)}, track_history=False)
    out({"ok": True, "verdict": verdict})


def cmd_answer_card(args):
    import mana_terminal as MT
    cid, decision = str(args.get("card") or ""), args.get("decision")
    if not cid.isalnum() or decision not in ("approve", "reject"):
        return out({"result": "refused", "error": "bad card id or decision"})
    card = next((c for c in MT.cards() if c.get("id") == cid), None)
    if not card:
        return out({"result": "gone"})
    word = ("yes" if card.get("kind") in ("danger", "protected", "guard") else "y") if decision == "approve" else "n"
    try:
        r = MT.answer(cid, word)
    except Exception as e:
        return out({"result": "error", "error": type(e).__name__ + ": " + str(e)[:300]})
    time.sleep(1.5)
    still = any(c.get("id") == cid for c in MT.cards())
    out({"result": "error" if still else "answered", "sent": word, "bridge": r, "stillWaiting": still,
         "machine": card.get("label"), "kind": card.get("kind")})


def find_ask(args):
    rows = firebase.read(APP + "/data/sessions") or {}
    owners = merge_owners(args.get("owners"), rows)
    item = next((x for x in pending_asks(rows, owners, set(card_owners().values())) if x["ask"] == args.get("ask")), None)
    sid = args.get("session")
    if item or not sid or args.get("action") not in ("approve", "reject", "_text"):
        return item, rows
    # The session may have taken a background-job wake since the card (a new automation turn, so a new reply and a new
    # ask id) without anyone answering. Still Nima's open question when the asked reply is among the chat's recent
    # messages and only job wake-ups came after it. Any other message after it = answered = gone.
    s0 = rows.get(sid) or {}
    if s0 and not s0.get("archived") and s0.get("chatId"):
        ms = firebase.read(UID + "/chats/" + s0["chatId"] + "/messages", limit_to_last=40) or {}
        keys = sorted(k for k in ms if k != "__root__")
        hit = next((i for i, k in enumerate(keys) if hashlib.sha1(("q:%s:%s" % (sid, k)).encode()).hexdigest()[:12] == args.get("ask")), None)
        wake = lambda m: m.get("author") == "automation" and "JOB_POLICY: Studio wake-up" in str(m.get("content") or "")
        if hit is not None and all((ms[k] or {}).get("sender") != "user" or wake(ms[k] or {}) for k in keys[hit + 1:]):
            return {"session": sid, "kind": "question", "title": s0.get("title"), "viaWake": True}, rows
    return None, rows


def cmd_answer_ask(args):
    item, rows = find_ask(args)
    if not item:
        return out({"result": "gone", "detail": "this question is no longer waiting in Studio; nothing sent"})
    import studio_messages as m, studio_query_limit as Q
    sid, act, text, record = item["session"], args.get("action"), (args.get("text") or "").strip(), None
    if item["kind"] == "question":
        if act == "approve": body = "Yes, go ahead."
        elif act == "reject": body = "No, don't do that."
        elif act == "_text" and text: body = text
        else: return out({"result": "refused", "detail": "no usable answer"})
    else:
        page = firebase.read(APP + "/data/decisions/" + sid + "/" + item["page"]) or {}
        rnd = (page.get("rounds") or {}).get(item["round"]) or {}
        qs = arr(rnd.get("questions"))
        if act == "_text" and text:
            body = "Decision page answer \u00b7 " + str(page.get("title")) + " \u00b7 page " + item["page"] + "\n" + text
        elif act == "send":
            vals = args.get("values") or {}; picks = {}
            lines = ["Decision page answers \u00b7 " + str(page.get("title")) + " \u00b7 round " + str(rnd.get("n") or item["round"].lstrip("r")) + " (page " + item["page"] + ")"]
            for i, q in enumerate(qs):
                opts = arr(q.get("options")); rec = next((o for o in opts if o.get("recommended")), opts[0] if opts else {})
                want = vals.get(q.get("id"))
                o = next((o for o in opts if o.get("label") == want or (str(o.get("label")) + " (recommended)") == want), None) or rec
                picks[q["id"]] = o.get("value")
                lines.append(str(i + 1) + ". " + str(q.get("title")) + "\n   \u2192 " + str(o.get("label")) + (" (recommended)" if o.get("recommended") else ""))
            kd = arr(rnd.get("decided"))
            if kd: lines.append("Decided by the agent (" + str(len(kd)) + "): all kept")
            lines.append("Notes\n   \u2192 (none; answered from OpenBot)")
            body = "\n".join(lines)
            record = {"picks": picks, "notes": {}, "decided": {}, "note": "", "text": body, "changed": False}
        else: return out({"result": "refused", "detail": "no usable answer"})
    dest = m.ensure_chat(CFG, sid)
    try: token = Q.rpc("begin", session=sid, chat=dest["chatId"], request="owner-" + uuid.uuid4().hex, body=body)["token"]
    except Exception: token = None
    payload = m.target_header(CFG, dest) + (Q.context_line(token) if token else "") + "---\n" + body
    try:
        from studio_query_guard import ask
        model = dest.get("model") or "auto"
        h = ask(dest["chatId"], payload, model=model, path=(APP.split("/file-system/", 1)[1] + "/data/sessions/" + sid),
                effort=dest.get("effort") if model != "auto" else None, verbose=False, notify=False)
    except Exception as e:
        return out({"result": "error", "detail": "send outcome unknown; inspect, never resend: " + str(e)[:300]})
    now = int(time.time() * 1000)
    if record:
        at = "decisions/" + sid + "/" + item["page"]
        try:
            firebase.update(APP + "/data", {at + "/rounds/" + item["round"] + "/answers/a" + str(now): dict(record, sentAt=now, by=UID),
                                            at + "/updatedAt": now, "sessions/" + sid + "/decision": None})
        except Exception as e: record = {"recordError": str(e)[:200]}
    firebase.update(APP + "/data/sessions/" + sid, {"status": "working", "lastUserAt": now, "updatedAt": now,
                                                    "askAnswered": {"ask": item["ask"], "kind": item["kind"], "at": now}})
    out({"result": "answered", "session": sid, "sent": body[:600], "messageId": getattr(h, "message_id", None) or "",
         "viaWake": bool(item.get("viaWake"))})


# ---------------------------------------------------------------- the mana_studio agent tool


def projects():
    """Live Studio projects by slug: {slug: {slug, name, dir, machine}}; machine None = this Studio's own machine."""
    raw = firebase.read(APP + "/data/config/projects") or {}
    return {k: {"slug": k, "name": v.get("name") or k, "dir": v.get("dir"), "machine": v.get("machine") or None}
            for k, v in raw.items() if isinstance(v, dict) and v.get("dir")}


def cmd_projects(args):
    out({"ok": True, "device": CFG.get("device_label"), "projects": sorted(projects().values(), key=lambda p: (p["name"].lower(), p["slug"]))})


def worktree_key(name):
    return "w" + "_".join(format(ord(c), "x") for c in str(name))


def b36(n):
    res = ""
    while n: n, r = divmod(n, 36); res = "0123456789abcdefghijklmnopqrstuvwxyz"[r] + res
    return res or "0"


def sender(agent):
    slug = re.sub(r"[^a-z0-9]+", "-", str(agent).lower()).strip("-")[:40] or "agent"
    return {"id": "openbot-" + slug, "title": str(agent)[:80] + " (OpenBot agent)", "TASK_NODE": "", "chatId": ""}


def send_as(sid, text, agent):
    """One message to a session from an OpenBot agent, shown under the agent's name. No reply wake: the OpenBot
    bridge wakes the agent when the session finishes. Same steps as Studio's own peer and liaison messages."""
    import studio_messages as m
    m.checked_key(sid)
    if not isinstance(text, str) or not text.strip() or len(text) > 30000:
        return {"ok": False, "error": "message must be nonempty text, at most 30000 characters"}
    dest = m.ensure_chat(CFG, sid)
    who = sender(agent)
    tid, eid = "t" + uuid.uuid4().hex, "e" + uuid.uuid4().hex
    ctx = {"id": tid, "hop": 1, "reply": False}
    m.save_event(APP, tid, eid, {"from": who, "to": m.identity(CFG, dest), "text": text, "status": "sending", "hop": 1,
                                 "expectReply": False, "chatId": dest["chatId"], "messageId": "", "queueId": ""}, created=m.now_ms())
    payload = (m.target_header(CFG, dest) + "FROM_SESSION: " + m.line(who) + "\nTHREAD: " + m.line(ctx) + "\n" + m.POLICY + "\n---\n" + text)
    try:
        import studio_query_limit as Q
        a = Q.rpc("begin", session=sid, chat=dest["chatId"], request="openbot-" + eid, body=text)
        payload = Q.stamp(payload, a["token"])
    except Exception:
        pass
    res = {"threadId": tid, "eventId": eid, "chatId": dest["chatId"]}
    try:
        from studio_query_guard import ask
        model = dest.get("model") or "auto"
        h = ask(dest["chatId"], payload, model=model, path=(APP.split("/file-system/", 1)[1] + "/data/sessions/" + sid),
                effort=dest.get("effort") if model != "auto" else None, verbose=False, notify=False)
    except Exception as exc:
        name = type(exc).__name__
        patch = {"status": "failed" if name == "QueryLimitReached" else "unknown",
                 "error": ("Studio's query limit: " if name == "QueryLimitReached" else "send outcome uncertain; check status before sending again: ") + str(exc)[:300]}
        m.save_event(APP, tid, eid, patch)
        return dict(res, ok=False, **patch)
    patch = {"messageId": h.message_id or "", "queueId": h.queue_id or "",
             "status": "queued" if h.queue_id and not h.message_id else "delivered"}
    m.save_event(APP, tid, eid, patch)
    return dict(res, ok=True, **patch)


def cmd_start(args):
    out(start_session(args))


def start_session(args):
    """args: agent, project (slug in this account), title, brief, model, effort, approval, group (sidebar group name or None)."""
    model = args.get("model") or CAPTAIN_MODEL
    effort = args.get("effort") or firebase.read(APP + "/data/config/defaultEffort") or "high"
    if effort in GATED_EFFORT and not args.get("effort"): effort = "high"      # an account default never needs a card
    gate = gate_check(model, effort, args.get("approval"))
    if not gate["ok"]: return gate
    p = projects().get(args.get("project"))
    if not p:
        return {"ok": False, "error": "unknown project slug %r in this account" % args.get("project")}
    now = int(time.time() * 1000)
    import random, string
    sid = "s" + b36(now) + "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(4))
    agent, slug, d = args["agent"], p["slug"], p["dir"]
    row = {"id": sid, "title": args["title"] + " \u00b7 " + agent, "startedBy": agent, "titleAuto": False, "folder": slug, "dir": d,
           "worktrees": {worktree_key(slug): {"name": slug, "dir": d}}, "status": "idle", "model": model, "effort": effort,
           "createdAt": now, "updatedAt": now, "metadata": {"type": "entry", "createdAt": now, "updatedAt": now}}
    if p["machine"]: row["machine"] = p["machine"]
    if gate.get("approval"): row["modelApproval"] = gate["approval"]
    if args.get("group"):
        for gid, g in (firebase.read(APP + "/data/groups") or {}).items():
            if isinstance(g, dict) and g.get("name") == args["group"]:
                row["group"] = gid; row["order"] = 0; break
    firebase.write(APP + "/data/sessions/" + sid, row)
    brief = ("CAPTAIN: %s (an OpenBot agent that started this session and will read your summary). Report with your "
             "normal status and summary.\n\n%s" % (agent, args["brief"]))
    sent = send_as(sid, brief, agent)
    return {"ok": bool(sent.get("ok")), "session": sid, "project": slug, "machine": p["machine"] or CFG.get("device_label"),
            "dir": d, "model": model, "effort": effort, "send": sent}


CAPTAIN_MODEL = "anthropic/claude-opus-5-5"   # Nima's rule: captain sessions run at most on Opus 5.5


def model_ok(m):
    return m == CAPTAIN_MODEL or bool(re.fullmatch(r"anthropic/claude-(sonnet|haiku)-[0-9][0-9a-z.-]*", m or ""))


# Model and effort gate (Nima, 14 Dec 2026). Same rules as Studio's model_gate.py: free = Haiku/Sonnet/Opus 5.5 at
# low/medium/high; Fable, Astra and effort xhigh/max need Nima's yes, which OpenBot's mana_studio asks with a card in the
# calling agent's chat and then passes here as approval {by: "nima", ref}. Anything else is refused.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
GATED_EFFORT = ("xhigh", "max")
GATED_MODEL = re.compile(r"fable|astra", re.I)
FREE_MODELS = ("anthropic/claude-haiku-5-5", "anthropic/claude-sonnet-5-5", "anthropic/claude-opus-5-5")


def gate_check(model, effort, approval=None):
    """{ok: True[, approval]} or {ok: False, error[, approval: "needed"]}."""
    if effort is not None and effort not in EFFORTS:
        return {"ok": False, "error": "effort must be one of " + ", ".join(EFFORTS)}
    why = (["model " + model] if model and GATED_MODEL.search(model) else []) + (["effort " + effort] if effort in GATED_EFFORT else [])
    if why:
        if isinstance(approval, dict) and approval.get("by") == "nima":
            return {"ok": True, "approval": {"model": model, "effort": effort, "by": "nima", "ref": str(approval.get("ref") or "")[:80],
                                             "at": int(time.time() * 1000)}}
        return {"ok": False, "approval": "needed", "error": "needs Nima's yes: " + " and ".join(why) +
                " (Fable, Astra and effort above high need his approval)"}
    if model not in FREE_MODELS:
        return {"ok": False, "error": "model %s is not allowed: use %s" % (model, ", ".join(FREE_MODELS))}
    if model == "anthropic/claude-haiku-5-5" and effort not in (None, "low", "medium", "high"):
        return {"ok": False, "error": "Haiku takes effort low/medium/high"}
    return {"ok": True}


def row_gate_ok(row):
    """A session's current model/effort may run: free, or gated with Nima's matching approval on the row."""
    m, e = row.get("model") or CAPTAIN_MODEL, row.get("effort")
    a = row.get("modelApproval") if isinstance(row.get("modelApproval"), dict) else {}
    if a.get("by") in ("nima", "studio-ui") and a.get("model") == m and (a.get("effort") or None) == (e or None): return True
    return gate_check(m, e)["ok"]


def cmd_set_model(args):
    """args: session, model?, effort?, approval? Applies from the session's next turn (a running turn keeps its own)."""
    sid = args.get("session") or ""
    row = firebase.read(APP + "/data/sessions/" + sid) or {}
    if not row: return out({"ok": False, "error": "no such session in this account"})
    if not args.get("model") and not args.get("effort"): return out({"ok": False, "error": "set_model needs model and/or effort"})
    model = args.get("model") or row.get("model") or CAPTAIN_MODEL
    effort = args.get("effort") or row.get("effort") or "high"
    gate = gate_check(model, effort, args.get("approval"))
    if not gate["ok"]: return out(gate)
    patch = {"model": model, "effort": effort, "modelApproval": gate.get("approval"), "metadata/updatedAt": int(time.time() * 1000)}
    firebase.update(APP + "/data/sessions/" + sid, patch)
    out({"ok": True, "session": sid, "model": model, "effort": effort,
         "from": {"model": row.get("model"), "effort": row.get("effort")}, "note": "applies from the next turn"})


def handoff_brief(row, last_reply, brief, sid):
    try:
        import handoff                               # Studio's own builder (Studio release with handoff.py)
        return handoff.build(row, last_reply, brief, sid)
    except Exception:
        lines = ['HANDOFF from session "%s" (%s). Continue from here; do not redo finished work.' % (row.get("title"), sid)]
        for k in ("status", "summary", "receipt"):
            if row.get(k): lines.append("Old %s: %s" % (k, str(row.get(k))[:300]))
        lines += ["- [%s] %s" % (t["status"], t["content"]) for t in open_todos(row, 20)]
        if last_reply: lines += ["Last reply of the old session (for context only):", str(last_reply)[-1500:]]
        return "\n".join(lines + ["", "NEW JOB:", str(brief or "").strip() or "(continue the open todos above)"])


def cmd_handoff(args):
    """args: agent, session (the old one), brief (the new job), title?, model?, effort?, approval?, group?
    One job per session: start a fresh session on the same project with a short handoff brief, then mark the old one
    handed off (archived unless something of it still runs)."""
    sid = args.get("session") or ""
    old = firebase.read(APP + "/data/sessions/" + sid) or {}
    if not old: return out({"ok": False, "error": "no such session in this account"})
    if not old.get("folder") or old.get("folder") not in projects():
        return out({"ok": False, "error": "the old session's project %r is not a project here" % old.get("folder")})
    _mid, txt, _ts = last_ai(old["chatId"]) if old.get("chatId") else (None, "", 0)
    title = args.get("title") or re.sub(r" \u00b7 [^\u00b7]+$", "", str(old.get("title") or "")) + " (cont.)"
    new = start_session({"agent": args["agent"], "project": old["folder"], "title": title[:120],
                         "brief": handoff_brief(old, txt or "", args.get("brief"), sid),
                         "model": args.get("model") or old.get("model") or CAPTAIN_MODEL,
                         "effort": args.get("effort") or old.get("effort"), "approval": args.get("approval"),
                         "group": args.get("group")})
    if not new.get("ok") or not new.get("session"): return out(new)
    w = (api("GET", "/work").get("sessions") or {}).get(sid) or {}
    running = w.get("state") == "running" or bool(w.get("active")) or bool(w.get("pendingResults"))
    now = int(time.time() * 1000)
    patch = {"handedOffTo": new["session"], "handedOffAt": now, "metadata/updatedAt": now}
    if not running and not old.get("keep"):
        patch.update(archived=True, archivedAt=now, archivedBy="handoff to " + new["session"])
    firebase.update(APP + "/data/sessions/" + sid, patch)
    out(dict(new, handedOffFrom=sid, oldArchived=bool(patch.get("archived"))))


def cmd_send(args):
    sid = args.get("session") or ""
    row = firebase.read(APP + "/data/sessions/" + sid) or {}
    if not row:
        return out({"ok": False, "error": "no such session in this account"})
    note = None
    if not row_gate_ok(row):   # a session on a gated or unknown model without Nima's yes: move it down before it spends a query
        eff = row.get("effort") if row.get("effort") not in GATED_EFFORT else "high"
        mod = row.get("model") if gate_check(row.get("model") or CAPTAIN_MODEL, None)["ok"] else CAPTAIN_MODEL
        firebase.update(APP + "/data/sessions/" + sid, {"model": mod, "effort": eff})
        note = "session %s/%s -> %s/%s (Fable, Astra and effort above high need Nima's yes)" % (row.get("model"), row.get("effort"), mod, eff)
    res = send_as(sid, "CAPTAIN: %s\n\n%s" % (args["agent"], args["text"]), args["agent"])
    if note: res["note"] = note
    out(res)


def recent(chat, n):
    ms = firebase.read(UID + "/chats/" + chat + "/messages", limit_to_last=max(n, 1) + 2) or {}
    rows = sorted((v for k, v in ms.items() if k != "__root__" and isinstance(v, dict)), key=lambda v: int(v.get("timestamp") or 0))
    res = []
    for v in rows[-n:]:
        text = v.get("content") or "".join(str(e.get("content") or "") for e in arr(v.get("streamEvents")) if e.get("type") == "content")
        res.append({"from": v.get("sender"), "generating": v.get("isGenerating"), "at": v.get("timestamp"), "text": text[:1500]})
    return res


def cmd_status(args):
    sid = args.get("session") or ""
    s = firebase.read(APP + "/data/sessions/" + sid) or {}
    if not s:
        return out({"ok": False, "error": "no such session in this account"})
    w = (api("GET", "/work").get("sessions") or {}).get(sid) or {}
    rc = s.get("receipt")
    out({"ok": True, "title": s.get("title"), "status": s.get("status"), "summary": s.get("summary"), "receipt": rc,
         "receiptMissing": (not rc) and s.get("status") in ("idle", "review") and w.get("state") != "running",
         "updatedAt": s.get("updatedAt"), "model": s.get("model"),
         "work": {k: w.get(k) for k in WORK_KEYS}, "effort": s.get("effort"), "todos": open_todos(s),
         "waitingForApproval": (w.get("approvals") or 0) > 0,
         "recent": recent(s["chatId"], int(args.get("last") or 3)) if s.get("chatId") else []})


def cmd_stop(args):
    sid = args.get("session") or ""
    w = (api("GET", "/work").get("sessions") or {}).get(sid) or {}
    res = []
    for iid, it in (w.get("items") or {}).items():
        if it.get("state") in TERMINAL: continue
        res.append(dict({"item": iid, "kind": it.get("kind")}, **api("POST", "/work/stop", {"session": sid, "id": iid})))
    out({"ok": True, "stopped": res})


def cmd_usage(args):
    """Studio queries used in the last 24 h by the given sessions (this account's query ledger)."""
    want, cut, used = set(args.get("sessions") or []), time.time() - 86400, 0
    try:
        ledger = json.loads((STUDIO / "state" / "query-limit.json").read_text()).get("messages") or {}
    except Exception:
        ledger = {}
    for r in ledger.values():
        if isinstance(r, dict) and r.get("session") in want and (r.get("at") or 0) >= cut:
            used += int(r.get("used") or 0)
    out({"ok": True, "used": used})


def cmd_probe(args):
    """For moving a session between accounts: is it quiet here, which messages its chat has, which machines are paired."""
    sid = args.get("session") or ""
    row = firebase.read(APP + "/data/sessions/" + sid) or {}
    res = {"ok": True, "exists": bool(row), "archived": bool(row.get("archived")), "folder": row.get("folder"),
           "title": row.get("title"), "device": CFG.get("device_label")}
    try:
        from studio_session import session_machine
        res["machine"] = session_machine(CFG, row)
    except Exception:
        res["machine"] = row.get("machine") or CFG.get("device_label")
    w = (api("GET", "/work").get("sessions") or {}).get(sid) or {}
    res["work"] = {k: w.get(k) for k in WORK_KEYS}
    if row.get("chatId"):
        meta = firebase.read(UID + "/chats-metadata/" + row["chatId"]) or {}
        ms = firebase.read(UID + "/chats/" + row["chatId"] + "/messages", shallow=True) or {}
        res["generating"] = bool(meta.get("isGenerating"))
        res["messages"] = sorted(k for k in ms if k != "__root__")
    try:
        import mana_terminal as MT
        devs = (MT.devices() or {}).get("devices") or {}
        res["policies"] = {str(d.get("label")): d.get("policy") for d in devs.values() if isinstance(d, dict)}
    except Exception as exc:
        res["policies"] = None; res["machinesError"] = str(exc)[:200]
    out(res)


def main():
    cmd = sys.argv[1]
    args = json.loads(base64.b64decode(sys.argv[2]).decode()) if len(sys.argv) > 2 else {}
    {"watch": cmd_watch, "answer-card": cmd_answer_card, "answer-ask": cmd_answer_ask, "projects": cmd_projects,
     "start": cmd_start, "set-model": cmd_set_model, "handoff": cmd_handoff, "send": cmd_send, "status": cmd_status, "stop": cmd_stop, "probe": cmd_probe, "usage": cmd_usage,
     "jev-verdict": cmd_jev_verdict}[cmd](args)


if __name__ == "__main__":
    main()
