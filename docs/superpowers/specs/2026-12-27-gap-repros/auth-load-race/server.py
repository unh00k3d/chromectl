# python3 -I server.py  -> http://localhost:8860 ; "/" takes argv[1] seconds (default 1.5) to answer, like a real remote site
import http.server,sys,time
D=float(sys.argv[1]) if len(sys.argv)>1 else 1.5
class H(http.server.BaseHTTPRequestHandler):
    def log_message(s,*a): pass
    def do_GET(s):
        if s.path=="/": time.sleep(D)
        b=b"<!doctype html><title>app</title>app"; s.send_response(200); s.send_header("Content-Type","text/html"); s.send_header("Content-Length",str(len(b))); s.end_headers(); s.wfile.write(b)
http.server.ThreadingHTTPServer(("127.0.0.1",int(sys.argv[2]) if len(sys.argv)>2 else 8860),H).serve_forever()
