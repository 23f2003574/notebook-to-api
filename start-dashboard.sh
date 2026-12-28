#!/bin/bash

# Run from any folder, with the project's own virtual environment when there is one.
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1
if [ -x .venv/bin/python ]; then
    PATH="$PWD/.venv/bin:$PATH"
fi

if ! command -v npm > /dev/null; then
    echo "❌ npm was not found. Install Node.js (which includes npm), then run this again."
    exit 1
fi

# Start dashboard API server in background
echo "🚀 Starting Dashboard API Server on http://localhost:8001..."
NOTEBOOK_API_DASHBOARD_LOCAL_DEV=1 python -m backend.dashboard &
BACKEND_PID=$!
trap 'kill $BACKEND_PID 2>/dev/null' EXIT

# Wait for backend to start; it exits at once when its configuration is
# refused (e.g. a non-loopback NOTEBOOK_API_DASHBOARD_HOST without
# NOTEBOOK_API_DASHBOARD_KEY), in which case do not start the frontend.
sleep 2
if ! kill -0 $BACKEND_PID 2>/dev/null; then
    echo "❌ Dashboard API Server failed to start; see the error above."
    exit 1
fi

# Start frontend dev server
cd frontend || exit 1
if [ ! -d node_modules ]; then
    echo "📦 Installing the frontend's packages (first run only)..."
    npm install || exit 1
fi
echo "🎨 Starting Frontend on http://localhost:5173..."
npm run dev
