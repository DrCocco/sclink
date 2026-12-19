import socket,struct,sys,os
host,port=sys.argv[1],int(sys.argv[2])
xid=int.from_bytes(os.urandom(4),'big')
msg=struct.pack('>IIIIII',xid,0,2,100005,1,5)+struct.pack('>IIII',0,0,0,0)  # MOUNTPROC_EXPORT
s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.settimeout(3); s.sendto(msg,(host,port)); d,_=s.recvfrom(65535)
print(len(d),'bytes:',d[:200].hex(' '))
o=24
def xstr(o):
    n=struct.unpack_from('>I',d,o)[0]; v=d[o+4:o+4+n]; return v,o+4+((n+3)&~3)
while struct.unpack_from('>I',d,o)[0]==1:
    path,o=xstr(o+4); print('export:',path, path.hex(' '))
    while struct.unpack_from('>I',d,o)[0]==1:
        g,o=xstr(o+4); print('   group',g)
    o+=4
