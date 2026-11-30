# Robô do WhatsApp numa VPS própria

Tira o robô do WhatsApp (Evolution API) do Render e coloca numa VPS:

- **Sai do Render:** `nexus-evolution-api` e `nexus-evolution-postgres`, uns R$ 80 por mês.
- **Entra:** uma VPS de uns R$ 28 a R$ 40 por mês, com o robô e o banco juntos, ligada 24 horas.

O `instalar.sh` monta tudo com Docker:

- Evolution API **2.3.7**, a mesma versão do Render;
- PostgreSQL (banco do robô) e Redis (cache);
- Caddy, que faz o HTTPS automático;
- cópia diária do banco às 03:30, guardada por 7 dias em `/opt/robo-zap/backups`.

Banco e cache não ficam abertos para a internet. Só o robô fica acessível, por HTTPS e com a chave.

O instalador também copia o banco do Render. Assim vêm junto as conexões já feitas (lojas e MotoJá), os webhooks e as sessões do WhatsApp. Se as sessões estiverem guardadas no banco, ninguém precisa ler o QR Code de novo.

## Passo a passo (uns 20 minutos, de preferência à noite)

1. **Contratar a VPS.** Na Hostinger, contrate o VPS **KVM 1**:
   - local: **Brasil (São Paulo)**;
   - sistema: **Ubuntu 24.04** puro, sem painel;
   - anote a senha de root.
2. **Copiar duas informações no Render.** São segredos: não mande para ninguém.
   - `nexus-evolution-api` → **Environment** → valor de `AUTHENTICATION_API_KEY`.
   - `nexus-evolution-postgres` → **Connect** → **External Database URL**.
3. **Suspender o robô antigo.** No Render, abra `nexus-evolution-api` → **Settings** → **Suspend Web Service**. Dois robôs ligados com o mesmo WhatsApp derrubam a conexão. Daqui até o passo 6, as mensagens automáticas param por uns 10 minutos.
4. **Rodar o instalador.** Na Hostinger, abra **VPS → Gerenciar → Terminal do navegador** (ou entre por SSH como root) e cole:

   ```
   curl -fsSL https://raw.githubusercontent.com/Nexusconchal/SeuCom-rcioAqui/main/deploy/robo-whatsapp-vps/instalar.sh -o instalar.sh && bash instalar.sh
   ```

   Ele pergunta três coisas:
   - a chave do passo 2;
   - a URL do banco do passo 2;
   - se você já suspendeu o robô antigo (responda `s`).
5. **Conferir o resultado.** No final aparecem o **endereço do robô** (na Hostinger, algo como `https://srv123456.hstgr.cloud`) e cada conexão como `CONECTADO` ou `desconectado`.
6. **Trocar o endereço no Render.** Em **Environment**, mude `EVOLUTION_API_URL` para esse endereço em dois serviços:
   - `seucomercio-aqui`;
   - backend do MotoJá (`motoboy-conchal`).

   A chave continua a mesma. Ao salvar, o Render reinicia os serviços sozinho.
7. **Testar.**
   - Mande "oi" para o WhatsApp de uma loja e veja se o robô responde.
   - No painel da loja, abra **Atendimento WhatsApp**: deve aparecer conectado.
8. **Apagar os serviços antigos.** Depois de uma semana funcionando, apague `nexus-evolution-api` e `nexus-evolution-postgres` no Render. Só então a cobrança deles para.

## Se alguma conexão aparecer "desconectado"

Isso acontece quando o Render não guardava a sessão no banco, ou quando o WhatsApp pediu para conectar de novo.

- **Loja:** abra o painel → **Atendimento WhatsApp** → **Gerar QR Code** e leia com o celular da loja.
- **MotoJá:** faça o mesmo pelo painel do dono.

## Se der errado

Nada é alterado no Render: o banco antigo só é lido. Para voltar:

1. Recoloque o `EVOLUTION_API_URL` antigo nos dois serviços.
2. Clique em **Resume** no `nexus-evolution-api`.

Se a volta acontecer depois de a VPS já ter atendido mensagens, pode ser preciso ler o QR Code de novo.

## Comandos úteis na VPS

```
cd /opt/robo-zap
docker compose ps                         # o que está ligado
docker compose logs --tail=80 evolution   # últimas mensagens do robô
docker compose restart evolution          # reiniciar o robô
bash ~/instalar.sh                        # rodar de novo (reaproveita a configuração, não importa de novo)
DOMINIO=zap.seudominio.com.br bash ~/instalar.sh   # trocar para um domínio próprio
```

Para usar um domínio próprio, aponte antes um registro **A** desse domínio para o IP da VPS.

A configuração (chave e senha do banco) fica em `/opt/robo-zap/config`, que só o root lê.
