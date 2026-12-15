import sqlite3
from contextlib import contextmanager
from core.images import image_url
from core.text_entities import decode_entities
from datetime import timezone, datetime, timedelta
from xml.etree import ElementTree as ET

def archive_cutoff(days=7, now=None):
    """Beginning of the oldest retained UTC calendar day."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return (now.replace(hour=0, minute=0, second=0, microsecond=0)-timedelta(days=days)).isoformat()

class Store:
    def __init__(self,path):
        self.path=path
        with self.db() as c:
            c.executescript('''CREATE TABLE IF NOT EXISTS channels(id TEXT PRIMARY KEY, source TEXT, name TEXT);
            CREATE TABLE IF NOT EXISTS programmes(channel TEXT, day TEXT, start TEXT, stop TEXT, title TEXT, description TEXT, category TEXT, PRIMARY KEY(channel,day,start));
            CREATE TABLE IF NOT EXISTS schedule_updates(channel TEXT, day TEXT, updated_at TEXT NOT NULL, PRIMARY KEY(channel,day));
            CREATE TABLE IF NOT EXISTS channel_time_offsets(channel TEXT PRIMARY KEY, minutes INTEGER NOT NULL CHECK(minutes BETWEEN -720 AND 720 AND minutes<>0));
            CREATE TABLE IF NOT EXISTS source_catalogues(source TEXT PRIMARY KEY, discovered_at TEXT NOT NULL, scope TEXT NOT NULL, ids TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS source_runs(id INTEGER PRIMARY KEY, source TEXT NOT NULL, finished_at TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS source_runs_lookup ON source_runs(source,id);
            CREATE TABLE IF NOT EXISTS channel_attempts(source TEXT NOT NULL, scope TEXT NOT NULL, channel TEXT NOT NULL, attempted_at TEXT NOT NULL, PRIMARY KEY(source,scope,channel));
            CREATE TABLE IF NOT EXISTS channel_diagnostics(source TEXT NOT NULL, scope TEXT NOT NULL, channel TEXT NOT NULL, attempted_at TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(source,scope,channel));''')
            # Idempotent migration of existing 0.0.1–0.0.1.3 volumes.
            c.execute('BEGIN IMMEDIATE')
            columns = {row[1] for row in c.execute('PRAGMA table_info(programmes)')}
            for column in ('subtitle', 'episode', 'rating', 'image'):
                if column not in columns:
                    c.execute(f"ALTER TABLE programmes ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            update_columns = {row[1] for row in c.execute('PRAGMA table_info(schedule_updates)')}
            if 'cache_scope' not in update_columns:
                c.execute('ALTER TABLE schedule_updates ADD COLUMN cache_scope TEXT')
            channel_columns = {row[1] for row in c.execute('PRAGMA table_info(channels)')}
            if 'logo' not in channel_columns:
                c.execute("ALTER TABLE channels ADD COLUMN logo TEXT NOT NULL DEFAULT ''")
            if 'name_verified' not in channel_columns:
                c.execute("ALTER TABLE channels ADD COLUMN name_verified INTEGER NOT NULL DEFAULT 0")
            self._migrate_tricolor_entities(c)
            self._migrate_mailtv_rename(c)
    @staticmethod
    def _migrate_tricolor_entities(c):
        c.execute('CREATE TABLE IF NOT EXISTS data_migrations(name TEXT PRIMARY KEY)')
        key='tricolor_html_entities_v1'
        if c.execute('SELECT 1 FROM data_migrations WHERE name=?',(key,)).fetchone():
            return
        def decoded(value):
            return decode_entities(value) if isinstance(value,str) else value
        def required(value):
            result=decoded(value)
            return result if isinstance(result,str) and result.strip() else value
        c.create_function('decode_epg_entities',1,decoded)
        c.create_function('decode_epg_required',1,required)
        c.execute("UPDATE programmes SET title=decode_epg_required(title), description=decode_epg_entities(description) WHERE channel IN (SELECT id FROM channels WHERE source='tricolor') AND (instr(title,'&')>0 OR instr(description,'&')>0)")
        c.execute("UPDATE channels SET name=decode_epg_required(name) WHERE source='tricolor' AND instr(name,'&')>0")
        c.execute('INSERT INTO data_migrations(name) VALUES (?)',(key,))
    @staticmethod
    def _migrate_mailtv_rename(c):
        # The bundled source shipped under a mistaken name ('mailtv'); the site
        # is tv.mail.ru. Move every row stored under the old source/IDs.
        c.execute('CREATE TABLE IF NOT EXISTS data_migrations(name TEXT PRIMARY KEY)')
        key='mailtv_rename_tv_mail_ru_v1'
        if c.execute('SELECT 1 FROM data_migrations WHERE name=?',(key,)).fetchone():
            return
        # Storage tables always exist here. Subsystem tables (catalogues,
        # picon, logical groups) exist on a legacy volume from its earlier
        # opens; on a fresh store they are not created yet, so guard each
        # rewrite by table presence instead of failing.
        c.execute("UPDATE channels SET source='tv_mail_ru', id=replace(id,'mailtv.','tv_mail_ru.') WHERE source='mailtv'")
        c.execute("UPDATE programmes SET channel=replace(channel,'mailtv.','tv_mail_ru.') WHERE channel LIKE 'mailtv.%'")
        c.execute("UPDATE schedule_updates SET channel=replace(channel,'mailtv.','tv_mail_ru.') WHERE channel LIKE 'mailtv.%'")
        c.execute("UPDATE channel_time_offsets SET channel=replace(channel,'mailtv.','tv_mail_ru.') WHERE channel LIKE 'mailtv.%'")
        c.execute("UPDATE source_catalogues SET source='tv_mail_ru' WHERE source='mailtv'")
        c.execute("UPDATE source_runs SET source='tv_mail_ru' WHERE source='mailtv'")
        for table,column,prefix in [
            ('channel_attempts','source',False),
            ('channel_diagnostics','source',False),
            ('source_recovery','source',False),
            ('picon_bindings','channel',True),
            ('picon_attempts','channel',True),
            ('picon_processing','channel',True),
            ('picon_backgrounds','channel',True),
            ('logical_members','raw_id',True),
            ('logical_member_profiles','raw_id',True),
            ('logical_alias_rejections','raw_id',True),
        ]:
            if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():
                continue
            if prefix:
                c.execute(f"UPDATE {table} SET {column}=replace({column},'mailtv.','tv_mail_ru.') WHERE {column} LIKE 'mailtv.%'")
            else:
                c.execute(f"UPDATE {table} SET {column}='tv_mail_ru' WHERE {column}='mailtv'")
        c.execute('INSERT INTO data_migrations(name) VALUES (?)',(key,))
    @contextmanager
    def db(self):
        # Each checkout opens a fresh connection and closes it on exit, so the
        # ~230 `with self.db() as c` call sites never leak file descriptors.
        # The previous raw connect() only ever released on GC, which is why the
        # test suite hit WinError 32 / "Too many open files". The inner `with
        # conn` preserves the exact commit-on-success / rollback-on-error
        # transaction semantics callers already rely on.
        conn=sqlite3.connect(self.path,timeout=30)
        try:
            with conn:
                yield conn
        finally:
            conn.close()
    def put(self,source,channel,day,events,cache_scope=None,replace_scope=False):
        if not events: raise ValueError('Empty schedule; preserving previous data')
        cid=f'{source}.{channel.id}'
        def utc(d):
            if d.tzinfo is None or d.utcoffset() is None: raise ValueError('Naive datetime')
            return d.astimezone(timezone.utc).isoformat()
        rows=[(cid,day.isoformat(),utc(p.start),utc(p.stop) if p.stop else None,p.title,p.description,p.category,p.subtitle,p.episode,p.rating,image_url(p.image)) for p in events]
        if any(not isinstance(r[4], str) or not r[4].strip() for r in rows):
            raise ValueError('Empty programme title')
        if any(r[3] and r[3]<=r[2] for r in rows): raise ValueError('Invalid stop')
        if any(a[2]>=b[2] for a,b in zip(rows,rows[1:])):
            raise ValueError('Non-increasing or duplicate programme starts')
        with self.db() as c:
            c.execute('BEGIN IMMEDIATE')
            if source in ('yandex','tricolor','ostwest'):
                # One active regional schedule per stable channel ID. Switch only
                # after a nonempty validated new schedule is ready to commit.
                if cache_scope is not None and c.execute('SELECT 1 FROM schedule_updates WHERE channel=? AND (cache_scope<>? OR (cache_scope IS NULL AND ?))',(cid,cache_scope,int(replace_scope))).fetchone():
                    c.execute('DELETE FROM programmes WHERE channel=?',(cid,))
                    c.execute('DELETE FROM schedule_updates WHERE channel=?',(cid,))
                count, first, last = c.execute(
                    'SELECT COUNT(*), MIN(start), MAX(start) FROM programmes WHERE channel=? AND day=?',
                    (cid,day.isoformat())).fetchone()
                if count >= 5:
                    tolerance=timedelta(hours=2)
                    if (len(rows)*5 < count*3
                        or datetime.fromisoformat(rows[0][2]) > datetime.fromisoformat(first)+tolerance
                        or datetime.fromisoformat(rows[-1][2]) < datetime.fromisoformat(last)-tolerance):
                        raise ValueError('Possible partial schedule; preserving previous data')
                # Preserve only missing metadata of the exact same broadcast.
                # Never borrow descriptions across a region change or a revised programme.
                if any(not (r[5] or '').strip() or not (r[6] or '').strip() for r in rows):
                    old={r[0]:r[1:] for r in c.execute("""
                        SELECT p.start,p.stop,p.title,p.description,p.category,p.subtitle,p.episode
                        FROM programmes p JOIN schedule_updates u
                        ON u.channel=p.channel AND u.day=p.day
                        WHERE p.channel=? AND p.day=? AND u.cache_scope IS ?
                        """,(cid,day.isoformat(),cache_scope))}
                    merged=[]
                    for row in rows:
                        prior=old.get(row[2])
                        if prior and row[4]==prior[1] and row[3]==prior[0] and not any(
                            new and previous and new!=previous
                            for new,previous in ((row[7],prior[4]),(row[8],prior[5]))
                        ):
                            row=row[:5]+(
                                row[5] if (row[5] or '').strip() else (prior[2] or ''),
                                row[6] if (row[6] or '').strip() else (prior[3] or ''),
                            )+row[7:]
                        merged.append(row)
                    rows=merged
            c.execute('''INSERT INTO channels(id,source,name,logo,name_verified) VALUES (?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET source=excluded.source,
                name=CASE WHEN channels.name_verified=1 AND excluded.name_verified=0 THEN channels.name ELSE excluded.name END,
                name_verified=MAX(channels.name_verified,excluded.name_verified),
                logo=COALESCE(NULLIF(excluded.logo,''),channels.logo)''',
                (cid,source,channel.name,image_url(channel.logo),int(channel.name_verified or source=='demo')))
            c.execute('DELETE FROM programmes WHERE channel=? AND day=?',(cid,day.isoformat()))
            c.executemany('INSERT INTO programmes(channel,day,start,stop,title,description,category,subtitle,episode,rating,image) VALUES (?,?,?,?,?,?,?,?,?,?,?)',rows)
            c.execute('INSERT OR REPLACE INTO schedule_updates(channel,day,updated_at,cache_scope) VALUES (?,?,?,?)',
                      (cid,day.isoformat(),datetime.now(timezone.utc).isoformat(),cache_scope))
    def confirm_name(self,cid,name):
        if not name or not name.strip(): return
        with self.db() as c:
            c.execute('UPDATE channels SET name=?,name_verified=1 WHERE id=?',(name,cid))

    def snapshot(self, archive_days=7, now=None, *, router=None, corrected=False,on_channels=None):
        with self.db() as c:
            c.execute('BEGIN')
            ch=c.execute('SELECT id,source,name,logo FROM channels ORDER BY id').fetchall()
            targets=on_channels(c,ch) if on_channels is not None else None
            cutoff=archive_cutoff(archive_days,now)
            offsets=dict(c.execute('SELECT channel,minutes FROM channel_time_offsets')) if corrected else {}
            # Read enough retained raw data for positive corrections at
            # the archive boundary. Never extend raw archive retention.
            earliest=(datetime.fromisoformat(cutoff)-timedelta(minutes=max([0,*offsets.values()]))).isoformat()
            query='SELECT channel,start,stop,title,description,category,day,subtitle,episode,rating,image FROM programmes WHERE (start>=? OR stop>?)'
            order=' ORDER BY channel,start,day DESC'
            if targets is None:
                rows=c.execute(query+order,(earliest,earliest)).fetchall()
            else:
                ids=sorted(targets);rows=[]
                for i in range(0,len(ids),500):
                    part=ids[i:i+500]
                    rows.extend(c.execute(query+' AND channel IN ('+','.join('?' for _ in part)+')'+order,
                                          (earliest,earliest,*part)).fetchall())
            if earliest!=cutoff:
                rows=[r for r in rows if r[0] in offsets or r[1]>=cutoff or (r[2] and r[2]>cutoff)]
            if router is not None:
                rows=router(c,ch,rows)
        seen=set(); result=[]
        for row in rows:
            key=row[:2]
            if key not in seen: result.append(row); seen.add(key)
        # Reconcile neighbouring broadcast days, only infer a missing stop
        # when the next known start is close and comes from the adjacent day.
        normalized=[]
        for i,(cid,start,stop,title,desc,cat,day,subtitle,episode,rating,image) in enumerate(result):
            if i+1<len(result) and result[i+1][0]==cid:
                nxt=result[i+1][1]
                next_day=result[i+1][6]
                if stop and stop>nxt:
                    stop=nxt
                elif not stop and (datetime.fromisoformat(next_day)-datetime.fromisoformat(day)).days==1:
                    gap=datetime.fromisoformat(nxt)-datetime.fromisoformat(start)
                    if timedelta(0)<gap<=timedelta(hours=6):
                        stop=nxt
            if cid in offsets:
                delta=timedelta(minutes=offsets[cid])
                start=(datetime.fromisoformat(start)+delta).isoformat()
                stop=(datetime.fromisoformat(stop)+delta).isoformat() if stop else None
                if start<cutoff and (stop is None or stop<=cutoff): continue
            normalized.append((cid,start,stop,title,desc,cat,subtitle,episode,rating,image_url(image)))
        return ch,normalized
    def prune(self, archive_days=7, now=None):
        cutoff=archive_cutoff(archive_days,now)
        with self.db() as c:
            c.execute('DELETE FROM programmes WHERE start<? AND (stop IS NULL OR stop<=?)',(cutoff,cutoff))
            c.execute('DELETE FROM schedule_updates WHERE NOT EXISTS (SELECT 1 FROM programmes p WHERE p.channel=schedule_updates.channel AND p.day=schedule_updates.day)')
    def xml(self,enabled,picon_url=None,remote_channel_icons=True,channel_filter=None,archive_days=7,now=None,*,router=None,corrected=True,alias_export=None):
        allowed=set(); aliases={}
        def select(db,channels):
            allowed.update(c[0] for c in channels if c[1] in enabled and (channel_filter is None or channel_filter(c[0],c[1])))
            if alias_export is not None: aliases.update(alias_export(db,channels,allowed))
        channels,rows=self.snapshot(archive_days,now,router=router,corrected=corrected,on_channels=select)
        outputs={cid:[(cid,name),*aliases.get(cid,[])] for cid,_,name,_ in channels if cid in allowed}
        return serialize_xml(channels,rows,outputs,picon_url,remote_channel_icons)


def serialize_xml(channels,rows,outputs,picon_url=None,remote_channel_icons=True):
    """Serialize selected raw schedules with a caller-specific output ID map."""
    root=ET.Element('tv',{'generator-info-name':'Modular EPG'})
    for cid,source,name,logo in channels:
        if cid not in outputs: continue
        icon=(picon_url(cid) if picon_url else '') or (image_url(logo) if remote_channel_icons else '')
        for output_id,output_names in outputs[cid]:
            node=ET.SubElement(root,'channel',id=output_id)
            for label in ([output_names] if isinstance(output_names,str) else output_names):
                ET.SubElement(node,'display-name').text=label
            if icon: ET.SubElement(node,'icon',src=icon)
    def stamp(s): return datetime.fromisoformat(s).strftime('%Y%m%d%H%M%S +0000')
    for cid,start,stop,title,desc,cat,subtitle,episode,rating,image in rows:
        if cid not in outputs: continue
        attrs={'channel':cid,'start':stamp(start)}
        if stop: attrs['stop']=stamp(stop)
        for output_id,_ in outputs[cid]:
            attrs['channel']=output_id
            p=ET.SubElement(root,'programme',attrs)
            ET.SubElement(p,'title',lang='ru').text=title
            if subtitle: ET.SubElement(p,'sub-title',lang='ru').text=subtitle
            if desc: ET.SubElement(p,'desc',lang='ru').text=desc
            if cat: ET.SubElement(p,'category',lang='ru').text=cat
            if image: ET.SubElement(p,'icon',src=image)
            if episode: ET.SubElement(p,'episode-num',system='onscreen').text=episode
            if rating: ET.SubElement(ET.SubElement(p,'rating'),'value').text=rating
    ET.indent(root)
    return ET.tostring(root,encoding='utf-8',xml_declaration=True)
