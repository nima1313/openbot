
const SERVICE = 'manabot-control';
const MODEL_NOTES = {
  'claude-sonnet-5-5': 'Balanced default for agents',
  'claude-opus-5-5': 'Hardest work, highest cost',
  'claude-fable-5-2': 'Deep reasoning',
  'claude-haiku-5-5': 'Fast and cheap',
  'gpt-6-sol': 'GPT, tools without reasoning',
  'gpt-6.1-terra': 'GPT, tools without reasoning',
  'gpt-6-luna': 'Fast GPT',
  'gpt-5.6-sol': 'Older GPT',
};

function fmtNum(n) {
  if (n == null) return '0';
  if (n >= 1e6) return (n / 1e6).toFixed(1) + 'M';
  if (n >= 1e3) return (n / 1e3).toFixed(1) + 'k';
  return String(n);
}
function fmtBytes(n) {
  if (n == null) return '?';
  if (n >= 1e9) return (n / 1e9).toFixed(1) + ' GB';
  return Math.round(n / 1e6) + ' MB';
}
function ago(ms) {
  if (!ms) return 'never';
  const s = Math.round((Date.now() - ms) / 1000);
  if (s < 60) return s + 's ago';
  if (s < 3600) return Math.round(s / 60) + 'm ago';
  if (s < 86400) return Math.round(s / 3600) + 'h ago';
  return Math.round(s / 86400) + 'd ago';
}

function Mark({ size = 40, live }) {
  return (
    <svg width={size} height={size} viewBox="0 0 64 64" aria-hidden="true">
      <rect x="3" y="3" width="58" height="58" rx="16" fill="#0d1220" />
      <rect x="15" y="20" width="34" height="26" rx="9" fill="none" stroke="#c9d6f2" strokeWidth="3" />
      <circle cx="26" cy="33" r="3" fill={live ? '#7ee0b5' : '#5b6578'} />
      <circle cx="38" cy="33" r="3" fill={live ? '#7ee0b5' : '#5b6578'} />
      <path d="M32 20v-6" stroke="#c9d6f2" strokeWidth="3" strokeLinecap="round" />
      <path d="M37.5 11.5a5.5 5.5 0 1 1-6.2-5.4a4.3 4.3 0 0 0 6.2 5.4z" fill="#e8c27a" />
    </svg>
  );
}

function useControl() {
  const { url, error } = useIngressUrl(SERVICE, { ttlSeconds: 7 * 86400 });
  const call = React.useCallback(async (path, options = {}) => {
    if (!url) throw new Error('ManaBot control is not reachable yet.');
    const token = await FS.auth.currentUser.getIdToken();
    const res = await fetch(url + path, {
      method: options.method || 'GET',
      headers: { Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' },
      body: options.body ? JSON.stringify(options.body) : undefined,
    });
    const text = await res.text();
    let data;
    try { data = JSON.parse(text); } catch (e) { data = { error: text.slice(0, 300) }; }
    if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
    return data;
  }, [url]);
  return { ready: !!url, error, call };
}

function Pill({ tone, children, tc }) {
  const colors = {
    good: { bg: 'rgba(52,168,120,0.14)', fg: '#3aa877' },
    warn: { bg: 'rgba(214,158,46,0.16)', fg: '#c98b1c' },
    bad: { bg: 'rgba(220,80,80,0.14)', fg: '#d15555' },
    idle: { bg: 'rgba(127,127,127,0.14)', fg: tc.sTextMuted || '#888' },
  }[tone || 'idle'];
  return <span style={{ background: colors.bg, color: colors.fg }} className="inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-xs font-medium">
    <span style={{ background: colors.fg }} className="inline-block h-1.5 w-1.5 rounded-full" />{children}
  </span>;
}

function Section({ title, aside, children, tc }) {
  return (
    <section className={'border-t ' + tc.border + ' pt-5 pb-6'}>
      <div className="mb-3 flex items-baseline justify-between gap-3">
        <h2 className={'text-[13px] font-semibold uppercase tracking-[0.08em] ' + tc.textMuted}>{title}</h2>
        {aside}
      </div>
      {children}
    </section>
  );
}

function Button({ children, onClick, disabled, primary, tc, title }) {
  return (
    <button title={title} onClick={onClick} disabled={disabled}
      className={'rounded-full px-4 py-1.5 text-sm font-medium transition-opacity disabled:opacity-40 ' +
        (primary ? 'bg-[#2f6bff] text-white hover:opacity-90' : 'border ' + tc.border + ' ' + tc.text + ' hover:opacity-80')}>
      {children}
    </button>
  );
}

function SignIn({ call, tc, onDone }) {
  const [email, setEmail] = React.useState('nima1313yt2@gmail.com');
  const [name, setName] = React.useState('ManaBot');
  const [challenge, setChallenge] = React.useState(null);
  const [code, setCode] = React.useState('');
  const [busy, setBusy] = React.useState(false);
  const [err, setErr] = React.useState(null);
  const [note, setNote] = React.useState(null);

  const message = (r) => r.message || ({
    invalid_email: 'Enter a valid email address.', invalid_name: 'The name needs 6 to 32 characters.',
    signed_in: 'This server is already signed in.', invalid_code: 'The code is not right.',
  }[r.error]) || ('OpenBot refused: ' + (r.error || r.status));

  const start = async () => {
    setBusy(true); setErr(null);
    try {
      const r = await call('/login/start', { method: 'POST', body: { email, name } });
      if (r.status !== '200') throw new Error(message(r));
      setChallenge(r.challenge); setNote('OpenBot sent a code to ' + email + '.');
    } catch (e) { setErr(e.message); } finally { setBusy(false); }
  };
  const verify = async () => {
    setBusy(true); setErr(null);
    try {
      const r = await call('/login/verify', { method: 'POST', body: { challenge, code, name } });
      if (r.status !== '200') throw new Error(message(r));
      setNote('Signed in. Publishing the server…'); onDone();
    } catch (e) { setErr(e.message); } finally { setBusy(false); }
  };
  const field = 'w-full rounded-lg border bg-transparent px-3 py-2 text-sm outline-none focus:ring-2 focus:ring-[#2f6bff]/40 ' + tc.border + ' ' + tc.text;
  return (
    <div className="max-w-md">
      <p className={'mb-4 text-sm leading-relaxed ' + tc.textMuted}>
        Sign the server in to your OpenBot account once. Then it shows in your server list in the OpenBot app and at openbot.run/app. Chats, files and agents stay here on Mana.
      </p>
      {!challenge ? (
        <div className="space-y-3">
          <label className="block"><span className={'mb-1 block text-xs ' + tc.textMuted}>Email</span>
            <input className={field} value={email} onChange={(e) => setEmail(e.target.value)} /></label>
          <label className="block"><span className={'mb-1 block text-xs ' + tc.textMuted}>Server name</span>
            <input className={field} value={name} onChange={(e) => setName(e.target.value)} /></label>
          <Button primary tc={tc} onClick={start} disabled={busy || !email || name.length < 6}>{busy ? 'Sending…' : 'Send sign-in code'}</Button>
        </div>
      ) : (
        <div className="space-y-3">
          <label className="block"><span className={'mb-1 block text-xs ' + tc.textMuted}>Code from the email</span>
            <input autoFocus className={field + ' font-mono tracking-[0.3em]'} value={code} onChange={(e) => setCode(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter' && code) verify(); }} /></label>
          <div className="flex gap-2">
            <Button primary tc={tc} onClick={verify} disabled={busy || !code}>{busy ? 'Checking…' : 'Sign in'}</Button>
            <Button tc={tc} onClick={() => { setChallenge(null); setCode(''); setNote(null); }}>Back</Button>
          </div>
        </div>
      )}
      {note && <p className={'mt-3 text-sm ' + tc.textMuted}>{note}</p>}
      {err && <p className="mt-3 text-sm text-[#d15555]">{err}</p>}
    </div>
  );
}

function Logs({ call, tc }) {
  const [service, setService] = React.useState('manabot-server');
  const [lines, setLines] = React.useState(null);
  const [err, setErr] = React.useState(null);
  const load = React.useCallback(async () => {
    try { const r = await call('/logs?lines=150&service=' + service); setLines(r.lines); setErr(null); }
    catch (e) { setErr(e.message); }
  }, [call, service]);
  React.useEffect(() => { load(); }, [load]);
  return (
    <div>
      <div className="mb-2 flex flex-wrap gap-2">
        {['manabot-server', 'manabot-gateway', 'manabot-control', 'manabot-sync'].map((s) => (
          <button key={s} onClick={() => setService(s)}
            className={'rounded-full px-3 py-1 text-xs ' + (s === service ? 'bg-[#2f6bff] text-white' : 'border ' + tc.border + ' ' + tc.textMuted)}>
            {s.replace('manabot-', '')}</button>
        ))}
        <button onClick={load} className={'rounded-full px-3 py-1 text-xs border ' + tc.border + ' ' + tc.textMuted}>Refresh</button>
      </div>
      {err && <p className="text-sm text-[#d15555]">{err}</p>}
      <pre className={'max-h-80 overflow-auto rounded-lg border p-3 text-[11px] leading-[1.5] ' + tc.border + ' ' + tc.textMuted}
        onWheel={(e) => e.stopPropagation()}>{(lines || []).join('\n') || 'No lines yet.'}</pre>
    </div>
  );
}

function UserDiv() {
  const { tc, theme } = useTheme();
  const { ready, error, call } = useControl();
  const [s, setS] = React.useState(null);
  const [err, setErr] = React.useState(null);
  const [busy, setBusy] = React.useState(null);
  const [showLogs, setShowLogs] = React.useState(false);

  const refresh = React.useCallback(async () => {
    if (!ready) return;
    try { setS(await call('/status')); setErr(null); } catch (e) { setErr(e.message); }
  }, [ready, call]);
  React.useEffect(() => {
    refresh();
    const id = setInterval(refresh, 6000);
    return () => clearInterval(id);
  }, [refresh]);

  const act = async (label, path, body) => {
    setBusy(label);
    try { await call(path, { method: 'POST', body: body || {} }); await refresh(); }
    catch (e) { setErr(e.message); } finally { setBusy(null); }
  };

  const ob = (s && s.openbot) || {};
  const daemons = (s && s.daemons) || {};
  const serverUp = daemons['manabot-server'] && daemons['manabot-server'].state === 'RUNNING';
  const signedIn = ob.account === 'signed_in';
  const online = signedIn && ob.server === 'online';
  let tone = 'idle', label = 'Connecting…';
  if (s) {
    if (!serverUp) { tone = 'bad'; label = 'Server stopped'; }
    else if (ob.error === 'not_running' || ob.error === 'not_answering') { tone = 'warn'; label = 'Starting'; }
    else if (!signedIn) { tone = 'warn'; label = 'Needs sign-in'; }
    else if (online) { tone = 'good'; label = 'Online'; }
    else { tone = 'warn'; label = ob.server || 'Publishing'; }
  }
  const models = (s && s.gateway && s.gateway.models) || {};
  const offered = ['claude-sonnet-5-5', 'claude-opus-5-5', 'claude-fable-5-2', 'claude-haiku-5-5', 'gpt-6-sol', 'gpt-6.1-terra', 'gpt-6-luna', 'gpt-5.6-sol'];
  const totalReq = Object.values(models).reduce((a, m) => a + (m.requests || 0), 0);
  const app = (s && s.app) || {};
  const sync = s && s.sync;
  const disk = (s && s.disk) || {};
  const memFree = ob.memory_available ? Number(ob.memory_available) : null;
  const memTotal = ob.memory_limit ? Number(ob.memory_limit) : null;

  return (
    <div className={'w-full ' + tc.text} style={{ fontFeatureSettings: '"tnum"' }}>
      <div className="mx-auto w-full max-w-3xl px-5 pb-16 pt-6">
        <header className="mb-6 flex flex-wrap items-center gap-4">
          <Mark live={online} />
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-3">
              <h1 className="text-[26px] font-semibold tracking-tight">ManaBot</h1>
              <Pill tone={tone} tc={tc}>{label}</Pill>
            </div>
            <p className={'mt-0.5 text-sm ' + tc.textMuted}>
              OpenBot, hosted in your Mana sandbox, running every agent on Mana's models.
              {ob.version ? ' · v' + ob.version : ''}{ob.server_name ? ' · ' + ob.server_name : ''}
            </p>
          </div>
          {online && (
            <a href="https://openbot.run/app" target="_blank" rel="noreferrer"
              className="rounded-full bg-[#2f6bff] px-4 py-2 text-sm font-medium text-white hover:opacity-90">Open OpenBot ↗</a>
          )}
        </header>

        {(error || err) && <p className="mb-4 text-sm text-[#d15555]">{(error && error.message) || err}</p>}

        {s && serverUp && !signedIn && !(ob.error) && (
          <Section title="Sign in" tc={tc}><SignIn call={call} tc={tc} onDone={refresh} /></Section>
        )}

        {online && (
          <Section title="Use it" tc={tc}>
            <ul className={'space-y-1.5 text-sm leading-relaxed ' + tc.textMuted}>
              <li>Open <a className="underline" href="https://openbot.run/app" target="_blank" rel="noreferrer">openbot.run/app</a> or the OpenBot desktop app, sign in with {ob.email || 'your account'}, and pick the server “{ob.server_name || 'ManaBot'}”.</li>
              <li>When you make an agent, choose a model under <span className={tc.text}>Mana</span>. No provider sign-in is needed; Mana credits pay for it.</li>
              <li>Agents, chats and files live in this Mana sandbox, not on your laptop.</li>
            </ul>
          </Section>
        )}

        <Section title="Mana models" tc={tc} aside={<span className={'text-xs ' + tc.textMuted}>{fmtNum(totalReq)} requests</span>}>
          <div className="grid grid-cols-1 gap-x-8 sm:grid-cols-2">
            {offered.map((id) => {
              const m = models[id] || {};
              return (
                <div key={id} className={'flex items-baseline justify-between gap-3 border-b py-2 ' + tc.border}>
                  <div className="min-w-0">
                    <div className="truncate font-mono text-[13px]">{id}</div>
                    <div className={'truncate text-xs ' + tc.textMuted}>{MODEL_NOTES[id]}</div>
                  </div>
                  <div className={'shrink-0 text-right text-xs ' + tc.textMuted}>
                    {m.requests ? fmtNum(m.requests) + ' req · ' + fmtNum((m.prompt || 0) + (m.completion || 0)) + ' tok' : '—'}
                  </div>
                </div>
              );
            })}
          </div>
          {s && s.gateway && s.gateway.lastError && (
            <p className={'mt-3 text-xs ' + tc.textMuted}>Last model error {ago(s.gateway.lastError.at)} on {s.gateway.lastError.model}: {s.gateway.lastError.error.slice(0, 160)}</p>
          )}
        </Section>

        <Section title="Version and updates" tc={tc} aside={
          <Button tc={tc} disabled={!!busy} onClick={() => act('update', '/update')}>{busy === 'update' ? 'Starting…' : 'Update now'}</Button>}>
          <dl className="grid grid-cols-[auto_1fr] gap-x-6 gap-y-1.5 text-sm">
            <dt className={tc.textMuted}>Running</dt><dd>OpenBot {app.version || '?'} {app.source === 'fork' ? '+ Mana fork ' + (app.forkCommit || '').slice(0, 7) : '(upstream build)'}</dd>
            <dt className={tc.textMuted}>Fork</dt><dd><a className="underline" href="https://github.com/nima1313/openbot/tree/manabot" target="_blank" rel="noreferrer">nima1313/openbot · manabot</a></dd>
            <dt className={tc.textMuted}>Last sync</dt><dd>{sync ? ago(sync.at) + ' · ' + (sync.result || '') : 'not yet'}</dd>
            {sync && sync.latestUpstream && <><dt className={tc.textMuted}>Upstream</dt><dd>v{sync.latestUpstream}</dd></>}
          </dl>
        </Section>

        <Section title="Health" tc={tc} aside={
          <div className="flex gap-2">
            <Button tc={tc} disabled={!!busy} onClick={() => act('restart', '/restart', { service: 'manabot-server' })}>{busy === 'restart' ? 'Restarting…' : 'Restart server'}</Button>
          </div>}>
          <dl className="grid grid-cols-[auto_1fr] gap-x-6 gap-y-1.5 text-sm">
            {Object.entries(daemons).map(([k, v]) => (
              <React.Fragment key={k}><dt className={tc.textMuted}>{k.replace('manabot-', '')}</dt>
                <dd>{v.state === 'RUNNING' ? 'running' : v.state.toLowerCase()} <span className={tc.textMuted}>{v.detail.replace(/pid \d+, /, '')}</span></dd></React.Fragment>
            ))}
            <dt className={tc.textMuted}>Memory</dt><dd>{memFree != null ? fmtBytes(memFree) + ' free of ' + fmtBytes(memTotal) + ' · ' + (ob.memory_level || '') + ' · up to ' + (ob.turn_limit || '?') + ' turns at once' : '—'}</dd>
            <dt className={tc.textMuted}>Disk</dt><dd>ManaBot uses {fmtBytes(disk.manabot)} · {fmtBytes(disk.free)} free in /workspace</dd>
          </dl>
          <button className={'mt-4 text-sm underline ' + tc.textMuted} onClick={() => setShowLogs(!showLogs)}>{showLogs ? 'Hide logs' : 'Show logs'}</button>
          {showLogs && <div className="mt-3"><Logs call={call} tc={tc} /></div>}
        </Section>

        {signedIn && (
          <p className={'text-xs ' + tc.textMuted}>Signed in as {ob.email}. <button className="underline" disabled={!!busy}
            onClick={() => act('logout', '/logout')}>Sign out</button></p>
        )}
      </div>
    </div>
  );
}
