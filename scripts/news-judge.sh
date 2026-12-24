#!/usr/bin/env bash
# On the server: read 30 of the news study's articles blind and say good / bad / neutral (services/news_label_audit.py).
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."
exec docker compose exec backend python -m services.news_label_audit judge
