# Vigilancia de rutas de salida

Detecta pérdida o latencia sostenida entre nuestras salidas (b0 FSN, b1 HEL) y los destinos que más usan los VPS
en conjunto: brókers, MetaTrader, StrategyQuant, nubes. No entra en ninguna VM ni toca rutas, IPs o tráfico de clientes.

- `nvx-rutas.py` (timer cada 5 min en las dos bases): 20 pings por destino, repartidos; 4 conexiones TCP si no contesta a ping.
  Menos de 1 KB/s por base. Escribe `/var/log/nvx-rutas/AAAAMMDD.jsonl` y guarda 45 días.
- `destinos.txt` → `/etc/nvx-rutas/destinos.txt`, **la misma lista en las dos bases** (si no, no se pueden comparar).
  `elegir.py` es cómo se generó. Solo destinos con ≥ 2 clientes o financieros; no añadir IPs de clientes.
- `evaluar.py <logs FSN> <logs HEL> destinos.txt`: avisos que habría dado (3 rondas malas seguidas) y si es ruta o destino.

**Estado: silencioso.** No avisa a nadie. Límites: no ve cortes de menos de ~15 min y no arregla nada
(cambiar la salida cambia la IP que ve el bróker).

Quitar: `systemctl disable --now nvx-rutas.timer` en b0 y b1.
