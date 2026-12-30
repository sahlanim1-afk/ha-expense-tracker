#!/bin/sh
set -e
mkdir -p /data/receipts
exec uvicorn app:app --host 0.0.0.0 --port 8129 --proxy-headers --forwarded-allow-ips="*"
