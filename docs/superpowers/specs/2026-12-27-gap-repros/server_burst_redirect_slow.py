import http.server,time,sys
class H(http.server.BaseHTTPRequestHandler):
    def log_message(s,*a): open(sys.argv[1],"a").write(s.command+" "+s.path+"\n")
    def _b(s,b,ct="text/html",code=200,h=()):
        s.send_response(code); s.send_header("Content-Type",ct); s.send_header("Content-Length",str(len(b)))
        for k,v in h: s.send_header(k,v)
        s.end_headers(); s.wfile.write(b)
    def do_GET(s):
        if s.path.startswith("/slow"): time.sleep(3)
        if s.path.startswith("/burst"): return s._b(b"<title>burst</title><h1>burst</h1><button onclick=\"for(let i=0;i<20;i++)fetch('/ads/'+i).then(()=>out.textContent+='ok ',()=>out.textContent+='blocked ')\">Go</button><button id=sl onclick=\"fetch('/slow').then(()=>document.title='slowdone')\">Slow</button><form method=post action=/post><input name=a value=1><button id=pp>Post</button></form><pre id=out></pre>")
        s._b(b"<title>p</title>hello "+s.path.encode())
    def do_POST(s):
        n=int(s.headers.get("Content-Length",0)); b=s.rfile.read(n)
        if s.path=="/echo": return s._b(b"len=%d body=%s"%(n,b),"text/plain")
        s.send_response(303); s.send_header("Location","/after"); s.send_header("Content-Length","0"); s.end_headers()
http.server.ThreadingHTTPServer(("127.0.0.1",int(sys.argv[2]) if len(sys.argv)>2 else 8892),H).serve_forever()
