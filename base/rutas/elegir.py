import json,collections,socket
cap={'MICROSOFT':10,'CLOUDFLARE':6,'AMAZON':14,'GOOGLE':8}
d=json.load(open('cand.json')); out=[]; n=collections.Counter(); r24=set()
fin=('PrimeXM','Beeks','BFC','LCPROD','TRADESTATION','MetaQuotes','METAQUOTES','MQ ','TRADINGVIEW','CY-PRIMEXM','SERVERS-COM','ZEN','EDGEVANA')
for i,c,p,a,nm in d:
    if c<2 and not nm.startswith(fin): continue
    g=next((k for k in cap if nm.startswith(k)),nm.split(' ')[0]); k=(g,i.rsplit('.',1)[0])
    if n[g]>=cap.get(g,8) or (k in r24 and not nm.startswith(fin)): continue
    r24.add(k); n[g]+=1; out.append((i,p,nm.split(' - ')[0].split(',')[0].replace(' ','_')[:24]))
have={o[0] for o in out}
ex=[('64.190.197.40',4000,'IBKR')]
for h in ('strategyquant.com','www.mql5.com','download.mql5.com','api.metatrader5.com','datafeed.dukascopy.com','www.dukascopy.com','www.darwinex.com','www.interactivebrokers.com','gdcdyn.interactivebrokers.com','data.tradingview.com','www.icmarkets.com','www.ftmo.com'):
    try: ex.append((socket.gethostbyname(h),443,h))
    except OSError: print('sin DNS',h)
for e in ex:
    if e[0] in have: out=[(i,p,e[2]) if i==e[0] else (i,p,x) for i,p,x in out]
    else: out.append(e); have.add(e[0])
open('destinos.txt','w').write('# ip puerto grupo — sin datos de clientes; generado por elegir.py\n'+''.join(f'{i} {p} {g}\n' for i,p,g in out)); print(len(out),dict(collections.Counter(o[2] for o in out)))
