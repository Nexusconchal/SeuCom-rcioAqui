#!/usr/bin/env bash
# Robô do WhatsApp (Evolution API 2.3.7) numa VPS própria: robô + banco + cache + HTTPS no mesmo servidor.
# Substitui o nexus-evolution-api e o nexus-evolution-postgres do Render.
#
# Na VPS (Ubuntu 22.04 ou 24.04), como root:
#   curl -fsSL https://raw.githubusercontent.com/Nexusconchal/SeuCom-rcioAqui/main/deploy/robo-whatsapp-vps/instalar.sh -o instalar.sh
#   bash instalar.sh
#
# Pergunta duas coisas (ou leia das variáveis de ambiente CHAVE e BANCO_ANTIGO):
#   - a chave do robô (AUTHENTICATION_API_KEY do nexus-evolution-api no Render). Enter = gera uma nova;
#   - a External Database URL do nexus-evolution-postgres no Render, para trazer as conexões do
#     WhatsApp já feitas (ninguém precisa ler o QR Code de novo). Enter = começa do zero.
# Pode rodar de novo: reaproveita a configuração e não importa o banco outra vez.
set -euo pipefail

DIR="${ROBO_DIR:-/opt/robo-zap}"
EVOLUTION_IMAGE="${EVOLUTION_IMAGE:-evoapicloud/evolution-api:v2.3.7}"
umask 077

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
fail() { printf '\n\033[31mERRO: %s\033[0m\n' "$*" >&2; exit 1; }
ask() { # ask VAR "pergunta": lê do terminal mesmo quando o script veio por pipe
  local answer=""
  if [ -r /dev/tty ]; then read -r -p "$2 " answer < /dev/tty || true; fi
  printf -v "$1" '%s' "$answer"
}
random() { tr -dc 'A-Za-z0-9' < /dev/urandom | head -c "$1" || true; }

[ "$(id -u)" = 0 ] || fail "rode como root (sudo bash instalar.sh)."

# ---------- 1. Docker
if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
  say "Instalando o Docker…"
  curl -fsSL https://get.docker.com | sh
fi
systemctl enable --now docker >/dev/null 2>&1 || true
docker info >/dev/null 2>&1 || fail "o Docker não iniciou."

mkdir -p "$DIR/backups"
cd "$DIR"

# ---------- 2. Configuração (guardada em $DIR/config, só o root lê)
DOMINIO_PEDIDO="${DOMINIO:-}"
if [ -f config ]; then
  say "Configuração encontrada em $DIR/config: reaproveitando."
  # shellcheck disable=SC1091
  . ./config
  IMPORTAR=""
  if [ -n "$DOMINIO_PEDIDO" ] && [ "$DOMINIO_PEDIDO" != "$DOMINIO" ]; then
    DOMINIO="$DOMINIO_PEDIDO"
    sed -i "s|^DOMINIO=.*|DOMINIO='$DOMINIO'|" config
  fi
else
  if [ -z "${DOMINIO:-}" ]; then
    IP="$(curl -4 -fsS --max-time 10 https://api.ipify.org || hostname -I | awk '{print $1}')"
    [[ "$IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "não descobri o IP público da VPS. Rode com DOMINIO=seu.dominio bash instalar.sh"
    # O nome da VPS (na Hostinger, srvNNNNNN.hstgr.cloud) já aponta para ela e tem HTTPS gratuito próprio.
    # Sem isso, usa o sslip.io (1-2-3-4.sslip.io aponta para 1.2.3.4), que às vezes esgota o limite de HTTPS.
    NOME="$(hostname -f 2>/dev/null || hostname)"
    if [[ "$NOME" == *.*.* ]] && getent ahostsv4 "$NOME" | awk '{print $1}' | grep -qx "$IP"; then
      DOMINIO="$NOME"
    else
      DOMINIO="robo-${IP//./-}.sslip.io"
    fi
  fi
  if [ -z "${CHAVE+x}" ]; then
    ask CHAVE "Cole a chave do robô (AUTHENTICATION_API_KEY do nexus-evolution-api no Render) e Enter. Para gerar uma nova, só Enter:"
  fi
  CHAVE="$(printf '%s' "$CHAVE" | tr -d '[:space:]')"
  CHAVE_NOVA=""
  if [ -z "$CHAVE" ]; then CHAVE="$(random 40)"; CHAVE_NOVA=1; fi
  [ "${#CHAVE}" -ge 16 ] || fail "a chave parece curta demais. Confira no Render e rode de novo."
  if [ -z "${BANCO_ANTIGO+x}" ]; then
    ask BANCO_ANTIGO "Cole a External Database URL do nexus-evolution-postgres (Render) para trazer as conexões. Para começar do zero, só Enter:"
  fi
  BANCO_ANTIGO="$(printf '%s' "$BANCO_ANTIGO" | tr -d '[:space:]')"
  IMPORTAR="$BANCO_ANTIGO"
  PG_SENHA="$(random 32)"
  PG_MAJOR=17
  SCHEMA=evolution_api
fi

# ---------- 3. Banco antigo: versão e esquema (antes de criar o banco novo, para usar a mesma versão)
if [ -n "$IMPORTAR" ]; then
  case "$IMPORTAR" in postgres://*|postgresql://*) ;; *) fail "a URL do banco antigo deve começar com postgresql://";; esac
  case "$IMPORTAR" in *sslmode=*) ;; *\?*) IMPORTAR="$IMPORTAR&sslmode=require";; *) IMPORTAR="$IMPORTAR?sslmode=require";; esac
  if [ "${CONFIRMA:-}" != "s" ]; then
    echo
    echo "IMPORTANTE: antes de importar, suspenda o nexus-evolution-api no Render"
    echo "(Settings > Suspend Web Service). Dois robôs ligados com o mesmo WhatsApp derrubam a conexão."
    ask CONFIRMA "Já suspendeu? (s/n)"
  fi
  [ "$CONFIRMA" = "s" ] || fail "suspenda o nexus-evolution-api no Render e rode de novo."
  say "Conferindo o banco antigo…"
  psql_old() { docker run --rm --network host -e PGCONNECT_TIMEOUT=20 "postgres:${1}-alpine" psql "$IMPORTAR" -XAtqc "$2"; }
  VERSAO="$(psql_old 17 'show server_version_num')" || fail "não consegui conectar no banco antigo. Confira a External Database URL."
  MAJOR=$((VERSAO / 10000))
  [ "$MAJOR" -gt 17 ] && PG_MAJOR="$MAJOR"
  SCHEMA="$(psql_old "$PG_MAJOR" "select table_schema from information_schema.tables where table_name='Instance' order by table_schema='public' limit 1")"
  [ -n "$SCHEMA" ] || fail "o banco antigo não tem as tabelas do robô (Instance). Confira se é o nexus-evolution-postgres."
  ANTIGAS="$(psql_old "$PG_MAJOR" "select count(*) from \"$SCHEMA\".\"Instance\"")"
  echo "Banco antigo: PostgreSQL $MAJOR, esquema $SCHEMA, $ANTIGAS conexão(ões) de WhatsApp."
fi

if [ ! -f config ]; then
  cat > config <<EOF
DOMINIO='$DOMINIO'
CHAVE='$CHAVE'
PG_SENHA='$PG_SENHA'
PG_MAJOR='$PG_MAJOR'
SCHEMA='$SCHEMA'
EOF
fi

# ---------- 4. Arquivos do serviço
PGDATA_MOUNT=/var/lib/postgresql/data
[ "$PG_MAJOR" -ge 18 ] && PGDATA_MOUNT=/var/lib/postgresql

cat > evolution.env <<EOF
SERVER_TYPE=http
SERVER_PORT=8080
SERVER_URL=https://$DOMINIO
AUTHENTICATION_API_KEY=$CHAVE
AUTHENTICATION_EXPOSE_IN_FETCH_INSTANCES=true
DEL_INSTANCE=false
LANGUAGE=pt-BR
LOG_LEVEL=ERROR,WARN,INFO
LOG_COLOR=false
DATABASE_ENABLED=true
DATABASE_PROVIDER=postgresql
DATABASE_CONNECTION_URI=postgresql://evolution:$PG_SENHA@postgres:5432/evolution?schema=$SCHEMA
DATABASE_CONNECTION_CLIENT_NAME=evolution_exchange
DATABASE_SAVE_DATA_INSTANCE=true
DATABASE_SAVE_DATA_NEW_MESSAGE=true
DATABASE_SAVE_MESSAGE_UPDATE=true
DATABASE_SAVE_DATA_CONTACTS=true
DATABASE_SAVE_DATA_CHATS=true
DATABASE_SAVE_DATA_LABELS=true
DATABASE_SAVE_DATA_HISTORIC=false
CACHE_REDIS_ENABLED=true
CACHE_REDIS_URI=redis://redis:6379/6
CACHE_REDIS_PREFIX_KEY=evolution
CACHE_REDIS_SAVE_INSTANCES=false
CACHE_LOCAL_ENABLED=false
WEBHOOK_GLOBAL_ENABLED=false
EOF

cat > Caddyfile <<EOF
$DOMINIO {
	encode gzip
	reverse_proxy evolution:8080
}
EOF

cat > docker-compose.yml <<EOF
# Gerado por instalar.sh. Para mudar algo, rode o instalar.sh de novo.
services:
  evolution:
    image: $EVOLUTION_IMAGE
    restart: unless-stopped
    env_file: evolution.env
    depends_on:
      postgres:
        condition: service_healthy
      redis:
        condition: service_started
    volumes:
      - evolution_instances:/evolution/instances
    logging: &logs
      driver: json-file
      options: { max-size: "10m", max-file: "3" }
  postgres:
    image: postgres:$PG_MAJOR-alpine
    restart: unless-stopped
    environment:
      POSTGRES_USER: evolution
      POSTGRES_PASSWORD: $PG_SENHA
      POSTGRES_DB: evolution
    command: postgres -c max_connections=60 -c shared_buffers=128MB
    volumes:
      - pgdata:$PGDATA_MOUNT
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U evolution -d evolution"]
      interval: 5s
      timeout: 5s
      retries: 30
    logging: *logs
  redis:
    image: redis:7-alpine
    restart: unless-stopped
    command: redis-server --save "" --appendonly no --maxmemory 128mb --maxmemory-policy allkeys-lru
    logging: *logs
  caddy:
    image: caddy:2-alpine
    restart: unless-stopped
    ports: ["80:80", "443:443"]
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - caddy_data:/data
      - caddy_config:/config
    logging: *logs
volumes:
  pgdata:
  evolution_instances:
  caddy_data:
  caddy_config:
EOF

# ---------- 5. Banco novo e importação
say "Ligando o banco…"
docker compose up -d --wait postgres redis
if [ -n "$IMPORTAR" ]; then
  JA="$(docker compose exec -T postgres psql -U evolution -d evolution -XAtqc "select count(*) from information_schema.tables where table_name='Instance'")"
  if [ "$JA" != "0" ] && [ "${FORCAR_IMPORTACAO:-}" != "1" ]; then
    echo "O banco novo já tem dados: não importo de novo (para forçar, FORCAR_IMPORTACAO=1)."
  else
    say "Copiando o banco do Render (pode levar alguns minutos)…"
    DUMP="backups/render-$(date +%Y%m%d-%H%M).dump"
    docker run --rm --network host "postgres:${PG_MAJOR}-alpine" pg_dump --format=custom --no-owner --no-acl --schema="$SCHEMA" "$IMPORTAR" > "$DUMP" \
      || fail "a cópia do banco antigo falhou. Nada foi mudado no Render."
    docker compose exec -T postgres psql -U evolution -d evolution -Xqc "drop schema if exists \"$SCHEMA\" cascade; create schema \"$SCHEMA\"" >/dev/null
    # Erro esperado e inofensivo: "schema already exists". O que vale é a conferência das tabelas logo abaixo.
    docker compose exec -T postgres pg_restore --no-owner --no-acl -U evolution -d evolution < "$DUMP" 2> backups/restauracao.log || true
    contar() { # contagem de linhas das tabelas principais, para comparar o antigo com o novo
      echo "select string_agg(t || '=' || n, ' ' order by t) from (
        select 'Instance' t, (select count(*) from \"$SCHEMA\".\"Instance\") n union all
        select 'Session', (select count(*) from \"$SCHEMA\".\"Session\") union all
        select 'Webhook', (select count(*) from \"$SCHEMA\".\"Webhook\")) x"
    }
    ANTES="$(psql_old "$PG_MAJOR" "$(contar)")"
    DEPOIS="$(docker compose exec -T postgres psql -U evolution -d evolution -XAtqc "$(contar)" 2>/dev/null || true)"
    if [ "$ANTES" != "$DEPOIS" ]; then
      tail -20 backups/restauracao.log >&2 || true
      fail "a cópia não bateu (Render: $ANTES / VPS: ${DEPOIS:-vazio}). O banco do Render continua intacto: reative o nexus-evolution-api lá."
    fi
    echo "Importado e conferido: $DEPOIS (cópia guardada em $DIR/$DUMP)."
  fi
fi

say "Ligando o robô e o HTTPS…"
docker compose up -d

# ---------- 6. Cópia diária do banco (03:30, guarda 7 dias)
cat > /usr/local/bin/robo-zap-backup <<EOF
#!/bin/sh
cd "$DIR" && docker compose exec -T postgres pg_dump --format=custom -U evolution evolution > "backups/diario-\$(date +%Y%m%d).dump" \
  && find backups -name 'diario-*.dump' -mtime +7 -delete
EOF
chmod 700 /usr/local/bin/robo-zap-backup
if [ -d /etc/cron.d ]; then
  echo "30 3 * * * root /usr/local/bin/robo-zap-backup" > /etc/cron.d/robo-zap
  chmod 644 /etc/cron.d/robo-zap
fi

# ---------- 7. Confere
say "Esperando o robô responder…"
OK=""
for _ in $(seq 1 60); do
  if docker compose exec -T evolution node -e "fetch('http://127.0.0.1:8080/').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))" >/dev/null 2>&1; then OK=1; break; fi
  sleep 5
done
[ -n "$OK" ] || fail "o robô não respondeu em 5 minutos. Veja: cd $DIR && docker compose logs --tail=80 evolution"

HTTPS=""
for _ in $(seq 1 24); do
  if curl -fsS --max-time 10 "https://$DOMINIO/" >/dev/null 2>&1; then HTTPS=1; break; fi
  sleep 5
done

echo
docker compose exec -T evolution node -e "
fetch('http://127.0.0.1:8080/instance/fetchInstances',{headers:{apikey:process.env.AUTHENTICATION_API_KEY}})
  .then(r=>r.json()).then(list=>{
    if(!Array.isArray(list)||!list.length){console.log('Nenhuma conexão de WhatsApp ainda (ler o QR Code no painel).');return;}
    for(const i of list)console.log((i.connectionStatus==='open'?'  CONECTADO  ':'  desconectado')+'  '+i.name);
  }).catch(e=>console.log('Não consegui listar as conexões:',e.message));" || true

say "Pronto!"
echo "Endereço do robô: https://$DOMINIO"
[ -n "$HTTPS" ] || echo "(O HTTPS ainda está sendo emitido. Se em 10 minutos https://$DOMINIO não abrir, confira se as portas 80 e 443 estão liberadas no firewall da VPS.)"
echo
echo "No Render, em Environment, troque EVOLUTION_API_URL para https://$DOMINIO em:"
echo "  - seucomercio-aqui (SeuComércioAqui)"
echo "  - backend do MotoJá (motoboy-conchal)"
if [ -n "${CHAVE_NOVA:-}" ]; then
  echo "E troque também EVOLUTION_API_KEY nos dois para esta chave nova (guarde em lugar seguro):"
  echo "  $CHAVE"
else
  echo "A chave (EVOLUTION_API_KEY) continua a mesma: não precisa mexer."
fi
echo
echo "Comandos úteis: cd $DIR && docker compose ps | docker compose logs --tail=80 evolution | docker compose restart evolution"
