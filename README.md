# escritorio-mcp

MCP para que un agente (Hermes, Claude Code) vea y maneje el escritorio Hyprland y dibuje encima.

- Ver: `ventanas`, `ver_pantalla` (grim; la respuesta trae la regla píxel → pantalla)
- Ventanas: `abrir_app`, `cerrar_ventana`, `enfocar_ventana`, `cambiar_escritorio`, `mover_ventana` (dispatchers Lua `hl.dsp.*`)
- Entrada: `clic`, `desplazar` (ratón virtual propio en /dev/uinput), `escribir`, `teclas` (wtype)
- Obsidian: `nota_abierta`, `reemplazar_en_nota` (copia previa en $XDG_RUNTIME_DIR/escritorio-mcp/respaldos)
- Dibujo: `dibujar`, `limpiar_dibujo` → Quickshell `~/.config/quickshell/dibujo` (proceso aparte, IPC `escena`)

Registro: `claude mcp add -s user escritorio …` y `mcp_servers.escritorio` en ~/.hermes/config.yaml.
Probar la capa sola: `qs -c dibujo ipc call escena mostrar '{"formas":[{"tipo":"circulo","x":960,"y":540,"r":80}],"segundos":4}'`

## Licencia

MIT. Ver [LICENSE](LICENSE).
