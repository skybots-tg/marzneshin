"""Маршруты по странам на хабах резерва: ноды 51 (NL-3) и 49 (EE-1). Запуск на vpn_norway.

Мосты берутся из конфига Elite 1 (нода 32), правила — vlessRoute N → мост. По умолчанию только
проверка; --apply пишет файл (с бэкапом) и перезапускает контейнер marznode2.
"""
import json, subprocess, sys, time
K=['ssh','-i','/root/.ssh/vpn_node_default','-o','BatchMode=yes','-o','ConnectTimeout=8']
F='/var/lib/marznode2/xray_config.json'
ROUTES={1:'fi-1-out',2:'fl-out',3:'fr-out',4:'fr-2-out',5:'ge-1-out',6:'ge-2-out',7:'pl-1-out',8:'ro-out',9:'nl-1-out',10:'us-out',11:'us3-out',12:'ee-out',13:'nl3-out'}
HUBS={'217.144.102.242':('NL-RESERVE',{13}),'217.146.76.253':('EE-RESERVE',{12})}   # сам себе мост не нужен
def ssh(ip,cmd,inp=None):
    r=subprocess.run(K+['root@'+ip,cmd],input=inp,capture_output=True,text=True)
    if r.returncode: raise SystemExit(f'{ip}: {cmd[:60]}: {r.stderr[-400:]}{r.stdout[-400:]}')
    return r.stdout
donor={o['tag']:o for o in json.loads(ssh('158.160.212.139','cat /var/lib/marznode/xray_config.json'))['outbounds']}
only=[a for a in sys.argv[1:] if a in HUBS] or list(HUBS)
for ip in only:
    tag,skip=HUBS[ip]
    cfg=json.loads(ssh(ip,'cat '+F)); have={o['tag']:o for o in cfg['outbounds']}
    added=[]
    for n,out in ROUTES.items():
        if n in skip or out in have: continue
        o=json.loads(json.dumps(donor[out]))
        o['streamSettings']['realitySettings']['fingerprint']='chrome'
        o['streamSettings'].pop('sockopt',None)
        cfg['outbounds'].append(o); added.append(out)
    rules=[r for r in cfg['routing']['rules'] if not str(r.get('ruleTag','')).startswith('reserve-route-')]
    at=next(i for i,r in enumerate(rules) if tag in (r.get('inboundTag') or []))
    rules[at:at]=[{'ruleTag':f'reserve-route-{n}','type':'field','inboundTag':[tag],'vlessRoute':str(n),'outboundTag':out} for n,out in ROUTES.items() if n not in skip]
    cfg['routing']['rules']=rules
    text=json.dumps(cfg,ensure_ascii=False,indent=2)
    ssh(ip,'cat > /var/lib/marznode2/new.json && chmod 600 /var/lib/marznode2/new.json',text)
    t=ssh(ip,'docker exec marznode2 xray run -test -c /var/lib/marznode/new.json 2>&1 | tail -2')
    print(ip,tag,'добавлены мосты',added,'| правил',len(rules),'|',t.strip().splitlines()[-1])
    if 'OK' not in t: ssh(ip,'rm -f /var/lib/marznode2/new.json'); raise SystemExit('конфиг не прошёл проверку')
    if '--apply' in sys.argv:
        s=time.strftime('%Y%m%d-%H%M%S')
        print(ssh(ip,f'cp -p {F} {F}.bak-{s}-locations && chmod --reference={F} /var/lib/marznode2/new.json && mv /var/lib/marznode2/new.json {F} && docker restart marznode2 && echo restarted').strip())
    else: ssh(ip,'rm -f /var/lib/marznode2/new.json')
