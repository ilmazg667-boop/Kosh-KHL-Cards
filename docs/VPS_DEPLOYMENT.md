# VPS deployment (GitHub Actions)

This deployment keeps the existing GitHub repository as the source of truth and runs the existing Docker Compose stack on a Linux VPS.

## Minimum target

- Ubuntu 22.04/24.04 or Debian 12
- 2 vCPU, 2 GB RAM, 15 GB NVMe minimum; 3 GB RAM is safer if the bot has active traffic
- Docker Engine + Docker Compose plugin
- Persistent VPS disk (PostgreSQL and Redis data are stored in named Docker volumes)

A low-cost 2 GB VPS is a minimum configuration, not a performance guarantee. Watch memory and disk usage after launch.

## Important: preserve the existing game database

The current production database is PostgreSQL. Do not launch a fresh empty database as the production replacement if player progress must be preserved.

Before switching Telegram traffic:
1. Obtain a PostgreSQL dump from the current host, if it is still accessible.
2. Keep the original database/volume untouched until the new database has been restored and verified.
3. Restore the dump into the new PostgreSQL service.
4. Compare key table counts (users, cards, owned_cards, matches, economy_ledgers, auctions) before changing over.

If the old database cannot currently be exported, pause here. A clean deployment can be tested separately, but it is not a migration of existing player data.

## First-time server setup

1. Create a VPS and install Ubuntu 22.04/24.04 or Debian 12.
2. Install Docker Engine and the Docker Compose plugin using Docker's official installation instructions.
3. Create a deployment user with SSH access and permission to run Docker.
4. Clone this public repository:

~~~bash
sudo mkdir -p /opt/kosh-khl-cards
sudo chown "$USER":"$USER" /opt/kosh-khl-cards
git clone https://github.com/ilmazg667-boop/Kosh-KHL-Cards.git /opt/kosh-khl-cards
cd /opt/kosh-khl-cards
~~~

5. Create the private environment file:

~~~bash
cp .env.example .env
nano .env
chmod 600 .env
~~~

Set a real Telegram bot token, the intended numeric Telegram admin IDs, and a long random PostgreSQL password. Never commit the .env file.

6. Restore the PostgreSQL dump before starting the bot if existing player data must be retained.
7. Start the stack:

~~~bash
docker compose up -d --build
docker compose ps
docker compose logs --tail=200 bot worker db-init
~~~

The Compose stack starts PostgreSQL, Redis, a one-shot DB bootstrap, the Telegram bot and a separate match/auction worker. The bot service has its embedded worker disabled so the worker is not started twice.

## GitHub Actions auto-deploy

Add these repository Actions secrets:

- VPS_HOST — VPS public IP or hostname
- VPS_USER — deployment SSH user
- VPS_SSH_KEY — private SSH key for that user
- VPS_KNOWN_HOSTS — verified SSH host-key line(s) for the VPS
- VPS_DEPLOY_PATH — repository path, e.g. /opt/kosh-khl-cards

Verify the VPS host-key fingerprint through the provider console before saving VPS_KNOWN_HOSTS. Do not blindly trust an unverified key.

The workflow is manual (`workflow_dispatch`) so merging this preparation PR cannot accidentally run a deployment before the server and secrets exist. After the first manual deployment and a successful database restore, you can add a `push` trigger for `main` if automatic deploys on every GitHub push are wanted. The workflow fetches the latest `main` and runs `docker compose up -d --build --remove-orphans`.

The workflow does not delete Docker volumes. Never add docker compose down -v to the deployment process.

## Operations

View logs:

~~~bash
docker compose logs -f bot worker
~~~

Check services:

~~~bash
docker compose ps
docker stats --no-stream
df -h
free -h
~~~

Create a PostgreSQL backup:

~~~bash
mkdir -p backups
docker compose exec -T postgres sh -lc 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' > "backups/kosh-$(date +%F-%H%M).sql"
~~~

Copy backups off the VPS regularly. A backup stored only on the same VPS is not sufficient protection against disk or account loss.
