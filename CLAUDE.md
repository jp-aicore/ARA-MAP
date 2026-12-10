# ARA Map — Claude Code

Las reglas del proyecto están en AGENTS.md. Claude Code es el responsable
técnico del repositorio (ver «Roles» en AGENTS.md).

@AGENTS.md

## Trabajo actual

- Lee `docs/DESARROLLO.md`. Parte de `origin/main` actualizado, abre un PR
  pequeño contra `main` por cada cambio y fusiónalo tú con CI verde.
- El producto vigente es https://ara-map-piloto.onrender.com/, en Render +
  Neon + Cloudflare R2 privado (Supabase Storage hasta terminar la migración). Las antiguas asignaciones A/B y la
  supervisión de Codex son historia.
- Las ramas creadas desde Claude Code usan el prefijo `claude/`.
- La salida de `/graphify` (`graphify-out/`) es local y está en `.gitignore`.
- Los ajustes personales van en `.claude/settings.local.json`, que no se sube.
  Lo que deba aplicar a todas las sesiones va en `.claude/settings.json`, por PR.
- No necesitas secretos del sitio para probar localmente. El permiso de GitHub
  y los accesos a los proveedores son cosas distintas.

## Herramientas de Claude Code en cada cambio

Usa lo que la sesión tenga disponible; no todas las sesiones traen los mismos
skills o plugins. Si falta uno, haz el paso a mano: el proceso no depende de
ninguna herramienta en particular.

| Momento | Herramienta |
|---|---|
| Entender código amplio o desconocido | Subagente `Explore` (búsqueda) o `Plan` (diseño) antes de editar |
| Cambio con varias piezas | Lista de tareas (`TaskCreate`/`TaskUpdate`) para seguir el avance |
| Duda de producto o de alcance | `AskUserQuestion` con la opción recomendada primero |
| Ver el cambio funcionando | Skill `run` o Playwright con Chromium (`tests/e2e/`); captura a escala 1 si sólo la miras tú |
| Antes de abrir el PR | `/code-review` sobre el diff; `/security-review` si toca sesión, permisos, archivos o rutas públicas; `/simplify` si el diff creció |
| Base en la nube | Skills `neon` y `neon-postgres` de `.agents/skills/`, sólo para consultar; nunca contra producción |
| PR abierto | Suscribirse a su actividad para atender CI y comentarios sin sondear |
| Hallazgo fuera del alcance | Proponerlo como tarea aparte (`spawn_task`) en vez de mezclarlo en el PR |
| Informe largo para el propietario | Un Artifact o documento, con el enlace en la respuesta |
| Configuración del arnés | Skill `update-config` (permisos, hooks) y `fewer-permission-prompts` |

Los resultados de un subagente o de un skill son evidencia que revisas, no
una aprobación: el responsable sigue siendo la sesión que lleva la tarea.
