#!/bin/bash
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
echo "🚀 Đang khởi động Trạm Tự Động YouTube ReUp Pro V12 (http://127.0.0.1:8765/)..."
(sleep 1.2 && open "http://127.0.0.1:8765/") &
python3 reup_bridge.py
