import sys,struct,plistlib,zlib,bz2,base64
f=open(sys.argv[1],'rb').read()
k=f[-512:]
assert k[:4]==b'koly'
xml_off,xml_len=struct.unpack('>QQ',k[0xD8:0xE8])
pl=plistlib.loads(f[xml_off:xml_off+xml_len])
out=open(sys.argv[2],'wb')
for blk in pl['resource-fork']['blkx']:
    d=blk['Data']; name=blk.get('Name')
    sec0=struct.unpack('>Q',d[8:16])[0]
    n=struct.unpack('>I',d[200:204])[0]
    print(name,n,file=sys.stderr)
    for i in range(n):
        e=d[204+i*40:244+i*40]
        t,_,ss,sc,co,cl=struct.unpack('>IIQQQQ',e)
        pos=(sec0+ss)*512
        if t==0x80000005: data=zlib.decompress(f[co:co+cl])
        elif t==0x80000006: data=bz2.decompress(f[co:co+cl])
        elif t==1: data=f[co:co+cl]
        elif t in (0,2): data=b'\0'*(sc*512)
        elif t==0xffffffff or t==0x7ffffffe: continue
        else: print('unk type',hex(t),file=sys.stderr); continue
        out.seek(pos); out.write(data)
