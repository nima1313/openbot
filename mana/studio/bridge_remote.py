"""ManaBot Studio bridge: the part that runs inside a Mana sandbox (nima, nima2, sajad).

OpenBot's Mana bridge (src/main/mana/studio-bridge.ts) uploads this file to /workspace/.manabot-bridge/ in each account
through the hub and calls it there. It reads Mana Studio and Mana Terminal and answers them; it never deletes anything.

  bridge_remote.py watch  <base64 JSON {since, max, owners: {sid: [agent names]}, sessions: [sid]}>
      Long-poll: returns as soon as something an agent or Nima cares about changed, or after max seconds:
      {"sig", "changed", "cards": [...], "asks": [...], "sessions": {sid: state}, "owners": {sid: [names]}}
  bridge_remote.py answer-card <base64 JSON {card, decision: approve|reject}>
  bridge_remote.py answer-ask  <base64 JSON {ask, session, action: approve|reject|send|_text, text, values}>
      Relay Nima's press once. Results: answered | gone (no longer waiting; nothing sent) | refused | error.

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


def pending_asks(rows, owners, carded):
    """Questions for Nima in agent-linked sessions: an unanswered decision page, or a finished reply that waits on him
    (status needs-you/blocked, an off-spec status, or 'working' whose reply ends by asking him)."""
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
        mid, txt, ts = last_ai(s["chatId"])
        if not mid or not txt.strip(): continue
        if st == "working":
            tail = txt[-900:]
            if not (ASK_RE.search(tail) or "?" in tail[-400:]): continue
        if ts and (s.get("updatedAt") or 0) - ts > 15 * 60000: continue
        fp = "q:%s:%s" % (sid, mid)
        res.append(dict(base, ask=hashlib.sha1(fp.encode()).hexdigest()[:12], kind="question", status=st,
                        messageId=mid, question=txt[-1800:]))
    return res


def receipt_kind(r):
    r = r.get("kind") if isinstance(r, dict) else r
    return None if r in (None, "", False) else str(r)[:200]


def session_states(rows, sids, work):
    res = {}
    for sid in sids:
        s = rows.get(sid)
        if not isinstance(s, dict): continue
        w = work.get(sid) or {}
        res[sid] = {"title": s.get("title"), "status": s.get("status"), "summary": (s.get("summary") or "")[:600],
                    "updatedAt": s.get("updatedAt"), "createdAt": s.get("createdAt"), "archived": bool(s.get("archived")),
                    "receipt": receipt_kind(s.get("receipt")),
                    "work": {k: w.get(k) for k in ("state", "active", "agents", "jobs", "approvals")}}
    return res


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
        cache["asks"] = pending_asks(rows, owners, set(card_owners().values()))
    return {"sessions": session_states(rows, sorted(report), work), "cards": cards, "asks": cache.get("asks") or [],
            "owners": owners}


def signature(snap):
    sess = {k: [v["status"], v["updatedAt"], v["work"].get("state"), v["work"].get("active"), v["work"].get("approvals"),
                v["work"].get("jobs")] for k, v in snap["sessions"].items()}
    cards = sorted(str(c["card"]) for c in snap["cards"])
    asks = sorted(str(x["ask"]) for x in snap["asks"])
    return hashlib.sha1(json.dumps([sess, cards, asks], sort_keys=True, default=str).encode()).hexdigest()[:16]


def cmd_watch(args):
    since, limit = args.get("since") or "-", float(args.get("max") or 240)
    t0, n, cache = time.time(), 0, {}
    while True:
        snap = snapshot(args, n % 4 == 0, cache)          # every 4th look reads everything (open questions, new owners)
        sig = signature(snap)
        if sig != since or time.time() - t0 > limit:
            out(dict(snap, sig=sig, changed=sig != since, secs=round(time.time() - t0, 1), looks=n + 1))
            return
        n += 1
        time.sleep(3)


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
    firebase.update(APP + "/data/sessions/" + sid, {"status": "working", "lastUserAt": now, "updatedAt": now})
    out({"result": "answered", "session": sid, "sent": body[:600], "messageId": getattr(h, "message_id", None) or "",
         "viaWake": bool(item.get("viaWake"))})


def main():
    cmd = sys.argv[1]
    args = json.loads(base64.b64decode(sys.argv[2]).decode()) if len(sys.argv) > 2 else {}
    {"watch": cmd_watch, "answer-card": cmd_answer_card, "answer-ask": cmd_answer_ask}[cmd](args)


if __name__ == "__main__":
    main()
