#!/usr/bin/env bash
# Запуск бота: подхватывает .env и стартует polling.
set -e
cd "$(dirname "$0")"
set -a
[ -f .env ] && . ./.env
set +a
exec .venv/Scripts/python.exe bot.py
