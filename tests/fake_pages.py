"""Local HTML fixtures: a fake DeepSeek chat page and simple target pages.

These let the test-suite exercise the *real* browser automation code paths
(file upload, Enter-to-send, streaming completion, stop button, banners, human
challenge/login pages) without depending on DeepSeek's live site or an account.
"""

from __future__ import annotations

import json
from pathlib import Path


def render_chat_page(scripted: list, *, include_file_input: bool = True, drop_fallback: bool = True) -> str:
    """Return HTML for a page that behaves like the parts of DeepSeek we automate.

    ``scripted`` entries are either strings (assistant reply text, streamed in
    chunks) or dicts: ``{"text": ...}``, ``{"banner": "..."}`` (error banner, no
    reply), ``{"stall": True}`` (streams forever - used to test timeouts).
    """
    file_input = '<input type="file" id="file" accept="image/*" style="display:none">' if include_file_input else ""
    drop_handler = ""
    if drop_fallback:
        drop_handler = """
  composer.addEventListener('dragover', e => e.preventDefault());
  composer.addEventListener('drop', e => {
    e.preventDefault();
    const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
    if (!f) return;
    const img = document.createElement('img'); img.className = 'upload-preview'; img.width = 40; img.height = 40;
    img.src = URL.createObjectURL(f); preview.appendChild(img);
  });
"""
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>DeepSeek Chat</title>
<style>
 body{{margin:0;font-family:sans-serif}} #app{{display:flex}}
 aside{{width:200px;background:#f4f4f4;height:100vh;padding:10px}}
 main{{flex:1;display:flex;flex-direction:column;height:100vh}}
 #messages{{flex:1;overflow:auto;padding:10px}}
 #composer{{display:flex;gap:6px;padding:8px;border-top:1px solid #ccc;align-items:flex-end}}
 #chat-input{{flex:1;height:48px}}
 .upload-preview{{width:40px;height:40px}}
 #banner{{color:#b00;padding:6px}}
 #send{{padding:8px 12px;border:1px solid #888}}
</style></head><body>
<div id="app">
  <aside><button id="new-chat">New chat</button></aside>
  <main>
    <div id="messages"></div>
    <div id="banner"></div>
    <div id="composer">
      <div id="preview"></div>
      <textarea id="chat-input" placeholder="Message DeepSeek"></textarea>
      {file_input}
      <div role="button" id="send" aria-label="Send">Send</div>
    </div>
  </main>
</div>
<script>
window.__scripted = {json.dumps(scripted)};
(function() {{
  const scripted = window.__scripted || [];
  // Persist the script index across reloads so a reloaded page continues the script.
  let idx = parseInt(sessionStorage.getItem('__cua_script_idx') || '0', 10);
  let busy = false;
  const messages = document.getElementById('messages');
  const input = document.getElementById('chat-input');
  const preview = document.getElementById('preview');
  const banner = document.getElementById('banner');
  const composer = document.getElementById('composer');
  const stop = document.createElement('button');
  stop.setAttribute('aria-label', 'Stop generating'); stop.textContent = 'Stop'; stop.style.display = 'none';
  composer.appendChild(stop);
  window.__sent = [];
  function addMsg(role, text) {{
    const wrap = document.createElement('div'); wrap.className = 'msg ' + role;
    const inner = document.createElement('div');
    inner.className = role === 'assistant' ? 'ds-markdown' : 'user-text';
    inner.textContent = text || ''; wrap.appendChild(inner); messages.appendChild(wrap);
    return inner;
  }}
  function finishStream() {{ busy = false; stop.style.display = 'none'; }}
  function send() {{
    const text = input.value;
    if (!text.trim() || busy) return;
    input.value = '';
    window.__sent.push(text);
    addMsg('user', text);
    let entry = scripted[idx++] || {{text: '{{"action":"done","summary":"no scripted response"}}'}};
    sessionStorage.setItem('__cua_script_idx', String(idx));
    if (typeof entry === 'string') entry = {{text: entry}};
    if (entry.banner) {{ banner.textContent = entry.banner; return; }}
    busy = true; stop.style.display = 'inline-block';
    const out = addMsg('assistant', '');
    if (entry.stall) {{
      let n = 0;
      window.__stallTimer = setInterval(() => {{ n++; out.textContent = 'partial ' + 'x'.repeat(n % 20) + ' ' + n; }}, 90);
      return; // never finishes
    }}
    const reply = entry.text || '';
    let i = 0; const step = 7;
    const timer = setInterval(() => {{
      i = Math.min(reply.length, i + step);
      out.textContent = reply.slice(0, i);
      if (i >= reply.length) {{ clearInterval(timer); finishStream(); }}
    }}, 55);
  }}
  input.addEventListener('keydown', e => {{ if (e.key === 'Enter' && !e.shiftKey) {{ e.preventDefault(); send(); }} }});
  document.getElementById('send').addEventListener('click', send);
  const file = document.getElementById('file');
  if (file) file.addEventListener('change', e => {{
    const f = e.target.files[0]; if (!f) return;
    const img = document.createElement('img'); img.className = 'upload-preview'; img.width = 40; img.height = 40;
    img.src = URL.createObjectURL(f); preview.appendChild(img);
    e.target.value = '';
  }});
  {drop_handler}
}})();
</script></body></html>
"""


CHALLENGE_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Let's confirm you are human</title></head>
<body>
<h1>Let's confirm you are human</h1>
<p>Complete the security check before continuing. This step verifies that you are not a bot.</p>
<button id="amzn-captcha-verify-button" class="amzn-captcha-verify-button" onclick="window.location.href='/chat.html'">Begin</button>
</body></html>
"""

LOGIN_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>DeepSeek - Log in</title></head>
<body>
<h1>Log in to DeepSeek</h1>
<input type="password" placeholder="Password">
<button id="login" onclick="window.location.href='/chat.html'">Log in</button>
</body></html>
"""


def write_chat_site(site_dir: Path, scripted: list, **kwargs) -> None:
    (site_dir / "chat.html").write_text(render_chat_page(scripted, **kwargs), encoding="utf-8")


def write_challenge_and_login(site_dir: Path) -> None:
    (site_dir / "challenge.html").write_text(CHALLENGE_PAGE, encoding="utf-8")
    (site_dir / "login.html").write_text(LOGIN_PAGE, encoding="utf-8")
