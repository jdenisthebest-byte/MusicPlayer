"""Optional collaboration server. Never imports or exposes the local audio host."""
import json,hashlib,os,sqlite3,secrets,time
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
DB=os.getenv('PULSE_DB','rooms.sqlite3')
ADMIN=os.getenv('PULSE_CREATE_KEY') or secrets.token_urlsafe(32)
def connect():
    return sqlite3.connect(DB,timeout=20,isolation_level=None)
def setup():
    with connect() as db:
        db.execute('CREATE TABLE IF NOT EXISTS rooms (key TEXT PRIMARY KEY, rev INTEGER, body BLOB, author TEXT, updated INTEGER)')
        db.execute('CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, key TEXT, author TEXT, bar INTEGER, message TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS changes (key TEXT PRIMARY KEY, rev INTEGER, song BLOB, audio_rev INTEGER)')
        db.execute('CREATE INDEX IF NOT EXISTS room_notes ON notes (key,id)')
class Room(BaseHTTPRequestHandler):
    def answer(self,status,payload):
        raw=json.dumps(payload).encode() if not isinstance(payload,bytes) else payload
        self.send_response(status)
        self.send_header('Access-Control-Allow-Origin','*')
        self.send_header('Access-Control-Allow-Headers','Authorization, Content-Type, X-Revision, X-Author')
        self.send_header('Access-Control-Allow-Methods','POST, OPTIONS')
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(raw)))
        self.end_headers();self.wfile.write(raw)
    def do_OPTIONS(self):self.answer(200,{})
    def do_GET(self):
        if self.path.split('?')[0]!='/':return self.send_error(404)
        data=Path(__file__).with_name('index.html').read_bytes()
        self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8')
        self.send_header('X-Frame-Options','DENY');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
    def do_POST(self):
        token=self.headers.get('Authorization','').removeprefix('Bearer ')
        if not token or not token.isascii():return self.answer(403,{'error':'Enter a valid key'})
        key=hashlib.sha256(token.encode()).hexdigest()
        db=connect()
        try:
            if self.path=='/temporary':
                if self.headers.get('Origin') not in ('https://'+self.headers['Host'],'http://127.0.0.1:8787'):return self.answer(403,{'error':'Use the studio site'})
                db.execute('BEGIN IMMEDIATE')
                now=int(time.time())
                db.execute('DELETE FROM rooms WHERE updated<?',(now-86400,))
                for table in ['notes','changes']:
                    db.execute('DELETE FROM '+table+' WHERE key NOT IN (SELECT key FROM rooms)')
                if db.execute('SELECT COUNT(*) FROM rooms').fetchone()[0]>=128 or db.execute('SELECT COUNT(*) FROM rooms WHERE rev=0 AND updated>?',(now-60,)).fetchone()[0]>=10:
                    db.rollback()
                    return self.answer(429,{'error':'Room capacity reached. Try again later.'})
                code=secrets.token_urlsafe(32)
                db.execute("INSERT INTO rooms VALUES(?,0,NULL,'',?)",(hashlib.sha256(code.encode()).hexdigest(),now))
                db.commit()
                return self.answer(200,{'code':code})
            if self.path=='/close':
                db.execute('BEGIN IMMEDIATE')
                for table in ['notes','changes','rooms']:db.execute('DELETE FROM '+table+' WHERE key=?',(key,))
                db.commit()
                return self.answer(200,{})
            if self.path=='/create': 
                if not secrets.compare_digest(ADMIN,token):return self.answer(403,{'error':'Invalid server creation key'})
                code=secrets.token_urlsafe(32)
                db.execute("INSERT INTO rooms VALUES(?,0,NULL,'',0)",(hashlib.sha256(code.encode()).hexdigest(),))
                return self.answer(200,{'code':code})
            row=db.execute('SELECT rev,author,updated FROM rooms WHERE key=?',(key,)).fetchone()
            if not row or (row[2] and row[2]<time.time()-86400):return self.answer(404,{'error':'Room not found'})
            if self.path in ('/status','/note'):
                if self.path=='/note':
                    n=int(self.headers.get('Content-Length',0))
                    if not 0<n<4096:return self.answer(413,{'error':'Note too large'})
                    note=json.loads(self.rfile.read(n))
                    db.execute('INSERT INTO notes(key,author,bar,message) VALUES(?,?,?,?)',(key,self.headers.get('X-Author','Guest')[:300],int(note['bar']),str(note['text'])[:350]))
                    db.execute('DELETE FROM notes WHERE key=? AND id NOT IN (SELECT id FROM notes WHERE key=? ORDER BY id DESC LIMIT 80)',(key,key))
                result=dict(zip(['rev','author','time'],row))
                result['notes']=db.execute('SELECT author,bar,message FROM notes WHERE key=? ORDER BY id DESC LIMIT 12',(key,)).fetchall()[::-1]
                return self.answer(200,result)
            if self.path=='/sync':
                seen=int(self.headers.get('X-Revision',-1))
                if row[0]==seen:return self.answer(200,{'rev':seen})
                cached=db.execute('SELECT rev,song,audio_rev FROM changes WHERE key=?',(key,)).fetchone()
                if cached and cached[0]==row[0] and seen>=cached[2]:
                    return self.answer(200,{'rev':row[0],'p':json.loads(cached[1])})
                record=db.execute('SELECT rev,body FROM rooms WHERE key=?',(key,)).fetchone()
                return self.answer(200,{'rev':record[0],'full':True})
            if self.path=='/pull':
                version=int(self.headers['X-Revision'])
                result=db.execute('SELECT body FROM rooms WHERE key=? AND rev=?',(key,version)).fetchone()
                if not result or not result[0]:return self.answer(409,{'error':'Refresh room status first'})
                return self.answer(200,result[0])
            if self.path not in ('/push','/edit'):return self.answer(404,{})
            n=int(self.headers.get('Content-Length',0))
            if not 0<n<=12*1024**2:return self.answer(413,{'error':'Limit is 12 MiB per room'})
            raw=self.rfile.read(n)
            if len(raw)!=n or not isinstance(json.loads(raw)['p']['ts'],list):raise ValueError()
            rev=int(self.headers['X-Revision'])
            author=self.headers.get('X-Author','Guest')[:300]
            db.execute('BEGIN IMMEDIATE')
            current=db.execute('SELECT rev FROM rooms WHERE key=?',(key,)).fetchone()[0]
            if current!=rev:
                db.rollback()
                return self.answer(409,{'error':'Newer revision. Merge first.'})
            song=json.loads(raw)['p']
            audio_rev=rev+1
            if self.path=='/edit':
                # Reuse the last uploaded takes. Edits only transmit the score.
                old=db.execute('SELECT body FROM rooms WHERE key=?',(key,)).fetchone()[0]
                assets=json.loads(old).get('files',{}) if old else {}
                refs={c[k] for t in song['ts'] for c in t['clips'] for k in ('id','original') if c.get(k)}
                if not refs.issubset(assets):raise ValueError('Audio missing')
                raw=json.dumps({'p':song,'files':{k:assets[k] for k in refs}},separators=(',',':')).encode()
                last=db.execute('SELECT audio_rev FROM changes WHERE key=?',(key,)).fetchone()
                if last:audio_rev=last[0]
            if len(raw)>12*1024**2 or db.execute('SELECT COALESCE(SUM(length(body)),0) FROM rooms WHERE key!=?',(key,)).fetchone()[0]+len(raw)>256*1024**2:
                db.rollback()
                return self.answer(413,{'error':'Room storage limit reached'})
            count=db.execute('UPDATE rooms SET rev=rev+1,body=?,author=?,updated=? WHERE key=? AND rev=?',(raw,author,int(time.time()),key,rev)).rowcount
            if count!=1:return self.answer(409,{'error':'Another editor saved first. Pull their version before publishing.'})
            db.execute('INSERT OR REPLACE INTO changes VALUES(?,?,?,?)',(key,rev+1,json.dumps(song).encode(),audio_rev))
            db.commit()
            self.answer(200,{'rev':rev+1})
        except (ValueError,KeyError,TypeError,RecursionError):self.answer(400,{'error':'Invalid request'})
        finally:db.close()
if __name__=='__main__':
    setup()

    ThreadingHTTPServer((os.getenv('PULSE_BIND','127.0.0.1'),int(os.getenv('PORT','8787'))),Room).serve_forever()
