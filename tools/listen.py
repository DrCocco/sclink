import socket,select,time,sys
ports=[int(p) for p in sys.argv[2:]]; dur=float(sys.argv[1])
socks=[]
for p in ports:
    s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
    s.setsockopt(socket.SOL_SOCKET,socket.SO_BROADCAST,1)
    try: s.bind(('0.0.0.0',p)); socks.append((s,p))
    except OSError as e: print('bind',p,e)
end=time.time()+dur
while time.time()<end:
    r,_,_=select.select([s for s,_ in socks],[],[],1)
    for s in r:
        d,a=s.recvfrom(65535); p=[pp for ss,pp in socks if ss is s][0]
        print(f'{time.strftime("%H:%M:%S")} port {p} from {a} {len(d)}B {d[:96].hex(" ")}',flush=True)
