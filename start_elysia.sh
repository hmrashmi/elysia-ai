#!/bin/bash
# ELYSIA Start Script (Linux/macOS)
# Ensure we're in the project root
cd "$(dirname "$0")" || exit 1

# Kill any ghost processes
pkill -f "uvicorn agent.server:app" 2>/dev/null || true
pkill -f "tsx src/server" 2>/dev/null || true
fuser -k 3000/tcp 2>/dev/null || true
fuser -k 24678/tcp 2>/dev/null || true
sleep 1

echo "Starting ELYSIA..."

# 1. Start Python Agent (use venv if present, else fall back to system python)
echo ">>> Starting Python Agent on Port 8765..."
PYTHON_BIN="python3"
if [ -f ".venv/bin/python" ]; then
  PYTHON_BIN=".venv/bin/python"
fi
PYTHONPATH="$(pwd)" $PYTHON_BIN scripts/run_agent.py &
PYTHON_PID=$!

sleep 2

# 2. Start Node Server + Vite
echo ">>> Starting Node Server & Vite Frontend..."
npm run dev &
NODE_PID=$!

echo ""
echo "=================================================="
echo "ELYSIA is running at: http://localhost:3000"
echo "Press Ctrl+C to stop"
echo "=================================================="

trap "echo 'Shutting down...'; kill $PYTHON_PID $NODE_PID 2>/dev/null; exit" SIGINT SIGTERM

wait
