import socket,struct,sys,os
host=sys.argv[1]; PORT=int(sys.argv[2]) if len(sys.argv)>2 else 111
xid=int.from_bytes(os.urandom(4),'big')
# RPC call: PMAP v2 DUMP (proc 4), AUTH_NULL
msg=struct.pack('>IIIIII',xid,0,2,100000,2,4)+struct.pack('>IIII',0,0,0,0)
names={100000:'portmapper',100003:'nfs',100005:'mountd',100021:'nlockmgr',100024:'status'}
for proto in ('udp','tcp'):
    try:
        if proto=='udp':
            s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.settimeout(3); s.sendto(msg,(host,PORT)); data,_=s.recvfrom(65535)
        else:
            s=socket.create_connection((host,PORT),timeout=3); s.sendall(struct.pack('>I',0x80000000|len(msg))+msg)
            hdr=s.recv(4); n=struct.unpack('>I',hdr)[0]&0x7fffffff; data=b''
            while len(data)<n: data+=s.recv(n-len(data))
    except Exception as e:
        print(proto,'error',e); continue
    o=24
    print(proto,'reply',len(data),'bytes')
    while o+4<=len(data) and struct.unpack_from('>I',data,o)[0]==1:
        prog,vers,prot,port=struct.unpack_from('>IIII',data,o+4); o+=20
        print(f'  prog {prog} ({names.get(prog,"?")}) v{vers} {"tcp" if prot==6 else "udp"} port {port}')
    break
