import sys,struct
rows=[l.rstrip('\n').split('\t') for l in open(sys.argv[1])]
last={}
for fr,t,src,sp,dp,pl in rows:
    if not pl: continue
    d=bytes.fromhex(pl)
    xid,mt=struct.unpack_from('>II',d,0)
    if mt==0:
        rv,prog,vers,proc=struct.unpack_from('>IIII',d,8)
        fl,ln=struct.unpack_from('>II',d,24); o=32+ln
        vf,vl=struct.unpack_from('>II',d,o); o+=8+vl
        body=d[o:]; kind=f'CALL p{prog:x} v{vers} proc{proc}'
    else:
        o=12
        vf,vl=struct.unpack_from('>II',d,o); o+=8+vl
        st=struct.unpack_from('>I',d,o)[0]; o+=4
        body=d[o:]; kind=f'REPLY st{st}'
    key=(src,dp if mt==0 else sp,kind)
    if last.get(key)==body: continue
    last[key]=body
    print(f'{fr:>5} {float(t):7.3f} {src[-6:]:>6} {sp:>5}->{dp:<5} {kind:22} {body.hex(" ")}')
