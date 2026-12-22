# HA-MCP

MCP server per Home Assistant, installabile come app (add-on) di HA. Un solo file: `ha_mcp/server.py`.

| Tool | Cosa fa |
|---|---|
| `ha_states` | lista compatta entità (filtro per dominio / testo) |
| `ha_rest` | qualsiasi chiamata REST: servizi, stati, template, history, CRUD automazioni/script/scene, integrazioni, Supervisor (app, backup), immagini delle telecamere, download su file |
| `ha_ws` | qualsiasi comando WebSocket: registri entità/dispositivi/aree, dashboard, config entries, supervisor; con `listen_seconds` riceve anche gli eventi in tempo reale |
| `ha_shell` | comandi shell nel container dell'app, con accesso in scrittura a `/homeassistant` (YAML, custom components), `/app_configs`, `/local_apps`, `/share`, `/media`, `/ssl`, `/backup` |
| `home_builder_summary` | legge la casa 3D di [Home Builder](https://github.com/logical-tech/home-builder): stanze, aperture, dispositivi e le entità di ogni area non ancora piazzate |
| `home_builder_apply` | collega entità a porte, finestre, luci e pulsantiere, aggiunge dispositivi posizionati in automatico; tutto o niente |

I tool `home_builder_*` richiedono l'integrazione Home Builder installata su HA. Esempio: *"collega tutto quello che c'è in ogni stanza della casa 3D"*.

## Installazione come app su HA

1. **Impostazioni → App → Store → ⋮ → Repository** → aggiungi `https://github.com/logical-tech/ha-mcp`.
2. Ricarica lo Store → "HA MCP" → Installa.
3. Configurazione → `secret`: una stringa casuale di almeno 32 caratteri:
   ```bash
   python3 -c "import secrets;print(secrets.token_urlsafe(32))"
   ```
4. Avvia. Il server ascolta sulla porta `8099`. Il token per parlare con HA lo fornisce la Supervisor in automatico.

## Esposizione su `ha.example.com/mcp`

Il server risponde solo su `/mcp` e solo con l'header `Authorization: Bearer <secret>`; tutto il resto riceve 401.

Con Caddy davanti a HA, manda `/mcp` all'app e lascia il resto a HA:
```caddyfile
ha.example.com {
	handle /mcp {
		reverse_proxy <IP-LAN-di-HA>:8099
	}
	handle {
		reverse_proxy <IP-LAN-di-HA>:8123
	}
}
```

La porta `8099` parla HTTP in chiaro: usala solo dalla LAN, attraverso il proxy HTTPS. Non aprirla sul router.

## Collegare Claude Code

```bash
claude mcp add -s user -t http ha-mcp https://ha.example.com/mcp --header "Authorization: Bearer <secret>"
```

⚠️ Chi ha il secret è amministratore di HA e può eseguire comandi nel container. Non committarlo e non condividerlo.
Per revocarlo, cambia `secret` nella configurazione dell'app e riavviala.

### Aggiornamento dalla 0.1.x

L'URL `https://…/<secret>` non funziona più. Usa `/mcp` con l'header. Il vecchio secret è finito in URL e forse in log: generane uno nuovo.

## Uso locale (senza app)

```bash
HA_URL=https://ha.example.com HA_TOKEN=<long-lived-token> uv run --script ha_mcp/server.py
```
Senza `MCP_SECRET` parla stdio; con `MCP_SECRET` serve HTTP sulla `8099`.

Test: `uv run test_server.py`
