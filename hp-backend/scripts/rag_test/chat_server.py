"""A minimal local chat page for the multi-account chat test.

  python scripts/rag_test/chat_server.py        then open http://127.0.0.1:8765

Local only (127.0.0.1). Lists the accounts in RAG_TEST_DIR/chunks.jsonl and
answers with app.services.rag.answer.ask: rewrite, hybrid search, Gemini
answer, checks, sources. Questions are logged to RAG_TEST_DIR/chat_log.jsonl.
"""
import json
import threading
import time
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

warnings.filterwarnings("ignore")
import rag_common as rc

from app.services.rag import answer as rag_answer

ACCOUNTS = rc.accounts_in_chunks()
LOG = (rc.data_dir() / "chat_log.jsonl").open("a", encoding="utf-8")
LOG_LOCK = threading.Lock()

PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Multi-account chat (RAG test)</title>
<style>
body{font-family:system-ui,Arial;margin:0;background:#f5f6f8;color:#1d2433}
header{background:#1f3864;color:#fff;padding:12px 20px;font-weight:600}
#wrap{max-width:900px;margin:0 auto;padding:16px}
#accs{background:#fff;border-radius:8px;padding:10px 14px;margin-bottom:12px}
#log{background:#fff;border-radius:8px;padding:14px;height:60vh;overflow:auto}
.m{margin:10px 0;padding:10px 12px;border-radius:8px;white-space:pre-wrap;line-height:1.45}
.u{background:#e8eef7}.a{background:#f9fafb;border:1px solid #e3e6eb}
.meta{font-size:12px;color:#6b7280;margin-top:6px}
.warn{color:#b45309}
form{display:flex;gap:8px;margin-top:12px}
input[type=text]{flex:1;padding:10px;border:1px solid #cbd2dc;border-radius:6px;font-size:15px}
button{padding:10px 16px;border:0;border-radius:6px;background:#1f3864;color:#fff;cursor:pointer}
button.sec{background:#e5e7eb;color:#111}
</style></head><body>
<header>Multi-account Strategy Chat - RAG test</header>
<div id="wrap">
<div id="accs"><b>Accounts in this chat:</b>
<button type="button" class="sec" onclick="document.querySelectorAll('.acc').forEach(x=>x.checked=true)">All</button>
<button type="button" class="sec" onclick="document.querySelectorAll('.acc').forEach(x=>x.checked=false)">None</button><br>ACCOUNT_BOXES</div>
<div id="log"></div>
<form id="f"><input id="q" type="text" placeholder="Ask about one or both accounts..." autocomplete="off">
<button>Ask</button><button type="button" class="sec" id="clear">New chat</button></form>
</div>
<script>
let history=[];
const esc=t=>String(t??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const log=document.getElementById('log');
function add(cls,text,meta){const d=document.createElement('div');d.className='m '+cls;d.textContent=text;
 if(meta){const s=document.createElement('div');s.className='meta';s.innerHTML=meta;d.appendChild(s)}
 log.appendChild(d);log.scrollTop=log.scrollHeight;return d}
document.getElementById('clear').onclick=()=>{history=[];log.innerHTML=''};
document.getElementById('f').onsubmit=async e=>{e.preventDefault();
 const q=document.getElementById('q').value.trim(); if(!q)return;
 const ids=[...document.querySelectorAll('.acc:checked')].map(x=>x.value);
 if(!ids.length){alert('Select at least one account');return}
 document.getElementById('q').value=''; add('u',q);
 const w=add('a','Thinking...');
 const r=await fetch('/ask',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({question:q,account_ids:ids,history:history})});
 const j=await r.json();
 if(j.error){w.textContent='Error: '+j.error;return}
 w.textContent=j.answer;
 const p=j.check.problems.length?'<span class="warn">check: '+j.check.problems.length+' issue(s): '+
   esc(j.check.problems.map(x=>x[0]).join('; '))+'</span>':'check: OK';
 const s=document.createElement('div');s.className='meta';
 s.innerHTML='searched as: <i>'+esc(j.rewritten.question)+'</i> | keywords: <i>'+esc(j.keyword_query)+'</i> | '+j.total_ms+' ms (rewrite '+j.rewrite_ms+
   ', search '+j.search_ms+', answer '+j.answer_ms+') | tokens '+j.tokens_in+'/'+j.tokens_out+
   ' | est. USD '+j.usd.toFixed(4)+' | '+p;
 w.appendChild(s);
 history.push({role:'user',content:q},{role:'assistant',content:j.raw_answer||j.answer});
};
</script></body></html>"""


def usd(r):
    """Estimated cost of one answer at list prices (Gemini 2.5 Flash USD 0.30 /
    2.50 per M tokens in/out; ranking USD 1 per 1,000 after the free tier; the
    rewrite call is about 1k tokens). Vector Search query cost not included."""
    if not r.get("evidence"):
        return 0.0003
    return (r["tokens_in"] * 0.30 + r["tokens_out"] * 2.50) / 1e6 + 0.0003 + 0.001


class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        boxes = " ".join(f'<label style="display:inline-block;min-width:330px"><input class="acc" type="checkbox" value="{i}" checked> {n}</label>'
                         for i, n in ACCOUNTS.items())
        self._send(200, PAGE.replace("ACCOUNT_BOXES", boxes), "text/html")

    def do_POST(self):
        if self.path != "/ask":
            return self._send(404, '{"error":"not found"}')
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            ids = [i for i in body.get("account_ids") or [] if i in ACCOUNTS]
            r = rag_answer.ask(str(body.get("question", ""))[:2000], ids, history=body.get("history") or [],
                               facts_for=rc.facts_from_files)
            out = {k: r.get(k) for k in ("answer", "raw_answer", "rewritten", "keyword_query", "sources", "check", "total_ms",
                                         "rewrite_ms", "search_ms", "answer_ms", "tokens_in", "tokens_out")}
            out["usd"] = usd(r)
            with LOG_LOCK:
                LOG.write(json.dumps({"t": time.time(), "q": body.get("question"), **out},
                                     ensure_ascii=False, default=str) + "\n")
                LOG.flush()
            self._send(200, json.dumps(out, ensure_ascii=False, default=str))
        except Exception as exc:
            self._send(500, json.dumps({"error": f"{type(exc).__name__}: {exc}"}))

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print("Open http://127.0.0.1:8765")
    ThreadingHTTPServer(("127.0.0.1", 8765), H).serve_forever()
