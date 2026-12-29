# Synex Immutable

`synex-immutable` es el motor transaccional y de administración de generaciones de **Synex 13 Immutable**.

La edición utiliza Btrfs para mantener el sistema operativo en generaciones coherentes y arrancables. La generación activa se ejecuta con su root read-only, mientras `/etc` y el estado administrativo de dpkg/APT permanecen asociados a esa misma generación mediante STATE v2.

## Estado

Versión del paquete: `0.4.0-1`

0.4.0-1 conserva la arquitectura transaccional existente e incorpora Verification por boot, confirmación durable de generaciones y protección opcional de arranque con fallback al origen confirmado.

## Modelo mental

Synex Immutable distingue cuatro conceptos:

```text
ACTIVE   generación que está ejecutándose ahora
DEFAULT  generación que GRUB elegirá en el próximo arranque normal
SEALED   generación válida, read-only y arrancable
PENDING  única generación read-write preparada para modificaciones
```

ACTIVE y DEFAULT pueden ser diferentes.

Btrfs es el mecanismo de almacenamiento; la generación es la unidad administrativa del sistema.

> Synex Immutable no administra snapshots: administra estados completos y controlados del sistema.

## Comandos

### Estado y consulta

```text
synex-immutable status
synex-immutable list
```

### Ciclo transaccional

```text
synex-immutable create
synex-immutable config-edit
synex-immutable apt update
synex-immutable apt install <paquete|/ruta/absoluta/paquete.deb>
synex-immutable apt remove <paquete>
synex-immutable apt purge <paquete>
synex-immutable apt upgrade
synex-immutable apt full-upgrade
synex-immutable seal [gen-NNNN]
synex-immutable discard [gen-NNNN]
```

`seal` y `discard` pueden omitir el identificador: Synex resuelve automáticamente la única generación pending existente. La forma explícita se mantiene disponible.

## Health Check

En cada arranque real, `synex-immutable-health-check.service` verifica la arquitectura, la disponibilidad del target esperado, la sesión gráfica local cuando corresponde y las unidades declaradas en `REQUIRED_SERVICES`. La evaluación está acotada por `HEALTH_CHECK_TIMEOUT`; `SYNEX_HEALTH_CHECKS=DISABLED` desactiva únicamente las comprobaciones del target y escritorio. Las unidades requeridas continúan comprobándose.

Una generación se considera confirmada sólo después de que una Verification satisfactoria persista un marcador ligado al UUID real del root. Los catálogos, resultados del último boot y episodios se guardan bajo `/boot/grub/synex-health`; `status` distingue el resultado del boot actual del último resultado histórico.

```ini
KEEP_GENERATIONS=5
SYNEX_HEALTH_CHECKS=ENABLED
HEALTH_CHECK_TIMEOUT=120
BOOT_ATTEMPTS=3
REQUIRED_SERVICES=""
```

El conteo temprano y el fallback automático se habilitan sólo cuando se reconoce el backend GRUB 2.14 sobre Btrfs directo y su bloque de entorno reservado. En LUKS2 o ante capacidad incierta, Synex mantiene Verification y diagnóstico, sin reintentos ni reboot automáticos. `gen-default` sigue disponible para selección manual.

La selección de origen usa la generación y los UUID registrados al crear la transacción; no asume que el origen tenga el número inmediatamente anterior. La candidata se conserva durante el episodio y el origen permanece protegido hasta completar la confirmación o consolidación.

El episodio protegido se arma sólo para la DEFAULT efectiva no confirmada y con un origen confirmado y arrancable. Linux persiste la identidad del episodio y su presupuesto inicial; GRUB registra el decremento en el entorno reservado antes de cargar el kernel. El contador interno consiste en una secuencia de caracteres `1` (uno por intento restante), con `0` como agotamiento explícito. El presupuesto configurado debe caber en la capacidad medida del entorno; de lo contrario queda disponible únicamente Verification. Una generación confirmada no consume intentos residuales, aunque la limpieza del boot anterior se haya interrumpido.

Un fallo posterior de una generación previamente confirmada es estrictamente diagnóstico: sin fallback, rearme ni reboot automáticos. Las entradas convencionales elegidas manualmente también quedan fuera del flujo protegido. Tras comprometer un fallback, el arranque de recuperación reconcilia la DEFAULT reservada con el entorno convencional y regenera GRUB desde la generación recuperada antes de liberar las protecciones temporales.

Esta versión presupone que sus registros de identidad ligados a UUID existen desde la instalación inicial; no constituye un mecanismo de migración de generaciones de versiones preliminares.

### Administración generacional

```text
synex-immutable gen-upgrade
synex-immutable gen-default 0005
synex-immutable gen-default auto
synex-immutable gen-delete 0001
synex-immutable gen-delete 0001-0003
synex-immutable gen-delete all
synex-immutable gen-clean
```

## Flujo manual

```text
generación ACTIVE
        │
        ▼
synex-immutable create
        │
        ▼
PENDING RW
        │
        ▼
synex-immutable apt ...
        │
        ▼
synex-immutable seal
        │
        ▼
SEALED RO + publicación GRUB
        │
        ▼
retention
        │
        ▼
reboot cuando el administrador lo decida
```

`create` siempre clona la generación ACTIVE. La numeración de la nueva generación se obtiene como `max(generaciones existentes) + 1`.

La numeración no es un contador histórico permanente: un hueco interno no se reutiliza mientras exista una generación superior, pero si se eliminan las generaciones de mayor número un identificador ya borrado puede volver a utilizarse.

## `gen-upgrade`

`gen-upgrade` automatiza:

```text
create
→ apt update
→ apt full-upgrade
→ comparar el estado dpkg pending con el inicial
  ├─ cambios: seal → retention
  └─ sin cambios: discard pending (sin nueva generación arrancable)
```

No modifica el root activo ni reinicia automáticamente. Los cambios de paquetes se determinan mediante la base de estado de dpkg de la pending, antes y después de las operaciones APT satisfactorias, sin interpretar mensajes localizados. Si la base no cambia, se descartan su ROOT, STATE, syncpoint y metadatos mediante el descarte normal: no se publica una generación ni se modifican DEFAULT, GRUB, la retención o el episodio de salud por una publicación. No se ofrece reiniciar. Refrescar sólo los índices APT no justifica una nueva generación.

Ante un fallo de APT, de la auditoría dpkg o de la inspección de la base de paquetes, la pending queda disponible para inspección o recuperación manual. Si falla el descarte se informa un error. La comparación es deliberadamente conservadora: un cambio en la base justifica sellar, pero no compara cambios arbitrarios del filesystem ni hooks APT personalizados. El flujo manual create/apt/seal permite crear generaciones con cambios exclusivamente de configuración.

## APT transaccional

`synex-immutable apt` ejecuta APT dentro de un entorno aislado y modifica únicamente la pending.

La generación ACTIVE permanece sin cambios. Dentro de la transacción se modifican conjuntamente:

```text
root pending
/etc pending
estado dpkg pending
estado APT pending
metadata administrativa pending
```

APT directo sobre el sistema activo no forma parte del workflow soportado.

El `apt upgrade` manual mantiene la semántica de apt-get upgrade: no instala paquetes nuevos ni remueve paquetes instalados. Usá `apt full-upgrade` cuando se necesiten cambios de dependencias, como una actualización del metapaquete de kernel que requiere una nueva imagen. `gen-upgrade` siempre usa full-upgrade. Un upgrade ordinario no garantiza que se mantengan intactos todos los paquetes relacionados con el kernel; para retener un kernel específico utilizá holds/pinning de APT.

## Edición de la configuración pendiente

Por ejemplo, para exigir nginx durante el arranque de la próxima generación:

```bash
synex-immutable create
synex-immutable apt update
synex-immutable apt install nginx
synex-immutable config-edit
# Definir REQUIRED_SERVICES="nginx.service" en el editor.
synex-immutable seal
```

`config-edit` requiere root y exactamente una generación pending lista para
modificarse. Abre una copia privada de su configuración mediante VISUAL,
EDITOR o /usr/bin/editor (en ese orden). Sólo una salida satisfactoria del
editor y una configuración válida reemplazan el archivo original.
La existencia de las unidades requeridas se comprueba en seal, por lo que se
pueden instalar antes o después de editar la política. Cancelar o guardar
una configuración inválida no altera el original.

El `/etc/synex-immutable/config` activo se hereda en create. A partir de
entonces, ese archivo exacto queda excluido de la sincronización de /etc:
los cambios de SOURCE o el borrado del archivo no sobrescriben TARGET,
incluso si TARGET no fue editado. Los demás archivos de /etc mantienen las
reglas de sincronización ordinarias. Se rechaza el borrado o reemplazo
del directorio contenedor que destruiría la configuración pendiente.
Para cambiar la política de la generación activa, editá explícitamente su
/etc/synex-immutable/config; no se propagará a una pending ya creada.

## `seal`

`seal` valida, entre otras cosas:

- STATE v2;
- `fstab` de la generación;
- estado de dpkg;
- sintaxis de configuración y existencia de las unidades requeridas en TARGET;
- kernel e initramfs;
- hook de Synex Immutable dentro del initramfs;
- ausencia de mounts transaccionales activos.

Después:

1. vuelve el root read-only;
2. ejecuta `update-grub`;
3. valida `grub.cfg` con `grub-script-check`;
4. verifica la entrada estable y `rootflags` de la generación;
5. aplica la política de retención.

Si falla el commit de GRUB, Synex intenta devolver la generación a pending RW. Si falla únicamente el cleanup de retention posterior, el seal permanece válido y se informa un warning.

## DEFAULT y selección de boot

GRUB publica cada generación con un ID estable:

```text
synex-gen-NNNN
```

En modo automático no existe `synex_default` en `grubenv` y la generación publicable más nueva queda como DEFAULT efectivo.

Para fijar otra generación:

```bash
synex-immutable gen-default 0005
```

Para volver al modo automático:

```bash
synex-immutable gen-default auto
```

No existe un comando `rollback` dedicado porque no es necesario para el modelo actual: cualquier generación sealed conservada puede seleccionarse directamente desde GRUB o convertirse en DEFAULT para el próximo arranque normal.

## Borrado de generaciones sealed

`gen-delete` administra exclusivamente generaciones sealed:

```text
gen-delete 0005
gen-delete 0005-0008
gen-delete all
```

ACTIVE, DEFAULT y PENDING están protegidas.

Una selección explícita se valida completamente antes de modificar nada. `all` elimina todas las sealed elegibles y preserva automáticamente las protegidas.

## Retención

La política se configura en:

```text
/etc/synex-immutable/config
```

Valor por defecto:

```ini
KEEP_GENERATIONS=5
```

El mínimo válido es `2`.

KEEP es un objetivo, no una orden que pueda romper las protecciones. Siempre se preservan ACTIVE y DEFAULT; durante el cleanup post-`seal` también se protege la generación recién sellada. PENDING no cuenta para KEEP.

La retención se ejecuta automáticamente después de un `seal` exitoso. Para reaplicarla manualmente:

```bash
synex-immutable gen-clean
```

Los targets elegibles se eliminan oldest-first.

## Modelo de almacenamiento

Cada generación está formada por un par:

```text
@immutable-generations/gen-NNNN
@immutable-state/gen-NNNN
```

El root generacional contiene el sistema, kernel e initramfs.

STATE v2 contiene `/etc` y el estado administrativo que debe avanzar o retroceder junto con el sistema, incluyendo dpkg y APT.

El estado persistente se mantiene fuera de las generaciones:

```text
/var
/home
/root
/boot/grub
```

Por diseño, cambiar de generación revierte el sistema y su metadata administrativa, pero no revierte automáticamente los datos persistentes.

## CLI y Bash completion

Todos los comandos y subcomandos principales disponen de `--help` sin requerir root.

El paquete instala Bash completion en:

```text
/usr/share/bash-completion/completions/synex-immutable
```

El completion es estático y no ejecuta `sudo`, `synex-immutable`, APT, mounts ni introspección de Btrfs. Completa comandos, subcomandos APT y keywords como `auto` y `all`.

## Alcance de esta versión

El boot counting y el fallback automáticos requieren un backend GRUB
sobre Btrfs directo reconocido. En LUKS2 o almacenamiento no soportado,
Verification sigue siendo diagnóstica. Las generaciones ya confirmadas
sólo informan fallos posteriores, sin fallback automático.
Verification se ejecuta al arrancar; no es un framework de monitorización
continua de aplicaciones, y los chequeos de servicios verifican su estado
systemd, no su funcionamiento HTTP o de bases de datos. El cambio de
generación no revierte los datos persistentes de usuarios ni aplicaciones.

## Proyecto

Synex Linux  
https://synex.ar  
https://forum.synex.ar
