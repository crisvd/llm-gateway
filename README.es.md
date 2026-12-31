# llm-gateway

**Un proxy dirigido por política delante de proveedores de LLM: enrutamiento con respaldo, caché por equipo, topes de gasto que resisten la concurrencia, enmascarado de PII antes de que algo salga y una auditoría sin contenido, con el ahorro medido y los límites de esa medición escritos al lado.**

Todo corre sin conexión y sin costo: los proveedores por defecto son simuladores deterministas y el adaptador con protocolo real solo se prueba contra un transporte HTTP falso. **No se llamó a ningún modelo real: nada aquí dice algo sobre la calidad de las respuestas.**

## Cómo funciona

Autentica la clave (de ella sale el equipo; las cabeceras `X-Team` se ignoran), valida, **enmascara PII (RUT, correo, teléfono) antes del caché y antes de cualquier proveedor**, busca en un caché con espacio propio por equipo, y recorre los proveedores de la ruta en orden: se salta los que tienen el *circuit breaker* abierto, **reserva el costo del peor caso** contra el tope de la clave y del equipo, llama con timeout y, si falla, libera la reserva y pasa al siguiente. Al terminar liquida el costo real, devuelve al llamador sus propios valores y escribe una línea de auditoría encadenada por hash que **nunca incluye contenido**.

## Qué se midió (carga sintética con semilla, 6.000 solicitudes; supuestos en `reports/savings.md`)

| Pregunta | Resultado |
|---|---|
| Enrutar barato primero para tareas cortas vs todo a premium | **40,6 % más barato** ($13,20 vs $22,23), *suponiendo que la respuesta del proveedor barato sirve; no lo probé* |
| Caché normalizado por equipo | 73,3 % de aciertos y 73,3 % más barato; la carga tiene solo 400 prompts distintos, así que es alto por construcción |
| Costo de aislar el caché por equipo | Uno compartido habría tenido 491 aciertos más (8,2 %) y ahorrado $1,25 más, a costa de servir respuestas de un equipo a otro. No lo tomé |
| Costo del enmascarado para el caché | Las solicitudes con RUT aciertan 1,5 % vs 81,5 % las demás (otro RUT es otra entrada, a propósito) |
| Enrutamiento + caché | 84,1 % más barato que todo-premium, con todos los supuestos |
| El proveedor barato cae el 20 % de la corrida | Un proxy simple falla 14,0 %; con respaldo, 0 %; con breaker se deja de pagar el timeout de 2 s en cada solicitud (p95 de las atendidas 2,85 s -> 0,85 s) |
| 200 solicitudes simultáneas contra un tope de $0,0004 | "Revisar y luego sumar" admitió las 200 y gastó $0,0054 (13,5 veces el tope); reservar-y-liquidar admitió 9 y gastó $0,00026 (a cambio de dejar 36 % del tope sin usar) |

101 pruebas. Errores míos que encontraron las pruebas y la simulación (por ejemplo, `ORD-20261225` se enmascaraba como teléfono; mi primera medición del "caché compartido" no medía nada) están en el README en inglés.

## Lo que NO hace

**Sin modelo real ni calidad medida; precios ilustrativos.** **El estado vive en memoria:** un reinicio borra el gasto del día y con N réplicas el tope efectivo es N veces mayor. **El enmascarado es por patrones:** no atrapa un RUT sin guion, un correo escrito "(at)/(dot)", nombres ni direcciones, y puede enmascarar un código que parece teléfono (todo fijado en pruebas); además cambia la pregunta (un proveedor no puede validar `[RUT_1]`). Sin streaming, sin límite de tasa por clave, sin rotación de claves. La cadena de auditoría detecta ediciones pero no impide que quien reescribe el archivo entero reescriba también la cadena. Los tokens son estimados (~4 caracteres). Una corrida por celda. No está endurecido para internet (solo 127.0.0.1, sin TLS).

## Uso

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -t .
python -m gateway serve --port 8088
python -m gateway report
```

Claves de demostración (la política guarda solo sus hashes): `demo-alpha`, `demo-alpha-batch`, `demo-beta`, `demo-gamma`. Cámbialas antes de cualquier uso real.
