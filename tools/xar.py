import sys,struct,zlib,os,xml.etree.ElementTree as ET
d=open(sys.argv[1],'rb').read()[int(sys.argv[2]):]
hs,ver,tcl,tul,ck=struct.unpack('>HHQQI',d[4:28])
toc=zlib.decompress(d[hs:hs+tcl]).decode()
heap=hs+tcl
outdir=sys.argv[3]
def walk(el,path):
    for f in el.findall('file'):
        name=f.find('name').text; p=os.path.join(path,name)
        typ=f.find('type').text
        if typ=='directory': os.makedirs(os.path.join(outdir,p),exist_ok=True); walk(f,p)
        else:
            da=f.find('data')
            if da is None: continue
            off=int(da.find('offset').text); ln=int(da.find('length').text)
            enc=da.find('encoding').get('style')
            raw=d[heap+off:heap+off+ln]
            if 'gzip' in enc: raw=zlib.decompress(raw)
            os.makedirs(os.path.dirname(os.path.join(outdir,p)) or outdir,exist_ok=True)
            open(os.path.join(outdir,p),'wb').write(raw); print(p,len(raw),enc)
walk(ET.fromstring(toc).find('toc'),'')
